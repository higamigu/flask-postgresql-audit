"""Reordering composite row_key values written before 1.3.0."""

import contextlib
import json
import logging
import re
import subprocess
import sys
import threading
import time
from collections.abc import Generator

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations, ops
from alembic_utils.reversible_op import ReplaceOp
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Mapped, mapped_column

from flask_postgresql_audit import Audit, PostgreSQLAudit
from flask_postgresql_audit.alembic import entities, row_key
from flask_postgresql_audit.alembic.row_key import (
    ReorderRowKeysOp,
    RowKeyFunctionOp,
    add_row_key_reordering,
)
from tests.migration_project import MigrationProject, migration_project
from tests.utils import REPO_ROOT

pytestmark = pytest.mark.usefixtures("test_client")


# What matters here about the trigger function of the releases before 1.4.0: it calls
# get_pk_values() for each row, in the statement that inserts into pga_activity.
OLD_TRIGGER_FUNCTION = """
CREATE OR REPLACE FUNCTION {prefix}create_activity() RETURNS trigger AS $$
DECLARE
    excluded_cols text[] := TG_ARGV[0];
BEGIN
    IF TG_OP = 'INSERT' THEN
        INSERT INTO {prefix}pga_activity(schema_name, table_name, verb, row_key,
            old_data, changed_data, relid, issued_at)
        SELECT TG_TABLE_SCHEMA, TG_TABLE_NAME, 'insert',
            {prefix}get_pk_values(TG_RELID, to_jsonb(n)), '{{}}',
            to_jsonb(n) - excluded_cols, TG_RELID, now() AT TIME ZONE 'UTC'
        FROM new_table AS n;
    ELSIF TG_OP = 'DELETE' THEN
        INSERT INTO {prefix}pga_activity(schema_name, table_name, verb, row_key,
            old_data, changed_data, relid, issued_at)
        SELECT TG_TABLE_SCHEMA, TG_TABLE_NAME, 'delete',
            {prefix}get_pk_values(TG_RELID, to_jsonb(o)),
            to_jsonb(o) - excluded_cols, '{{}}', TG_RELID, now() AT TIME ZONE 'UTC'
        FROM old_table AS o;
    ELSE
        INSERT INTO {prefix}pga_activity(schema_name, table_name, verb, row_key,
            old_data, changed_data, relid, issued_at)
        SELECT TG_TABLE_SCHEMA, TG_TABLE_NAME, 'update',
            {prefix}get_pk_values(TG_RELID, to_jsonb(n)),
            to_jsonb(o) - excluded_cols,
            jsonb_build_object('name', n.name), TG_RELID, now() AT TIME ZONE 'UTC'
        FROM old_table AS o CROSS JOIN new_table AS n;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
"""


def replace_key_function(project: MigrationProject, order: str) -> None:
    """Install get_pk_values() as released before 1.3.0, or in 1.3.x, and its caller."""
    entity = entities.get_pk_values(**project.audit.context)
    if order == "position":
        assert "ORDER BY a.attname" in entity.definition
        entity.definition = entity.definition.replace(
            "ORDER BY a.attname", "ORDER BY a.attnum"
        )
    with project.db.engine.begin() as connection:
        for statement in entity.to_sql_statement_create_or_replace():
            connection.execute(statement)
        prefix = project.audit.context["schema_prefix"]
        connection.exec_driver_sql(OLD_TRIGGER_FUNCTION.format(prefix=prefix))


@contextlib.contextmanager
def membership_project(
    directory,
    *,
    table: str = "membership",
    schema: str | None = None,
    audit_schema: str | None = None,
    exclude: tuple[str, ...] = (),
) -> Generator[MigrationProject]:
    """A project whose table has its key columns out of name order."""
    audit = PostgreSQLAudit(schema_name=audit_schema)
    with migration_project(directory, audit) as project:
        if schema:
            project.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')

        class Membership(project.db.Model, Audit):  # ty: ignore[unsupported-base]
            __tablename__ = table
            __table_args__ = {"schema": schema}  # noqa: RUF012
            __audit_args__ = {"exclude": exclude}  # noqa: RUF012
            zone: Mapped[str] = mapped_column(primary_key=True)
            account: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
            name: Mapped[str | None]

        project.model = Membership
        project.init_audit()
        project.revision("1")
        project.upgrade()
        yield project


