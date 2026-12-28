import copy
import inspect
import ipaddress
import json
import logging
import re
import sys
import threading
import typing as t
from collections.abc import Mapping
from contextlib import closing, contextmanager, suppress
from contextvars import ContextVar, Token, copy_context
from datetime import UTC, datetime, timedelta
from weakref import WeakKeyDictionary, WeakSet, ref

import sqlalchemy as sa
from alembic_utils.replaceable_entity import ReplaceableEntity
from flask import Flask, appcontext_popped, current_app, has_app_context
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event, orm
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import (
    DBAPIError,
    InvalidRequestError,
    PendingRollbackError,
    SQLAlchemyError,
    UnboundExecutionError,
)
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.ext.declarative import AbstractConcreteBase
from sqlalchemy.orm.exc import UnmappedClassError
from sqlalchemy.orm.interfaces import MANYTOMANY, ONETOMANY
from sqlalchemy.sql import sqltypes
from sqlalchemy.sql.elements import ClauseElement, TextClause
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.util import OrderedSet, WeakSequence

from .alembic.setup import (
    register_model_triggers,
    register_triggers,
    setup_db,
    unregister_entities,
)
from .models import activity_model_factory, transaction_model_factory
from .utils import load_template, quote_identifier, quote_sql_literal

logger = logging.getLogger(__name__)

MIN_POSTGRES_SERVER_VERSION_NUM = 140000
_ALLOWED_AUDIT_OPTIONS = frozenset({"jsonb_subtract_verbose"})
_VALID_ACTOR_ONDELETE = frozenset({"NO ACTION", "RESTRICT", "CASCADE", "SET NULL"})
_VALID_ACTIVITY_VERBS = frozenset({"insert", "update", "delete", "truncate"})
_TX_REF_RE = re.compile(r"^([0-9]+),\(([0-9]+),([0-9]+)\)$")
_JSON_NUL_ESCAPE_RE = re.compile(r"(?<!\\)(?:\\\\)*\\u0000")
_UNSET: t.Any = object()


def _serialize_extra_data(data: Mapping[str, t.Any]) -> str:
    """Serialize ``extra_data`` for PostgreSQL ``jsonb``, rejecting invalid values."""
    serialized = json.dumps(data, sort_keys=True, allow_nan=False, ensure_ascii=False)
    if _JSON_NUL_ESCAPE_RE.search(serialized) is not None:
        raise ValueError("extra_data cannot contain NUL characters (\\x00)")
    try:
        serialized.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("extra_data cannot contain lone UTF-16 surrogates") from exc
    return serialized


class _TransactionContext:
    """ContextVar-backed actor, address, and extra_data overrides for a block."""

    __slots__ = ("actor_id", "client_addr", "extra_data")

    def __init__(
        self,
        *,
        actor_id: t.Any = _UNSET,
        client_addr: t.Any = _UNSET,
        extra_data: dict[str, t.Any] | None = None,
    ) -> None:
        self.actor_id = actor_id
        self.client_addr = client_addr
        self.extra_data: dict[str, t.Any] = dict(extra_data) if extra_data else {}


def _is_alembic_context_active() -> bool:
    try:
        from alembic import context as alembic_context
    except ImportError:
        return False
    return getattr(alembic_context, "_proxy", None) is not None


_pg_audit_enabled: ContextVar[bool] = ContextVar("pg_audit_enabled", default=True)

_SQL_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|[(),;]")
# PostgreSQL accepts every character outside of ASCII in names. A name can contain "$"
# as well, but not begin with it.
_DOLLAR_QUOTE_TAG = re.compile(
    r"(?<![\w$\x80-\U0010ffff])"
    r"\$(?:[A-Za-z_\x80-\U0010ffff][A-Za-z0-9_\x80-\U0010ffff]*)?\$"
)
# Each quoted part ends at the first quote that is not doubled or, after E, escaped. The
# quantifiers are possessive, so that a long string takes linear time.
_SQL_QUOTED = re.compile(
    r"""(?P<comment>--[^\r\n]*+|/\*)"""
    r"""|(?P<literal>(?<![\w$])[eE]'(?:[^'\\]++|\\.?|'')*+'?|'(?:[^']++|'')*+'?)"""
    r"""|(?P<name>"(?:[^"]++|"")*+"?)"""
    r"""|(?P<dollar>""" + _DOLLAR_QUOTE_TAG.pattern + r")",
    re.DOTALL,
)
_SQL_COMMENT_MARK = re.compile(r"/\*|\*/")
_SQL_LITERAL_START = re.compile(r"[eE]?'|\$[^$]*+\$")
_SQL_ESCAPE = re.compile(
    r"\\(?:[xuU](?P<hex>(?<=x)[\da-fA-F]{1,2}|(?<=u)[\da-fA-F]{4}|(?<=U)[\da-fA-F]{8})"
    r"|(?P<octal>[0-7]{1,3})|(?P<char>.))|''",
    re.DOTALL,
)
_SQL_CONTROL_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_DML_KEYWORDS = frozenset(
    {"insert", "update", "delete", "merge", "truncate", "copy", "call", "do"}
)

# These keywords decide when the actor is sent, so they may also match by accident, for
# example in a string. That costs one statement, but missing a write loses its actor.
_WRITE_KEYWORD = re.compile(
    r"\b(?:insert|update|delete|merge|truncate|copy|call|do|execute)\b", re.IGNORECASE
)
# A name after AS is a type, or an alias with a list of columns. The prefix must be on the
# same line, because the line before may be a comment that ends with this word.
_FUNCTION_CALL = re.compile(
    r"(?:(?P<catalog>\bpg_catalog[ \t]*\.[ \t]*)|(?P<schema>\.)\s*|(?P<alias>\bas[ \t]+))?"
    r'(?P<name>(?<![\w$])[\w$]++|")\s*\(',
    re.IGNORECASE,
)
# Keywords, types and functions that often precede a parenthesis in a query, and do not
# write. Any other function may be user-defined.
_READING_NAME = re.compile(
    r"pg_(?:(?:try_)?advisory|current|get|has|is|size|table)_\w+"
    r"|pg_(?:backend_pid|column_size|database_size|encoding_to_char|indexes_size"
    r"|notify|relation_size|sleep|total_relation_size|typeof)"
    r"|all|and|any|array|array_agg|as|avg|between|bool_and|bool_or|by|case|cast"
    r"|char|coalesce|concat|count|cube|current_setting|date_trunc|dense_rank"
    r"|distinct|else|except|exists|extract|filter|format_type|from|greatest|grouping|having|in"
    r"|intersect|join|json_agg|jsonb_agg|jsonb_build_array|jsonb_build_object"
    r"|jsonb_hash_extended|lateral|least|left|length|like|limit|lower"
    r"|max|min|nextval|not|now|nullif|numeric|offset|oidvectortypes|on|or|over|partition|rank"
    r"|right|rollup|row|row_number|select|sets|some|string_agg|substring|sum|then"
    r"|to_char|to_jsonb|trim|union|unnest|upper|using|values|varchar|when|where"
)
# Functions in the queries of fetch_activity(). They count only with the schema pg_catalog,
# because the application may have its own function with such a name.
_READING_CATALOG_NAME = re.compile(
    r"abs|array_ndims|concat_ws|encode|isempty|isfinite|lower_inc|lpad"
    r"|regexp_replace|replace|sign|timezone|upper_inc"
)
# The patterns below expect a statement without comments. PostgreSQL accepts some of these
# only before the first query of a transaction, and under REPEATABLE READ, a query before
# LOCK takes the snapshot too early.
_CONTROL_STATEMENT = re.compile(
    r"\s*+(?:set|reset|show|lock|savepoint|release|begin|start|commit|end|rollback"
    r"|abort|prepare\s+transaction)\b",
    re.IGNORECASE,
)
_DDL_KEYWORD = re.compile(r"\b(?:create|alter|drop)\b", re.IGNORECASE)
# The settings end with the transaction, or when a savepoint is rolled back or the
# settings are reset. This may match by accident, which only sends them once more.
_ENDS_SETTINGS = re.compile(
    r"(?:\A|;)\s*+(?:begin|start|commit|end|rollback|abort|prepare\s+transaction|reset|discard"
    r"|set\b[^;]*\bdefault)\b",
    re.IGNORECASE,
)


_T = t.TypeVar("_T")


def _run_in_app_context(app: Flask, function: t.Callable[[], _T]) -> _T:
    """Call a function in the context of an application, without its teardown.

    The teardown would remove the current session of the database. If the application has
    set ``scopefunc``, that can be the one that the caller uses.
    """

    def run() -> _T:
        # This context ends with the copy of the context variables.
        app.app_context().push()
        try:
            return function()
        finally:
            appcontext_popped.send(app, _async_wrapper=app.ensure_sync)

    return copy_context().run(run)


class _DisabledSessions:
    def __init__(self) -> None:
        self.counts: dict[orm.Session, int] = {}
        self.connections: dict[orm.Session, list[sa.Connection]] = {}


_pg_audit_disabled_sessions: ContextVar[_DisabledSessions | None] = ContextVar(
    "pg_audit_disabled_sessions", default=None
)

if t.TYPE_CHECKING:
    from sqlalchemy.sql.functions import _FunctionGenerator


class ImproperlyConfigured(Exception):
    pass


class _AuditSchemaFunction(FunctionElement):
    """SQL function call whose schema is resolved from the class at compile time.

    Its expression cache key includes the current ``__audit_schema__``, but ORM
    statements are keyed on their mapper. ``init_app()`` refuses to change the
    schema of an initialized database; changing the class schema with direct
    ``inject_model_metadata()`` calls after an ORM statement has been executed
    may still reuse cached SQL for that statement.
    """

    inherit_cache = True
    name: str
    audit_class: type

    def __init__(self, name: str, audit_class: type, *args: t.Any):
        super().__init__(*args)
        self.name = name
        self.audit_class = audit_class

    def _gen_cache_key(self, anon_map, bindparams):
        return (
            "audit_schema_function",
            self.name,
            self.audit_class,
            getattr(self.audit_class, "__audit_schema__", None),
            tuple(
                clause._gen_cache_key(anon_map, bindparams) for clause in self.clauses
            ),
        )


@compiles(_AuditSchemaFunction)
def _compile_audit_schema_function(element, compiler, **kw):
    schema = getattr(element.audit_class, "__audit_schema__", None)
    if schema and schema != "public":
        name = f"{compiler.preparer.quote_schema(schema)}.{element.name}"
    else:
        name = element.name
    args = ", ".join(compiler.process(clause, **kw) for clause in element.clauses)
    return f"{name}({args})"


class _QuotedSchemaFunction(FunctionElement):
    inherit_cache = True
    schema_name: str
    function_name: str
    name: str

    def __init__(
        self,
        schema_name: str,
        function_name: str,
        *args: t.Any,
        type_: t.Any = None,
    ):
        # Set attributes before super().__init__ so SQLAlchemy selects the
        # comparator/operator handlers for the requested return type.
        self.schema_name = schema_name
        self.function_name = function_name
        self.name = function_name
        self.type = sqltypes.to_instance(type_)
        super().__init__(*args)

    def _gen_cache_key(self, anon_map, bindparams):
        return (
            "quoted_schema_function",
            self.schema_name,
            self.function_name,
            self.type._static_cache_key,
            tuple(
                clause._gen_cache_key(anon_map, bindparams) for clause in self.clauses
            ),
        )


@compiles(_QuotedSchemaFunction)
def _compile_quoted_schema_function(element, compiler, **kw):
    schema = compiler.preparer.quote_schema(element.schema_name)
    if _SIMPLE_IDENTIFIER.match(element.function_name):
        function = element.function_name
    else:
        function = compiler.preparer.quote(element.function_name)
    args = ", ".join(compiler.process(clause, **kw) for clause in element.clauses)
    return f"{schema}.{function}({args})"


_SIMPLE_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class _AuditFunctionCall:
    def __init__(self, schema_name: str, function_name: str):
        self.schema_name = schema_name
        self.function_name = function_name

    def __call__(self, *args: t.Any, type_: t.Any = None):
        return _QuotedSchemaFunction(
            self.schema_name, self.function_name, *args, type_=type_
        )


class _AuditFunctionNamespace:
    def __init__(self, schema_name: str):
        self.schema_name = schema_name

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        name = name.removesuffix("_")
        return _AuditFunctionCall(self.schema_name, name)


def _copy_audit_args(value: t.Any) -> t.Any:
    try:
        return copy.deepcopy(value)
    except (TypeError, copy.Error):
        if isinstance(value, dict):
            return {key: _copy_audit_args(item) for key, item in value.items()}
        if isinstance(value, list):
            return [_copy_audit_args(item) for item in value]
        if isinstance(value, tuple):
            return tuple(_copy_audit_args(item) for item in value)
        return value


class Audit:
    __audit_args__: t.ClassVar[dict] = {}
    __audit_schema__: t.ClassVar[str | None]

    __audit_relid__: orm.Mapped[int]
    __audit_rowkey__: orm.Mapped[list[str]]

    __audit_configured__: t.ClassVar[bool]

    if t.TYPE_CHECKING:
        __table__: sa.Table
        __tablename__: str

        def __init__(self, **kw: t.Any): ...

    def __init_subclass__(cls, *args, **kwargs) -> None:
        if "__audit_args__" not in cls.__dict__:
            cls.__audit_args__ = _copy_audit_args(getattr(cls, "__audit_args__", {}))
        super().__init_subclass__(*args, **kwargs)


def get_modified_columns(obj: orm.DeclarativeBase):
    modified: set[sa.ColumnElement[t.Any]] = set()
    state = sa.inspect(obj)
    mapper = state.mapper
    for key, attr in state.attrs.items():
        if key in mapper.synonyms:
            continue
        try:
            if not attr.history.has_changes():
                continue
        except NotImplementedError:
            # With concrete-table inheritance, a class has placeholders for attributes
            # of its parent that it does not map itself.
            continue

        # None for an attribute of the parent that is listed in exclude_properties.
        prop = mapper.attrs.get(key)
        if isinstance(prop, orm.ColumnProperty):
            modified.update(prop.columns)
        if isinstance(prop, orm.RelationshipProperty) and prop.local_remote_pairs:
            modified.update([local for local, _ in prop.local_remote_pairs])
    return modified


def _registry_mappers(registry: orm.registry) -> t.Collection[orm.Mapper[t.Any]]:
    try:
        return registry.mappers
    except UnmappedClassError:
        # An AbstractConcreteBase is only mapped when the mappers are configured.
        return [m.mapper for m in list(registry._managers) if m.is_mapped]


def _is_audited(mapper: orm.Mapper[t.Any]) -> bool:
    """Return whether a class uses ``Audit`` and has a table that can have triggers.

    An ``AbstractConcreteBase`` is mapped to a union of the tables of its subclasses.
    """
    return issubclass(mapper.class_, Audit) and not (
        issubclass(mapper.class_, AbstractConcreteBase)
        and not isinstance(mapper.local_table, sa.Table)
    )


def get_audit_models(registry: orm.registry):
    models: set[type[Audit]] = set()
    for mapper in _registry_mappers(registry):
        if _is_audited(mapper):
            models.add(mapper.class_)
    return models


def _qualified_table_name(table: sa.Table) -> str:
    parts = [table.name] if not table.schema else [table.schema, table.name]
    return ".".join(f'"{str(part).replace(chr(34), chr(34) * 2)}"' for part in parts)


def _stored_name(name: str) -> str:
    """Return a column name as PostgreSQL stores it, limited to 63 bytes."""
    if getattr(name, "quote", None) is False:
        # PostgreSQL folds only ASCII letters in a UTF-8 database.
        name = re.sub("[A-Z]+", lambda match: match[0].lower(), name)
    return name.encode()[:63].decode(errors="ignore")


def _key_argument(column: sa.Column[t.Any]) -> sa.ColumnElement[t.Any]:
    text = _recorded_text(column)
    return column if text is None else text


def _audit_properties_for(
    mapper: orm.Mapper[t.Any], class_: type[t.Any]
) -> dict[str, orm.ColumnProperty[t.Any]]:
    table = mapper.local_table
    table = t.cast(sa.Table, table)
    relid = _AuditSchemaFunction(
        "get_table_relid", class_, sa.literal(_qualified_table_name(table))
    )
    # get_pk_values() reads only the primary key. Passing plain columns instead of the
    # whole row lets SQLAlchemy adapt them to joins, aliases and subqueries.
    key_columns = [column for column in table.c if column.primary_key]
    jsonb = sa.func.jsonb_build_object(
        *(
            argument
            for column in key_columns
            for argument in (
                sa.cast(sa.literal(_stored_name(column.name)), sa.Text),
                _key_argument(column),
            )
        )
    )
    rowkey = _AuditSchemaFunction("get_pk_values", class_, relid, jsonb)
    return {
        "__audit_relid__": orm.column_property(relid, deferred=True, group="__audit__"),
        "__audit_rowkey__": orm.column_property(
            rowkey, deferred=True, group="__audit__"
        ),
    }


def _install_audit_properties(models: t.Iterable[type[t.Any]]) -> None:
    entries: list[
        tuple[orm.Mapper[t.Any], type[t.Any], dict[str, orm.ColumnProperty[t.Any]]]
    ] = []
    for cls in models:
        if cls.__dict__.get("__audit_properties_installed__"):
            continue
        mapper = sa.inspect(cls, raiseerr=False)
        if not isinstance(mapper, orm.Mapper):
            continue
        entries.append((mapper, cls, _audit_properties_for(mapper, cls)))

    if not entries:
        return

    # Adding a property to a joined-table child while its parent already has an
    # inherited property of the same name triggers SQLAlchemy's deprecation
    # path for replacing an inherited mapped attribute. Temporarily detach the
    # inheritance links so every mapper receives its own local property.
    # Checked against SQLAlchemy 2.0 and 2.1 (2.1.10); the no-warning tests in
    # test_core_lifecycle.py guard this private-attribute access across upgrades.
    saved = [(mapper, mapper._inheriting_mappers) for mapper, _, _ in entries]
    for mapper, _ in saved:
        mapper._inheriting_mappers = WeakSequence()
    try:
        for mapper, cls, properties in entries:
            for key, prop in properties.items():
                mapper.add_property(key, prop)
            cls.__audit_properties_installed__ = True
    finally:
        for mapper, inherited in saved:
            mapper._inheriting_mappers = inherited


def _install_audit_properties_early(
    mapper: orm.Mapper[t.Any], class_: type[t.Any]
) -> None:
    for key, prop in _audit_properties_for(mapper, class_).items():
        mapper.add_property(key, prop)
    class_.__audit_properties_installed__ = True


def _configure_audit_mapper(mapper: orm.Mapper[t.Any], class_: type[t.Any]) -> None:
    if not _is_audited(mapper):
        return
    if "__audit_configured__" in class_.__dict__:
        return
    if not hasattr(class_, "__audit_schema__"):
        return

    registry = getattr(class_, "registry", None)
    models = {
        m.class_
        for m in (_registry_mappers(registry) if registry is not None else [mapper])
        if _is_audited(m) and hasattr(m.class_, "__audit_schema__")
    }
    _install_audit_properties(models)
    for model in models:
        model.__audit_configured__ = True


event.listen(orm.Mapper, "mapper_configured", _configure_audit_mapper)


_registry_audits: WeakKeyDictionary[orm.registry, "PostgreSQLAudit"] = (
    WeakKeyDictionary()
)
_audit_args_validation_cache: WeakKeyDictionary[
    type[Audit], tuple[tuple[str, ...], bool]
] = WeakKeyDictionary()


def _validate_configured_audit_args() -> None:
    _audit_args_validation_cache.clear()
    seen: set[type[Audit]] = set()
    for registry, audit in list(_registry_audits.items()):
        state = audit._state_for_registry(registry)
        classes = (
            state.pg_audit_classes
            if state is not None
            else getattr(audit, "pg_audit_classes", ())
        )
        for class_ in list(classes):
            if class_ not in seen:
                seen.add(class_)
                _validate_audit_args(class_)


