import logging
import threading
from types import SimpleNamespace
from typing import Any, cast

import pytest
import sqlalchemy as sa
from flask import Flask, appcontext_popped, appcontext_pushed, current_app
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event, orm
from sqlalchemy.orm import Mapped, mapped_column

from flask_postgresql_audit import Audit, PostgreSQLAudit, core
from flask_postgresql_audit.core import ImproperlyConfigured
from tests.app import DefaultConfig


class TestAuditOptions:
    def test_unknown_options_raise_type_error(self):
        with pytest.raises(TypeError, match="Unexpected PostgreSQLAudit"):
            PostgreSQLAudit(jsonb_subtract_verbosee=True)
        with pytest.raises(TypeError, match="schema_name= or default_schema="):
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

    @pytest.mark.parametrize("default_schema", [None, "public"])
    def test_init_app_defers_server_version_check_until_first_use(
        self, monkeypatch, default_schema
    ):
        app = Flask("old-pg")
        app.config["SQLALCHEMY_DATABASE_URI"] = (
            "postgresql+psycopg://postgres:postgres@localhost:5432/postgres"
        )
        db = SQLAlchemy()
        audit = PostgreSQLAudit(default_schema=default_schema)

        class Base(db.Model):  # ty: ignore[unsupported-base]
            __abstract__ = True

        class Article(Base, Audit):
            __tablename__ = "old_pg_article"
            id: Mapped[int] = mapped_column(primary_key=True)

        probed = 0

        def fake_probe(app_arg, db_arg, has_override=False):
            nonlocal probed
            probed += 1
            return ("public", "130000")

        monkeypatch.setattr(audit, "_probe_database", fake_probe)
        db.init_app(app)
        audit.init_app(app, db)
        assert app.extensions["postgresql-audit"] is audit
        assert probed == 0

        if default_schema is None:
            with pytest.raises(ImproperlyConfigured, match="PostgreSQL 14 or newer"):
                audit._resolve_default_schema()
        audit.remove_listeners()

    @pytest.mark.parametrize("has_override", [False, True])
    def test_probe_database_warns_when_current_schema_is_none(
        self, monkeypatch, caplog, has_override
    ):
        monkeypatch.setattr(core.logger, "disabled", False)
        app = Flask("probe-no-schema")
        connection = SimpleNamespace(
            scalar=lambda statement, **options: (
                "180000" if "server_version_num" in str(statement) else None
            ),
            detach=lambda: None,
        )

        class ConnectionContext:
            def __enter__(self):
                return connection

            def __exit__(self, *args):
                return False

        db = cast(
            SQLAlchemy,
            SimpleNamespace(engine=SimpleNamespace(connect=ConnectionContext)),
        )
        audit = PostgreSQLAudit()
        with caplog.at_level(logging.WARNING, logger="flask_postgresql_audit.core"):
            schema, version = audit._probe_database(app, db, has_override=has_override)
        assert schema is None
        assert version == "180000"
        if has_override:
            assert "current_schema() returned no schema" not in caplog.text
        else:
            assert "current_schema() returned no schema" in caplog.text

    @pytest.mark.parametrize("has_override", [False, True])
    def test_probe_database_handles_unsupported_schema_warning(
        self, monkeypatch, caplog, has_override
    ):
        monkeypatch.setattr(core.logger, "disabled", False)
        app = Flask("probe-unsupported")
        schema_name = 'bad"schema'
        connection = SimpleNamespace(
            scalar=lambda statement, **options: (
                "180000" if "server_version_num" in str(statement) else schema_name
            ),
            detach=lambda: None,
        )

        class ConnectionContext:
            def __enter__(self):
                return connection

            def __exit__(self, *args):
                return False

        db = cast(
            SQLAlchemy,
            SimpleNamespace(engine=SimpleNamespace(connect=ConnectionContext)),
        )
        audit = PostgreSQLAudit()
        with caplog.at_level(logging.WARNING, logger="flask_postgresql_audit.core"):
            schema, version = audit._probe_database(app, db, has_override=has_override)
        assert schema is None
        assert version == "180000"
        if has_override:
            assert "falling back to public" not in caplog.text
        else:
            assert "current_schema() returned unsupported schema" in caplog.text


