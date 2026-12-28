import logging
import re
import typing as t
import weakref
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

import sqlalchemy as sa
from alembic.autogenerate import comparators
from alembic.autogenerate.api import AutogenContext
from alembic.operations import ops
from alembic.operations.ops import MigrationScript
from alembic.util import DispatchPriority
from alembic_utils.pg_function import PGFunction
from alembic_utils.pg_trigger import PGTrigger
from alembic_utils.replaceable_entity import (
    ReplaceableEntity,
    register_entities,
    registry,
)
from alembic_utils.reversible_op import CreateOp, DropOp, ReplaceOp, RevertOp
from sqlalchemy import Connection, MetaData, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Mapper, Session
from sqlalchemy.schema import AddConstraint

from ..types import XID8
from ..utils import postgres_array_literal, quote_identifier, quote_sql_literal
from . import entities
from .constraint import legacy_constraint_op
from .docstatus import add_docstatus_enum_op, render_docstatus_enum
from .entities import AUDIT_ENTITY_MARKER, AUDIT_FUNCTION_SIGNATURES
from .privileges import RevokeCreateActivityExecuteOp, public_execute_revoke_op
from .row_key import RowKeyFunctionOp, add_row_key_reordering
from .schema import SchemaCreate, SchemaDrop
from .tables import (
    discard_audit_table_drops,
    discard_unchanged_foreign_keys,
    skip_existing_activity_indexes,
)
from .trigger import correct_trigger_ops
from .xid8 import (
    XID8AlterColumnOp,
    add_xid8_using_clauses,
    apply_xid8_type_changes,
    register_xid8_type,
)

if TYPE_CHECKING:
    from ..core import Audit, PostgreSQLAudit, _DatabaseState


logger = logging.getLogger("pg_audit.setup")

# Entities temporarily removed from or injected into the alembic_utils registry
# while a single target metadata is compared (both for blind creates and to
# isolate multiple databases/audits in one process). Restored after autogenerate.
_blind_entities: list["ReplaceableEntity"] = []
_temporary_registry_identities: set[str] = set()
_other_audit_hidden_identities: set[str] = set()

_CREATE_ACTIVITY_CALL = re.compile(r"\bcreate_activity\s*\(", re.IGNORECASE)


# The audit functions that exist only while alembic_utils compares the entities of the
# application, which creates each of them to read its definition.
_SAVEPOINT = "flask_pga_simulated"
_simulated_identities: set[str] = set()


def _simulate_audit_functions(
    connection: Connection, upgrade_ops: ops.UpgradeOps
) -> None:
    """Create new audit functions for a view, for example, that calls one of them."""
    functions = [
        op.target
        for op in upgrade_ops.ops
        if isinstance(op, CreateOp) and isinstance(op.target, PGFunction)
    ]
    statements = [
        str(entity.to_sql_statement_create())
        for entity in registry.entities()
        if not getattr(entity, AUDIT_ENTITY_MARKER, False)
        and _checks_references(entity)
    ]
    if not any(_refers_to(sql, item) for sql in statements for item in functions):
        return
    connection.exec_driver_sql(f"SAVEPOINT {_SAVEPOINT}")
    _simulated_identities.update(function.identity for function in functions)
    for op in upgrade_ops.ops:
        if isinstance(op, SchemaCreate):
            schema = quote_identifier(op.schema_name, schema=True)
            connection.exec_driver_sql(f"CREATE SCHEMA {schema}")
    # The tables that they refer to may not exist yet.
    name = "check_function_bodies"
    current = connection.scalar(sa.select(sa.func.current_setting(name)))
    connection.execute(sa.select(sa.func.set_config(name, "off", True)))
    for function in functions:
        connection.execute(function.to_sql_statement_create())
    connection.execute(sa.select(sa.func.set_config(name, current, True)))


def _end_simulation(connection: Connection | None, upgrade_ops: ops.UpgradeOps) -> None:
    if connection is None or not _simulated_identities:
        return
    connection.exec_driver_sql(f"ROLLBACK TO SAVEPOINT {_SAVEPOINT}")
    # They are not in the registry, so alembic_utils proposes to drop them.
    upgrade_ops.ops[:] = [
        op
        for op in upgrade_ops.ops
        if not (isinstance(op, DropOp) and op.target.identity in _simulated_identities)
    ]
    _simulated_identities.clear()


def _is_audit_trigger(target: object) -> bool:
    return (
        isinstance(target, PGTrigger)
        and _CREATE_ACTIVITY_CALL.search(target.definition) is not None
    )


def restore_blind_entities() -> None:
    """Restore alembic_utils registry entries hidden during autogenerate."""
    for identity in _temporary_registry_identities:
        registry._entities.pop(identity, None)
    _temporary_registry_identities.clear()
    _other_audit_hidden_identities.clear()
    _simulated_identities.clear()
    if _blind_entities:
        for entity in _blind_entities:
            registry._entities[entity.identity] = entity
        _blind_entities.clear()


def _hide_registry_entity(entity: "ReplaceableEntity") -> None:
    hidden = registry._entities.pop(entity.identity, None)
    if (
        hidden is not None
        and entity.identity not in _temporary_registry_identities
        and all(existing.identity != hidden.identity for existing in _blind_entities)
    ):
        _blind_entities.append(hidden)


def _all_known_audit_identities(
    extra_entities: t.Iterable["ReplaceableEntity"] = (),
) -> set[str]:
    from ..core import _database_states

    identities: set[str] = {entity.identity for entity in extra_entities}
    for state in list(_database_states.values()):
        for entity in state.pg_audit_entities:
            identities.add(entity.identity)
    for audit_ref in list(_metadata_audits.values()):
        audit = audit_ref()
        if audit is not None:
            for entity in getattr(audit, "pg_audit_entities", ()):
                identities.add(entity.identity)
    return identities


