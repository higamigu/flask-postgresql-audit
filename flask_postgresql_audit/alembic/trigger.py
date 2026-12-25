"""Audit triggers on tables whose names must be quoted.

``alembic_utils`` renders the table of a ``PGTrigger`` without quotes, so its DDL
fails for names such as ``Tenant.article`` or ``public.MixedCase``. Generated
migrations import ``QuotedPGTrigger`` for those tables only; every other table keeps
using ``PGTrigger``.
"""

import re

from alembic.operations import ops
from alembic_utils.pg_trigger import PGTrigger
from alembic_utils.replaceable_entity import ReplaceableEntity
from alembic_utils.reversible_op import DropOp
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..utils import quote_identifier

AUDIT_TRIGGER_NAMES = (
    "audit_trigger_delete",
    "audit_trigger_insert",
    "audit_trigger_truncate",
    "audit_trigger_update",
)

_PLAIN_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_$]*")
_NAME = r'"(?:[^"]|"")+"|[^\s".]+'
_TRIGGER_TABLE = re.compile(rf"\sON\s+(?P<schema>{_NAME})\.(?P<table>{_NAME})")


def requires_quoted_trigger(schema: str, table: str) -> bool:
    """Return whether ``schema.table`` is invalid or ambiguous without quotes."""
    # PostgreSQL accepts reserved words after the dot, but not before it.
    return (
        _PLAIN_IDENTIFIER.fullmatch(schema) is None
        or _PLAIN_IDENTIFIER.fullmatch(table) is None
        or quote_identifier(schema, schema=True) != schema
    )


def quoted_table_name(schema: str, table: str) -> str:
    return ".".join('"' + name.replace('"', '""') + '"' for name in (schema, table))


# ReplaceableEntity is listed as a base because alembic_utils only discovers its
# direct subclasses outside its own package.
class QuotedPGTrigger(PGTrigger, ReplaceableEntity):
    """An audit trigger whose ``definition`` contains the quoted table name."""

    @property
    def identity(self) -> str:
        """Match ``PGTrigger``, which can reflect the same trigger."""
        return (
            f"PGTrigger: {self.schema}.{self.signature} "
            f"{self.is_constraint} {self.on_entity}"
        )

    @property
    def _literal_table(self) -> str:
        table = self.on_entity.removeprefix(f"{self.schema}.")
        return quoted_table_name(self.schema, table).replace(":", r"\:")

    def to_sql_statement_create(self):
        # PGTrigger escapes colons each time a definition is loaded, also when a
        # migration contains one that is already escaped.
        definition = re.sub(r"\\+:", ":", self.definition).replace(":", r"\:")
        return text(f'CREATE TRIGGER "{self.signature}" {definition}')

    def to_sql_statement_drop(self, cascade=False):
        return text(
            f'DROP TRIGGER "{self.signature}" ON {self._literal_table}'
            + (" CASCADE" if cascade else "")
        )

    def to_sql_statement_create_or_replace(self):
        yield text(
            f'DROP TRIGGER IF EXISTS "{self.signature}" ON {self._literal_table}'
        )
        yield self.to_sql_statement_create()

    @classmethod
    def from_database(cls, sess: Session, schema: str) -> "list[QuotedPGTrigger]":
        """Return this package's triggers on tables that need quoting."""
        rows = sess.execute(
            text(
                """
                SELECT n.nspname, c.relname, t.tgname, pg_get_triggerdef(t.oid)
                FROM pg_catalog.pg_trigger AS t
                JOIN pg_catalog.pg_class AS c ON c.oid = t.tgrelid
                JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
                JOIN pg_catalog.pg_proc AS p ON p.oid = t.tgfoid
                WHERE NOT t.tgisinternal
                  AND n.nspname = :schema
                  AND t.tgname = ANY (:names)
                  AND p.proname = 'create_activity'
                ORDER BY c.relname, t.tgname
                """
            ),
            {"schema": schema, "names": list(AUDIT_TRIGGER_NAMES)},
        )
        return [
            cls(
                schema=table_schema,
                signature=name,
                on_entity=f"{table_schema}.{table}",
                definition=sql.partition(f"TRIGGER {name} ")[2],
            )
            for table_schema, table, name, sql in rows
            if requires_quoted_trigger(table_schema, table)
        ]


def discard_unquoted_trigger_drops(upgrade_ops: ops.UpgradeOps) -> None:
    """Remove the drops ``PGTrigger`` proposes for ``QuotedPGTrigger`` triggers.

    ``PGTrigger`` also reflects audit triggers on tables such as
    ``public."MixedCase"``, but the ``DROP TRIGGER`` it renders is invalid.
    """
    upgrade_ops.ops[:] = [
        op
        for op in upgrade_ops.ops
        if not (
            isinstance(op, DropOp)
            and type(op.target) is PGTrigger
            and op.target.signature in AUDIT_TRIGGER_NAMES
            and "create_activity(" in op.target.definition
            and _is_quoted_target(op.target)
        )
    ]


def _is_quoted_target(trigger: PGTrigger) -> bool:
    match = _TRIGGER_TABLE.search(trigger.definition)
    return match is not None and requires_quoted_trigger(
        match["schema"].strip('"'), match["table"].strip('"')
    )