class TestTransactionColumnGuard:
    def _audit(self, monkeypatch):
        audit = PostgreSQLAudit()
        audit.Transaction = SimpleNamespace(
            __mapper__=None,
            __table__=SimpleNamespace(schema="public", name="pga_transaction"),
        )
        return audit

    def _session(self, type_name: str | None, version: str = "180000"):
        class Engine:
            @property
            def engine(self):
                return self

        engine = Engine()

        class Result:
            def __init__(self, value):
                self.value = value

            def scalar(self):
                return self.value

        class Connection:
            def __init__(self):
                self.engine = engine
                self.executed = []

            def execute(self, statement, params=None, **options):
                sql = str(statement)
                self.executed.append(sql)
                if "SHOW server_version_num" in sql:
                    return Result(version)
                return Result(type_name)

        class FakeSession:
            def __init__(self):
                self.connection_obj = Connection()

            def get_bind(self, mapper=None, **kw):
                return engine

            def connection(self, bind_arguments=None):
                return self.connection_obj

        return FakeSession()

    def _check(self, audit, session, connection=None) -> bool:
        """Check the table for the first write of a session in a transaction."""
        current = core._SessionTransaction()
        return audit._check_transaction_table(
            connection or session.connection(), current, session=session
        )

    def test_bigint_native_transaction_id_raises_clear_error(self, monkeypatch):
        audit = self._audit(monkeypatch)
        session = self._session("bigint")
        with pytest.raises(ImproperlyConfigured, match="xid8 is required"):
            audit._check_transaction_table(session.connection())

    def test_xid8_is_cached_per_engine(self, monkeypatch):
        audit = self._audit(monkeypatch)
        session = self._session("xid8")
        audit._check_transaction_table(session.connection())
        executes = len(session.connection_obj.executed)
        assert executes == 2

        session.connection_obj.executed.clear()
        original_execute = session.connection_obj.execute

        def execute(statement, params=None, **options):
            sql = str(statement)
            if "SHOW server_version_num" not in sql:
                return original_execute(sa.text("SELECT 'bigint'"), params)
            return original_execute(statement, params)

        session.connection_obj.execute = execute
        audit._check_transaction_table(session.connection())
        assert session.connection_obj.executed == []

    def test_missing_transaction_column_warns_once_and_does_not_cache(
        self, monkeypatch, caplog
    ):
        monkeypatch.setattr(core.logger, "disabled", False)
        audit = self._audit(monkeypatch)
        session = self._session(None)
        with caplog.at_level(logging.WARNING, logger="flask_postgresql_audit.core"):
            for _ in range(2):
                assert not self._check(audit, session)
        assert caplog.text.count("Could not find") == 1
        assert len(audit._verified_engines) == 0
        assert len(audit._warned_missing_engines) == 1

    def test_other_databases_do_not_need_the_table(self, monkeypatch, caplog):
        monkeypatch.setattr(core.logger, "disabled", False)
        audit = self._audit(monkeypatch)
        connection = self._session(None).connection()
        with caplog.at_level(logging.WARNING, logger="flask_postgresql_audit.core"):
            assert not self._check(audit, self._session(None), connection)
        assert caplog.text == ""

    @pytest.mark.parametrize(
        ("type_name", "expected"), [(None, False), ("bigint", False), ("xid8", True)]
    )
    def test_only_uses_a_current_table_while_alembic_is_running(
        self, monkeypatch, caplog, type_name, expected
    ):
        monkeypatch.setattr(core, "_is_alembic_context_active", lambda: True)
        monkeypatch.setattr(core.logger, "disabled", False)
        audit = self._audit(monkeypatch)
        session = self._session(type_name, version="130000")
        with caplog.at_level(logging.WARNING, logger="flask_postgresql_audit.core"):
            assert audit._check_transaction_table(session.connection()) is expected
        assert caplog.text == ""
        assert len(audit._verified_engines) == 0

    def test_ignores_an_earlier_result_while_alembic_is_running(self, monkeypatch):
        audit = self._audit(monkeypatch)
        session = self._session(None)
        audit._verified_engines.add(session.connection().engine)
        assert audit._check_transaction_table(session.connection()) is True
        monkeypatch.setattr(core, "_is_alembic_context_active", lambda: True)
        assert audit._check_transaction_table(session.connection()) is False

    def test_alembic_context_detection_uses_active_proxy(self):
        from alembic.config import Config
        from alembic.runtime.environment import EnvironmentContext

        assert core._is_alembic_context_active() is False
        environment = EnvironmentContext(Config(), cast(Any, None))
        with environment:
            assert core._is_alembic_context_active() is True
        assert core._is_alembic_context_active() is False

    @pytest.mark.usefixtures("test_client")
    def test_real_database_reports_bigint_type(self):
        from tests.app import audit, db

        prefix = audit.context["schema_prefix"]
        with db.engine.connect() as connection:
            transaction = connection.begin()
            try:
                connection.execute(
                    sa.text(
                        f"ALTER TABLE {prefix}pga_transaction ALTER COLUMN "
                        "native_transaction_id TYPE bigint USING "
                        "native_transaction_id::text::bigint"
                    )
                )
                audit._verified_engines.clear()
                with (
                    orm.Session(bind=connection) as session,
                    pytest.raises(ImproperlyConfigured, match="xid8 is required"),
                ):
                    audit._check_transaction_table(session.connection())
            finally:
                transaction.rollback()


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

    def test_is_enabled_for_empty_scoped_session_does_not_create_one(self):
        audit = PostgreSQLAudit()
        scoped = orm.scoped_session(orm.sessionmaker())
        assert audit.is_enabled_for(scoped) is True
        assert not scoped.registry.has()


