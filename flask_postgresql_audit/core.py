import copy
import inspect
import ipaddress
import logging
import typing as t
import warnings
from contextlib import contextmanager
from contextvars import ContextVar, Token

import sqlalchemy as sa
from alembic_utils.replaceable_entity import ReplaceableEntity
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event, orm
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError, PendingRollbackError, SADeprecationWarning
from sqlalchemy.orm.interfaces import MANYTOMANY, ONETOMANY
from sqlalchemy.util import OrderedSet

from .alembic import register_triggers, setup_db
from .models import activity_model_factory, transaction_model_factory
from .utils import load_template

logger = logging.getLogger(__name__)

_pg_audit_enabled: ContextVar[bool] = ContextVar("pg_audit_enabled", default=True)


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
            cls.__audit_args__ = copy.deepcopy(getattr(cls, "__audit_args__", {}))
        super().__init_subclass__(*args, **kwargs)


def get_modified_columns(obj: orm.DeclarativeBase):
    modified: set[sa.ColumnElement[t.Any]] = set()
    state = sa.inspect(obj)
    mapper = state.mapper
    for key, attr in state.attrs.items():
        if key in mapper.synonyms:
            continue
        if not attr.history.has_changes():
            continue

        prop = mapper.attrs[key]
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


def _table_schema(table: sa.Table) -> str:
    return table.schema or "public"


def _configure_audit_mapper(mapper: orm.Mapper[t.Any], class_: type[t.Any]) -> None:
    if not issubclass(class_, Audit):
        return
    if "__audit_configured__" in class_.__dict__:
        return
    if not hasattr(class_, "__audit_schema__"):
        return

    fn_ = sa.func
    if class_.__audit_schema__ and class_.__audit_schema__ != "public":
        fn_ = getattr(sa.func, class_.__audit_schema__)

    table = class_.__table__
    jsonb = sa.func.to_jsonb(table.table_valued())

    relid = orm.column_property(
        fn_.get_table_relid(_qualified_table_name(table)),
        deferred=True,
        group="__audit__",
    )
    rowkey = orm.column_property(
        fn_.get_pk_values(relid, jsonb),
        deferred=True,
        group="__audit__",
    )

    if hasattr(class_, "__audit_relid__") or hasattr(class_, "__audit_rowkey__"):
        # Joined-table subclasses override inherited mapped attributes; SQLAlchemy
        # deprecates this, but configuring the subclass table requires it until a
        # non-overriding mechanism is available.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SADeprecationWarning)
            mapper.add_property("__audit_relid__", relid)
            mapper.add_property("__audit_rowkey__", rowkey)
    else:
        mapper.add_property("__audit_relid__", relid)
        mapper.add_property("__audit_rowkey__", rowkey)

    class_.__audit_configured__ = True


event.listen(orm.Mapper, "mapper_configured", _configure_audit_mapper)


def inject_model_metadata(models: t.Iterable[type[Audit]], **kwargs):
    kwargs.setdefault("schema", "public")

    for m in models:
        for k, v in kwargs.items():
            setattr(m, f"__audit_{k}__", v)


def is_object_modified(obj: object):
    if isinstance(obj, Audit):
        excluded = set(obj.__class__.__audit_args__.get("exclude", []))
        modified = {col.name for col in get_modified_columns(obj)}  # type: ignore
        return bool(modified - excluded)
    return False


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
    for obj in session.new:
        if isinstance(obj, Audit) or _has_audited_relationship_change(obj):
            return True
    for obj in session.deleted:
        if (
            isinstance(obj, Audit)
            or _has_audited_relationship_change(obj)
            or _has_audited_delete_cascade(obj)
        ):
            return True
    for obj in session.dirty:
        if isinstance(obj, Audit) and is_object_modified(obj):
            return True
        if _has_audited_relationship_change(obj):
            return True
    return False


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


