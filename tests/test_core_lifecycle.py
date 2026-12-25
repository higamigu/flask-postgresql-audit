import logging
import warnings
from types import SimpleNamespace
from typing import Any, ClassVar, cast

import pytest
import sqlalchemy as sa
from alembic.autogenerate import comparators
from alembic_utils.pg_function import PGFunction
from alembic_utils.pg_trigger import PGTrigger
from alembic_utils.replaceable_entity import registry as alembic_registry
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import orm
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import SADeprecationWarning
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from flask_postgresql_audit import Audit, PostgreSQLAudit, core
from flask_postgresql_audit.core import ImproperlyConfigured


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

    def test_reinit_app_with_different_schema_raises(self, monkeypatch):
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

        audit.init_app(app1, db)
        audit.schema_name = "other"

        with pytest.raises(ImproperlyConfigured, match="already initialized"):
            audit.init_app(app2, db)

        prop = sa.inspect(Article).attrs["__audit_relid__"]
        compiled = str(prop.expression.compile(dialect=postgresql.dialect()))
        assert "audit.get_table_relid" in compiled

    def test_new_audit_instance_with_different_schema_raises(self, monkeypatch):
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

        audit1.init_app(app1, db)
        with pytest.raises(ImproperlyConfigured, match="already initialized"):
            audit2.init_app(app2, db)

        assert app1.extensions["postgresql-audit"] is audit1
        assert "postgresql-audit" not in app2.extensions

    def test_new_audit_instance_with_matching_config_is_allowed(self, monkeypatch):
        app1 = _local_app("first")
        app2 = _local_app("second")
        db = SQLAlchemy()
        audit1 = PostgreSQLAudit(schema_name="audit")
        audit2 = PostgreSQLAudit(schema_name="audit")

        class Base(db.Model):  # ty: ignore[unsupported-base]
            __abstract__ = True

        class Article(Base, Audit):
            __tablename__ = "schema_article_three"
            id: Mapped[int] = mapped_column(primary_key=True)

        db.init_app(app1)
        db.init_app(app2)
        for audit in (audit1, audit2):
            monkeypatch.setattr(audit, "setup_db", lambda: None)
            monkeypatch.setattr(audit, "attach_listeners", lambda: None)
            monkeypatch.setattr(audit, "remove_listeners", lambda: None)

        audit1.init_app(app1, db)
        audit2.init_app(app2, db)

        assert app1.extensions["postgresql-audit"] is audit1
        assert app2.extensions["postgresql-audit"] is audit2

    def test_audit_property_schema_resolves_at_compile_time(self, monkeypatch):
        app = _local_app("compile")
        db = SQLAlchemy()
        audit = PostgreSQLAudit(schema_name="audit")

        class Base(db.Model):  # ty: ignore[unsupported-base]
            __abstract__ = True

        class Article(Base, Audit):
            __tablename__ = "compile_article"
            id: Mapped[int] = mapped_column(primary_key=True)

        db.init_app(app)
        monkeypatch.setattr(audit, "setup_db", lambda: None)
        monkeypatch.setattr(audit, "attach_listeners", lambda: None)
        audit.init_app(app, db)

        dialect = postgresql.dialect()
        prop = sa.inspect(Article).attrs["__audit_relid__"]
        assert "audit.get_table_relid" in str(prop.expression.compile(dialect=dialect))

        core.inject_model_metadata([Article], schema="other")
        assert "other.get_table_relid" in str(prop.expression.compile(dialect=dialect))

    def test_attach_listeners_is_idempotent_across_databases(self, monkeypatch):
        app1 = _local_app("first")
        app2 = _local_app("second")
        db1 = SQLAlchemy()
        db2 = SQLAlchemy()
        audit = PostgreSQLAudit()

        class Base1(db1.Model):  # ty: ignore[unsupported-base]
            __abstract__ = True

        class Base2(db2.Model):  # ty: ignore[unsupported-base]
            __abstract__ = True

        class FirstArticle(Base1, Audit):
            __tablename__ = "listener_first"
            id: Mapped[int] = mapped_column(primary_key=True)

        class SecondArticle(Base2, Audit):
            __tablename__ = "listener_second"
            id: Mapped[int] = mapped_column(primary_key=True)

        db1.init_app(app1)
        db2.init_app(app2)
        calls = []
        original_listen = core.event.listen

        def tracking_listen(target, identifier, fn, *args, **kwargs):
            calls.append((identifier, fn))
            return original_listen(target, identifier, fn, *args, **kwargs)

        monkeypatch.setattr(audit, "setup_db", lambda: None)
        monkeypatch.setattr(core.event, "listen", tracking_listen)
        try:
            audit.init_app(app1, db1)
            audit.init_app(app2, db2)
            assert len([c for c in calls if c[1] == audit.receive_before_flush]) == 1
            assert core.event.contains(
                orm.Session, "before_flush", audit.receive_before_flush
            )
        finally:
            audit.remove_listeners()

    def test_setup_db_registers_consistent_entities_and_one_comparator(
        self, monkeypatch
    ):
        app1 = _local_app("setup")
        app2 = _local_app("setup2")
        db = SQLAlchemy()
        audit = PostgreSQLAudit(schema_name="audit")
        original_entities = alembic_registry._entities.copy()

        class Base(db.Model):  # ty: ignore[unsupported-base]
            __abstract__ = True

        class Article(Base, Audit):
            __tablename__ = "setup_article"
            id: Mapped[int] = mapped_column(primary_key=True)

        db.init_app(app1)
        db.init_app(app2)
        monkeypatch.setattr(audit, "attach_listeners", lambda: None)

        def comparator_count() -> int:
            return sum(len(entries) for entries in comparators._registry.values())

        before = comparator_count()
        try:
            audit.init_app(app1, db)
            assert audit.Activity.__table__.schema == "audit"
            assert audit.Transaction.__table__.schema == "audit"
            assert comparator_count() == before

            triggers = [
                entity
                for entity in audit.pg_audit_entities
                if isinstance(entity, PGTrigger)
            ]
            assert triggers
            for trigger in triggers:
                assert "audit.get_setting" in trigger.definition
                assert "audit.create_activity" in trigger.definition

            functions = [
                entity
                for entity in audit.pg_audit_entities
                if isinstance(entity, PGFunction)
            ]
            assert any(
                "audit.get_table_relid" in entity.identity for entity in functions
            )
            assert any(
                "audit.get_table_relid" in identity
                for identity in alembic_registry._entities
            )

            audit.init_app(app2, db)
            assert comparator_count() == before
        finally:
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)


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
                "audit_trigger_truncate",
            }
            registered = {
                identity
                for identity in alembic_registry._entities
                if "late_article" in identity
            }
            assert len(registered) == 4
        finally:
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)

    def test_non_public_table_schema_late_model(self, monkeypatch):
        app = _local_app("late-schema")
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

            class SchemaArticle(Base, Audit):
                __tablename__ = "schema_late_article"
                __table_args__ = {"schema": "probe_other"}  # noqa: RUF012
                id: Mapped[int] = mapped_column(primary_key=True)

            assert SchemaArticle.__audit_schema__ == "audit"
            prop = sa.inspect(SchemaArticle).attrs["__audit_relid__"]
            compiled = str(
                prop.expression.compile(
                    dialect=postgresql.dialect(),
                    compile_kwargs={"literal_binds": True},
                )
            )
            assert "probe_other" in compiled

            triggers = [
                entity
                for entity in audit.pg_audit_entities
                if isinstance(entity, PGTrigger)
                and "schema_late_article" in entity.identity
            ]
            assert len(triggers) == 4
            assert all(trigger.schema == "probe_other" for trigger in triggers)
        finally:
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)

    def test_single_table_subclass_defined_after_init_app(self, monkeypatch):
        app = _local_app("late-sti")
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

            class EarlyArticle(Base, Audit):
                __tablename__ = "late_sti_parent"
                id: Mapped[int] = mapped_column(primary_key=True)
                kind: Mapped[str] = mapped_column()
                __mapper_args__ = {  # noqa: RUF012
                    "polymorphic_identity": "early",
                    "polymorphic_on": "kind",
                }

            class LateSTI(EarlyArticle):
                __mapper_args__ = {"polymorphic_identity": "late-sti"}  # noqa: RUF012

            assert LateSTI.__audit_schema__ == "audit"
            prop = sa.inspect(LateSTI).attrs["__audit_relid__"]
            compiled = str(
                prop.expression.compile(
                    dialect=postgresql.dialect(),
                    compile_kwargs={"literal_binds": True},
                )
            )
            assert "late_sti_parent" in compiled
            triggers = [
                entity
                for entity in audit.pg_audit_entities
                if isinstance(entity, PGTrigger)
                and "late_sti_parent" in entity.identity
            ]
            assert len(triggers) == 4
        finally:
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)

    def test_joined_table_subclass_defined_after_init_app(self, monkeypatch):
        app = _local_app("late-joined")
        db = SQLAlchemy()
        audit = PostgreSQLAudit(schema_name="audit")
        monkeypatch.setattr(audit, "setup_db", lambda: None)
        monkeypatch.setattr(audit, "attach_listeners", lambda: None)
        original_entities = alembic_registry._entities.copy()

        try:

            class Base(db.Model):  # ty: ignore[unsupported-base]
                __abstract__ = True

            class EarlyParent(Base, Audit):
                __tablename__ = "late_joined_parent"
                id: Mapped[int] = mapped_column(primary_key=True)
                kind: Mapped[str] = mapped_column()
                __mapper_args__ = {  # noqa: RUF012
                    "polymorphic_identity": "early",
                    "polymorphic_on": "kind",
                }

            db.init_app(app)
            audit.init_app(app, db)

            class LateChild(EarlyParent):
                __tablename__ = "late_joined_child"
                id: Mapped[int] = mapped_column(
                    sa.ForeignKey("late_joined_parent.id"), primary_key=True
                )
                __mapper_args__ = {"polymorphic_identity": "late-child"}  # noqa: RUF012

            assert LateChild.__audit_schema__ == "audit"
            child_sql = str(
                sa.inspect(LateChild)
                .attrs["__audit_relid__"]
                .expression.compile(
                    dialect=postgresql.dialect(),
                    compile_kwargs={"literal_binds": True},
                )
            )
            assert "late_joined_child" in child_sql
            triggers = [
                entity
                for entity in audit.pg_audit_entities
                if isinstance(entity, PGTrigger)
                and "late_joined_child" in entity.identity
            ]
            assert len(triggers) == 4
        finally:
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)

    def test_late_sti_parent_can_exclude_subclass_column(self, monkeypatch):
        app = _local_app("late-sti-exclude")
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

            class EarlyArticle(Base, Audit):
                __tablename__ = "late_sti_exclude_parent"
                __audit_args__: ClassVar[dict[str, list[str]]] = {
                    "exclude": ["api_secret"]
                }
                id: Mapped[int] = mapped_column(primary_key=True)
                kind: Mapped[str] = mapped_column()
                name: Mapped[str | None]
                __mapper_args__ = {  # noqa: RUF012
                    "polymorphic_identity": "early",
                    "polymorphic_on": "kind",
                }

            class LateSTI(EarlyArticle):
                api_secret: Mapped[str | None]
                __mapper_args__ = {"polymorphic_identity": "late-sti"}  # noqa: RUF012

            assert LateSTI.__audit_schema__ == "audit"
            triggers = [
                entity
                for entity in audit.pg_audit_entities
                if isinstance(entity, PGTrigger)
                and "late_sti_exclude_parent" in entity.identity
            ]
            assert len(triggers) == 4
            row_triggers = [
                t for t in triggers if t.signature != "audit_trigger_truncate"
            ]
            assert len(row_triggers) == 3
            assert all(
                "'{api_secret}'" in trigger.definition for trigger in row_triggers
            )
            from .app import audit as global_audit

            engine = sa.create_engine("sqlite://")
            LateSTI.__table__.create(engine)
            global_audit.remove_listeners()
            try:
                with orm.Session(engine) as session:
                    child = LateSTI(
                        id=1, kind="late-sti", name="child", api_secret="secret"
                    )
                    session.add(child)
                    assert core.is_session_modified(session) is True
                    session.flush()
                    child.api_secret = "changed-secret"
                    assert core.is_session_modified(session) is False
                    child.name = "renamed"
                    assert core.is_session_modified(session) is True
            finally:
                global_audit.attach_listeners()
        finally:
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)

    def test_sti_parent_before_init_app_can_exclude_later_subclass_column(
        self, monkeypatch
    ):
        app = _local_app("pre-init-sti-exclude")
        db = SQLAlchemy()
        audit = PostgreSQLAudit(schema_name="audit")
        monkeypatch.setattr(audit, "setup_db", audit.register_triggers)
        monkeypatch.setattr(audit, "attach_listeners", lambda: None)

        class Base(db.Model):  # ty: ignore[unsupported-base]
            __abstract__ = True

        class EarlyArticle(Base, Audit):
            __tablename__ = "pre_init_sti_exclude_parent"
            __audit_args__: ClassVar[dict[str, list[str]]] = {"exclude": ["api_secret"]}
            id: Mapped[int] = mapped_column(primary_key=True)
            kind: Mapped[str] = mapped_column()
            __mapper_args__ = {  # noqa: RUF012
                "polymorphic_identity": "early",
                "polymorphic_on": "kind",
            }

        db.init_app(app)
        audit.init_app(app, db)

        class LateSTI(EarlyArticle):
            api_secret: Mapped[str | None]
            __mapper_args__ = {"polymorphic_identity": "late-sti"}  # noqa: RUF012

        orm.configure_mappers()
        triggers = [
            entity
            for entity in audit.pg_audit_entities
            if isinstance(entity, PGTrigger)
            and "pre_init_sti_exclude_parent" in entity.identity
        ]
        assert len(triggers) == 4
        row_triggers = [t for t in triggers if t.signature != "audit_trigger_truncate"]
        assert len(row_triggers) == 3
        assert all("'{api_secret}'" in trigger.definition for trigger in row_triggers)

    def test_late_model_invalid_exclude_column_fails_when_configured(self, monkeypatch):
        app = _local_app("late-invalid-exclude")
        db = SQLAlchemy()
        audit = PostgreSQLAudit(schema_name="audit")
        monkeypatch.setattr(audit, "setup_db", lambda: None)
        monkeypatch.setattr(audit, "attach_listeners", lambda: None)
        original_entities = alembic_registry._entities.copy()
        late_article = None
        try:

            class Base(db.Model):  # ty: ignore[unsupported-base]
                __abstract__ = True

            db.init_app(app)
            audit.init_app(app, db)

            class LateArticle(Base, Audit):
                __tablename__ = "late_invalid_exclude_article"
                __audit_args__: ClassVar[dict[str, list[str]]] = {
                    "exclude": ["missing_column"]
                }
                id: Mapped[int] = mapped_column(primary_key=True)

            class ValidArticle(Base, Audit):
                __tablename__ = "late_valid_article"
                id: Mapped[int] = mapped_column(primary_key=True)

            late_article = LateArticle
            with pytest.raises(ImproperlyConfigured, match="missing_column"):
                orm.configure_mappers()
            orm.configure_mappers()
            with orm.Session() as session:
                session.add(LateArticle(id=1))
                with pytest.raises(ImproperlyConfigured, match="missing_column"):
                    core.is_session_modified(session)
                inserted = []
                monkeypatch.setattr(
                    audit, "insert_transaction", lambda _session: inserted.append(True)
                )
                execute_state = SimpleNamespace(
                    is_insert=False,
                    is_update=True,
                    is_delete=False,
                    all_mappers=(sa.inspect(LateArticle),),
                    session=session,
                )
                with pytest.raises(ImproperlyConfigured, match="missing_column"):
                    audit.receive_do_orm_execute(cast(Any, execute_state))
                assert inserted == []
            with pytest.raises(ImproperlyConfigured, match="missing_column"):
                core.is_session_modified(
                    cast(
                        Any,
                        SimpleNamespace(
                            new=[ValidArticle(id=2)],
                            deleted=[],
                            dirty=[LateArticle(id=3)],
                        ),
                    )
                )
        finally:
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            if late_article is not None:
                audit.pg_audit_classes.discard(late_article)
                core._registry_audits.pop(late_article.registry, None)
                core._audit_args_validation_cache.pop(late_article, None)


