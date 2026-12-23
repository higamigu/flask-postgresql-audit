"""Alembic support for reordering composite ``row_key`` values.

Before 1.3.0, ``get_pk_values()`` ordered the values of a composite primary key by
column position. Since then it orders them by column name, and ``fetch_activity()``
looks them up in that order. ``op.reorder_pga_row_keys()`` converts existing rows in
either direction.

Autogenerate adds the operation to the migration that replaces the function. The table
lock makes that safe while the application is writing: before 1.4.0, the triggers compute
keys in the statement that inserts into ``pga_activity``, so each write either commits
before the lock is granted, and is converted, or starts after the migration has committed,
and uses the new function.

Since 1.4.0, the triggers look up the key columns before that statement. When a migration
from an older version is downgraded, a write that waits for the lock can therefore still
record its key in name order. The README tells users to stop writes for this.
"""

from __future__ import annotations

import logging
import typing as t

import sqlalchemy as sa
from alembic.autogenerate import renderers
from alembic.operations import MigrateOperation, Operations, ops
from alembic_utils.reversible_op import (
    ReplaceOp,
    RevertOp,
    render_replace_entity,
    render_revert_entity,
    replace_or_revert_entity,
)

from ..utils import quote_identifier, quote_sql_literal

if t.TYPE_CHECKING:
    from alembic.autogenerate.api import AutogenContext
    from alembic_utils.replaceable_entity import ReplaceableEntity

# Below "alembic", because the usual env.py disables other loggers that exist already.
logger = logging.getLogger("alembic.pg_audit.row_key")

Order = t.Literal["name", "position"]

KEY_FUNCTION_SIGNATURE = "get_pk_values(relid oid, row_data jsonb)"

# The SQL below must not contain percent signs: they are doubled in the SQL that
# `alembic upgrade --sql` writes.

# The body of get_pk_values() up to 1.2.x.
_USES_POSITION_ORDER = """
    SELECT EXISTS (
        SELECT 1
        FROM pg_catalog.pg_proc AS p
        JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
        WHERE p.proname = 'get_pk_values'
          AND n.nspname = {schema}
          AND p.prosrc ~* 'ORDER\\s+BY\\s+a\\.attnum'
    )
"""

_CHECK_FUNCTION_CHANGE = """
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION USING
            MESSAGE = 'reordering row_key values requires READ COMMITTED isolation';
    END IF;
    IF target IS NULL OR ({uses_position_order}) <> {from_position} THEN
        RETURN;
    END IF;
"""

_CHECK_TABLE = """
    IF target IS NULL THEN
        RAISE EXCEPTION USING MESSAGE = 'table ' || {table_label} || ' does not exist';
    END IF;
"""

_CHECK_UNDECIDED = """
    IF undecided > 0 THEN
        RAISE EXCEPTION USING
            MESSAGE = 'cannot tell the current row_key order of ' || undecided
                || ' rows of ' || {table_label},
            HINT = 'Their key columns are excluded or were renamed. Pass max_id '
                'or min_id to reorder only rows that are known to need it.';
    END IF;
"""

# A row is in a given order if every key value that its data contains is at that
# position. Changed values take precedence, because row_key holds the new key.
_KEYS = """
    SELECT activity.id, activity.row_key, checked.*
    FROM {activity} AS activity
    CROSS JOIN LATERAL (
        SELECT
            coalesce(activity.old_data, '{{}}') || coalesce(activity.changed_data, '{{}}')
    ) AS recorded(data)
    CROSS JOIN LATERAL (
        SELECT
            bool_and(
                NOT recorded.data ? name
                OR recorded.data ->> name
                    IS NOT DISTINCT FROM activity.row_key ->> source_index
            ) AS in_source,
            bool_and(
                NOT recorded.data ? name
                OR recorded.data ->> name
                    IS NOT DISTINCT FROM activity.row_key ->> wanted_index
            ) AS in_wanted,
            jsonb_agg(activity.row_key -> source_index ORDER BY wanted_index) AS new_key
        FROM (
            SELECT
                name,
                array_position(source, name) - 1 AS source_index,
                array_position(wanted, name) - 1 AS wanted_index
            FROM unnest(wanted) AS name
        ) AS columns
    ) AS checked
    WHERE activity.schema_name = {schema}
      AND activity.table_name = {table}
      AND CASE jsonb_typeof(activity.row_key)
          WHEN 'array' THEN jsonb_array_length(activity.row_key) = cardinality(wanted)
          ELSE false
      END{bounds}
"""

