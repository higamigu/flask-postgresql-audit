"""Alembic environment used by check_release_compat.py."""

from alembic import context
from app import app, db

from flask_postgresql_audit.alembic import (
    chain_revision_directives,
    reorder_migration_ops,
)


def record_operations(migration_context, revision, directives):
    context.config.attributes["operations"] = [
        type(op).__name__ for op in directives[0].upgrade_ops.ops
    ]


with app.app_context(), db.engine.connect() as connection:
    context.configure(
        connection=connection,
        target_metadata=db.metadata,
        include_schemas=True,
        process_revision_directives=chain_revision_directives(
            reorder_migration_ops, record_operations
        ),
    )
    with context.begin_transaction():
        context.run_migrations()
