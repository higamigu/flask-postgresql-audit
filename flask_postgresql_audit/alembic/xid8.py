from copy import copy
from typing import Any, cast

import sqlalchemy as sa
from alembic.autogenerate import render, renderers
from alembic.autogenerate.api import AutogenContext
from alembic.operations import ops

from ..types import XID8, register_xid8_type

__all__ = ["XID8AlterColumnOp", "apply_xid8_type_changes", "register_xid8_type"]


class XID8AlterColumnOp(ops.AlterColumnOp):
    """Alter column operation that renders a PostgreSQL ``USING`` clause."""

    def __init__(self, *args: Any, postgresql_using: str, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.postgresql_using = postgresql_using

    def reverse(self) -> ops.AlterColumnOp:
        # The base method passes only ``kw`` on to the constructor.
        source = copy(self)
        source.kw = {**self.kw, "postgresql_using": self.postgresql_using}
        reversed_op = super(XID8AlterColumnOp, source).reverse()
        if using := _xid8_using_clause(reversed_op):
            cast(XID8AlterColumnOp, reversed_op).postgresql_using = using
        return reversed_op


@renderers.dispatch_for(XID8AlterColumnOp)
def render_xid8_alter_column(
    autogen_context: AutogenContext, op: XID8AlterColumnOp
) -> str:
    text = render._alter_column(autogen_context, op)
    return text[:-1] + f",\n           postgresql_using={op.postgresql_using!r})"


def _xid8_using_clause(op: ops.AlterColumnOp) -> str | None:
    if op.column_name != "native_transaction_id":
        return None

    existing = op.existing_type
    modify = op.modify_type

    if isinstance(modify, XID8) and isinstance(existing, sa.BigInteger):
        return f"{op.column_name}::text::xid8"
    if isinstance(existing, XID8) and isinstance(modify, sa.BigInteger):
        return f"{op.column_name}::text::bigint"
    return None


def _make_xid8_alter_column_op(op: ops.AlterColumnOp, using: str) -> XID8AlterColumnOp:
    kw = dict(op.kw)
    kw.pop("postgresql_using", None)
    return XID8AlterColumnOp(
        op.table_name,
        op.column_name,
        schema=op.schema,
        existing_type=op.existing_type,
        existing_server_default=op.existing_server_default,
        existing_nullable=op.existing_nullable,
        existing_comment=op.existing_comment,
        modify_nullable=op.modify_nullable,
        modify_comment=op.modify_comment,
        modify_server_default=op.modify_server_default,
        modify_name=op.modify_name,
        modify_type=op.modify_type,
        postgresql_using=using,
        **kw,
    )


def add_xid8_using_clauses(container: ops.OpContainer) -> None:
    """Add ``USING`` clauses for ``native_transaction_id`` type migrations."""
    for index, op in enumerate(container.ops):
        if isinstance(op, XID8AlterColumnOp):
            continue
        if isinstance(op, ops.AlterColumnOp):
            if using := _xid8_using_clause(op):
                container.ops[index] = _make_xid8_alter_column_op(op, using)
        elif isinstance(op, ops.OpContainer):
            add_xid8_using_clauses(op)


def apply_xid8_type_changes(directives: list[Any]) -> None:
    """Add ``USING`` clauses for ``native_transaction_id`` type migrations."""
    for directive in directives:
        for container in (
            getattr(directive, "upgrade_ops", None),
            getattr(directive, "downgrade_ops", None),
        ):
            if container is not None:
                add_xid8_using_clauses(container)