event.listen(orm.Mapper, "after_configured", _validate_configured_audit_args)


def _on_mapper_instrument_class(mapper: orm.Mapper[t.Any], class_: type[t.Any]) -> None:
    if not _is_audited(mapper):
        return
    _audit_args_validation_cache.clear()

    registry = getattr(class_, "registry", None)
    audit = _registry_audits.get(registry) if registry is not None else None

    if audit is not None:
        state = audit._state_for_registry(registry)
        class_.__audit_schema__ = audit._audit_schema_name(state=state, probe=False)
        _install_audit_properties_early(mapper, class_)
        class_.__audit_configured__ = True
        audit._register_late_model(class_, mapper, state=state)
        return

    if mapper.inherits is not None:
        parent_class = mapper.inherits.class_
        if parent_class.__dict__.get("__audit_properties_installed__"):
            if not class_.__dict__.get("__audit_schema__") and hasattr(
                parent_class, "__audit_schema__"
            ):
                class_.__audit_schema__ = parent_class.__audit_schema__
            _install_audit_properties_early(mapper, class_)


event.listen(orm.Mapper, "instrument_class", _on_mapper_instrument_class)


def inject_model_metadata(models: t.Iterable[type[Audit]], **kwargs):
    """Set audit metadata on models and install their deferred audit properties.

    Changing the schema through a direct call after an ORM statement has been
    compiled/executed may not invalidate that statement's mapper-based SQL
    cache; ``PostgreSQLAudit.init_app()`` rejects schema changes on an
    already-initialized database.
    """
    if not kwargs.get("schema"):
        kwargs["schema"] = "public"
    model_list = list(models)

    for m in model_list:
        for k, v in kwargs.items():
            setattr(m, f"__audit_{k}__", v)

    _install_audit_properties(model_list)


def _validate_audit_args(
    cls: type[Audit],
    mapper: orm.Mapper[t.Any] | None = None,
    *,
    check_columns: bool = True,
) -> list[str]:
    args = cls.__audit_args__
    model_name = cls.__name__
    if not isinstance(args, t.Mapping):
        raise ImproperlyConfigured(
            f"{model_name}.__audit_args__ must be a mapping; got {type(args).__name__}"
        )
    unknown_keys = sorted(set(args) - {"exclude", "truncate"})
    if unknown_keys:
        names = ", ".join(unknown_keys)
        raise ImproperlyConfigured(
            f"{model_name}.__audit_args__ contains unsupported key(s): {names}; "
            "supported keys: exclude, truncate"
        )
    truncate = args.get("truncate", True)
    if not isinstance(truncate, bool):
        raise ImproperlyConfigured(
            f"{model_name}.__audit_args__['truncate'] must be a bool; "
            f"got {type(truncate).__name__}"
        )
    exclude = args.get("exclude", [])
    if isinstance(exclude, (str, bytes)):
        raise ImproperlyConfigured(
            f"{model_name}.__audit_args__['exclude'] must be an iterable of "
            "database column names, not a string or bytes"
        )
    try:
        if iter(exclude) is exclude:
            raise ImproperlyConfigured(
                f"{model_name}.__audit_args__['exclude'] must be a re-iterable "
                "iterable, not an iterator"
            )
        columns = list(exclude)
        if isinstance(exclude, (set, frozenset)):
            # The order becomes part of the trigger definitions, and it differs between
            # processes. Other iterables keep theirs, so that they need no migration.
            columns.sort(key=str)
    except TypeError as exc:
        raise ImproperlyConfigured(
            f"{model_name}.__audit_args__['exclude'] must be an iterable of "
            f"database column names; got {type(exclude).__name__}"
        ) from exc
    if isinstance(args, dict) and args.get("exclude") != columns:
        args["exclude"] = columns
    if any(not isinstance(column, str) for column in columns):
        raise ImproperlyConfigured(
            f"{model_name}.__audit_args__['exclude'] must contain only strings"
        )
    if not check_columns:
        return columns
    cache_key = (tuple(columns), truncate)
    if _audit_args_validation_cache.get(cls) == cache_key:
        return columns
    mapper = mapper or sa.inspect(cls)
    owners = _table_owners(mapper)
    table_owner = owners[mapper.local_table]
    if not issubclass(table_owner, Audit) and not any(
        # Another audited class may be mapped to the same table.
        issubclass(_table_owners(other)[other.local_table], Audit)
        for other in _registry_mappers(mapper.registry)
        if other.local_table is mapper.local_table
    ):
        owner_name = table_owner.__name__
        table_name = getattr(mapper.local_table, "name", mapper.local_table)
        raise ImproperlyConfigured(
            f"{model_name} uses Audit, but its rows are in table {table_name!r} of "
            f"{owner_name}, which does not. The table has no triggers, so nothing "
            f"would be recorded. Add Audit to {owner_name} and generate a migration, "
            f"which audits all rows of the table, or remove Audit from {model_name}."
        )
    if table_owner is not cls and "truncate" in args and issubclass(table_owner, Audit):
        owner_truncate = _audit_truncate_enabled(table_owner)
        if truncate != owner_truncate:
            raise ImproperlyConfigured(
                f"{model_name}.__audit_args__['truncate'] is {truncate!r}, but the "
                f"triggers of that table use {table_owner.__name__}.__audit_args__, "
                f"which sets 'truncate' to {owner_truncate!r}. Configure 'truncate' "
                f"on {table_owner.__name__}.__audit_args__ instead."
            )
    table_columns = {column.name for table in owners for column in table.c}
    missing = [column for column in columns if column not in table_columns]
    concrete = next((m for m in mapper.iterate_to_root() if m.concrete), None)
    if missing and concrete is not None and concrete.inherits is not None:
        # The class may have inherited an exclude that names columns which only the
        # parent of the concrete table has.
        inherited = getattr(concrete.inherits.class_, "__audit_args__", {})
        missing = [
            column for column in missing if column not in inherited.get("exclude", ())
        ]
    if missing:
        missing_names = ", ".join(missing)
        available = ", ".join(sorted(table_columns))
        raise ImproperlyConfigured(
            f"{model_name}.__audit_args__['exclude'] references unknown database "
            f"column(s): {missing_names}. Available columns: {available}"
        )
    for column in columns:
        owner = next(
            (
                owner
                for table, owner in owners.items()
                if column in _column_names(table)
            ),
            cls,
        )
        if owner is cls or column in _excluded_columns(owner, cls):
            continue
        raise ImproperlyConfigured(
            f"{model_name}.__audit_args__['exclude'] contains {column!r}, but the "
            f"triggers of that column's table use {owner.__name__}.__audit_args__, "
            f"which does not exclude it, so it would still be audited. Exclude it in "
            f"{owner.__name__}.__audit_args__ instead."
        )
    _audit_args_validation_cache[cls] = cache_key
    return columns


def _column_names(table: sa.FromClause) -> set[str]:
    return {column.name for column in table.c}


def _table_owners(mapper: orm.Mapper[t.Any]) -> dict[sa.FromClause, type[t.Any]]:
    """Map each table of a model, nearest first, to the class that configures it.

    With single-table inheritance several classes share a table. Its triggers use the
    configuration of the topmost one.
    """
    owners: dict[sa.FromClause, type[t.Any]] = {}
    current: orm.Mapper[t.Any] | None = mapper
    while current is not None:
        owners[current.local_table] = current.class_
        # A concrete table does not share rows with the table of its parent.
        current = None if current.concrete else current.inherits
    return owners


def _excluded_columns(owner: type[t.Any], cls: type[Audit]) -> list[str]:
    # A table whose class is not audited has no triggers to agree with.
    config = owner if issubclass(owner, Audit) else cls
    return _validate_audit_args(config, check_columns=False)


def _audit_truncate_enabled(
    cls: type[Audit],
    mapper: orm.Mapper[t.Any] | None = None,
) -> bool:
    _validate_audit_args(cls, mapper, check_columns=False)
    return bool(cls.__audit_args__.get("truncate", True))


def is_object_modified(obj: object):
    if isinstance(obj, Audit):
        cls = obj.__class__
        mapper = sa.inspect(obj).mapper
        _validate_audit_args(cls, mapper)
        # Decide like the triggers do: each table follows the class that owns it.
        excluded = {
            table: _excluded_columns(owner, cls)
            for table, owner in _table_owners(mapper).items()
        }
        own = excluded[mapper.local_table]
        return any(
            column.name not in excluded.get(getattr(column, "table", None), own)
            for column in get_modified_columns(obj)  # type: ignore
        )
    return False


def _open_connections(session: orm.Session) -> t.Collection[sa.Connection]:
    """Return the connections that the session's transaction uses, opening none."""
    transaction = session.get_transaction()
    if transaction is None:
        return ()
    if hasattr(transaction, "connections"):  # since SQLAlchemy 2.1.7
        return transaction.connections
    return {entry[0] for entry in transaction._connections.values()}


def _resolve_session(
    session: orm.Session | orm.scoped_session[t.Any],
) -> orm.Session:
    if isinstance(session, orm.scoped_session):
        return session()
    return session


def _relationship_affects_audit(
    prop: orm.RelationshipProperty[t.Any], mapper: orm.Mapper[t.Any]
) -> bool:
    if prop.viewonly:
        return False
    if prop.direction is ONETOMANY:
        return issubclass(prop.mapper.class_, Audit)
    if prop.direction is MANYTOMANY and prop.secondary is not None:
        return any(
            m.local_table is prop.secondary and issubclass(m.class_, Audit)
            for m in _registry_mappers(mapper.registry)
        )
    return False


def _has_audited_relationship_change(obj: object) -> bool:
    state = sa.inspect(obj)
    mapper = state.mapper
    return any(
        _relationship_affects_audit(prop, mapper)
        and state.attrs[prop.key].history.has_changes()
        for prop in mapper.relationships
    )


def _has_audited_delete_cascade(obj: object) -> bool:
    mapper = sa.inspect(obj).mapper
    return any(
        prop.passive_deletes != "all" and _relationship_affects_audit(prop, mapper)
        for prop in mapper.relationships
    )


def is_session_modified(session: orm.Session):
    modified = False
    validated_mappers: set[orm.Mapper[t.Any]] = set()

    def validate_audit_object(obj: Audit) -> None:
        mapper = sa.inspect(obj).mapper
        if mapper not in validated_mappers:
            _validate_audit_args(type(obj), mapper)
            validated_mappers.add(mapper)

    for obj in session.new:
        if isinstance(obj, Audit):
            validate_audit_object(obj)
            modified = True
        elif not modified and _has_audited_relationship_change(obj):
            modified = True
    for obj in session.deleted:
        if isinstance(obj, Audit):
            validate_audit_object(obj)
            modified = True
        elif not modified and (
            _has_audited_relationship_change(obj) or _has_audited_delete_cascade(obj)
        ):
            modified = True
    for obj in session.dirty:
        if isinstance(obj, Audit):
            validate_audit_object(obj)
            if not modified and is_object_modified(obj):
                modified = True
        if not modified and _has_audited_relationship_change(obj):
            modified = True
    return modified


def _split_sql(sql: str) -> t.Iterator[tuple[str, str]]:
    """Split a statement into comments, literals, quoted names and other code.

    A part that is not terminated extends to the end. PostgreSQL rejects the statement.
    """
    index = 0
    while (match := _SQL_QUOTED.search(sql, index)) is not None:
        yield "code", sql[index : match.start()]
        kind = t.cast(str, match.lastgroup)
        index = match.end()
        if match[0] == "/*":
            depth = 1
            for mark in _SQL_COMMENT_MARK.finditer(sql, index):
                depth += 1 if mark[0] == "/*" else -1
                if not depth:
                    index = mark.end()
                    break
            else:
                index = len(sql)
        elif kind == "dollar":
            kind = "literal"
            end = sql.find(match[0], index)
            index = len(sql) if end == -1 else end + len(match[0])
        yield kind, sql[match.start() : index]
    yield "code", sql[index:]


_SQL_PLACEHOLDERS = {"comment": " ", "literal": " _literal_ ", "name": " _ident_ "}


def _strip_sql_literals_and_comments(sql: str) -> str:
    return "".join(_SQL_PLACEHOLDERS.get(kind, text) for kind, text in _split_sql(sql))


def _unescape_sql(match: re.Match[str]) -> str:
    if match[0] == "''":
        return "'"
    if (char := match["char"]) is not None:
        return _SQL_CONTROL_ESCAPES.get(char, char)
    if (octal := match["octal"]) is not None:
        return chr(int(octal, 8))
    # PostgreSQL rejects a larger number.
    return chr(min(int(match["hex"], 16), sys.maxunicode))


def _literal_value(literal: str) -> str:
    start = t.cast(re.Match[str], _SQL_LITERAL_START.match(literal))[0]
    value = literal[len(start) :].removesuffix(start.lstrip("eE"))
    if start.startswith("$"):
        return value
    if start == "'":
        return value.replace("''", "'")
    return _SQL_ESCAPE.sub(_unescape_sql, value)


def _strip_sql_comments(sql: str) -> str:
    return "".join(" " if kind == "comment" else text for kind, text in _split_sql(sql))


def _ends_settings(sql: str) -> bool:
    """Return whether a statement may undo the settings that were sent before it."""
    if not any(mark in sql for mark in ("/*", "--", "\\")):
        return _ENDS_SETTINGS.search(sql) is not None
    # A literal can be the body of a DO block, which may have comments of its own. After
    # DO, only a semicolon can lead to a match.
    literals = (
        f"DO {_literal_value(text)}"
        for kind, text in _split_sql(sql)
        if kind == "literal" and (";" in text or "\\" in text)
    )
    return any(
        _ENDS_SETTINGS.search(_strip_sql_comments(text)) is not None
        for text in (sql, *literals)
    )


def _skip_sql_parens(tokens: list[str], index: int) -> int:
    depth = 0
    while index < len(tokens):
        if tokens[index] == "(":
            depth += 1
        elif tokens[index] == ")":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return len(tokens)


def _scan_sql_statement(tokens: list[str], index: int) -> bool:
    if index >= len(tokens):
        return False
    if tokens[index] == "explain":
        index += 1
        if index < len(tokens) and tokens[index] == "(":
            index = _skip_sql_parens(tokens, index)
        while index < len(tokens) and tokens[index] in (
            "analyze",
            "analyse",
            "verbose",
        ):
            index += 1
        return _scan_sql_statement(tokens, index)
    if tokens[index] == "copy":
        depth = 0
        for token in tokens[index + 1 :]:
            if token == "(":
                depth += 1
            elif token == ")":
                depth = max(0, depth - 1)
            elif depth == 0 and token == "to":
                return False
            elif depth == 0 and token == "from":
                return True
        return True
    if tokens[index] in _DML_KEYWORDS:
        return True
    if tokens[index] != "with":
        return False
    index += 1
    if index < len(tokens) and tokens[index] == "recursive":
        index += 1
    while index < len(tokens):
        index += 1  # CTE name
        if index < len(tokens) and tokens[index] == "(":
            index = _skip_sql_parens(tokens, index)
        if index < len(tokens) and tokens[index] == "as":
            index += 1
        if index < len(tokens) and tokens[index] == "not":
            index += 1
        if index < len(tokens) and tokens[index] == "materialized":
            index += 1
        if index >= len(tokens) or tokens[index] != "(":
            return False
        if _scan_sql_statement(tokens, index + 1):
            return True
        index = _skip_sql_parens(tokens, index)
        while index < len(tokens):
            if tokens[index] == "search":
                index += 1
                while index < len(tokens) and tokens[index] != "set":
                    index += 1
                index += 2
                continue
            if tokens[index] == "cycle":
                index += 1
                while index < len(tokens) and tokens[index] != "set":
                    index += 1
                index += 2
                while index < len(tokens) and tokens[index] != "using":
                    index += 1
                index += 2
                continue
            break
        if index < len(tokens) and tokens[index] == ",":
            index += 1
            continue
        break
    return _scan_sql_statement(tokens, index)


def _tokens_contain_dml(tokens: list[str]) -> bool:
    depth = 0
    segment_start = 0
    for index, token in enumerate(tokens):
        if token == "(":
            depth += 1
        elif token == ")":
            depth = max(0, depth - 1)
        elif token == ";" and depth == 0:
            if _scan_sql_statement(tokens[segment_start:index], 0):
                return True
            segment_start = index + 1
    return _scan_sql_statement(tokens[segment_start:], 0)


def _is_dml_statement(statement: t.Any) -> bool:
    if isinstance(statement, TextClause):
        return _is_dml_text(statement.text)
    if not isinstance(statement, ClauseElement):
        return False  # for example a Sequence
    # PostgreSQL also runs DML in the CTEs of a SELECT.
    return any(
        getattr(element, "is_dml", False) or _is_textual_dml(element)
        for element in _iterate_elements(statement)
    )


def _is_textual_dml(element: t.Any) -> bool:
    # Other text elements are fragments, such as a WHERE condition.
    return (
        isinstance(element, (sa.TextualSelect, orm.FromStatement))
        and isinstance(element.element, TextClause)
        and _is_dml_text(element.element.text)
    )


def _iterate_elements(statement: ClauseElement) -> t.Iterator[t.Any]:
    """Visit each element once.

    ``visitors.iterate()`` visits a CTE again for every select that reads from it,
    which takes exponential time for a chain of them.
    """
    # Keeping the elements also prevents their ids from being reused.
    seen: dict[int, t.Any] = {}
    pending: list[t.Any] = [statement]
    while pending:
        element = pending.pop()
        if id(element) not in seen:
            seen[id(element)] = element
            yield element
            pending.extend(element.get_children())


# PostgreSQL has no server-side cursors for SET and for writes, but the connection may
# ask for them. These options must be given with the execution: those of a statement do
# not override the ones of the connection.
_NOT_STREAMED: t.Any = {"stream_results": False, "yield_per": None}
# The trigger functions name the audit schema explicitly, so the audit tables must not
# follow a schema_translate_map.
_UNTRANSLATED: t.Any = {**_NOT_STREAMED, "schema_translate_map": {None: None}}


def _probe_server(db: SQLAlchemy) -> tuple[str | None, t.Any]:
    """Return the current schema and the version of the server."""

    def query(connection: sa.Connection) -> tuple[str | None, t.Any]:
        version = connection.scalar(
            sa.text("SHOW server_version_num"), execution_options=_NOT_STREAMED
        )
        schema = connection.scalar(
            sa.text("SELECT current_schema()"), execution_options=_NOT_STREAMED
        )
        return schema, version

    engine = db.engine
    if isinstance(engine, sa.Engine):
        creator = getattr(engine.pool, "_creator", None)
        if callable(creator):
            probe_pool = sa.pool.NullPool(
                creator, _dispatch=t.cast(t.Any, engine.pool.dispatch)
            )
            probe_engine = sa.Engine(probe_pool, engine.dialect, engine.url)
            probe_engine.dispatch = t.cast(t.Any, engine.dispatch)
            probe_engine._has_events = engine._has_events
            probe_engine._execution_options = engine._execution_options
        else:
            probe_engine = sa.create_engine(engine.url, poolclass=sa.pool.NullPool)
        # NullPool closes the connection on exit; do not call dispose(),
        # which would fire the application's engine_disposed listeners.
        with probe_engine.connect() as connection:
            return query(connection)
    with engine.connect() as connection:
        result = query(connection)
        connection.detach()
    return result


def _may_write(sql: str) -> bool:
    """Return whether a statement may change a table, directly or in a function."""
    if _WRITE_KEYWORD.search(sql) is None and not any(
        _may_write_in_function(match) for match in _FUNCTION_CALL.finditer(sql)
    ):
        return False
    # A comment or a string may contain a semicolon, or anything that looks like a write.
    return not all(
        not part.strip() or _CONTROL_STATEMENT.match(part)
        for part in _strip_sql_literals_and_comments(sql).split(";")
    )