class TestAuditExpressionCaching:
    def test_direct_expression_cache_key_tracks_schema(self):
        # ORM statement cache keys are keyed on mappers; this covers direct
        # expression use only.
        class Base(DeclarativeBase):
            pass

        class CachedArticle(Base, Audit):
            __tablename__ = "cached_article"
            id: Mapped[int] = mapped_column(primary_key=True)

        core.inject_model_metadata([CachedArticle], schema="audit")
        expr = sa.inspect(CachedArticle).attrs["__audit_relid__"].expression
        first_key = sa.select(expr)._generate_cache_key()

        core.inject_model_metadata([CachedArticle], schema="other")
        second_key = sa.select(expr)._generate_cache_key()

        assert first_key is not None
        assert second_key is not None
        assert first_key != second_key


class TestComparatorMetadataLookup:
    def test_falls_back_to_matching_table_metadata(self, monkeypatch):
        from types import SimpleNamespace
        from weakref import WeakKeyDictionary, ref

        from alembic.operations import ops

        from flask_postgresql_audit.alembic import setup as setup_module
        from flask_postgresql_audit.alembic.schema import SchemaCreate

        app = _local_app("comparator")
        db = SQLAlchemy()
        audit = PostgreSQLAudit(schema_name="audit")
        original_entities = alembic_registry._entities.copy()

        class Base(db.Model):  # ty: ignore[unsupported-base]
            __abstract__ = True

        class Article(Base, Audit):
            __tablename__ = "comparator_article"
            id: Mapped[int] = mapped_column(primary_key=True)

        class FakeConnection:
            def scalar(self, statement, params):
                return False

        db.init_app(app)
        metadata_audits = WeakKeyDictionary()
        monkeypatch.setattr(setup_module, "_metadata_audits", metadata_audits)
        monkeypatch.setattr(audit, "attach_listeners", lambda: None)
        monkeypatch.setattr(
            setup_module, "legacy_constraint_op", lambda connection, schema: None
        )
        monkeypatch.setattr(
            setup_module,
            "get_blind_migration_op",
            lambda entity, connection, cache=None: None,
        )
        try:
            audit.init_app(app, db)
            decoy = TestComparatorFallbackRegressions._FakeAudit("decoy")
            metadata_audits[decoy.Base.metadata] = ref(decoy)
            copied_metadata = sa.MetaData()
            audit.Activity.__table__.to_metadata(copied_metadata)
            audit.Transaction.__table__.to_metadata(copied_metadata)
            context = SimpleNamespace(
                metadata=copied_metadata,
                connection=FakeConnection(),
                opts={},
            )
            upgrade_ops = ops.UpgradeOps(ops=[])

            setup_module.compare_audit_schema(cast(Any, context), upgrade_ops, set())

            assert len(upgrade_ops.ops) == 1
            assert isinstance(upgrade_ops.ops[0], SchemaCreate)
            assert upgrade_ops.ops[0].schema_name == "audit"
        finally:
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)