def _row_key_expression(
    mapper: orm.Mapper[t.Any], identity: tuple[t.Any, ...]
) -> sa.ColumnElement[t.Any]:
    value_by_column: dict[sa.ColumnElement[t.Any], t.Any] = {}
    for base_column, value in zip(mapper.primary_key, identity, strict=True):
        value_by_column[base_column] = value
        # _equivalent_columns is SQLAlchemy's internal map of equivalent
        # primary key columns across joined-table inheritance.
        for equivalent in mapper._equivalent_columns.get(base_column, ()):
            value_by_column[equivalent] = value
    local_pk_columns = [column for column in mapper.local_table.c if column.primary_key]
    key_parts = []
    for column in local_pk_columns:
        if column not in value_by_column:
            table_name = getattr(mapper.local_table, "name", mapper.local_table)
            raise ImproperlyConfigured(
                f"Primary key column {column.name!r} on table "
                f"{table_name!r} does not correspond to an "
                "inherited primary key column"
            )
        key_parts.append(
            sa.func.to_jsonb(
                sa.cast(
                    sa.literal(value_by_column[column], type_=column.type),
                    column.type,
                )
            ).op("#>>")(sa.literal_column("'{}'::text[]"))
        )
    return sa.func.jsonb_build_array(*key_parts)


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


