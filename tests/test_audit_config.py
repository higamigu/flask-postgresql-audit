import warnings
from types import MappingProxyType
from typing import Any, ClassVar, cast

import pytest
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


class TestAuditArgsValidation:
    def _model(self, audit_args):
        class Base(DeclarativeBase):
            pass

        class Model(Base, Audit):
            __tablename__ = "audit_args_validation"
            __audit_args__ = audit_args
            id: Mapped[int] = mapped_column(primary_key=True)
            password: Mapped[str | None] = mapped_column("password_hash")

        orm.configure_mappers()
        return Model

    @pytest.mark.parametrize(
        ("audit_args", "match"),
        [
            ({"exclud": ["password_hash"]}, "unsupported.*exclud"),
            ({"exclude": "password_hash"}, "exclude.*iterable"),
            ({"exclude": None}, "exclude.*iterable"),
            ({"exclude": [1]}, "exclude.*strings"),
            ({"exclude": {1, "password_hash"}}, "exclude.*strings"),
            ({"exclude": ["passwrd"]}, "unknown.*passwrd"),
            ({"exclude": ["password"]}, "unknown.*password"),
        ],
    )
    def test_invalid_audit_args_raise(self, audit_args, match):
        from flask_postgresql_audit.alembic import setup as alembic_setup

        model = self._model(audit_args)
        audit = PostgreSQLAudit(schema_name="public")
        with pytest.raises(core.ImproperlyConfigured, match=match):
            alembic_setup._trigger_entities_for_model(audit, model)

    def test_is_object_modified_validates_audit_args(self):
        model = self._model({"exclud": ["password_hash"]})
        obj = model(id=1, password="secret")
        with pytest.raises(core.ImproperlyConfigured, match="unsupported.*exclud"):
            core.is_object_modified(obj)

    def test_exclude_accepts_database_column_name(self):
        from flask_postgresql_audit.alembic import setup as alembic_setup

        model = self._model({"exclude": ["password_hash"]})
        audit = PostgreSQLAudit(schema_name="public")
        triggers = alembic_setup._trigger_entities_for_model(audit, model)
        assert len(triggers) == 4
        row_triggers = [t for t in triggers if t.signature != "audit_trigger_truncate"]
        assert len(row_triggers) == 3
        assert all(
            "'{password_hash}'" in trigger.definition for trigger in row_triggers
        )

    @pytest.mark.parametrize("type_", [set, frozenset])
    def test_exclude_as_a_set_has_a_stable_order(self, type_):
        """The order of a set of strings differs between Python processes."""
        names = [f"column_{letter}" for letter in "abcdefghij"]

        model = self._model({"exclude": type_(names)})

        assert core._validate_audit_args(model, check_columns=False) == names

    @pytest.mark.parametrize("type_", [list, tuple])
    def test_exclude_as_a_sequence_keeps_its_order(self, type_):
        """Another order would propose a migration."""
        model = self._model({"exclude": type_(["password_hash", "id"])})

        columns = core._validate_audit_args(model, check_columns=False)

        assert columns == ["password_hash", "id"]

    def test_exclude_rejects_one_shot_iterator(self):
        model = self._model({"exclude": iter(["password_hash"])})
        with pytest.raises(core.ImproperlyConfigured, match="iterator"):
            core._validate_audit_args(model)

    def test_exclude_accepts_non_dict_mapping_with_sequence(self):
        model = self._model(MappingProxyType({"exclude": ("password_hash",)}))
        assert core._validate_audit_args(model) == ["password_hash"]
        assert core._validate_audit_args(model) == ["password_hash"]

    def test_child_copy_of_iterator_exclude_raises_improperly_configured(self):
        model = self._model({"exclude": iter(["password_hash"])})

        class Child(model):  # type: ignore[misc, valid-type]
            pass

        with pytest.raises(core.ImproperlyConfigured, match="iterator"):
            core._validate_audit_args(Child)

    def test_exclude_uses_database_column_name_when_key_differs(self):
        from flask_postgresql_audit.alembic import setup as alembic_setup

        class Base(DeclarativeBase):
            pass

        class Model(Base, Audit):
            __tablename__ = "audit_args_key_name"
            __audit_args__: ClassVar[dict[str, list[str]]] = {"exclude": ["secret_db"]}
            id = sa.Column(sa.Integer, primary_key=True)
            secret = sa.Column("secret_db", sa.String, key="secret")

        orm.configure_mappers()
        audit = PostgreSQLAudit(schema_name="public")
        triggers = alembic_setup._trigger_entities_for_model(audit, Model)
        row_triggers = [t for t in triggers if t.signature != "audit_trigger_truncate"]
        assert len(row_triggers) == 3
        assert all("'{secret_db}'" in trigger.definition for trigger in row_triggers)

        Model.__audit_args__ = {"exclude": ["secret"]}
        with pytest.raises(core.ImproperlyConfigured, match="unknown.*secret"):
            alembic_setup._trigger_entities_for_model(audit, Model)

    def test_compare_audit_schema_validates_audit_args(self, monkeypatch):
        from types import SimpleNamespace
        from weakref import WeakKeyDictionary, ref

        from alembic.operations import ops

        from flask_postgresql_audit.alembic import setup as alembic_setup

        class FakeAudit:
            Base: Any
            pg_audit_classes: set[type[Audit]]

        model = self._model({"exclude": ["passwrd"]})
        audit = FakeAudit()
        audit.Base = SimpleNamespace(metadata=model.metadata)
        audit.pg_audit_classes = {model}
        metadata_audits = WeakKeyDictionary()
        metadata_audits[model.metadata] = ref(audit)
        monkeypatch.setattr(alembic_setup, "_metadata_audits", metadata_audits)
        context = SimpleNamespace(
            metadata=model.metadata,
            opts={},
            connection=None,
        )
        with pytest.raises(core.ImproperlyConfigured, match="passwrd"):
            alembic_setup.compare_audit_schema(
                cast(Any, context),
                ops.UpgradeOps(ops=[]),
                set(),
            )

    def test_joined_child_inherits_and_validates_parent_exclude(self):
        class Base(DeclarativeBase):
            pass

        class Parent(Base, Audit):
            __tablename__ = "audit_args_parent"
            __audit_args__: ClassVar[dict[str, list[str]]] = {"exclude": ["secret"]}
            id: Mapped[int] = mapped_column(primary_key=True)
            kind: Mapped[str] = mapped_column()
            secret: Mapped[str | None]
            __mapper_args__ = {  # noqa: RUF012
                "polymorphic_identity": "parent",
                "polymorphic_on": "kind",
            }

        class Child(Parent):
            __tablename__ = "audit_args_child"
            id: Mapped[int] = mapped_column(
                sa.ForeignKey("audit_args_parent.id"), primary_key=True
            )
            extra: Mapped[str | None]
            __mapper_args__ = {"polymorphic_identity": "child"}  # noqa: RUF012

        orm.configure_mappers()
        assert core._validate_audit_args(Child, sa.inspect(Child)) == ["secret"]