class TestFailedFirstInit:
    def test_invalid_actor_cls_leaves_audit_untouched(self):
        app = _local_app("invalid-actor")
        db = SQLAlchemy()
        audit = PostgreSQLAudit(actor_cls="MissingActorClass")

        class Base(db.Model):  # ty: ignore[unsupported-base]
            __abstract__ = True

        class Article(Base, Audit):
            __tablename__ = "invalid_actor_article"
            id: Mapped[int] = mapped_column(primary_key=True)

        db.init_app(app)
        with pytest.raises(ImproperlyConfigured):
            audit.init_app(app, db)

        assert not hasattr(audit, "Base")
        assert "postgresql-audit" not in app.extensions


class TestComparatorFallbackRegressions:
    class _FakeAudit:
        def __init__(self, schema_name: str):
            metadata = sa.MetaData()
            self.Base = type("Base", (), {"metadata": metadata})
            self.Activity = type(
                "Activity",
                (),
                {
                    "__table__": sa.Table(
                        "pga_activity",
                        metadata,
                        sa.Column("id", sa.Integer, primary_key=True),
                        schema=schema_name,
                    )
                },
            )
            self.Transaction = type(
                "Transaction",
                (),
                {
                    "__table__": sa.Table(
                        "pga_transaction",
                        metadata,
                        sa.Column("id", sa.Integer, primary_key=True),
                        schema=schema_name,
                    )
                },
            )
            self.context = {"schema_name": schema_name}
            self.pg_audit_entities = set()

    def _install(self, monkeypatch, *audits):
        from weakref import WeakKeyDictionary, ref

        from flask_postgresql_audit.alembic import setup as setup_module

        registry_map: WeakKeyDictionary[sa.MetaData, Any] = WeakKeyDictionary()
        for audit in audits:
            registry_map[audit.Base.metadata] = ref(audit)
        monkeypatch.setattr(setup_module, "_metadata_audits", registry_map)
        monkeypatch.setattr(
            setup_module, "legacy_constraint_op", lambda connection, schema: None
        )
        monkeypatch.setattr(
            setup_module,
            "get_blind_migration_op",
            lambda entity, connection, cache=None: None,
        )
        return setup_module

    def _run_comparator(self, setup_module, target_metadata, connection):
        from types import SimpleNamespace

        from alembic.operations import ops

        upgrade_ops = ops.UpgradeOps(ops=[])
        context = SimpleNamespace(
            metadata=target_metadata,
            connection=connection,
            opts={},
        )
        setup_module.compare_audit_schema(cast(Any, context), upgrade_ops, set())
        return upgrade_ops.ops

    def _fake_connection(self, schema_exists: bool = False):
        class FakeConnection:
            def scalar(self, statement, params):
                return schema_exists

        return FakeConnection()

    def test_unrelated_metadata_with_two_audits_emits_nothing(self, monkeypatch):
        first = self._FakeAudit("schema_a")
        second = self._FakeAudit("schema_b")
        setup_module = self._install(monkeypatch, first, second)

        operations = self._run_comparator(
            setup_module, sa.MetaData(), self._fake_connection()
        )

        assert operations == []

    def test_ambiguous_matching_metadata_emits_nothing(self, monkeypatch, caplog):
        first = self._FakeAudit("schema_same")
        second = self._FakeAudit("schema_same")
        setup_module = self._install(monkeypatch, first, second)
        copied = sa.MetaData()
        first.Activity.__table__.to_metadata(copied)
        first.Transaction.__table__.to_metadata(copied)

        with caplog.at_level(logging.WARNING, logger="pg_audit.setup"):
            operations = self._run_comparator(
                setup_module, copied, self._fake_connection()
            )

        assert operations == []
        assert "Ambiguous or unknown target metadata" in caplog.text

    def test_activity_only_copy_with_two_audits_emits_nothing(self, monkeypatch):
        first = self._FakeAudit("schema_one")
        second = self._FakeAudit("schema_two")
        setup_module = self._install(monkeypatch, first, second)
        copied = sa.MetaData()
        first.Activity.__table__.to_metadata(copied)

        operations = self._run_comparator(setup_module, copied, self._fake_connection())

        assert operations == []

    def test_no_registered_audits_emits_nothing_without_warning(
        self, monkeypatch, caplog
    ):
        setup_module = self._install(monkeypatch)

        with caplog.at_level(logging.WARNING, logger="pg_audit.setup"):
            operations = self._run_comparator(
                setup_module, sa.MetaData(), self._fake_connection()
            )

        assert operations == []
        assert caplog.text == ""

    def test_single_registered_audit_ignores_unrelated_metadata(
        self, monkeypatch, caplog
    ):
        solo = self._FakeAudit("schema_solo")
        setup_module = self._install(monkeypatch, solo)

        with caplog.at_level(logging.DEBUG, logger="pg_audit.setup"):
            operations = self._run_comparator(
                setup_module, sa.MetaData(), self._fake_connection()
            )

        assert operations == []
        assert "Ambiguous" not in caplog.text

    def test_single_registered_audit_matches_activity_only_copy(
        self, monkeypatch, caplog
    ):
        from flask_postgresql_audit.alembic.schema import SchemaCreate

        solo = self._FakeAudit("schema_solo")
        setup_module = self._install(monkeypatch, solo)
        copied = sa.MetaData()
        solo.Activity.__table__.to_metadata(copied)

        with caplog.at_level(logging.DEBUG, logger="pg_audit.setup"):
            operations = self._run_comparator(
                setup_module, copied, self._fake_connection()
            )

        assert len(operations) == 1
        assert isinstance(operations[0], SchemaCreate)
        assert operations[0].schema_name == "schema_solo"
        assert "using the only registered PostgreSQLAudit" in caplog.text
        assert "Ambiguous" not in caplog.text
