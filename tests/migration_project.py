"""A throwaway application with its own database and Alembic migrations."""

import contextlib
import io
import shutil
import typing as t
import uuid
from collections.abc import Generator
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic_utils.replaceable_entity import registry
from flask import Flask
from flask_sqlalchemy import SQLAlchemy

from flask_postgresql_audit import PostgreSQLAudit
from flask_postgresql_audit.alembic import setup as alembic_setup
from tests.app import DefaultConfig
from tests.app import audit as global_audit
from tests.app import db as global_db
from tests.utils import REPO_ROOT

ENV_PY = """
from alembic import context

from flask_postgresql_audit.alembic import (
    chain_revision_directives,
    reorder_migration_ops,
)

context.configure(
    connection=context.config.attributes["connection"],
    target_metadata=context.config.attributes["target_metadata"],
    include_schemas=context.config.attributes["include_schemas"],
    include_name=context.config.attributes["include_name"],
    process_revision_directives=chain_revision_directives(reorder_migration_ops),
)
with context.begin_transaction():
    context.run_migrations()
"""


class MigrationProject:
    # Set by tests that use a single audited model.
    model: t.Any

    def __init__(self, directory: Path, database: str, audit: PostgreSQLAudit):
        self.directory = directory
        self.audit = audit
        self.include_schemas = True
        # Of the connection that upgrades and downgrades.
        self.execution_options: dict[str, t.Any] = {}
        # Schemas to compare, like the include_name example in README.md.
        self.compared_schemas: set[str | None] | None = None
        self.db = SQLAlchemy()
        self.app = Flask(database)
        self.app.config["SQLALCHEMY_DATABASE_URI"] = (
            sa.engine.make_url(DefaultConfig.SQLALCHEMY_DATABASE_URI)
            .set(database=database)
            .render_as_string(hide_password=False)
        )
        self.db.init_app(self.app)

    def init_audit(self) -> None:
        self.audit.init_app(self.app, self.db)

    @contextlib.contextmanager
    def next_version(self, audit: PostgreSQLAudit) -> Generator[SQLAlchemy]:
        """Replace the application by one with other models, on the same database.

        Define the models on the ``SQLAlchemy`` object, then call ``init_audit()``.
        """
        previous = self.app, self.db, self.audit
        self.audit.remove_listeners()
        self.app, self.db, self.audit = (
            Flask(f"{self.app.name}-next"),
            SQLAlchemy(),
            audit,
        )
        self.app.config.update(previous[0].config)
        self.db.init_app(self.app)
        try:
            with self.app.app_context():
                yield self.db
        finally:
            audit.remove_listeners()
            with self.app.app_context():
                self.db.engine.dispose()
            self.app, self.db, self.audit = previous

    def _run(self, action, *args, output: io.StringIO | None = None, **kwargs) -> None:
        config = Config(output_buffer=output)
        config.set_main_option("script_location", str(self.directory))
        engine = self.db.engine
        if action in (command.upgrade, command.downgrade):
            engine = engine.execution_options(**self.execution_options)
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            config.attributes["target_metadata"] = self.db.metadata
            config.attributes["include_schemas"] = self.include_schemas
            config.attributes["include_name"] = self._include_name
            action(config, *args, **kwargs)

    def _include_name(self, name, type_, parent_names) -> bool:
        if type_ == "schema" and self.compared_schemas is not None:
            return name in self.compared_schemas
        return True

    def revision(self, rev_id: str) -> str:
        """Autogenerate a revision and return its source."""
        self._run(command.revision, message="test", autogenerate=True, rev_id=rev_id)
        (path,) = (self.directory / "versions").glob(f"{rev_id}_*.py")
        source = path.read_text()
        compile(source, str(path), "exec")
        return source

    def upgrade(self) -> None:
        self._run(command.upgrade, "head")

    def apply_offline(self, action, revision: str) -> None:
        """Generate SQL with `--sql`, and run it like psql would."""
        output = io.StringIO()
        self._run(action, revision, sql=True, output=output)
        with self.db.engine.connect() as connection:
            connection.execution_options(no_parameters=True)
            connection.exec_driver_sql(output.getvalue())

    def downgrade(self, revision: str) -> None:
        self._run(command.downgrade, revision)

    def check(self) -> None:
        """Run `alembic check`, which raises when there are pending changes."""
        self._run(command.check)

    def set_search_path(self, search_path: str) -> None:
        """Change the default search_path, like a role or database setting would."""
        database = self.db.engine.url.database
        self.execute(f'ALTER DATABASE "{database}" SET search_path = {search_path}')
        # SQLAlchemy reads the default schema only on an engine's first connection.
        self.db.engine.dispose()
        with self.db.engine.connect() as connection:
            dialect = connection.dialect
            dialect.default_schema_name = connection.scalar(
                sa.text("SELECT current_schema()")
            )

    def execute(self, statement: str) -> None:
        with self.db.engine.begin() as connection:
            connection.execute(sa.text(statement))

    def scalars(self, statement: str) -> list:
        with self.db.engine.connect() as connection:
            return list(connection.scalars(sa.text(statement)))


@contextlib.contextmanager
def migration_project(
    directory: Path, audit: PostgreSQLAudit | None = None
) -> Generator[MigrationProject]:
    """Yield a project, isolated from the test application's global state."""
    database = f"pga_project_{uuid.uuid4().hex[:12]}"
    (directory / "versions").mkdir(parents=True)
    (directory / "env.py").write_text(ENV_PY)
    shutil.copy(REPO_ROOT / "tests/migrations/script.py.mako", directory)

    entities = registry._entities.copy()
    blind_entities = list(alembic_setup._blind_entities)
    admin = global_db.engine.execution_options(isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(sa.text(f'CREATE DATABASE "{database}"'))

    project = MigrationProject(directory, database, audit or PostgreSQLAudit())
    global_audit.remove_listeners()
    registry._entities.clear()
    alembic_setup._blind_entities.clear()
    try:
        with project.app.app_context():
            yield project
    finally:
        project.audit.remove_listeners()
        global_audit.attach_listeners()
        registry._entities.clear()
        registry._entities.update(entities)
        alembic_setup._blind_entities[:] = blind_entities
        with project.app.app_context():
            project.db.engine.dispose()
        with admin.connect() as connection:
            connection.execute(
                sa.text(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
            )
