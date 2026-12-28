"""Audit triggers that need quoted identifiers or colon-safe SQL rendering.

``alembic_utils`` renders table names without quotes and repeatedly escapes colons
when it reconstructs trigger definitions. Generated migrations use ``QuotedPGTrigger``
for either case; ordinary triggers keep using ``PGTrigger``.
"""

import re

from alembic.operations import ops
from alembic_utils.pg_trigger import PGTrigger
from alembic_utils.replaceable_entity import ReplaceableEntity
from alembic_utils.reversible_op import DropOp, ReplaceOp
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
_CREATE_ACTIVITY_ARGUMENT = re.compile(
    r"\bcreate_activity\s*\(\s*'(?P<argument>(?:''|[^'])*)'",
    re.IGNORECASE | re.DOTALL,
)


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


def _has_colon_argument(definition: str) -> bool:
    match = _CREATE_ACTIVITY_ARGUMENT.search(definition)
    return match is not None and ":" in match["argument"]


# ReplaceableEntity is listed as a base because alembic_utils only discovers its
# direct subclasses outside its own package.
class QuotedPGTrigger(PGTrigger, ReplaceableEntity):
    """An audit trigger with quoted identifiers or a colon-bearing argument."""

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
        # PGTrigger already qualifies ordinary table names. Keep that rendering
        # for colon-bearing arguments, then normalize its SQLAlchemy escapes.
        table = self.on_entity.removeprefix(f"{self.schema}.")
        if not requires_quoted_trigger(self.schema, table):
            statement = super().to_sql_statement_create()
            definition = re.sub(r"\\+:", ":", statement.text).replace(":", r"\:")
            return text(definition)

        # Quoted identifiers cannot safely pass through PGTrigger's parser.
        # Normalize colons even when the definition was already escaped.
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
        """Return all triggers of this package.

        One that does not need this class now may need it after the migration.
        """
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
        ]


def correct_trigger_ops(upgrade_ops: ops.UpgradeOps) -> None:
    """Use ``QuotedPGTrigger`` only for the triggers that need it.

    Both classes find every audit trigger in the database, so both propose to drop one
    that is not needed any more. ``PGTrigger`` renders invalid SQL for tables such as
    ``public."MixedCase"``, and another definition if there is a colon in it.
    """
    corrected: list[ops.MigrateOperation] = []
    for op in upgrade_ops.ops:
        target = getattr(op, "target", None)
        if (
            isinstance(op, DropOp)
            and isinstance(target, PGTrigger)
            and target.signature in AUDIT_TRIGGER_NAMES
            and "create_activity(" in target.definition
            and (type(target) is PGTrigger) == _needs_custom_rendering(target)
        ):
            continue
        if isinstance(op, ReplaceOp) and type(target) is PGTrigger:
            replaced = target._version_to_replace
            if replaced is not None and _has_colon_argument(replaced.definition):
                # The downgrade creates it again.
                op.target = _to_quoted_trigger(target)
                op.target._version_to_replace = _to_quoted_trigger(replaced)
        corrected.append(op)
    upgrade_ops.ops[:] = corrected


def _needs_custom_rendering(trigger: PGTrigger) -> bool:
    match = _TRIGGER_TABLE.search(trigger.definition)
    return _has_colon_argument(trigger.definition) or (
        match is not None
        and requires_quoted_trigger(
            match["schema"].strip('"'), match["table"].strip('"')
        )
    )


def _to_quoted_trigger(trigger: PGTrigger) -> QuotedPGTrigger:
    return QuotedPGTrigger(
        schema=trigger.schema,
        signature=trigger.signature,
        on_entity=trigger.on_entity,
        # The constructor escapes colons again.
        definition=re.sub(r"\\+:", ":", trigger.definition),
    )
