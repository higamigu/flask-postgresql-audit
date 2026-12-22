from __future__ import annotations

import contextlib
import subprocess
import sys
from types import SimpleNamespace
from typing import Any, cast

import pytest
import sqlalchemy as sa
from alembic.autogenerate import compare_metadata, render
from alembic.autogenerate.api import AutogenContext
from alembic.migration import MigrationContext
from alembic.operations import ops

from flask_postgresql_audit import PostgreSQLAudit
from flask_postgresql_audit.alembic import (
    apply_xid8_type_changes,
    reorder_migration_ops,
)
from flask_postgresql_audit.alembic.constraint import (
    CREATE_BTREE_GIST,
    legacy_constraint_op,
)
from flask_postgresql_audit.alembic.xid8 import XID8AlterColumnOp
from flask_postgresql_audit.types import XID8

from .app import audit, db
from .migration_project import migration_project
from .utils import downgrade, revision, upgrade


@pytest.mark.usefixtures("test_client")
class TestXID8AlembicSupport:
    def test_columns_reflect_as_xid8(self):
        inspector = sa.inspect(db.engine)

        schema = audit.schema_name or None
        for table_name in ("pga_activity", "pga_transaction"):
            columns = {
                column["name"]: column["type"]
                for column in inspector.get_columns(table_name, schema=schema)
            }
            assert isinstance(columns["native_transaction_id"], XID8)

    def test_autogenerate_does_not_change_xid8_columns(self):
        with db.engine.connect() as connection:
            context = MigrationContext.configure(
                connection, opts={"include_schemas": True}
            )
            diffs = compare_metadata(context, db.metadata)

        assert not any(
            isinstance(diff, tuple)
            and diff[0] == "modify_type"
            and diff[3] == "native_transaction_id"
            for diff in diffs
        )

    def test_adds_using_clause_when_upgrading_to_xid8(self):
        alter = ops.AlterColumnOp(
            "pga_activity",
            "native_transaction_id",
            existing_type=sa.BigInteger(),
            modify_type=XID8(),
        )
        directive = SimpleNamespace(
            upgrade_ops=ops.UpgradeOps(ops=[alter]),
            downgrade_ops=None,
        )

        apply_xid8_type_changes([directive])

        result = directive.upgrade_ops.ops[0]
        assert isinstance(result, XID8AlterColumnOp)
        assert result.postgresql_using == "native_transaction_id::text::xid8"

    def test_adds_using_clause_when_downgrading_to_bigint(self):
        alter = ops.AlterColumnOp(
            "pga_activity",
            "native_transaction_id",
            existing_type=XID8(),
            modify_type=sa.BigInteger(),
        )
        directive = SimpleNamespace(
            upgrade_ops=ops.UpgradeOps(ops=[]),
            downgrade_ops=ops.DowngradeOps(ops=[alter]),
        )

        apply_xid8_type_changes([directive])

        result = directive.downgrade_ops.ops[0]
        assert isinstance(result, XID8AlterColumnOp)
        assert result.postgresql_using == "native_transaction_id::text::bigint"

    def test_renders_using_clause(self):
        alter = XID8AlterColumnOp(
            "pga_activity",
            "native_transaction_id",
            existing_type=sa.BigInteger(),
            modify_type=XID8(),
            postgresql_using="native_transaction_id::text::xid8",
        )
        context = AutogenContext(
            MigrationContext.configure(dialect_name="postgresql"),
            opts={
                "alembic_module_prefix": "op.",
                "sqlalchemy_module_prefix": "sa.",
                "user_module_prefix": None,
                "include_schemas": True,
            },
        )

        rendered = render.render_op_text(context, alter)

        assert "postgresql_using='native_transaction_id::text::xid8'" in rendered
        assert "flask_postgresql_audit.types.XID8()" in rendered

    def test_renders_xid8_type_with_package_path(self):
        context = AutogenContext(
            MigrationContext.configure(dialect_name="postgresql"),
            opts={
                "alembic_module_prefix": "op.",
                "sqlalchemy_module_prefix": "sa.",
                "user_module_prefix": None,
                "include_schemas": True,
            },
        )

        rendered = render._repr_type(XID8(), context)

        assert rendered == "flask_postgresql_audit.types.XID8()"
        assert "from sqlalchemy.dialects import postgresql" not in context.imports

    def test_reorder_adds_xid8_import_to_migration_script(self):
        create = ops.CreateTableOp(
            "pga_activity",
            [sa.Column("native_transaction_id", XID8())],
            schema="public",
        )
        directive = SimpleNamespace(
            upgrade_ops=ops.UpgradeOps(ops=[create]),
            downgrade_ops=ops.DowngradeOps(
                ops=[ops.DropTableOp("pga_activity", schema="public")]
            ),
            imports=set(),
        )

        reorder_migration_ops(None, None, [cast(Any, directive)])

        assert "import flask_postgresql_audit.types" in directive.imports

    def test_reorder_skips_xid8_import_when_not_used(self):
        create = ops.CreateTableOp(
            "foo", [sa.Column("id", sa.Integer())], schema="public"
        )
        directive = SimpleNamespace(
            upgrade_ops=ops.UpgradeOps(ops=[create]),
            downgrade_ops=ops.DowngradeOps(
                ops=[ops.DropTableOp("foo", schema="public")]
            ),
            imports=set(),
        )

        reorder_migration_ops(None, None, [cast(Any, directive)])

        assert "import flask_postgresql_audit.types" not in directive.imports