# Tells the client how many rows were left alone, since a DO block returns nothing.
_UNMATCHED_SETTING = "flask_pga.unmatched_row_keys"

_REORDER = """DO $pga_row_key$
DECLARE
    target regclass := to_regclass({regclass});
    source text[];
    wanted text[];
    undecided bigint;
    unmatched bigint;
BEGIN
    PERFORM set_config({unmatched_setting}, '0', false);{check_target}
    SELECT array_agg(a.attname ORDER BY a.{source_column}),
           array_agg(a.attname ORDER BY a.{wanted_column})
    INTO source, wanted
    FROM pg_catalog.pg_index AS i
    JOIN pg_catalog.pg_attribute AS a
      ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey[0:i.indnkeyatts - 1])
    WHERE i.indrelid = target AND i.indisprimary;
    IF source IS NULL{skip_same_order} THEN
        RETURN;
    END IF;

    WITH keys AS MATERIALIZED ({keys}),
    reordered AS (
        UPDATE {activity} AS activity SET row_key = keys.new_key
        FROM keys
        WHERE activity.id = keys.id
          AND keys.new_key <> keys.row_key
          AND keys.in_source
    )
    SELECT
        count(*) FILTER (WHERE in_source AND in_wanted AND new_key <> row_key),
        count(*) FILTER (WHERE NOT in_source AND NOT in_wanted)
    INTO undecided, unmatched
    FROM keys;
{check_undecided}
    IF unmatched > 0 THEN
        PERFORM set_config({unmatched_setting}, unmatched::text, false);
        RAISE WARNING USING
            MESSAGE = 'left the row_key of ' || unmatched || ' rows of ' || {regclass}
                || ' unchanged, because their recorded key values match neither order';
    END IF;
END
$pga_row_key$"""


def _literal(value: str) -> str:
    """Quote a string without using percent signs, see above."""
    literal = quote_sql_literal(value)
    if "%" in literal:
        return "(" + literal.replace("%", "' || chr(37) || '") + ")"
    return literal


