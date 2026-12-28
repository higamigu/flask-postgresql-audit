"""Tests for audit.verify() healthcheck and `flask audit check` CLI (#59)."""

from __future__ import annotations

import json
from typing import Any, ClassVar

import pytest
import sqlalchemy as sa
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.orm import Mapped, Session, mapped_column

from flask_postgresql_audit import (
    Audit,
    PostgreSQLAudit,
    VerificationIssue,
    VerificationReport,
)
from flask_postgresql_audit.core import ImproperlyConfigured
from tests.app import audit
from tests.migration_project import migration_project


class TestAuditVerify:
    @pytest.mark.parametrize("isolation_level", ["READ COMMITTED", "AUTOCOMMIT"])
    def test_accepts_colons_that_older_migrations_escaped(
        self, tmp_path, isolation_level
    ):
        local_audit = PostgreSQLAudit(schema_name=audit.schema_name)
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "verify_colon"
                __audit_args__: ClassVar[dict[str, Any]] = {"exclude": ["a:b"]}
                id: Mapped[int] = mapped_column(primary_key=True)
                secret: Mapped[str | None] = mapped_column("a:b")

            project.init_audit()
            project.revision("1")
            project.upgrade()
            prefix = f"{audit.schema_name}." if audit.schema_name else ""
            engine = project.db.engine.execution_options(
                isolation_level=isolation_level
            )

            def replace_insert_trigger(argument):
                with project.db.engine.begin() as conn:
                    definition = conn.scalar(
                        sa.text(
                            "SELECT pg_get_triggerdef(oid) FROM pg_trigger "
                            "WHERE tgname = 'audit_trigger_insert' "
                            "AND tgrelid = 'verify_colon'::regclass"
                        )
                    )
                    start, _, _ = definition.partition("EXECUTE FUNCTION")
                    conn.exec_driver_sql(
                        "DROP TRIGGER audit_trigger_insert ON verify_colon"
                    )
                    conn.exec_driver_sql(
                        f"{start}EXECUTE FUNCTION {prefix}create_activity('{argument}')"
                    )

            assert local_audit.verify(engine).ok
            replace_insert_trigger(r"{a\:b}")
            with engine.connect() as conn:
                assert local_audit.verify(conn).ok
            replace_insert_trigger(r"{a\:c}")
            assert [issue.code for issue in local_audit.verify(engine).issues] == [
                "stale_trigger"
            ]

    def test_healthy_installation_passes_verify(self, tmp_path):
        local_audit = PostgreSQLAudit(schema_name=audit.schema_name)
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "verify_item"
                __audit_args__: ClassVar[dict[str, Any]] = {"exclude": ["secret"]}
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]
                secret: Mapped[str | None]

            class NoTruncateItem(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "verify_notrunc"
                __audit_args__: ClassVar[dict[str, Any]] = {"truncate": False}
                id: Mapped[int] = mapped_column(primary_key=True)

            project.init_audit()
            project.revision("1")
            project.upgrade()

            with project.db.engine.connect() as conn:
                report = local_audit.verify(conn)
            assert isinstance(report, VerificationReport)
            assert report.ok is True
            assert bool(report) is True
            assert report.issues == ()
            assert report.schema_name == (audit.schema_name or "public")
            report.raise_for_issues()

            # Also accepts Engine, Session, scoped_session (db.session), and no-arg,
            # and does not invoke metadata_getter (pure read).
            assert local_audit.verify(project.db.engine).ok
            local_audit.get_metadata = lambda: (_ for _ in ()).throw(
                AssertionError("metadata_getter called during verify()")
            )
            with Session(project.db.engine) as s:
                assert local_audit.verify(s).ok
            assert local_audit.verify(project.db.session).ok
            assert local_audit.verify().ok

    def test_detects_missing_tables_and_columns_and_wrong_xid8_type(self, tmp_path):
        local_audit = PostgreSQLAudit(schema_name=audit.schema_name)
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "verify_missing_tbl"
                id: Mapped[int] = mapped_column(primary_key=True)

            project.init_audit()
            # Before any migration: tables, functions, and triggers are all missing
            report = local_audit.verify(project.db.engine)
            assert not report.ok
            codes = {(i.code, i.target) for i in report.issues}
            schema = audit.schema_name or "public"
            assert ("missing_table", f"{schema}.pga_transaction") in codes
            assert ("missing_table", f"{schema}.pga_activity") in codes
            assert any(i.code == "missing_function" for i in report.issues)
            assert any(i.code == "missing_trigger" for i in report.issues)
            with pytest.raises(ImproperlyConfigured, match="verification failed"):
                report.raise_for_issues()

            # Now migrate, then drop extra_data column and check detection
            project.revision("1")
            project.upgrade()
            prefix = local_audit.context["schema_prefix"]
            project.execute(
                f"ALTER TABLE {prefix}pga_transaction DROP COLUMN extra_data"
            )
            col_report = local_audit.verify(project.db.engine)
            assert not col_report.ok
            assert any(
                i.code == "missing_column" and "extra_data" in i.target
                for i in col_report.issues
            )

            # Change native_transaction_id to bigint (legacy pre-1.3.0 state)
            project.execute(
                f"ALTER TABLE {prefix}pga_transaction "
                "ALTER COLUMN native_transaction_id TYPE bigint "
                "USING native_transaction_id::text::bigint"
            )
            type_report = local_audit.verify(project.db.engine)
            assert any(
                i.code == "wrong_column_type" and "native_transaction_id" in i.target
                for i in type_report.issues
            )

    def test_detects_missing_function_disabled_trigger_and_stale_config(self, tmp_path):
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            disable_roles=["audit_admin"],
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "verify_triggers"
                __audit_args__: ClassVar[dict[str, Any]] = {"exclude": ["secret"]}
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]
                secret: Mapped[str | None]

            project.init_audit()
            project.revision("1")
            project.upgrade()
            assert local_audit.verify(project.db.engine).ok

            # 1. Disable one trigger, and set another to REPLICA-only (tgenabled='R')
            project.execute(
                "ALTER TABLE verify_triggers DISABLE TRIGGER audit_trigger_update"
            )
            project.execute(
                "ALTER TABLE verify_triggers ENABLE REPLICA TRIGGER audit_trigger_insert"
            )
            rep = local_audit.verify(project.db.engine)
            assert not rep.ok
            assert any(
                i.code == "disabled_trigger"
                and i.target == "public.verify_triggers.audit_trigger_update"
                and "'D'" in i.message
                for i in rep.issues
            )
            assert any(
                i.code == "disabled_trigger"
                and i.target == "public.verify_triggers.audit_trigger_insert"
                and "'R'" in i.message
                for i in rep.issues
            )
            project.execute(
                "ALTER TABLE verify_triggers ENABLE TRIGGER audit_trigger_update"
            )
            project.execute(
                "ALTER TABLE verify_triggers ENABLE ALWAYS TRIGGER audit_trigger_insert"
            )
            assert local_audit.verify(project.db.engine).ok

            # 1b. Tampered WHEN clause (e.g. WHEN (false)) is caught when disable_roles=None
            prefix = local_audit.context["schema_prefix"]
            project.execute("DROP TRIGGER audit_trigger_delete ON verify_triggers")
            project.execute(
                f"CREATE TRIGGER audit_trigger_delete AFTER DELETE ON verify_triggers "
                "REFERENCING OLD TABLE AS old_table FOR EACH STATEMENT "
                f"WHEN (false) EXECUTE FUNCTION {prefix}create_activity('{{secret}}')"
            )
            orig_roles = local_audit.disable_roles
            local_audit.disable_roles = None
            rep_when = local_audit.verify(project.db.engine)
            assert any(
                i.code == "stale_trigger"
                and i.target == "public.verify_triggers.audit_trigger_delete"
                for i in rep_when.issues
            )
            local_audit.disable_roles = orig_roles
            project.execute("DROP TRIGGER audit_trigger_delete ON verify_triggers")
            project.execute(
                f"CREATE TRIGGER audit_trigger_delete AFTER DELETE ON verify_triggers "
                "REFERENCING OLD TABLE AS old_table FOR EACH STATEMENT "
                f"WHEN ({prefix}get_setting('flask_pga.enable_audit', 'true')::bool "
                "OR NOT (current_user = ANY (ARRAY['audit_admin']::name[]))) "
                f"EXECUTE FUNCTION {prefix}create_activity('{{secret}}')"
            )
            assert local_audit.verify(project.db.engine).ok

            # 2. Stale exclude list (model config changed without migration)
            Item.__audit_args__ = {"exclude": ["secret", "name"]}
            rep = local_audit.verify(project.db.engine)
            assert not rep.ok
            stale_targets = {i.target for i in rep.issues if i.code == "stale_trigger"}
            assert stale_targets == {
                "public.verify_triggers.audit_trigger_insert",
                "public.verify_triggers.audit_trigger_update",
                "public.verify_triggers.audit_trigger_delete",
            }
            Item.__audit_args__ = {"exclude": ["secret"]}

            # 3. Stale truncate=False (trigger still installed in DB)
            Item.__audit_args__ = {"exclude": ["secret"], "truncate": False}
            rep = local_audit.verify(project.db.engine)
            assert any(
                i.code == "stale_trigger"
                and i.target == "public.verify_triggers.audit_trigger_truncate"
                for i in rep.issues
            )
            Item.__audit_args__ = {"exclude": ["secret"]}

            # 4. Stale disable_roles (audit instance changed without migration)
            local_audit.disable_roles = ("other_role",)
            rep = local_audit.verify(project.db.engine)
            assert len([i for i in rep.issues if i.code == "stale_trigger"]) == 4
            local_audit.disable_roles = ("audit_admin",)
            assert local_audit.verify(project.db.engine).ok

            # 5. Missing audit function & missing core mapped column (e.g. changed_data)
            project.execute(f"DROP FUNCTION {prefix}jsonb_diff(jsonb, jsonb)")
            project.execute(
                f"ALTER TABLE {prefix}pga_activity DROP COLUMN changed_data"
            )
            rep = local_audit.verify(project.db.engine)
            assert any(
                i.code == "missing_function" and "jsonb_diff" in i.target
                for i in rep.issues
            )
            assert any(
                i.code == "missing_column" and "changed_data" in i.target
                for i in rep.issues
            )

    def test_disable_roles_with_bracket_and_long_name_and_cli_clash_warning(
        self, tmp_path, monkeypatch, caplog
    ):
        from flask_postgresql_audit import core

        monkeypatch.setattr(core.logger, "disabled", False)
        long_role = "r" * 70
        bracket_role = "team]ops"
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            disable_roles=[bracket_role, long_role],
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "verify_special_roles"
                id: Mapped[int] = mapped_column(primary_key=True)

            # Pre-register a conflicting 'audit' CLI command before init_app
            @project.app.cli.command("audit")
            def custom_audit():
                pass

            with caplog.at_level("WARNING", logger="flask_postgresql_audit.core"):
                project.init_audit()
            assert any(
                "already defines a CLI command named 'audit'" in rec.message
                for rec in caplog.records
            )

            project.revision("1")
            project.upgrade()
            assert local_audit.verify(project.db.engine).ok

    def test_verify_db_kwarg_works_from_another_apps_context(self, tmp_path):
        local_audit = PostgreSQLAudit(schema_name=audit.schema_name)
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "verify_multidb"
                id: Mapped[int] = mapped_column(primary_key=True)

            project.init_audit()
            project.revision("1")
            project.upgrade()

            other_app = Flask("other-ctx-app")
            with other_app.app_context():
                assert local_audit.verify(db=project.db).ok

    def test_shared_db_two_apps_verifies_active_app_database(self, tmp_path):
        """When two Flask apps share one SQLAlchemy db and one PostgreSQLAudit
        pointing at different databases, verify() and `flask audit check` must
        inspect the active app's database rather than whichever app ran init_app last."""
        import uuid

        local_audit = PostgreSQLAudit(schema_name=audit.schema_name)
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "verify_twoapps_item"
                id: Mapped[int] = mapped_column(primary_key=True)

            project.init_audit()
            project.revision("1")
            project.upgrade()

            # Create a second, empty database on the same PostgreSQL server
            migrated_uri = project.app.config["SQLALCHEMY_DATABASE_URI"]
            empty_db_name = f"pga_verify_empty_{uuid.uuid4().hex[:10]}"
            admin_url = sa.engine.make_url(migrated_uri).set(database="postgres")
            empty_url = sa.engine.make_url(migrated_uri).set(database=empty_db_name)
            admin_engine = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
            with admin_engine.connect() as conn:
                conn.execute(sa.text(f'CREATE DATABASE "{empty_db_name}"'))

            empty_app = Flask("verify-empty-app")
            empty_app.config["SQLALCHEMY_DATABASE_URI"] = empty_url.render_as_string(
                hide_password=False
            )
            try:
                # Register the empty app SECOND so state.app points to empty_app
                project.db.init_app(empty_app)
                local_audit.init_app(empty_app, project.db)

                # Inside migrated app's context, verify() checks migrated DB (ok)
                with project.app.app_context():
                    assert local_audit.verify().ok
                # Inside empty app's context, verify() checks empty DB (fails)
                with empty_app.app_context():
                    assert not local_audit.verify().ok

                # Run CLI on BOTH apps without an outer app context
                # (popping migration_project's context via a fresh context-free runner)
                res_migrated = project.app.test_cli_runner().invoke(
                    args=["audit", "check"]
                )
                assert res_migrated.exit_code == 0

                # Test empty_app CLI from a thread with NO active Flask app context
                import concurrent.futures

                def invoke_cli(target_app: Flask):
                    return target_app.test_cli_runner().invoke(args=["audit", "check"])

                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                    r_mig = ex.submit(invoke_cli, project.app).result()
                    r_emp = ex.submit(invoke_cli, empty_app).result()
                assert r_mig.exit_code == 0
                assert r_emp.exit_code == 1
            finally:
                with empty_app.app_context():
                    project.db.engine.dispose()
                with admin_engine.connect() as conn:
                    conn.execute(
                        sa.text(
                            f'DROP DATABASE IF EXISTS "{empty_db_name}" WITH (FORCE)'
                        )
                    )
                admin_engine.dispose()

    def test_detects_orphaned_triggers_and_respects_check_orphans_flag(self, tmp_path):
        local_audit = PostgreSQLAudit(schema_name=audit.schema_name)
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "verify_keep"
                id: Mapped[int] = mapped_column(primary_key=True)

            class FormerAudited(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "verify_orphan"
                id: Mapped[int] = mapped_column(primary_key=True)

            project.init_audit()
            project.revision("1")
            project.upgrade()

            # Simulate removing Audit from FormerAudited without migrating
            app2 = Flask("verify-orphan-app")
            app2.config["SQLALCHEMY_DATABASE_URI"] = project.app.config[
                "SQLALCHEMY_DATABASE_URI"
            ]
            db2 = SQLAlchemy(app2)

            class Item2(db2.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "verify_keep"
                id: Mapped[int] = mapped_column(primary_key=True)

            class FormerAudited2(db2.Model):  # ty: ignore[unsupported-base]
                __tablename__ = "verify_orphan"
                id: Mapped[int] = mapped_column(primary_key=True)

            audit2 = PostgreSQLAudit(schema_name=audit.schema_name)
            try:
                audit2.init_app(app2, db2)
                with app2.app_context():
                    with_orphans = audit2.verify(db2.engine, check_orphans=True)
                    assert not with_orphans.ok
                    orphan_targets = {
                        i.target
                        for i in with_orphans.issues
                        if i.code == "orphan_trigger"
                    }
                    assert orphan_targets == {
                        "public.verify_orphan.audit_trigger_insert",
                        "public.verify_orphan.audit_trigger_update",
                        "public.verify_orphan.audit_trigger_delete",
                        "public.verify_orphan.audit_trigger_truncate",
                    }

                    without_orphans = audit2.verify(db2.engine, check_orphans=False)
                    assert without_orphans.ok
            finally:
                audit2.remove_listeners()
                with app2.app_context():
                    db2.engine.dispose()

    def test_flask_cli_audit_check_command(self, tmp_path):
        local_audit = PostgreSQLAudit(schema_name=audit.schema_name)
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "verify_cli_item"
                id: Mapped[int] = mapped_column(primary_key=True)

            project.init_audit()
            runner = project.app.test_cli_runner()

            # Unmigrated DB -> exit code 1 + JSON output option
            res_fail = runner.invoke(args=["audit", "check"])
            assert res_fail.exit_code == 1
            assert "missing_table" in res_fail.output

            res_json = runner.invoke(args=["audit", "check", "--json"])
            assert res_json.exit_code == 1
            payload = json.loads(res_json.output)
            assert payload["ok"] is False
            assert len(payload["issues"]) > 0

            # Migrated DB -> exit code 0
            project.revision("1")
            project.upgrade()
            res_ok = runner.invoke(args=["audit", "check"])
            assert res_ok.exit_code == 0
            assert "passed" in res_ok.output.lower()

            res_ok_json = runner.invoke(args=["audit", "check", "--json"])
            assert res_ok_json.exit_code == 0
            payload_ok = json.loads(res_ok_json.output)
            assert payload_ok == {
                "ok": True,
                "schema_name": audit.schema_name or "public",
                "issues": [],
            }

            # Disabled trigger -> fails with exit code 1
            project.execute(
                "ALTER TABLE verify_cli_item DISABLE TRIGGER audit_trigger_delete"
            )
            res_disabled = runner.invoke(args=["audit", "check"])
            assert res_disabled.exit_code == 1
            assert "disabled_trigger" in res_disabled.output
            assert isinstance(
                VerificationIssue("trigger", "disabled_trigger", "x", "y"),
                VerificationIssue,
            )

    def test_two_audits_in_separate_schemas_do_not_flag_each_other_as_orphans(
        self, tmp_path
    ):
        audit_a = PostgreSQLAudit(schema_name="audit_a")
        with migration_project(tmp_path / "m_a", audit_a) as project_a:
            project_a.execute("CREATE SCHEMA audit_a")
            project_a.execute("CREATE SCHEMA audit_b")

            class ModelA(project_a.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "verify_sep_a"
                id: Mapped[int] = mapped_column(primary_key=True)

            project_a.init_audit()
            project_a.revision("1")
            project_a.upgrade()

            app_b = Flask("verify-sep-b")
            app_b.config["SQLALCHEMY_DATABASE_URI"] = project_a.app.config[
                "SQLALCHEMY_DATABASE_URI"
            ]
            db_b = SQLAlchemy(app_b)

            class ModelB(db_b.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "verify_sep_b"
                id: Mapped[int] = mapped_column(primary_key=True)

            audit_b = PostgreSQLAudit(schema_name="audit_b")
            try:
                audit_b.init_app(app_b, db_b)
                with app_b.app_context():
                    # Create ModelB table + audit_b objects in the same physical DB
                    db_b.create_all()
                    with db_b.engine.begin() as conn:
                        for ent in audit_b.pg_audit_entities:
                            conn.execute(ent.to_sql_statement_create())

                    assert audit_b.verify(db_b.engine, check_orphans=True).ok
                assert audit_a.verify(project_a.db.engine, check_orphans=True).ok
            finally:
                audit_b.remove_listeners()
                with app_b.app_context():
                    db_b.engine.dispose()