class PostgreSQLAudit:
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

    def __init__(
        self,
        *,
        actor_cls: str | None = None,
        actor_id_getter: t.Callable[[], t.Any] = _default_actor_id,
        client_address_getter: t.Callable[[], t.Any] = _default_client_addr,
        schema_name: str | None = None,
        **kw,
    ):
        self._actor_cls = actor_cls
        self.schema_name = schema_name

        self.get_actor_id = actor_id_getter
        self.get_client_addr = client_address_getter

        self.options = kw

    @property
    def context(self):
        ctx = {"schema_name": self.schema_name or "public"}
        ctx["schema_prefix"] = f"{ctx['schema_name']}."
        ctx["revoke_cmd"] = f"REVOKE ALL ON {ctx['schema_prefix']}activity FROM public;"
        if "jsonb_subtract_verbose" in self.options:
            ctx["jsonb_subtract_join_type"] = "FULL"
        return ctx

    @property
    def func(self) -> "_FunctionGenerator":
        if self.schema_name and self.schema_name != "public":
            return getattr(sa.func, self.schema_name)
        return sa.func

    def _disable_connection(
        self, connection: sa.Connection, session: orm.Session | None = None
    ) -> None:
        connection.execute(self.set_local("'false'"))
        if session is not None:
            disabled = _pg_audit_disabled_sessions.get()
            if disabled is not None and session in disabled.counts:
                connections = disabled.connections.setdefault(session, [])
                if connection not in connections:
                    connections.append(connection)

    def _enable_connections(self, connections: list[sa.Connection]) -> None:
        for connection in connections:
            if (
                connection.closed
                or connection.invalidated
                or not connection.in_transaction()
            ):
                # A closed or invalidated connection has no transaction left
                # to re-enable; rolling back also undoes SET LOCAL false.
                continue
            try:
                connection.execute(self.set_local("'true'"))
            except (DBAPIError, PendingRollbackError):
                # A failed transaction must be rolled back, which also undoes
                # SET LOCAL false; do not block restoring the other connections.
                continue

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
            connection = actual_session.connection()
            # after_begin may already have sent this for a new transaction.
            self._disable_connection(connection, actual_session)
            yield
        finally:
            remaining = disabled.counts[actual_session] - 1
            if remaining:
                disabled.counts[actual_session] = remaining
            else:
                disabled.counts.pop(actual_session, None)
                connections = disabled.connections.pop(actual_session, [])
                self._enable_connections(connections)
            if not disabled.counts and token is not None:
                _pg_audit_disabled_sessions.reset(token)

    def set_local(self, value: t.Any, var: str = "enable_audit"):
        return sa.text(f"SET LOCAL flask_pga.{var} = {value}")

    def render_tmpl(self, tmpl_name: str, **kwargs):
        return load_template(tmpl_name).substitute(**self.context)

    def receive_do_orm_execute(self, orm_execute_state: orm.ORMExecuteState):
        if (
            orm_execute_state.is_insert
            or orm_execute_state.is_update
            or orm_execute_state.is_delete
        ) and any(
            issubclass(mapper.class_, Audit) for mapper in orm_execute_state.all_mappers
        ):
            self.insert_transaction(orm_execute_state.session)

    def receive_before_flush(self, session: orm.Session, flush_context, instances):
        if is_session_modified(session):
            self.insert_transaction(session)

    def receive_after_begin(self, session: orm.Session, transaction, connection):
        if not self._is_enabled_for_session(session):
            self._disable_connection(connection, session)

    def receive_after_soft_rollback(self, session: orm.Session, transaction):
        if (
            not self._is_enabled_for_session(session)
            and session.in_transaction()
            and session.is_active
        ):
            self._disable_connection(session.connection(), session)

    def insert_transaction(self, session: orm.Session):
        session = _resolve_session(session)
        if self._is_enabled_for_session(session):
            values = {
                "native_transaction_id": sa.func.pg_current_xact_id(),
                "issued_at": sa.text("NOW() AT TIME ZONE 'UTC'"),
                "client_addr": _normalize_client_addr(self.get_client_addr()),
                "actor_id": self.get_actor_id(),
            }

            session.execute(
                pg_insert(self.Transaction)
                .values(**values)
                .on_conflict_do_nothing(
                    constraint="pga_transaction_unique_native_tx_id"
                )
            )

    @property
    def actor_cls(self) -> type | None:
        if isinstance(self._actor_cls, str):
            if not self.Base:
                raise ImproperlyConfigured(
                    "This manager does not have declarative base set up yet. "
                    "Call init method to set up this manager."
                )
            try:
                return self.Base.registry._class_registry[self._actor_cls]  # type: ignore
            except KeyError:
                raise ImproperlyConfigured(
                    "Could not build relationship between PGAuditActivity"
                    f" and {self._actor_cls}. {self._actor_cls} was not found in declarative class "
                    "registry. Either configure VersioningManager to "
                    "use different actor class or disable this "
                    "relationship by setting it to None."
                )
        return self._actor_cls

    def attach_listeners(self):
        event.listen(orm.Session, "before_flush", self.receive_before_flush)
        event.listen(orm.Session, "do_orm_execute", self.receive_do_orm_execute)
        event.listen(orm.Session, "after_begin", self.receive_after_begin)
        event.listen(
            orm.Session, "after_soft_rollback", self.receive_after_soft_rollback
        )

    def remove_listeners(self):
        event.remove(orm.Session, "before_flush", self.receive_before_flush)
        event.remove(orm.Session, "do_orm_execute", self.receive_do_orm_execute)
        event.remove(orm.Session, "after_begin", self.receive_after_begin)
        event.remove(
            orm.Session, "after_soft_rollback", self.receive_after_soft_rollback
        )

    def register_triggers(self):
        register_triggers(self)

    def setup_db(self):
        setup_db(self)

    def init_app(self, app: Flask, db: SQLAlchemy, **kwargs):
        self.pg_audit_enabled = True
        self.pg_audit_entities = OrderedSet()

        self.Base: type[orm.DeclarativeBase] = db.Model  # type: ignore

        self.Transaction = transaction_model_factory(
            self.Base,
            actor_cls=self.actor_cls,
            schema_name=self.schema_name,
            **kwargs,
        )

        self.Activity = activity_model_factory(
            self.Base,
            transaction_cls=self.Transaction,
            schema_name=self.schema_name,
            **kwargs,
        )

        self.pg_audit_classes = get_audit_models(self.Base.registry)
        inject_model_metadata(self.pg_audit_classes, schema=self.schema_name)
        for mapper in sorted(
            self.Base.registry.mappers,
            key=lambda m: len(list(m.iterate_to_root())),
        ):
            if mapper.configured:
                _configure_audit_mapper(mapper, mapper.class_)

        self.setup_db()
        self.attach_listeners()

        app.extensions["postgresql-audit"] = self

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
            )
            .select_from(self.Activity)
            .outerjoin(self.Transaction)
            .order_by(self.Activity.id.desc())
        )

        if inspect.isclass(obj):
            class_ = t.cast(type[Audit], obj)
            table = class_.__table__
            stmt = stmt.filter(
                self.Activity.table_name == table.name,
                self.Activity.schema_name == _table_schema(table),
            )

        else:
            objects = list(obj) if isinstance(obj, t.Sequence) else [obj]
            objects_by_class: dict[type[Audit], list[Audit]] = {}
            for o in objects:
                objects_by_class.setdefault(o.__class__, []).append(o)
            conditions = []
            for class_, objs in objects_by_class.items():
                table = class_.__table__
                mapper = sa.inspect(class_)
                row_keys = []
                for o in objs:
                    identity = sa.inspect(o).identity
                    if identity is None:
                        continue
                    row_keys.append(_row_key_expression(mapper, identity))
                if row_keys:
                    conditions.append(
                        sa.and_(
                            self.Activity.table_name == table.name,
                            self.Activity.schema_name == _table_schema(table),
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
