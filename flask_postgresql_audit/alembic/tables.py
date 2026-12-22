"""Protect the audit tables from being dropped by autogenerate."""

import logging
import typing as t

import sqlalchemy as sa
from alembic.operations import ops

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
