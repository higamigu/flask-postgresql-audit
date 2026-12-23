import copy
import inspect
import ipaddress
import logging
import re
import typing as t
from contextlib import closing, contextmanager, suppress
from contextvars import ContextVar, Token
from weakref import WeakKeyDictionary, WeakSet

import sqlalchemy as sa
from alembic_utils.replaceable_entity import ReplaceableEntity
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event, orm
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB, TSTZRANGE
from sqlalchemy.exc import (
    DBAPIError,
    InternalError,
    InvalidRequestError,
    PendingRollbackError,
    SQLAlchemyError,
    UnboundExecutionError,
)
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.ext.horizontal_shard import ShardedSession, set_shard_id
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
from .utils import load_template, quote_identifier

logger = logging.getLogger(__name__)

MIN_POSTGRES_SERVER_VERSION_NUM = 140000
_ALLOWED_AUDIT_OPTIONS = frozenset({"jsonb_subtract_verbose"})


def _is_alembic_context_active() -> bool:
    try:
        from alembic import context as alembic_context
    except ImportError:
        return False
    return getattr(alembic_context, "_proxy", None) is not None


_pg_audit_enabled: ContextVar[bool] = ContextVar("pg_audit_enabled", default=True)

_SQL_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|[(),;]")
_DOLLAR_QUOTE_TAG = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")
_DML_KEYWORDS = frozenset(
    {"insert", "update", "delete", "merge", "truncate", "copy", "call", "do"}
)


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


def get_audit_models(registry: orm.registry):
    models: set[type[Audit]] = set()
    for mapper in registry.mappers:
        if issubclass(mapper.class_, Audit):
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
    utc_text = _utc_key_text(column)
    return column if utc_text is None else utc_text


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
    if not issubclass(class_, Audit):
        return
    if "__audit_configured__" in class_.__dict__:
        return
    if not hasattr(class_, "__audit_schema__"):
        return

    registry = getattr(class_, "registry", None)
    models = {
        m.class_
        for m in (registry.mappers if registry is not None else [mapper])
        if issubclass(m.class_, Audit) and hasattr(m.class_, "__audit_schema__")
    }
    _install_audit_properties(models)
    for model in models:
        model.__audit_configured__ = True


event.listen(orm.Mapper, "mapper_configured", _configure_audit_mapper)


_registry_audits: WeakKeyDictionary[orm.registry, "PostgreSQLAudit"] = (
    WeakKeyDictionary()
)
_audit_args_validation_cache: WeakKeyDictionary[type[Audit], tuple[str, ...]] = (
    WeakKeyDictionary()
)


def _validate_configured_audit_args() -> None:
    _audit_args_validation_cache.clear()
    for audit in list(_registry_audits.values()):
        for class_ in list(audit.pg_audit_classes):
            _validate_audit_args(class_)


event.listen(orm.Mapper, "after_configured", _validate_configured_audit_args)


