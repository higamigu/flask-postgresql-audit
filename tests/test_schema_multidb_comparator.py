import logging
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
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