def write(project: MigrationProject, zone: str, account: int) -> None:
    """Record an insert, an update and a delete."""
    session = project.db.session
    row = project.model(zone=zone, account=account, name="a")
    session.add(row)
    session.commit()
    row.name = "b"
    session.commit()
    session.delete(row)
    session.commit()
    session.remove()


def activity_table(project: MigrationProject) -> str:
    return f"{project.audit.context['schema_prefix']}pga_activity"


def row_keys(project: MigrationProject) -> list[list[str]]:
    return project.scalars(f"SELECT row_key FROM {activity_table(project)} ORDER BY id")


def reorder(project: MigrationProject, **options) -> None:
    table = project.model.__table__
    options.setdefault("schema", table.schema)
    options.setdefault("audit_schema", project.audit.context["schema_name"])
    with project.db.engine.begin() as connection:
        operations = Operations(MigrationContext.configure(connection))
        operations.reorder_pga_row_keys(  # ty: ignore[missing-attribute]
            table.name, **options
        )


@pytest.fixture
def warnings(caplog) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.WARNING, logger=row_key.logger.name)
    return caplog


def test_warnings_survive_the_logging_setup_of_alembic(tmp_path):
    """env.py calls fileConfig(), which disables loggers that already exist."""
    config = tmp_path / "alembic.ini"
    config.write_text(
        "[loggers]\nkeys = root,alembic\n"
        "[handlers]\nkeys = console\n"
        "[formatters]\nkeys =\n"
        "[logger_root]\nlevel = WARNING\nhandlers = console\n"
        "[logger_alembic]\nlevel = INFO\nhandlers =\nqualname = alembic\n"
        "[handler_console]\nclass = StreamHandler\nargs = (sys.stderr,)\n"
    )
    script = (
        "import sys; from logging.config import fileConfig\n"
        "from flask_postgresql_audit.alembic.row_key import logger\n"
        "fileConfig(sys.argv[1]); logger.warning('visible')"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, str(config)],
        capture_output=True,
        text=True,
        check=True,
        cwd=REPO_ROOT,
    )
    assert "visible" in result.stderr