@pytest.mark.usefixtures("test_client")
class TestXID8LegacyMigrationGeneration:
    """Autogenerate must produce a runnable migration for a pre-1.2.0 database."""

    def _revert_to_legacy_layout(self, connection=None):
        schema = audit.schema_name or "public"
        prefix = "" if schema == "public" else f"{schema}."

        statements = [
            "CREATE EXTENSION IF NOT EXISTS btree_gist",
            f"DROP INDEX IF EXISTS {prefix}pga_transaction_native_transaction_id_idx",
            (
                f"ALTER TABLE {prefix}pga_transaction"
                " ALTER COLUMN native_transaction_id TYPE bigint"
                " USING native_transaction_id::text::bigint"
            ),
            (
                f"ALTER TABLE {prefix}pga_activity"
                " ALTER COLUMN native_transaction_id TYPE bigint"
                " USING native_transaction_id::text::bigint"
            ),
            (
                f"ALTER TABLE {prefix}pga_transaction"
                " ADD CONSTRAINT pga_transaction_unique_native_tx_id"
                " EXCLUDE USING gist ("
                " native_transaction_id WITH =,"
                " tsrange(issued_at - INTERVAL '1 hour', issued_at) WITH &&)"
            ),
        ]

        with contextlib.ExitStack() as stack:
            if connection is None:
                connection = stack.enter_context(db.engine.begin())
            for statement in statements:
                connection.execute(sa.text(statement))

    def _native_transaction_columns(self):
        inspector = sa.inspect(db.engine)
        schema = audit.schema_name or None

        return {
            table_name: {
                column["name"]: column["type"]
                for column in inspector.get_columns(table_name, schema=schema)
            }["native_transaction_id"]
            for table_name in ("pga_activity", "pga_transaction")
        }

    def _native_transaction_constraint(self):
        schema = audit.schema_name or "public"
        query = sa.text(
            """
            SELECT c.contype
            FROM pg_constraint AS c
            JOIN pg_class AS t ON t.oid = c.conrelid
            JOIN pg_namespace AS n ON n.oid = t.relnamespace
            WHERE t.relname = 'pga_transaction'
              AND n.nspname = :schema
              AND c.conname = 'pga_transaction_unique_native_tx_id'
            """
        )
        with db.engine.connect() as connection:
            return connection.scalar(query, {"schema": schema})

    def test_autogenerated_migration_swaps_legacy_constraint(self, alembic_config_path):
        self._revert_to_legacy_layout()

        revision(
            db.engine,
            alembic_config_path,
            autogenerate=True,
            rev_id="2",
            message="xid8",
        )

        generated = next((alembic_config_path / "versions").glob("2_*.py")).read_text()

        drop_constraint = (
            "ALTER TABLE public.pga_transaction"
            " DROP CONSTRAINT pga_transaction_unique_native_tx_id"
        )
        if audit.schema_name:
            drop_constraint = drop_constraint.replace(
                "public.", f"{audit.schema_name}."
            )

        assert drop_constraint in generated
        assert (
            generated.count("postgresql_using='native_transaction_id::text::xid8'") == 2
        )
        assert "import flask_postgresql_audit.types" in generated
        assert "flask_postgresql_audit.types.XID8()" in generated
        assert "postgresql.XID8()" not in generated
        assert (
            "create_unique_constraint('pga_transaction_unique_native_tx_id'"
            not in generated
        )
        assert "create_index('pga_transaction_native_transaction_id_idx'" in generated

        upgrade(db.engine, alembic_config_path, revision="head")

        assert all(
            isinstance(type_, XID8)
            for type_ in self._native_transaction_columns().values()
        )
        assert self._native_transaction_constraint() is None
        assert CREATE_BTREE_GIST in generated

        # 1.2.0 no longer manages btree_gist, so downgrade must not rely on it.
        with db.engine.begin() as connection:
            connection.execute(sa.text("DROP EXTENSION IF EXISTS btree_gist"))

        downgrade(db.engine, alembic_config_path, revision="1")

        assert all(
            isinstance(type_, sa.BigInteger)
            for type_ in self._native_transaction_columns().values()
        )
        assert self._native_transaction_constraint() == "x"

        # Leave the database consistent with the model metadata again.
        upgrade(db.engine, alembic_config_path, revision="head")

        assert all(
            isinstance(type_, XID8)
            for type_ in self._native_transaction_columns().values()
        )
        assert self._native_transaction_constraint() is None
        index_names = {
            index["name"]
            for index in sa.inspect(db.engine).get_indexes(
                "pga_transaction", schema=audit.schema_name or None
            )
        }
        assert "pga_transaction_native_transaction_id_idx" in index_names

        # The synthetic revision 2 is no longer needed; revision 1 matches the
        # current schema so session teardown can downgrade cleanly.
        for revision_file in (alembic_config_path / "versions").glob("2_*.py"):
            revision_file.unlink()
        with db.engine.begin() as connection:
            connection.execute(sa.text("UPDATE alembic_version SET version_num = '1'"))

    def test_autogenerated_migration_replaces_unique_constraint_with_index(
        self, alembic_config_path
    ):
        schema = audit.schema_name or "public"
        prefix = "" if schema == "public" else f"{schema}."
        with db.engine.begin() as connection:
            connection.execute(
                sa.text(f"DROP INDEX {prefix}pga_transaction_native_transaction_id_idx")
            )
            connection.execute(
                sa.text(
                    f"ALTER TABLE {prefix}pga_transaction"
                    " ADD CONSTRAINT pga_transaction_unique_native_tx_id"
                    " UNIQUE (native_transaction_id)"
                )
            )

        revision(
            db.engine,
            alembic_config_path,
            autogenerate=True,
            rev_id="2",
            message="transaction_index",
        )
        generated = next((alembic_config_path / "versions").glob("2_*.py")).read_text()
        assert (
            "drop_constraint(op.f('pga_transaction_unique_native_tx_id')" in generated
        )
        assert "create_index('pga_transaction_native_transaction_id_idx'" in generated
        assert "postgresql_nulls_not_distinct" not in generated

        upgrade(db.engine, alembic_config_path, revision="head")
        assert self._native_transaction_constraint() is None
        assert "pga_transaction_native_transaction_id_idx" in {
            index["name"]
            for index in sa.inspect(db.engine).get_indexes(
                "pga_transaction", schema=audit.schema_name or None
            )
        }

        downgrade(db.engine, alembic_config_path, revision="1")
        assert self._native_transaction_constraint() == "u"

        upgrade(db.engine, alembic_config_path, revision="head")
        for revision_file in (alembic_config_path / "versions").glob("2_*.py"):
            revision_file.unlink()
        with db.engine.begin() as connection:
            connection.execute(sa.text("UPDATE alembic_version SET version_num = '1'"))

    def test_finds_legacy_constraint_through_search_path(self):
        schema = audit.schema_name or "public"

        # Changes made on this connection are rolled back when it closes.
        with db.engine.connect() as connection:
            self._revert_to_legacy_layout(connection)
            connection.execute(sa.text(f"SET LOCAL search_path TO {schema}, public"))

            op = legacy_constraint_op(connection, None)

            assert op is not None
            assert op.statements == (
                (
                    f"ALTER TABLE {schema}.pga_transaction"
                    " DROP CONSTRAINT pga_transaction_unique_native_tx_id"
                ),
            )

    def test_does_not_warn_about_duplicate_native_transaction_ids(self):
        schema = audit.schema_name or "public"

        with db.engine.connect() as connection:
            self._revert_to_legacy_layout(connection)
            connection.execute(
                sa.text(
                    f"INSERT INTO {schema}.pga_transaction"
                    " (native_transaction_id, issued_at) VALUES"
                    " (42, NOW() - INTERVAL '2 hours'), (42, NOW())"
                )
            )

            op = legacy_constraint_op(connection, audit.schema_name or None)
            assert op is not None