def test_database_check_on_an_engine_that_streams_results(caplog):
    """A server-side cursor cannot execute SHOW, and needs a transaction."""
    app = Flask("streaming")
    app.config["SQLALCHEMY_DATABASE_URI"] = DefaultConfig.SQLALCHEMY_DATABASE_URI
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "execution_options": {"stream_results": True},
        "isolation_level": "AUTOCOMMIT",
    }
    db = SQLAlchemy(app)
    schema, version = PostgreSQLAudit()._probe_database(app, db)
    assert schema == "public"
    assert int(version) >= 140000
    assert caplog.messages == []


class TestSessionsWithOwnScope:
    """The end of an application context removes the current session of its database."""

    @pytest.fixture
    def app(self):
        app = Flask("own-scope")
        app.config["SQLALCHEMY_DATABASE_URI"] = DefaultConfig.SQLALCHEMY_DATABASE_URI
        return app

    @pytest.fixture
    def db(self, app):
        db = SQLAlchemy(app, session_options={"scopefunc": threading.get_ident})
        yield db
        db.session.remove()
        with app.app_context():
            db.engine.dispose()

    @pytest.fixture
    def pending(self, db):
        class Item(db.Model):
            __tablename__ = "own_scope_item"
            id: Mapped[int] = mapped_column(primary_key=True)

        item = Item(id=1)
        db.session.add(item)
        return item

    def test_first_use_keeps_pending_objects(self, app, db, pending):
        audit = PostgreSQLAudit()
        audit.init_app(app, db)
        try:
            with app.app_context():
                audit._resolve_default_schema()
                assert pending in db.session
        finally:
            audit.remove_listeners()

    def test_verify_keeps_pending_objects(self, app, db, pending):
        audit = PostgreSQLAudit(default_schema="public")
        audit.init_app(app, db)
        try:
            with Flask("other").app_context():
                audit.verify(db=db)
                assert pending in db.session
        finally:
            audit.remove_listeners()

    def test_connects_in_the_context_of_the_application(self, app, db):
        apps = []

        def on_connect(*_) -> None:
            apps.append(current_app.name)

        with app.app_context():
            event.listen(db.engine, "do_connect", on_connect)
        with Flask("other").app_context():
            assert PostgreSQLAudit()._probe_database(app, db)[0] == "public"
            assert current_app.name == "other"
        assert apps == ["own-scope"]

    def test_signals_of_the_context_are_balanced(self, app, db):
        """A receiver may release something that it acquired in the other signal."""
        received = []

        def on_push(sender, **_) -> None:
            received.append(("push", current_app.name))

        def on_pop(sender, **_) -> None:
            received.append(("pop", current_app.name))

        with (
            appcontext_pushed.connected_to(on_push, app),
            appcontext_popped.connected_to(on_pop, app),
        ):
            PostgreSQLAudit()._probe_database(app, db)
        assert received == [("push", "own-scope"), ("pop", "own-scope")]