@Operations.register_operation("reorder_pga_row_keys")
class ReorderRowKeysOp(MigrateOperation):
    """Reorder the ``row_key`` values of a table with a composite primary key."""

    def __init__(
        self,
        table_name: str,
        *,
        schema: str | None = None,
        audit_schema: str | None = None,
        order: Order = "name",
        min_id: int | None = None,
        max_id: int | None = None,
        with_function_change: bool = False,
    ) -> None:
        if order not in t.get_args(Order):
            raise ValueError(f"order must be 'name' or 'position', not {order!r}")
        self.table_name = table_name
        self.schema = schema
        self.audit_schema = audit_schema
        self.order = order
        self.min_id = min_id
        self.max_id = max_id
        self.with_function_change = with_function_change

    @classmethod
    def reorder_pga_row_keys(
        cls,
        operations: Operations,
        table_name: str,
        *,
        schema: str | None = None,
        audit_schema: str | None = None,
        order: Order = "name",
        min_id: int | None = None,
        max_id: int | None = None,
        with_function_change: bool = False,
    ) -> None:
        """Reorder existing composite ``row_key`` values of an audited table.

        ``order="name"`` converts rows written before 1.3.0 so that
        ``fetch_activity()`` finds them. ``order="position"`` converts them back, after
        downgrading to an older version.

        Rows that already have the requested order are recognized by the key values in
        ``old_data`` and ``changed_data``, and are left alone. This is not possible if
        the key columns are excluded from auditing or were renamed. Such rows raise an
        error, unless ``min_id`` or ``max_id`` (``pga_activity.id``, inclusive) limits
        the operation to rows that are known to need reordering, or
        ``with_function_change`` is set. Rows whose recorded values match neither order
        are never changed, and a warning with their number is logged.

        :param schema: schema of the audited table, by default ``current_schema()``.
        :param audit_schema: schema of ``pga_activity``, by default the one found
            through ``search_path``.
        :param with_function_change: used by generated migrations, directly before
            ``get_pk_values()`` is replaced. Blocks writes to audited tables until the
            transaction ends, and does nothing if the installed function already uses
            the requested order. Otherwise, rows whose order cannot be recognized are
            assumed to have the order of the installed function.
        """
        operations.invoke(
            cls(
                table_name,
                schema=schema,
                audit_schema=audit_schema,
                order=order,
                min_id=min_id,
                max_id=max_id,
                with_function_change=with_function_change,
            )
        )

    @property
    def statements(self) -> list[str]:
        activity = "pga_activity"
        function_schema = "current_schema()"
        if self.audit_schema:
            activity = f"{quote_identifier(self.audit_schema, schema=True)}.{activity}"
            function_schema = _literal(self.audit_schema)
        # Quoted unconditionally, because to_regclass() folds unquoted names.
        quoted = [
            '"' + name.replace('"', '""') + '"'
            for name in (self.schema, self.table_name)
            if name
        ]
        label = _literal(".".join(quoted))
        schema = _literal(self.schema) if self.schema else "current_schema()"
        bounds = "".join(
            f"\n      AND activity.id {operator} {int(bound)}"
            for operator, bound in ((">=", self.min_id), ("<=", self.max_id))
            if bound is not None
        )
        keys = _KEYS.format(
            activity=activity,
            schema=schema,
            table=_literal(self.table_name),
            bounds=bounds,
        )
        if self.with_function_change:
            check_target = _CHECK_FUNCTION_CHANGE.format(
                uses_position_order=_USES_POSITION_ORDER.format(schema=function_schema),
                from_position="true" if self.order == "name" else "false",
            )
        else:
            check_target = _CHECK_TABLE.format(table_label=label)
        check_undecided = ""
        if not (self.with_function_change or bounds):
            check_undecided = _CHECK_UNDECIDED.format(table_label=label)
        columns = ("attnum", "attname")
        source, wanted = columns if self.order == "name" else reversed(columns)
        reorder = _REORDER.format(
            regclass=label,
            unmatched_setting=quote_sql_literal(_UNMATCHED_SETTING),
            check_target=check_target,
            source_column=source,
            wanted_column=wanted,
            # Without the lock there is time to look for rows that match neither order.
            skip_same_order=" OR source = wanted" if self.with_function_change else "",
            check_undecided=check_undecided,
            activity=activity,
            keys=keys,
        )
        if self.with_function_change:
            # A separate statement, because PostgreSQL rejects it outside a transaction,
            # where the lock would be released too early.
            lock = f"LOCK TABLE {activity} IN SHARE ROW EXCLUSIVE MODE"
            return [lock, reorder]
        return [reorder]

    def reverse(self) -> ReorderRowKeysOp:
        return ReorderRowKeysOp(
            self.table_name,
            schema=self.schema,
            audit_schema=self.audit_schema,
            order="position" if self.order == "name" else "name",
            min_id=self.min_id,
            max_id=self.max_id,
            with_function_change=self.with_function_change,
        )

    def to_diff_tuple(self) -> tuple[t.Any, ...]:
        return ("reorder_row_keys", self.schema, self.table_name, self.order)


@Operations.implementation_for(ReorderRowKeysOp)
def reorder_row_keys(operations: Operations, operation: ReorderRowKeysOp) -> None:
    for statement in operation.statements:
        # Keep names that contain a colon from being read as bind parameters.
        operations.execute(sa.text(statement.replace(":", "\\:")))
    context = operations.get_context()
    if context.as_sql or context.connection is None:
        return
    # Drivers do not show the warning of the server.
    unmatched = context.connection.scalar(
        sa.select(sa.func.current_setting(_UNMATCHED_SETTING))
    )
    if unmatched != "0":
        logger.warning(
            "Left the row_key of %s rows of %s unchanged, because their recorded key "
            "values match neither order",
            unmatched,
            operation.table_name,
        )