def _may_write_in_function(call: re.Match[str]) -> bool:
    if call["alias"] is not None:
        return False
    if call["schema"] is not None:
        return True
    name = call["name"].lower()
    return _READING_NAME.fullmatch(name) is None and (
        call["catalog"] is None or _READING_CATALOG_NAME.fullmatch(name) is None
    )


def _is_current_transaction(table: t.Any) -> sa.ColumnElement[bool]:
    return sa.and_(
        table.c.native_transaction_id == sa.func.pg_current_xact_id(),
        table.c.issued_at >= sa.func.timezone("UTC", sa.func.now()),
    )


class _SessionTransaction:
    """A database transaction that a session uses, or has used."""

    def __init__(self) -> None:
        # What was sent last, unless it may have been undone since.
        self.sent: dict[str, t.Any] | None = None
        self.sent_flags: tuple[bool, bool, bool] = (False, False, False)
        self.is_sending = False
        # The type of pga_transaction.native_transaction_id, or None if there is none.
        self.column_type: str | None = None
        self.is_checked = False


# Every PostgreSQLAudit object listens to all sessions. If a session does not belong to
# one of them, the first one that finds its tables provides the actor for a transaction.
_transaction_owners: "WeakKeyDictionary[sa.Transaction, PostgreSQLAudit]" = (
    WeakKeyDictionary()
)


# Marks a connection in AUTOCOMMIT mode on which auditing is switched off. It is kept in
# Connection.info, which lives as long as the connection of the driver.
_DISABLED_IN_AUTOCOMMIT = "flask_pga.disabled_in_autocommit"
_RESET_AUDIT = "RESET flask_pga.enable_audit"


def _transaction_status(dbapi_connection: t.Any) -> int | None:
    """Return the status that libpq reports, or ``None`` if the driver has none."""
    info = getattr(dbapi_connection, "info", None)
    return getattr(info, "transaction_status", None)


def _is_idle(dbapi_connection: t.Any) -> bool:
    """Return whether the driver reports that no transaction is open."""
    # The value is the same in psycopg and psycopg2.
    return _transaction_status(dbapi_connection) == 0


def _has_autocommit(connection: sa.Connection) -> bool:
    """Return whether the connection is in AUTOCOMMIT mode, if the driver tells.

    An explicit BEGIN can still open a transaction on it, see ``_is_idle()``.
    """
    return (
        bool(getattr(connection.connection, "autocommit", False))
        and _transaction_status(connection.connection.dbapi_connection) is not None
    )


def _is_disabled_in_autocommit(connection: sa.Connection) -> bool:
    return (
        not connection.closed
        and not connection.invalidated
        and _DISABLED_IN_AUTOCOMMIT in connection.info
    )


def _reset_audit_setting(dbapi_connection: t.Any, info: dict[t.Any, t.Any]) -> None:
    # Executing this on the sa.Connection would begin a transaction on it.
    with closing(dbapi_connection.cursor()) as cursor:
        cursor.execute(_RESET_AUDIT)
    # Rolling back an explicit transaction would undo this, so repeat it afterwards.
    if _is_idle(dbapi_connection):
        info.pop(_DISABLED_IN_AUTOCOMMIT, None)


def _enable_in_autocommit(connection: sa.Connection) -> None:
    """Switch auditing on again where ``SET LOCAL`` could not switch it off."""
    if _is_disabled_in_autocommit(connection):
        # If this fails, the connection is still marked, and _on_pool_checkin() tries
        # again before anyone else can use it.
        with suppress(Exception):
            _reset_audit_setting(
                connection.connection.dbapi_connection, connection.info
            )


def _enable_after_rollback(connection: sa.Connection) -> None:
    if not _is_disabled_in_autocommit(connection):
        return
    # SQLAlchemy reports a rollback before the driver does it. That would undo the reset
    # if the application has opened a transaction with an explicit BEGIN.
    if not getattr(connection.dialect, "skip_autocommit_rollback", False):
        dbapi_connection: t.Any = connection.connection.dbapi_connection
        with suppress(Exception):
            dbapi_connection.rollback()
            if not _is_idle(dbapi_connection):
                # psycopg2 rolls back only a transaction that it began itself.
                with closing(dbapi_connection.cursor()) as cursor:
                    cursor.execute("ROLLBACK")
    _enable_in_autocommit(connection)


def _on_pool_checkin(dbapi_connection: t.Any, connection_record: t.Any) -> None:
    """Never return a connection to its pool while auditing is switched off on it."""
    if (
        dbapi_connection is None
        or _DISABLED_IN_AUTOCOMMIT not in connection_record.info
    ):
        return
    error: Exception | None = None
    try:
        # The connection may not be in AUTOCOMMIT mode any more.
        dbapi_connection.rollback()
        # psycopg2 may have kept a transaction open that was begun with an explicit
        # BEGIN. Committing would then write what the application has rolled back.
        if _is_idle(dbapi_connection):
            _reset_audit_setting(dbapi_connection, connection_record.info)
            dbapi_connection.commit()
    except Exception as exc:  # noqa: BLE001
        error = exc
    if error is None and _is_idle(dbapi_connection):
        connection_record.info.pop(_DISABLED_IN_AUTOCOMMIT, None)
        return
    logger.warning(
        "Auditing could not be switched on again on a connection in AUTOCOMMIT mode; "
        "discarding the connection: %s",
        error or "a transaction is still open",
    )
    connection_record.invalidate(error)


event.listen(sa.pool.Pool, "checkin", _on_pool_checkin)


# The transaction had failed before.
_IN_FAILED_TRANSACTION = "25P02"


def _sqlstate(error: DBAPIError) -> str | None:
    # psycopg and psycopg2 use different names.
    return getattr(error.orig, "sqlstate", None) or getattr(error.orig, "pgcode", None)


def _makes_transaction_fail(error: SQLAlchemyError) -> bool:
    """Return whether the caller must know about the error of a setting.

    PostgreSQL would turn the COMMIT into a rollback, without an error. This is not new to
    the caller if the connection is lost, the transaction had failed before, or SQLAlchemy
    accepts no statement.
    """
    return (
        isinstance(error, DBAPIError)
        and not error.connection_invalidated
        and _sqlstate(error) != _IN_FAILED_TRANSACTION
    )


def _raise_first(errors: list[SQLAlchemyError]) -> None:
    """Raise one error, once all connections have been handled."""
    for error in errors[1:]:
        logger.warning("Another transaction has failed: %s", error)
    if errors:
        raise errors[0]


def _is_bulk_dml(orm_execute_state: orm.ORMExecuteState) -> bool:
    """Return whether this is an ORM INSERT or UPDATE with a list of parameters.

    SQLAlchemy asks for the bind of the mapper for these, without the statement.
    """
    options = orm_execute_state.execution_options
    return any(
        getattr(options.get(name), "_dml_strategy", None) == "bulk"
        for name in ("_sa_orm_insert_options", "_sa_orm_update_options")
    )


def _is_dml_text(sql: str) -> bool:
    cleaned = _strip_sql_literals_and_comments(sql)
    tokens = [token.lower() for token in _SQL_TOKEN.findall(cleaned)]
    try:
        return _tokens_contain_dml(tokens)
    except RecursionError:
        return True


def _normalize_client_addr(addr: t.Any) -> str | None:
    if addr is None:
        return None
    text = addr.strip() if isinstance(addr, str) else str(addr)
    if not text:
        return None
    try:
        if "%" in text:
            raise ValueError
        if "/" in text and not text.rsplit("/", 1)[1].isdigit():
            raise ValueError
        ipaddress.ip_interface(text)
    except ValueError:
        logger.warning("Ignoring invalid client_addr value: %r", addr)
        return None
    # PostgreSQL does not accept leading zeros in the prefix length of an IPv6 address.
    address, slash, prefix = text.partition("/")
    return f"{address}/{int(prefix)}" if slash else text


_postgresql_dialect = postgresql.dialect()


def _json_text(value: sa.ColumnElement[t.Any]) -> sa.ColumnElement[str]:
    """Return the text of a value in JSON, which is how keys are recorded."""
    return sa.func.to_jsonb(value, type_=JSONB).op("#>>", return_type=sa.Text())(
        sa.literal_column("'{}'::text[]")
    )


_RANGE_ITEMS: dict[type[t.Any], sa.types.TypeEngine[t.Any]] = {
    postgresql.DATERANGE: sa.Date(),
    postgresql.TSRANGE: sa.DateTime(),
    postgresql.TSTZRANGE: sa.DateTime(timezone=True),
}
_MULTIRANGE_ITEMS: dict[type[t.Any], sa.types.TypeEngine[t.Any]] = {
    postgresql.DATEMULTIRANGE: postgresql.DATERANGE(),
    postgresql.TSMULTIRANGE: postgresql.TSRANGE(),
    postgresql.TSTZMULTIRANGE: postgresql.TSTZRANGE(),
}


def _recorded_text(value: sa.ColumnElement[t.Any]) -> sa.ColumnElement[str] | None:
    """Return the text that a trigger records for a value of a key.

    The triggers use fixed settings, such as ``TimeZone = 'UTC'``, but the session that
    reads the keys may use others. Return None if this does not matter for the type, and
    for floating-point numbers: SQL cannot calculate their text for other settings.
    """
    type_ = _postgresql_type(value.type)
    if isinstance(type_, sa.DateTime) and type_.timezone:
        text = _json_text(sa.func.pg_catalog.timezone("UTC", value))
        return sa.case(
            (
                sa.func.pg_catalog.isfinite(value),
                sa.func.pg_catalog.regexp_replace(text, "( BC)?$", r"+00:00\1"),
            ),
            else_=text,
        )
    if isinstance(type_, (sa.Interval, postgresql.INTERVAL)):
        return _interval_text(value)
    if isinstance(type_, sa.LargeBinary):
        return sa.literal(r"\x", sa.Text).concat(
            sa.func.pg_catalog.encode(value, "hex")
        )
    if isinstance(type_, sa.ARRAY):
        return _array_text(value, type_.item_type)
    for range_type, item_type in _RANGE_ITEMS.items():
        if isinstance(type_, range_type):
            return _range_text(value, item_type)
    for multirange_type, item_type in _MULTIRANGE_ITEMS.items():
        if isinstance(type_, multirange_type):
            return _multirange_text(value, item_type)
    return None


def _postgresql_type(type_: sa.types.TypeEngine[t.Any]) -> sa.types.TypeEngine[t.Any]:
    type_ = type_.dialect_impl(_postgresql_dialect)
    while True:
        if isinstance(type_, sa.types.TypeDecorator):
            type_ = type_.load_dialect_impl(_postgresql_dialect)
        elif isinstance(type_, postgresql.DOMAIN):
            type_ = type_.data_type
        else:
            return type_
        type_ = type_.dialect_impl(_postgresql_dialect)


def _interval_text(value: sa.ColumnElement[t.Any]) -> sa.ColumnElement[str]:
    """Return the text for ``IntervalStyle = 'postgres'``, such as ``-1 days +02:03:04``."""

    def field(name: str) -> sa.ColumnElement[t.Any]:
        return sa.cast(sa.extract(name, value), sa.Numeric)

    def sign(names: tuple[str, ...]) -> sa.ColumnElement[t.Any]:
        """Return the sign of the first of these fields that is not zero."""
        return sa.func.pg_catalog.sign(
            sa.func.coalesce(
                *(sa.func.nullif(field(name), 0) for name in names), 0, type_=sa.Numeric
            ),
            type_=sa.Numeric,
        )

    def days_or_longer(name: str, unit: str, before: tuple[str, ...]) -> t.Any:
        plus = sa.and_(field(name) > 0, sign(before) < 0) if before else sa.false()
        return sa.case(
            (
                field(name) != 0,
                sa.func.concat(
                    sa.case((plus, "+"), else_=""),
                    sa.cast(field(name), sa.Text),
                    sa.case((field(name) == 1, f" {unit}"), else_=f" {unit}s"),
                ),
            ),
            else_=None,
        )

    longer = ("day", "month", "year")
    time = sign(("hour", "minute", "second"))
    hours = sa.cast(sa.func.pg_catalog.abs(field("hour")), sa.Text)
    return sa.case(
        (value.is_(None), sa.null()),
        (sa.not_(sa.func.pg_catalog.isfinite(value)), _json_text(value)),
        else_=sa.func.pg_catalog.concat_ws(
            " ",
            days_or_longer("year", "year", ()),
            days_or_longer("month", "mon", ("year",)),
            days_or_longer("day", "day", ("month", "year")),
            sa.case(
                (
                    sa.or_(time != 0, sign(longer) == 0),
                    sa.func.concat(
                        sa.case((time < 0, "-"), (sign(longer) < 0, "+"), else_=""),
                        sa.func.pg_catalog.lpad(
                            hours, sa.func.greatest(2, sa.func.length(hours)), "0"
                        ),
                        sa.func.to_char(
                            sa.func.pg_catalog.abs(field("minute")), 'FM":"00":"'
                        ),
                        sa.func.pg_catalog.regexp_replace(
                            sa.func.to_char(
                                sa.func.pg_catalog.abs(field("second")), "FM00.000000"
                            ),
                            r"\.?0+$",
                            "",
                        ),
                    ),
                ),
                else_=None,
            ),
        ),
    )


def _range_text(
    value: sa.ColumnElement[t.Any], item_type: sa.types.TypeEngine[t.Any]
) -> sa.ColumnElement[str]:
    def bound(item: sa.ColumnElement[t.Any]) -> sa.ColumnElement[str]:
        # Unlike the text of a JSON value, the one of a range is not in ISO 8601 format.
        text = _recorded_text(item)
        text = sa.func.pg_catalog.replace(
            _json_text(item) if text is None else text, "T", " "
        )
        text = sa.func.pg_catalog.regexp_replace(text, r"\+00:00( BC)?$", r"+00\1")
        return sa.case((text.like("% %"), sa.func.concat('"', text, '"')), else_=text)

    return sa.case(
        (value.is_(None), sa.null()),
        (sa.func.pg_catalog.isempty(value), "empty"),
        else_=sa.func.concat(
            sa.case((sa.func.pg_catalog.lower_inc(value), "["), else_="("),
            bound(sa.func.lower(value, type_=item_type)),
            ",",
            bound(sa.func.upper(value, type_=item_type)),
            sa.case((sa.func.pg_catalog.upper_inc(value), "]"), else_=")"),
        ),
    )


def _multirange_text(
    value: sa.ColumnElement[t.Any], item_type: sa.types.TypeEngine[t.Any]
) -> sa.ColumnElement[str]:
    items = (
        sa.func.unnest(value)
        .table_valued(sa.column("value", item_type), with_ordinality="position")
        .render_derived()
    )
    text = _recorded_text(items.c.value)
    joined = (
        sa.select(
            sa.func.string_agg(
                text,
                postgresql.aggregate_order_by(
                    sa.literal(",", sa.Text), items.c.position
                ),
            )
        )
        .correlate_except(items)
        .scalar_subquery()
    )
    return sa.case((value.is_not(None), sa.func.concat("{", joined, "}")), else_=None)


def _array_text(
    value: sa.ColumnElement[t.Any], item_type: sa.types.TypeEngine[t.Any]
) -> sa.ColumnElement[str] | None:
    if _recorded_text(sa.column("value", item_type)) is None:
        return None
    items = (
        sa.func.unnest(value)
        .table_valued(sa.column("value", item_type), with_ordinality="position")
        .render_derived()
    )
    text = _recorded_text(items.c.value)
    json = sa.func.to_jsonb(sa.cast(text, sa.Text), type_=JSONB)
    joined = (
        sa.select(
            sa.func.jsonb_agg(
                postgresql.aggregate_order_by(json, items.c.position), type_=JSONB
            )
        )
        .correlate_except(items)
        .scalar_subquery()
    )
    return sa.case(
        # unnest() does not keep the structure of arrays with more dimensions.
        (sa.func.pg_catalog.array_ndims(value) == 1, sa.cast(joined, sa.Text)),
        else_=_json_text(value),
    )


def _row_key_values(
    mapper: orm.Mapper[t.Any], identity: tuple[t.Any, ...]
) -> list[tuple[sa.ColumnElement[t.Any], t.Any]]:
    """Return the primary key of the mapper's own table in the order of ``row_key``."""
    value_by_column: dict[sa.ColumnElement[t.Any], t.Any] = {}
    for base_column, value in zip(mapper.primary_key, identity, strict=True):
        value_by_column[base_column] = value
        # _equivalent_columns is SQLAlchemy's internal map of equivalent
        # primary key columns across joined-table inheritance.
        for equivalent in mapper._equivalent_columns.get(base_column, ()):
            value_by_column[equivalent] = value
    # With more than two levels, a key may refer to the root only through others.
    pending = list(value_by_column)
    while pending:
        column = pending.pop()
        for equivalent in mapper._equivalent_columns.get(column, ()):
            if equivalent not in value_by_column:
                value_by_column[equivalent] = value_by_column[column]
                pending.append(equivalent)
    local_pk_columns = sorted(
        (column for column in mapper.local_table.c if column.primary_key),
        key=lambda column: _stored_name(column.name),
    )
    values = []
    for column in local_pk_columns:
        if column not in value_by_column:
            table_name = getattr(mapper.local_table, "name", mapper.local_table)
            raise ImproperlyConfigured(
                f"Primary key column {column.name!r} on table "
                f"{table_name!r} does not correspond to an "
                "inherited primary key column"
            )
        values.append((column, value_by_column[column]))
    return values


def _bound_key_value(
    column: sa.ColumnElement[t.Any], value: t.Any
) -> sa.ColumnElement[t.Any]:
    type_: sa.types.TypeEngine[t.Any] = column.type
    if (
        isinstance(value, timedelta)
        and isinstance(type_, (sa.Interval, postgresql.INTERVAL))
        and isinstance(_postgresql_type(type_), postgresql.INTERVAL)
    ):
        # With IntervalStyle = 'sql_standard', a sign that is only at the beginning
        # applies to all fields. This is how psycopg2 sends them.
        text = f"{value.days:+} days {value.seconds:+}.{value.microseconds:06} seconds"
        return sa.cast(sa.literal(text, sa.Text), type_)
    return sa.cast(sa.literal(value, type_=type_), type_)


def _row_key_expression(
    mapper: orm.Mapper[t.Any], identity: tuple[t.Any, ...]
) -> sa.ColumnElement[t.Any]:
    return sa.func.jsonb_build_array(
        *(
            _json_text(_bound_key_value(column, value))
            for column, value in _row_key_values(mapper, identity)
        ),
        type_=JSONB,
    )


def _select_row_keys(
    mapper: orm.Mapper[t.Any], identities: t.Sequence[tuple[t.Any, ...]]
) -> sa.Select[t.Any]:
    """Select the keys that objects may have been recorded with.

    Before 1.4.0, keys depended on the settings of the session that wrote them. These
    are not known, so assume that they are the ones of the session that reads them.
    """
    rows = [
        [
            _bound_key_value(column, value).label(f"value_{number}")
            for number, (column, value) in enumerate(_row_key_values(mapper, identity))
        ]
        for identity in identities
    ]
    values: sa.FromClause
    if len(rows) == 1:
        # SQLAlchemy does not cache statements with VALUES.
        values = sa.select(*rows[0]).subquery("key_values")
    else:
        columns = [sa.column(value.name, value.type) for value in rows[0]]
        values = sa.values(*columns, name="key_values").data(
            [tuple(value.element for value in row) for row in rows]
        )
    with_session_settings = [_json_text(column) for column in values.c]
    as_recorded = [
        _json_text(column) if text is None else text
        for column, text in ((column, _recorded_text(column)) for column in values.c)
    ]
    keys = postgresql.array(
        [
            sa.func.jsonb_build_array(*parts, type_=JSONB)
            for parts in (as_recorded, with_session_settings)
        ]
    )
    return sa.select(sa.func.unnest(keys, type_=JSONB).label("row_key"))


