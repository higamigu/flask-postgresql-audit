import logging
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar, cast
from urllib.parse import quote

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.operations import ops
from alembic_utils.replaceable_entity import registry as alembic_registry
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Mapped, Session, mapped_column

from flask_postgresql_audit import Audit, PostgreSQLAudit, core
from flask_postgresql_audit.alembic import setup as alembic_setup
from flask_postgresql_audit.core import ImproperlyConfigured
from tests.migration_project import migration_project


@pytest.fixture(autouse=True)
def join_transaction_mode():
    yield


def _database_url(name: str) -> str:
    env = os.environ.get
    user = quote(env("POSTGRES_USER", "postgres"), safe="")
    password = quote(env("POSTGRES_PASSWORD", "postgres"), safe="")
    port = env("POSTGRES_PORT", "5432")
    driver = env("POSTGRES_DRIVER", "psycopg")
    return f"postgresql+{driver}://{user}:{password}@localhost:{port}/{name}"


def _create_temp_db(name: str):
    maintenance_db = os.environ.get("POSTGRES_DB", "postgres")
    admin_engine = sa.create_engine(
        _database_url(maintenance_db), isolation_level="AUTOCOMMIT"
    )
    with admin_engine.connect() as conn:
        conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        conn.execute(sa.text(f'CREATE DATABASE "{name}"'))
    return admin_engine


def _drop_temp_db(admin_engine: sa.Engine, name: str) -> None:
    try:
        with admin_engine.connect() as conn:
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
        admin_engine.dispose()


