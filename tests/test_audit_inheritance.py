"""Audit configuration, activity and row keys of models that use inheritance."""

from typing import Any

import pytest
import sqlalchemy as sa
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import orm
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.declarative import AbstractConcreteBase, ConcreteBase
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from flask_postgresql_audit import Audit, PostgreSQLAudit, core
from flask_postgresql_audit.core import ImproperlyConfigured
from tests.app import JtiChild, JtiParent, audit, db
from tests.migration_project import migration_project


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


class TestExclude:
    @pytest.mark.parametrize("kind", ["single", "joined"])
    def test_column_audited_by_the_table_owner_is_rejected(self, kind):
        _, child = models(child=exclude("secret"), kind=kind)
        with pytest.raises(
            ImproperlyConfigured, match=r"Child.*secret.*Parent\.__audit_args__"
        ):
            core._validate_audit_args(child)

    def test_own_column_in_the_shared_table_is_rejected(self):
        _, child = models(child=exclude("own"), kind="single")
        with pytest.raises(ImproperlyConfigured, match=r"own.*Parent\.__audit_args__"):
            core._validate_audit_args(child)

    @pytest.mark.parametrize("kind", ["single", "joined"])
    @pytest.mark.parametrize("child", [{}, exclude("secret")])
    def test_column_excluded_by_the_table_owner_is_accepted(self, kind, child):
        _, model = models(["secret"], child, kind=kind)
        assert core._validate_audit_args(model) == ["secret"]
        assert not core.is_object_modified(_changed(model, secret="new"))
        assert core.is_object_modified(_changed(model, own="new"))

    def test_joined_child_excludes_its_own_columns(self):
        _, child = models(child=exclude("own", "id"), kind="joined")
        assert core._validate_audit_args(child) == ["own", "id"]
        assert not core.is_object_modified(_changed(child, own="new"))
        assert core.is_object_modified(_changed(child, secret="new"))
        # The parent table still audits its own "id".
        assert core.is_object_modified(_changed(child, id=2))

    def test_child_cannot_audit_what_the_table_owner_excludes(self):
        """The owner's trigger decides, so flush detection must agree with it."""
        _, child = models(["secret"], exclude(), kind="single")
        assert not core.is_object_modified(_changed(child, secret="new"))

    def test_columns_of_an_unaudited_parent_table_can_be_excluded(self):
        class Base(DeclarativeBase):
            pass

        class Plain(Base):
            __tablename__ = "plain"
            id: Mapped[int] = mapped_column(primary_key=True)
            secret: Mapped[str | None]

        class Child(Plain, Audit):
            __tablename__ = "child"
            __audit_args__ = {"exclude": ["secret"]}  # noqa: RUF012
            id: Mapped[int] = mapped_column(sa.ForeignKey(Plain.id), primary_key=True)

        assert core._validate_audit_args(Child) == ["secret"]
        assert not core.is_object_modified(_changed(Child, secret="new"))

    def test_startup_reports_a_conflicting_exclude(self):
        app = Flask(__name__)
        app.config["SQLALCHEMY_DATABASE_URI"] = db.engine.url
        local_db = SQLAlchemy()
        local_db.init_app(app)

        class Parent(local_db.Model, Audit):  # ty: ignore[unsupported-base]
            __tablename__ = "conflict_parent"
            id: Mapped[int] = mapped_column(primary_key=True)
            secret: Mapped[str | None]

        class Child(Parent):
            __audit_args__ = {"exclude": ["secret"]}  # noqa: RUF012

        local_audit = PostgreSQLAudit(schema_name="public")
        try:
            with pytest.raises(ImproperlyConfigured, match="Child"):
                local_audit.init_app(app, local_db)
                orm.configure_mappers()
        finally:
            local_audit.remove_listeners()
            core._registry_audits.pop(sa.inspect(Parent).registry, None)


