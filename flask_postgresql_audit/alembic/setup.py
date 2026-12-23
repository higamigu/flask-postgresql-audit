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
from sqlalchemy.orm import Mapper, Session

from ..types import XID8
from ..utils import postgres_array_literal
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
from .trigger import discard_unquoted_trigger_drops
from .xid8 import (
    XID8AlterColumnOp,
    add_xid8_using_clauses,
    apply_xid8_type_changes,
    register_xid8_type,
)

if TYPE_CHECKING:
    from ..core import Audit, PostgreSQLAudit


logger = logging.getLogger("pg_audit.setup")

# Entities temporarily removed from the alembic_utils registry while blind
# create operations are generated. They are re-registered after autogenerate
# so a second autogenerate in the same process (test suites, compare_metadata)
# still sees them.
_blind_entities: list["ReplaceableEntity"] = []


def restore_blind_entities() -> None:
    """Re-register entities hidden by a previous blind-create comparison."""
    if _blind_entities:
        registry.register(_blind_entities)
        _blind_entities.clear()


def _hide_registry_entity(entity: "ReplaceableEntity") -> None:
    hidden = registry._entities.pop(entity.identity, None)
    if hidden is not None:
        _blind_entities.append(hidden)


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


def setup_db(audit: "PostgreSQLAudit"):
    register_xid8_type()
    register_core_entities(audit)
    register_triggers(audit)
    register_entities(audit.pg_audit_entities)
    _audit_schemas.add(audit.context["schema_name"])
    _metadata_audits[audit.Base.metadata] = weakref.ref(audit)


def _find_audit(autogen_context: AutogenContext) -> "PostgreSQLAudit | None":
    """Return the audit instance that belongs to the target metadata."""
    metadata = autogen_context.metadata
    audit = None
    metadata_items = (
        [metadata]
        if isinstance(metadata, MetaData)
        else [item for item in (metadata or []) if isinstance(item, MetaData)]
    )
    for item in metadata_items:
        metadata_audit_ref = _metadata_audits.get(item)
        if metadata_audit_ref is not None:
            audit = metadata_audit_ref()
            if audit is not None:
                break
    if audit is None:
        registered_audits: list[PostgreSQLAudit] = []
        seen_audit_ids: set[int] = set()
        for metadata_audit_ref in _metadata_audits.values():
            candidate = metadata_audit_ref()
            if candidate is not None and id(candidate) not in seen_audit_ids:
                seen_audit_ids.add(id(candidate))
                registered_audits.append(candidate)
        for item in metadata_items:
            matches = [
                candidate
                for candidate in registered_audits
                if candidate.Activity.__table__.key in item.tables
                and candidate.Transaction.__table__.key in item.tables
            ]
            if len(matches) == 1:
                audit = matches[0]
                break
        if audit is None and len(registered_audits) == 1:
            audit = registered_audits[0]
            logger.debug(
                "Target metadata does not match the registered audit metadata; "
                "using the only registered PostgreSQLAudit"
            )
    if audit is None and registered_audits:
        logger.warning(
            "Ambiguous or unknown target metadata for PostgreSQLAudit; "
            "skipping audit comparator"
        )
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

    audit = _find_audit(autogen_context)
    if audit is None:
        return

    from ..core import _validate_audit_args

    for class_ in getattr(audit, "pg_audit_classes", ()):
        _validate_audit_args(class_)
        _validate_table_name(sa.inspect(class_).local_table)

    if connection := autogen_context.connection:
        check_schema = """
            SELECT TRUE FROM information_schema.schemata
            WHERE schema_name = :name
        """
        if not connection.scalar(
            text(check_schema), {"name": audit.context["schema_name"]}
        ):
            upgrade_ops.ops.append(SchemaCreate(audit.context["schema_name"]))

        # Alembic cannot reflect exclusion constraints, so the legacy
        # native transaction ID exclusion constraint used before 1.2.0
        # must be dropped explicitly before the replacement index is created.
        if constraint_op := legacy_constraint_op(
            connection, audit.context["schema_name"]
        ):
            upgrade_ops.ops.append(constraint_op)

        blind_cache = {}
        for ent in audit.pg_audit_entities:
            if op := get_blind_migration_op(ent, connection, blind_cache):
                _hide_registry_entity(ent)
                upgrade_ops.ops.append(op)

        if privilege_op := public_execute_revoke_op(
            connection, audit.context["schema_name"]
        ):
            upgrade_ops.ops.append(privilege_op)


