"""Protect the audit tables from being dropped by autogenerate."""

import logging
import typing as t

import sqlalchemy as sa
from alembic.operations import ops

from ..utils import quote_identifier

logger = logging.getLogger("pg_audit.tables")


def _regclass(name: str, schema: str | None) -> str:
    table = quote_identifier(name)
    return f"{quote_identifier(schema, schema=True)}.{table}" if schema else table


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
    same_table = sa.text("SELECT to_regclass(:audit_table) = to_regclass(:dropped)")
    tables = {table.name: table for table in audit_tables}
    discarded: set[tuple[str, str | None]] = set()
    for op in upgrade_ops.ops:
        if not isinstance(op, ops.DropTableOp) or op.table_name not in tables:
            continue
        names = {
            "audit_table": _regclass(op.table_name, tables[op.table_name].schema),
            "dropped": _regclass(op.table_name, op.schema),
        }
        if connection.scalar(same_table, names):
            logger.info("Discarded the proposed drop of audit table %(dropped)s", names)
            discarded.add((op.table_name, op.schema))

    if discarded:
        # ModifyTableOps holds the drops of the table's indexes.
        upgrade_ops.ops[:] = [
            op
            for op in upgrade_ops.ops
            if not isinstance(op, (ops.DropTableOp, ops.ModifyTableOps))
            or (op.table_name, op.schema) not in discarded
        ]
