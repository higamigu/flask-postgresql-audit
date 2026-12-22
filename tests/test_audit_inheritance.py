"""Audit configuration, activity and row keys of models that use inheritance."""

from typing import Any

import pytest
import sqlalchemy as sa
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import orm
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from flask_postgresql_audit import Audit, PostgreSQLAudit, core
from flask_postgresql_audit.core import ImproperlyConfigured
from tests.app import JtiChild, JtiParent, audit, db


def models(parent_exclude=(), child: dict[str, Any] | None = None, *, kind: str):
    """Return a parent and a child class using the given kind of inheritance."""

    class Base(DeclarativeBase):
        pass

    class Parent(Base, Audit):
        __tablename__ = "parent"
        __audit_args__ = {"exclude": list(parent_exclude)}  # noqa: RUF012
        id: Mapped[int] = mapped_column(primary_key=True)
        type: Mapped[str | None]
        secret: Mapped[str | None]
        if kind != "concrete":
            __mapper_args__ = {
                "polymorphic_on": "type",
                "polymorphic_identity": "parent",
            }

    namespace: dict[str, Any] = {
        "own": mapped_column(sa.String, nullable=True),
        "__mapper_args__": {"polymorphic_identity": "child"},
    }
    if kind == "joined":
        namespace["__tablename__"] = "child"
        namespace["id"] = mapped_column(sa.ForeignKey("parent.id"), primary_key=True)
    if kind == "concrete":
        namespace["__tablename__"] = "child"
        namespace["id"] = mapped_column(sa.Integer, primary_key=True)
        namespace["__mapper_args__"] = {"concrete": True}
    Child = type("Child", (Parent,), {**namespace, **(child or {})})
    return Parent, Child


def exclude(*columns: str) -> dict[str, Any]:
    return {"__audit_args__": {"exclude": list(columns)}}


def _changed(model: type[Any], **changes: Any):
    """Return a clean persistent instance with the given changes."""
    obj = model(id=1)
    orm.make_transient_to_detached(obj)
    for attribute in sa.inspect(model).column_attrs:
        if attribute.key not in ("id", "__audit_relid__", "__audit_rowkey__"):
            orm.attributes.set_committed_value(obj, attribute.key, None)
    for name, value in changes.items():
        setattr(obj, name, value)
    return obj


class TestConcreteTables:
    def test_exclude_accepts_only_columns_of_its_own_table(self):
        _, child = models(child=exclude("secret"), kind="concrete")
        with pytest.raises(ImproperlyConfigured, match="unknown.*secret"):
            core._validate_audit_args(child)

    def test_inherited_exclude_may_name_parent_columns(self):
        _, child = models(["secret"], kind="concrete")
        assert core._validate_audit_args(child) == ["secret"]

    def test_child_of_a_concrete_child_stops_at_the_concrete_table(self):
        _, child = models(kind="concrete")

        namespace = {
            "__tablename__": "grandchild",
            "id": mapped_column(sa.ForeignKey("child.id"), primary_key=True),
        }
        mapper = sa.inspect(type("Grandchild", (child,), namespace))
        tables = [m.local_table for m in core._mapper_inheritance_chain(mapper)]
        assert tables == [mapper.local_table, sa.inspect(child).local_table]

    @pytest.mark.parametrize("instance", [True, False])
    def test_fetch_activity_ignores_the_parent_table(self, instance):
        _, child = models(kind="concrete")
        target = _changed(child) if instance else child
        statement = audit.fetch_activity(target).whereclause
        sql = str(
            statement.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        assert "'child'" in sql
        assert "'parent'" not in sql


@pytest.mark.usefixtures("test_client")
class TestDeferredProperties:
    @pytest.mark.parametrize(
        "options",
        [{}, {"flat": True}, {"aliased": True}],
        ids=["joined", "flat", "aliased"],
    )
    def test_with_polymorphic(self, options):
        db.session.add(JtiChild(id=7001, name="n", extra="e"))
        db.session.commit()
        db.session.expunge_all()

        entity = orm.with_polymorphic(JtiParent, "*", **options)
        statement = (
            sa.select(entity)
            .where(entity.id == 7001)
            .options(orm.undefer_group("__audit__"))
        )
        child = db.session.scalars(statement).one()
        assert isinstance(child, JtiChild)
        assert child.__dict__["__audit_rowkey__"] == ["7001"]
        table = db.session.scalar(
            sa.text("SELECT CAST(CAST(:relid AS oid) AS regclass)::text"),
            {"relid": child.__dict__["__audit_relid__"]},
        )
        assert table in ("jti_parent", "jti_child")


def test_init_app_keeps_auditing_switched_off():
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = db.engine.url
    local_db = SQLAlchemy()
    local_db.init_app(app)
    local_audit = PostgreSQLAudit()
    audit.pg_audit_enabled = False
    try:
        local_audit.init_app(app, local_db)
        assert audit.pg_audit_enabled is False
    finally:
        audit.pg_audit_enabled = True
        local_audit.remove_listeners()
