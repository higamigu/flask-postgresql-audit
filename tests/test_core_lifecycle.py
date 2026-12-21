import warnings

import sqlalchemy as sa
from alembic_utils.replaceable_entity import registry as alembic_registry
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import orm
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import SADeprecationWarning
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from flask_postgresql_audit import Audit, PostgreSQLAudit, core


def _local_app(name: str) -> Flask:
    app = Flask(name)
    app.config["SQLALCHEMY_DATABASE_URI"] = (
        "postgresql+psycopg://postgres:postgres@localhost:5432/postgres"
    )
    return app


class TestInitAppLifecycle:
    def test_init_app_can_be_called_twice_on_same_db(self, monkeypatch):
        app1 = _local_app("first")
        app2 = _local_app("second")
        db = SQLAlchemy()
        audit = PostgreSQLAudit()
        calls = {"setup": 0, "attach": 0}

        class Base(db.Model):  # ty: ignore[unsupported-base]
            __abstract__ = True

        class Article(Base, Audit):
            __tablename__ = "lifecycle_article"
            id: Mapped[int] = mapped_column(primary_key=True)

        db.init_app(app1)
        db.init_app(app2)
        monkeypatch.setattr(
            audit, "setup_db", lambda: calls.__setitem__("setup", calls["setup"] + 1)
        )
        monkeypatch.setattr(
            audit,
            "attach_listeners",
            lambda: calls.__setitem__("attach", calls["attach"] + 1),
        )

        audit.init_app(app1, db)
        audit.init_app(app2, db)

        assert app1.extensions["postgresql-audit"] is audit
        assert app2.extensions["postgresql-audit"] is audit
        assert calls == {"setup": 1, "attach": 1}
        assert "pga_activity" in db.metadata.tables
        assert "pga_transaction" in db.metadata.tables

    def test_reinit_app_with_new_schema_updates_audit_properties(self, monkeypatch):
        app1 = _local_app("first")
        app2 = _local_app("second")
        db = SQLAlchemy()
        audit = PostgreSQLAudit(schema_name="audit")

        class Base(db.Model):  # ty: ignore[unsupported-base]
            __abstract__ = True

        class Article(Base, Audit):
            __tablename__ = "schema_article"
            id: Mapped[int] = mapped_column(primary_key=True)

        db.init_app(app1)
        db.init_app(app2)
        monkeypatch.setattr(audit, "setup_db", lambda: None)
        monkeypatch.setattr(audit, "attach_listeners", lambda: None)
        monkeypatch.setattr(audit, "remove_listeners", lambda: None)

        audit.init_app(app1, db)
        dialect = postgresql.dialect()
        first_prop = sa.inspect(Article).attrs["__audit_relid__"]
        assert "audit.get_table_relid" in str(
            first_prop.expression.compile(dialect=dialect)
        )

        audit.schema_name = "other"
        audit.init_app(app2, db)

        first_prop = sa.inspect(Article).attrs["__audit_relid__"]
        rowkey_prop = sa.inspect(Article).attrs["__audit_rowkey__"]
        assert "other.get_table_relid" in str(
            first_prop.expression.compile(dialect=dialect)
        )
        assert "other.get_pk_values" in str(
            rowkey_prop.expression.compile(dialect=dialect)
        )

    def test_new_audit_instance_on_same_db_updates_schema(self, monkeypatch):
        app1 = _local_app("first")
        app2 = _local_app("second")
        db = SQLAlchemy()
        audit1 = PostgreSQLAudit(schema_name="audit")
        audit2 = PostgreSQLAudit(schema_name="other")

        class Base(db.Model):  # ty: ignore[unsupported-base]
            __abstract__ = True

        class Article(Base, Audit):
            __tablename__ = "schema_article_two"
            id: Mapped[int] = mapped_column(primary_key=True)

        db.init_app(app1)
        db.init_app(app2)
        for audit in (audit1, audit2):
            monkeypatch.setattr(audit, "setup_db", lambda: None)
            monkeypatch.setattr(audit, "attach_listeners", lambda: None)
            monkeypatch.setattr(audit, "remove_listeners", lambda: None)

        audit1.init_app(app1, db)
        audit2.init_app(app2, db)

        prop = sa.inspect(Article).attrs["__audit_relid__"]
        compiled = str(prop.expression.compile(dialect=postgresql.dialect()))
        assert "other.get_table_relid" in compiled
        assert app2.extensions["postgresql-audit"] is audit2