class TestReorderOperation:
    @pytest.mark.parametrize(
        "names",
        [
            {},
            {"audit_schema": "audit"},
            {"table": "it's %s", "schema": "Tenant-1", "audit_schema": "Audit Log"},
        ],
    )
    def test_reorders_old_rows_and_leaves_new_rows(self, tmp_path, names):
        with membership_project(tmp_path / "m", **names) as project:
            replace_key_function(project, "position")
            write(project, "eu", 1)
            replace_key_function(project, "name")
            write(project, "us", 2)
            old, new = [["eu", "1"]] * 3, [["2", "us"]] * 3
            assert row_keys(project) == old + new

            reorder(project)
            assert row_keys(project) == [["1", "eu"]] * 3 + new
            reorder(project)
            assert row_keys(project) == [["1", "eu"]] * 3 + new

            reorder(project, order="position")
            reorder(project, order="position")
            assert row_keys(project) == old + [["us", "2"]] * 3

    def test_only_touches_the_given_table_and_ids(self, tmp_path):
        with membership_project(tmp_path / "m") as project:
            replace_key_function(project, "position")
            for account in (1, 2, 3):
                write(project, "eu", account)
            table = activity_table(project)
            project.execute(
                f"UPDATE {table} SET table_name = 'other' WHERE id = 5;"
                f"UPDATE {table} SET row_key = '[\"eu\"]' WHERE id = 6;"
                f"UPDATE {table} SET row_key = '{{}}' WHERE id = 7"
            )
            reorder(project, min_id=2, max_id=8)

            assert row_keys(project) == [
                ["eu", "1"],
                ["1", "eu"],
                ["1", "eu"],
                ["2", "eu"],
                ["eu", "2"],
                ["eu"],
                {},
                ["3", "eu"],
                ["eu", "3"],
            ]

    def test_changed_key_columns_follow_the_new_key(self, tmp_path):
        # Before 1.3.0 a changed key was one update with the new row_key.
        with membership_project(tmp_path / "m") as project:
            table = activity_table(project)
            project.execute(
                f"INSERT INTO {table} (schema_name, table_name, relid, issued_at, "
                "native_transaction_id, verb, row_key, old_data, changed_data) "
                "VALUES ('public', 'membership', 'membership'::regclass::oid::int, "
                "now(), pg_current_xact_id(), 'update', '[\"eu\", \"2\"]', "
                "jsonb_build_object('zone', 'eu', 'account', 1), "
                "jsonb_build_object('account', 2))"
            )
            reorder(project)
            assert row_keys(project) == [["2", "eu"]]

    def test_one_excluded_key_column_is_still_recognized(self, tmp_path):
        with membership_project(tmp_path / "m", exclude=("zone",)) as project:
            replace_key_function(project, "position")
            write(project, "eu", 1)
            replace_key_function(project, "name")
            write(project, "us", 2)
            reorder(project)
            reorder(project)
            assert row_keys(project) == [["1", "eu"]] * 3 + [["2", "us"]] * 3

    def test_unrecognizable_rows_need_a_bound(self, tmp_path):
        with membership_project(tmp_path / "m", exclude=("zone", "account")) as project:
            replace_key_function(project, "position")
            write(project, "eu", 1)
            replace_key_function(project, "name")
            write(project, "us", 2)
            before = row_keys(project)

            with pytest.raises(DBAPIError, match="(?s)order of 6 .*max_id"):
                reorder(project)
            assert row_keys(project) == before

            reorder(project, max_id=3)
            assert row_keys(project) == [["1", "eu"]] * 3 + [["2", "us"]] * 3
            reorder(project, max_id=3, order="position")
            assert row_keys(project) == before

    def test_unrecognizable_rows_left_in_the_new_order_by_a_rollback(self, tmp_path):
        """Follow the two calls described in the README."""
        with membership_project(tmp_path / "m", exclude=("zone", "account")) as project:
            for account, order in enumerate(("position", "name", "position"), 1):
                replace_key_function(project, order)
                write(project, "eu", account)
            replace_key_function(project, "name")
            write(project, "eu", 4)
            before = row_keys(project)

            reorder(project, max_id=3)
            reorder(project, min_id=7, max_id=9)
            assert row_keys(project) == [
                [str(account), "eu"] for account in (1, 2, 3, 4) for _ in range(3)
            ]
            reorder(project, max_id=3, order="position")
            reorder(project, min_id=7, max_id=9, order="position")
            assert row_keys(project) == before

    def test_unrecognizable_rows_from_before_a_key_column_was_added_again(
        self, tmp_path
    ):
        """Only min_id protects them, because their column positions are gone."""
        with membership_project(tmp_path / "m", exclude=("zone", "account")) as project:

            def add_again(column: str, type_: str) -> None:
                project.execute(
                    "ALTER TABLE membership DROP CONSTRAINT membership_pkey;"
                    f"ALTER TABLE membership DROP {column};"
                    f"ALTER TABLE membership ADD {column} {type_};"
                    "ALTER TABLE membership ADD PRIMARY KEY (zone, account)"
                )

            replace_key_function(project, "position")
            add_again("zone", "text")
            write(project, "eu", 1)
            add_again("account", "integer")
            write(project, "us", 2)
            replace_key_function(project, "name")
            write(project, "ap", 3)
            old, new = [["1", "eu"]] * 3, [["3", "ap"]] * 3
            assert row_keys(project) == [*old, *[["us", "2"]] * 3, *new]

            reorder(project, min_id=4, max_id=6)
            assert row_keys(project) == [*old, *[["2", "us"]] * 3, *new]
            reorder(project, min_id=4, max_id=6, order="position")
            assert row_keys(project) == [*old, *[["us", "2"]] * 3, *new]

            reorder(project, max_id=6)
            assert row_keys(project)[:3] == [["eu", "1"]] * 3

    @pytest.mark.parametrize(
        "options", [{}, {"max_id": 100}, {"with_function_change": True}]
    )
    def test_rows_that_match_neither_order_are_left_alone(
        self, tmp_path, warnings, options
    ):
        """Such as rows from before the primary key was changed to other columns."""
        with membership_project(tmp_path / "m") as project:
            replace_key_function(project, "position")
            write(project, "eu", 1)
            table = activity_table(project)
            project.execute(
                f'UPDATE {table} SET row_key = \'["eu", "100"]\' WHERE id = 1'
            )
            for _ in range(2):
                warnings.clear()
                reorder(project, **options)
                assert row_keys(project) == [["eu", "100"], ["1", "eu"], ["1", "eu"]]
                (warning,) = warnings.records
                assert "of 1 rows of membership unchanged" in warning.getMessage()

            warnings.clear()
            project.execute(f"DELETE FROM {table} WHERE id = 1")
            reorder(project, **options)
            assert not warnings.records

    def test_warns_if_the_column_positions_have_changed(self, tmp_path, warnings):
        with membership_project(tmp_path / "m") as project:
            replace_key_function(project, "position")
            write(project, "eu", 1)
            project.execute(
                "ALTER TABLE membership DROP CONSTRAINT membership_pkey;"
                "ALTER TABLE membership RENAME zone TO old_zone;"
                "ALTER TABLE membership ADD zone text;"
                "ALTER TABLE membership DROP old_zone;"
                "ALTER TABLE membership ADD PRIMARY KEY (zone, account)"
            )
            reorder(project)
            assert row_keys(project) == [["eu", "1"]] * 3
            (warning,) = warnings.records
            assert "of 3 rows" in warning.getMessage()

    def test_missing_table_is_an_error(self, tmp_path):
        with membership_project(tmp_path / "m") as project:
            project.execute("DROP TABLE membership")
            with pytest.raises(DBAPIError, match="does not exist"):
                reorder(project)

    @pytest.mark.parametrize("table", ["membership", "100% it's"])
    def test_offline_sql_of_a_manual_call(self, tmp_path, table):
        with membership_project(tmp_path / "m", table=table) as project:
            replace_key_function(project, "position")
            write(project, "eu", 1)
            path = project.directory / "versions" / "2_manual.py"
            path.write_text(
                "from alembic import op\n"
                "import flask_postgresql_audit.alembic\n"
                "revision, down_revision = '2', '1'\n"
                "def upgrade():\n"
                f"    op.reorder_pga_row_keys({table!r}, schema='public')\n"
            )
            project.apply_offline(command.upgrade, "1:2")
            assert row_keys(project) == [["1", "eu"]] * 3

    def test_names_with_colons_are_not_bind_parameters(self, tmp_path):
        with membership_project(tmp_path / "m") as project:
            project.execute('ALTER TABLE membership RENAME TO "a\\:b"')
            with project.db.engine.begin() as connection:
                operations = Operations(MigrationContext.configure(connection))
                operations.invoke(ReorderRowKeysOp("a:b"))

    def test_invalid_order_is_rejected(self):
        with pytest.raises(ValueError, match="order"):
            ReorderRowKeysOp(
                "membership",
                order="attnum",  # ty: ignore[invalid-argument-type]
            )