class TestMetadataSchemaSupport:
    """#146: Audit functions follow MetaData.schema when schema_name is unset."""

    def test_metadata_schema_aligns_tables_functions_and_migrations(
        self, tmp_path: Path
    ):
        db_name = f"pga_meta_schema_{os.getpid()}"
        admin = _create_temp_db(db_name)
        original_entities = alembic_registry._entities.copy()
        try:
            app = Flask("meta-schema")
            app.config["SQLALCHEMY_DATABASE_URI"] = _database_url(db_name)
            db = SQLAlchemy(metadata=sa.MetaData(schema="tenant"))
            audit = PostgreSQLAudit(actor_id_getter=lambda: "tenant-actor")

            class TenantItem(db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "tenant_item"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            db.init_app(app)
            audit.init_app(app, db)

            assert audit.Activity.__table__.fullname == "tenant.pga_activity"
            assert audit.Transaction.__table__.fullname == "tenant.pga_transaction"
            assert audit.context["schema_name"] == "tenant"

            mig_dir = tmp_path / "migrations"
            (mig_dir / "versions").mkdir(parents=True)
            (mig_dir / "script.py.mako").write_text(
                (Path(__file__).parent / "migrations" / "script.py.mako").read_text()
            )
            (mig_dir / "env.py").write_text(
                "from alembic import context\n"
                "from flask_postgresql_audit.alembic import reorder_migration_ops\n"
                "cfg = context.config\n"
                "app = cfg.attributes['app']\n"
                "db = cfg.attributes['db']\n"
                "with app.app_context(), db.engine.connect() as conn:\n"
                "    context.configure(\n"
                "        connection=conn,\n"
                "        target_metadata=db.metadata,\n"
                "        include_schemas=True,\n"
                "        process_revision_directives=reorder_migration_ops,\n"
                "    )\n"
                "    with context.begin_transaction():\n"
                "        context.run_migrations()\n"
            )

            cfg = Config()
            cfg.set_main_option("script_location", str(mig_dir))
            cfg.attributes["app"] = app
            cfg.attributes["db"] = db

            command.revision(cfg, message="init", autogenerate=True)
            command.upgrade(cfg, "head")
            command.check(cfg)

            with app.app_context():
                with Session(db.engine) as session:
                    item = TenantItem(id=1, name="alpha")
                    session.add(item)
                    session.commit()

                with Session(db.engine) as session:
                    item = session.get(TenantItem, 1)
                    assert item is not None
                    rows = session.execute(audit.fetch_activity(item)).all()
                    assert len(rows) == 1
                    assert rows[0].schema_name == "tenant"
                    assert rows[0].transaction_actor == "tenant-actor"
                    assert rows[0].transaction_id is not None

            with app.app_context():
                db.engine.dispose()
        finally:
            audit.remove_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            _drop_temp_db(admin, db_name)

    def test_metadata_schema_with_unsupported_characters_raises(self):
        app = Flask("bad-meta-schema")
        app.config["SQLALCHEMY_DATABASE_URI"] = (
            "postgresql+psycopg://postgres:postgres@localhost:5432/postgres"
        )
        db = SQLAlchemy(metadata=sa.MetaData(schema='bad"tenant'))
        audit = PostgreSQLAudit()
        db.init_app(app)
        with pytest.raises(ValueError, match="double quotes or backslashes"):
            audit.init_app(app, db)


class TestDefaultSchemaMismatch:
    """#140: Fail fast when explicit default_schema != current_schema() on new DB."""

    def test_new_db_mismatched_default_schema_fails_fast(self, tmp_path: Path):
        from tests.app import app as global_app

        audit = PostgreSQLAudit(default_schema="public")
        with (
            global_app.app_context(),
            migration_project(tmp_path / "migrations", audit) as project,
        ):
            project.execute("CREATE SCHEMA app")
            project.set_search_path("app, public")

            class Article(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "mismatch_article"
                id: Mapped[int] = mapped_column(primary_key=True)

            project.init_audit()
            with pytest.raises(ImproperlyConfigured, match="default_schema"):
                project.revision("1")


class TestLazySchemaAndVersionResolution:
    """#89: Defer DB probing at init_app() and re-resolve lazily on first use."""

    def test_init_app_does_not_connect_and_resolves_lazily_later(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        db_name = f"pga_lazy_schema_{os.getpid()}"
        admin = _create_temp_db(db_name)
        original_entities = alembic_registry._entities.copy()
        try:
            # Configure custom search_path on the database
            tmp_engine = sa.create_engine(_database_url(db_name))
            with tmp_engine.begin() as conn:
                conn.execute(sa.text("CREATE SCHEMA custom_default"))
            tmp_engine.dispose()

            app = Flask("lazy-init")
            # Unreachable port initially — init_app() must not connect or stall!
            app.config["SQLALCHEMY_DATABASE_URI"] = _database_url(db_name)
            app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
                "connect_args": {"options": "-c search_path=custom_default,public"}
            }
            db = SQLAlchemy()
            audit = PostgreSQLAudit()

            class LazyItem(db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "lazy_item"
                id: Mapped[int] = mapped_column(primary_key=True)

            db.init_app(app)

            connect_calls = 0
            orig_connect = sa.Engine.connect

            def counting_connect(self_engine, *args, **kwargs):
                nonlocal connect_calls
                connect_calls += 1
                return orig_connect(self_engine, *args, **kwargs)

            monkeypatch.setattr(sa.Engine, "connect", counting_connect)

            # 1. init_app() must NOT touch the database
            audit.init_app(app, db)
            assert connect_calls == 0

            # 2. Simulate DB unreachable on first context access: warns, returns "public",
            #    but does NOT permanently cache "public"
            def failing_connect(self_engine, *args, **kwargs):
                raise OperationalError("connect", {}, OSError("unreachable"))

            monkeypatch.setattr(sa.Engine, "connect", failing_connect)
            monkeypatch.setattr(core.logger, "disabled", False)
            with caplog.at_level(logging.WARNING, logger="flask_postgresql_audit.core"):
                assert audit.context["schema_name"] == "public"

            # 3. Once DB is reachable, next access resolves custom_default lazily!
            monkeypatch.setattr(sa.Engine, "connect", orig_connect)
            assert audit.context["schema_name"] == "custom_default"
            stmt = sa.select(audit.func.get_setting("x")).compile(
                dialect=postgresql.dialect()
            )
            assert "custom_default.get_setting" in str(stmt)

            with app.app_context():
                db.engine.dispose()
        finally:
            audit.remove_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            _drop_temp_db(admin, db_name)

    def test_alembic_autogenerate_resolves_non_public_default_schema_lazily(
        self, tmp_path: Path
    ):
        db_name = f"pga_lazy_alembic_{os.getpid()}"
        admin = _create_temp_db(db_name)
        original_entities = alembic_registry._entities.copy()
        try:
            tmp_engine = sa.create_engine(_database_url(db_name))
            with tmp_engine.begin() as conn:
                conn.execute(sa.text("CREATE SCHEMA custom_default"))
            tmp_engine.dispose()

            app = Flask("lazy-alembic")
            app.config["SQLALCHEMY_DATABASE_URI"] = _database_url(db_name)
            app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
                "connect_args": {"options": "-c search_path=custom_default,public"}
            }
            db = SQLAlchemy()
            audit = PostgreSQLAudit()

            class LazyAlembicItem(db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "lazy_alembic_item"
                id: Mapped[int] = mapped_column(primary_key=True)

            db.init_app(app)
            audit.init_app(app, db)

            mig_dir = tmp_path / "migrations"
            (mig_dir / "versions").mkdir(parents=True)
            (mig_dir / "script.py.mako").write_text(
                (Path(__file__).parent / "migrations" / "script.py.mako").read_text()
            )
            (mig_dir / "env.py").write_text(
                "from alembic import context\n"
                "from flask_postgresql_audit.alembic import reorder_migration_ops\n"
                "cfg = context.config\n"
                "app = cfg.attributes['app']\n"
                "db = cfg.attributes['db']\n"
                "with app.app_context(), db.engine.connect() as conn:\n"
                "    context.configure(\n"
                "        connection=conn,\n"
                "        target_metadata=db.metadata,\n"
                "        include_schemas=True,\n"
                "        process_revision_directives=reorder_migration_ops,\n"
                "    )\n"
                "    with context.begin_transaction():\n"
                "        context.run_migrations()\n"
            )
            cfg = Config()
            cfg.set_main_option("script_location", str(mig_dir))
            cfg.attributes["app"] = app
            cfg.attributes["db"] = db

            command.revision(cfg, message="init", autogenerate=True)
            command.upgrade(cfg, "head")
            command.check(cfg)

            assert audit.context["schema_name"] == "custom_default"
            with app.app_context():
                db.engine.dispose()
        finally:
            audit.remove_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            _drop_temp_db(admin, db_name)

    def test_old_server_version_rejected_lazily_not_at_init_app(self, monkeypatch):
        app = Flask("lazy-old-pg")
        app.config["SQLALCHEMY_DATABASE_URI"] = (
            "postgresql+psycopg://postgres:postgres@localhost:5432/postgres"
        )
        db = SQLAlchemy()
        audit = PostgreSQLAudit()

        class OldPgItem(db.Model, Audit):  # ty: ignore[unsupported-base]
            __tablename__ = "lazy_old_pg_item"
            id: Mapped[int] = mapped_column(primary_key=True)

        monkeypatch.setattr(
            audit,
            "_probe_database",
            lambda app, db, has_override=False: ("public", "130000"),
        )
        db.init_app(app)
        # init_app() succeeds without connecting
        audit.init_app(app, db)
        assert app.extensions["postgresql-audit"] is audit

        # First lazy schema/version resolution raises ImproperlyConfigured
        with pytest.raises(ImproperlyConfigured, match="PostgreSQL 14 or newer"):
            _ = audit.context
        audit.remove_listeners()


class TestSingleAuditMultipleDatabases:
    """#82: One PostgreSQLAudit shared across two SQLAlchemy instances."""

    def test_separate_database_migrations_and_flushes(self, tmp_path: Path):
        from tests.app import audit as global_audit

        db1_name = f"pga_multidb_one_{os.getpid()}"
        db2_name = f"pga_multidb_two_{os.getpid()}"
        admin1 = _create_temp_db(db1_name)
        admin2 = _create_temp_db(db2_name)
        original_entities = alembic_registry._entities.copy()
        global_audit.remove_listeners()
        current_actor = {"id": "actor-db1"}
        audit = PostgreSQLAudit(actor_id_getter=lambda: current_actor["id"])
        try:
            app1 = Flask("multi-1")
            app1.config["SQLALCHEMY_DATABASE_URI"] = _database_url(db1_name)
            app2 = Flask("multi-2")
            app2.config["SQLALCHEMY_DATABASE_URI"] = _database_url(db2_name)

            db1 = SQLAlchemy()
            db2 = SQLAlchemy()

            class FirstModel(db1.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "first_model"
                id: Mapped[int] = mapped_column(primary_key=True)
                title: Mapped[str]

            class SecondModel(db2.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "second_model"
                id: Mapped[int] = mapped_column(primary_key=True)
                label: Mapped[str]

            db1.init_app(app1)
            db2.init_app(app2)
            audit.init_app(app1, db1)
            audit.init_app(app2, db2)

            def _run_alembic(name: str, app_obj: Flask, db_obj: SQLAlchemy) -> str:
                mig_dir = tmp_path / f"mig_{name}"
                (mig_dir / "versions").mkdir(parents=True)
                (mig_dir / "script.py.mako").write_text(
                    (
                        Path(__file__).parent / "migrations" / "script.py.mako"
                    ).read_text()
                )
                (mig_dir / "env.py").write_text(
                    "from alembic import context\n"
                    "from flask_postgresql_audit.alembic import reorder_migration_ops\n"
                    "cfg = context.config\n"
                    "app = cfg.attributes['app']\n"
                    "db = cfg.attributes['db']\n"
                    "with app.app_context(), db.engine.connect() as conn:\n"
                    "    context.configure(\n"
                    "        connection=conn,\n"
                    "        target_metadata=db.metadata,\n"
                    "        include_schemas=True,\n"
                    "        process_revision_directives=reorder_migration_ops,\n"
                    "    )\n"
                    "    with context.begin_transaction():\n"
                    "        context.run_migrations()\n"
                )
                cfg = Config()
                cfg.set_main_option("script_location", str(mig_dir))
                cfg.attributes["app"] = app_obj
                cfg.attributes["db"] = db_obj
                command.revision(cfg, message="init", autogenerate=True)
                command.upgrade(cfg, "head")
                command.check(cfg)
                rev_files = list((mig_dir / "versions").glob("*.py"))
                assert len(rev_files) == 1
                return rev_files[0].read_text()

            rev1 = _run_alembic("db1", app1, db1)
            rev2 = _run_alembic("db2", app2, db2)

            assert "first_model" in rev1
            assert "second_model" not in rev1
            assert "second_model" in rev2
            assert "first_model" not in rev2

            # Write to db1 (the FIRST initialized DB, after db2 was initialized!)
            with app1.app_context():
                current_actor["id"] = "actor-db1"
                obj1 = FirstModel(id=1, title="hello-1")
                db1.session.add(obj1)
                db1.session.commit()

                # Also test standalone Session(db1.engine)
                current_actor["id"] = "actor-db1-standalone"
                with Session(db1.engine) as standalone1:
                    standalone1.add(FirstModel(id=10, title="standalone-1"))
                    standalone1.commit()

                rows1 = db1.session.execute(audit.fetch_activity(obj1)).all()
                assert len(rows1) == 1
                assert rows1[0].transaction_actor == "actor-db1"
                assert rows1[0].transaction_id is not None

                all_rows1 = db1.session.execute(audit.fetch_activity(FirstModel)).all()
                assert {r.transaction_actor for r in all_rows1} == {
                    "actor-db1",
                    "actor-db1-standalone",
                }
                db1.session.remove()
                db1.engine.dispose()

            # Write to db2
            with app2.app_context():
                current_actor["id"] = "actor-db2"
                obj2 = SecondModel(id=2, label="hello-2")
                db2.session.add(obj2)
                db2.session.commit()

                current_actor["id"] = "actor-db2-standalone"
                with Session(db2.engine) as standalone2:
                    standalone2.add(SecondModel(id=20, label="standalone-2"))
                    standalone2.commit()

                rows2 = db2.session.execute(audit.fetch_activity(obj2)).all()
                assert len(rows2) == 1
                assert rows2[0].transaction_actor == "actor-db2"
                assert rows2[0].transaction_id is not None

                all_rows2 = db2.session.execute(audit.fetch_activity(SecondModel)).all()
                assert {r.transaction_actor for r in all_rows2} == {
                    "actor-db2",
                    "actor-db2-standalone",
                }
                db2.session.remove()
                db2.engine.dispose()
        finally:
            audit.remove_listeners()
            global_audit.attach_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            _drop_temp_db(admin1, db1_name)
            _drop_temp_db(admin2, db2_name)


class TestExplicitComparatorBinding:
    """#85: Explicit pga_audit / register_audit_metadata and tightened fallback."""

    def test_secondary_unaudited_db_gets_no_audit_ops(self, tmp_path: Path):
        db1_name = f"pga_audited_{os.getpid()}"
        db2_name = f"pga_unaudited_{os.getpid()}"
        admin1 = _create_temp_db(db1_name)
        admin2 = _create_temp_db(db2_name)
        original_entities = alembic_registry._entities.copy()
        try:
            app1 = Flask("audited-app")
            app1.config["SQLALCHEMY_DATABASE_URI"] = _database_url(db1_name)
            db1 = SQLAlchemy()
            audit = PostgreSQLAudit()

            class AuditedThing(db1.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "audited_thing"
                id: Mapped[int] = mapped_column(primary_key=True)

            db1.init_app(app1)
            audit.init_app(app1, db1)

            app2 = Flask("unaudited-app")
            app2.config["SQLALCHEMY_DATABASE_URI"] = _database_url(db2_name)
            db2 = SQLAlchemy()

            class PlainThing(db2.Model):  # ty: ignore[unsupported-base]
                __tablename__ = "plain_thing"
                id: Mapped[int] = mapped_column(primary_key=True)

            db2.init_app(app2)

            mig_dir = tmp_path / "mig_unaudited"
            (mig_dir / "versions").mkdir(parents=True)
            (mig_dir / "script.py.mako").write_text(
                (Path(__file__).parent / "migrations" / "script.py.mako").read_text()
            )
            (mig_dir / "env.py").write_text(
                "from alembic import context\n"
                "from flask_postgresql_audit.alembic import reorder_migration_ops\n"
                "cfg = context.config\n"
                "app = cfg.attributes['app']\n"
                "db = cfg.attributes['db']\n"
                "with app.app_context(), db.engine.connect() as conn:\n"
                "    context.configure(\n"
                "        connection=conn,\n"
                "        target_metadata=db.metadata,\n"
                "        include_schemas=True,\n"
                "        process_revision_directives=reorder_migration_ops,\n"
                "    )\n"
                "    with context.begin_transaction():\n"
                "        context.run_migrations()\n"
            )
            cfg = Config()
            cfg.set_main_option("script_location", str(mig_dir))
            cfg.attributes["app"] = app2
            cfg.attributes["db"] = db2

            command.revision(cfg, message="plain", autogenerate=True)
            command.upgrade(cfg, "head")
            command.check(cfg)

            rev_source = next((mig_dir / "versions").glob("*.py")).read_text()
            assert "plain_thing" in rev_source
            assert "create_activity" not in rev_source
            assert "pga_activity" not in rev_source
            assert "audited_thing" not in rev_source

            with app1.app_context():
                db1.engine.dispose()
            with app2.app_context():
                db2.engine.dispose()
        finally:
            audit.remove_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            _drop_temp_db(admin1, db1_name)
            _drop_temp_db(admin2, db2_name)

    def test_explicit_pga_audit_option_and_register_audit_metadata(self, monkeypatch):
        from flask_postgresql_audit.alembic import register_audit_metadata
        from flask_postgresql_audit.alembic.schema import SchemaCreate

        app1 = Flask("bind-1")
        app1.config["SQLALCHEMY_DATABASE_URI"] = (
            "postgresql+psycopg://postgres:postgres@localhost:5432/postgres"
        )
        app2 = Flask("bind-2")
        app2.config["SQLALCHEMY_DATABASE_URI"] = (
            "postgresql+psycopg://postgres:postgres@localhost:5432/postgres"
        )
        db1 = SQLAlchemy()
        db2 = SQLAlchemy()
        audit1 = PostgreSQLAudit(schema_name="audit_one")
        audit2 = PostgreSQLAudit(schema_name="audit_two")

        class Model1(db1.Model, Audit):  # ty: ignore[unsupported-base]
            __tablename__ = "bind_model_1"
            id: Mapped[int] = mapped_column(primary_key=True)

        class Model2(db2.Model, Audit):  # ty: ignore[unsupported-base]
            __tablename__ = "bind_model_2"
            id: Mapped[int] = mapped_column(primary_key=True)

        original_entities = alembic_registry._entities.copy()
        monkeypatch.setattr(audit1, "attach_listeners", lambda: None)
        monkeypatch.setattr(audit2, "attach_listeners", lambda: None)
        monkeypatch.setattr(
            alembic_setup, "legacy_constraint_op", lambda connection, schema: None
        )
        monkeypatch.setattr(
            alembic_setup,
            "get_blind_migration_op",
            lambda entity, connection, cache=None: None,
        )
        monkeypatch.setattr(
            alembic_setup,
            "public_execute_revoke_op",
            lambda connection, schema: None,
        )

        class FakeConnection:
            def scalar(self, statement, params=None):
                return False

        try:
            db1.init_app(app1)
            db2.init_app(app2)
            audit1.init_app(app1, db1)
            audit2.init_app(app2, db2)

            custom_meta = sa.MetaData()

            # 1. context.configure(..., pga_audit=audit2) binds explicitly
            upgrade_ops = ops.UpgradeOps(ops=[])
            ctx = SimpleNamespace(
                metadata=custom_meta,
                connection=FakeConnection(),
                opts={"pga_audit": audit2},
            )
            alembic_setup.compare_audit_schema(cast(Any, ctx), upgrade_ops, set())
            assert len(upgrade_ops.ops) == 1
            assert isinstance(upgrade_ops.ops[0], SchemaCreate)
            assert upgrade_ops.ops[0].schema_name == "audit_two"

            # 2. pga_audit=None explicitly opts out even for db1.metadata
            upgrade_ops_none = ops.UpgradeOps(ops=[])
            ctx_none = SimpleNamespace(
                metadata=db1.metadata,
                connection=FakeConnection(),
                opts={"pga_audit": None},
            )
            alembic_setup.compare_audit_schema(
                cast(Any, ctx_none), upgrade_ops_none, set()
            )
            assert upgrade_ops_none.ops == []

            # 3. register_audit_metadata(custom_meta, audit1) binds explicitly
            register_audit_metadata(custom_meta, audit1)
            upgrade_ops_reg = ops.UpgradeOps(ops=[])
            ctx_reg = SimpleNamespace(
                metadata=custom_meta,
                connection=FakeConnection(),
                opts={},
            )
            alembic_setup.compare_audit_schema(
                cast(Any, ctx_reg), upgrade_ops_reg, set()
            )
            assert len(upgrade_ops_reg.ops) == 1
            assert isinstance(upgrade_ops_reg.ops[0], SchemaCreate)
            assert upgrade_ops_reg.ops[0].schema_name == "audit_one"
        finally:
            alembic_setup.restore_blind_entities()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)


class TestPR206ReviewRegressions:
    """Regressions for PR #206 review findings (multi-DB sessions, binds, drops, pool=1)."""

    def test_single_audit_two_schemas_engine_options_fresh_engine_and_insert_tx(
        self, tmp_path: Path
    ):
        from tests.app import audit as global_audit

        db1_name = f"pga_t1_{os.getpid()}"
        db2_name = f"pga_t2_{os.getpid()}"
        admin1 = _create_temp_db(db1_name)
        admin2 = _create_temp_db(db2_name)
        original_entities = alembic_registry._entities.copy()
        global_audit.remove_listeners()
        current_actor = {"id": "actor-init"}
        audit = PostgreSQLAudit(actor_id_getter=lambda: current_actor["id"])
        fresh_engine: sa.Engine | None = None
        try:
            app1 = Flask("tenant-app-1")
            app1.config["SQLALCHEMY_DATABASE_URI"] = _database_url(db1_name)
            app2 = Flask("tenant-app-2")
            app2.config["SQLALCHEMY_DATABASE_URI"] = _database_url(db2_name)

            db1 = SQLAlchemy(metadata=sa.MetaData(schema="tenant1"))
            db2 = SQLAlchemy(metadata=sa.MetaData(schema="tenant2"))

            class FirstRow(db1.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "row_item"
                id: Mapped[int] = mapped_column(primary_key=True)
                label: Mapped[str]

            class SecondRow(db2.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "row_item"
                id: Mapped[int] = mapped_column(primary_key=True)
                label: Mapped[str]

            db1.init_app(app1)
            db2.init_app(app2)
            audit.init_app(app1, db1)
            audit.init_app(app2, db2)

            # Activity/Transaction follow the active app context and accessors
            with app1.app_context():
                assert audit.Activity.__table__.schema == "tenant1"
                assert audit.Transaction.__table__.schema == "tenant1"
                assert audit.context["schema_name"] == "tenant1"
            with app2.app_context():
                assert audit.Activity.__table__.schema == "tenant2"
                assert audit.Transaction.__table__.schema == "tenant2"
                assert audit.context["schema_name"] == "tenant2"
            assert audit.activity_model(db1).__table__.schema == "tenant1"
            assert audit.transaction_model(db2).__table__.schema == "tenant2"

            for tag, app_obj, db_obj in (("db1", app1, db1), ("db2", app2, db2)):
                mig_dir = tmp_path / f"mig_{tag}"
                (mig_dir / "versions").mkdir(parents=True)
                (mig_dir / "script.py.mako").write_text(
                    (
                        Path(__file__).parent / "migrations" / "script.py.mako"
                    ).read_text()
                )
                (mig_dir / "env.py").write_text(
                    "from alembic import context\n"
                    "from flask_postgresql_audit.alembic import reorder_migration_ops\n"
                    "cfg = context.config\n"
                    "app = cfg.attributes['app']\n"
                    "db = cfg.attributes['db']\n"
                    "with app.app_context(), db.engine.connect() as conn:\n"
                    "    context.configure(\n"
                    "        connection=conn,\n"
                    "        target_metadata=db.metadata,\n"
                    "        include_schemas=True,\n"
                    "        process_revision_directives=reorder_migration_ops,\n"
                    "    )\n"
                    "    with context.begin_transaction():\n"
                    "        context.run_migrations()\n"
                )
                cfg = Config()
                cfg.set_main_option("script_location", str(mig_dir))
                cfg.attributes["app"] = app_obj
                cfg.attributes["db"] = db_obj
                command.revision(cfg, message="init", autogenerate=True)
                command.upgrade(cfg, "head")

            # 1. execution_options() engine on db2 (even while app1 context is active!)
            with app2.app_context():
                db2_engine = db2.engine
            with app1.app_context():
                current_actor["id"] = "actor-exec-opts"
                with Session(
                    db2_engine.execution_options(isolation_level="READ COMMITTED")
                ) as sess:
                    sess.add(SecondRow(id=1, label="exec-opts"))
                    sess.commit()

                # 2. Brand-new sa.create_engine() pointing at db2
                fresh_engine = sa.create_engine(_database_url(db2_name))
                current_actor["id"] = "actor-fresh-engine"
                with Session(fresh_engine) as sess:
                    sess.add(SecondRow(id=2, label="fresh"))
                    sess.commit()

                # 3. insert_transaction() on plain Session(db2_engine)
                current_actor["id"] = "actor-insert-tx"
                with Session(db2_engine) as sess:
                    audit.insert_transaction(sess)
                    sess.execute(
                        sa.text(
                            "INSERT INTO tenant2.row_item (id, label) "
                            "VALUES (3, 'insert-tx')"
                        )
                    )
                    sess.commit()

            with app2.app_context():
                rows = db2.session.execute(audit.fetch_activity(SecondRow)).all()
                assert len(rows) == 3
                assert {r.transaction_actor for r in rows} == {
                    "actor-exec-opts",
                    "actor-fresh-engine",
                    "actor-insert-tx",
                }
                assert all(r.transaction_id is not None for r in rows)
                db2.session.remove()
                db2.engine.dispose()
            with app1.app_context():
                db1.engine.dispose()
        finally:
            if fresh_engine is not None:
                fresh_engine.dispose()
            audit.remove_listeners()
            global_audit.attach_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            _drop_temp_db(admin1, db1_name)
            _drop_temp_db(admin2, db2_name)

    def test_default_schema_check_allows_writes_to_unaudited_secondary_bind(
        self, tmp_path: Path
    ):
        from tests.app import audit as global_audit

        main_db = f"pga_bind_main_{os.getpid()}"
        aux_db = f"pga_bind_aux_{os.getpid()}"
        admin1 = _create_temp_db(main_db)
        admin2 = _create_temp_db(aux_db)
        original_entities = alembic_registry._entities.copy()
        global_audit.remove_listeners()
        audit = PostgreSQLAudit(
            default_schema="public", actor_id_getter=lambda: "bind-actor"
        )
        try:
            for name in (main_db, aux_db):
                eng = sa.create_engine(_database_url(name))
                with eng.begin() as conn:
                    conn.execute(sa.text("CREATE SCHEMA app"))
                eng.dispose()

            app = Flask("secondary-bind")
            app.config["SQLALCHEMY_DATABASE_URI"] = _database_url(main_db)
            app.config["SQLALCHEMY_BINDS"] = {
                "aux": {
                    "url": _database_url(aux_db),
                    "connect_args": {"options": "-c search_path=app,public"},
                }
            }
            db = SQLAlchemy()

            class MainItem(db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "main_item"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            class AuxNote(db.Model):  # ty: ignore[unsupported-base]
                __bind_key__ = "aux"
                __tablename__ = "aux_note"
                id: Mapped[int] = mapped_column(primary_key=True)
                body: Mapped[str]

            db.init_app(app)
            audit.init_app(app, db)

            # Create main audit tables in public first (existing deployment)
            mig_dir = tmp_path / "mig_main"
            (mig_dir / "versions").mkdir(parents=True)
            (mig_dir / "script.py.mako").write_text(
                (Path(__file__).parent / "migrations" / "script.py.mako").read_text()
            )
            (mig_dir / "env.py").write_text(
                "from alembic import context\n"
                "from flask_postgresql_audit.alembic import reorder_migration_ops\n"
                "cfg = context.config\n"
                "app = cfg.attributes['app']\n"
                "db = cfg.attributes['db']\n"
                "with app.app_context(), db.engine.connect() as conn:\n"
                "    context.configure(\n"
                "        connection=conn,\n"
                "        target_metadata=db.metadata,\n"
                "        include_schemas=True,\n"
                "        process_revision_directives=reorder_migration_ops,\n"
                "    )\n"
                "    with context.begin_transaction():\n"
                "        context.run_migrations()\n"
            )
            cfg = Config()
            cfg.set_main_option("script_location", str(mig_dir))
            cfg.attributes["app"] = app
            cfg.attributes["db"] = db
            command.revision(cfg, message="init", autogenerate=True)
            command.upgrade(cfg, "head")

            # Create aux_note on secondary bind (no audit tables there)
            with app.app_context():
                aux_engine = db.engines["aux"]
                AuxNote.__table__.create(aux_engine)
                db.session.add(AuxNote(id=1, body="unaudited"))
                db.session.commit()
                assert db.session.get(AuxNote, 1) is not None
                db.session.remove()
                for eng in db.engines.values():
                    eng.dispose()
        finally:
            audit.remove_listeners()
            global_audit.attach_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            _drop_temp_db(admin1, main_db)
            _drop_temp_db(admin2, aux_db)

    @pytest.mark.parametrize("schema_name", [None, "audit"])
    @pytest.mark.parametrize("mode", ["opt_out", "unrelated", "ambiguous"])
    def test_skipping_comparator_never_drops_existing_audit_entities(
        self, tmp_path: Path, schema_name: str | None, mode: str
    ):
        db_name = f"pga_nodrop_{schema_name or 'def'}_{mode}_{os.getpid()}"
        admin = _create_temp_db(db_name)
        original_entities = alembic_registry._entities.copy()
        audit = PostgreSQLAudit(schema_name=schema_name)
        decoy_audit: PostgreSQLAudit | None = None
        try:
            app = Flask("nodrop")
            app.config["SQLALCHEMY_DATABASE_URI"] = _database_url(db_name)
            db = SQLAlchemy()

            class Tracked(db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "tracked_thing"
                id: Mapped[int] = mapped_column(primary_key=True)

            db.init_app(app)
            audit.init_app(app, db)

            mig_dir = tmp_path / "migrations"
            (mig_dir / "versions").mkdir(parents=True)
            (mig_dir / "script.py.mako").write_text(
                (Path(__file__).parent / "migrations" / "script.py.mako").read_text()
            )
            (mig_dir / "env.py").write_text(
                "from alembic import context\n"
                "from flask_postgresql_audit.alembic import reorder_migration_ops\n"
                "cfg = context.config\n"
                "app = cfg.attributes['app']\n"
                "db = cfg.attributes['db']\n"
                "extra = cfg.attributes.get('extra_opts', {})\n"
                "target = cfg.attributes.get('target_metadata', db.metadata)\n"
                "with app.app_context(), db.engine.connect() as conn:\n"
                "    context.configure(\n"
                "        connection=conn,\n"
                "        target_metadata=target,\n"
                "        include_schemas=True,\n"
                "        process_revision_directives=reorder_migration_ops,\n"
                "        **extra,\n"
                "    )\n"
                "    with context.begin_transaction():\n"
                "        context.run_migrations()\n"
            )
            cfg = Config()
            cfg.set_main_option("script_location", str(mig_dir))
            cfg.attributes["app"] = app
            cfg.attributes["db"] = db
            command.revision(cfg, message="init", autogenerate=True)
            command.upgrade(cfg, "head")

            # Prepare the second autogenerate mode on the ALREADY migrated DB
            if mode == "opt_out":
                cfg.attributes["extra_opts"] = {"pga_audit": None}
                cfg.attributes["target_metadata"] = db.metadata
            elif mode == "unrelated":
                cfg.attributes["extra_opts"] = {}
                cfg.attributes["target_metadata"] = sa.MetaData()
            else:
                # Ambiguous: second audit with identical schema + copied metadata
                app_decoy = Flask("decoy")
                app_decoy.config["SQLALCHEMY_DATABASE_URI"] = _database_url(db_name)
                db_decoy = SQLAlchemy()
                decoy_audit = PostgreSQLAudit(schema_name=schema_name)
                db_decoy.init_app(app_decoy)
                decoy_audit.init_app(app_decoy, db_decoy)
                copied = sa.MetaData()
                audit.Activity.__table__.to_metadata(copied)
                audit.Transaction.__table__.to_metadata(copied)
                cfg.attributes["extra_opts"] = {}
                cfg.attributes["target_metadata"] = copied

            command.revision(cfg, message="second", autogenerate=True)
            rev_files = sorted(
                (mig_dir / "versions").glob("*_second.py"),
                key=lambda p: p.stat().st_mtime,
            )
            assert len(rev_files) == 1
            second_src = rev_files[0].read_text()
            assert "drop_entity" not in second_src, (
                f"Unexpected drop_entity in {mode} revision:\n{second_src}"
            )
            with app.app_context():
                db.engine.dispose()
        finally:
            audit.remove_listeners()
            if decoy_audit is not None:
                decoy_audit.remove_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            _drop_temp_db(admin, db_name)

    def test_lazy_schema_lookup_does_not_stall_with_pool_size_one(self, tmp_path: Path):
        import time

        from tests.app import audit as global_audit

        db_name = f"pga_pool1_{os.getpid()}"
        admin = _create_temp_db(db_name)
        original_entities = alembic_registry._entities.copy()
        global_audit.remove_listeners()
        audit = PostgreSQLAudit(actor_id_getter=lambda: "pool1-actor")
        try:
            tmp_eng = sa.create_engine(_database_url(db_name))
            with tmp_eng.begin() as conn:
                conn.execute(sa.text("CREATE SCHEMA custom_default"))
            tmp_eng.dispose()

            app = Flask("pool1")
            app.config["SQLALCHEMY_DATABASE_URI"] = _database_url(db_name)
            app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
                "pool_size": 1,
                "max_overflow": 0,
                "pool_timeout": 3,
                "connect_args": {"options": "-c search_path=custom_default,public"},
            }
            db = SQLAlchemy()

            class PoolItem(db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "pool_item"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            db.init_app(app)
            audit.init_app(app, db)

            # Hold the sole pooled connection in a standalone session BEFORE any flush
            with app.app_context():
                start = time.monotonic()
                with Session(db.engine) as holder:
                    holder.execute(sa.text("SELECT 1"))
                    assert audit.context["schema_name"] == "custom_default"
                elapsed = time.monotonic() - start
                assert elapsed < 2.0, (
                    f"Lazy lookup stalled on pool_size=1 ({elapsed:.2f}s)"
                )

                # Reset resolution and test while db.session holds the sole connection
                state = core._database_states[db]
                state.default_schema_resolved = False
                state.resolved_default_schema = None

                start = time.monotonic()
                db.session.execute(sa.text("SELECT 1"))
                assert audit.context["schema_name"] == "custom_default"
                elapsed = time.monotonic() - start
                assert elapsed < 2.0, f"db.session lookup stalled ({elapsed:.2f}s)"
                db.session.rollback()
                db.session.remove()
                db.engine.dispose()
        finally:
            audit.remove_listeners()
            global_audit.attach_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            _drop_temp_db(admin, db_name)

    def test_autogenerate_rejects_old_postgres_version(
        self, tmp_path: Path, monkeypatch
    ):
        from tests.app import app as global_app

        audit = PostgreSQLAudit()
        with (
            global_app.app_context(),
            migration_project(tmp_path / "migrations", audit) as project,
        ):

            class VerItem(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "ver_item"
                id: Mapped[int] = mapped_column(primary_key=True)

            project.init_audit()
            monkeypatch.setattr(core, "MIN_POSTGRES_SERVER_VERSION_NUM", 990000)
            with pytest.raises(ImproperlyConfigured, match="PostgreSQL 14 or newer"):
                project.revision("1")

    def test_default_schema_check_allows_plain_session_and_other_sqlalchemy(
        self, tmp_path: Path
    ):
        from tests.app import audit as global_audit

        main_db = f"pga_ds_main_{os.getpid()}"
        other_db = f"pga_ds_other_{os.getpid()}"
        admin1 = _create_temp_db(main_db)
        admin2 = _create_temp_db(other_db)
        original_entities = alembic_registry._entities.copy()
        global_audit.remove_listeners()
        audit = PostgreSQLAudit(default_schema="public")
        other_engine: sa.Engine | None = None
        try:
            other_engine = sa.create_engine(
                _database_url(other_db),
                connect_args={"options": "-c search_path=app,public"},
            )
            with other_engine.begin() as conn:
                conn.execute(sa.text("CREATE SCHEMA app"))
                conn.execute(
                    sa.text("CREATE TABLE app.other_note (id integer primary key)")
                )

            app1 = Flask("ds-main")
            app1.config["SQLALCHEMY_DATABASE_URI"] = _database_url(main_db)
            db1 = SQLAlchemy()

            class MainRow(db1.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "ds_main_row"
                id: Mapped[int] = mapped_column(primary_key=True)

            db1.init_app(app1)
            audit.init_app(app1, db1)

            # 1. Plain Session(other_engine) write to unaudited DB succeeds
            with Session(other_engine) as sess:
                sess.execute(sa.text("INSERT INTO app.other_note VALUES (1)"))
                sess.commit()

            # 2. Second unaudited SQLAlchemy object write succeeds
            app2 = Flask("ds-other")
            app2.config["SQLALCHEMY_DATABASE_URI"] = _database_url(other_db)
            app2.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
                "connect_args": {"options": "-c search_path=app,public"}
            }
            db2 = SQLAlchemy()

            class UnauditedNote(db2.Model):  # ty: ignore[unsupported-base]
                __tablename__ = "other_note"
                __table_args__: ClassVar[dict[str, str]] = {"schema": "app"}
                id: Mapped[int] = mapped_column(primary_key=True)

            db2.init_app(app2)
            with app2.app_context():
                db2.session.add(UnauditedNote(id=2))
                db2.session.commit()
                db2.session.remove()
                db2.engine.dispose()

            with app1.app_context():
                db1.engine.dispose()
        finally:
            if other_engine is not None:
                other_engine.dispose()
            audit.remove_listeners()
            global_audit.attach_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            _drop_temp_db(admin1, main_db)
            _drop_temp_db(admin2, other_db)

    def test_first_write_on_other_db_or_local_search_path_does_not_poison_schema(
        self, tmp_path: Path
    ):
        from tests.app import audit as global_audit

        main_db = f"pga_poison_main_{os.getpid()}"
        other_db = f"pga_poison_other_{os.getpid()}"
        admin1 = _create_temp_db(main_db)
        admin2 = _create_temp_db(other_db)
        original_entities = alembic_registry._entities.copy()
        global_audit.remove_listeners()
        audit = PostgreSQLAudit()
        other_engine: sa.Engine | None = None
        try:
            tmp_eng = sa.create_engine(_database_url(main_db))
            with tmp_eng.begin() as conn:
                conn.execute(sa.text("CREATE SCHEMA app"))
                conn.execute(sa.text("CREATE SCHEMA tenant_x"))
            tmp_eng.dispose()

            other_engine = sa.create_engine(_database_url(other_db))
            with other_engine.begin() as conn:
                conn.execute(
                    sa.text("CREATE TABLE public.ext_item (id integer primary key)")
                )

            app = Flask("poison-main")
            app.config["SQLALCHEMY_DATABASE_URI"] = _database_url(main_db)
            app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
                "connect_args": {"options": "-c search_path=app,public"}
            }
            db = SQLAlchemy()

            class AppRow(db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "app_row"
                id: Mapped[int] = mapped_column(primary_key=True)

            db.init_app(app)
            audit.init_app(app, db)

            # First write goes to an unrelated DB whose current_schema() is 'public'
            with Session(other_engine) as sess:
                sess.execute(sa.text("INSERT INTO public.ext_item VALUES (1)"))
                sess.commit()

            # Second write runs SET LOCAL search_path TO tenant_x, public on main DB
            with app.app_context():
                db.session.execute(sa.text("SET LOCAL search_path TO tenant_x, public"))
                db.session.execute(sa.text("CREATE TABLE tenant_x.tmp_w (id int)"))
                db.session.execute(sa.text("INSERT INTO tenant_x.tmp_w VALUES (1)"))
                db.session.commit()

                # Neither write may poison the audited DB's real default schema ('app')
                assert audit.context["schema_name"] == "app"
                db.session.remove()
                db.engine.dispose()
        finally:
            if other_engine is not None:
                other_engine.dispose()
            audit.remove_listeners()
            global_audit.attach_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            _drop_temp_db(admin1, main_db)
            _drop_temp_db(admin2, other_db)

    def test_pool_exhausted_fallback_preserves_connect_event_listeners(
        self, tmp_path: Path
    ):
        import time

        from sqlalchemy import event

        from tests.app import audit as global_audit

        db_name = f"pga_pool_evt_{os.getpid()}"
        admin = _create_temp_db(db_name)
        original_entities = alembic_registry._entities.copy()
        global_audit.remove_listeners()
        audit = PostgreSQLAudit()
        try:
            tmp_eng = sa.create_engine(_database_url(db_name))
            with tmp_eng.begin() as conn:
                conn.execute(sa.text("CREATE SCHEMA listener_schema"))
            tmp_eng.dispose()

            app = Flask("pool-connect-event")
            app.config["SQLALCHEMY_DATABASE_URI"] = _database_url(db_name)
            app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
                "pool_size": 1,
                "max_overflow": 0,
                "pool_timeout": 3,
            }
            db = SQLAlchemy()

            class EventItem(db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "event_item"
                id: Mapped[int] = mapped_column(primary_key=True)

            db.init_app(app)
            audit.init_app(app, db)

            with app.app_context():
                connect_events = 0

                @event.listens_for(db.engine, "connect")
                def _set_search_path(dbapi_conn, _record):
                    nonlocal connect_events
                    connect_events += 1
                    with dbapi_conn.cursor() as cur:
                        cur.execute("SET search_path TO listener_schema, public")
                    dbapi_conn.commit()

                start = time.monotonic()
                with Session(db.engine) as holder:
                    holder.execute(sa.text("SELECT 1"))
                    # Pool is now full; NullPool fallback must fire the connect event
                    assert audit.context["schema_name"] == "listener_schema"
                    assert connect_events >= 2
                elapsed = time.monotonic() - start
                assert elapsed < 2.0, f"Pool fallback stalled ({elapsed:.2f}s)"
                db.engine.dispose()
        finally:
            audit.remove_listeners()
            global_audit.attach_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            _drop_temp_db(admin, db_name)

    def test_default_schema_check_allows_plain_session_on_secondary_bind_engine(
        self, tmp_path: Path
    ):
        from tests.app import audit as global_audit

        main_db = f"pga_sec_main_{os.getpid()}"
        rep_db = f"pga_sec_rep_{os.getpid()}"
        admin1 = _create_temp_db(main_db)
        admin2 = _create_temp_db(rep_db)
        original_entities = alembic_registry._entities.copy()
        global_audit.remove_listeners()
        audit = PostgreSQLAudit(default_schema="app")
        try:
            eng1 = sa.create_engine(_database_url(main_db))
            with eng1.begin() as conn:
                conn.execute(sa.text("CREATE SCHEMA app"))
            eng1.dispose()

            eng2 = sa.create_engine(_database_url(rep_db))
            with eng2.begin() as conn:
                conn.execute(
                    sa.text("CREATE TABLE public.rep (id integer primary key)")
                )
            eng2.dispose()

            app = Flask("sec-bind-plain-session")
            app.config["SQLALCHEMY_DATABASE_URI"] = _database_url(main_db)
            app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
                "connect_args": {"options": "-c search_path=app,public"}
            }
            app.config["SQLALCHEMY_BINDS"] = {
                "reports": _database_url(rep_db),
            }
            db = SQLAlchemy()

            class AppEntry(db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "app_entry"
                id: Mapped[int] = mapped_column(primary_key=True)

            db.init_app(app)
            audit.init_app(app, db)

            with app.app_context():
                # Plain Session on secondary bind engine whose current_schema() is 'public'
                with Session(db.engines["reports"]) as sess:
                    sess.execute(sa.text("INSERT INTO rep VALUES (1)"))
                    sess.commit()

                with db.engines["reports"].connect() as conn:
                    assert conn.scalar(sa.text("SELECT COUNT(*) FROM rep")) == 1
                for eng in db.engines.values():
                    eng.dispose()
        finally:
            audit.remove_listeners()
            global_audit.attach_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            _drop_temp_db(admin1, main_db)
            _drop_temp_db(admin2, rep_db)

    def test_lazy_probe_does_not_close_static_pool_connection(self, tmp_path: Path):
        from sqlalchemy.pool import StaticPool

        from tests.app import audit as global_audit

        db_name = f"pga_static_pool_{os.getpid()}"
        admin = _create_temp_db(db_name)
        original_entities = alembic_registry._entities.copy()
        global_audit.remove_listeners()
        audit = PostgreSQLAudit()
        try:
            app = Flask("static-pool")
            app.config["SQLALCHEMY_DATABASE_URI"] = _database_url(db_name)
            app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"poolclass": StaticPool}
            db = SQLAlchemy()

            class StaticItem(db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "static_item"
                id: Mapped[int] = mapped_column(primary_key=True)

            db.init_app(app)
            audit.init_app(app, db)

            with app.app_context():
                StaticItem.__table__.create(db.engine)
                db.session.add(StaticItem(id=1))
                db.session.flush()
                # Probing default schema must not detach/close the StaticPool connection
                assert audit.context["schema_name"] == "public"
                db.session.commit()
                assert db.session.get(StaticItem, 1) is not None
                db.session.remove()
                db.engine.dispose()
        finally:
            audit.remove_listeners()
            global_audit.attach_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            _drop_temp_db(admin, db_name)

    def test_none_current_schema_is_cached_after_first_probe(self, monkeypatch):
        app = Flask("none-schema-cache")
        app.config["SQLALCHEMY_DATABASE_URI"] = (
            "postgresql+psycopg://postgres:postgres@localhost:5432/postgres"
        )
        db = SQLAlchemy()
        audit = PostgreSQLAudit()

        class EmptyPathItem(db.Model, Audit):  # ty: ignore[unsupported-base]
            __tablename__ = "empty_path_item"
            id: Mapped[int] = mapped_column(primary_key=True)

        probes = 0

        def fake_probe(app_arg, db_arg, has_override=False):
            nonlocal probes
            probes += 1
            return (None, "180000")

        monkeypatch.setattr(audit, "_probe_database", fake_probe)
        monkeypatch.setattr(audit, "attach_listeners", lambda: None)
        db.init_app(app)
        audit.init_app(app, db)

        assert audit.context["schema_name"] == "public"
        assert audit.context["schema_name"] == "public"
        assert audit.context["schema_name"] == "public"
        assert probes == 1

    @pytest.mark.parametrize("event_name", ["engine_connect", "begin"])
    def test_lazy_probe_preserves_engine_connect_and_begin_listeners(
        self, tmp_path: Path, event_name: str
    ):
        from sqlalchemy import event

        from tests.app import audit as global_audit

        db_name = f"pga_eng_evt_{event_name}_{os.getpid()}"
        admin = _create_temp_db(db_name)
        original_entities = alembic_registry._entities.copy()
        global_audit.remove_listeners()
        audit = PostgreSQLAudit(actor_id_getter=lambda: "evt-actor")
        try:
            tmp_eng = sa.create_engine(_database_url(db_name))
            with tmp_eng.begin() as conn:
                conn.execute(sa.text("CREATE SCHEMA tenant"))
            tmp_eng.dispose()

            app = Flask(f"eng-evt-{event_name}")
            app.config["SQLALCHEMY_DATABASE_URI"] = _database_url(db_name)
            db = SQLAlchemy()

            class TenantNote(db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "tenant_note"
                id: Mapped[int] = mapped_column(primary_key=True)
                body: Mapped[str]

            db.init_app(app)
            audit.init_app(app, db)

            with app.app_context():
                if event_name == "engine_connect":

                    @event.listens_for(db.engine, "engine_connect")
                    def _on_connect(conn):
                        conn.execute(sa.text("SET search_path TO tenant, public"))
                        conn.commit()
                else:

                    @event.listens_for(db.engine, "begin")
                    def _on_begin(conn):
                        conn.execute(sa.text("SET LOCAL search_path TO tenant, public"))

                mig_dir = tmp_path / f"mig_{event_name}"
                (mig_dir / "versions").mkdir(parents=True)
                (mig_dir / "script.py.mako").write_text(
                    (
                        Path(__file__).parent / "migrations" / "script.py.mako"
                    ).read_text()
                )
                (mig_dir / "env.py").write_text(
                    "from alembic import context\n"
                    "from flask_postgresql_audit.alembic import reorder_migration_ops\n"
                    "cfg = context.config\n"
                    "app = cfg.attributes['app']\n"
                    "db = cfg.attributes['db']\n"
                    "with app.app_context(), db.engine.connect() as conn:\n"
                    "    conn.dialect.default_schema_name = 'tenant'\n"
                    "    context.configure(\n"
                    "        connection=conn,\n"
                    "        target_metadata=db.metadata,\n"
                    "        include_schemas=True,\n"
                    "        process_revision_directives=reorder_migration_ops,\n"
                    "    )\n"
                    "    with context.begin_transaction():\n"
                    "        context.run_migrations()\n"
                )
                cfg = Config()
                cfg.set_main_option("script_location", str(mig_dir))
                cfg.attributes["app"] = app
                cfg.attributes["db"] = db
                command.revision(cfg, message="init", autogenerate=True)
                command.upgrade(cfg, "head")

                # Reset lazy state to simulate a fresh process hitting the DB via probe
                state = core._database_states[db]
                state.default_schema_resolved = False
                state.resolved_default_schema = None

                assert audit.context["schema_name"] == "tenant"

                note = TenantNote(id=1, body="hello")
                db.session.add(note)
                db.session.commit()
                rows = db.session.execute(audit.fetch_activity(note)).all()
                assert len(rows) == 1
                assert rows[0].schema_name == "tenant"
                assert rows[0].transaction_actor == "evt-actor"
                db.session.remove()
                db.engine.dispose()
        finally:
            audit.remove_listeners()
            global_audit.attach_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            _drop_temp_db(admin, db_name)

    def test_concurrent_lazy_resolution_does_not_duplicate_entities(self):
        from concurrent.futures import ThreadPoolExecutor

        from tests.app import audit as global_audit

        db_name = f"pga_conc_lazy_{os.getpid()}"
        admin = _create_temp_db(db_name)
        original_entities = alembic_registry._entities.copy()
        global_audit.remove_listeners()
        audit = PostgreSQLAudit()
        try:
            tmp_eng = sa.create_engine(_database_url(db_name))
            with tmp_eng.begin() as conn:
                conn.execute(sa.text("CREATE SCHEMA conc_schema"))
            tmp_eng.dispose()

            app = Flask("conc-lazy")
            app.config["SQLALCHEMY_DATABASE_URI"] = _database_url(db_name)
            app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
                "connect_args": {"options": "-c search_path=conc_schema,public"}
            }
            db = SQLAlchemy()

            class ConcItem(db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "conc_item"
                id: Mapped[int] = mapped_column(primary_key=True)

            db.init_app(app)
            audit.init_app(app, db)
            state = core._database_states[db]
            expected_count = len(state.pg_audit_entities)

            def resolve():
                with app.app_context():
                    return audit.context["schema_name"]

            with ThreadPoolExecutor(max_workers=8) as ex:
                results = [f.result() for f in [ex.submit(resolve) for _ in range(8)]]

            assert results == ["conc_schema"] * 8
            assert len(state.pg_audit_entities) == expected_count
            with app.app_context():
                db.engine.dispose()
        finally:
            audit.remove_listeners()
            global_audit.attach_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            _drop_temp_db(admin, db_name)

    def test_lazy_probe_supports_option_engine_and_avoids_engine_disposed(
        self, monkeypatch
    ):
        from sqlalchemy import event

        from tests.app import audit as global_audit

        db_name = f"pga_opt_eng_{os.getpid()}"
        admin = _create_temp_db(db_name)
        original_entities = alembic_registry._entities.copy()
        global_audit.remove_listeners()
        audit = PostgreSQLAudit()
        try:
            tmp_eng = sa.create_engine(_database_url(db_name))
            with tmp_eng.begin() as conn:
                conn.execute(sa.text("CREATE SCHEMA opt_tenant"))
            tmp_eng.dispose()

            app = Flask("opt-engine")
            app.config["SQLALCHEMY_DATABASE_URI"] = _database_url(db_name)

            class OptionSQLAlchemy(SQLAlchemy):
                @property
                def engine(self):
                    return super().engine.execution_options(tenant="opt_tenant")

            db = OptionSQLAlchemy()

            class OptItem(db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "opt_item"
                id: Mapped[int] = mapped_column(primary_key=True)

            db.init_app(app)
            audit.init_app(app, db)

            with app.app_context():
                base_engine = db.engines[None]
                disposed_calls = 0

                @event.listens_for(base_engine, "engine_connect")
                def _on_connect(conn):
                    tenant = conn.get_execution_options()["tenant"]
                    conn.execute(sa.text(f'SET search_path TO "{tenant}", public'))
                    conn.commit()

                @event.listens_for(base_engine, "engine_disposed")
                def _on_disposed(_engine):
                    nonlocal disposed_calls
                    disposed_calls += 1

                assert audit.context["schema_name"] == "opt_tenant"
                assert disposed_calls == 0

                base_engine.dispose()
                assert disposed_calls == 1
        finally:
            audit.remove_listeners()
            global_audit.attach_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            _drop_temp_db(admin, db_name)
