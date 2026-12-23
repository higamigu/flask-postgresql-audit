"""Correct what autogenerate proposes for the audit tables."""

import logging
import typing as t

import sqlalchemy as sa
from alembic.operations import ops

from ..models import ACTIVITY_ROW_INDEX, ACTIVITY_TRANSACTION_INDEX

logger = logging.getLogger("pg_audit.tables")


# Unlike to_regclass(), this does not need access to the schema.
_TABLE_OID = sa.text(
    """
    SELECT c.oid
    FROM pg_catalog.pg_class AS c
    JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
    WHERE c.relname = :name
      AND CASE
          WHEN CAST(:schema AS text) IS NULL THEN pg_catalog.pg_table_is_visible(c.oid)
          ELSE n.nspname = :schema
      END
    """
)


def _table_oid(connection: sa.Connection, name: str, schema: str | None) -> int | None:
    return connection.scalar(_TABLE_OID, {"name": name, "schema": schema})


def discard_audit_table_drops(
    connection: sa.Connection,
    upgrade_ops: ops.UpgradeOps,
    audit_tables: t.Iterable[sa.Table],
) -> None:
    """Remove proposed drops of the tables that the audit models use.

    SQLAlchemy lists every table that is visible through ``search_path`` when no
    schema is given. Alembic can therefore reflect one table both with and without a
    schema, and proposes dropping the one that the metadata does not match.
    """
    tables = {table.name: table for table in audit_tables}
    discarded: set[tuple[str, str | None]] = set()
    for op in upgrade_ops.ops:
        if not isinstance(op, ops.DropTableOp) or op.table_name not in tables:
            continue
        audit_oid = _table_oid(connection, op.table_name, tables[op.table_name].schema)
        dropped_oid = _table_oid(connection, op.table_name, op.schema)
        if audit_oid is not None and audit_oid == dropped_oid:
            logger.info(
                "Discarded the proposed drop of audit table %s in schema %s",
                op.table_name,
                op.schema or "(default)",
            )
            discarded.add((op.table_name, op.schema))

    if discarded:
        # ModifyTableOps holds the drops of the table's indexes.
        upgrade_ops.ops[:] = [
            op
            for op in upgrade_ops.ops
            if not isinstance(op, (ops.DropTableOp, ops.ModifyTableOps))
            or (op.table_name, op.schema) not in discarded
        ]


def skip_existing_activity_indexes(upgrade_ops: ops.OpContainer) -> None:
    """Let the indexes added in 1.4.0 be built before the migration.

    Building them blocks writes, unless it is done with CONCURRENTLY, which cannot run
    in the transaction of a migration.
    """
    for op in upgrade_ops.ops:
        if isinstance(op, ops.OpContainer):
            skip_existing_activity_indexes(op)
        elif (
            isinstance(op, ops.CreateIndexOp)
            and op.table_name == "pga_activity"
            and op.index_name in (ACTIVITY_ROW_INDEX, ACTIVITY_TRANSACTION_INDEX)
        ):
            op.if_not_exists = True


def discard_unchanged_foreign_keys(
    connection: sa.Connection,
    upgrade_ops: ops.UpgradeOps,
    audit_tables: t.Iterable[sa.Table],
) -> None:
    """Remove proposals to replace a foreign key of an audit table by the same one.

    PostgreSQL reports a referenced table without its schema when it is visible
    through ``search_path``. Alembic compares names, so it finds a difference if the
    metadata does name the schema.
    """
    tables = {table.name: table for table in audit_tables}
    for table_ops in list(upgrade_ops.ops):
        if not isinstance(table_ops, ops.ModifyTableOps):
            continue
        table = tables.get(table_ops.table_name)
        if table is None or _table_oid(
            connection, table_ops.table_name, table_ops.schema
        ) != _table_oid(connection, table.name, table.schema):
            continue
        added = {
            _foreign_key_signature(connection, op): op
            for op in table_ops.ops
            if isinstance(op, ops.CreateForeignKeyOp)
        }
        for op in list(table_ops.ops):
            if not (
                isinstance(op, ops.DropConstraintOp)
                and op.constraint_type == "foreignkey"
            ):
                continue
            existing = op.reverse()
            if not isinstance(existing, ops.CreateForeignKeyOp):
                continue
            unchanged = added.pop(_foreign_key_signature(connection, existing), None)
            if unchanged is not None:
                table_ops.ops.remove(op)
                table_ops.ops.remove(unchanged)
        if not table_ops.ops:
            upgrade_ops.ops.remove(table_ops)


def _foreign_key_signature(
    connection: sa.Connection, op: ops.CreateForeignKeyOp
) -> tuple[t.Any, ...]:
    """Describe what Alembic compares, but with the identity of the table."""
    schema = op.kw.get("referent_schema")
    referent = _table_oid(connection, op.referent_table, schema)

    def action(name: str) -> str:
        return (op.kw.get(name) or "no action").lower()

    # INITIALLY DEFERRED implies DEFERRABLE
    if (op.kw.get("initially") or "").lower() == "deferred":
        timing = "initially deferred"
    else:
        timing = "deferrable" if op.kw.get("deferrable") else "not deferrable"

    return (
        referent or (schema, op.referent_table),
        tuple(op.local_cols),
        tuple(op.remote_cols),
        action("onupdate"),
        action("ondelete"),
        timing,
    )
