"""Alembic support for the enum type shared by all ``DocumentStaging`` models.

Alembic creates an enum type together with each table that uses it, so only the first
staged table could be migrated. Generated migrations instead create the type once, only
if it is missing, and drop it on downgrade only if nothing uses it anymore.
"""

from __future__ import annotations

import typing as t

from alembic.autogenerate import renderers
from alembic.operations import MigrateOperation, ops
from sqlalchemy.dialects.postgresql import ENUM

from ..utils import quote_identifier, quote_sql_literal

if t.TYPE_CHECKING:
    from alembic.autogenerate.api import AutogenContext

DOCSTATUS_ENUM_NAME = "docstatus_enum"


def _is_shared_enum(type_: object) -> t.TypeGuard[ENUM]:
    # Respect a type that something else already creates separately.
    return (
        isinstance(type_, ENUM)
        and type_.name == DOCSTATUS_ENUM_NAME
        and type_.create_type is not False
    )


def render_docstatus_enum(
    type_: object, autogen_context: AutogenContext
) -> str | t.Literal[False]:
    """Render the shared type so that creating a table does not create it."""
    if not _is_shared_enum(type_):
        return False
    autogen_context.imports.add("from sqlalchemy.dialects import postgresql")
    arguments = [repr(value) for value in type_.enums]
    arguments.append(f"name={type_.name!r}")
    if type_.schema:
        arguments.append(f"schema={type_.schema!r}")
    arguments.append("create_type=False")
    return f"postgresql.ENUM({', '.join(arguments)})"


class DocstatusEnumOperation(MigrateOperation):
    def __init__(self, enums: t.Sequence[str], schema: str | None = None) -> None:
        self.enums = tuple(enums)
        self.schema = schema

    @property
    def type_name(self) -> str:
        if self.schema:
            schema = quote_identifier(self.schema, schema=True)
            return f"{schema}.{DOCSTATUS_ENUM_NAME}"
        return DOCSTATUS_ENUM_NAME


class CreateDocstatusEnumOp(DocstatusEnumOperation):
    """Create the shared enum type unless it exists."""

    @property
    def statement(self) -> str:
        values = ", ".join(quote_sql_literal(value) for value in self.enums)
        name = quote_sql_literal(self.type_name)
        # No percent signs: they are doubled in the SQL that `--sql` writes.
        message = quote_sql_literal(
            f"type {self.type_name} already exists without the labels of this enum"
        )
        return (
            "DO $$ BEGIN "
            f"CREATE TYPE {self.type_name} AS ENUM ({values}); "
            "EXCEPTION WHEN duplicate_object THEN "
            # Using an unrelated type would only fail later, when rows are written.
            f"IF NOT ARRAY[{values}] <@ ARRAY(SELECT enumlabel::text FROM pg_enum "
            f"WHERE enumtypid = to_regtype({name})) THEN "
            f"RAISE EXCEPTION USING MESSAGE = {message}; "
            "END IF; END $$"
        )

    def reverse(self) -> DropDocstatusEnumOp:
        return DropDocstatusEnumOp(self.enums, self.schema)

    def to_diff_tuple(self) -> tuple[str, str]:
        return ("create_enum", self.type_name)


class DropDocstatusEnumOp(DocstatusEnumOperation):
    """Drop the shared enum type unless something still depends on it."""

    @property
    def statement(self) -> str:
        return (
            "DO $$ BEGIN "
            f"DROP TYPE IF EXISTS {self.type_name}; "
            "EXCEPTION WHEN dependent_objects_still_exist THEN NULL; END $$"
        )

    def reverse(self) -> CreateDocstatusEnumOp:
        return CreateDocstatusEnumOp(self.enums, self.schema)

    def to_diff_tuple(self) -> tuple[str, str]:
        return ("drop_enum", self.type_name)


@renderers.dispatch_for(CreateDocstatusEnumOp)
@renderers.dispatch_for(DropDocstatusEnumOp)
def render_docstatus_enum_operation(
    autogen_context: AutogenContext, op: CreateDocstatusEnumOp | DropDocstatusEnumOp
) -> str:
    return f"op.execute({op.statement!r})"


def _new_column_types(op: MigrateOperation) -> t.Iterator[object]:
    if isinstance(op, ops.OpContainer):
        for child in op.ops:
            yield from _new_column_types(child)
    elif isinstance(op, ops.CreateTableOp):
        for item in op.columns:
            yield getattr(item, "type", None)
    elif isinstance(op, ops.AddColumnOp):
        yield op.column.type
    elif isinstance(op, ops.AlterColumnOp):
        yield op.modify_type


def add_docstatus_enum_op(upgrade_ops: ops.UpgradeOps) -> None:
    """Create the type, once per schema, before the first operation that needs it."""
    result: list[MigrateOperation] = []
    schemas: set[str | None] = set()
    for op in upgrade_ops.ops:
        for type_ in _new_column_types(op):
            if _is_shared_enum(type_) and type_.schema not in schemas:
                schemas.add(type_.schema)
                result.append(CreateDocstatusEnumOp(type_.enums, type_.schema))
        result.append(op)
    upgrade_ops.ops[:] = result
