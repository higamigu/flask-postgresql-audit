"""Alembic support for revoking PUBLIC EXECUTE on ``create_activity()``.

``create_activity()`` is a ``SECURITY DEFINER`` trigger function. PostgreSQL
grants ``EXECUTE`` on new functions to ``PUBLIC`` by default, which lets any
role with ``TEMP`` and audit-schema ``USAGE`` attach the function as a trigger
on its own temporary table. Revoking ``PUBLIC`` ``EXECUTE`` limits trigger
attachment to the function owner; existing triggers on audited tables keep
firing for normal DML roles.

Downgrades keep the revocation in place instead of restoring the insecure
``PUBLIC`` grant.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from alembic.autogenerate import renderers
from alembic.operations import MigrateOperation
from sqlalchemy import Connection, text

from ..utils import quote_identifier

if TYPE_CHECKING:
    from alembic.autogenerate.api import AutogenContext

_NEEDS_REVOKE_QUERY = text(
    """
    SELECT
        NOT EXISTS (
            SELECT 1
            FROM pg_catalog.pg_proc AS p
            JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
            WHERE n.nspname = :schema
              AND p.proname = 'create_activity'
              AND p.pronargs = 0
        )
        OR EXISTS (
            SELECT 1
            FROM pg_catalog.pg_proc AS p
            JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
            CROSS JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(p.proacl, pg_catalog.acldefault('f', p.proowner))
            ) AS acl
            WHERE n.nspname = :schema
              AND p.proname = 'create_activity'
              AND p.pronargs = 0
              AND acl.grantee = 0
              AND acl.privilege_type = 'EXECUTE'
        )
    """
)


class RevokeCreateActivityExecuteOp(MigrateOperation):
    """Revoke ``PUBLIC`` ``EXECUTE`` from ``create_activity()``."""

    def __init__(self, schema_name: str) -> None:
        self.schema_name = schema_name

    @property
    def statement(self) -> str:
        target = f"{quote_identifier(self.schema_name, schema=True)}.create_activity()"
        return f"REVOKE EXECUTE ON FUNCTION {target} FROM PUBLIC"

    def reverse(self) -> RevokeCreateActivityExecuteOp:
        return RevokeCreateActivityExecuteOp(self.schema_name)

    def to_diff_tuple(self) -> tuple[str, str, str]:
        return ("revoke_execute", "create_activity", self.schema_name)


@renderers.dispatch_for(RevokeCreateActivityExecuteOp)
def render_revoke_create_activity_execute(
    autogen_context: AutogenContext, op: RevokeCreateActivityExecuteOp
) -> str:
    return f"op.execute({op.statement!r})"


def public_execute_revoke_op(
    connection: Connection, schema_name: str
) -> RevokeCreateActivityExecuteOp | None:
    """Return an op when ``create_activity()`` is missing or PUBLIC can run it."""
    if connection.scalar(_NEEDS_REVOKE_QUERY, {"schema": schema_name}):
        return RevokeCreateActivityExecuteOp(schema_name)
    return None