@renderers.dispatch_for(ReorderRowKeysOp)
def render_reorder_row_keys(
    autogen_context: AutogenContext, op: ReorderRowKeysOp
) -> str:
    # The import registers the operation.
    autogen_context.imports.add("import flask_postgresql_audit.alembic")
    arguments = [repr(op.table_name)]
    for name in ("schema", "audit_schema", "order", "min_id", "max_id"):
        value = getattr(op, name)
        if value is not None:
            arguments.append(f"{name}={value!r}")
    if op.with_function_change:
        arguments.append("with_function_change=True")
    lines = "".join(f"    {argument},\n" for argument in arguments)
    return f"op.reorder_pga_row_keys(\n{lines})"


class RowKeyFunctionOp(MigrateOperation):
    """Mark an operation that replaces ``get_pk_values()`` and reorders the rows.

    It is a single operation, so that nothing can be placed in between, and so that the
    rows are reordered before the function is replaced in both directions.
    """

    reorder_ops: tuple[ReorderRowKeysOp, ...]


class ReplaceRowKeyFunctionOp(ReplaceOp, RowKeyFunctionOp):
    def __init__(
        self, target: ReplaceableEntity, reorder_ops: t.Iterable[ReorderRowKeysOp]
    ) -> None:
        super().__init__(target)
        self.reorder_ops = tuple(reorder_ops)

    def reverse(self) -> RevertRowKeyFunctionOp:
        return RevertRowKeyFunctionOp(
            self.target, [op.reverse() for op in self.reorder_ops]
        )


class RevertRowKeyFunctionOp(RevertOp, RowKeyFunctionOp):
    def __init__(
        self, target: ReplaceableEntity, reorder_ops: t.Iterable[ReorderRowKeysOp]
    ) -> None:
        super().__init__(target)
        self.reorder_ops = tuple(reorder_ops)


@Operations.implementation_for(ReplaceRowKeyFunctionOp)
def replace_row_key_function(
    operations: Operations, operation: ReplaceRowKeyFunctionOp
) -> None:
    for reorder_op in operation.reorder_ops:
        operations.invoke(reorder_op)
    replace_or_revert_entity(operations, operation)


@renderers.dispatch_for(ReplaceRowKeyFunctionOp)
@renderers.dispatch_for(RevertRowKeyFunctionOp)
def render_row_key_function(
    autogen_context: AutogenContext,
    op: ReplaceRowKeyFunctionOp | RevertRowKeyFunctionOp,
) -> list[str]:
    render = (
        render_replace_entity
        if isinstance(op, ReplaceRowKeyFunctionOp)
        else render_revert_entity
    )
    return [
        *(render_reorder_row_keys(autogen_context, item) for item in op.reorder_ops),
        render(autogen_context, op),
    ]


def add_row_key_reordering(
    connection: sa.Connection,
    upgrade_ops: ops.UpgradeOps,
    audit_schema: str,
    tables: t.Iterable[tuple[str, sa.Table]],
) -> None:
    """Reorder existing keys when the migration replaces the function they came from."""
    composite = sorted(
        (schema, table.name) for schema, table in tables if len(table.primary_key) > 1
    )
    if not composite:
        return
    for position, op in enumerate(upgrade_ops.ops):
        if (
            type(op) is ReplaceOp
            and op.target.schema == audit_schema
            and op.target.signature == KEY_FUNCTION_SIGNATURE
        ):
            query = _USES_POSITION_ORDER.format(schema=":schema")
            if connection.scalar(sa.text(query), {"schema": audit_schema}):
                # Last, because locking pga_activity before pga_transaction can deadlock
                # with writes. reorder_migration_ops does this for downgrades too.
                del upgrade_ops.ops[position]
                upgrade_ops.ops.append(
                    ReplaceRowKeyFunctionOp(
                        op.target,
                        [
                            ReorderRowKeysOp(
                                name,
                                schema=schema,
                                audit_schema=audit_schema,
                                with_function_change=True,
                            )
                            for schema, name in composite
                        ],
                    )
                )
            return