@comparators.dispatch_for("schema", priority=DispatchPriority.LAST)
def finalize_audit_operations(
    autogen_context: AutogenContext,
    upgrade_ops: ops.UpgradeOps,
    schemas: set[None] | set[str | None],
) -> None:
    """Correct operations proposed by Alembic and alembic_utils."""
    audit = _find_audit(autogen_context)
    if audit is not None and autogen_context.connection is not None:
        audit_tables = (audit.Activity.__table__, audit.Transaction.__table__)
        discard_audit_table_drops(autogen_context.connection, upgrade_ops, audit_tables)
        discard_unchanged_foreign_keys(
            autogen_context.connection, upgrade_ops, audit_tables
        )
        add_row_key_reordering(
            autogen_context.connection,
            upgrade_ops,
            audit.context["schema_name"],
            _audited_tables(audit),
        )
    # Alembic derives the downgrade from these operations.
    skip_existing_activity_indexes(upgrade_ops)
    add_xid8_using_clauses(upgrade_ops)
    discard_unquoted_trigger_drops(upgrade_ops)
    add_docstatus_enum_op(upgrade_ops)


def _audited_tables(audit: "PostgreSQLAudit") -> set[tuple[str, sa.Table]]:
    tables = (sa.inspect(cls).local_table for cls in audit.pg_audit_classes)
    return {
        (audit._resolve_table_schema(table), table)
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


def _reorder_ops(operation_list: list[ops.MigrateOperation]):
    operations = sorted(operation_list, key=_operation_bucket)
    # Writes lock pga_transaction before pga_activity, so locking them in the other
    # order can deadlock with the application.
    changes = {
        op.table_name: op
        for op in reversed(operations)
        if isinstance(op, ops.ModifyTableOps)
        and op.table_name in ("pga_activity", "pga_transaction")
    }
    if len(changes) == 2:
        operations.remove(changes["pga_transaction"])
        operations.insert(
            operations.index(changes["pga_activity"]), changes["pga_transaction"]
        )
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
    4. Audit functions, create_activity() privilege revocation, then audit
       triggers
    5. ``row_key`` reordering, together with the function it belongs to
    6. Audit function drops
    7. Schema drops

    Only audit entities and ``PGTrigger``s are reordered. Other
    ``alembic_utils`` entities keep their generated order, so a user entity
    that calls an audit function in the same migration must be registered or
    ordered after the audit entities.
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


def register_core_entities(audit: "PostgreSQLAudit"):
    audit.pg_audit_entities.add(entities.get_pk_values(**audit.context))
    audit.pg_audit_entities.add(entities.get_table_relid(**audit.context))
    audit.pg_audit_entities.add(entities.get_setting_factory(**audit.context))
    audit.pg_audit_entities.add(entities.jsonb_subtract_factory(**audit.context))
    audit.pg_audit_entities.add(entities.jsonb_array_subtract_factory(**audit.context))
    audit.pg_audit_entities.add(entities.jsonb_diff_factory(**audit.context))
    audit.pg_audit_entities.add(
        entities.audit_columns_to_jsonb_factory(**audit.context)
    )
    audit.pg_audit_entities.add(entities.audit_row_to_jsonb_factory(**audit.context))
    audit.pg_audit_entities.add(entities.create_activity_factory(**audit.context))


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
):
    from ..core import _validate_audit_args

    mapper = mapper or sa.inspect(cls)
    table = t.cast(sa.Table, mapper.local_table)
    exclude = _validate_audit_args(cls, mapper, check_columns=validate_columns)
    return dict(
        table_name=table.name,
        table_schema=audit._resolve_table_schema(table),
        excluded_columns=postgres_array_literal(exclude),
        **audit.context,
    )


def _trigger_entities_for_model(
    audit: "PostgreSQLAudit",
    cls: "type[Audit]",
    mapper: Mapper[t.Any] | None = None,
    *,
    validate_columns: bool = True,
):
    from ..core import _validate_audit_args

    mapper = mapper or sa.inspect(cls)
    if mapper.inherits is not None and _is_sti_subclass(mapper):
        _validate_audit_args(cls, mapper, check_columns=False)
        return ()
    ctx = _trigger_context(audit, cls, mapper, validate_columns=validate_columns)
    return (
        entities.trigger_insert_factory(**ctx),
        entities.trigger_update_factory(**ctx),
        entities.trigger_delete_factory(**ctx),
    )


def register_model_triggers(
    audit: "PostgreSQLAudit",
    cls: "type[Audit]",
    mapper: Mapper[t.Any] | None = None,
    *,
    validate_columns: bool = True,
):
    triggers = _trigger_entities_for_model(
        audit, cls, mapper, validate_columns=validate_columns
    )
    if not triggers:
        return
    audit.pg_audit_entities.update(triggers)
    register_entities(triggers)


def register_triggers(audit: "PostgreSQLAudit"):
    for cls in audit.pg_audit_classes:
        audit.pg_audit_entities.update(
            _trigger_entities_for_model(audit, cls, validate_columns=False)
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