class TestSingleTableOfAnUnauditedClass:
    """The class that owns a table decides whether it has triggers."""

    @staticmethod
    def base():
        class Base(DeclarativeBase):
            pass

        class Plain(Base):
            __tablename__ = "plain"
            id: Mapped[int] = mapped_column(primary_key=True)
            kind: Mapped[str]
            __mapper_args__ = {  # noqa: RUF012
                "polymorphic_on": "kind",
                "polymorphic_identity": "plain",
            }

        return Plain

    def test_audited_subclass_is_rejected(self):
        class Sub(self.base(), Audit):
            __mapper_args__ = {"polymorphic_identity": "sub"}  # noqa: RUF012

        with pytest.raises(
            ImproperlyConfigured, match=r"Sub .*'plain'.*Plain.*Add Audit to Plain"
        ):
            core._validate_audit_args(Sub)

    def test_audited_subclass_of_an_unaudited_subclass_names_the_owner(self):
        class Middle(self.base()):
            __mapper_args__ = {"polymorphic_identity": "middle"}  # noqa: RUF012

        class Sub(Middle, Audit):
            __mapper_args__ = {"polymorphic_identity": "sub"}  # noqa: RUF012

        with pytest.raises(ImproperlyConfigured, match="Add Audit to Plain"):
            core._validate_audit_args(Sub)

    def test_audited_joined_subclass_is_accepted(self):
        Plain = self.base()

        class Child(Plain, Audit):
            __tablename__ = "child"
            id: Mapped[int] = mapped_column(sa.ForeignKey(Plain.id), primary_key=True)
            __mapper_args__ = {"polymorphic_identity": "child"}  # noqa: RUF012

        assert core._validate_audit_args(Child) == []

    def test_table_that_another_class_audits_is_accepted(self):
        """Its triggers record the rows of all classes."""
        Plain = self.base()

        class Sub(Plain, Audit):
            __mapper_args__ = {"polymorphic_identity": "sub"}  # noqa: RUF012

        type("Mirror", (Plain.__base__, Audit), {"__table__": Plain.__table__})
        assert core._validate_audit_args(Sub) == []

    @pytest.mark.parametrize("late", [False, True], ids=["before", "after"])
    def test_startup_reports_it(self, late):
        """Also for a class that is defined after ``init_app()``."""
        app = Flask(__name__)
        app.config["SQLALCHEMY_DATABASE_URI"] = db.engine.url
        local_db = SQLAlchemy()
        local_db.init_app(app)

        class Plain(local_db.Model):  # ty: ignore[unsupported-base]
            __tablename__ = "unaudited_owner"
            id: Mapped[int] = mapped_column(primary_key=True)
            kind: Mapped[str]
            __mapper_args__ = {  # noqa: RUF012
                "polymorphic_on": "kind",
                "polymorphic_identity": "plain",
            }

        def define():
            return type(
                "Sub",
                (Plain, Audit),
                {"__mapper_args__": {"polymorphic_identity": "sub"}},
            )

        local_audit = PostgreSQLAudit(schema_name="public")
        try:
            with pytest.raises(ImproperlyConfigured, match="Add Audit to Plain"):
                if not late:
                    define()
                local_audit.init_app(app, local_db)
                if late:
                    define()
                orm.configure_mappers()
        finally:
            local_audit.remove_listeners()
            core._registry_audits.pop(sa.inspect(Plain).registry, None)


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

    @pytest.mark.parametrize("kind", ["single", "joined", "concrete"])
    def test_inherited_exclude_below_a_concrete_class(self, kind):
        _, child = models(["secret"], kind="concrete")
        namespace: dict[str, Any] = {}
        if kind != "single":
            foreign_key = [sa.ForeignKey("child.id")] if kind == "joined" else []
            namespace = {
                "__tablename__": "grandchild",
                "id": mapped_column(sa.Integer, *foreign_key, primary_key=True),
            }
        if kind == "concrete":
            namespace["__mapper_args__"] = {"concrete": True}
        grandchild = type("Grandchild", (child,), namespace)
        assert core._validate_audit_args(grandchild) == ["secret"]
        grandchild.__audit_args__ = {"exclude": ["typo"]}
        with pytest.raises(ImproperlyConfigured, match="unknown.*typo"):
            core._validate_audit_args(grandchild)

    def test_changed_columns_ignore_attributes_of_the_parent_only(self):
        _, child = models(kind="concrete")
        obj = child(id=1)
        orm.make_transient_to_detached(obj)
        assert not core.is_object_modified(obj)
        obj.own = "new"
        assert core.is_object_modified(obj)

    def test_changed_columns_of_a_concrete_base_subclass(self):
        class Base(DeclarativeBase):
            pass

        class Parent(ConcreteBase, Base, Audit):
            __tablename__ = "parent"
            __mapper_args__ = {"polymorphic_identity": "parent", "concrete": True}  # noqa: RUF012
            id: Mapped[int] = mapped_column(primary_key=True)
            name: Mapped[str | None]

        class Child(Parent):
            __tablename__ = "child"
            __mapper_args__ = {"polymorphic_identity": "child", "concrete": True}  # noqa: RUF012
            id: Mapped[int] = mapped_column(primary_key=True)
            name: Mapped[str | None]

        orm.configure_mappers()
        for model in (Parent, Child):
            obj = model(id=1)
            orm.make_transient_to_detached(obj)
            assert not core.is_object_modified(obj)
            obj.name = "new"
            assert core.is_object_modified(obj)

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