def test_using_clause_is_reversed():
    alter = XID8AlterColumnOp(
        "pga_activity",
        "native_transaction_id",
        schema="audit",
        existing_type=sa.BigInteger(),
        existing_nullable=True,
        modify_type=XID8(),
        postgresql_using="native_transaction_id::text::xid8",
    )

    reversed_op = alter.reverse()

    assert isinstance(reversed_op, XID8AlterColumnOp)
    assert reversed_op.schema == "audit"
    assert reversed_op.existing_nullable is True
    assert isinstance(reversed_op.existing_type, XID8)
    assert isinstance(reversed_op.modify_type, sa.BigInteger)
    assert reversed_op.postgresql_using == "native_transaction_id::text::bigint"
    assert alter.postgresql_using == "native_transaction_id::text::xid8"


@pytest.mark.usefixtures("test_client")
@pytest.mark.parametrize("schema", [None, "audit"])
def test_migration_generated_without_the_reorder_hook(tmp_path, schema):
    """A project that ordered its first migration by hand may not use the hook."""
    with migration_project(
        tmp_path / "migrations", PostgreSQLAudit(schema_name=schema)
    ) as project:
        project.init_audit()
        project.revision("1")
        project.upgrade()
        prefix = project.audit.context["schema_prefix"]
        project.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
        project.execute(f"DROP INDEX {prefix}pga_transaction_native_transaction_id_idx")
        for table in ("pga_transaction", "pga_activity"):
            project.execute(
                f"ALTER TABLE {prefix}{table} ALTER COLUMN native_transaction_id "
                "TYPE bigint USING native_transaction_id::text::bigint"
            )
        project.execute(
            f"ALTER TABLE {prefix}pga_transaction "
            "ADD CONSTRAINT pga_transaction_unique_native_tx_id EXCLUDE USING gist "
            "(native_transaction_id WITH =, "
            "tsrange(issued_at - INTERVAL '1 hour', issued_at) WITH &&)"
        )
        project.execute(
            f"INSERT INTO {prefix}pga_transaction (native_transaction_id, issued_at) "
            "VALUES (42, now())"
        )
        env = project.directory / "env.py"
        hook = (
            "process_revision_directives="
            "chain_revision_directives(reorder_migration_ops),"
        )
        assert hook in env.read_text()
        env.write_text(env.read_text().replace(hook, ""))

        source = project.revision("2")
        for type_name in ("xid8", "bigint"):
            using = f"postgresql_using='native_transaction_id::text::{type_name}'"
            assert source.count(using) == 2

        types = f"SELECT pg_typeof(native_transaction_id)::text FROM {prefix}pga_transaction"
        values = f"SELECT native_transaction_id::text FROM {prefix}pga_transaction"
        project.upgrade()
        assert project.scalars(types) == ["xid8"]
        project.check()
        project.downgrade("1")
        assert project.scalars(types) == ["bigint"]
        project.upgrade()
        assert project.scalars(types) == ["xid8"]
        assert project.scalars(values) == ["42"]


def test_xid8_registered_without_init_app():
    """Legacy migrations can still reference ``postgresql.XID8``."""
    code = (
        "import flask_postgresql_audit\n"
        "from sqlalchemy.dialects import postgresql\n"
        "from flask_postgresql_audit.types import XID8\n"
        "assert postgresql.XID8 is XID8\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_reflection_uses_package_xid8_type(monkeypatch):
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.dialects.postgresql.base import PGDialect

    from flask_postgresql_audit.types import register_xid8_type

    class ForeignXID8:
        pass

    monkeypatch.setitem(PGDialect.ischema_names, "xid8", ForeignXID8)
    monkeypatch.setattr(postgresql, "XID8", ForeignXID8, raising=False)

    register_xid8_type()

    assert PGDialect.ischema_names["xid8"] is XID8
