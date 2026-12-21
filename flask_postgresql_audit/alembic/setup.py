import logging
from typing import TYPE_CHECKING

from alembic.autogenerate import comparators
from alembic.autogenerate.api import AutogenContext
from alembic.operations import ops
from alembic.operations.ops import MigrationScript
from alembic.util import DispatchPriority
from alembic_utils.pg_function import PGFunction
from alembic_utils.pg_trigger import PGTrigger
from alembic_utils.replaceable_entity import register_entities, registry
from alembic_utils.reversible_op import CreateOp, DropOp, ReplaceOp, RevertOp
from sqlalchemy import Connection, text
from sqlalchemy.orm import Session

from ..types import XID8
from . import entities
from .constraint import legacy_constraint_op
from .entities import AUDIT_ENTITY_MARKER, AUDIT_FUNCTION_SIGNATURES
from .schema import SchemaCreate, SchemaDrop
from .xid8 import XID8AlterColumnOp, apply_xid8_type_changes, register_xid8_type

if TYPE_CHECKING:
    from alembic_utils.replaceable_entity import ReplaceableEntity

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


def _install_xid8_render_item(autogen_context: AutogenContext) -> None:
    """Ensure migrations import the package even without reorder_migration_ops."""
    existing = autogen_context.opts.get("render_item")
    if getattr(existing, "_pg_audit_xid8_wrapper", False):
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
        return False

    render_item._pg_audit_xid8_wrapper = True  # ty: ignore[missing-attribute]
    autogen_context.opts["render_item"] = render_item


_audit_schemas: set[str] = set()


def setup_db(audit: "PostgreSQLAudit"):
    register_xid8_type()
    register_core_entities(audit)
    register_triggers(audit)
    register_entities(audit.pg_audit_entities)
    _audit_schemas.add(audit.context["schema_name"])

    @comparators.dispatch_for("schema", priority=DispatchPriority.FIRST)
    def compare_audit_schema(
        autogen_context: AutogenContext,
        upgrade_ops: ops.UpgradeOps,
        schemas: set[None] | set[str | None],
    ) -> None:
        restore_blind_entities()
        _install_xid8_render_item(autogen_context)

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
            # must be dropped explicitly before the unique constraint is created.
            if constraint_op := legacy_constraint_op(
                connection, audit.context["schema_name"]
            ):
                upgrade_ops.ops.append(constraint_op)

            blind_cache = {}
            for ent in audit.pg_audit_entities:
                if op := get_blind_migration_op(ent, connection, blind_cache):
                    _hide_registry_entity(ent)
                    upgrade_ops.ops.append(op)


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
    audit function creation/replacement, audit trigger creation/replacement,
    audit function drops, schema drops.
    """
    if isinstance(op, SchemaCreate):
        return 0
    if isinstance(op, SchemaDrop):
        return 6

    target = getattr(op, "target", None)
    is_audit_target = _is_audit_entity(target)
    is_trigger = isinstance(target, PGTrigger)

    if isinstance(op, DropOp) and is_audit_target:
        return 1 if is_trigger else 5
    if isinstance(op, (CreateOp, ReplaceOp, RevertOp)) and is_audit_target:
        return 4 if is_trigger else 3
    return 2


def _reorder_ops(operation_list: list[ops.MigrateOperation]):
    return sorted(operation_list, key=_operation_bucket)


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


def reorder_migration_ops(context, revision, directives: list[MigrationScript]):
    """
    Alembic directive listener that reorders operations into dependency order:
    1. Schema creation
    2. Trigger drops, before their tables are dropped
    3. Table, index, constraint and unrelated entity operations
    4. Audit functions, then audit triggers
    5. Audit function drops
    6. Schema drops

    Only audit entities and ``PGTrigger``s are reordered. Other
    ``alembic_utils`` entities keep their generated order, so a user entity
    that calls an audit function in the same migration must be registered or
    ordered after the audit entities.
    """
    apply_xid8_type_changes(directives)

    for directive in directives:
        if hasattr(directive, "upgrade_ops") and directive.upgrade_ops is not None:
            directive.upgrade_ops.ops = _reorder_ops(list(directive.upgrade_ops.ops))

        if hasattr(directive, "downgrade_ops") and directive.downgrade_ops is not None:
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
    audit.pg_audit_entities.add(entities.create_activity_factory(**audit.context))


def _trigger_context(audit: "PostgreSQLAudit", cls: "type[Audit]"):
    exclude = cls.__audit_args__.get("exclude", [])
    return dict(
        table_name=cls.__tablename__,
        table_schema=cls.__table__.schema or "public",
        excluded_columns="'{" + ",".join(exclude) + "}'",
        **audit.context,
    )


def _trigger_entities_for_model(audit: "PostgreSQLAudit", cls: "type[Audit]"):
    ctx = _trigger_context(audit, cls)
    return (
        entities.trigger_insert_factory(**ctx),
        entities.trigger_update_factory(**ctx),
        entities.trigger_delete_factory(**ctx),
    )


def register_model_triggers(audit: "PostgreSQLAudit", cls: "type[Audit]"):
    triggers = _trigger_entities_for_model(audit, cls)
    audit.pg_audit_entities.update(triggers)
    register_entities(triggers)


def register_triggers(audit: "PostgreSQLAudit"):
    for cls in audit.pg_audit_classes:
        audit.pg_audit_entities.update(_trigger_entities_for_model(audit, cls))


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