class TestGeneratedMigration:
    @pytest.mark.parametrize("audit_schema", [None, "Audit Log"])
    def test_upgrade_and_downgrade_reorder_all_rows(self, tmp_path, audit_schema):
        with membership_project(
            tmp_path / "m", audit_schema=audit_schema, exclude=("zone", "account")
        ) as project:
            replace_key_function(project, "position")
            write(project, "eu", 1)

            source = project.revision("2")
            upgrade, _, downgrade = source.partition("def downgrade")
            for part, order in ((upgrade, "name"), (downgrade, "position")):
                assert part.count("op.reorder_pga_row_keys(") == 1
                assert part.count(f"order={order!r}") == 1
                function = re.search(r"op\.replace_entity\(\w+_get_pk_values\)", part)
                assert function is not None
                assert part.index("op.reorder_pga_row_keys(") < function.start()

            project.upgrade()
            write(project, "us", 2)
            new_order = [["1", "eu"]] * 3 + [["2", "us"]] * 3
            assert row_keys(project) == new_order
            project.check()

            project.downgrade("1")
            old_order = [["eu", "1"]] * 3 + [["us", "2"]] * 3
            assert row_keys(project) == old_order

            project.upgrade()
            assert row_keys(project) == new_order

    def test_comes_last_without_reorder_migration_ops(self, tmp_path):
        """Locking pga_activity before pga_transaction can deadlock with writes."""
        with membership_project(tmp_path / "m") as project:
            replace_key_function(project, "position")
            function = ReplaceOp(entities.get_pk_values(**project.audit.context))
            other = ops.ExecuteSQLOp("SELECT 1")
            upgrade_ops = ops.UpgradeOps([function, other])
            table = project.model.__table__
            with project.db.engine.connect() as connection:
                add_row_key_reordering(
                    connection, upgrade_ops, "public", [("public", table)]
                )
            assert upgrade_ops.ops[0] is other
            assert isinstance(upgrade_ops.ops[1], RowKeyFunctionOp)

    @pytest.mark.parametrize("recorded", [True, False])
    def test_converting_later_survives_a_rollback(self, tmp_path, recorded):
        """Follow "Converting rows later" in the README, including a rollback."""
        exclude = () if recorded else ("zone", "account")
        with membership_project(tmp_path / "m", exclude=exclude) as project:
            replace_key_function(project, "position")
            write(project, "eu", 1)
            versions = project.directory / "versions"
            call = "op.reorder_pga_row_keys('membership', schema='public', {})"
            source = project.revision("2")
            path = next(versions.glob("2_*.py"))
            calls = re.compile(
                r"    op\.reorder_pga_row_keys\(\n.*?\n    \)\n", re.DOTALL
            )
            source, removed = calls.subn("", source)
            assert removed == 2
            path.write_text(source)
            project.upgrade()
            write(project, "us", 2)
            assert row_keys(project) == [["eu", "1"]] * 3 + [["2", "us"]] * 3

            before_function = "    op.replace_entity(public_get_pk_values)"
            upgrade, separator, downgrade = source.partition("def downgrade")
            for order in ("name", "position"):
                options = f"order={order!r}, with_function_change=True"
                if not recorded:
                    options += ", min_id=4"
                part = f"    {call.format(options)}\n{before_function}"
                if order == "name":
                    upgrade = upgrade.replace(before_function, part, 1)
                else:
                    downgrade = downgrade.replace(before_function, part, 1)
            path.write_text(upgrade + separator + downgrade)
            undo = "max_id=3, order='position'"
            (versions / "3_convert.py").write_text(
                "from alembic import op\n"
                "import flask_postgresql_audit.alembic\n"
                "revision, down_revision = '3', '2'\n"
                "def upgrade():\n"
                f"    {call.format('' if recorded else 'max_id=3')}\n"
                "def downgrade():\n"
                f"    {'pass' if recorded else call.format(undo)}\n"
            )
            project.upgrade()
            assert row_keys(project) == [["1", "eu"]] * 3 + [["2", "us"]] * 3

            project.downgrade("1")
            assert row_keys(project) == [["eu", "1"]] * 3 + [["us", "2"]] * 3
            write(project, "ap", 3)
            project.upgrade()
            assert row_keys(project) == [
                *[["1", "eu"]] * 3,
                *[["2", "us"]] * 3,
                *[["3", "ap"]] * 3,
            ]

    def test_offline_sql_can_be_applied(self, tmp_path):
        with membership_project(tmp_path / "m") as project:
            replace_key_function(project, "position")
            write(project, "eu", 1)
            project.revision("2")
            project.apply_offline(command.upgrade, "1:2")
            assert row_keys(project) == [["1", "eu"]] * 3
            project.apply_offline(command.downgrade, "2:1")
            assert row_keys(project) == [["eu", "1"]] * 3

    def test_skips_a_database_that_already_uses_the_new_order(self, tmp_path):
        with membership_project(tmp_path / "m", exclude=("zone", "account")) as project:
            replace_key_function(project, "position")
            project.revision("2")
            replace_key_function(project, "name")
            write(project, "eu", 1)
            project.upgrade()
            assert row_keys(project) == [["1", "eu"]] * 3

    def test_nothing_is_generated_without_composite_keys(self, tmp_path):
        with migration_project(tmp_path / "m") as project:

            class Article(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "article"
                id: Mapped[int] = mapped_column(primary_key=True)

            project.init_audit()
            project.revision("1")
            project.upgrade()
            replace_key_function(project, "position")
            source = project.revision("2")
            assert "op.replace_entity(" in source
            assert "reorder_pga_row_keys" not in source

    def test_nothing_is_generated_for_a_current_database(self, tmp_path):
        with membership_project(tmp_path / "m") as project:
            project.check()

    def test_requires_read_committed(self, tmp_path):
        with membership_project(tmp_path / "m") as project:
            replace_key_function(project, "position")
            engine = project.db.engine.execution_options(
                isolation_level="REPEATABLE READ"
            )
            with engine.connect() as connection:
                operations = Operations(MigrationContext.configure(connection))
                with pytest.raises(DBAPIError, match="READ COMMITTED"):
                    operations.invoke(
                        ReorderRowKeysOp("membership", with_function_change=True)
                    )

    def test_requires_a_transaction(self, tmp_path):
        with membership_project(tmp_path / "m") as project:
            engine = project.db.engine.execution_options(isolation_level="AUTOCOMMIT")
            with engine.connect() as connection:
                operations = Operations(MigrationContext.configure(connection))
                with pytest.raises(DBAPIError, match="transaction block"):
                    operations.invoke(
                        ReorderRowKeysOp("membership", with_function_change=True)
                    )

    def test_concurrent_writes_end_up_in_the_new_order(self, tmp_path):
        """Cover a write in progress before, and one started during the migration."""
        with membership_project(tmp_path / "m") as project:
            replace_key_function(project, "position")
            project.revision("2")
            insert = sa.text("INSERT INTO membership VALUES ('eu', :account, 'x')")
            engine = project.db.engine
            app = project.app

            def wait_for_lock(waiting: int) -> None:
                deadline = time.monotonic() + 20
                query = (
                    "SELECT count(*) FROM pg_locks WHERE NOT granted "
                    "AND relation = 'pga_activity'::regclass"
                )
                while project.scalars(query) != [waiting]:
                    assert time.monotonic() < deadline, "no session waited"
                    time.sleep(0.02)

            errors: list[Exception] = []

            def run(action) -> threading.Thread:
                def target():
                    try:
                        with app.app_context():
                            action()
                    except Exception as exc:  # noqa: BLE001 - reported by the main thread
                        errors.append(exc)

                thread = threading.Thread(target=target)
                thread.start()
                return thread

            with engine.connect() as before, engine.connect() as during:
                # Both sessions have already used the old function.
                before.execute(insert, {"account": 1})
                before.commit()
                during.execute(insert, {"account": 2})
                during.commit()

                before.execute(insert, {"account": 3})
                migration = run(project.upgrade)
                wait_for_lock(1)

                def write_during():
                    during.execute(insert, {"account": 4})
                    during.commit()

                writer = run(write_during)
                wait_for_lock(2)
                before.commit()
                migration.join(20)
                writer.join(20)

            assert not errors
            assert not migration.is_alive() and not writer.is_alive()
            assert sorted(json.dumps(key) for key in row_keys(project)) == [
                f'["{account}", "eu"]' for account in (1, 2, 3, 4)
            ]
