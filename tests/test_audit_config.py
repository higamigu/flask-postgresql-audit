import warnings

import sqlalchemy as sa
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import orm
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import SADeprecationWarning
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from flask_postgresql_audit import Audit, PostgreSQLAudit, core


class TestAuditConfiguration:
    def test_audit_args_are_not_shared(self):
        class Base(DeclarativeBase):
            pass

        class ModelA(Base, Audit):
            __tablename__ = "audit_args_a"
            id: Mapped[int] = mapped_column(primary_key=True)

        class ModelB(Base, Audit):
            __tablename__ = "audit_args_b"
            id: Mapped[int] = mapped_column(primary_key=True)

        assert ModelA.__audit_args__ is not ModelB.__audit_args__
        ModelA.__audit_args__["exclude"] = ["secret"]
        assert ModelB.__audit_args__ == {}

    def test_audit_subclasses_do_not_register_global_mapper_listeners(
        self, monkeypatch
    ):
        calls = []
        original_listen = core.event.listen

        def tracking_listen(target, identifier, fn, *args, **kwargs):
            calls.append((target, identifier))
            return original_listen(target, identifier, fn, *args, **kwargs)

        monkeypatch.setattr(core.event, "listen", tracking_listen)

        class Base(DeclarativeBase):
            pass

        class ModelA(Base, Audit):
            __tablename__ = "listener_a"
            id: Mapped[int] = mapped_column(primary_key=True)

        class ModelB(Base, Audit):
            __tablename__ = "listener_b"
            id: Mapped[int] = mapped_column(primary_key=True)

        assert (orm.Mapper, "mapper_configured") not in calls
        assert ModelA.__audit_args__ is not ModelB.__audit_args__

    def test_mapper_configured_before_init_app_uses_configured_schema(
        self, monkeypatch
    ):
        local_app = Flask(__name__)
        local_app.config["SQLALCHEMY_DATABASE_URI"] = (
            "postgresql+psycopg://postgres:postgres@localhost:5432/postgres"
        )
        local_db = SQLAlchemy()
        local_audit = PostgreSQLAudit(schema_name="audit")

        class Base(local_db.Model):  # ty: ignore[unsupported-base]
            __abstract__ = True

        class LocalArticle(Base, Audit):
            __tablename__ = "local_article"
            id: Mapped[int] = mapped_column(primary_key=True)

        orm.configure_mappers()
        assert "__audit_configured__" not in LocalArticle.__dict__
        assert "__audit_relid__" not in sa.inspect(LocalArticle).attrs

        local_db.init_app(local_app)
        monkeypatch.setattr(local_audit, "setup_db", lambda: None)
        monkeypatch.setattr(local_audit, "attach_listeners", lambda: None)
        local_audit.init_app(local_app, local_db)

        assert LocalArticle.__audit_configured__ is True
        prop = sa.inspect(LocalArticle).attrs["__audit_relid__"]
        compiled = str(prop.expression.compile(dialect=postgresql.dialect()))
        assert "audit.get_table_relid" in compiled

    def test_joined_table_inheritance_configures_subclass_table(self):
        class Base(DeclarativeBase):
            pass

        class Parent(Base, Audit):
            __tablename__ = "audit_parent"
            id: Mapped[int] = mapped_column(primary_key=True)
            kind: Mapped[str] = mapped_column()
            __mapper_args__ = {  # noqa: RUF012
                "polymorphic_identity": "parent",
                "polymorphic_on": "kind",
            }

        class Child(Parent):
            __tablename__ = "audit_child"
            id: Mapped[int] = mapped_column(
                sa.ForeignKey("audit_parent.id"), primary_key=True
            )
            extra: Mapped[str | None]
            __mapper_args__ = {"polymorphic_identity": "child"}  # noqa: RUF012

        core.inject_model_metadata({Parent, Child}, schema="audit")
        with warnings.catch_warnings():
            warnings.simplefilter("error", SADeprecationWarning)
            orm.configure_mappers()

        assert Parent.__audit_configured__ is True
        assert Child.__audit_configured__ is True
        assert "__audit_configured__" in Child.__dict__
        dialect = postgresql.dialect()
        parent_prop = sa.inspect(Parent).attrs["__audit_relid__"]
        child_prop = sa.inspect(Child).attrs["__audit_relid__"]
        parent_sql = str(
            parent_prop.expression.compile(
                dialect=dialect, compile_kwargs={"literal_binds": True}
            )
        )
        child_sql = str(
            child_prop.expression.compile(
                dialect=dialect, compile_kwargs={"literal_binds": True}
            )
        )
        assert "audit_parent" in parent_sql
        assert "audit_child" in child_sql

    def test_joined_table_inheritance_configured_before_init_app(self, monkeypatch):
        local_app = Flask(__name__)
        local_app.config["SQLALCHEMY_DATABASE_URI"] = (
            "postgresql+psycopg://postgres:postgres@localhost:5432/postgres"
        )
        local_db = SQLAlchemy()
        local_audit = PostgreSQLAudit(schema_name="audit")

        class Base(local_db.Model):  # ty: ignore[unsupported-base]
            __abstract__ = True

        class Parent(Base, Audit):
            __tablename__ = "local_audit_parent"
            id: Mapped[int] = mapped_column(primary_key=True)
            kind: Mapped[str] = mapped_column()
            __mapper_args__ = {  # noqa: RUF012
                "polymorphic_identity": "parent",
                "polymorphic_on": "kind",
            }

        class Child(Parent):
            __tablename__ = "local_audit_child"
            id: Mapped[int] = mapped_column(
                sa.ForeignKey("local_audit_parent.id"), primary_key=True
            )
            extra: Mapped[str | None]
            __mapper_args__ = {"polymorphic_identity": "child"}  # noqa: RUF012

        orm.configure_mappers()
        local_db.init_app(local_app)
        monkeypatch.setattr(local_audit, "setup_db", lambda: None)
        monkeypatch.setattr(local_audit, "attach_listeners", lambda: None)
        with warnings.catch_warnings():
            warnings.simplefilter("error", SADeprecationWarning)
            local_audit.init_app(local_app, local_db)

        child_prop = sa.inspect(Child).attrs["__audit_relid__"]
        child_sql = str(
            child_prop.expression.compile(
                dialect=postgresql.dialect(),
                compile_kwargs={"literal_binds": True},
            )
        )
        assert "local_audit_child" in child_sql