class TestJoinedTableProperties:
    def _classes(self):
        class Base(DeclarativeBase):
            pass

        class Parent(Base, Audit):
            __tablename__ = "joined_parent"
            id: Mapped[int] = mapped_column(primary_key=True)
            kind: Mapped[str] = mapped_column()
            __mapper_args__ = {  # noqa: RUF012
                "polymorphic_identity": "parent",
                "polymorphic_on": "kind",
            }

        class Child(Parent):
            __tablename__ = "joined_child"
            id: Mapped[int] = mapped_column(
                sa.ForeignKey("joined_parent.id"), primary_key=True
            )
            __mapper_args__ = {"polymorphic_identity": "child"}  # noqa: RUF012

        return Parent, Child

    def test_configure_does_not_emit_deprecation_warning(self, monkeypatch):
        original_warn = warnings.warn

        def fail_on_deprecation(message, category=None, *args, **kwargs):
            if category is SADeprecationWarning:
                raise AssertionError(str(message))
            return original_warn(message, category, *args, **kwargs)

        monkeypatch.setattr(warnings, "warn", fail_on_deprecation)
        Parent, Child = self._classes()
        core.inject_model_metadata({Parent, Child}, schema="audit")
        orm.configure_mappers()

        parent_sql = str(
            sa.inspect(Parent)
            .attrs["__audit_relid__"]
            .expression.compile(
                dialect=postgresql.dialect(),
                compile_kwargs={"literal_binds": True},
            )
        )
        child_sql = str(
            sa.inspect(Child)
            .attrs["__audit_relid__"]
            .expression.compile(
                dialect=postgresql.dialect(),
                compile_kwargs={"literal_binds": True},
            )
        )
        assert "joined_parent" in parent_sql
        assert "joined_child" in child_sql

    def test_configured_before_init_app_does_not_emit_warning(self, monkeypatch):
        original_warn = warnings.warn

        def fail_on_deprecation(message, category=None, *args, **kwargs):
            if category is SADeprecationWarning:
                raise AssertionError(str(message))
            return original_warn(message, category, *args, **kwargs)

        app = _local_app("joined")
        db = SQLAlchemy()
        audit = PostgreSQLAudit(schema_name="audit")
        monkeypatch.setattr(warnings, "warn", fail_on_deprecation)
        monkeypatch.setattr(audit, "setup_db", lambda: None)
        monkeypatch.setattr(audit, "attach_listeners", lambda: None)

        class Base(db.Model):  # ty: ignore[unsupported-base]
            __abstract__ = True

        class Parent(Base, Audit):
            __tablename__ = "late_joined_parent"
            id: Mapped[int] = mapped_column(primary_key=True)
            kind: Mapped[str] = mapped_column()
            __mapper_args__ = {  # noqa: RUF012
                "polymorphic_identity": "parent",
                "polymorphic_on": "kind",
            }

        class Child(Parent):
            __tablename__ = "late_joined_child"
            id: Mapped[int] = mapped_column(
                sa.ForeignKey("late_joined_parent.id"), primary_key=True
            )
            __mapper_args__ = {"polymorphic_identity": "child"}  # noqa: RUF012

        orm.configure_mappers()
        db.init_app(app)
        audit.init_app(app, db)

        child_sql = str(
            sa.inspect(Child)
            .attrs["__audit_relid__"]
            .expression.compile(
                dialect=postgresql.dialect(),
                compile_kwargs={"literal_binds": True},
            )
        )
        assert "late_joined_child" in child_sql


class TestLateAuditModels:
    def test_model_defined_after_init_app_gets_schema_properties_and_triggers(
        self, monkeypatch
    ):
        app = _local_app("late")
        db = SQLAlchemy()
        audit = PostgreSQLAudit(schema_name="audit")
        monkeypatch.setattr(audit, "setup_db", lambda: None)
        monkeypatch.setattr(audit, "attach_listeners", lambda: None)
        original_entities = alembic_registry._entities.copy()

        try:

            class Base(db.Model):  # ty: ignore[unsupported-base]
                __abstract__ = True

            db.init_app(app)
            audit.init_app(app, db)

            class LateArticle(Base, Audit):
                __tablename__ = "late_article"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            assert LateArticle.__audit_schema__ == "audit"
            prop = sa.inspect(LateArticle).attrs["__audit_relid__"]
            compiled = str(
                prop.expression.compile(
                    dialect=postgresql.dialect(),
                    compile_kwargs={"literal_binds": True},
                )
            )
            assert "audit.get_table_relid" in compiled
            assert "late_article" in compiled

            triggers = [
                ent
                for ent in audit.pg_audit_entities
                if ent.identity.startswith("PGTrigger:")
                and "late_article" in ent.identity
            ]
            assert {trigger.signature for trigger in triggers} == {
                "audit_trigger_insert",
                "audit_trigger_update",
                "audit_trigger_delete",
            }
            registered = {
                identity
                for identity in alembic_registry._entities
                if "late_article" in identity
            }
            assert len(registered) == 3
        finally:
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