def _has_row_key(
    row_key: sa.ColumnElement[t.Any],
    mapper: orm.Mapper[t.Any],
    identities: t.Sequence[tuple[t.Any, ...]],
) -> sa.ColumnElement[bool]:
    """Return whether a recorded key is the one of an object.

    Compare the hash as well, for the index: see activity_model_factory().
    """
    if any(
        _recorded_text(column) is not None
        for column in mapper.local_table.c
        if column.primary_key
    ):
        select_keys = _select_row_keys(mapper, identities)
    else:
        row_keys = [_row_key_expression(mapper, identity) for identity in identities]
        if len(row_keys) == 1:
            return sa.and_(
                _row_key_hash(row_key).in_([_row_key_hash(row_keys[0])]),
                row_key.in_(row_keys),
            )
        array = postgresql.array(row_keys)
        select_keys = sa.select(sa.func.unnest(array, type_=JSONB).label("row_key"))
    # In a subquery, PostgreSQL calculates the keys only once, instead of once per
    # activity. The index needs an array, but searching that takes linear time, so find
    # the key itself in the rows of the subquery, which PostgreSQL can hash. Without
    # IS TRUE, it may join the subquery and calculate it for each activity again.
    keys = select_keys.subquery("keys")
    hashes = sa.func.array(
        sa.select(_row_key_hash(keys.c.row_key)).scalar_subquery(),
        type_=postgresql.ARRAY(sa.BigInteger),
    )
    return sa.and_(
        _row_key_hash(row_key) == sa.any_(hashes),
        row_key.in_(sa.select(keys.c.row_key)).is_(sa.true()),
    )


def _row_key_hash(row_key: sa.ColumnElement[t.Any]) -> sa.ColumnElement[int]:
    # A literal, because the index is not used if the server gets it as a parameter.
    return sa.func.jsonb_hash_extended(
        row_key, sa.literal_column("0"), type_=sa.BigInteger
    )


def _mapper_inheritance_chain(
    mapper: orm.Mapper[t.Any],
) -> list[orm.Mapper[t.Any]]:
    mappers: list[orm.Mapper[t.Any]] = []
    seen_tables: set[int] = set()
    current: orm.Mapper[t.Any] | None = mapper
    while current is not None:
        local_table = current.local_table
        if isinstance(local_table, sa.Table) and id(local_table) not in seen_tables:
            seen_tables.add(id(local_table))
            mappers.append(current)
        # A concrete table does not share rows with the table of its parent.
        current = None if current.concrete else current.inherits
    return mappers


def _default_actor_id() -> int | str | None:
    try:
        from flask_login import current_user  # type: ignore
    except ImportError:
        return None

    try:
        return current_user.id
    except AttributeError:
        return None


def _default_client_addr() -> str | None:
    try:
        from flask import has_request_context, request
    except ImportError:
        return None
    if not has_request_context():
        return None
    return request.remote_addr


class _DatabaseState:
    def __init__(
        self,
        *,
        audit: "PostgreSQLAudit",
        app: Flask,
        db: SQLAlchemy,
        base: type[orm.DeclarativeBase],
        transaction_cls: t.Any,
        activity_cls: t.Any,
        schema_name: str | None,
        metadata_schema: str | None,
        resolved_default_schema: str | None,
        default_schema_resolved: bool,
        actor_cls: type | None,
        actor_fk: bool,
        actor_ondelete: str | None,
        transaction_fk: bool,
        kwargs: dict[str, t.Any],
    ) -> None:
        self.audit = audit
        self._app_ref: ref[Flask] = ref(app)
        self._db_ref: ref[SQLAlchemy] = ref(db)
        self._base_ref: ref[type[orm.DeclarativeBase]] = ref(base)
        self.transaction_cls = transaction_cls
        self.activity_cls = activity_cls
        self.schema_name = schema_name
        self.metadata_schema = metadata_schema
        self.resolved_default_schema = resolved_default_schema
        self.default_schema_resolved = default_schema_resolved
        self.actor_cls = actor_cls
        self.actor_fk = actor_fk
        self.actor_ondelete = actor_ondelete
        self.transaction_fk = transaction_fk
        self.kwargs = kwargs
        self.pg_audit_classes: set[type[Audit]] = set()
        self.pg_audit_entities: OrderedSet[ReplaceableEntity] = OrderedSet()
        self.listeners_attached = False
        self.entities_initialized = False
        self.entities_key: tuple[str, str, tuple[str, ...] | None] | None = None
        self.entities_owner: PostgreSQLAudit | None = None
        self.entities_schema: str | None = None
        self.entities_default_schema: str | None = None
        self.schema_lock = threading.Lock()

    @property
    def app(self) -> Flask | None:
        return self._app_ref()

    @app.setter
    def app(self, value: Flask) -> None:
        self._app_ref = ref(value)

    @property
    def db(self) -> SQLAlchemy | None:
        return self._db_ref()

    @property
    def base(self) -> type[orm.DeclarativeBase] | None:
        return self._base_ref()


_database_states: WeakKeyDictionary[SQLAlchemy, _DatabaseState] = WeakKeyDictionary()


def _audit_of(session: orm.Session) -> "PostgreSQLAudit | None":
    """Return the audit object of the ``SQLAlchemy`` object that made a session.

    Also if its listeners are removed: the actor of another one would be wrong.
    """
    db = getattr(session, "_db", None)
    state = _database_states.get(db) if isinstance(db, SQLAlchemy) else None
    return None if state is None else state.audit


def _db_owns_engine(db: SQLAlchemy | None, engine: sa.Engine) -> bool:
    if db is None:
        return False
    app_engines = getattr(db, "_app_engines", None)
    if not isinstance(app_engines, Mapping):
        return False
    target_pool = getattr(engine, "pool", None)
    return any(
        isinstance(engines, Mapping)
        and any(
            e is engine
            or (target_pool is not None and getattr(e, "pool", None) is target_pool)
            for e in engines.values()
        )
        for engines in app_engines.values()
    )


def _is_audit_engine(state: _DatabaseState, engine: sa.Engine) -> bool:
    base, db = state.base, state.db
    if base is None or db is None:
        return False
    app_engines = getattr(db, "_app_engines", None)
    if not isinstance(app_engines, Mapping):
        return False
    key = base.metadata.info.get("bind_key")
    target_pool = getattr(engine, "pool", None)
    return any(
        isinstance(engines, Mapping)
        and (
            (audit_eng := engines.get(key)) is engine
            or (
                target_pool is not None
                and getattr(audit_eng, "pool", None) is target_pool
            )
        )
        for engines in app_engines.values()
    )