def _isolate_registry_entities(
    active_entities: t.Iterable["ReplaceableEntity"],
) -> None:
    """Expose only ``active_entities`` among all known audit entities in registry."""
    active_list = list(active_entities)
    active_ids = {entity.identity for entity in active_list}
    identities = _all_known_audit_identities(active_list)
    hidden_ids = {entity.identity for entity in _blind_entities}
    for identity in identities:
        removed = registry._entities.pop(identity, None)
        if removed is not None and identity not in hidden_ids:
            _blind_entities.append(removed)
            hidden_ids.add(identity)
        if identity not in active_ids:
            _other_audit_hidden_identities.add(identity)
    for entity in active_list:
        if entity.identity not in hidden_ids:
            _temporary_registry_identities.add(entity.identity)
        registry._entities[entity.identity] = entity


def _install_render_item(autogen_context: AutogenContext) -> None:
    """Render this package's column types, even without reorder_migration_ops."""
    existing = autogen_context.opts.get("render_item")
    if getattr(existing, "_pg_audit_wrapper", False):
        return

    def render_item(type_: str, obj: object, ctx: AutogenContext):
        is_xid8 = type_ == "type" and isinstance(obj, XID8)
        if is_xid8:
            ctx.imports.add("import flask_postgresql_audit.types")
        if callable(existing):
            rendered = existing(type_, obj, ctx)
            if rendered is not False:
                return rendered
        if is_xid8:
            return "flask_postgresql_audit.types.XID8()"
        if type_ == "type":
            return render_docstatus_enum(obj, ctx)
        return False

    render_item._pg_audit_wrapper = True  # ty: ignore[missing-attribute]
    autogen_context.opts["render_item"] = render_item


_audit_schemas: set[str] = set()

_metadata_audits: WeakKeyDictionary[
    MetaData, weakref.ReferenceType["PostgreSQLAudit"]
] = WeakKeyDictionary()

_explicit_metadata_audits: WeakKeyDictionary[
    MetaData,
    tuple[
        weakref.ReferenceType["PostgreSQLAudit"], weakref.ReferenceType[t.Any] | None
    ],
] = WeakKeyDictionary()


def register_audit_metadata(
    metadata: MetaData, audit: "PostgreSQLAudit", *, db: t.Any = None
) -> None:
    """Explicitly bind a target ``MetaData`` object to a ``PostgreSQLAudit``.

    Use this (or pass ``pga_audit=audit`` to ``context.configure()``) when
    Alembic autogenerates against copied, merged, or multi-database metadata.
    """
    if not isinstance(metadata, MetaData):
        raise TypeError(
            f"metadata must be a MetaData instance, got {type(metadata).__name__}"
        )
    if not (hasattr(audit, "context") and hasattr(audit, "Activity")):
        raise TypeError(
            f"audit must be a PostgreSQLAudit instance, got {type(audit).__name__}"
        )
    _explicit_metadata_audits[metadata] = (
        weakref.ref(audit),
        weakref.ref(db) if db is not None else None,
    )


def _audit_context(
    audit: "PostgreSQLAudit",
    state: "_DatabaseState | None" = None,
    *,
    probe: bool = True,
) -> dict[str, t.Any]:
    if hasattr(audit, "_context_for_state"):
        return audit._context_for_state(state, probe=probe)
    return audit.context


def setup_db(audit: "PostgreSQLAudit", state: "_DatabaseState | None" = None):
    register_xid8_type()
    register_core_entities(audit, state=state)
    register_triggers(audit, state=state)
    target_entities = (
        state.pg_audit_entities if state is not None else audit.pg_audit_entities
    )
    register_entities(target_entities)
    ctx = _audit_context(audit, state=state, probe=False)
    _audit_schemas.add(ctx["schema_name"])
    target_base = state.base if state is not None else audit.Base
    assert target_base is not None
    _metadata_audits[target_base.metadata] = weakref.ref(audit)


def _state_for_audit_and_metadata(
    audit: "PostgreSQLAudit",
    metadata_items: list[MetaData],
    db: t.Any = None,
) -> "_DatabaseState | None":
    from ..core import _database_states

    if db is not None:
        state = _database_states.get(db)
        if state is not None and state.audit is audit:
            return state
    if hasattr(audit, "_state_for_metadata"):
        for item in metadata_items:
            state = audit._state_for_metadata(item)
            if state is not None:
                return state
        return audit._state_for_metadata(None)
    return None


def _registered_pairs() -> list[tuple["PostgreSQLAudit", "_DatabaseState | None"]]:
    pairs: list[tuple[PostgreSQLAudit, _DatabaseState | None]] = []
    seen: set[tuple[int, int]] = set()
    for meta, audit_ref in list(_metadata_audits.items()):
        candidate = audit_ref()
        if candidate is None:
            continue
        state = (
            candidate._state_for_metadata(meta)
            if hasattr(candidate, "_state_for_metadata")
            else None
        )
        key = (id(candidate), id(state))
        if key not in seen:
            seen.add(key)
            pairs.append((candidate, state))
    return pairs


def _pair_tables(
    audit: "PostgreSQLAudit", state: "_DatabaseState | None"
) -> tuple[sa.Table, sa.Table]:
    activity_cls = state.activity_cls if state is not None else audit.Activity
    transaction_cls = state.transaction_cls if state is not None else audit.Transaction
    return activity_cls.__table__, transaction_cls.__table__