class TestAbstractConcreteBase:
    """The base is mapped to a union of the tables, but only once all are known."""

    @staticmethod
    def shapes(base: Any, *mixins: type) -> tuple[Any, Any, Any]:
        class Shape(AbstractConcreteBase, base, *mixins):  # ty: ignore[unsupported-base]
            strict_attrs = True
            name = mapped_column(sa.String)

        class Circle(Shape):
            __tablename__ = "circle"
            __mapper_args__ = {"polymorphic_identity": "circle", "concrete": True}  # noqa: RUF012
            id: Mapped[int] = mapped_column(primary_key=True)

        class Square(Shape):
            __tablename__ = "square"
            __mapper_args__ = {"polymorphic_identity": "square", "concrete": True}  # noqa: RUF012
            id: Mapped[int] = mapped_column(primary_key=True)

        return Shape, Circle, Square

    @pytest.mark.parametrize("configured", [True, False])
    @pytest.mark.parametrize("late", [True, False])
    def test_audits_the_tables_of_the_subclasses(self, tmp_path, late, configured):
        own = PostgreSQLAudit(actor_id_getter=lambda: "actor")
        with migration_project(tmp_path / "m", own) as project:
            if late:
                project.init_audit()
            shape, circle, square = self.shapes(project.db.Model, Audit)
            if configured:
                orm.configure_mappers()
            if not late:
                project.init_audit()
            project.revision("1")
            project.upgrade()
            project.check()

            assert project.audit.pg_audit_classes == {circle, square}
            with orm.Session(project.db.engine) as session:
                session.add_all([circle(id=1, name="a"), square(id=1, name="b")])
                session.commit()
                loaded = session.scalars(sa.select(shape).order_by(shape.name)).all()
                assert [type(obj) for obj in loaded] == [circle, square]
                loaded[1].name = "c"
                session.commit()

                fetch = project.audit.fetch_activity
                rows = session.execute(fetch(loaded[1])).all()
                assert [(row.table_name, row.verb) for row in rows] == [
                    ("square", "update"),
                    ("square", "insert"),
                ]
                assert {row.transaction_actor for row in rows} == {"actor"}
                assert len(session.execute(fetch(circle)).all()) == 1
                (key,) = session.scalars(sa.select(square.__audit_rowkey__))
                assert key == ["1"]
                with pytest.raises(TypeError, match="has no table of its own"):
                    fetch(shape)

    @pytest.mark.parametrize("late", [True, False])
    def test_models_that_are_not_audited(self, tmp_path, late):
        with migration_project(tmp_path / "m") as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "item"
                id: Mapped[int] = mapped_column(primary_key=True)

            if late:
                project.init_audit()
            _, circle, _ = self.shapes(project.db.Model)
            if not late:
                project.init_audit()
            project.revision("1")
            project.upgrade()
            assert project.audit.pg_audit_classes == {Item}
            with orm.Session(project.db.engine) as session:
                session.add_all([Item(id=1), circle(id=1)])
                session.commit()
                tables = session.scalars(sa.select(project.audit.Activity.table_name))
                assert tables.all() == ["item"]

    def test_only_one_subclass_is_audited(self, tmp_path):
        with migration_project(tmp_path / "m") as project:
            shape, _, _ = self.shapes(project.db.Model)

            class Triangle(shape, Audit):
                __tablename__ = "triangle"
                __mapper_args__ = {  # noqa: RUF012
                    "polymorphic_identity": "triangle",
                    "concrete": True,
                }
                id: Mapped[int] = mapped_column(primary_key=True)

            project.init_audit()
            project.revision("1")
            project.upgrade()
            assert project.audit.pg_audit_classes == {Triangle}


class TestExcludedProperties:
    def test_setting_an_attribute_that_the_mapper_excludes(self):
        """The attribute still exists on the parent class, so it can be set."""
        parent, child = models(
            child={
                "__mapper_args__": {
                    "polymorphic_identity": "child",
                    "exclude_properties": ["secret"],
                }
            },
            kind="single",
        )
        engine = sa.create_engine("sqlite://")
        parent.metadata.create_all(engine)
        with orm.Session(engine) as session:
            session.add(child(id=1))
            session.commit()
            instance = session.get_one(child, 1)

            instance.secret = "ignored"
            assert not core.is_object_modified(instance)
            session.commit()

            instance.secret = "ignored"
            instance.own = "changed"
            assert {c.name for c in core.get_modified_columns(instance)} == {"own"}
            session.commit()
            assert session.scalars(sa.select(parent.__table__.c.own)).all() == [
                "changed"
            ]
        engine.dispose()