class PostgreSQLAudit:
    pg_audit_classes: set[type[Audit]]
    pg_audit_entities: OrderedSet[ReplaceableEntity]

    options: dict[str, t.Any]

    @property
    def Activity(self) -> t.Any:
        state = self._active_state()
        if state is not None:
            return state.activity_cls
        if self._activity_cls is not None:
            return self._activity_cls
        raise AttributeError("Activity")

    @Activity.setter
    def Activity(self, value: t.Any) -> None:
        self._activity_cls = value

    @property
    def Transaction(self) -> t.Any:
        state = self._active_state()
        if state is not None:
            return state.transaction_cls
        if self._transaction_cls is not None:
            return self._transaction_cls
        raise AttributeError("Transaction")

    @Transaction.setter
    def Transaction(self, value: t.Any) -> None:
        self._transaction_cls = value

    def activity_model(self, db: SQLAlchemy) -> t.Any:
        """Return the ``PGAuditActivity`` model class for ``db``."""
        state = _database_states.get(db)
        if state is None or state.audit is not self:
            raise ImproperlyConfigured(
                "PostgreSQLAudit is not initialized on the given SQLAlchemy instance."
            )
        return state.activity_cls

    def transaction_model(self, db: SQLAlchemy) -> t.Any:
        """Return the ``PGAuditTransaction`` model class for ``db``."""
        state = _database_states.get(db)
        if state is None or state.audit is not self:
            raise ImproperlyConfigured(
                "PostgreSQLAudit is not initialized on the given SQLAlchemy instance."
            )
        return state.transaction_cls

    @property
    def pg_audit_enabled(self) -> bool:
        if not _pg_audit_enabled.get():
            return False
        disabled = _pg_audit_disabled_sessions.get()
        return not disabled or not disabled.counts

    @pg_audit_enabled.setter
    def pg_audit_enabled(self, value: bool) -> None:
        _pg_audit_enabled.set(value)

    def _is_enabled_for_session(self, session: orm.Session) -> bool:
        if not _pg_audit_enabled.get():
            return False
        disabled = _pg_audit_disabled_sessions.get()
        return not disabled or session not in disabled.counts

    def is_enabled_for(self, session: orm.Session | orm.scoped_session[t.Any]) -> bool:
        """Return whether auditing is active for the given session.

        This reflects both the context-wide ``pg_audit_enabled`` flag and any
        session-specific ``disable(session)`` blocks in the current context.
        """
        if isinstance(session, orm.scoped_session) and not session.registry.has():
            return _pg_audit_enabled.get()
        return self._is_enabled_for_session(_resolve_session(session))

    def __init__(
        self,
        *,
        actor_cls: str | None = None,
        actor_id_getter: t.Callable[[], t.Any] = _default_actor_id,
        client_address_getter: t.Callable[[], t.Any] = _default_client_addr,
        metadata_getter: (t.Callable[[], t.Mapping[str, t.Any] | None] | None) = None,
        schema_name: str | None = None,
        default_schema: str | None = None,
        actor_fk: bool = True,
        actor_ondelete: str | None = None,
        transaction_fk: bool = False,
        disable_roles: t.Iterable[str] | None = None,
        **kw,
    ):
        for label, value in (
            ("schema_name", schema_name),
            ("default_schema", default_schema),
        ):
            if value is not None and ('"' in value or "\\" in value):
                raise ValueError(
                    f"{label} cannot contain embedded double quotes or backslashes "
                    "because alembic_utils cannot safely represent them"
                )
        if metadata_getter is not None and not callable(metadata_getter):
            raise TypeError(
                f"metadata_getter must be callable or None; got {type(metadata_getter).__name__}"
            )
        if not isinstance(actor_fk, bool):
            raise TypeError(f"actor_fk must be a bool; got {type(actor_fk).__name__}")
        normalized_actor_ondelete: str | None = None
        if actor_ondelete is not None:
            if not isinstance(actor_ondelete, str):
                raise TypeError(
                    f"actor_ondelete must be a str or None; got {type(actor_ondelete).__name__}"
                )
            normalized_actor_ondelete = " ".join(actor_ondelete.strip().upper().split())
            if normalized_actor_ondelete not in _VALID_ACTOR_ONDELETE:
                allowed = ", ".join(sorted(_VALID_ACTOR_ONDELETE))
                raise ValueError(
                    f"Invalid actor_ondelete {actor_ondelete!r}; expected one of: {allowed}"
                )
            if not actor_fk:
                raise ValueError("actor_ondelete cannot be set when actor_fk=False")
        if not isinstance(transaction_fk, bool):
            raise TypeError(
                f"transaction_fk must be a bool; got {type(transaction_fk).__name__}"
            )
        normalized_disable_roles: tuple[str, ...] | None = None
        if disable_roles is not None:
            if isinstance(disable_roles, (str, bytes)):
                raise TypeError(
                    "disable_roles must be an iterable of role names, not a string or bytes"
                )
            if iter(disable_roles) is disable_roles:
                raise TypeError(
                    "disable_roles must be a re-iterable iterable, not an iterator"
                )
            roles = list(disable_roles)
            for role in roles:
                if not isinstance(role, str):
                    raise TypeError(
                        "disable_roles must contain only strings; "
                        f"got {type(role).__name__}"
                    )
                if not role:
                    raise ValueError("disable_roles cannot contain empty role names")
                if any(ch in role for ch in ('"', "\\", ":", "%")):
                    raise ValueError(
                        "disable_roles cannot contain embedded double quotes, "
                        "backslashes, colons, or percent signs"
                    )
            normalized_disable_roles = tuple(sorted(set(roles)))
        unknown_options = set(kw) - _ALLOWED_AUDIT_OPTIONS
        if unknown_options:
            names = ", ".join(sorted(unknown_options))
            hint = (
                " (did you mean schema_name= or default_schema=?)"
                if "schema" in unknown_options
                else ""
            )
            raise TypeError(f"Unexpected PostgreSQLAudit option(s): {names}{hint}")
        self._actor_cls = actor_cls
        self.schema_name = schema_name
        self._default_schema_override = default_schema
        self.actor_fk = actor_fk
        self.actor_ondelete = normalized_actor_ondelete
        self.transaction_fk = transaction_fk
        self.disable_roles = normalized_disable_roles

        self.get_actor_id = actor_id_getter
        self.get_client_addr = client_address_getter
        self.get_metadata = metadata_getter
        self._transaction_context_var: ContextVar[_TransactionContext | None] = (
            ContextVar(f"pg_audit_tx_ctx_{id(self)}", default=None)
        )

        self.options = kw
        self._app_ref: ref[Flask] | None = None
        self._db_ref: ref[SQLAlchemy] | None = None
        self._activity_cls: t.Any = None
        self._transaction_cls: t.Any = None
        self._resolved_default_schema: str | None = None
        self._metadata_states: WeakKeyDictionary[sa.MetaData, ref[_DatabaseState]] = (
            WeakKeyDictionary()
        )
        self._registry_states: WeakKeyDictionary[orm.registry, ref[_DatabaseState]] = (
            WeakKeyDictionary()
        )
        self._app_states: WeakKeyDictionary[Flask, ref[_DatabaseState]] = (
            WeakKeyDictionary()
        )
        self._pool_states: WeakKeyDictionary[sa.Pool, ref[_DatabaseState]] = (
            WeakKeyDictionary()
        )
        self._initializing_state: _DatabaseState | None = None
        self._verified_engines: WeakSet[sa.Engine] = WeakSet()
        # Open database transactions in which auditing was disabled at some point.
        self._disabled_transactions: WeakSet[sa.Transaction] = WeakSet()
        # Those of them in which it has not been enabled again since.
        self._paused_transactions: WeakSet[sa.Transaction] = WeakSet()
        # Those of the first in which a textual ROLLBACK or COMMIT may have changed that.
        self._unsynced_transactions: WeakSet[sa.Transaction] = WeakSet()
        # Those in AUTOCOMMIT mode in which it was disabled after an explicit BEGIN.
        self._explicit_transactions: WeakSet[sa.Transaction] = WeakSet()
        self._warned_autocommit_pools: WeakSet[sa.Pool] = WeakSet()
        self._warned_missing_engines: WeakSet[sa.Engine] = WeakSet()
        self._warned_unmigrated_engines: WeakSet[sa.Engine] = WeakSet()
        self._session_transactions: WeakKeyDictionary[
            sa.Transaction, _SessionTransaction
        ] = WeakKeyDictionary()
        # The sessions that have used each connection, the latest one last.
        self._connection_sessions: WeakKeyDictionary[
            sa.Connection, WeakKeyDictionary[orm.Session, None]
        ] = WeakKeyDictionary()
        # By transaction table, keep_previous, explicit_actor, explicit_addr.
        self._context_statements: dict[tuple[t.Any, bool, bool, bool], sa.Select] = {}
        # The latest flush of each session, and its (values, flags) once known.
        self._flush_values: WeakKeyDictionary[
            orm.Session,
            tuple[ref[t.Any], tuple[dict[str, t.Any], tuple[bool, bool, bool]] | None],
        ] = WeakKeyDictionary()

    def _validate_server_version(self, raw_version: t.Any) -> None:
        try:
            version = int(raw_version)
        except (TypeError, ValueError):
            logger.warning(
                "Could not parse PostgreSQL server_version_num %r; skipping version check",
                raw_version,
            )
            return
        if version < MIN_POSTGRES_SERVER_VERSION_NUM:
            raise ImproperlyConfigured(
                "PostgreSQL 14 or newer is required; the server reports "
                f"server_version_num {version}. Upgrade PostgreSQL before "
                "using PostgreSQLAudit."
            )

    def _probe_database(
        self, app: Flask, db: SQLAlchemy, *, has_override: bool = False
    ) -> tuple[str | None, t.Any]:
        try:
            schema, version = _run_in_app_context(app, lambda: _probe_server(db))
        except (SQLAlchemyError, OSError, RuntimeError) as exc:
            if has_override:
                logger.warning(
                    "Could not inspect PostgreSQL database; using "
                    "the default_schema override and skipping the server "
                    "version check: %s",
                    exc,
                )
            else:
                logger.warning(
                    "Could not inspect PostgreSQL database; using "
                    "public as the default schema and skipping the server "
                    "version check. Pass default_schema= explicitly if the "
                    "default schema is not public: %s",
                    exc,
                )
            return None, None
        if isinstance(schema, str) and schema:
            if '"' in schema or "\\" in schema:
                if not has_override:
                    logger.warning(
                        "current_schema() returned unsupported schema %r containing "
                        "double quotes or backslashes; falling back to public",
                        schema,
                    )
                schema = None
        elif not has_override:
            logger.warning(
                "current_schema() returned no schema; falling back to public. "
                "Pass default_schema= explicitly if the default schema is not public"
            )
        return schema, version

    @property
    def _app(self) -> Flask | None:
        return None if self._app_ref is None else self._app_ref()

    @_app.setter
    def _app(self, value: Flask | None) -> None:
        self._app_ref = None if value is None else ref(value)

    @property
    def _db(self) -> SQLAlchemy | None:
        return None if self._db_ref is None else self._db_ref()

    @_db.setter
    def _db(self, value: SQLAlchemy | None) -> None:
        self._db_ref = None if value is None else ref(value)

    def _own_states(self) -> list[_DatabaseState]:
        return [state for state in _database_states.values() if state.audit is self]

    def _active_state(self) -> _DatabaseState | None:
        if self._initializing_state is not None:
            return self._initializing_state
        if has_app_context():
            getter = getattr(current_app, "_get_current_object", None)
            try:
                app_obj = getter() if callable(getter) else None
            except RuntimeError:
                app_obj = None
            if isinstance(app_obj, Flask):
                state_ref = self._app_states.get(app_obj)
                state = state_ref() if state_ref is not None else None
                if state is not None and state.audit is self:
                    return state
        if self._db is not None:
            state = _database_states.get(self._db)
            if state is not None and state.audit is self:
                return state
        return None

    def _state_for_registry(
        self, registry: orm.registry | None
    ) -> _DatabaseState | None:
        if registry is None:
            return None
        state_ref = self._registry_states.get(registry)
        state = state_ref() if state_ref is not None else None
        if state is not None and state.audit is self:
            return state
        return None

    def _state_for_metadata(
        self, metadata: sa.MetaData | None
    ) -> _DatabaseState | None:
        if metadata is not None:
            state_ref = self._metadata_states.get(metadata)
            state = state_ref() if state_ref is not None else None
            if state is not None and state.audit is self:
                return state
            matches = [
                candidate
                for candidate in self._own_states()
                if candidate.activity_cls.__table__.key in metadata.tables
                and candidate.transaction_cls.__table__.key in metadata.tables
            ]
            if len(matches) == 1:
                return matches[0]
        own = self._own_states()
        if len(own) == 1:
            return own[0]
        return self._active_state()

    def _state_for_session(
        self,
        session: orm.Session | None,
        connection: sa.Connection | None = None,
    ) -> _DatabaseState | None:
        if session is not None:
            db = getattr(session, "_db", None)
            if isinstance(db, SQLAlchemy):
                state = _database_states.get(db)
                if state is not None and state.audit is self:
                    return state
        own = self._own_states()
        if len(own) <= 1:
            return own[0] if own else self._active_state()

        engine: sa.Engine | None = None
        if connection is not None:
            engine = connection.engine
        elif session is not None:
            bind = getattr(session, "bind", None)
            if bind is not None:
                engine = bind.engine
            else:
                open_conns = _open_connections(session)
                if open_conns:
                    engine = next(iter(open_conns)).engine
                else:
                    with suppress(UnboundExecutionError):
                        engine = session.get_bind().engine

        if engine is not None:
            for candidate in own:
                if _db_owns_engine(candidate.db, engine):
                    return candidate
            pool = getattr(engine, "pool", None)
            if pool is not None:
                cached_ref = self._pool_states.get(pool)
                cached = cached_ref() if cached_ref is not None else None
                if cached is not None and cached in own:
                    return cached

        if session is not None:
            matched: set[_DatabaseState] = set()
            for obj in (
                *session.new,
                *session.dirty,
                *session.deleted,
                *session.identity_map.values(),
            ):
                registry = getattr(type(obj), "registry", None)
                candidate = self._state_for_registry(registry)
                if candidate is not None and candidate in own:
                    matched.add(candidate)
            if len(matched) == 1:
                return next(iter(matched))

        if connection is not None and isinstance(connection, sa.Connection):
            for candidate in own:
                if (
                    self._fetch_transaction_column_type(connection, state=candidate)
                    is not None
                ):
                    pool = getattr(connection.engine, "pool", None)
                    if pool is not None and not _is_alembic_context_active():
                        self._pool_states[pool] = ref(candidate)
                    return candidate

        return self._active_state()

    def _probe_connection(
        self,
        connection: sa.Connection,
        *,
        has_override: bool = False,
        check_version: bool = True,
    ) -> tuple[str | None, t.Any]:
        version: t.Any = None
        if check_version:
            version = connection.scalar(
                sa.text("SHOW server_version_num"), execution_options=_NOT_STREAMED
            )
            if isinstance(version, (int, str)) and not isinstance(version, bool):
                self._validate_server_version(version)
            else:
                version = None
        schema = connection.scalar(
            sa.text("SELECT current_schema()"), execution_options=_NOT_STREAMED
        )
        if isinstance(schema, str) and schema:
            if '"' in schema or "\\" in schema:
                if not has_override:
                    logger.warning(
                        "current_schema() returned unsupported schema %r containing "
                        "double quotes or backslashes; falling back to public",
                        schema,
                    )
                schema = None
        elif not has_override and not isinstance(schema, bool):
            logger.warning(
                "current_schema() returned no schema; falling back to public. "
                "Pass default_schema= explicitly if the default schema is not public"
            )
            schema = None
        else:
            schema = None
        return schema, version

    def _validate_default_schema_alignment(
        self,
        connection: sa.Connection,
        state: _DatabaseState | None = None,
    ) -> None:
        if self.schema_name is not None or self._default_schema_override is None:
            return
        if state is not None and state.metadata_schema is not None:
            return
        current_schema = connection.scalar(
            sa.text("SELECT current_schema()"), execution_options=_NOT_STREAMED
        )
        if not isinstance(current_schema, str) or not current_schema:
            return
        if current_schema == self._default_schema_override:
            return
        exists = connection.scalar(
            sa.text(
                "SELECT TRUE FROM pg_catalog.pg_class AS c "
                "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
                "WHERE n.nspname = :schema AND c.relname = 'pga_activity' "
                "AND c.relkind IN ('r', 'p')"
            ),
            {"schema": self._default_schema_override},
            execution_options=_NOT_STREAMED,
        )
        if not exists:
            raise ImproperlyConfigured(
                f"default_schema={self._default_schema_override!r} does not match "
                f"the connection's current_schema() {current_schema!r}, and "
                f"pga_activity does not exist in {self._default_schema_override!r}. "
                "When schema_name is not set, audit tables are created in "
                "current_schema(), which would split them from the audit functions. "
                "Unset default_schema to use current_schema(), or set schema_name "
                "to a dedicated schema outside search_path."
            )

    def _sync_state_schema(
        self,
        state: _DatabaseState,
        *,
        audit_schema: str,
        default_schema: str,
    ) -> None:
        inject_model_metadata(state.pg_audit_classes, schema=audit_schema)
        if state.entities_initialized and (
            state.entities_schema != audit_schema
            or state.entities_default_schema != default_schema
        ):
            unregister_entities(state.pg_audit_entities)
            state.pg_audit_entities = OrderedSet()
            setup_db(self, state=state)
            state.entities_schema = audit_schema
            state.entities_default_schema = default_schema
            state.entities_key = (
                audit_schema,
                repr(sorted(self.options.items())),
                self.disable_roles,
            )
            if state is self._active_state():
                self.pg_audit_entities = state.pg_audit_entities

    def _apply_resolved_default_schema(
        self, state: _DatabaseState | None, schema: str
    ) -> None:
        if state is not None:
            with state.schema_lock:
                if state.default_schema_resolved:
                    return
                prev_resolved = state.resolved_default_schema
                prev_schema = state.schema_name
                state.resolved_default_schema = schema
                if self.schema_name is None and state.metadata_schema is None:
                    state.schema_name = schema
                audit_schema = self.schema_name or state.metadata_schema or schema
                try:
                    self._sync_state_schema(
                        state, audit_schema=audit_schema, default_schema=schema
                    )
                except Exception:
                    state.resolved_default_schema = prev_resolved
                    state.schema_name = prev_schema
                    raise
                state.default_schema_resolved = True
        if state is None or state is self._active_state():
            self._resolved_default_schema = schema

    def _ensure_state_resolved_on_connection(
        self,
        connection: sa.Connection,
        state: _DatabaseState | None = None,
    ) -> None:
        if not isinstance(connection, sa.Connection):
            return
        if state is None:
            state = self._active_state()
        if connection.engine not in self._verified_engines:
            raw_version = connection.scalar(
                sa.text("SHOW server_version_num"), execution_options=_NOT_STREAMED
            )
            if isinstance(raw_version, (int, str)) and not isinstance(
                raw_version, bool
            ):
                self._validate_server_version(raw_version)
        self._validate_default_schema_alignment(connection, state=state)
        if self._default_schema_override is not None:
            return
        if state is not None and state.default_schema_resolved:
            return
        schema, _ = self._probe_connection(
            connection,
            has_override=False,
            check_version=False,
        )
        if schema is not None:
            self._apply_resolved_default_schema(state, schema)

    def _fetch_default_schema(self, app: Flask, db: SQLAlchemy) -> str | None:
        schema, version = self._probe_database(app, db)
        if version is not None:
            self._validate_server_version(version)
        return schema

    def _transaction_bind(
        self, session: orm.Session, state: _DatabaseState | None = None
    ) -> sa.Connection | sa.Engine | None:
        if state is None:
            state = self._state_for_session(session)
        transaction_cls = (
            state.transaction_cls if state is not None else self.Transaction
        )
        try:
            # get_bind() overrides expect a mapper, not a class.
            return session.get_bind(mapper=transaction_cls.__mapper__)
        except UnboundExecutionError:
            return None

    def _fetch_transaction_column_type(
        self, connection: sa.Connection, state: _DatabaseState | None = None
    ) -> str | None:
        transaction_cls = (
            state.transaction_cls if state is not None else self.Transaction
        )
        table = transaction_cls.__table__
        return connection.execute(
            sa.text(
                """
                SELECT t.typname
                FROM pg_catalog.pg_class AS c
                JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
                JOIN pg_catalog.pg_attribute AS a ON a.attrelid = c.oid
                JOIN pg_catalog.pg_type AS t ON t.oid = a.atttypid
                WHERE c.relname = :name
                  AND CASE
                      WHEN CAST(:schema AS text) IS NULL
                          THEN pg_catalog.pg_table_is_visible(c.oid)
                      ELSE n.nspname = :schema
                  END
                  AND a.attname = 'native_transaction_id'
                  AND NOT a.attisdropped
                """
            ),
            {"name": table.name, "schema": table.schema},
            execution_options=_NOT_STREAMED,
        ).scalar()

    def _check_transaction_table(
        self,
        connection: sa.Connection,
        current: _SessionTransaction | None = None,
        *,
        session: orm.Session | None = None,
        sql: str | None = None,
        state: _DatabaseState | None = None,
    ) -> bool:
        """Return whether a write on a connection can record its transaction.

        If the column has the old type, this only fails for statements that name an
        audited table, or if ``sql`` is not given.
        """
        if state is None:
            state = self._state_for_session(session, connection)
        transaction_cls = (
            state.transaction_cls if state is not None else self.Transaction
        )
        audit_classes = (
            state.pg_audit_classes
            if state is not None
            else getattr(self, "pg_audit_classes", ())
        )
        engine = connection.engine
        # A migration can create, alter or drop the table between two writes, so the
        # result of an earlier transaction says nothing about the next one.
        is_migrating = _is_alembic_context_active()
        if engine in self._verified_engines and not is_migrating:
            return True
        if current is not None and current.is_checked:
            type_name = current.column_type
        else:
            if not is_migrating:
                raw_version = connection.execute(
                    sa.text("SHOW server_version_num"), execution_options=_NOT_STREAMED
                ).scalar()
                self._validate_server_version(raw_version)
                bind = (
                    None
                    if session is None
                    else self._transaction_bind(session, state=state)
                )
                is_audit_bind = session is None or (
                    bind is not None
                    and getattr(bind.engine, "pool", bind.engine)
                    is getattr(engine, "pool", engine)
                )
                if is_audit_bind and (state is None or _is_audit_engine(state, engine)):
                    self._validate_default_schema_alignment(connection, state=state)
            type_name = self._fetch_transaction_column_type(connection, state=state)
            if current is not None:
                current.column_type = type_name
                current.is_checked = True
        if is_migrating:
            # Revisions older than the audit tables, or than their xid8 columns, are
            # expected here. They cannot record an actor, but must not fail.
            return type_name == "xid8"
        relname = _qualified_table_name(transaction_cls.__table__)
        if type_name is None:
            # Other databases of the session do not need the table.
            bind = (
                None
                if session is None
                else self._transaction_bind(session, state=state)
            )
            if (
                engine not in self._warned_missing_engines
                and bind is not None
                and bind.engine is engine
            ):
                logger.warning(
                    "Could not find %s.native_transaction_id; skipping the xid8 "
                    "type check and the actor of audited changes",
                    relname,
                )
                self._warned_missing_engines.add(engine)
            return False
        if type_name != "xid8":
            if sql is None or any(
                table.name in sql
                for cls in audit_classes
                for table in sa.inspect(cls).tables
            ):
                raise ImproperlyConfigured(
                    f"{relname}.native_transaction_id has type {type_name!r}, "
                    "but xid8 is required. Run the generated bigint-to-xid8 "
                    "migration before deploying this version; see the README "
                    "section 'Upgrading to 1.2.0 or later?'."
                )
            if engine not in self._warned_unmigrated_engines:
                logger.warning(
                    "%s.native_transaction_id has type %r instead of xid8; writes to "
                    "audited tables fail until the generated bigint-to-xid8 "
                    "migration has run, and changes that other writes cause in "
                    "audited tables may be recorded without a transaction",
                    relname,
                    type_name,
                )
                self._warned_unmigrated_engines.add(engine)
            return False
        self._verified_engines.add(engine)
        return True

    def _resolve_default_schema_for_state(
        self,
        state: _DatabaseState | None = None,
        *,
        probe: bool = True,
    ) -> str:
        if state is None:
            state = self._active_state()
        if self._default_schema_override is not None:
            return self._default_schema_override
        if state is not None:
            if (
                state.default_schema_resolved
                and state.resolved_default_schema is not None
            ):
                return state.resolved_default_schema
            if not probe:
                return state.resolved_default_schema or "public"
            state_app, state_db = state.app, state.db
            if state_app is None or state_db is None:
                return "public"
            schema, version = self._probe_database(state_app, state_db)
            if version is not None:
                self._validate_server_version(version)
            if schema is not None or version is not None:
                resolved = schema or "public"
                self._apply_resolved_default_schema(state, resolved)
                return resolved
            return "public"
        if self._resolved_default_schema is not None:
            return self._resolved_default_schema
        if probe and self._app is not None and self._db is not None:
            schema, version = self._probe_database(self._app, self._db)
            if version is not None:
                self._validate_server_version(version)
            if schema is not None or version is not None:
                self._resolved_default_schema = schema or "public"
                return self._resolved_default_schema
        return "public"

    def _resolve_default_schema(self) -> str:
        return self._resolve_default_schema_for_state(self._active_state(), probe=True)

    def _audit_schema_name(
        self,
        *,
        state: _DatabaseState | None = None,
        probe: bool = True,
    ) -> str:
        resolved_state = state if state is not None else self._active_state()
        if self.schema_name is not None:
            return self.schema_name
        if resolved_state is not None and resolved_state.metadata_schema is not None:
            return resolved_state.metadata_schema
        if state is None and probe:
            return self._resolve_default_schema()
        return self._resolve_default_schema_for_state(resolved_state, probe=probe)

    def _resolve_table_schema(
        self,
        table: sa.Table,
        *,
        state: _DatabaseState | None = None,
        probe: bool = True,
    ) -> str:
        if table.schema:
            return table.schema
        if state is None and probe:
            return self._resolve_default_schema()
        return self._resolve_default_schema_for_state(state, probe=probe)

    def _trigger_when_clause(self, schema_prefix: str) -> str:
        if self.disable_roles is None:
            return f"WHEN ({schema_prefix}get_setting('flask_pga.enable_audit', 'true')::bool)\n"
        if not self.disable_roles:
            return ""
        roles_sql = ", ".join(quote_sql_literal(role) for role in self.disable_roles)
        return (
            f"WHEN ({schema_prefix}get_setting('flask_pga.enable_audit', 'true')::bool "
            f"OR NOT (current_user = ANY (ARRAY[{roles_sql}]::name[])))\n"
        )

    def _context_for_state(
        self,
        state: _DatabaseState | None = None,
        *,
        probe: bool = True,
    ) -> dict[str, t.Any]:
        schema_name = self._audit_schema_name(state=state, probe=probe)
        schema_prefix = f"{quote_identifier(schema_name, schema=True)}."
        ctx = {
            "schema_name": schema_name,
            "schema_prefix": schema_prefix,
            "trigger_when": self._trigger_when_clause(schema_prefix),
        }
        if self.options.get("jsonb_subtract_verbose"):
            ctx["jsonb_subtract_join_type"] = "FULL"
        return ctx

    @property
    def context(self):
        return self._context_for_state(self._active_state())

    @property
    def func(self) -> "_FunctionGenerator":
        schema_name = self._audit_schema_name()
        if schema_name and schema_name != "public":
            return t.cast("_FunctionGenerator", _AuditFunctionNamespace(schema_name))
        return sa.func

    def _disable_connection(
        self, connection: sa.Connection, session: orm.Session | None = None
    ) -> None:
        if (
            connection.dialect.name != "postgresql"
            or connection.closed
            or connection.invalidated
        ):
            return
        if session is not None:
            # Also if the statement below fails: once the transaction is rolled back,
            # another session on the connection must not be audited either.
            disabled = _pg_audit_disabled_sessions.get()
            if disabled is not None and session in disabled.counts:
                connections = disabled.connections.setdefault(session, [])
                if connection not in connections:
                    connections.append(connection)
        has_autocommit = _has_autocommit(connection)
        if has_autocommit:
            # SET LOCAL would end with the statement, or with an explicit transaction.
            # Undo this when the transaction of the sa.Connection ends.
            connection.info[_DISABLED_IN_AUTOCOMMIT] = True
            for event_name, handler in (
                ("commit", self._enable_after_commit),
                ("rollback", _enable_after_rollback),
            ):
                if not event.contains(connection, event_name, handler):
                    event.listen(connection, event_name, handler)
            connection.execute(
                sa.text("SET flask_pga.enable_audit = 'false'"),
                execution_options=_NOT_STREAMED,
            )
        else:
            connection.execute(
                self.set_local("'false'"), execution_options=_NOT_STREAMED
            )
        transaction = connection.get_transaction()
        if transaction is not None:
            self._disabled_transactions.add(transaction)
            self._paused_transactions.add(transaction)
            self._unsynced_transactions.discard(transaction)
            if has_autocommit and not _is_idle(connection.connection.dbapi_connection):
                self._explicit_transactions.add(transaction)
            else:
                self._explicit_transactions.discard(transaction)

    def _enable_after_commit(self, connection: sa.Connection) -> None:
        if not _is_disabled_in_autocommit(connection):
            return
        if not _is_idle(connection.connection.dbapi_connection):
            # psycopg2 commits only a transaction that it began itself. An error must
            # reach the application, because its writes are lost then.
            try:
                connection.exec_driver_sql("COMMIT", execution_options=_NOT_STREAMED)
            finally:
                # SQLAlchemy reports no rollback after a failed commit.
                _enable_in_autocommit(connection)
        else:
            _enable_in_autocommit(connection)

    def _disable_open_connections(self, session: orm.Session) -> None:
        self._disable_connections(_open_connections(session), session)

    def _disable_connections(
        self, connections: t.Iterable[sa.Connection], session: orm.Session | None
    ) -> None:
        errors: list[SQLAlchemyError] = []
        for connection in connections:
            try:
                self._disable_connection(connection, session)
            except (DBAPIError, PendingRollbackError) as exc:
                # A failed transaction accepts no writes. Rolling it back gets here
                # again for a savepoint, or to after_begin otherwise.
                if isinstance(exc, DBAPIError) and (
                    _sqlstate(exc) != _IN_FAILED_TRANSACTION
                ):
                    errors.append(exc)
        _raise_first(errors)

    def _held_connections(self) -> list[sa.Connection]:
        """Return the connections of all open ``disable()`` blocks."""
        disabled = _pg_audit_disabled_sessions.get()
        if disabled is None:
            return []
        return [c for connections in disabled.connections.values() for c in connections]

    def _restore_connections(self, connections: t.Iterable[sa.Connection]) -> None:
        """Enable connections again where a savepoint may have kept them disabled.

        Rolling back a savepoint restores the setting from when it was created,
        which may have been inside a ``disable()`` block that has ended since.
        """
        in_use = self._held_connections()
        self._enable_connections(
            [
                connection
                for connection in connections
                if (
                    connection.get_transaction() in self._disabled_transactions
                    or _is_disabled_in_autocommit(connection)
                )
                and connection not in in_use
            ]
        )

    def _enable_connections(self, connections: list[sa.Connection]) -> None:
        errors: list[SQLAlchemyError] = []
        for connection in connections:
            if _is_disabled_in_autocommit(connection):
                # The setting belongs to the connection, not to a transaction.
                _enable_in_autocommit(connection)
            elif (
                connection.closed
                or connection.invalidated
                or not connection.in_transaction()
            ):
                # A closed or invalidated connection has no transaction left
                # to re-enable; rolling back also undoes SET LOCAL false.
                continue
            else:
                try:
                    connection.execute(
                        self.set_local("'true'"), execution_options=_NOT_STREAMED
                    )
                except (DBAPIError, InvalidRequestError) as exc:
                    # A failed transaction must be rolled back, which also undoes
                    # SET LOCAL false; do not block restoring the other connections.
                    # In a savepoint that has ended, the next write does this instead.
                    if _makes_transaction_fail(exc):
                        errors.append(exc)
                    continue
            transaction = connection.get_transaction()
            # Rolling back an explicit transaction can still undo the reset.
            if transaction is not None and not _is_disabled_in_autocommit(connection):
                self._paused_transactions.discard(transaction)
                self._unsynced_transactions.discard(transaction)
        _raise_first(errors)

    def _sync_connections(
        self,
        session: orm.Session | None,
        connections: t.Collection[sa.Connection],
    ) -> None:
        """Apply a change of ``pg_audit_enabled`` to transactions that are open.

        Also repeat the setting where something else has ended or undone it. Without a
        session, this only switches auditing on again.
        """
        is_disabled = session is not None and not self._is_enabled_for_session(session)
        # Another session that uses the connection may be in a disable() block.
        held = self._held_connections()
        switch_off: list[sa.Connection] = []
        switch_on: list[sa.Connection] = []
        for connection in connections:
            if connection.closed or connection.invalidated:
                continue
            transaction = connection.get_transaction()
            is_paused = transaction in self._paused_transactions
            if is_disabled or connection in held:
                if (
                    not is_paused
                    or self._is_unsynced(connection)
                    # An explicit transaction may have changed the setting.
                    or _has_autocommit(connection)
                ):
                    switch_off.append(connection)
            elif _pg_audit_enabled.get() and (
                is_paused or transaction in self._unsynced_transactions
            ):
                switch_on.append(connection)
        self._disable_connections(switch_off, session)
        self._restore_connections(switch_on)

    def _is_unsynced(self, connection: sa.Connection) -> bool:
        """Return whether PostgreSQL may have another setting than was sent last."""
        transaction = connection.get_transaction()
        return transaction in self._unsynced_transactions or (
            transaction in self._paused_transactions
            and not connection.closed
            and not connection.invalidated
            and (
                transaction in self._explicit_transactions
                or not _has_autocommit(connection)
            )
            # The driver has ended the transaction, which can undo the setting.
            and _is_idle(connection.connection.dbapi_connection)
        )

    @contextmanager
    def disable(self, session: orm.Session | orm.scoped_session[t.Any]):
        """Disable auditing for the given session.

        Only the connections of this session are switched off. Sessions on other
        connections keep auditing enabled, including transactions already open or
        started inside the block. A session that shares a connection with this one
        is not audited either, although ``is_enabled_for()`` returns ``True`` for
        it, because PostgreSQL only knows the connection. A ``scoped_session`` is resolved once on entry, so a new
        session created after ``remove()`` inside the block is not covered.
        While any ``disable()`` block is active in the current context,
        ``pg_audit_enabled`` reports ``False`` even though other sessions are
        still audited.
        """
        actual_session = _resolve_session(session)
        disabled = _pg_audit_disabled_sessions.get()
        token: Token[_DisabledSessions | None] | None = None
        if disabled is None:
            disabled = _DisabledSessions()
            token = _pg_audit_disabled_sessions.set(disabled)
        disabled.counts[actual_session] = disabled.counts.get(actual_session, 0) + 1
        has_failed = True
        try:
            bind = self._transaction_bind(actual_session)
            if isinstance(bind, sa.Connection):
                # Cover statements that are executed on this connection directly.
                # After a failed flush, after_begin does this once it is rolled back.
                with suppress(PendingRollbackError):
                    actual_session.connection(bind_arguments={"bind": bind})
            # after_begin covers connections the session starts using later.
            self._disable_open_connections(actual_session)
            yield
            has_failed = False
        finally:
            try:
                remaining = disabled.counts[actual_session] - 1
                if remaining:
                    disabled.counts[actual_session] = remaining
                else:
                    disabled.counts.pop(actual_session, None)
                    connections = disabled.connections.pop(actual_session, [])
                    # Otherwise _sync_connections() does this once the flag is set again.
                    if self._is_enabled_for_session(actual_session):
                        self._restore_connections(connections)
            except DBAPIError as exc:
                if not has_failed:
                    raise
                # Do not replace the error of the block.
                logger.warning("Auditing could not be switched on again: %s", exc)
            finally:
                if not disabled.counts and token is not None:
                    _pg_audit_disabled_sessions.reset(token)

    def set_local(self, value: t.Any, var: str = "enable_audit"):
        return sa.text(f"SET LOCAL flask_pga.{var} = {value}")

    def render_tmpl(self, tmpl_name: str, **kwargs):
        return load_template(tmpl_name).substitute(**self.context)

    def receive_do_orm_execute(self, orm_execute_state: orm.ORMExecuteState):
        statement = getattr(orm_execute_state, "statement", None)
        if not (
            orm_execute_state.is_insert
            or orm_execute_state.is_update
            or orm_execute_state.is_delete
            or (statement is not None and _is_dml_statement(statement))
        ):
            return
        audit_mappers = [
            mapper
            for mapper in orm_execute_state.all_mappers
            if issubclass(mapper.class_, Audit)
        ]
        for mapper in audit_mappers:
            _validate_audit_args(mapper.class_, mapper)
        session = orm_execute_state.session
        self._sync_connections(session, _open_connections(session))
        self._follow_connections(session)

    def receive_before_flush(self, session: orm.Session, flush_context, instances):
        modified = is_session_modified(session)
        if not (modified or session.new or session.deleted or session.dirty):
            return
        self._sync_connections(session, _open_connections(session))
        self._follow_connections(session)
        # Ask for the actor once per flush, and before it, because the getter may use
        # the session. Other databases may not be audited, so they are asked for later.
        cached = None
        bind = self._transaction_bind(session)
        if (
            bind is not None
            and bind.engine in self._verified_engines
            and (
                self._is_enabled_for_session(session) or self.disable_roles is not None
            )
            and _audit_of(session) in (None, self)
        ):
            cached = self._actor_context_values()
        self._flush_values[session] = ref(flush_context), cached

    def receive_after_flush(self, session: orm.Session, flush_context):
        self._flush_values.pop(session, None)

    def receive_after_begin(self, session: orm.Session, transaction, connection):
        if (
            self._is_enabled_for_session(session)
            and connection not in self._held_connections()
        ):
            self._restore_connections([connection])
        else:
            self._disable_connections([connection], session)
        self._follow_connection(session, connection)

    def receive_after_soft_rollback(self, session: orm.Session, transaction):
        # The flush that failed.
        self._flush_values.pop(session, None)
        if not (session.in_transaction() and session.is_active):
            self._keep_disabled(session)
        elif not self._is_enabled_for_session(session):
            self._disable_open_connections(session)
        else:
            try:
                self._keep_disabled(session)
            finally:
                self._restore_connections(_open_connections(session))

    def receive_after_transaction_end(self, session: orm.Session, transaction):
        if transaction.parent is None:
            self._keep_disabled(session)

    def _keep_disabled(self, session: orm.Session) -> None:
        """Repeat the setting where a session may have undone it for another one.

        They can share a connection of which one is in a ``disable()`` block. Rolling back
        a savepoint, also the one with which a session joins the transaction of the
        connection, restores the setting from before it.
        """
        errors: list[SQLAlchemyError] = []
        for connection in self._held_connections():
            if (
                session not in self._connection_sessions.get(connection, ())
                or connection.closed
                or not connection.in_transaction()
            ):
                continue
            transaction = connection.get_transaction()
            try:
                self._disable_connection(connection)
            except (DBAPIError, InvalidRequestError) as exc:
                # The connection may be lost, and ending a session must not fail for
                # that. If it can be used again, the next write repeats the setting.
                if transaction is not None:
                    self._unsynced_transactions.add(transaction)
                if _makes_transaction_fail(exc):
                    errors.append(exc)
        _raise_first(errors)

    def _follow_connections(self, session: orm.Session) -> None:
        for connection in _open_connections(session):
            self._follow_connection(session, connection)

    def _follow_connection(
        self, session: orm.Session, connection: sa.Connection
    ) -> None:
        """Send the actor before the first statement of the transaction that may write.

        Not at once: the actor getter may need the session, which cannot be used while
        it begins a transaction. It would also be too early for SET TRANSACTION, and
        transactions that only read do not need an actor.
        """
        if (
            connection.dialect.name != "postgresql"
            or connection.closed
            or connection.invalidated
        ):
            return
        sessions = self._connection_sessions.get(connection)
        if sessions is None:
            sessions = self._connection_sessions[connection] = WeakKeyDictionary()
            event.listen(
                connection, "before_cursor_execute", self.receive_before_cursor_execute
            )
        sessions.pop(session, None)
        sessions[session] = None

    def _session_of(self, connection: sa.Connection) -> orm.Session | None:
        """Return the session that uses a connection now.

        It may have ended since, while the caller still uses the connection. Or the caller
        may have begun another transaction on it, which SQLAlchemy does not report.
        """
        for session in reversed(list(self._connection_sessions.get(connection, ()))):
            if connection in _open_connections(session):
                return session
        return None

    def receive_before_cursor_execute(
        self,
        connection: sa.Connection,
        cursor: t.Any,
        statement: str,
        parameters: t.Any,
        context: t.Any,
        executemany: bool,
    ) -> None:
        transaction = connection.get_transaction()
        if transaction is None:
            return
        current = self._session_transaction(transaction)
        if current.is_sending:
            return
        # The driver, or a textual COMMIT, may have ended the transaction. Any statement
        # begins the next one, so a later write could not tell.
        if current.sent is not None and _is_idle(
            connection.connection.dbapi_connection
        ):
            current.sent = None
        if transaction in self._paused_transactions and self._is_unsynced(connection):
            self._unsynced_transactions.add(transaction)
        is_dml = bool(
            context is not None
            and (context.isinsert or context.isupdate or context.isdelete)
        )
        is_ended = not is_dml and _ends_settings(statement)
        # It may change the audit tables or the trigger function.
        is_ddl = not is_dml and _DDL_KEYWORD.search(statement) is not None
        if (is_dml or _may_write(statement)) and not self._is_audit_table_dml(context):
            # The statements and the getter in here may execute statements themselves.
            current.is_sending = True
            try:
                current.sent = self._prepare_write(
                    connection, transaction, current, statement, is_dml=is_dml
                )
            finally:
                current.is_sending = False
        if is_ended or is_ddl:
            current.sent = None
        if is_ddl:
            current.is_checked = False
        if is_ended and transaction in self._disabled_transactions:
            self._unsynced_transactions.add(transaction)

    def _session_transaction(self, transaction: sa.Transaction) -> _SessionTransaction:
        current = self._session_transactions.get(transaction)
        if current is None:
            current = self._session_transactions[transaction] = _SessionTransaction()
        return current

    def _prepare_write(
        self,
        connection: sa.Connection,
        transaction: sa.Transaction,
        current: _SessionTransaction,
        statement: str,
        *,
        is_dml: bool,
    ) -> dict[str, t.Any] | None:
        """Send what the trigger needs, and return the actor if it will stay known."""
        session = self._session_of(connection)
        is_enabled = (
            session is None or self._is_enabled_for_session(session)
        ) and connection not in self._held_connections()
        # Direct and bulk writes have no other event that does this.
        if is_enabled == (transaction in self._paused_transactions) or (
            self._is_unsynced(connection)
        ):
            self._sync_connections(session, [connection])
        if session is None or (not is_enabled and self.disable_roles is None):
            return current.sent
        return self._send_actor(connection, session, current, statement, is_dml=is_dml)

    def _is_audit_table_dml(self, context: t.Any) -> bool:
        """Return whether a statement only changes the audit tables themselves."""
        compiled = getattr(context, "compiled", None)
        table = getattr(getattr(compiled, "statement", None), "table", None)
        if table is None:
            return False
        own = self._own_states()
        if own:
            return any(
                table == audit_table
                for state in own
                for audit_table in (
                    state.transaction_cls.__table__,
                    state.activity_cls.__table__,
                )
            )
        # Equal, because a table of an ORM statement can be a copy with annotations.
        return any(
            table == audit_table
            for audit_table in (self.Transaction.__table__, self.Activity.__table__)
        )

    @contextmanager
    def transaction_context(
        self,
        actor_id: t.Any = _UNSET,
        client_addr: t.Any = _UNSET,
        **extra_data: t.Any,
    ) -> t.Generator[None, None, None]:
        """Override actor, client address, and/or extra JSONB metadata for a block.

        Safe across threads and asyncio tasks (backed by a ``ContextVar``). Nested
        blocks inherit unspecified ``actor_id`` / ``client_addr`` values and merge
        ``extra_data`` keys on top of enclosing blocks and ``metadata_getter``.
        """
        if extra_data:
            # Fail fast if any keyword argument is not valid PostgreSQL jsonb.
            _serialize_extra_data(extra_data)
        outer = self._transaction_context_var.get()
        merged_actor = (
            actor_id
            if actor_id is not _UNSET
            else (outer.actor_id if outer is not None else _UNSET)
        )
        merged_addr = (
            client_addr
            if client_addr is not _UNSET
            else (outer.client_addr if outer is not None else _UNSET)
        )
        merged_extra = dict(outer.extra_data) if outer is not None else {}
        if extra_data:
            merged_extra.update(extra_data)
        token = self._transaction_context_var.set(
            _TransactionContext(
                actor_id=merged_actor,
                client_addr=merged_addr,
                extra_data=merged_extra,
            )
        )
        try:
            yield
        finally:
            self._transaction_context_var.reset(token)

    def _send_actor(
        self,
        connection: sa.Connection,
        session: orm.Session,
        current: _SessionTransaction,
        statement: str,
        *,
        is_dml: bool,
    ) -> dict[str, t.Any] | None:
        """Make the actor known to the trigger, and return it if it will stay known."""
        if _has_autocommit(connection) and _is_idle(
            connection.connection.dbapi_connection
        ):
            if is_dml or _is_dml_text(statement):
                self._warn_autocommit(connection)
            return None
        transaction = connection.get_transaction()
        if transaction is None:
            return None
        owner = _audit_of(session)
        if (
            owner is not None
            and owner is not self
            and owner._finds_its_tables(connection, transaction, session, statement)
        ):
            return None
        state = self._state_for_session(session, connection)
        if not self._check_transaction_table(
            connection, current, session=session, sql=statement, state=state
        ):
            return None
        if (
            owner is not self
            and _transaction_owners.setdefault(transaction, self) is not self
        ):
            return None
        values, flags = self._session_values(session)
        if values == current.sent and flags == current.sent_flags:
            return values
        keep_previous, explicit_actor, explicit_addr = flags
        has_source, has_extra_data = self._set_context(
            connection,
            values,
            keep_previous=keep_previous,
            explicit_actor=explicit_actor,
            explicit_addr=explicit_addr,
            state=state,
        )
        current.sent_flags = flags
        if has_source:
            return values
        if is_dml or _is_dml_text(statement):
            # The trigger function from before 1.4.0 does not know the settings.
            self._write_transaction(
                connection,
                values,
                has_source=False,
                has_extra_data=has_extra_data,
                state=state,
            )
            return values
        return None

    def _finds_its_tables(
        self,
        connection: sa.Connection,
        transaction: sa.Transaction,
        session: orm.Session,
        statement: str,
    ) -> bool:
        """Do the check of ``_send_actor()`` for another audit object."""
        current = self._session_transaction(transaction)
        was_sending = current.is_sending
        current.is_sending = True
        try:
            return self._check_transaction_table(
                connection, current, session=session, sql=statement
            )
        finally:
            current.is_sending = was_sending

    def _session_values(
        self, session: orm.Session
    ) -> tuple[dict[str, t.Any], tuple[bool, bool, bool]]:
        """Return ``(values, (keep_previous, explicit_actor, explicit_addr))``."""
        reference, cached = self._flush_values.get(session, (None, None))
        flush = None if reference is None else reference()
        # SQLAlchemy does not report the end of a flush that has not come this far.
        # bulk_save_objects() and others set _flushing too, but do not report a flush.
        is_flushing = getattr(flush, "transaction", None) is not None and getattr(
            session, "_flushing", True
        )
        if is_flushing and cached is not None:
            return cached
        # A query in the getter would otherwise write pending objects, without an actor.
        with session.no_autoflush:
            result = self._actor_context_values()
        if is_flushing and reference is not None:
            self._flush_values[session] = reference, result
        return result

    def _actor_context_values(
        self,
    ) -> tuple[dict[str, t.Any], tuple[bool, bool, bool]]:
        ctx = self._transaction_context_var.get()
        values = self._actor_values()
        explicit_actor = ctx is not None and ctx.actor_id is not _UNSET
        explicit_addr = ctx is not None and ctx.client_addr is not _UNSET
        keep_previous = values["actor_id"] is None and not explicit_actor
        return values, (keep_previous, explicit_actor, explicit_addr)

    def _actor_values(self) -> dict[str, t.Any]:
        ctx = self._transaction_context_var.get()
        if ctx is not None and ctx.actor_id is not _UNSET:
            actor_id = ctx.actor_id
        else:
            actor_id = self.get_actor_id()
        normalized_actor = None if actor_id == "" else actor_id
        if ctx is not None and ctx.client_addr is not _UNSET:
            client_addr = ctx.client_addr
            # When overriding only client_addr while an actor is logged in, record
            # the outer client_addr so a subsequent logout restores it instead of
            # keeping the block's override. Ignore getter failures here so an
            # explicit override still works outside a request.
            if ctx.actor_id is _UNSET and normalized_actor is not None:
                try:
                    outer_client_addr = self.get_client_addr()
                except Exception:  # noqa: BLE001
                    outer_client_addr = None
            else:
                outer_client_addr = None
        else:
            client_addr = self.get_client_addr()
            outer_client_addr = None

        merged_extra: dict[str, t.Any] = {}
        if self.get_metadata is not None:
            meta = self.get_metadata()
            if meta is not None:
                if not isinstance(meta, Mapping):
                    raise TypeError(
                        "metadata_getter must return a mapping or None; "
                        f"got {type(meta).__name__}"
                    )
                merged_extra.update(meta)
        if ctx is not None and ctx.extra_data:
            merged_extra.update(ctx.extra_data)
        extra_json = _serialize_extra_data(merged_extra) if merged_extra else None

        return {
            "client_addr": _normalize_client_addr(client_addr),
            "outer_client_addr": _normalize_client_addr(outer_client_addr),
            # The settings of PostgreSQL cannot tell an empty text from no value.
            "actor_id": normalized_actor,
            "extra_data": extra_json,
        }

    def _set_context(
        self,
        connection: sa.Connection,
        values: dict[str, t.Any],
        *,
        keep_previous: bool | None = None,
        explicit_actor: bool = False,
        explicit_addr: bool = False,
        state: _DatabaseState | None = None,
    ) -> tuple[bool, bool]:
        """Send the actor and metadata, returning ``(has_source, has_extra_data)``.

        PostgreSQL discards the settings at the end of the transaction, and restores
        the previous ones when a savepoint is rolled back.
        """
        transaction_cls = (
            state.transaction_cls if state is not None else self.Transaction
        )
        if keep_previous is None:
            keep_previous = values["actor_id"] is None and not explicit_actor
        key = (transaction_cls.__table__, keep_previous, explicit_actor, explicit_addr)
        statement = self._context_statements.get(key)
        if statement is None:
            statement = self._context_statements[key] = self._context_statement(*key)
        row = connection.execute(
            statement, values, execution_options=_UNTRANSLATED
        ).one()
        return bool(row[0]), bool(row[1])

    def _context_statement(
        self,
        table: t.Any,
        keep_previous: bool,
        explicit_actor: bool,
        explicit_addr: bool,
    ) -> sa.Select:
        def guc(name: str) -> sa.ColumnElement[str]:
            return sa.func.coalesce(
                sa.func.current_setting(f"flask_pga.{name}", True, type_=sa.Text), ""
            )

        def set_config(name: str, value: t.Any) -> sa.ColumnElement[str]:
            return sa.func.set_config(f"flask_pga.{name}", value, True, type_=sa.Text)

        def text(name: str) -> sa.ColumnElement[str]:
            value = sa.bindparam(name, type_=table.c[name].type)
            return sa.func.coalesce(sa.cast(value, sa.Text), "")

        extra_text = sa.func.coalesce(sa.bindparam("extra_data", type_=sa.Text), "")
        extra_setting = set_config("extra_data", extra_text)
        clear_saved = (
            set_config("_ctx_active", "")
            .concat(set_config("_saved_actor_id", ""))
            .concat(set_config("_saved_client_addr", ""))
            .concat(set_config("_saved_source", ""))
        )
        save_outer = (
            set_config("_saved_actor_id", guc("actor_id"))
            .concat(set_config("_saved_client_addr", guc("client_addr")))
            .concat(set_config("_saved_source", guc("source")))
            .concat(set_config("_ctx_active", "1"))
        )

        # Keep save/restore state in PostgreSQL transaction-local settings so
        # savepoint rollbacks and DDL cannot desynchronize it from the active GUCs.
        steps: list[sa.ColumnElement[str]]
        if explicit_actor:
            step1 = sa.case((guc("_ctx_active") != "1", save_outer), else_="")
            step2 = (
                set_config("actor_id", text("actor_id"))
                .concat(set_config("client_addr", text("client_addr")))
                .concat(set_config("source", "session"))
                .concat(extra_setting)
            )
            steps = [step1, step2]
        elif not keep_previous:
            if explicit_addr:
                outer_addr_text = sa.func.coalesce(
                    sa.cast(
                        sa.bindparam(
                            "outer_client_addr", type_=table.c["client_addr"].type
                        ),
                        sa.Text,
                    ),
                    "",
                )
                step1 = (
                    set_config("_saved_actor_id", text("actor_id"))
                    .concat(set_config("_saved_client_addr", outer_addr_text))
                    .concat(set_config("_saved_source", "session"))
                    .concat(set_config("_ctx_active", "1"))
                )
                step2 = (
                    set_config("actor_id", text("actor_id"))
                    .concat(set_config("client_addr", text("client_addr")))
                    .concat(set_config("source", "session"))
                    .concat(extra_setting)
                )
                steps = [step1, step2]
            else:
                step1 = (
                    clear_saved.concat(set_config("actor_id", text("actor_id")))
                    .concat(set_config("client_addr", text("client_addr")))
                    .concat(set_config("source", "session"))
                    .concat(extra_setting)
                )
                steps = [step1]
        elif explicit_addr:
            step1 = sa.case(
                (guc("_ctx_active") != "1", save_outer),
                else_=set_config("actor_id", guc("_saved_actor_id")),
            )
            step2 = (
                set_config("client_addr", text("client_addr"))
                .concat(set_config("source", "session"))
                .concat(extra_setting)
            )
            steps = [step1, step2]
        else:
            # For example after a logout: keep the previous actor, unless we are
            # leaving a transaction_context() override and need to restore it.
            restore_addr = sa.case(
                (guc("_saved_actor_id") != "", guc("_saved_client_addr")),
                else_=text("client_addr"),
            )
            restore_source = sa.case(
                (guc("_saved_actor_id") != "", guc("_saved_source")),
                else_="session",
            )
            restore_outer = (
                set_config("actor_id", guc("_saved_actor_id"))
                .concat(set_config("client_addr", restore_addr))
                .concat(set_config("source", restore_source))
            )
            default_settings = (
                set_config("actor_id", text("actor_id"))
                .concat(set_config("client_addr", text("client_addr")))
                .concat(set_config("source", "session"))
            )
            step1 = sa.case(
                (guc("_ctx_active") == "1", restore_outer),
                (guc("actor_id") == "", default_settings),
                else_="",
            ).concat(extra_setting)
            step2 = sa.case((guc("_ctx_active") == "1", clear_saved), else_="")
            steps = [step1, step2]

        return sa.select(
            self._has_column(table, "source"),
            self._has_column(table, "extra_data"),
            *steps,
        )

    def _has_column(
        self, table: t.Any | None, column_name: str
    ) -> sa.ColumnElement[bool]:
        """Return whether ``pga_transaction`` already has ``column_name``."""
        if table is None:
            table = self.Transaction.__table__
        pg_class = sa.table(
            "pg_class",
            *map(sa.column, ("oid", "relname", "relnamespace")),
            schema="pg_catalog",
        )
        namespace = sa.table(
            "pg_namespace", sa.column("oid"), sa.column("nspname"), schema="pg_catalog"
        )
        attribute = sa.table(
            "pg_attribute",
            *map(sa.column, ("attrelid", "attname", "attisdropped")),
            schema="pg_catalog",
        )
        return (
            sa.select(sa.literal(1))
            .select_from(
                pg_class.join(
                    namespace, namespace.c.oid == pg_class.c.relnamespace
                ).join(attribute, attribute.c.attrelid == pg_class.c.oid)
            )
            .where(
                pg_class.c.relname == table.name,
                sa.func.pg_table_is_visible(pg_class.c.oid, type_=sa.Boolean)
                if table.schema is None
                else namespace.c.nspname == table.schema,
                attribute.c.attname == table.c[column_name].name,
                sa.not_(sa.cast(attribute.c.attisdropped, sa.Boolean)),
            )
            .exists()
        )

    def _has_source_column(self, table: t.Any | None = None) -> sa.ColumnElement[bool]:
        """Return whether the migration to 1.4.0 has run."""
        return self._has_column(table, "source")

    def insert_transaction(self, session: orm.Session):
        """Send the current actor now, and write its row if there is none yet.

        Only needed for writes that SQLAlchemy does not execute, such as a COPY with
        the cursor of the driver. The audit trigger writes the row otherwise.

        This raises an error in a read-only transaction and on a hot standby, where the
        write would fail as well.
        """
        session = _resolve_session(session)
        state = self._state_for_session(session)
        bind = self._transaction_bind(session, state=state)
        if (
            bind is None
            or bind.dialect.name != "postgresql"
            or (
                not self._is_enabled_for_session(session) and self.disable_roles is None
            )
        ):
            return
        connection = session.connection(bind_arguments={"bind": bind})
        state = self._state_for_session(session, connection)
        if self._is_autocommit(connection):
            return
        if not self._is_enabled_for_session(session) and self.disable_roles:
            current_user = connection.scalar(
                sa.text("SELECT current_user"), execution_options=_UNTRANSLATED
            )
            if current_user in self.disable_roles:
                return
        transaction = connection.get_transaction()
        if transaction is None:
            # The caller has committed a connection that the session still uses.
            transaction = connection.begin()
        self._follow_connection(session, connection)
        current = self._session_transaction(transaction)
        current.is_sending = True
        try:
            if self._check_transaction_table(
                connection, current, session=session, state=state
            ):
                values, flags = self._session_values(session)
                keep_previous, explicit_actor, explicit_addr = flags
                has_source, has_extra_data = self._set_context(
                    connection,
                    values,
                    keep_previous=keep_previous,
                    explicit_actor=explicit_actor,
                    explicit_addr=explicit_addr,
                    state=state,
                )
                self._write_transaction(
                    connection,
                    values,
                    has_source=has_source,
                    has_extra_data=has_extra_data,
                    state=state,
                )
                current.sent = values
                current.sent_flags = flags
        finally:
            current.is_sending = False

    def _write_transaction(
        self,
        connection: sa.Connection,
        values: dict[str, t.Any],
        *,
        has_source: bool = False,
        has_extra_data: bool = False,
        state: _DatabaseState | None = None,
    ) -> None:
        """Write the row of the current transaction, unless the newest one fits."""
        transaction_cls = (
            state.transaction_cls if state is not None else self.Transaction
        )
        table = transaction_cls.__table__

        if has_source:
            self._write_transaction_cached(
                connection, table, has_extra_data=has_extra_data
            )
            return

        # Pre-1.4.0 database without pga_transaction.source/extra_data: psycopg2 sends
        # no types, and PostgreSQL compares only equal ones.
        columns: dict[str, sa.ColumnElement[t.Any]] = {
            name: sa.cast(
                sa.literal(values[name], type_=table.c[name].type), table.c[name].type
            )
            for name in ("actor_id", "client_addr")
        }
        is_placeholder = sa.true()
        keeps_actor = sa.true() if values["actor_id"] is None else sa.false()
        latest_id = (
            sa.select(sa.func.max(table.c.id))
            .where(_is_current_transaction(table))
            .scalar_subquery()
        )
        # The trigger has written this one for direct writes before the session.
        connection.execute(
            sa.update(table)
            .where(
                table.c.id == latest_id,
                table.c.actor_id.is_(None),
                table.c.client_addr.is_(None),
                is_placeholder,
            )
            .values(**columns),
            execution_options=_UNTRANSLATED,
        )
        newest = (
            sa.select(table.c.actor_id, table.c.client_addr)
            .where(_is_current_transaction(table))
            .order_by(table.c.id.desc())
            .limit(1)
            .subquery()
        )
        fits = sa.or_(
            sa.and_(keeps_actor, newest.c.actor_id.is_not(None)),
            sa.and_(
                newest.c.actor_id.is_not_distinct_from(columns["actor_id"]),
                newest.c.client_addr.is_not_distinct_from(columns["client_addr"]),
            ),
        )
        connection.execute(
            postgresql.insert(table)
            .from_select(
                ["native_transaction_id", "issued_at", *columns],
                sa.select(
                    sa.func.pg_current_xact_id(),
                    # The trigger function from before 1.4.0 uses the latest row.
                    sa.func.timezone("UTC", sa.func.statement_timestamp()),
                    *columns.values(),
                ).where(~sa.exists(sa.select(1).select_from(newest).where(fits))),
            )
            # The unique constraint used before 1.3.0 also rejects an old row
            # with a reused transaction ID, which must not fail the write.
            .on_conflict_do_nothing(),
            execution_options=_UNTRANSLATED,
        )

    def _write_transaction_cached(
        self,
        connection: sa.Connection,
        table: t.Any,
        *,
        has_extra_data: bool = False,
    ) -> None:
        """Write or reuse the current transaction row via ``flask_pga._tx_ref``.

        Uses a direct ``Tid Scan`` on the cached ``ctid`` instead of scanning
        ``pga_transaction`` by ``native_transaction_id``, avoiding ``SIReadLock``
        conflicts under ``SERIALIZABLE`` isolation.
        """

        def setting(name: str) -> sa.ColumnElement[str]:
            value = sa.func.current_setting(f"flask_pga.{name}", True, type_=sa.Text)
            return sa.func.nullif(value, "", type_=sa.Text)

        db_names = (
            ("actor_id", "client_addr", "extra_data")
            if has_extra_data
            else ("actor_id", "client_addr")
        )
        columns: dict[str, sa.ColumnElement[t.Any]] = {
            name: sa.cast(setting(name), table.c[name].type) for name in db_names
        }
        columns["source"] = sa.func.coalesce(setting("source"), "trigger")

        is_empty_expr = sa.and_(
            table.c.actor_id.is_(None),
            table.c.client_addr.is_(None),
            *((table.c.extra_data.is_(None),) if has_extra_data else ()),
        )
        matches_expr = sa.and_(
            sa.cast(table.c.actor_id, sa.Text).is_not_distinct_from(
                sa.cast(columns["actor_id"], sa.Text)
            ),
            table.c.client_addr.is_not_distinct_from(columns["client_addr"]),
            *(
                (table.c.extra_data.is_not_distinct_from(columns["extra_data"]),)
                if has_extra_data
                else ()
            ),
        )

        cached_ref, current_source, isolation = connection.execute(
            sa.select(
                setting("_tx_ref"),
                columns["source"],
                sa.func.current_setting("transaction_isolation", type_=sa.Text),
            ),
            execution_options=_UNTRANSLATED,
        ).one()

        def _reuse_or_upgrade(
            row_id: int,
            row_ctid: str,
            is_empty: bool,
            existing_source: str | None,
            matches_context: bool,
        ) -> bool:
            if (
                is_empty
                and existing_source == "trigger"
                and current_source == "session"
            ):
                new_ctid = connection.execute(
                    sa.update(table)
                    .where(
                        sa.text("ctid = CAST(:ctid AS tid)").bindparams(ctid=row_ctid),
                        table.c.id == row_id,
                    )
                    .values(**columns)
                    .returning(sa.text("ctid::text")),
                    execution_options=_UNTRANSLATED,
                ).scalar_one()
                connection.execute(
                    sa.text(f"SET LOCAL flask_pga._tx_ref = '{row_id},{new_ctid}'"),
                    execution_options=_UNTRANSLATED,
                )
                return True
            if matches_context:
                connection.execute(
                    sa.text(f"SET LOCAL flask_pga._tx_ref = '{row_id},{row_ctid}'"),
                    execution_options=_UNTRANSLATED,
                )
                return True
            return False

        match = _TX_REF_RE.match(cached_ref) if isinstance(cached_ref, str) else None
        if match is not None:
            cached_id = int(match.group(1))
            block = int(match.group(2))
            offset = int(match.group(3))
            if (
                0 <= cached_id <= 9_223_372_036_854_775_807
                and 0 <= block <= 4_294_967_295
                and 0 <= offset <= 65_535
            ):
                cached_ctid = f"({block},{offset})"
                prev_seqscan = connection.scalar(
                    sa.text("SELECT current_setting('enable_seqscan')"),
                    execution_options=_UNTRANSLATED,
                )
                if prev_seqscan != "off":
                    connection.execute(
                        sa.text("SET LOCAL enable_seqscan = off"),
                        execution_options=_UNTRANSLATED,
                    )
                try:
                    existing = connection.execute(
                        sa.select(
                            table.c.id,
                            is_empty_expr,
                            table.c.source,
                            matches_expr,
                            table.c.native_transaction_id
                            == sa.func.pg_current_xact_id(),
                        ).where(
                            sa.text("ctid = CAST(:ctid AS tid)").bindparams(
                                ctid=cached_ctid
                            )
                        ),
                        execution_options=_UNTRANSLATED,
                    ).first()
                    if (
                        existing is not None
                        and existing[0] == cached_id
                        and existing[4]
                        and _reuse_or_upgrade(
                            cached_id,
                            cached_ctid,
                            existing[1],
                            existing[2],
                            existing[3],
                        )
                    ):
                        return
                finally:
                    if prev_seqscan in ("on", "off") and prev_seqscan != "off":
                        connection.execute(
                            sa.text(f"SET LOCAL enable_seqscan = {prev_seqscan}"),
                            execution_options=_UNTRANSLATED,
                        )
        elif isolation != "serializable":
            # Outside SERIALIZABLE, recover rows written before the 1.5.0 trigger
            # migration or after a driver-level RESET ALL.
            fallback = connection.execute(
                sa.select(
                    table.c.id,
                    sa.text("ctid::text"),
                    is_empty_expr,
                    table.c.source,
                    matches_expr,
                )
                .where(_is_current_transaction(table))
                .order_by(table.c.id.desc())
                .limit(1),
                execution_options=_UNTRANSLATED,
            ).first()
            if fallback is not None and _reuse_or_upgrade(
                int(fallback[0]),
                fallback[1],
                fallback[2],
                fallback[3],
                fallback[4],
            ):
                return

        row = connection.execute(
            postgresql.insert(table)
            .values(
                native_transaction_id=sa.func.pg_current_xact_id(),
                issued_at=sa.func.timezone("UTC", sa.func.statement_timestamp()),
                **columns,
            )
            .on_conflict_do_nothing()
            .returning(table.c.id, sa.text("ctid::text")),
            execution_options=_UNTRANSLATED,
        ).first()
        if row is not None:
            new_id, new_ctid = row
            connection.execute(
                sa.text(f"SET LOCAL flask_pga._tx_ref = '{int(new_id)},{new_ctid}'"),
                execution_options=_UNTRANSLATED,
            )

    def _is_autocommit(self, connection: sa.Connection) -> bool:
        """Return whether every statement is a transaction of its own.

        A transaction row would then belong to another transaction than the write.
        """
        # If the driver does not tell, an unused row is better than a lost actor.
        if not _has_autocommit(connection) or not _is_idle(
            connection.connection.dbapi_connection
        ):
            return False
        self._warn_autocommit(connection)
        return True

    def _warn_autocommit(self, connection: sa.Connection) -> None:
        # Engines made by execution_options() share the pool of their parent.
        pool = connection.engine.pool
        if pool not in self._warned_autocommit_pools:
            self._warned_autocommit_pools.add(pool)
            logger.warning(
                "Session writes in AUTOCOMMIT mode are recorded without an actor and "
                "client address, because each statement is its own transaction"
            )

    def _resolve_actor_cls(
        self, base: type[orm.DeclarativeBase] | type | None
    ) -> type | None:
        if isinstance(self._actor_cls, str):
            if not base:
                raise ImproperlyConfigured(
                    "This manager does not have declarative base set up yet. "
                    "Call init method to set up this manager."
                )
            try:
                return base.registry._class_registry[self._actor_cls]  # type: ignore
            except KeyError:
                raise ImproperlyConfigured(
                    "Could not build relationship between PGAuditActivity"
                    f" and {self._actor_cls}. {self._actor_cls} was not found in declarative class "
                    "registry. Either configure VersioningManager to "
                    "use different actor class or disable this "
                    "relationship by setting it to None."
                )
        return self._actor_cls

    @property
    def actor_cls(self) -> type | None:
        return self._resolve_actor_cls(getattr(self, "Base", None))

    def _session_listeners(self) -> tuple[tuple[str, t.Callable[..., t.Any]], ...]:
        return (
            ("before_flush", self.receive_before_flush),
            ("after_flush", self.receive_after_flush),
            ("do_orm_execute", self.receive_do_orm_execute),
            ("after_begin", self.receive_after_begin),
            ("after_soft_rollback", self.receive_after_soft_rollback),
            ("after_transaction_end", self.receive_after_transaction_end),
        )

    def attach_listeners(self):
        for event_name, handler in self._session_listeners():
            if not event.contains(orm.Session, event_name, handler):
                event.listen(orm.Session, event_name, handler)

    def remove_listeners(self):
        for event_name, handler in self._session_listeners():
            if event.contains(orm.Session, event_name, handler):
                event.remove(orm.Session, event_name, handler)
        # Connections that are still open keep their listener.
        self._session_transactions.clear()
        for sessions in self._connection_sessions.values():
            sessions.clear()
        for transaction, owner in list(_transaction_owners.items()):
            if owner is self:
                del _transaction_owners[transaction]

    def register_triggers(self):
        register_triggers(self, state=self._active_state())

    def setup_db(self):
        setup_db(self, state=self._active_state())

    def init_app(self, app: Flask, db: SQLAlchemy, **kwargs):
        base: type[orm.DeclarativeBase] = db.Model  # type: ignore
        metadata_schema = getattr(getattr(base, "metadata", None), "schema", None)
        if (
            self.schema_name is None
            and metadata_schema is not None
            and ('"' in metadata_schema or "\\" in metadata_schema)
        ):
            raise ValueError(
                "MetaData.schema cannot contain embedded double quotes or backslashes "
                "because alembic_utils cannot safely represent them"
            )

        explicit_schema = (
            self.schema_name or metadata_schema or self._default_schema_override
        )
        state = _database_states.get(db)
        requested_actor = self._resolve_actor_cls(base)
        if state is not None:
            existing_schema = (
                state.schema_name or state.resolved_default_schema or "public"
            )
            requested_schema = (
                explicit_schema
                or (
                    state.resolved_default_schema
                    if state.default_schema_resolved
                    else None
                )
                or "public"
            )
            if requested_schema != existing_schema:
                raise ImproperlyConfigured(
                    f"PostgreSQLAudit is already initialized on this database "
                    f"for schema {existing_schema!r}; cannot initialize it "
                    f"for schema {requested_schema!r}. Create a separate "
                    "SQLAlchemy instance or migrate the audit tables instead."
                )
            if requested_actor is not state.actor_cls:
                raise ImproperlyConfigured(
                    "PostgreSQLAudit is already initialized on this database "
                    "with a different actor_cls."
                )
            if self.actor_fk != state.actor_fk:
                raise ImproperlyConfigured(
                    "PostgreSQLAudit is already initialized on this database "
                    "with a different actor_fk setting."
                )
            if self.actor_ondelete != state.actor_ondelete:
                raise ImproperlyConfigured(
                    "PostgreSQLAudit is already initialized on this database "
                    "with a different actor_ondelete setting."
                )
            if self.transaction_fk != state.transaction_fk:
                raise ImproperlyConfigured(
                    "PostgreSQLAudit is already initialized on this database "
                    "with a different transaction_fk setting."
                )
            if kwargs != state.kwargs:
                raise ImproperlyConfigured(
                    "PostgreSQLAudit is already initialized on this database "
                    "with different init_app() keyword arguments."
                )

        if state is not None:
            if state.audit is not self:
                old_audit = state.audit
                if state.listeners_attached:
                    still_used = any(
                        other is not state
                        and other.audit is old_audit
                        and other.listeners_attached
                        for other in _database_states.values()
                    )
                    if not still_used:
                        old_audit.remove_listeners()
                    state.listeners_attached = False
                state.audit = self
            state.app = app
            transaction_cls = state.transaction_cls
            activity_cls = state.activity_cls
        else:
            transaction_cls = transaction_model_factory(
                base,
                actor_cls=requested_actor,
                schema_name=self.schema_name,
                actor_fk=self.actor_fk,
                actor_ondelete=self.actor_ondelete,
                **kwargs,
            )

            activity_cls = activity_model_factory(
                base,
                transaction_cls=transaction_cls,
                schema_name=self.schema_name,
                transaction_fk=self.transaction_fk,
                **kwargs,
            )
            state = _DatabaseState(
                audit=self,
                app=app,
                db=db,
                base=base,
                transaction_cls=transaction_cls,
                activity_cls=activity_cls,
                schema_name=explicit_schema,
                metadata_schema=metadata_schema,
                resolved_default_schema=self._default_schema_override,
                default_schema_resolved=self._default_schema_override is not None,
                actor_cls=requested_actor,
                actor_fk=self.actor_fk,
                actor_ondelete=self.actor_ondelete,
                transaction_fk=self.transaction_fk,
                kwargs=dict(kwargs),
            )
            _database_states[db] = state

        self.Base = base
        self._app = app
        self._db = db
        self.Transaction = transaction_cls
        self.Activity = activity_cls
        if state.default_schema_resolved:
            self._resolved_default_schema = state.resolved_default_schema

        self._metadata_states[base.metadata] = ref(state)
        self._registry_states[base.registry] = ref(state)
        self._app_states[app] = ref(state)

        state.pg_audit_classes = get_audit_models(base.registry)
        self.pg_audit_classes = state.pg_audit_classes
        _registry_audits[base.registry] = self

        initial_schema = state.schema_name or state.resolved_default_schema or "public"
        inject_model_metadata(state.pg_audit_classes, schema=initial_schema)
        for mapper in sorted(
            _registry_mappers(base.registry),
            key=lambda m: len(list(m.iterate_to_root())),
        ):
            if mapper.configured:
                _configure_audit_mapper(mapper, mapper.class_)

        entity_key = (
            initial_schema,
            repr(sorted(self.options.items())),
            self.disable_roles,
        )
        if (
            not state.entities_initialized
            or state.entities_key != entity_key
            or state.entities_owner is not self
        ):
            if state.entities_initialized and state.entities_owner is not None:
                unregister_entities(state.pg_audit_entities)
            state.pg_audit_entities = OrderedSet()
            self.pg_audit_entities = state.pg_audit_entities
            prev_init_state = self._initializing_state
            self._initializing_state = state
            try:
                self.setup_db()
            finally:
                self._initializing_state = prev_init_state
            state.entities_initialized = True
            state.entities_key = entity_key
            state.entities_owner = self
            state.entities_schema = initial_schema
            state.entities_default_schema = state.resolved_default_schema or "public"
        else:
            self.pg_audit_entities = state.pg_audit_entities

        if not state.listeners_attached:
            self.attach_listeners()
            state.listeners_attached = True

        app.extensions["postgresql-audit"] = self
        existing_cli = app.cli.commands.get("audit")
        if existing_cli is None:
            from .verify import create_audit_cli

            app.cli.add_command(create_audit_cli())
        else:
            from .verify import _AuditCLIGroup

            if not isinstance(existing_cli, _AuditCLIGroup):
                logger.warning(
                    "Flask app %r already defines a CLI command named 'audit'; "
                    "skipping registration of 'flask audit check'.",
                    app.name,
                )

    def verify(
        self,
        connection: (
            sa.Connection | sa.Engine | orm.Session | orm.scoped_session[t.Any] | None
        ) = None,
        *,
        check_orphans: bool = True,
        db: SQLAlchemy | None = None,
    ):
        """Verify audit tables, functions, triggers, and configuration against PostgreSQL."""
        from .verify import verify_audit

        return verify_audit(self, connection, check_orphans=check_orphans, db=db)

    def _register_late_model(
        self,
        class_: type[Audit],
        mapper: orm.Mapper[t.Any] | None = None,
        *,
        state: _DatabaseState | None = None,
    ) -> None:
        if state is None:
            registry = getattr(class_, "registry", None)
            state = self._state_for_registry(registry) or self._active_state()
        if state is not None:
            state.pg_audit_classes.add(class_)
        else:
            self.pg_audit_classes.add(class_)
        _validate_audit_args(class_, mapper, check_columns=False)
        register_model_triggers(
            self, class_, mapper, validate_columns=False, state=state
        )

    def fetch_activity(
        self,
        obj: type[Audit] | Audit | t.Sequence[Audit],
        *,
        pk: t.Any = None,
        verbs: str | t.Iterable[str] | None = None,
        actor_id: t.Any = None,
        transaction_id: int | t.Iterable[int] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        changed_columns: str | t.Iterable[str] | None = None,
    ):
        def invalid_input(value: object) -> t.NoReturn:
            raise TypeError(
                "fetch_activity() expects an Audit model class, an Audit instance, "
                "or a sequence of Audit instances; got "
                f"{type(value).__name__}"
            )

        def _normalize_pk(
            cls: type[Audit], mapper: orm.Mapper[t.Any], raw_pk: t.Any
        ) -> tuple[t.Any, ...]:
            pk_cols = mapper.primary_key
            if len(pk_cols) == 1:
                if isinstance(raw_pk, Mapping) and not isinstance(
                    pk_cols[0].type, (sa.JSON, JSONB)
                ):
                    pass  # Handled by mapping branch below.
                else:
                    if isinstance(raw_pk, tuple) or (
                        isinstance(raw_pk, list)
                        and not isinstance(
                            pk_cols[0].type,
                            (postgresql.ARRAY, sa.ARRAY, sa.JSON, JSONB),
                        )
                    ):
                        if len(raw_pk) != 1:
                            raise ValueError(
                                f"{cls.__name__} expects 1 primary key value, "
                                f"got {len(raw_pk)}"
                            )
                        identity = tuple(raw_pk)
                    else:
                        identity = (raw_pk,)
                    if identity[0] is None:
                        raise ValueError(
                            f"{cls.__name__} primary key value cannot be None"
                        )
                    return identity

            if isinstance(raw_pk, Mapping):
                prop_by_col: dict[sa.ColumnElement[t.Any], str] = {}
                for prop in mapper.column_attrs:
                    for col in prop.columns:
                        prop_by_col[col] = prop.key
                mapper_tables = set(mapper.tables)
                values: list[t.Any] = []
                matched_keys: set[str] = set()
                for col in pk_cols:
                    # Include equivalent PK columns on tables belonging to this
                    # mapper (e.g. RenamedPkChild.child_id -> JtiParent.id),
                    # excluding descendant tables not mapped by this class.
                    equiv_cols: list[sa.ColumnElement[t.Any]] = [col]
                    seen_cols: set[sa.ColumnElement[t.Any]] = {col}
                    idx = 0
                    while idx < len(equiv_cols):
                        cur = equiv_cols[idx]
                        idx += 1
                        for eq in mapper._equivalent_columns.get(cur, ()):
                            if eq not in seen_cols:
                                seen_cols.add(eq)
                                equiv_cols.append(eq)
                    candidate_keys: list[str] = []
                    for c in equiv_cols:
                        if getattr(c, "table", None) not in mapper_tables:
                            continue
                        pk_prop = prop_by_col.get(c)
                        if pk_prop is not None and pk_prop not in candidate_keys:
                            candidate_keys.append(pk_prop)
                        c_name = getattr(c, "name", None)
                        if isinstance(c_name, str) and c_name not in candidate_keys:
                            candidate_keys.append(c_name)
                    found_key = next((k for k in candidate_keys if k in raw_pk), None)
                    if found_key is not None:
                        values.append(raw_pk[found_key])
                        matched_keys.add(found_key)
                    else:
                        expected = ", ".join(
                            prop_by_col.get(c, c.name) for c in pk_cols
                        )
                        raise ValueError(
                            f"{cls.__name__} primary key mapping is missing key "
                            f"{(prop_by_col.get(col) or col.name)!r}; "
                            f"expected keys: {expected}"
                        )
                extra_keys = set(raw_pk.keys()) - matched_keys
                if extra_keys:
                    raise ValueError(
                        f"{cls.__name__} primary key mapping has unexpected key(s): "
                        f"{', '.join(sorted(map(str, extra_keys)))}"
                    )
                identity = tuple(values)
            elif isinstance(raw_pk, (tuple, list)):
                if len(raw_pk) != len(pk_cols):
                    raise ValueError(
                        f"{cls.__name__} expects {len(pk_cols)} primary key values, "
                        f"got {len(raw_pk)}"
                    )
                identity = tuple(raw_pk)
            else:
                raise TypeError(
                    f"{cls.__name__} has a composite primary key of {len(pk_cols)} "
                    "columns; pass a tuple, list, or mapping"
                )
            if any(v is None for v in identity):
                raise ValueError(f"{cls.__name__} primary key values cannot be None")
            return identity

        def _sti_discriminator_filter(
            activity_cls: t.Any,
            cls: type[Audit],
            mapper: orm.Mapper[t.Any],
            table: sa.Table,
        ) -> sa.ColumnElement[bool] | None:
            if (
                mapper.inherits is None
                or mapper.local_table is not mapper.inherits.local_table
            ):
                return None
            poly_on = mapper.polymorphic_on
            if not isinstance(poly_on, sa.Column) or poly_on.table is not table:
                return None
            owner = _table_owners(mapper).get(table, cls)
            excluded = _excluded_columns(owner, cls)
            if poly_on.name in excluded:
                return None
            identities = [
                sub.polymorphic_identity
                for sub in mapper.self_and_descendants
                if sub.polymorphic_identity is not None
            ]
            if not identities:
                return None
            encoded = [
                sa.func.to_jsonb(
                    sa.cast(sa.literal(val, type_=poly_on.type), poly_on.type),
                    type_=JSONB,
                )
                for val in identities
            ]
            col_name = poly_on.name
            return sa.or_(
                activity_cls.changed_data[col_name].in_(encoded),
                activity_cls.old_data[col_name].in_(encoded),
                activity_cls.verb == "truncate",
            )

        def _to_naive_utc(value: datetime, name: str) -> datetime:
            if not isinstance(value, datetime):
                raise TypeError(
                    f"{name} must be a datetime or None; got {type(value).__name__}"
                )
            if value.tzinfo is not None:
                return value.astimezone(UTC).replace(tzinfo=None)
            return value

        def _apply_filters(
            stmt: sa.Select[t.Any], activity_cls: t.Any, transaction_cls: t.Any
        ):
            if verbs is not None:
                if isinstance(verbs, str):
                    raw_verbs: list[t.Any] = [verbs]
                elif isinstance(verbs, t.Iterable) and not isinstance(
                    verbs, (bytes, bytearray)
                ):
                    raw_verbs = list(verbs)
                else:
                    raise TypeError(
                        "verbs must be a string or an iterable of strings; "
                        f"got {type(verbs).__name__}"
                    )
                normalized_verbs: list[str] = []
                for v in raw_verbs:
                    if not isinstance(v, str):
                        raise TypeError(
                            f"verbs elements must be str; got {type(v).__name__}"
                        )
                    nv = v.strip().lower()
                    if nv not in _VALID_ACTIVITY_VERBS:
                        allowed = ", ".join(sorted(_VALID_ACTIVITY_VERBS))
                        raise ValueError(
                            f"Invalid verb {v!r}; expected one of: {allowed}"
                        )
                    normalized_verbs.append(nv)
                if not normalized_verbs:
                    stmt = stmt.filter(sa.false())
                elif len(normalized_verbs) == 1:
                    stmt = stmt.filter(activity_cls.verb == normalized_verbs[0])
                else:
                    stmt = stmt.filter(activity_cls.verb.in_(normalized_verbs))

            if actor_id is not None:
                actor_col = transaction_cls.__table__.c.actor_id
                actor_type = actor_col.type
                actor_val = (
                    str(actor_id)
                    if isinstance(actor_type, sa.String)
                    and not isinstance(actor_id, str)
                    else actor_id
                )
                stmt = stmt.filter(
                    transaction_cls.actor_id == sa.literal(actor_val, type_=actor_type)
                )

            if transaction_id is not None:
                if isinstance(transaction_id, bool):
                    raise TypeError(
                        "transaction_id must be an int or an iterable of ints; got bool"
                    )
                if isinstance(transaction_id, int):
                    stmt = stmt.filter(activity_cls.transaction_id == transaction_id)
                elif isinstance(transaction_id, t.Iterable) and not isinstance(
                    transaction_id, (str, bytes, bytearray)
                ):
                    tids = list(transaction_id)
                    for tid in tids:
                        if isinstance(tid, bool) or not isinstance(tid, int):
                            raise TypeError(
                                "transaction_id elements must be int; "
                                f"got {type(tid).__name__}"
                            )
                    if not tids:
                        stmt = stmt.filter(sa.false())
                    elif len(tids) == 1:
                        stmt = stmt.filter(activity_cls.transaction_id == tids[0])
                    else:
                        stmt = stmt.filter(activity_cls.transaction_id.in_(tids))
                else:
                    raise TypeError(
                        "transaction_id must be an int or an iterable of ints; "
                        f"got {type(transaction_id).__name__}"
                    )

            if since is not None:
                stmt = stmt.filter(
                    activity_cls.issued_at >= _to_naive_utc(since, "since")
                )
            if until is not None:
                stmt = stmt.filter(
                    activity_cls.issued_at <= _to_naive_utc(until, "until")
                )

            if changed_columns is not None:
                if isinstance(changed_columns, str):
                    raw_cols: list[t.Any] = [changed_columns]
                elif isinstance(changed_columns, t.Iterable) and not isinstance(
                    changed_columns, (bytes, bytearray)
                ):
                    raw_cols = list(changed_columns)
                else:
                    raise TypeError(
                        "changed_columns must be a string or an iterable of strings; "
                        f"got {type(changed_columns).__name__}"
                    )
                cols: list[str] = []
                for col in raw_cols:
                    if not isinstance(col, str):
                        raise TypeError(
                            "changed_columns elements must be str; "
                            f"got {type(col).__name__}"
                        )
                    if not col:
                        raise ValueError(
                            "changed_columns cannot contain empty column names"
                        )
                    cols.append(col)
                if not cols:
                    stmt = stmt.filter(sa.false())
                else:
                    stmt = stmt.filter(
                        activity_cls.changed_data.has_any(postgresql.array(cols))
                    )

            return stmt

        def _build_stmt(state: _DatabaseState | None):
            activity_cls = state.activity_cls if state is not None else self.Activity
            transaction_cls = (
                state.transaction_cls if state is not None else self.Transaction
            )
            tx_table_ident = quote_identifier(transaction_cls.__table__.name)
            extra_data_expr = sa.func.nullif(
                sa.func.to_jsonb(sa.literal_column(tx_table_ident)).op("->")(
                    "extra_data"
                ),
                sa.cast(sa.literal("null"), JSONB),
                type_=JSONB,
            ).label("transaction_extra_data")
            return (
                (
                    sa.select(
                        activity_cls.id,
                        activity_cls.verb,
                        activity_cls.table_name,
                        activity_cls.issued_at.label("activity_timestamp"),
                        transaction_cls.issued_at.label("transaction_timestamp"),
                        transaction_cls.client_addr.label("transaction_addr"),
                        transaction_cls.actor_id.label("transaction_actor"),
                        activity_cls.old_data,
                        activity_cls.changed_data,
                        activity_cls.schema_name,
                        activity_cls.row_key,
                        activity_cls.transaction_id,
                        extra_data_expr,
                    )
                    .select_from(activity_cls)
                    .outerjoin(
                        transaction_cls,
                        activity_cls.transaction_id == transaction_cls.id,
                    )
                    .order_by(activity_cls.id.desc())
                ),
                activity_cls,
                transaction_cls,
            )

        if inspect.isclass(obj):
            if not issubclass(obj, Audit) or not hasattr(obj, "__table__"):
                invalid_input(obj)
            mapper = sa.inspect(obj)
            state = self._state_for_registry(mapper.class_manager.registry)
            stmt, activity_cls, transaction_cls = _build_stmt(state)
            identity = _normalize_pk(obj, mapper, pk) if pk is not None else None
            class_conditions = []
            for chain_mapper in _mapper_inheritance_chain(mapper):
                table = t.cast(sa.Table, chain_mapper.local_table)
                parts: list[sa.ColumnElement[bool]] = [
                    activity_cls.table_name == table.name,
                    activity_cls.schema_name
                    == self._resolve_table_schema(table, state=state),
                ]
                if identity is not None:
                    parts.append(
                        _has_row_key(activity_cls.row_key, chain_mapper, [identity])
                    )
                disc_filter = _sti_discriminator_filter(
                    activity_cls, obj, mapper, table
                )
                if disc_filter is not None:
                    parts.append(disc_filter)
                class_conditions.append(sa.and_(*parts))
            if not class_conditions:
                raise TypeError(
                    f"{obj.__name__} has no table of its own; pass one of its "
                    "subclasses to fetch_activity()"
                )
            if len(class_conditions) == 1:
                stmt = stmt.filter(class_conditions[0])
            else:
                stmt = stmt.filter(sa.or_(*class_conditions))

        else:
            if pk is not None:
                raise TypeError(
                    "pk can only be passed when obj is an Audit model class"
                )
            if isinstance(obj, (str, bytes, bytearray)):
                invalid_input(obj)
            if isinstance(obj, t.Sequence):
                objects = list(obj)
                for item in objects:
                    if not isinstance(item, Audit):
                        invalid_input(item)
            elif isinstance(obj, Audit):
                objects = [obj]
            else:
                invalid_input(obj)
            objects_by_class: dict[type[Audit], list[Audit]] = {}
            for o in objects:
                objects_by_class.setdefault(o.__class__, []).append(o)
            first_state: _DatabaseState | None = None
            for class_ in objects_by_class:
                first_state = self._state_for_registry(
                    sa.inspect(class_).class_manager.registry
                )
                if first_state is not None:
                    break
            stmt, activity_cls, transaction_cls = _build_stmt(first_state)
            conditions = []
            for class_, objs in objects_by_class.items():
                mapper = sa.inspect(class_)
                cls_state = (
                    self._state_for_registry(mapper.class_manager.registry)
                    or first_state
                )
                identities = []
                for o in objs:
                    identity = sa.inspect(o).identity
                    if identity is not None:
                        identities.append(identity)
                if not identities:
                    continue
                for chain_mapper in _mapper_inheritance_chain(mapper):
                    table = t.cast(sa.Table, chain_mapper.local_table)
                    parts = [
                        activity_cls.table_name == table.name,
                        activity_cls.schema_name
                        == self._resolve_table_schema(table, state=cls_state),
                        _has_row_key(activity_cls.row_key, chain_mapper, identities),
                    ]
                    disc_filter = _sti_discriminator_filter(
                        activity_cls, class_, mapper, table
                    )
                    if disc_filter is not None:
                        parts.append(disc_filter)
                    conditions.append(sa.and_(*parts))

            if not conditions:
                return _apply_filters(
                    stmt.filter(sa.false()), activity_cls, transaction_cls
                )
            if len(conditions) == 1:
                stmt = stmt.filter(conditions[0])
            else:
                stmt = stmt.filter(sa.or_(*conditions))

        return _apply_filters(stmt, activity_cls, transaction_cls)