def _on_mapper_instrument_class(mapper: orm.Mapper[t.Any], class_: type[t.Any]) -> None:
    if not issubclass(class_, Audit):
        return
    _audit_args_validation_cache.clear()

    registry = getattr(class_, "registry", None)
    audit = _registry_audits.get(registry) if registry is not None else None

    if audit is not None:
        class_.__audit_schema__ = audit._audit_schema_name()
        _install_audit_properties_early(mapper, class_)
        class_.__audit_configured__ = True
        audit._register_late_model(class_, mapper)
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
    unknown_keys = sorted(set(args) - {"exclude"})
    if unknown_keys:
        names = ", ".join(unknown_keys)
        raise ImproperlyConfigured(
            f"{model_name}.__audit_args__ contains unsupported key(s): {names}; "
            "supported keys: exclude"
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
    cache_key = tuple(columns)
    if _audit_args_validation_cache.get(cls) == cache_key:
        return columns
    mapper = mapper or sa.inspect(cls)
    owners = _table_owners(mapper)
    table_owner = owners[mapper.local_table]
    if not issubclass(table_owner, Audit) and not any(
        # Another audited class may be mapped to the same table.
        issubclass(_table_owners(other)[other.local_table], Audit)
        for other in mapper.registry.mappers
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


def _is_same_database(
    bind: sa.Connection | sa.Engine | None, other: sa.Connection | sa.Engine
) -> t.TypeGuard[sa.Connection | sa.Engine]:
    # A session uses one connection for an engine, so this is one transaction.
    return bind is not None and bind.engine is other.engine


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
            for m in mapper.registry.mappers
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


def _strip_sql_literals_and_comments(sql: str) -> str:
    chars: list[str] = []
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        if char == "-" and index + 1 < length and sql[index + 1] == "-":
            index += 2
            while index < length and sql[index] not in "\r\n":
                index += 1
            chars.append(" ")
            continue
        if char == "/" and index + 1 < length and sql[index + 1] == "*":
            depth = 1
            index += 2
            while index < length and depth:
                if sql.startswith("/*", index):
                    depth += 1
                    index += 2
                elif sql.startswith("*/", index):
                    depth -= 1
                    index += 2
                else:
                    index += 1
            chars.append(" ")
            continue
        if char == "'":
            escape_string = (
                index > 0
                and sql[index - 1] in "eE"
                and (
                    index == 1
                    or not (sql[index - 2].isalnum() or sql[index - 2] == "_")
                )
            )
            index += 1
            while index < length:
                if escape_string and sql[index] == "\\":
                    index += 2
                elif sql[index] == "'":
                    if index + 1 < length and sql[index + 1] == "'":
                        index += 2
                    else:
                        index += 1
                        break
                else:
                    index += 1
            chars.append(" _literal_ ")
            continue
        if char == '"':
            index += 1
            while index < length:
                if sql[index] == '"':
                    if index + 1 < length and sql[index + 1] == '"':
                        index += 2
                    else:
                        index += 1
                        break
                else:
                    index += 1
            chars.append(" _ident_ ")
            continue
        if char == "$":
            match = _DOLLAR_QUOTE_TAG.match(sql, index)
            if match is not None:
                tag = match.group(0)
                end = sql.find(tag, match.end())
                if end != -1:
                    index = end + len(tag)
                    chars.append(" _literal_ ")
                    continue
        chars.append(char)
        index += 1
    return "".join(chars)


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
        return _is_dml_text(statement)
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
        and _is_dml_text(element.element)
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


# The trigger functions name the audit schema explicitly, so the audit tables must not
# follow a schema_translate_map.
_UNTRANSLATED: t.Any = {"schema_translate_map": {None: None}}


def _current_time() -> sa.ColumnElement[t.Any]:
    return sa.func.timezone("UTC", sa.func.now())


def _is_current_transaction(table: t.Any) -> sa.ColumnElement[bool]:
    return sa.and_(
        table.c.native_transaction_id == sa.func.pg_current_xact_id(),
        table.c.issued_at >= _current_time(),
    )


def _has_no_actor(table: t.Any) -> sa.ColumnElement[bool]:
    return sa.and_(table.c.actor_id.is_(None), table.c.client_addr.is_(None))


def _can_invoke_statement(
    session: orm.Session, bind_arguments: dict[str, t.Any]
) -> bool:
    """Return whether ``ORMExecuteState.invoke_statement()`` works for the session.

    It passes one more argument to ``get_bind()``, which not every override accepts.
    The signature of an override does not tell if it passes the argument on.
    """
    try:
        session.get_bind(**bind_arguments, _sa_skip_events=True)
    except Exception:  # noqa: BLE001
        # The same call without this argument has succeeded before.
        return False
    return True


def _named_shard(state: orm.ORMExecuteState) -> t.Any:
    """Return the shard that a statement names, looked up like SQLAlchemy does."""
    for option in state._non_compile_orm_options:
        if isinstance(option, set_shard_id):
            return option.shard_id
    if state.is_update or state.is_delete:
        identity_token = state.update_delete_options._identity_token
        if identity_token is not None:
            return identity_token
    if "_sa_shard_id" in state.execution_options:
        return state.execution_options["_sa_shard_id"]
    return state.bind_arguments.get("shard_id")


def _active_savepoints(connection: sa.Connection) -> frozenset[str]:
    names = set()
    savepoint: t.Any = connection.get_nested_transaction()
    while savepoint is not None:
        names.add(savepoint._savepoint)
        savepoint = savepoint._previous_nested
    return frozenset(names)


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


def _sqlstate(error: DBAPIError) -> str | None:
    # psycopg and psycopg2 use different names.
    return getattr(error.orig, "sqlstate", None) or getattr(error.orig, "pgcode", None)


def _is_bulk_dml(orm_execute_state: orm.ORMExecuteState) -> bool:
    """Return whether this is an ORM INSERT or UPDATE with a list of parameters.

    SQLAlchemy asks for the bind of the mapper for these, without the statement.
    """
    options = orm_execute_state.execution_options
    return any(
        getattr(options.get(name), "_dml_strategy", None) == "bulk"
        for name in ("_sa_orm_insert_options", "_sa_orm_update_options")
    )


def _is_dml_text(statement: TextClause) -> bool:
    cleaned = _strip_sql_literals_and_comments(statement.text)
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
    return text


_postgresql_dialect = postgresql.dialect()


def _json_text(value: sa.ColumnElement[t.Any]) -> sa.ColumnElement[str]:
    """Return the text of a value in JSON, which is how keys are recorded."""
    return sa.func.to_jsonb(value, type_=JSONB).op("#>>", return_type=sa.Text())(
        sa.literal_column("'{}'::text[]")
    )


def _utc_key_text(value: sa.ColumnElement[t.Any]) -> sa.ColumnElement[str] | None:
    """Return the text that a value has in JSON if the session's TimeZone is UTC.

    The triggers record keys in UTC, but the session that reads them may use another
    time zone. Return None if it does not matter for the type of the value.
    """
    type_ = value.type.dialect_impl(_postgresql_dialect)
    while isinstance(type_, sa.types.TypeDecorator):
        type_ = type_.load_dialect_impl(_postgresql_dialect)
        type_ = type_.dialect_impl(_postgresql_dialect)

    if isinstance(type_, sa.DateTime) and type_.timezone:
        text = _json_text(sa.func.timezone("UTC", value))
        return sa.case(
            (
                sa.func.isfinite(value),
                sa.func.regexp_replace(text, "( BC)?$", r"+00:00\1"),
            ),
            else_=text,
        )
    if isinstance(type_, TSTZRANGE):
        bounds = sa.func.concat(
            sa.case((sa.func.lower_inc(value), "["), else_="("),
            sa.case((sa.func.upper_inc(value), "]"), else_=")"),
        )
        text = _json_text(
            sa.func.tsrange(
                sa.func.timezone("UTC", sa.func.lower(value)),
                sa.func.timezone("UTC", sa.func.upper(value)),
                bounds,
            )
        )
        return sa.case(
            (value.is_(None), sa.null()),
            (sa.func.isempty(value), "empty"),
            else_=sa.func.regexp_replace(text, r"(:\d\d:\d\d(\.\d+)?)", r"\1+00", "g"),
        )
    return None


def _row_key_expressions(
    mapper: orm.Mapper[t.Any], identity: tuple[t.Any, ...]
) -> list[sa.ColumnElement[t.Any]]:
    """Return the keys that an object may have been recorded with."""
    recorded_in_session_time_zone = _row_key_expression(mapper, identity)
    if all(
        _utc_key_text(column) is None
        for column in mapper.local_table.c
        if column.primary_key
    ):
        return [recorded_in_session_time_zone]
    # Before 1.4.0, keys had the TimeZone of the session that wrote them. It is not known,
    # so assume that it is the one of the session that reads them.
    return [
        _row_key_expression(mapper, identity, in_utc=True),
        recorded_in_session_time_zone,
    ]


def _row_key_expression(
    mapper: orm.Mapper[t.Any], identity: tuple[t.Any, ...], *, in_utc: bool = False
) -> sa.ColumnElement[t.Any]:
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
    key_parts = []
    for column in local_pk_columns:
        if column not in value_by_column:
            table_name = getattr(mapper.local_table, "name", mapper.local_table)
            raise ImproperlyConfigured(
                f"Primary key column {column.name!r} on table "
                f"{table_name!r} does not correspond to an "
                "inherited primary key column"
            )
        value = sa.cast(
            sa.literal(value_by_column[column], type_=column.type), column.type
        )
        utc_text = _utc_key_text(value) if in_utc else None
        key_parts.append(_json_text(value) if utc_text is None else utc_text)
    return sa.func.jsonb_build_array(*key_parts, type_=JSONB)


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
        transaction_cls: type,
        activity_cls: type,
        schema_name: str,
        actor_cls: type | None,
        kwargs: dict[str, t.Any],
    ) -> None:
        self.audit = audit
        self.transaction_cls = transaction_cls
        self.activity_cls = activity_cls
        self.schema_name = schema_name
        self.actor_cls = actor_cls
        self.kwargs = kwargs
        self.listeners_attached = False
        self.entities_initialized = False
        self.entities_key: tuple[str, str] | None = None
        self.entities_owner: PostgreSQLAudit | None = None


_database_states: WeakKeyDictionary[SQLAlchemy, _DatabaseState] = WeakKeyDictionary()


class PostgreSQLAudit:
    Activity: t.Any
    Transaction: t.Any
    pg_audit_classes: set[type[Audit]]
    pg_audit_entities: OrderedSet[ReplaceableEntity]

    options: dict[str, t.Any]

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
        schema_name: str | None = None,
        default_schema: str | None = None,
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

        self.get_actor_id = actor_id_getter
        self.get_client_addr = client_address_getter

        self.options = kw
        self._app: Flask | None = None
        self._db: SQLAlchemy | None = None
        self._resolved_default_schema: str | None = None
        self._verified_binds: WeakSet[sa.Connection | sa.Engine] = WeakSet()
        # Open database transactions in which auditing was disabled at some point.
        self._disabled_transactions: WeakSet[sa.Transaction] = WeakSet()
        # Those of them in which it has not been enabled again since.
        self._paused_transactions: WeakSet[sa.Transaction] = WeakSet()
        self._warned_autocommit_pools: WeakSet[sa.Pool] = WeakSet()
        self._warned_missing_binds: WeakSet[sa.Connection | sa.Engine] = WeakSet()
        self._warned_unmigrated_binds: WeakSet[sa.Connection | sa.Engine] = WeakSet()
        self._non_postgres_binds: WeakSet[sa.Connection | sa.Engine] = WeakSet()
        # The actors of the writes that are not known to change an audited table, and of
        # the writes that followed them. Each has the savepoints that were active when
        # it was added, and is removed when one of them is rolled back.
        self._late_values: WeakKeyDictionary[
            sa.Transaction, list[tuple[frozenset[str], dict[str, t.Any]]]
        ] = WeakKeyDictionary()
        # The connections of these writes, which report the end of their transactions.
        self._late_connections: WeakSet[sa.Connection] = WeakSet()
        # Sessions with such a write in the current flush.
        self._late_flushes: WeakKeyDictionary[orm.Session, sa.Connection] = (
            WeakKeyDictionary()
        )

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
                "initializing PostgreSQLAudit."
            )

    def _probe_database(
        self, app: Flask, db: SQLAlchemy, *, has_override: bool = False
    ) -> tuple[str | None, t.Any]:
        try:
            with app.app_context(), db.engine.connect() as connection:
                version = connection.scalar(sa.text("SHOW server_version_num"))
                schema = connection.scalar(sa.text("SELECT current_schema()"))
                # Do not return a startup-inspected connection to the pool;
                # it could be inherited across fork by a preloaded worker.
                connection.detach()
        except (SQLAlchemyError, OSError, RuntimeError) as exc:
            if has_override:
                logger.warning(
                    "Could not inspect PostgreSQL database at init_app(); using "
                    "the default_schema override and skipping the server "
                    "version check: %s",
                    exc,
                )
            else:
                logger.warning(
                    "Could not inspect PostgreSQL database at init_app(); using "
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

    def _fetch_default_schema(self, app: Flask, db: SQLAlchemy) -> str | None:
        schema, version = self._probe_database(app, db)
        if version is not None:
            self._validate_server_version(version)
        return schema

    def _transaction_bind(
        self, session: orm.Session, clause: ClauseElement | None = None
    ) -> sa.Connection | sa.Engine | None:
        # get_bind() overrides expect a mapper, not a class.
        arguments: dict[str, t.Any] = {"mapper": self.Transaction.__mapper__}
        if clause is not None:
            arguments["clause"] = clause
        try:
            return session.get_bind(**arguments)
        except UnboundExecutionError:
            return None

    def _check_transaction_column_type(
        self,
        session: orm.Session,
        write_bind: sa.Connection | sa.Engine | None = None,
        transaction_bind: sa.Connection | sa.Engine | None = None,
        *,
        audited: bool = True,
    ) -> bool:
        """Return whether a write can record its transaction.

        Only a write that may be ``audited`` fails if the column has the old type.
        """
        bind = transaction_bind
        if bind is None:
            bind = self._transaction_bind(session)
        if bind is None:
            return False
        if bind in self._non_postgres_binds:
            return False
        # A migration can create, alter or drop the table between two writes, so the
        # result of an earlier check says nothing about the next one.
        is_migrating = _is_alembic_context_active()
        if bind in self._verified_binds and not is_migrating:
            return True
        dialect = getattr(bind, "dialect", None)
        if dialect is not None and getattr(dialect, "name", None) != "postgresql":
            self._non_postgres_binds.add(bind)
            return False
        connection = session.connection(
            bind_arguments={"bind": bind if write_bind is None else write_bind}
        )
        if not is_migrating:
            raw_version = connection.execute(
                sa.text("SHOW server_version_num")
            ).scalar()
            self._validate_server_version(raw_version)
        table = self.Transaction.__table__
        if table.schema is None:
            relname = table.name
        else:
            relname = (
                f"{quote_identifier(table.schema, schema=True)}."
                f"{quote_identifier(table.name)}"
            )
        type_name = connection.execute(
            sa.text(
                """
                SELECT t.typname
                FROM pg_attribute AS a
                JOIN pg_type AS t ON t.oid = a.atttypid
                WHERE a.attrelid = to_regclass(:relname)::oid
                  AND a.attname = 'native_transaction_id'
                  AND NOT a.attisdropped
                """
            ),
            {"relname": relname},
        ).scalar()
        if is_migrating:
            # Revisions older than the audit tables, or than their xid8 columns, are
            # expected here. They cannot record an actor, but must not fail.
            return type_name == "xid8"
        if type_name is None:
            if bind not in self._warned_missing_binds:
                logger.warning(
                    "Could not find %s.native_transaction_id; skipping the xid8 "
                    "type check and transaction row creation",
                    relname,
                )
                self._warned_missing_binds.add(bind)
            return False
        if type_name != "xid8" and not audited:
            if bind not in self._warned_unmigrated_binds:
                logger.warning(
                    "%s.native_transaction_id has type %r instead of xid8; writes to "
                    "audited tables fail until the generated bigint-to-xid8 "
                    "migration has run, and changes that other writes cause in "
                    "audited tables may be recorded without a transaction",
                    relname,
                    type_name,
                )
                self._warned_unmigrated_binds.add(bind)
            return False
        if type_name != "xid8":
            raise ImproperlyConfigured(
                f"{relname}.native_transaction_id has type {type_name!r}, "
                "but xid8 is required. Run the generated bigint-to-xid8 "
                "migration before deploying this version; see the README "
                "section 'Upgrading to 1.2.0 or later?'."
            )
        self._verified_binds.add(bind)
        return True

    def _resolve_default_schema(self) -> str:
        if self._resolved_default_schema is not None:
            return self._resolved_default_schema
        if self._default_schema_override is not None:
            self._resolved_default_schema = self._default_schema_override
            return self._resolved_default_schema
        if self._app is not None and self._db is not None:
            schema = self._fetch_default_schema(self._app, self._db)
            self._resolved_default_schema = schema or "public"
            return self._resolved_default_schema
        return "public"

    def _audit_schema_name(self) -> str:
        return self.schema_name or self._resolve_default_schema()

    def _resolve_table_schema(self, table: sa.Table) -> str:
        return table.schema or self._resolve_default_schema()

    @property
    def context(self):
        schema_name = self._audit_schema_name()
        schema_prefix = f"{quote_identifier(schema_name, schema=True)}."
        ctx = {
            "schema_name": schema_name,
            "schema_prefix": schema_prefix,
            "revoke_cmd": f"REVOKE ALL ON {schema_prefix}pga_activity FROM public;",
        }
        if self.options.get("jsonb_subtract_verbose"):
            ctx["jsonb_subtract_join_type"] = "FULL"
        return ctx

    @property
    def func(self) -> "_FunctionGenerator":
        schema_name = self._audit_schema_name()
        if schema_name and schema_name != "public":
            return t.cast("_FunctionGenerator", _AuditFunctionNamespace(schema_name))
        return sa.func

    def _disable_connection(
        self, connection: sa.Connection, session: orm.Session | None = None
    ) -> None:
        if connection.dialect.name != "postgresql":
            return
        if _has_autocommit(connection):
            # SET LOCAL would end with the statement, or with an explicit transaction.
            # Undo this when the transaction of the sa.Connection ends.
            connection.info[_DISABLED_IN_AUTOCOMMIT] = True
            for event_name, handler in (
                ("commit", self._enable_after_commit),
                ("rollback", _enable_after_rollback),
            ):
                if not event.contains(connection, event_name, handler):
                    event.listen(connection, event_name, handler)
            connection.execute(sa.text("SET flask_pga.enable_audit = 'false'"))
        else:
            connection.execute(self.set_local("'false'"))
        transaction = connection.get_transaction()
        if transaction is not None:
            self._disabled_transactions.add(transaction)
            self._paused_transactions.add(transaction)
        if session is not None:
            disabled = _pg_audit_disabled_sessions.get()
            if disabled is not None and session in disabled.counts:
                connections = disabled.connections.setdefault(session, [])
                if connection not in connections:
                    connections.append(connection)

    def _enable_after_commit(self, connection: sa.Connection) -> None:
        if not _is_disabled_in_autocommit(connection):
            return
        if not _is_idle(connection.connection.dbapi_connection):
            # The actor belongs in the same transaction. The listener that adds it may
            # be registered after this one, and then finds nothing left to do.
            self.receive_connection_commit(connection)
            # psycopg2 commits only a transaction that it began itself. An error must
            # reach the application, because its writes are lost then.
            try:
                connection.exec_driver_sql("COMMIT")
            finally:
                # SQLAlchemy reports no rollback after a failed commit.
                _enable_in_autocommit(connection)
        else:
            _enable_in_autocommit(connection)

    def _disable_open_connections(self, session: orm.Session) -> None:
        self._disable_connections(_open_connections(session), session)

    def _disable_connections(
        self, connections: t.Iterable[sa.Connection], session: orm.Session
    ) -> None:
        for connection in connections:
            try:
                self._disable_connection(connection, session)
            except (InternalError, PendingRollbackError):
                # A failed transaction accepts no writes. Rolling it back gets here
                # again for a savepoint, or to after_begin otherwise.
                continue

    def _restore_connections(self, connections: t.Iterable[sa.Connection]) -> None:
        """Enable connections again where a savepoint may have kept them disabled.

        Rolling back a savepoint restores the setting from when it was created,
        which may have been inside a ``disable()`` block that has ended since.
        """
        disabled = _pg_audit_disabled_sessions.get()
        in_use = (
            [c for held in disabled.connections.values() for c in held]
            if disabled is not None
            else []
        )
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
                    connection.execute(self.set_local("'true'"))
                except (DBAPIError, PendingRollbackError):
                    # A failed transaction must be rolled back, which also undoes
                    # SET LOCAL false; do not block restoring the other connections.
                    continue
            transaction = connection.get_transaction()
            # Rolling back an explicit transaction can still undo the reset.
            if transaction is not None and not _is_disabled_in_autocommit(connection):
                self._paused_transactions.discard(transaction)

    def _sync_connections(self, session: orm.Session) -> None:
        """Apply a change of ``pg_audit_enabled`` to transactions that are open."""
        if not self._is_enabled_for_session(session):
            self._disable_connections(
                [
                    connection
                    for connection in _open_connections(session)
                    if connection.get_transaction() not in self._paused_transactions
                    # An explicit transaction may have changed the setting.
                    or _has_autocommit(connection)
                ],
                session,
            )
        elif self._paused_transactions:
            self._restore_connections(
                [
                    connection
                    for connection in _open_connections(session)
                    if connection.get_transaction() in self._paused_transactions
                ]
            )

    @contextmanager
    def disable(self, session: orm.Session | orm.scoped_session[t.Any]):
        """Disable auditing for the given session.

        Only this session's connection is switched off; other sessions keep
        auditing enabled, including transactions already open or started inside
        the block. A ``scoped_session`` is resolved once on entry, so a new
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
        finally:
            remaining = disabled.counts[actual_session] - 1
            if remaining:
                disabled.counts[actual_session] = remaining
            else:
                disabled.counts.pop(actual_session, None)
                connections = disabled.connections.pop(actual_session, [])
                # Otherwise _sync_connections() does this once the flag is set again.
                if self._is_enabled_for_session(actual_session):
                    self._enable_connections(connections)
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
        if not isinstance(statement, TextClause) and not audit_mappers:
            table = getattr(statement, "table", None)
            if table is self.Transaction.__table__ or table is self.Activity.__table__:
                return
        for mapper in audit_mappers:
            _validate_audit_args(mapper.class_, mapper)
        session = orm_execute_state.session
        self._sync_connections(session)
        bind_arguments = getattr(orm_execute_state, "bind_arguments", None) or {}
        is_sharded = isinstance(session, ShardedSession)
        shard_id = _named_shard(orm_execute_state) if is_sharded else None
        if shard_id is not None:
            bind_arguments = {**bind_arguments, "shard_id": shard_id}
        try:
            statement_bind = session.get_bind(**bind_arguments)
        except UnboundExecutionError:
            return
        except Exception:
            if is_sharded and shard_id is None and bind_arguments.get("mapper") is None:
                # Only the execute chooser can route this, maybe to several shards.
                # There is no single bind to attribute before that.
                return
            raise
        mapper = orm_execute_state.bind_mapper
        if mapper is not None and _is_bulk_dml(orm_execute_state):
            try:
                mapper_bind = session.get_bind(mapper=mapper.base_mapper)
            except UnboundExecutionError:
                return
            # Keep a connection that was given for the statement: the session uses it
            # for its engine as well, but cannot add it after the engine.
            if not _is_same_database(mapper_bind, statement_bind):
                statement_bind = mapper_bind
        # For a named shard, asking the mapper chooser again could
        # select a different database than the one receiving the write.
        transaction_bind = (
            self._transaction_bind(session) if shard_id is None else statement_bind
        )
        if not _is_same_database(transaction_bind, statement_bind):
            # get_bind() may choose the bind by the kind of statement, for example to
            # send only writes to a leader.
            write = (
                sa.update
                if orm_execute_state.is_update
                else sa.delete
                if orm_execute_state.is_delete
                else sa.insert
            )
            transaction_bind = self._transaction_bind(
                session, write(self.Transaction.__table__)
            )
        if not _is_same_database(transaction_bind, statement_bind):
            return
        audited = bool(audit_mappers) or self._writes_audited_table(statement)
        if audited:
            self._insert_transaction(session, statement_bind, transaction_bind)
            return
        connection = self._attribute_late(
            session, statement_bind, transaction_bind, audited=audited is None
        )
        if connection is None or not _can_invoke_statement(session, bind_arguments):
            return
        result = orm_execute_state.invoke_statement()
        self._fill_placeholder_late(connection)
        return result

    def _audited_tables(self) -> set[sa.FromClause]:
        return {sa.inspect(cls).local_table for cls in self.pg_audit_classes}

    def _targets_audited_table(self, targets: t.Iterable[t.Any]) -> bool | None:
        """Return whether one of the tables is audited.

        ``None`` means that it cannot be told, for example because a target is not
        known, or is another object with the name of an audited table.
        """
        tables = self._audited_tables()
        names = {getattr(table, "name", None) for table in tables}
        result: bool | None = False
        for target in targets:
            if target in tables:
                return True
            if not isinstance(target, sa.Table) or target.name in names:
                result = None
        return result

    def _writes_audited_table(self, statement: t.Any) -> bool | None:
        """Return whether DML writes to an audited table by itself, if known."""
        if not isinstance(statement, ClauseElement) or isinstance(
            statement, TextClause
        ):
            return None
        return self._targets_audited_table(
            getattr(element, "table", None)
            for element in _iterate_elements(statement)
            if getattr(element, "is_dml", False) or _is_textual_dml(element)
        )

    def _flushes_audited_table(self, session: orm.Session) -> bool | None:
        """Return whether a class without ``Audit`` changes an audited table."""
        return self._targets_audited_table(
            table
            for obj in (
                *session.new,
                *session.deleted,
                *(obj for obj in session.dirty if session.is_modified(obj)),
            )
            for table in sa.inspect(obj).mapper.tables
        )

    def receive_before_flush(self, session: orm.Session, flush_context, instances):
        self._late_flushes.pop(session, None)
        modified = is_session_modified(session)
        if not (modified or session.new or session.deleted or session.dirty):
            return
        self._sync_connections(session)
        transaction_bind = self._transaction_bind(session)
        if transaction_bind is None:
            return
        write_binds: set[sa.Connection | sa.Engine] = set()
        # A flush asks for the bind of the base mapper of every object.
        for mapper in {
            sa.inspect(obj).mapper.base_mapper
            for obj in (*session.new, *session.deleted, *session.dirty)
        }:
            try:
                bind = session.get_bind(mapper=mapper)
            except UnboundExecutionError:
                continue
            if _is_same_database(transaction_bind, bind):
                write_binds.add(bind)
        if write_binds:
            # The session uses one connection for all of these. It must be a given
            # one if there is any, because it cannot be added after the engine.
            write_bind = min(write_binds, key=lambda b: isinstance(b, sa.Engine))
            audited = modified or self._flushes_audited_table(session)
            if audited:
                self._insert_transaction(session, write_bind, transaction_bind)
                return
            connection = self._attribute_late(
                session, write_bind, transaction_bind, audited=audited is None
            )
            if connection is not None:
                self._late_flushes[session] = connection

    def receive_after_flush(self, session: orm.Session, flush_context):
        connection = self._late_flushes.pop(session, None)
        if connection is not None:
            self._fill_placeholder_late(connection)

    def receive_connection_commit(self, connection: sa.Connection, *_: t.Any) -> None:
        """Add the actor for direct writes that followed the last one of the session.

        The session's own commit events are too early for this: its last flush and
        other listeners come later, and the caller may commit a given connection.
        """
        transaction = connection.get_transaction()
        if transaction is None or connection.invalidated:
            return
        values = self._known_values(transaction)
        self._late_values.pop(transaction, None)
        if values is None:
            return
        table = self.Transaction.__table__
        try:
            # An error must not discard the writes of the application, for example if
            # its current role cannot read the table, or a migration has dropped it.
            with connection.begin_nested():
                # Reading works in a transaction that has become read-only as well.
                if connection.scalar(
                    sa.select(
                        sa.exists().where(
                            _is_current_transaction(table), _has_no_actor(table)
                        )
                    ),
                    execution_options=_UNTRANSLATED,
                ):
                    self._fill_placeholder(connection, values)
        except InvalidRequestError as error:
            # The connection accepts no statements now, for example inside the block of
            # a savepoint that was rolled back.
            self._warn_unchecked_actor(error)
        except DBAPIError as error:
            if error.connection_invalidated:
                raise
            # Committing a failed transaction rolls it back. Without the table there is
            # nothing to do.
            if _sqlstate(error) not in ("25P02", "42P01"):
                self._warn_unchecked_actor(error.orig)

    def _warn_unchecked_actor(self, reason: BaseException | None) -> None:
        logger.warning(
            "Could not check whether audited changes in this transaction have an "
            "actor: %s",
            reason,
        )

    def receive_rollback_savepoint(
        self, connection: sa.Connection, name: str, *_: t.Any
    ) -> None:
        transaction = connection.get_transaction()
        if transaction is not None and transaction in self._late_values:
            self._late_values[transaction] = [
                (savepoints, values)
                for savepoints, values in self._late_values[transaction]
                if name not in savepoints
            ]

    def receive_after_begin(self, session: orm.Session, transaction, connection):
        if self._is_enabled_for_session(session):
            self._restore_connections([connection])
        else:
            self._disable_connections([connection], session)

    def receive_after_soft_rollback(self, session: orm.Session, transaction):
        if not (session.in_transaction() and session.is_active):
            return
        if not self._is_enabled_for_session(session):
            self._disable_open_connections(session)
        else:
            self._restore_connections(_open_connections(session))

    def insert_transaction(self, session: orm.Session):
        self._insert_transaction(_resolve_session(session))

    def _insert_transaction(
        self,
        session: orm.Session,
        write_bind: sa.Connection | sa.Engine | None = None,
        transaction_bind: sa.Connection | sa.Engine | None = None,
    ) -> None:
        """Record the actor in the transaction that a write on ``write_bind`` uses."""
        connection = self._attributable_connection(
            session, write_bind, transaction_bind
        )
        if connection is None:
            return
        values = self._next_values(connection)
        self._fill_placeholder(connection, values)
        table = self.Transaction.__table__
        connection.execute(
            postgresql.insert(table)
            .from_select(
                [
                    "native_transaction_id",
                    "issued_at",
                    "client_addr",
                    "actor_id",
                ],
                sa.select(
                    sa.func.pg_current_xact_id(),
                    _current_time(),
                    sa.literal(
                        values["client_addr"],
                        type_=table.c.client_addr.type,
                    ),
                    sa.literal(
                        values["actor_id"],
                        type_=table.c.actor_id.type,
                    ),
                ).where(
                    ~sa.exists(
                        sa.select(1)
                        .select_from(table)
                        .where(_is_current_transaction(table))
                    )
                ),
            )
            # The unique constraint used before 1.3.0 also rejects an old row
            # with a reused transaction ID, which must not fail the write.
            .on_conflict_do_nothing(),
            execution_options=_UNTRANSLATED,
        )

    def _attributable_connection(
        self,
        session: orm.Session,
        write_bind: sa.Connection | sa.Engine | None,
        transaction_bind: sa.Connection | sa.Engine | None,
        *,
        audited: bool = True,
    ) -> sa.Connection | None:
        """Return the connection of a write if it can record an actor."""
        if write_bind is None:
            write_bind = self._transaction_bind(session)
        if (
            write_bind is None
            or not self._is_enabled_for_session(session)
            or not self._check_transaction_column_type(
                session, write_bind, transaction_bind, audited=audited
            )
        ):
            return None
        connection = session.connection(bind_arguments={"bind": write_bind})
        if self._is_autocommit(connection):
            return None
        if connection.get_transaction() is None:
            # The caller has committed a connection that the session still uses.
            connection.begin()
        return connection

    def _actor_values(self) -> dict[str, t.Any]:
        return {
            "client_addr": _normalize_client_addr(self.get_client_addr()),
            "actor_id": self.get_actor_id(),
        }

    def _known_values(self, transaction: sa.Transaction | None) -> dict | None:
        """Return the actor for direct writes in a transaction, if there is one."""
        history = None if transaction is None else self._late_values.get(transaction)
        return history[-1][1] if history else None

    def _next_values(self, connection: sa.Connection) -> dict[str, t.Any]:
        """Return the actor for the next write of the session on a connection.

        Direct writes since an earlier write keep the actor of that write.
        """
        values = self._actor_values()
        transaction = connection.get_transaction()
        known = self._known_values(transaction)
        if transaction is None or known is None or known == values:
            return values
        if values["actor_id"] is None:
            # For example after a logout.
            return known
        self._fill_placeholder(connection, known)
        self._late_values[transaction].append((_active_savepoints(connection), values))
        return values

    def _attribute_late(
        self,
        session: orm.Session,
        write_bind: sa.Connection | sa.Engine,
        transaction_bind: sa.Connection | sa.Engine | None,
        *,
        audited: bool,
    ) -> sa.Connection | None:
        """Prepare a write that is not known to change an audited table.

        A trigger or a cascade may still change one. Then the audit trigger writes a
        placeholder row, which ``_fill_placeholder_late()`` gives the actor afterwards.
        Writing the row first would leave it unused in every other case.
        """
        connection = self._attributable_connection(
            session, write_bind, transaction_bind, audited=audited
        )
        transaction = None if connection is None else connection.get_transaction()
        if connection is None or transaction is None:
            return None
        values = self._next_values(connection)
        if all(value is None for value in values.values()):
            return None
        if self._known_values(transaction) is None:
            self._late_values[transaction] = [(_active_savepoints(connection), values)]
        if connection not in self._late_connections:
            self._late_connections.add(connection)
            for event_name in ("commit", "prepare_twophase", "commit_twophase"):
                event.listen(connection, event_name, self.receive_connection_commit)
            event.listen(
                connection, "rollback_savepoint", self.receive_rollback_savepoint
            )
        return connection

    def _fill_placeholder_late(self, connection: sa.Connection) -> None:
        values = self._known_values(connection.get_transaction())
        if values is not None:
            self._fill_placeholder(connection, values)

    def _fill_placeholder(
        self, connection: sa.Connection, values: dict[str, t.Any]
    ) -> None:
        """Add the actor to the row of the current transaction if it has none."""
        table = self.Transaction.__table__
        connection.execute(
            sa.update(table)
            .where(
                _is_current_transaction(table),
                _has_no_actor(table),
            )
            .values(**values),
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
        # Engines made by execution_options() share the pool of their parent.
        pool = connection.engine.pool
        if pool not in self._warned_autocommit_pools:
            self._warned_autocommit_pools.add(pool)
            logger.warning(
                "Session writes in AUTOCOMMIT mode are recorded without an actor and "
                "client address, because each statement is its own transaction"
            )
        return True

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
        )

    def attach_listeners(self):
        for event_name, handler in self._session_listeners():
            if not event.contains(orm.Session, event_name, handler):
                event.listen(orm.Session, event_name, handler)

    def remove_listeners(self):
        for event_name, handler in self._session_listeners():
            if event.contains(orm.Session, event_name, handler):
                event.remove(orm.Session, event_name, handler)
        # Connections that are still open may report their commit.
        self._late_values.clear()

    def register_triggers(self):
        register_triggers(self)

    def setup_db(self):
        setup_db(self)

    def init_app(self, app: Flask, db: SQLAlchemy, **kwargs):
        base: type[orm.DeclarativeBase] = db.Model  # type: ignore
        if self._resolved_default_schema is not None:
            default_schema = self._resolved_default_schema
        else:
            probed_schema, version = self._probe_database(
                app, db, has_override=self._default_schema_override is not None
            )
            if version is not None:
                self._validate_server_version(version)
            default_schema = self._default_schema_override or probed_schema
        requested_schema = self.schema_name or default_schema or "public"

        state = _database_states.get(db)
        requested_actor = self._resolve_actor_cls(base)
        if state is not None:
            if requested_schema != state.schema_name:
                raise ImproperlyConfigured(
                    f"PostgreSQLAudit is already initialized on this database "
                    f"for schema {state.schema_name!r}; cannot initialize it "
                    f"for schema {requested_schema!r}. Create a separate "
                    "SQLAlchemy instance or migrate the audit tables instead."
                )
            if requested_actor is not state.actor_cls:
                raise ImproperlyConfigured(
                    "PostgreSQLAudit is already initialized on this database "
                    "with a different actor_cls."
                )
            if kwargs != state.kwargs:
                raise ImproperlyConfigured(
                    "PostgreSQLAudit is already initialized on this database "
                    "with different init_app() keyword arguments."
                )

        self.Base = base
        self._app = app
        self._db = db
        self._resolved_default_schema = default_schema or "public"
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
            self.Transaction = state.transaction_cls
            self.Activity = state.activity_cls
        else:
            self.Transaction = transaction_model_factory(
                self.Base,
                actor_cls=requested_actor,
                schema_name=self.schema_name,
                **kwargs,
            )

            self.Activity = activity_model_factory(
                self.Base,
                transaction_cls=self.Transaction,
                schema_name=self.schema_name,
                **kwargs,
            )
            state = _DatabaseState(
                audit=self,
                transaction_cls=self.Transaction,
                activity_cls=self.Activity,
                schema_name=requested_schema,
                actor_cls=requested_actor,
                kwargs=dict(kwargs),
            )
            _database_states[db] = state

        self.pg_audit_classes = get_audit_models(self.Base.registry)
        _registry_audits[self.Base.registry] = self
        inject_model_metadata(self.pg_audit_classes, schema=self._audit_schema_name())
        for mapper in sorted(
            self.Base.registry.mappers,
            key=lambda m: len(list(m.iterate_to_root())),
        ):
            if mapper.configured:
                _configure_audit_mapper(mapper, mapper.class_)

        entity_key = (requested_schema, repr(sorted(self.options.items())))
        if (
            not state.entities_initialized
            or state.entities_key != entity_key
            or state.entities_owner is not self
        ):
            if state.entities_initialized and state.entities_owner is not None:
                unregister_entities(state.entities_owner.pg_audit_entities)
            self.pg_audit_entities = OrderedSet()
            self.setup_db()
            state.entities_initialized = True
            state.entities_key = entity_key
            state.entities_owner = self

        if not state.listeners_attached:
            self.attach_listeners()
            state.listeners_attached = True

        app.extensions["postgresql-audit"] = self

    def _register_late_model(
        self, class_: type[Audit], mapper: orm.Mapper[t.Any] | None = None
    ) -> None:
        self.pg_audit_classes.add(class_)
        _validate_audit_args(class_, mapper, check_columns=False)
        register_model_triggers(self, class_, mapper, validate_columns=False)

    def fetch_activity(self, obj: type[Audit] | Audit | t.Sequence[Audit]):
        stmt = (
            sa.select(
                self.Activity.id,
                self.Activity.verb,
                self.Activity.table_name,
                self.Activity.issued_at.label("activity_timestamp"),
                self.Transaction.issued_at.label("transaction_timestamp"),
                self.Transaction.client_addr.label("transaction_addr"),
                self.Transaction.actor_id.label("transaction_actor"),
                self.Activity.old_data,
                self.Activity.changed_data,
                self.Activity.schema_name,
                self.Activity.row_key,
                self.Activity.transaction_id,
            )
            .select_from(self.Activity)
            .outerjoin(self.Transaction)
            .order_by(self.Activity.id.desc())
        )

        def invalid_input(value: object) -> t.NoReturn:
            raise TypeError(
                "fetch_activity() expects an Audit model class, an Audit instance, "
                "or a sequence of Audit instances; got "
                f"{type(value).__name__}"
            )

        if inspect.isclass(obj):
            if not issubclass(obj, Audit) or not hasattr(obj, "__table__"):
                invalid_input(obj)
            mapper = sa.inspect(obj)
            class_conditions = [
                sa.and_(
                    self.Activity.table_name == table.name,
                    self.Activity.schema_name == self._resolve_table_schema(table),
                )
                for table in (
                    t.cast(sa.Table, chain_mapper.local_table)
                    for chain_mapper in _mapper_inheritance_chain(mapper)
                )
            ]
            if len(class_conditions) == 1:
                stmt = stmt.filter(class_conditions[0])
            else:
                stmt = stmt.filter(sa.or_(*class_conditions))

        else:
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
            conditions = []
            for class_, objs in objects_by_class.items():
                mapper = sa.inspect(class_)
                identities = []
                for o in objs:
                    identity = sa.inspect(o).identity
                    if identity is not None:
                        identities.append(identity)
                if not identities:
                    continue
                for chain_mapper in _mapper_inheritance_chain(mapper):
                    table = t.cast(sa.Table, chain_mapper.local_table)
                    row_keys = [
                        row_key
                        for identity in identities
                        for row_key in _row_key_expressions(chain_mapper, identity)
                    ]
                    conditions.append(
                        sa.and_(
                            self.Activity.table_name == table.name,
                            self.Activity.schema_name
                            == self._resolve_table_schema(table),
                            # For the index, see activity_model_factory().
                            _row_key_hash(self.Activity.row_key).in_(
                                [_row_key_hash(row_key) for row_key in row_keys]
                            ),
                            self.Activity.row_key.in_(row_keys),
                        )
                    )

            if not conditions:
                return stmt.filter(sa.false())
            if len(conditions) == 1:
                stmt = stmt.filter(conditions[0])
            else:
                stmt = stmt.filter(sa.or_(*conditions))

        return stmt