@pytest.mark.usefixtures("test_client")
class TestJoinedTables:
    @pytest.mark.parametrize(
        ("middle_key", "bottom_key"), [("middle_id", "bottom_id"), ("id", "id")]
    )
    def test_fetch_activity_with_three_levels(self, tmp_path, middle_key, bottom_key):
        with migration_project(tmp_path / "migrations") as project:

            class Top(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "top"
                id: Mapped[int] = mapped_column(primary_key=True)

            class Middle(Top):
                __tablename__ = "middle"
                locals()[middle_key] = mapped_column(
                    sa.Integer, sa.ForeignKey("top.id"), primary_key=True
                )

            class Bottom(Middle):
                __tablename__ = "bottom"
                locals()[bottom_key] = mapped_column(
                    sa.Integer,
                    sa.ForeignKey(f"middle.{middle_key}"),
                    primary_key=True,
                )

            project.init_audit()
            project.revision("1")
            project.upgrade()
            session = project.db.session
            session.add_all([Bottom(id=7), Bottom(id=8), Middle(id=9)])
            session.commit()

            def activity(instance) -> set[tuple[str, tuple[str, ...]]]:
                rows = session.execute(project.audit.fetch_activity(instance))
                return {(row.table_name, tuple(row.row_key)) for row in rows}

            assert activity(session.get_one(Bottom, 7)) == {
                ("top", ("7",)),
                ("middle", ("7",)),
                ("bottom", ("7",)),
            }
            assert activity(session.get_one(Middle, 9)) == {
                ("top", ("9",)),
                ("middle", ("9",)),
            }
            session.remove()

    def test_composite_keys_with_other_names_on_every_level(self):
        class Base(DeclarativeBase):
            pass

        class Top(Base):
            __tablename__ = "top"
            a: Mapped[int] = mapped_column(primary_key=True)
            b: Mapped[int] = mapped_column(primary_key=True)

        class Middle(Top):
            __tablename__ = "middle"
            c: Mapped[int] = mapped_column(primary_key=True)
            d: Mapped[int] = mapped_column(primary_key=True)
            __table_args__ = (sa.ForeignKeyConstraint(["c", "d"], ["top.b", "top.a"]),)

        class Bottom(Middle):
            __tablename__ = "bottom"
            e: Mapped[int] = mapped_column(primary_key=True)
            f: Mapped[int] = mapped_column(primary_key=True)
            __table_args__ = (
                sa.ForeignKeyConstraint(["e", "f"], ["middle.d", "middle.c"]),
            )

        # Top.a is 1 and Top.b is 2, so Middle.c is 2 and d is 1; Bottom.e is 1, f is 2.
        for model, expected in ((Top, [1, 2]), (Middle, [2, 1]), (Bottom, [1, 2])):
            expression = core._row_key_expression(sa.inspect(model), (1, 2))
            compiled = expression.compile(dialect=postgresql.dialect())
            values = [v for v in compiled.params.values() if isinstance(v, int)]
            assert values == expected, model.__name__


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


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("MyId", "MyId"),
        (sa.quoted_name("MyId", quote=False), "myid"),
        (sa.quoted_name("MyId", quote=True), "MyId"),
        ("k" * 70, "k" * 63),
        ("é" * 40, "é" * 31),
        (sa.quoted_name("ÉID", quote=False), "Éid"),
    ],
)
@pytest.mark.usefixtures("test_client")
def test_name_that_postgresql_stores(name, expected):
    with db.engine.connect() as connection:
        connection.execute(
            sa.text(f"CREATE TEMP TABLE pga_names ({_quote(name)} integer)")
        )
        stored = connection.scalar(
            sa.text(
                "SELECT attname FROM pg_attribute "
                "WHERE attrelid = 'pga_names'::regclass AND attnum = 1"
            )
        )
    assert core._stored_name(name) == stored == expected


def test_row_key_order_follows_the_stored_names():
    class Base(DeclarativeBase):
        pass

    class Model(Base, Audit):
        __tablename__ = "pga_key_order"
        first: Mapped[int] = mapped_column(
            sa.quoted_name("B", quote=False), primary_key=True
        )
        second: Mapped[int] = mapped_column("a", primary_key=True)

    expression = core._row_key_expression(sa.inspect(Model), (1, 2))
    assert list(expression.compile().params.values()) == [2, 1]


def _quote(name: str) -> str:
    return postgresql.dialect().identifier_preparer.quote(name)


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