def _find_audit_state(
    autogen_context: AutogenContext,
) -> tuple["PostgreSQLAudit | None", "_DatabaseState | None"]:
    """Return the (audit, state) pair that belongs to the target metadata."""
    metadata = autogen_context.metadata
    metadata_items = (
        [metadata]
        if isinstance(metadata, MetaData)
        else [item for item in (metadata or []) if isinstance(item, MetaData)]
    )

    opts = getattr(autogen_context, "opts", None) or {}
    if "pga_audit" in opts:
        explicit = opts["pga_audit"]
        if explicit is None:
            return None, None
        if not (hasattr(explicit, "context") and hasattr(explicit, "Activity")):
            raise TypeError(
                "pga_audit must be a PostgreSQLAudit instance or None, "
                f"got {type(explicit).__name__}"
            )
        return explicit, _state_for_audit_and_metadata(explicit, metadata_items)

    for item in metadata_items:
        binding = _explicit_metadata_audits.get(item)
        if binding is not None:
            audit_ref, db_ref = binding
            audit = audit_ref()
            if audit is not None:
                db_obj = db_ref() if db_ref is not None else None
                return audit, _state_for_audit_and_metadata(
                    audit, metadata_items, db=db_obj
                )

    for item in metadata_items:
        metadata_audit_ref = _metadata_audits.get(item)
        if metadata_audit_ref is not None:
            audit = metadata_audit_ref()
            if audit is not None:
                return audit, _state_for_audit_and_metadata(audit, [item])

    registered_pairs = _registered_pairs()
    if not registered_pairs:
        return None, None

    for item in metadata_items:
        matches = [
            (candidate, state)
            for candidate, state in registered_pairs
            if _pair_tables(candidate, state)[0].key in item.tables
            and _pair_tables(candidate, state)[1].key in item.tables
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            logger.warning(
                "Ambiguous or unknown target metadata for PostgreSQLAudit; "
                "skipping audit comparator"
            )
            return None, None

    # Tightened fallback: only use a sole registered audit when target metadata
    # actually contains its Activity table (avoiding leaking audit ops into
    # unrelated secondary databases in multi-DB setups).
    if len(registered_pairs) == 1:
        candidate, state = registered_pairs[0]
        activity_table, _ = _pair_tables(candidate, state)
        if any(activity_table.key in item.tables for item in metadata_items):
            logger.debug(
                "Target metadata does not match the registered audit metadata; "
                "using the only registered PostgreSQLAudit"
            )
            return candidate, state

    return None, None


def _find_audit(autogen_context: AutogenContext) -> "PostgreSQLAudit | None":
    """Return the audit instance that belongs to the target metadata."""
    audit, _ = _find_audit_state(autogen_context)
    return audit


def _validate_table_name(table: sa.FromClause) -> None:
    """Reject names whose triggers alembic_utils could create, but not drop again."""
    if isinstance(table, sa.Table) and re.search(r'["\\]', table.fullname):
        raise ValueError(
            f"Cannot generate audit triggers for table {table.fullname!r}: table and "
            "schema names cannot contain double quotes or backslashes"
        )


@comparators.dispatch_for("schema", priority=DispatchPriority.FIRST)
def compare_audit_schema(
    autogen_context: AutogenContext,
    upgrade_ops: ops.UpgradeOps,
    schemas: set[None] | set[str | None],
) -> None:
    restore_blind_entities()
    _install_render_item(autogen_context)

    audit, state = _find_audit_state(autogen_context)
    if audit is None:
        _isolate_registry_entities(())
        return

    connection = autogen_context.connection
    if connection is not None and hasattr(
        audit, "_ensure_state_resolved_on_connection"
    ):
        audit._ensure_state_resolved_on_connection(connection, state=state)

    from ..core import _validate_audit_args

    audit_classes = (
        state.pg_audit_classes
        if state is not None
        else getattr(audit, "pg_audit_classes", ())
    )
    for class_ in audit_classes:
        _validate_audit_args(class_)
        _validate_table_name(sa.inspect(class_).local_table)

    audit_entities = (
        state.pg_audit_entities
        if state is not None
        else getattr(audit, "pg_audit_entities", ())
    )
    _isolate_registry_entities(audit_entities)

    if connection is not None:
        schema_name = _audit_context(audit, state=state, probe=False)["schema_name"]
        check_schema = """
            SELECT TRUE FROM information_schema.schemata
            WHERE schema_name = :name
        """
        if not connection.scalar(text(check_schema), {"name": schema_name}):
            upgrade_ops.ops.append(SchemaCreate(schema_name))

        # Alembic cannot reflect exclusion constraints, so the legacy
        # native transaction ID exclusion constraint used before 1.2.0
        # must be dropped explicitly before the replacement index is created.
        if constraint_op := legacy_constraint_op(connection, schema_name):
            upgrade_ops.ops.append(constraint_op)

        blind_cache = {}
        for ent in audit_entities:
            if op := get_blind_migration_op(ent, connection, blind_cache):
                _hide_registry_entity(ent)
                upgrade_ops.ops.append(op)

        if privilege_op := public_execute_revoke_op(connection, schema_name):
            upgrade_ops.ops.append(privilege_op)

        _simulate_audit_functions(connection, upgrade_ops)


@comparators.dispatch_for("schema", priority=DispatchPriority.LAST)
def finalize_audit_operations(
    autogen_context: AutogenContext,
    upgrade_ops: ops.UpgradeOps,
    schemas: set[None] | set[str | None],
) -> None:
    """Correct operations proposed by Alembic and alembic_utils."""
    try:
        _end_simulation(autogen_context.connection, upgrade_ops)
        audit, state = _find_audit_state(autogen_context)
        if audit is None:
            # No audit owns this target metadata (e.g. pga_audit=None, ambiguous
            # metadata, or an unrelated metadata on the same physical database).
            # Hiding audit entities in compare_audit_schema() prevents creating
            # them, and stripping DropOps here prevents alembic_utils from
            # dropping existing audit functions/triggers on the database.
            upgrade_ops.ops[:] = [
                op
                for op in upgrade_ops.ops
                if not (
                    isinstance(op, DropOp)
                    and (
                        (
                            isinstance(op.target, PGFunction)
                            and op.target.signature in AUDIT_FUNCTION_SIGNATURES
                        )
                        or _is_audit_trigger(op.target)
                        or op.target.identity in _other_audit_hidden_identities
                    )
                )
            ]
        else:
            if _other_audit_hidden_identities:
                upgrade_ops.ops[:] = [
                    op
                    for op in upgrade_ops.ops
                    if not (
                        isinstance(op, DropOp)
                        and op.target.identity in _other_audit_hidden_identities
                    )
                ]
            if autogen_context.connection is not None:
                audit_tables = _pair_tables(audit, state)
                discard_audit_table_drops(
                    autogen_context.connection, upgrade_ops, audit_tables
                )
                discard_unchanged_foreign_keys(
                    autogen_context.connection, upgrade_ops, audit_tables
                )
                schema_name = _audit_context(audit, state=state, probe=False)[
                    "schema_name"
                ]
                add_row_key_reordering(
                    autogen_context.connection,
                    upgrade_ops,
                    schema_name,
                    _audited_tables(audit, state=state),
                )
        # Alembic derives the downgrade from these operations.
        skip_existing_activity_indexes(upgrade_ops)
        add_xid8_using_clauses(upgrade_ops)
        correct_trigger_ops(upgrade_ops)
        add_docstatus_enum_op(upgrade_ops)
    finally:
        restore_blind_entities()


def _audited_tables(
    audit: "PostgreSQLAudit", state: "_DatabaseState | None" = None
) -> set[tuple[str, sa.Table]]:
    audit_classes = (
        state.pg_audit_classes if state is not None else audit.pg_audit_classes
    )
    tables = (sa.inspect(cls).local_table for cls in audit_classes)
    return {
        (
            audit._resolve_table_schema(table, state=state, probe=False)
            if hasattr(audit, "_resolve_table_schema")
            else (table.schema or "public"),
            table,
        )
        for table in tables
        if isinstance(table, sa.Table)
    }


def _is_audit_entity(target: object) -> bool:
    if isinstance(target, PGTrigger):
        return True
    if bool(getattr(target, AUDIT_ENTITY_MARKER, False)):
        return True
    if isinstance(target, PGFunction) and target.signature in AUDIT_FUNCTION_SIGNATURES:
        return not _audit_schemas or target.schema in _audit_schemas
    return False


def _operation_bucket(op: ops.MigrateOperation) -> int:
    """Return the dependency bucket for an operation.

    Both upgrade and downgrade operation lists are ordered the same way:
    schema creation, trigger drops, table and other schema operations,
    audit function creation/replacement, create_activity() privilege revocation
    and audit trigger creation/replacement, row_key reordering together with its
    function, audit function drops, schema drops.
    """
    if isinstance(op, SchemaCreate):
        return 0
    if isinstance(op, SchemaDrop):
        return 7
    if isinstance(op, RevokeCreateActivityExecuteOp):
        return 4
    if isinstance(op, RowKeyFunctionOp):
        return 5  # Late, because it blocks writes until the migration commits.

    target = getattr(op, "target", None)
    is_audit_target = _is_audit_entity(target)
    is_trigger = isinstance(target, PGTrigger)

    if isinstance(op, DropOp) and is_audit_target:
        return 1 if is_trigger else 6
    if isinstance(op, (CreateOp, ReplaceOp, RevertOp)) and is_audit_target:
        return 4 if is_trigger else 3
    return 2


def _is_activity_fk_subop(sub: ops.MigrateOperation) -> bool:
    return (
        isinstance(sub, ops.DropConstraintOp) and sub.constraint_type == "foreignkey"
    ) or (
        isinstance(sub, ops.CreateForeignKeyOp)
        and sub.referent_table == "pga_transaction"
    )


def _is_activity_fk_op(op: ops.MigrateOperation) -> bool:
    return (
        isinstance(op, ops.ModifyTableOps)
        and op.table_name == "pga_activity"
        and bool(op.ops)
        and all(_is_activity_fk_subop(sub) for sub in op.ops)
    )


def _has_activity_fk_op(op: ops.MigrateOperation) -> bool:
    return (
        isinstance(op, ops.ModifyTableOps)
        and op.table_name == "pga_activity"
        and any(_is_activity_fk_subop(sub) for sub in op.ops)
    )


def _split_activity_fk_ops(
    operation_list: list[ops.MigrateOperation],
) -> list[ops.MigrateOperation]:
    expanded: list[ops.MigrateOperation] = []
    for op in operation_list:
        if isinstance(op, ops.ModifyTableOps) and op.table_name == "pga_activity":
            fk_ops = [sub for sub in op.ops if _is_activity_fk_subop(sub)]
            other_ops = [sub for sub in op.ops if not _is_activity_fk_subop(sub)]
            if fk_ops and other_ops:
                expanded.append(
                    ops.ModifyTableOps(op.table_name, ops=other_ops, schema=op.schema)
                )
                expanded.append(
                    ops.ModifyTableOps(op.table_name, ops=fk_ops, schema=op.schema)
                )
                continue
        expanded.append(op)
    return expanded


def _is_create_activity_entity(target: object) -> bool:
    return (
        isinstance(target, PGFunction)
        and target.signature.split("(", 1)[0].strip().lower() == "create_activity"
    )


# Alembic doubles the percent signs of a statement itself.
_ddl_dialect = postgresql.dialect(paramstyle="named")


def _quote_in_block(name: str, *, schema: bool = False) -> str:
    preparer = _ddl_dialect.identifier_preparer
    return preparer.quote_schema(name) if schema else preparer.quote(name)


def _transaction_fk_lock(op: ops.MigrateOperation) -> tuple[str, str] | None:
    """Return declarations and statements that lock the tables for a DO block.

    Lock referenced actor table(s) before pga_transaction when altering FKs.

    Audited writes to the actor table lock the actor table before pga_transaction,
    whereas ALTER TABLE pga_transaction ADD/DROP CONSTRAINT locks in the reverse
    order and can deadlock with live writers.
    """
    if not isinstance(op, ops.ModifyTableOps) or op.table_name != "pga_transaction":
        return None
    create_fks = [sub for sub in op.ops if isinstance(sub, ops.CreateForeignKeyOp)]
    drop_fks = [
        sub
        for sub in op.ops
        if isinstance(sub, ops.DropConstraintOp)
        and sub.constraint_type == "foreignkey"
        and sub.constraint_name
    ]
    if not create_fks and not drop_fks:
        return None
    tx_schema = getattr(op, "schema", None)
    tx_ref = (
        f"{_quote_in_block(tx_schema, schema=True)}.pga_transaction"
        if tx_schema
        else "pga_transaction"
    )
    new_refs: list[str] = []
    for fk in create_fks:
        ref_schema = fk.kw.get("referent_schema") or getattr(
            fk, "referent_schema", None
        )
        ref = (
            f"{_quote_in_block(ref_schema, schema=True)}."
            f"{_quote_in_block(fk.referent_table)}"
            if ref_schema
            else _quote_in_block(fk.referent_table)
        )
        if ref not in new_refs:
            new_refs.append(ref)

    # Create-only only needs SHARE ROW EXCLUSIVE on the referenced actor table
    # (so concurrent SELECTs/logins are not blocked during FK validation).
    if new_refs and not drop_fks:
        targets = ", ".join(new_refs)
        return "", (
            f"LOCK TABLE {targets} IN SHARE ROW EXCLUSIVE MODE; "
            f"LOCK TABLE {tx_ref} IN ACCESS EXCLUSIVE MODE; "
        )

    # Drop-only or drop+create (e.g. actor_ondelete or actor_cls change): lock
    # new referent(s) first, then every old referent looked up via pg_constraint,
    # then pga_transaction. Avoid "%" so offline --sql rendering never doubles it.
    con_names = ", ".join(quote_sql_literal(str(fk.constraint_name)) for fk in drop_fks)
    tx_regclass = quote_sql_literal(tx_ref)
    lock_new = (
        f"LOCK TABLE {', '.join(new_refs)} IN ACCESS EXCLUSIVE MODE; "
        if new_refs
        else ""
    )
    return "DECLARE _ref regclass; ", (
        f"{lock_new}"
        "FOR _ref IN "
        "SELECT DISTINCT confrelid FROM pg_catalog.pg_constraint "
        f"WHERE conrelid = {tx_regclass}::regclass "
        f"AND conname IN ({con_names}) AND contype = 'f' "
        "ORDER BY confrelid LOOP "
        "EXECUTE 'LOCK TABLE ' || _ref::text || ' IN ACCESS EXCLUSIVE MODE'; "
        "END LOOP; "
        f"LOCK TABLE {tx_ref} IN ACCESS EXCLUSIVE MODE; "
    )


def _is_foreign_key_drop(op: ops.MigrateOperation) -> bool:
    return isinstance(op, ops.DropConstraintOp) and op.constraint_type == "foreignkey"


def _change_foreign_keys(
    op: ops.ModifyTableOps, lock: tuple[str, str]
) -> list[ops.MigrateOperation]:
    """Lock the tables in the same statement that changes a foreign key.

    On a connection in ``AUTOCOMMIT`` mode, a lock ends with the statement that takes it,
    and ALTER TABLE locks the tables in the other order than live writers.
    """
    declare, lock_sql = lock

    def statement(*alter_table: str) -> ops.ExecuteSQLOp:
        body = "".join(f"{sql}; " for sql in alter_table)
        body = f"{declare}BEGIN {lock_sql}{body}END"
        quote = "$flask_pga$" if "$$" in body else "$$"
        sql = f"DO {quote} {body} {quote}"
        # Alembic executes this as text(), where a name after a colon is a parameter.
        return ops.ExecuteSQLOp(re.sub(r"(?<!:):(?!:)", r"\:", sql))

    drops = [sub for sub in op.ops if _is_foreign_key_drop(sub)]
    creates = [sub for sub in op.ops if isinstance(sub, ops.CreateForeignKeyOp)]
    others = [sub for sub in op.ops if sub not in drops and sub not in creates]
    if any(t.cast(ops.DropConstraintOp, sub).constraint_name is None for sub in drops):
        return [statement(), op]
    table = _quote_in_block(op.table_name)
    if op.schema:
        table = f"{_quote_in_block(op.schema, schema=True)}.{table}"
    drop_sql = [
        f"ALTER TABLE {table} DROP CONSTRAINT "
        + _quote_in_block(str(t.cast(ops.DropConstraintOp, sub).constraint_name))
        for sub in drops
    ]
    create_sql = [
        str(AddConstraint(sub.to_constraint()).compile(dialect=_ddl_dialect)).strip()
        for sub in creates
    ]
    if not others:
        return [statement(*drop_sql, *create_sql)]
    changes: list[ops.MigrateOperation] = [
        statement(*drop_sql),
        ops.ModifyTableOps(op.table_name, ops=others, schema=op.schema),
    ]
    if create_sql:
        changes.append(statement(*create_sql))
    return changes


def _dropped_references(op: ops.MigrateOperation) -> set[str | None]:
    """Return the tables that the foreign keys dropped on pga_transaction refer to.

    None stands for any table, if the operation does not tell.
    """
    tables: set[str | None] = set()
    if isinstance(op, ops.ModifyTableOps) and op.table_name == "pga_transaction":
        for sub in filter(_is_foreign_key_drop, op.ops):
            try:
                existing = sub.reverse()
            except ValueError:
                existing = None
            tables.add(getattr(existing, "referent_table", None))
    return tables


def _created_references(op: ops.MigrateOperation) -> set[str]:
    """Return the tables that the foreign keys created on pga_transaction refer to."""
    if not isinstance(op, ops.ModifyTableOps) or op.table_name != "pga_transaction":
        return set()
    return {
        sub.referent_table for sub in op.ops if isinstance(sub, ops.CreateForeignKeyOp)
    }


def _is_drop_of_table(op: ops.MigrateOperation, tables: set[str | None]) -> bool:
    # Not by schema: the reflected foreign key has none if the table is in any schema of
    # the search_path. Another table with this name only makes the change run earlier.
    return isinstance(op, ops.DropTableOp) and (
        op.table_name in tables or None in tables
    )


def _drops_reference_to_dropped_table(
    op: ops.MigrateOperation, operation_list: list[ops.MigrateOperation]
) -> bool:
    tables = _dropped_references(op)
    return bool(tables) and any(
        _is_drop_of_table(other, tables) for other in operation_list
    )


_DOLLAR_QUOTED = re.compile(r"\$(\w*)\$.*?\$\1\$", re.DOTALL)
_LANGUAGE = re.compile(r"\blanguage\s+'?(\w+)", re.IGNORECASE)
_NAME = r'(?:"(?:[^"]|"")+"|[\w$]+)'


def _checks_references(entity: ReplaceableEntity) -> bool:
    """Return whether everything that an entity refers to must exist before it.

    PostgreSQL does not check the body of a function in another language than SQL.
    """
    if not isinstance(entity, PGFunction):
        return True
    # An argument or a column may also have the name "language".
    names = _LANGUAGE.findall(_DOLLAR_QUOTED.sub(" ", entity.definition))
    return not names or "sql" in map(str.lower, names)


def _refers_to(sql: str, entity: ReplaceableEntity) -> bool:
    name = re.escape(entity.signature.split("(", 1)[0].strip())
    pattern = rf'(?:({_NAME})\s*\.\s*)?(?<![\w$"])"?{name}"?(?![\w$"])'
    for match in re.finditer(pattern, sql, re.IGNORECASE):
        schema = match[1]
        if schema is None:
            return True
        is_quoted = schema.startswith('"')
        schema = schema[1:-1].replace('""', '"') if is_quoted else schema.lower()
        if schema == entity.schema:
            return True
    return False


def _find_users_of_new_audit_functions(
    operation_list: list[ops.MigrateOperation],
) -> set[int]:
    """Return the ids of operations that need an audit function of this migration.

    These create views or functions of the application, for example, also if they only
    refer to another one of them that needs an audit function.
    """
    required: list[ReplaceableEntity] = [
        op.target
        for op in operation_list
        if isinstance(op, CreateOp)
        and isinstance(op.target, PGFunction)
        and _is_audit_entity(op.target)
    ]
    if not required:
        return set()
    candidates: dict[int, tuple[ReplaceableEntity, str]] = {}
    for op in operation_list:
        if isinstance(op, (CreateOp, ReplaceOp)):
            entity = op.target
            if not _is_audit_entity(entity) and _checks_references(entity):
                candidates[id(op)] = entity, str(entity.to_sql_statement_create())
    found: set[int] = set()
    while required:
        entity = required.pop()
        for key, (candidate, sql) in candidates.items():
            if key not in found and _refers_to(sql, entity):
                found.add(key)
                required.append(candidate)
    return found


def _reorder_ops(operation_list: list[ops.MigrateOperation]):
    dropping_activity = any(
        isinstance(op, ops.DropTableOp) and op.table_name == "pga_activity"
        for op in operation_list
    )
    creating_activity = any(
        isinstance(op, ops.CreateTableOp) and op.table_name == "pga_activity"
        for op in operation_list
    )
    dropping_transaction = any(
        isinstance(op, ops.DropTableOp) and op.table_name == "pga_transaction"
        for op in operation_list
    )
    creating_transaction = any(
        isinstance(op, ops.CreateTableOp) and op.table_name == "pga_transaction"
        for op in operation_list
    )
    has_xid8 = any(_op_uses_xid8(op) for op in operation_list)
    delay_activity_fk = not dropping_activity and not creating_activity
    delay_tx_modify = (
        not dropping_transaction
        and not creating_transaction
        and not has_xid8
        and any(
            isinstance(op, ops.ModifyTableOps) and op.table_name == "pga_transaction"
            for op in operation_list
        )
    )
    items = (
        operation_list
        if not delay_activity_fk
        else _split_activity_fk_ops(operation_list)
    )

    after_audit_functions = _find_users_of_new_audit_functions(items)

    # Keep the migration's lock acquisition order aligned with live writers
    # (audited tables -> pga_transaction -> pga_activity):
    # - Run ALTER TABLE pga_transaction after CREATE TRIGGER so adding columns
    #   (such as extra_data) does not lock pga_transaction before audited tables.
    # - Keep ReplaceOp(create_activity) right after pga_transaction column
    #   additions (and before column drops) so AUTOCOMMIT upgrades never expose a
    #   trigger function referencing a missing column.
    # - Run pga_activity FK drops/creates after triggers and pga_transaction.
    def _sort_key(op: ops.MigrateOperation) -> float:
        if delay_activity_fk and _is_activity_fk_op(op):
            return 5.0
        if isinstance(op, RowKeyFunctionOp):
            return 5.5
        if id(op) in after_audit_functions:
            return 3.5
        if delay_tx_modify:
            if (
                isinstance(op, ops.ModifyTableOps)
                and op.table_name == "pga_transaction"
            ):
                only_drops_columns = bool(op.ops) and all(
                    isinstance(sub, ops.DropColumnOp) for sub in op.ops
                )
                return 4.6 if only_drops_columns else 4.4
            if isinstance(op, ReplaceOp) and _is_create_activity_entity(
                getattr(op, "target", None)
            ):
                return 4.5
            if (
                isinstance(op, ops.ModifyTableOps)
                and op.table_name == "pga_activity"
                and not _is_activity_fk_op(op)
            ):
                return 4.7
        return float(_operation_bucket(op))

    operations = sorted(items, key=_sort_key)
    # Writes lock pga_transaction before pga_activity, so locking them in the other
    # order can deadlock with the application.
    changes = {
        op.table_name: op
        for op in reversed(operations)
        if isinstance(op, ops.ModifyTableOps)
        and op.table_name in ("pga_activity", "pga_transaction")
        and (not delay_activity_fk or not _is_activity_fk_op(op))
    }
    if len(changes) == 2:
        tx_op = changes["pga_transaction"]
        act_op = changes["pga_activity"]
        act_idx = operations.index(act_op)
        tx_idx = operations.index(tx_op)
        if tx_idx > act_idx and not any(
            isinstance(op, ops.CreateTableOp) and op.table_name == "pga_transaction"
            for op in operations[act_idx:tx_idx]
        ):
            operations.remove(tx_op)
            operations.insert(act_idx, tx_op)

    def move(op: ops.MigrateOperation, index: int) -> None:
        operations.remove(op)
        operations.insert(index, op)
        # Keep the lock order from above.
        for other in reversed(operations[:index]):
            if (
                isinstance(other, ops.ModifyTableOps)
                and other.table_name == "pga_activity"
                and not (delay_activity_fk and _is_activity_fk_op(other))
            ):
                operations.remove(other)
                operations.insert(operations.index(op) + 1, other)

    # After the table of a new foreign key is created, and before the one of the old
    # foreign key is dropped.
    for op in list(operations):
        if _drops_reference_to_dropped_table(op, items):
            others = [other for other in operations if other is not op]
            dropped = _dropped_references(op)
            move(
                op,
                next(i for i, x in enumerate(others) if _is_drop_of_table(x, dropped)),
            )
        created = _created_references(op)
        for index in range(len(operations) - 1, operations.index(op), -1):
            other = operations[index]
            if isinstance(other, ops.CreateTableOp) and other.table_name in created:
                move(op, index)
                break

    if delay_activity_fk or (not creating_transaction and not dropping_transaction):
        locked: list[ops.MigrateOperation] = []
        for op in operations:
            lock: tuple[str, str] | None = None
            if delay_activity_fk and _has_activity_fk_op(op):
                schema = getattr(op, "schema", None)
                prefix = f"{_quote_in_block(schema, schema=True)}." if schema else ""
                lock = (
                    "",
                    (
                        f"LOCK TABLE {prefix}pga_transaction, "
                        f"{prefix}pga_activity IN ACCESS EXCLUSIVE MODE; "
                    ),
                )
            elif not creating_transaction and not dropping_transaction:
                lock = _transaction_fk_lock(op)
            if lock is None:
                locked.append(op)
            else:
                locked += _change_foreign_keys(t.cast(ops.ModifyTableOps, op), lock)
        operations = locked

    return operations


def _sanitize_entity_variable_names(container: ops.OpContainer) -> None:
    for op in container.ops:
        if isinstance(op, ops.OpContainer):
            _sanitize_entity_variable_names(op)
            continue
        target = getattr(op, "target", None)
        if not isinstance(target, ReplaceableEntity):
            continue
        entities.apply_safe_variable_name(target)
        version_to_replace = getattr(target, "_version_to_replace", None)
        if isinstance(version_to_replace, ReplaceableEntity):
            entities.apply_safe_variable_name(version_to_replace)


def _op_uses_xid8(op: ops.MigrateOperation) -> bool:
    if isinstance(op, XID8AlterColumnOp):
        return True
    if isinstance(op, ops.AlterColumnOp):
        return isinstance(getattr(op, "existing_type", None), XID8) or isinstance(
            getattr(op, "modify_type", None), XID8
        )
    if isinstance(op, ops.AddColumnOp):
        return isinstance(getattr(getattr(op, "column", None), "type", None), XID8)
    if isinstance(op, ops.DropColumnOp):
        return isinstance(getattr(op, "existing_type", None), XID8)
    if isinstance(op, ops.CreateTableOp):
        return any(
            isinstance(getattr(column, "type", None), XID8) for column in op.columns
        )
    if isinstance(op, ops.OpContainer):
        return any(_op_uses_xid8(child) for child in op.ops)
    return False


def _add_xid8_import(directive: MigrationScript) -> None:
    containers = (
        getattr(directive, "upgrade_ops", None),
        getattr(directive, "downgrade_ops", None),
    )
    if not any(
        container is not None and any(_op_uses_xid8(op) for op in container.ops)
        for container in containers
    ):
        return
    imports = getattr(directive, "imports", None)
    if imports is None:
        imports = set()
        directive.imports = imports
    imports.add("import flask_postgresql_audit.types")


def _sanitize_unique_constraint_options(container: ops.OpContainer) -> None:
    for op in container.ops:
        if isinstance(op, ops.OpContainer):
            _sanitize_unique_constraint_options(op)
            continue
        if isinstance(op, ops.CreateUniqueConstraintOp) and (
            op.kw.get("postgresql_nulls_not_distinct") is False
        ):
            op.kw.pop("postgresql_nulls_not_distinct")


def reorder_migration_ops(context, revision, directives: list[MigrationScript]):
    """
    Alembic directive listener that reorders operations into dependency order:
    1. Schema creation
    2. Trigger drops, before their tables are dropped
    3. Table, index, constraint and unrelated entity operations, with those on
       ``pga_transaction`` before those on ``pga_activity``
    4. Audit functions, other entities that need one of them, create_activity()
       privilege revocation, then audit triggers
    5. ``row_key`` reordering, together with the function it belongs to
    6. Audit function drops
    7. Schema drops

    Other ``alembic_utils`` entities keep their generated order, unless PostgreSQL
    accepts them only after an audit function that the same migration creates.
    """
    apply_xid8_type_changes(directives)

    for directive in directives:
        if hasattr(directive, "upgrade_ops") and directive.upgrade_ops is not None:
            _sanitize_unique_constraint_options(directive.upgrade_ops)
            _sanitize_entity_variable_names(directive.upgrade_ops)
            directive.upgrade_ops.ops = _reorder_ops(list(directive.upgrade_ops.ops))

        if hasattr(directive, "downgrade_ops") and directive.downgrade_ops is not None:
            _sanitize_unique_constraint_options(directive.downgrade_ops)
            _sanitize_entity_variable_names(directive.downgrade_ops)
            directive.downgrade_ops.ops = _reorder_ops(
                list(directive.downgrade_ops.ops)
            )

        _add_xid8_import(directive)

    restore_blind_entities()


def chain_revision_directives(*callbacks):
    """
    Chain multiple process_revision_directives callbacks together into a single
    listener for Alembic's context.configure().
    """

    def wrapper(context, revision, directives: list[MigrationScript]):
        for cb in callbacks:
            cb(context, revision, directives)

    return wrapper


def register_core_entities(
    audit: "PostgreSQLAudit", state: "_DatabaseState | None" = None
):
    ctx = _audit_context(audit, state=state, probe=False)
    target = state.pg_audit_entities if state is not None else audit.pg_audit_entities
    target.add(entities.get_pk_values(**ctx))
    target.add(entities.get_table_relid(**ctx))
    target.add(entities.get_setting_factory(**ctx))
    target.add(entities.jsonb_subtract_factory(**ctx))
    target.add(entities.jsonb_array_subtract_factory(**ctx))
    target.add(entities.jsonb_diff_factory(**ctx))
    target.add(entities.audit_columns_to_jsonb_factory(**ctx))
    target.add(entities.audit_row_to_jsonb_factory(**ctx))
    target.add(entities.create_activity_factory(**ctx))


def unregister_entities(entities):
    """Remove entities added by an audit from the alembic_utils registry.

    This relies on alembic_utils' registry internals (0.8.x/0.9.x); the
    identity check avoids removing an entity re-registered by another audit.
    """
    for entity in entities:
        if registry._entities.get(entity.identity) is entity:
            registry._entities.pop(entity.identity, None)


def _is_sti_subclass(mapper: Mapper[t.Any]) -> bool:
    inherits = mapper.inherits
    return inherits is not None and mapper.local_table is inherits.local_table


def _trigger_context(
    audit: "PostgreSQLAudit",
    cls: "type[Audit]",
    mapper: Mapper[t.Any] | None = None,
    *,
    validate_columns: bool = True,
    state: "_DatabaseState | None" = None,
):
    from ..core import _validate_audit_args

    mapper = mapper or sa.inspect(cls)
    table = t.cast(sa.Table, mapper.local_table)
    exclude = _validate_audit_args(cls, mapper, check_columns=validate_columns)
    ctx = _audit_context(audit, state=state, probe=False)
    table_schema = (
        audit._resolve_table_schema(table, state=state, probe=False)
        if hasattr(audit, "_resolve_table_schema")
        else (table.schema or "public")
    )
    return dict(
        table_name=table.name,
        table_schema=table_schema,
        excluded_columns=postgres_array_literal(exclude),
        **ctx,
    )


def _trigger_entities_for_model(
    audit: "PostgreSQLAudit",
    cls: "type[Audit]",
    mapper: Mapper[t.Any] | None = None,
    *,
    validate_columns: bool = True,
    state: "_DatabaseState | None" = None,
):
    from ..core import _audit_truncate_enabled, _validate_audit_args

    mapper = mapper or sa.inspect(cls)
    if mapper.inherits is not None and _is_sti_subclass(mapper):
        _validate_audit_args(cls, mapper, check_columns=False)
        return ()
    ctx = _trigger_context(
        audit, cls, mapper, validate_columns=validate_columns, state=state
    )
    triggers = [
        entities.trigger_insert_factory(**ctx),
        entities.trigger_update_factory(**ctx),
        entities.trigger_delete_factory(**ctx),
    ]
    if _audit_truncate_enabled(cls, mapper):
        triggers.append(entities.trigger_truncate_factory(**ctx))
    return tuple(triggers)


def register_model_triggers(
    audit: "PostgreSQLAudit",
    cls: "type[Audit]",
    mapper: Mapper[t.Any] | None = None,
    *,
    validate_columns: bool = True,
    state: "_DatabaseState | None" = None,
):
    triggers = _trigger_entities_for_model(
        audit, cls, mapper, validate_columns=validate_columns, state=state
    )
    if not triggers:
        return
    target = state.pg_audit_entities if state is not None else audit.pg_audit_entities
    target.update(triggers)
    register_entities(triggers)


def register_triggers(audit: "PostgreSQLAudit", state: "_DatabaseState | None" = None):
    audit_classes = (
        state.pg_audit_classes if state is not None else audit.pg_audit_classes
    )
    target = state.pg_audit_entities if state is not None else audit.pg_audit_entities
    for cls in audit_classes:
        target.update(
            _trigger_entities_for_model(audit, cls, validate_columns=False, state=state)
        )


def get_blind_migration_op(
    entity: "ReplaceableEntity",
    connection: Connection,
    cache: dict[tuple[type, str], list["ReplaceableEntity"]] | None = None,
):
    if cache is None:
        cache = {}

    key = (type(entity), entity.schema)
    db_ents = cache.get(key)
    if db_ents is None:
        session = Session(bind=connection)
        db_ents = entity.from_database(session, entity.schema)
        cache[key] = db_ents

    for db_ent in db_ents:
        if entity.identity == db_ent.identity:
            return None  # Offload migration op creation to alembic_utils if exist
    logger.info("Detected blind CreateOp %s", entity.identity)
    return CreateOp(entity)
