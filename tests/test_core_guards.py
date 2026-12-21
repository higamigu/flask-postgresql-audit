from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import orm
from sqlalchemy.orm import Mapped, mapped_column

from flask_postgresql_audit import Audit, PostgreSQLAudit, core
from flask_postgresql_audit.core import ImproperlyConfigured


class TestAuditOptions:
    def test_unknown_options_raise_type_error(self):
        with pytest.raises(TypeError, match="Unexpected PostgreSQLAudit"):
            PostgreSQLAudit(jsonb_subtract_verbosee=True)
        with pytest.raises(TypeError, match="schema"):
            PostgreSQLAudit(schema="audit")

    def test_known_option_is_accepted(self):
        audit = PostgreSQLAudit(jsonb_subtract_verbose=True)
        assert audit.options == {"jsonb_subtract_verbose": True}
        assert audit.context["jsonb_subtract_join_type"] == "FULL"


class TestPostgreSQLVersionGuard:
    @pytest.mark.parametrize("version", ["140000", "150002", "180000"])
    def test_supported_versions_pass(self, version):
        audit = PostgreSQLAudit()
        audit._validate_server_version(version)

    @pytest.mark.parametrize("version", ["130000", "120009"])
    def test_old_versions_raise_improperly_configured(self, version):
        audit = PostgreSQLAudit()
        with pytest.raises(ImproperlyConfigured, match="PostgreSQL 14 or newer"):
            audit._validate_server_version(version)

    def test_init_app_rejects_old_server_version(self, monkeypatch):
        app = Flask("old-pg")
        app.config["SQLALCHEMY_DATABASE_URI"] = (
            "postgresql+psycopg://postgres:postgres@localhost:5432/postgres"
        )
        db = SQLAlchemy()
        audit = PostgreSQLAudit(schema_name="public")

        class Base(db.Model):  # ty: ignore[unsupported-base]
            __abstract__ = True

        class Article(Base, Audit):
            __tablename__ = "old_pg_article"
            id: Mapped[int] = mapped_column(primary_key=True)

        monkeypatch.setattr(
            audit, "_probe_database", lambda app, db: ("public", "130000")
        )
        db.init_app(app)
        with pytest.raises(ImproperlyConfigured, match="PostgreSQL 14 or newer"):
            audit.init_app(app, db)
        assert "postgresql-audit" not in app.extensions


class TestTransactionColumnGuard:
    def _audit(self, monkeypatch):
        audit = PostgreSQLAudit()
        audit.Transaction = SimpleNamespace(__table__=object())
        monkeypatch.setattr(audit, "_resolve_table_schema", lambda table: "public")
        return audit

    def _session(self, type_name: str, version: str = "180000"):
        class Engine:
            pass

        engine = Engine()

        class Result:
            def __init__(self, value):
                self.value = value

            def scalar(self):
                return self.value

        class Connection:
            def __init__(self):
                self.executed = []

            def execute(self, statement, params=None):
                sql = str(statement)
                self.executed.append(sql)
                if "SHOW server_version_num" in sql:
                    return Result(version)
                return Result(type_name)

        class FakeSession:
            def __init__(self):
                self.connection_obj = Connection()

            def get_bind(self):
                return engine

            def connection(self):
                return self.connection_obj

        return FakeSession()

    def test_bigint_native_transaction_id_raises_clear_error(self, monkeypatch):
        audit = self._audit(monkeypatch)
        session = self._session("bigint")
        with pytest.raises(ImproperlyConfigured, match="xid8 is required"):
            audit._check_transaction_column_type(session)

    def test_xid8_is_cached_per_engine(self, monkeypatch):
        audit = self._audit(monkeypatch)
        session = self._session("xid8")
        audit._check_transaction_column_type(session)
        executes = len(session.connection_obj.executed)
        assert executes == 2

        session.connection_obj.executed.clear()
        original_execute = session.connection_obj.execute

        def execute(statement, params=None):
            sql = str(statement)
            if "SHOW server_version_num" not in sql:
                return original_execute(
                    sa.text("SELECT 'bigint'"), params
                )
            return original_execute(statement, params)

        session.connection_obj.execute = execute
        audit._check_transaction_column_type(session)
        assert session.connection_obj.executed == []

    def test_skipped_while_alembic_context_active(self, monkeypatch):
        monkeypatch.setattr(core, "_is_alembic_context_active", lambda: True)
        audit = self._audit(monkeypatch)
        audit._check_transaction_column_type(
            SimpleNamespace()
        )


class TestPerSessionEnabledCheck:
    @pytest.mark.usefixtures("test_client")
    def test_is_enabled_for_reflects_session_disable(self):
        from tests.app import audit, db

        with orm.Session(db.engine) as session1, orm.Session(db.engine) as session2:
            assert audit.is_enabled_for(session1) is True
            assert audit.is_enabled_for(session2) is True
            with audit.disable(session1):
                assert audit.is_enabled_for(session1) is False
                assert audit.is_enabled_for(session2) is True
                assert audit.pg_audit_enabled is False
            assert audit.is_enabled_for(session1) is True
            assert audit.is_enabled_for(session2) is True

    @pytest.mark.usefixtures("test_client")
    def test_is_enabled_for_respects_global_flag_and_scoped_session(self):
        from tests.app import audit, db

        assert audit.is_enabled_for(db.session) is True
        audit.pg_audit_enabled = False
        try:
            assert audit.is_enabled_for(db.session) is False
        finally:
            audit.pg_audit_enabled = True
