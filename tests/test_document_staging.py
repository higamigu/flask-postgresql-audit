import itertools
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar

import pytest
import sqlalchemy as sa
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import ArgumentError, SAWarning
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    configure_mappers,
    declared_attr,
    mapped_column,
    relationship,
    synonym,
)
from sqlalchemy.orm import registry as orm_registry
from sqlalchemy.orm.instrumentation import manager_of_class

from flask_postgresql_audit.extensions.document_staging import (
    Docstatus,
    DocumentStaging,
)
from flask_postgresql_audit.extensions.document_staging.model import (
    _clear_staging_transitions,
)

from .app import Document, db


class TestDocumentStagingExplicitRevision:
    def test_explicit_revision_column_maps(self):
        local_db = SQLAlchemy()

        class ExplicitRevisionDocument(
            local_db.Model,  # ty: ignore[unsupported-base]
            DocumentStaging,
        ):
            __tablename__ = "explicit_revision_document"
            id: Mapped[int] = mapped_column(primary_key=True)
            title: Mapped[str]
            revision_id: Mapped[int | None] = mapped_column(
                index=True, comment="revision link"
            )

        column = ExplicitRevisionDocument.__table__.c["revision_id"]
        assert column.index is True
        assert column.comment == "revision link"
        fk_names = [
            constraint.name
            for constraint in ExplicitRevisionDocument.__table__.constraints
            if isinstance(constraint, sa.ForeignKeyConstraint)
        ]
        assert fk_names == ["explicit_revision_document_revision_fkey"]

    def test_existing_same_named_revision_constraint_not_duplicated(self):
        local_db = SQLAlchemy()

        class ExplicitConstraintDocument(
            local_db.Model,  # ty: ignore[unsupported-base]
            DocumentStaging,
        ):
            __tablename__ = "explicit_constraint_document"
            id: Mapped[int] = mapped_column(primary_key=True)
            title: Mapped[str]
            revision_id: Mapped[int | None]
            __table_args__ = (
                sa.ForeignKeyConstraint(
                    ["revision_id"],
                    ["explicit_constraint_document.id"],
                    name="explicit_constraint_document_revision_fkey",
                ),
            )

        revision_fks = [
            constraint
            for constraint in ExplicitConstraintDocument.__table__.constraints
            if isinstance(constraint, sa.ForeignKeyConstraint)
        ]
        assert len(revision_fks) == 1
        assert revision_fks[0].name == "explicit_constraint_document_revision_fkey"

    def test_explicit_column_foreign_key_not_duplicated(self):
        local_db = SQLAlchemy()

        class ColumnForeignKeyDocument(
            local_db.Model,  # ty: ignore[unsupported-base]
            DocumentStaging,
        ):
            __tablename__ = "column_foreign_key_document"
            id: Mapped[int] = mapped_column(primary_key=True)
            title: Mapped[str]
            revision_id: Mapped[int | None] = mapped_column(
                sa.ForeignKey("column_foreign_key_document.id")
            )

        revision_fks = [
            constraint
            for constraint in ColumnForeignKeyDocument.__table__.constraints
            if isinstance(constraint, sa.ForeignKeyConstraint)
            and set(constraint.column_keys) == {"revision_id"}
        ]
        assert len(revision_fks) == 1

    def test_explicit_revision_column_with_different_key_maps(self):
        local_db = SQLAlchemy()

        class RenamedKeyRevisionDocument(
            local_db.Model,  # ty: ignore[unsupported-base]
            DocumentStaging,
        ):
            __tablename__ = "renamed_key_revision_document"
            id: Mapped[int] = mapped_column(primary_key=True)
            title: Mapped[str]
            rev: Mapped[int | None] = mapped_column(
                "revision_id", key="rev", index=True, comment="revision link"
            )

        table = RenamedKeyRevisionDocument.__table__
        column = table.c["rev"]
        assert column.name == "revision_id"
        assert column.index is True
        assert column.comment == "revision link"
        assert [col.name for col in table.columns].count("revision_id") == 1
        fk_names = [
            constraint.name
            for constraint in table.constraints
            if isinstance(constraint, sa.ForeignKeyConstraint)
        ]
        assert fk_names == ["renamed_key_revision_document_revision_fkey"]
        assert "revision_id" not in RenamedKeyRevisionDocument.__dict__
        configure_mappers()
        mapper = sa.inspect(RenamedKeyRevisionDocument)
        assert table.c.rev in mapper.relationships["revision"].remote_side
        assert table.c.rev in mapper.relationships["revision_of"].local_columns


class TestDocumentStagingInheritance:
    def test_joined_table_subclass_gets_one_expire_listener(self):
        local_db = SQLAlchemy()

        class Parent(local_db.Model, DocumentStaging):  # ty: ignore[unsupported-base]
            __tablename__ = "staging_parent"
            id: Mapped[int] = mapped_column(primary_key=True)
            kind: Mapped[str] = mapped_column()
            title: Mapped[str]
            __mapper_args__ = {  # noqa: RUF012
                "polymorphic_identity": "parent",
                "polymorphic_on": "kind",
            }

        class Child(Parent):
            __tablename__ = "staging_child"
            id: Mapped[int] = mapped_column(
                sa.ForeignKey("staging_parent.id"), primary_key=True
            )
            extra: Mapped[str | None]
            __mapper_args__ = {"polymorphic_identity": "child"}  # noqa: RUF012

        child_manager = manager_of_class(Child)
        assert list(child_manager.dispatch.expire) == [  # ty: ignore[missing-union-attribute]
            _clear_staging_transitions
        ]

        child = Child(id=1, kind="child", title="child")
        state = sa.inspect(child)
        state.info["_document_staging_transitions"] = [Docstatus.SUBMITTED]
        child_manager.dispatch.expire(state, None)  # ty: ignore[missing-union-attribute]
        assert "_document_staging_transitions" not in state.info


class TestDocumentStagingDeclarativeBase:
    def test_declarative_base_model_with_other_self_reference(self):
        class Base(DeclarativeBase):
            pass

        class TreeDoc(Base, DocumentStaging):
            __tablename__ = "declarative_staging_tree"
            id: Mapped[int] = mapped_column(primary_key=True)
            parent_id: Mapped[int | None] = mapped_column(
                sa.ForeignKey("declarative_staging_tree.id")
            )
            title: Mapped[str]

        configure_mappers()
        table = TreeDoc.__table__
        assert "revision_id" in table.c
        assert any(
            isinstance(constraint, sa.ForeignKeyConstraint)
            and set(constraint.column_keys) == {"revision_id"}
            for constraint in table.constraints  # ty: ignore[missing-attribute]
        )
        mapper = sa.inspect(TreeDoc)
        assert mapper.relationships["revision"].back_populates == "revision_of"
        assert mapper.relationships["revision_of"].back_populates == "revision"
        assert list(manager_of_class(TreeDoc).dispatch.expire) == [  # ty: ignore[missing-union-attribute]
            _clear_staging_transitions
        ]

    def test_flask_sqlalchemy_model_class_declarative_base(self):
        class Base(DeclarativeBase):
            pass

        local_db = SQLAlchemy(model_class=Base)

        class StagedDoc(local_db.Model, DocumentStaging):  # ty: ignore[unsupported-base]
            __tablename__ = "fsa_declarative_staging_doc"
            id: Mapped[int] = mapped_column(primary_key=True)
            parent_id: Mapped[int | None] = mapped_column(
                sa.ForeignKey("fsa_declarative_staging_doc.id")
            )
            title: Mapped[str]

        configure_mappers()
        assert "revision_id" in StagedDoc.__table__.c
        mapper = sa.inspect(StagedDoc)
        assert mapper.relationships["revision"].back_populates == "revision_of"
        assert mapper.relationships["revision_of"].back_populates == "revision"


@pytest.mark.usefixtures("test_client")
class TestDocumentStagingImperativeMapping:
    @pytest.fixture
    def registry(self):
        registry = orm_registry()
        yield registry
        registry.dispose()

    def make_document(self, registry, *columns, **options):
        class ImperativeDocument(DocumentStaging):
            def __init__(self, **values):
                for name, value in values.items():
                    setattr(self, name, value)

        table = sa.Table(
            "imperative_document",
            registry.metadata,
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("title", sa.String),
            *columns,
        )
        options = {
            key: value(table) if callable(value) else value
            for key, value in options.items()
        }
        registry.map_imperatively(ImperativeDocument, table, **options)
        registry.configure()
        return ImperativeDocument

    def test_table_is_the_same_as_of_a_declarative_model(self, registry):
        class Base(DeclarativeBase):
            pass

        class DeclarativeDocument(Base, DocumentStaging):
            __tablename__ = "imperative_document"
            id: Mapped[int] = mapped_column(primary_key=True)
            title: Mapped[str | None]

        def describe(table):
            constraints = sorted(
                str(sa.schema.AddConstraint(constraint))
                for constraint in table.constraints
            )
            return constraints, {
                column.name: (
                    str(sa.schema.CreateColumn(column).compile(dialect=dialect)),
                    getattr(column.default, "arg", None)
                    if column.name == "docstatus"
                    else column.default is not None,
                )
                for column in table.columns
            }

        dialect = postgresql.dialect()
        table = self.make_document(registry).__table__
        assert describe(table) == describe(DeclarativeDocument.__table__)
        names = {column.name for column in table.columns}
        assert names >= {"docstatus", "created_on", "cancelled_by", "revision_id"}

    def test_lifecycle(self, registry):
        model = self.make_document(registry)
        registry.metadata.create_all(db.session.connection())
        document = model(id=1, title="a")
        db.session.add(document)
        db.session.flush()
        assert document.docstatus == Docstatus.DRAFT
        assert document.created_on is not None

        document.bump()
        db.session.flush()
        submitted_on = document.submitted_on
        assert submitted_on is not None
        db.session.expire(document)
        document.docstatus = Docstatus.SUBMITTED
        db.session.flush()
        assert document.submitted_on == submitted_on

        document.bump()
        revision = document.revise(model(id=2, title="b"))
        db.session.add(revision)
        db.session.flush()
        db.session.expire_all()
        assert document.docstatus == Docstatus.REVISED
        assert document.revision is revision
        assert revision.revision_of is document
        assert revision.revision_id == 1

        revision.delete(db.session)
        db.session.flush()
        db.session.expire_all()
        assert document.docstatus == Docstatus.CANCELLED
        assert document.revision is None

    def test_own_column_is_used(self, registry):
        """The old status is needed to tell whether it has changed."""
        model = self.make_document(
            registry,
            sa.Column(
                "docstatus",
                postgresql.ENUM(Docstatus, name="docstatus_enum"),
                default=Docstatus.DRAFT,
            ),
        )
        registry.metadata.create_all(db.session.connection())
        document = model(id=1, docstatus=Docstatus.SUBMITTED)
        db.session.add(document)
        db.session.flush()
        submitted_on = document.submitted_on
        db.session.expire(document)
        document.docstatus = Docstatus.SUBMITTED
        db.session.flush()
        assert document.submitted_on == submitted_on

    def test_column_with_another_name_is_used(self, registry):
        model = self.make_document(
            registry,
            sa.Column("author", sa.String),
            properties=lambda table: {"created_by": table.c.author},
        )
        assert "created_by" not in model.__table__.c
        assert model.created_by.property.columns == [model.__table__.c.author]

    def test_own_revision_column_and_constraint_are_used(self, registry):
        model = self.make_document(
            registry,
            sa.Column(
                "revision_id", sa.ForeignKey("imperative_document.id"), unique=True
            ),
        )
        foreign_keys = [
            constraint
            for constraint in model.__table__.constraints
            if isinstance(constraint, sa.ForeignKeyConstraint)
        ]
        assert len(foreign_keys) == 1
        assert foreign_keys[0].ondelete is None

    def test_subclass_shares_the_columns(self, registry):
        parent = self.make_document(
            registry,
            sa.Column("kind", sa.String),
            polymorphic_on="kind",
            polymorphic_identity="document",
        )

        class Invoice(parent):
            pass

        table = sa.Table(
            "imperative_invoice",
            registry.metadata,
            sa.Column("id", sa.ForeignKey("imperative_document.id"), primary_key=True),
        )
        registry.map_imperatively(
            Invoice, table, inherits=parent, polymorphic_identity="invoice"
        )
        registry.configure()
        assert table.c.keys() == ["id"]
        registry.metadata.create_all(db.session.connection())
        invoice = Invoice(id=1)
        db.session.add(invoice)
        db.session.flush()
        assert invoice.docstatus == Docstatus.DRAFT

    def test_own_relationships_are_used(self, registry):
        """The columns are added also if the application maps the relationships."""

        def properties(table):
            keys: dict[str, Any] = {
                "foreign_keys": table.c.revision_id,
                "uselist": False,
            }
            return {
                "revision": relationship(
                    "ImperativeDocument",
                    back_populates="revision_of",
                    lazy="selectin",
                    **keys,
                ),
                "revision_of": relationship(
                    "ImperativeDocument",
                    back_populates="revision",
                    remote_side=table.c.id,
                    **keys,
                ),
            }

        model = self.make_document(
            registry, sa.Column("revision_id", sa.Integer), properties=properties
        )
        assert model.revision.property.lazy == "selectin"
        registry.metadata.create_all(db.session.connection())
        document = model(id=1)
        document.bump()
        db.session.add(document)
        db.session.flush()
        assert document.docstatus == Docstatus.SUBMITTED
        assert document.submitted_on is not None

    @pytest.mark.parametrize(
        ("column", "options"),
        [
            (
                sa.Column("created_by", sa.String),
                {"properties": lambda table: {"author": table.c.created_by}},
            ),
            (sa.Column("created_by", sa.String, key="author"), {}),
            (sa.Column("created_by", sa.String), {"column_prefix": "_"}),
            (sa.Column("docstatus", sa.String), {"exclude_properties": ["docstatus"]}),
        ],
        ids=["other property", "other key", "prefix", "excluded"],
    )
    def test_column_that_would_not_be_filled_is_rejected(
        self, registry, column, options
    ):
        """The listener sets the attributes of DocumentStaging by their names."""
        with pytest.raises(ArgumentError, match=f"as {column.name!r}"):
            self.make_document(registry, column._copy(), **options)

    def test_dataclass_with_fields_for_the_columns(self, registry):
        @dataclass(eq=False)
        class DataDocument(DocumentStaging):
            title: str
            docstatus: Any = Docstatus.DRAFT
            created_by: Any = None
            revision: Any = None

        table = sa.Table(
            "data_document",
            registry.metadata,
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("title", sa.String),
        )
        registry.map_imperatively(DataDocument, table)
        registry.configure()
        registry.metadata.create_all(db.session.connection())
        document = DataDocument("a")
        document.bump()
        db.session.add(document)
        db.session.flush()
        row = db.session.execute(sa.select(table)).one()
        assert row.docstatus == Docstatus.SUBMITTED
        assert row.submitted_on is not None
        assert DataDocument.revision.property.back_populates == "revision_of"

    def test_attribute_of_the_application_is_kept(self, registry):
        class OwnAttribute(DocumentStaging):
            @property
            def created_by(self):
                return "nobody"

            @created_by.setter
            def created_by(self, value):
                pass

        table = sa.Table(
            "own_attribute",
            registry.metadata,
            sa.Column("id", sa.Integer, primary_key=True),
        )
        registry.map_imperatively(OwnAttribute, table)
        assert "created_by" not in table.c
        assert OwnAttribute().created_by == "nobody"

    def test_column_prefix(self, registry):
        model = self.make_document(registry, column_prefix="_")
        registry.metadata.create_all(db.session.connection())
        document, revision = model(_id=1), model(_id=2)
        document.docstatus = Docstatus.CANCELLED
        document.revise(revision)
        db.session.add(document)
        db.session.flush()
        assert revision._revision_id == 1
        assert not hasattr(revision, "revision_id")

    def test_class_can_be_mapped_again(self):
        class Remapped(DocumentStaging):
            pass

        for name in ("first", "second"):
            registry = orm_registry()
            table = sa.Table(
                name, registry.metadata, sa.Column("id", sa.Integer, primary_key=True)
            )
            registry.map_imperatively(Remapped, table)
            registry.configure()
            assert {"docstatus", "revision_id"} <= set(table.c.keys())
            assert len(table.foreign_key_constraints) == 1
            registry.dispose()

    def test_only_subclasses_of_a_shared_table(self, registry):
        class Paper:
            pass

        class Letter(Paper, DocumentStaging):
            pass

        class Memo(Paper, DocumentStaging):
            pass

        table = sa.Table(
            "imperative_paper",
            registry.metadata,
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("kind", sa.String),
        )
        registry.map_imperatively(Paper, table, polymorphic_on="kind")
        for class_ in (Letter, Memo):
            registry.map_imperatively(
                class_, inherits=Paper, polymorphic_identity=class_.__name__
            )
        registry.configure()
        assert len(table.foreign_key_constraints) == 1
        registry.metadata.create_all(db.session.connection())
        documents = [Letter(), Memo()]
        for document in documents:
            document.bump()
        db.session.add_all(documents)
        db.session.flush()
        db.session.expire_all()
        assert [document.docstatus for document in documents] == (
            [Docstatus.SUBMITTED] * 2
        )


class PlainDocument:
    """A class without DocumentStaging."""


_class_numbers = itertools.count()
_NO_USER = uuid.UUID(int=0)


def new_class(*bases, **attributes) -> Any:
    return type(f"NewDocument{next(_class_numbers)}", bases, attributes)


def key_column(*args) -> sa.Column:
    return sa.Column("id", sa.Integer, *args, primary_key=True)


def map_dataclass(registry):
    @dataclass(eq=False)
    class DataDocument(DocumentStaging):
        docstatus: Any = 0
        created_by: Any = 0
        submitted_by: Any = _NO_USER
        submitted_on: Any = datetime.min
        revision: Any = None

    registry.map_imperatively(
        DataDocument, sa.Table("m", registry.metadata, key_column())
    )

    return DataDocument, lambda: DataDocument(docstatus=Docstatus.DRAFT)


def map_dataclass_with_slots(registry):
    @dataclass(eq=False, slots=True)
    class SlotsDocument(DocumentStaging):
        created_by: Any = None  # ty: ignore[incompatible-attribute-override]

    registry.map_imperatively(
        SlotsDocument, sa.Table("m", registry.metadata, key_column())
    )
    return SlotsDocument, SlotsDocument


def map_child(registry, parent, *, joined: bool, staging: bool = True, **options):
    parent_table = sa.Table(
        "p", registry.metadata, key_column(), sa.Column("kind", sa.String)
    )
    registry.map_imperatively(
        parent, parent_table, polymorphic_on="kind", polymorphic_identity="p"
    )
    child = new_class(parent, DocumentStaging) if staging else new_class(parent)
    table = (
        sa.Table("m", registry.metadata, key_column(sa.ForeignKey("p.id")))
        if joined
        else None
    )
    registry.map_imperatively(
        child, table, inherits=parent, polymorphic_identity="c", **options
    )
    return child, child


def map_grandchild(registry):
    child, _ = map_child(registry, new_class(PlainDocument), joined=True)
    grandchild = new_class(child)
    registry.map_imperatively(grandchild, inherits=child, polymorphic_identity="g")
    return grandchild, grandchild


def map_child_of_joined_parent(registry):
    """The join of the parent has been read before the table gets new columns."""
    parent, _ = map_child(
        registry, new_class(PlainDocument), joined=True, staging=False
    )
    child = new_class(parent, DocumentStaging)
    registry.map_imperatively(child, inherits=parent, polymorphic_identity="g")
    return child, child


def map_separately(registry, **options):
    """The parent is mapped to another table."""
    parent = new_class(DocumentStaging)
    registry.map_imperatively(parent, sa.Table("p", registry.metadata, key_column()))
    child = new_class(parent)
    if options:
        options["inherits"] = parent
    registry.map_imperatively(
        child, sa.Table("m", registry.metadata, key_column()), **options
    )
    return child, child


def map_simply(registry, *columns, **options):
    class_ = new_class(DocumentStaging)
    table = sa.Table("m", registry.metadata, key_column(), *columns)
    registry.map_imperatively(class_, table, **options)
    return class_, class_


@pytest.mark.filterwarnings("error::sqlalchemy.exc.SAWarning")
@pytest.mark.filterwarnings("error::sqlalchemy.exc.SADeprecationWarning")
@pytest.mark.parametrize(
    "make",
    [
        map_simply,
        lambda registry: map_simply(registry, sa.Column("submitted_by", sa.String)),
        lambda registry: map_simply(
            registry, exclude_properties=["submitted_by", "docstatus", "revision_id"]
        ),
        lambda registry: map_simply(registry, include_properties=["id"]),
        map_dataclass,
        map_dataclass_with_slots,
        lambda registry: map_child(registry, new_class(PlainDocument), joined=False),
        lambda registry: map_child(registry, new_class(PlainDocument), joined=True),
        map_grandchild,
        map_child_of_joined_parent,
        map_separately,
        lambda registry: map_separately(registry, concrete=True),
    ],
    ids=[
        "simple",
        "own column",
        "excluded",
        "not included",
        "dataclass",
        "dataclass with slots",
        "single table",
        "joined table",
        "grandchild",
        "child of joined parent",
        "separate table",
        "concrete table",
    ],
)
def test_imperative_mapping_stores_every_value(make):
    registry = orm_registry()
    try:
        class_, new = make(registry)
        registry.configure()
        registry.metadata.create_all(db.session.connection())
        table = sa.inspect(class_).local_table
        document = new()
        db.session.add(document)
        db.session.flush()
        document.bump()
        db.session.flush()
        row = db.session.execute(sa.select(table)).one()
        assert row.docstatus == Docstatus.SUBMITTED
        assert row.created_by == row.submitted_by == "test_actor"
        assert isinstance(row.created_on, datetime)
        assert isinstance(row.submitted_on, datetime)

        document.bump()
        revision = document.revise(new())
        db.session.add(revision)
        db.session.flush()
        rows = db.session.execute(sa.select(table).order_by(table.c.id)).all()
        assert [row.docstatus for row in rows] == [Docstatus.REVISED, Docstatus.DRAFT]
        assert [row.revision_id for row in rows] == [None, rows[0].id]
        assert rows[0].cancelled_by == "test_actor"
        submitted_on = rows[0].submitted_on

        # The old status is loaded to tell whether it has changed.
        db.session.expire(document)
        document.docstatus = Docstatus.REVISED
        db.session.flush()
        assert document.submitted_on == submitted_on
        assert class_.docstatus.impl.active_history
    finally:
        registry.dispose()


@pytest.mark.parametrize(
    "attribute",
    [
        property(lambda self: self.state, lambda self, value: None),
        hybrid_property(lambda self: self.state),
    ],
    ids=["property", "hybrid"],
)
def test_status_must_be_a_column(attribute):
    """The listener reads the history of the status."""
    registry = orm_registry()
    class_ = new_class(DocumentStaging, docstatus=attribute)
    table = sa.Table(
        "m", registry.metadata, key_column(), sa.Column("state", sa.String)
    )
    with pytest.raises(ArgumentError, match="docstatus"):
        registry.map_imperatively(class_, table)


@pytest.mark.parametrize("value", [None, Docstatus.DRAFT], ids=str)
def test_declarative_model_without_a_status_column(value):
    """This was possible before 1.5.1, so it must not lead to a migration."""

    class Base(DeclarativeBase):
        pass

    class NoStatus(Base, DocumentStaging):
        __tablename__ = "no_status"
        id: Mapped[int] = mapped_column(primary_key=True)
        docstatus: ClassVar[Any] = value  # ty: ignore[incompatible-attribute-override]

    Base.registry.configure()
    assert "docstatus" not in Base.metadata.tables["no_status"].c
    assert NoStatus.docstatus is value


@pytest.mark.parametrize(
    "attribute",
    [
        declared_attr(lambda cls: mapped_column(sa.String(50))),
        declared_attr.directive(lambda cls: mapped_column(sa.String(50))),
        mapped_column(sa.String(50)),
        sa.Column(sa.String(50)),
        synonym("author"),
        lambda self: "somebody",
    ],
    ids=["declared_attr", "directive", "mapped_column", "column", "synonym", "method"],
)
def test_imperative_mapping_does_not_ignore_a_definition(attribute):
    """Only a declarative mapping can use it. Otherwise, the actor would be lost."""
    mixin = new_class(DocumentStaging, created_by=attribute)
    registry = orm_registry()
    with pytest.raises(ArgumentError, match="created_by"):
        registry.map_imperatively(
            new_class(mixin), sa.Table("m", registry.metadata, key_column())
        )

    registry = orm_registry()
    class_ = new_class(mixin)
    table = sa.Table(
        "m", registry.metadata, key_column(), sa.Column("created_by", sa.String(50))
    )
    registry.map_imperatively(class_, table)
    assert class_.created_by.property.columns == [table.c.created_by]


def test_columns_of_the_revision_must_be_mapped():
    with pytest.raises(ArgumentError, match="revision_id"):
        map_simply(
            orm_registry(),
            sa.Column("revision_id", sa.Integer),
            exclude_properties=["revision_id"],
        )


def staging_table(metadata, *skip: str):
    return sa.Table(
        "m",
        metadata,
        key_column(),
        *(
            sa.Column(name, sa.Enum(Docstatus) if name == "docstatus" else sa.String)
            for name in (
                *("docstatus", "created_by", "created_on", "submitted_by"),
                *("submitted_on", "cancelled_by", "cancelled_on"),
            )
            if name not in skip
        ),
    )


@pytest.mark.parametrize(
    "options",
    [
        lambda table: {"properties": {"status": table.c.docstatus}},
        lambda table: {"properties": {"author": table.c.created_by}},
        lambda table: {"column_prefix": "_"},
        lambda table: {"include_properties": ["id"]},
        lambda table: {"exclude_properties": ["docstatus"]},
        lambda table: {"exclude_properties": ["created_by"]},
    ],
    ids=["status", "author", "prefix", "include", "exclude status", "exclude actor"],
)
def test_declarative_table_with_an_unmapped_column(options):
    """With `__tablename__`, this was possible before 1.5.1. Without, nothing was."""

    class Base(DeclarativeBase):
        pass

    table = staging_table(Base.metadata)
    attributes = {"__table__": table, "__mapper_args__": options(table)}
    model = new_class(Base, DocumentStaging, __tablename__="m", **attributes)
    Base.registry.configure()
    assert sa.inspect(model).local_table is table

    with pytest.raises(ArgumentError, match="must map"):
        new_class(Base, DocumentStaging, **attributes)


def test_declarative_table_without_a_column():
    class Base(DeclarativeBase):
        pass

    with pytest.raises(ArgumentError, match="created_by"):
        new_class(
            Base,
            DocumentStaging,
            __table__=staging_table(Base.metadata, "created_by"),
        )


def test_unknown_style_of_mapping_is_rejected(monkeypatch):
    """SQLAlchemy may rename the internal class that tells the style of the mapping."""
    monkeypatch.setattr(
        "flask_postgresql_audit.extensions.document_staging.model"
        "._is_mapped_imperatively",
        lambda class_: False,
    )
    with pytest.raises(ArgumentError, match="cannot map"):
        map_simply(orm_registry())


def test_name_of_the_constraint_follows_the_class():
    """Also if the table gets another name, as before 1.5.1."""

    class Base(DeclarativeBase):
        @classmethod
        def __table_cls__(cls, name, *args, **kwargs):
            return sa.Table(f"app_{name}", *args, **kwargs)

    class PrefixedDocument(Base, DocumentStaging):
        __tablename__ = "prefixed_document"
        id: Mapped[int] = mapped_column(primary_key=True)

    (constraint,) = Base.metadata.tables[
        "app_prefixed_document"
    ].foreign_key_constraints
    assert constraint.name == "prefixed_document_revision_fkey"


def test_declarative_model_can_name_a_column():
    class Base(DeclarativeBase):
        pass

    class NamedColumnDocument(Base, DocumentStaging):
        __tablename__ = "named_column_document"
        id: Mapped[int] = mapped_column(primary_key=True)
        created_by: Mapped[str | None] = mapped_column("author")

    Base.registry.configure()
    assert "author" in NamedColumnDocument.__table__.c
    assert "created_by" not in NamedColumnDocument.__table__.c


def test_declarative_model_with_a_table():
    class Base(DeclarativeBase):
        pass

    class TableDocument(Base, DocumentStaging):
        __table__ = sa.Table(  # ty: ignore[incompatible-attribute-override]
            "table_document",
            Base.metadata,
            sa.Column("id", sa.Integer, primary_key=True),
            *(
                column._copy()
                for column in Document.__table__.columns
                if column.name.endswith(("_on", "_by")) or column.name == "docstatus"
            ),
        )

    Base.registry.configure()
    table = Base.metadata.tables["table_document"]
    names = {constraint.name for constraint in table.constraints}
    assert "table_document_revision_fkey" in names


class TestDocumentStaging:
    def test_delete_unflushed_revision_clears_parent_without_warning(self):
        import warnings

        doc1 = Document(title="Original")
        db.session.add(doc1)
        db.session.commit()
        doc1.bump()
        doc1.bump()
        db.session.commit()
        old_cancelled_on = datetime(2020, 1, 1)
        doc1.cancelled_on = old_cancelled_on
        db.session.commit()

        doc2 = Document(title="Pending revision")
        doc1.revise(doc2)
        db.session.add(doc2)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", SAWarning)
            doc2.delete(db.session)
            db.session.commit()
        assert not [w for w in caught if issubclass(w.category, SAWarning)]
        assert doc1.revision is None
        assert doc1.docstatus == Docstatus.CANCELLED
        assert doc1.cancelled_by == "test_actor"
        assert doc1.cancelled_on is not None
        assert doc1.cancelled_on != old_cancelled_on

    def test_new_bump_then_direct_cancel_stamps_both(self):
        doc = Document(title="bump then direct cancel")
        doc.bump()
        doc.docstatus = Docstatus.CANCELLED
        db.session.add(doc)
        db.session.commit()

        assert doc.submitted_by == "test_actor"
        assert doc.submitted_on is not None
        assert doc.cancelled_by == "test_actor"
        assert doc.cancelled_on is not None

    def test_new_cancelled_revised_before_flush_stamps_implied_fields(self):
        doc = Document(title="cancelled initial", docstatus=Docstatus.CANCELLED)
        revised = Document(title="immediate revision")
        doc.revise(revised)
        db.session.add_all([doc, revised])
        db.session.commit()

        assert doc.submitted_by == "test_actor"
        assert doc.submitted_on is not None
        assert doc.submitted_on.tzinfo is None
        assert doc.cancelled_by == "test_actor"
        assert doc.cancelled_on is not None
        assert doc.cancelled_on.tzinfo is None

    def test_new_submitted_bumped_before_flush_stamps_both_fields(self):
        doc = Document(title="submitted before bump", docstatus=Docstatus.SUBMITTED)
        doc.bump()
        db.session.add(doc)
        db.session.commit()

        assert doc.submitted_by == "test_actor"
        assert doc.submitted_on is not None
        assert doc.submitted_on.tzinfo is None
        assert doc.cancelled_by == "test_actor"
        assert doc.cancelled_on is not None
        assert doc.cancelled_on.tzinfo is None

    def test_failed_revise_does_not_mutate_unflushed_docstatus(self):
        doc = Document(title="cannot revise yet")
        with pytest.raises(ValueError, match="cannot be revised"):
            doc.revise(Document(title="revision"))
        assert doc.docstatus is None

    def test_unflushed_bump_sets_docstatus_and_stamps(self):
        doc = Document(title="unflushed bump")
        doc.bump()
        assert doc.docstatus == Docstatus.SUBMITTED
        db.session.add(doc)
        db.session.commit()
        assert doc.created_by == "test_actor"
        assert doc.created_on is not None
        assert doc.submitted_by == "test_actor"
        assert doc.submitted_on is not None

    def test_new_draft_bumped_before_flush_stamps_created_and_submitted(self):
        doc = Document(title="draft bumped before flush", docstatus=Docstatus.DRAFT)
        doc.bump()
        db.session.add(doc)
        db.session.commit()

        assert doc.created_by == "test_actor"
        assert doc.created_on is not None
        assert doc.created_on.tzinfo is None
        assert (
            abs(
                (
                    datetime.now(UTC).replace(tzinfo=None) - doc.created_on
                ).total_seconds()
            )
            < 60
        )
        assert doc.submitted_by == "test_actor"
        assert doc.submitted_on is not None
        assert doc.submitted_on.tzinfo is None

    @pytest.mark.parametrize("status", [Docstatus.SUBMITTED, Docstatus.CANCELLED])
    def test_initial_non_draft_status_stamps_fields(self, status):
        doc = Document(title=f"initial {status.name}", docstatus=status)
        db.session.add(doc)
        db.session.commit()

        assert doc.created_by == "test_actor"
        assert doc.created_on is not None
        assert doc.created_on.tzinfo is None
        if status == Docstatus.SUBMITTED:
            assert doc.submitted_by == "test_actor"
            assert doc.submitted_on is not None
            assert doc.submitted_on.tzinfo is None
        else:
            assert doc.cancelled_by == "test_actor"
            assert doc.cancelled_on is not None
            assert doc.cancelled_on.tzinfo is None

    def test_document_creation(self):
        doc = Document(title="Doc 1")
        db.session.add(doc)
        db.session.commit()

        assert doc.docstatus == Docstatus.DRAFT
        assert doc.created_by == "test_actor"
        assert doc.created_on is not None

    def test_document_bump_lifecycle(self):
        doc = Document(title="Doc 2")
        db.session.add(doc)
        db.session.commit()

        # DRAFT -> SUBMITTED
        doc.bump()
        db.session.commit()
        assert doc.docstatus == Docstatus.SUBMITTED
        assert doc.submitted_by == "test_actor"
        assert doc.submitted_on is not None

        # SUBMITTED -> CANCELLED
        doc.bump()
        db.session.commit()
        assert doc.docstatus == Docstatus.CANCELLED
        assert doc.cancelled_by == "test_actor"
        assert doc.cancelled_on is not None

        # Bumping CANCELLED raises ValueError
        with pytest.raises(ValueError, match="cannot be bumped"):
            doc.bump()

    def test_multiple_transitions_in_one_flush_stamp_intermediate_fields(self):
        doc = Document(title="Doc multi bump")
        db.session.add(doc)
        db.session.commit()

        doc.bump()  # DRAFT -> SUBMITTED
        doc.bump()  # SUBMITTED -> CANCELLED
        db.session.commit()

        assert doc.docstatus == Docstatus.CANCELLED
        assert doc.submitted_by == "test_actor"
        assert doc.submitted_on is not None
        assert doc.cancelled_by == "test_actor"
        assert doc.cancelled_on is not None

    def test_rollback_discards_recorded_transitions(self):
        doc = Document(title="Doc rollback transitions")
        db.session.add(doc)
        db.session.commit()

        doc.bump()
        db.session.rollback()
        assert doc.docstatus == Docstatus.DRAFT

        doc.title = "edited after rollback"
        db.session.commit()

        assert doc.docstatus == Docstatus.DRAFT
        assert doc.submitted_by is None
        assert doc.submitted_on is None

    def test_savepoint_rollback_discards_recorded_transitions(self):
        doc = Document(title="Doc savepoint rollback transitions")
        db.session.add(doc)
        db.session.commit()

        savepoint = db.session.begin_nested()
        doc.bump()
        savepoint.rollback()
        assert doc.docstatus == Docstatus.DRAFT

        doc.title = "edited after savepoint rollback"
        db.session.commit()

        assert doc.docstatus == Docstatus.DRAFT
        assert doc.submitted_by is None
        assert doc.submitted_on is None

    def test_direct_status_assignment_after_bump_stamps_cancelled(self):
        doc = Document(title="Doc bump then assign")
        db.session.add(doc)
        db.session.commit()

        doc.bump()
        doc.docstatus = Docstatus.CANCELLED
        db.session.commit()

        assert doc.docstatus == Docstatus.CANCELLED
        assert doc.submitted_by == "test_actor"
        assert doc.submitted_on is not None
        assert doc.cancelled_by == "test_actor"
        assert doc.cancelled_on is not None

    def test_bump_across_autoflush_stamps_each_transition(self):
        doc = Document(title="Doc autoflush transitions")
        db.session.add(doc)
        db.session.commit()

        doc.bump()
        db.session.scalar(sa.select(Document).where(Document.id == doc.id))
        assert doc.submitted_by == "test_actor"
        assert doc.submitted_on is not None

        doc.bump()
        db.session.scalar(sa.select(Document).where(Document.id == doc.id))
        assert doc.cancelled_by == "test_actor"
        assert doc.cancelled_on is not None

    def test_edit_after_submit_preserves_submitted_fields(self):
        doc = Document(title="Doc submit keep")
        db.session.add(doc)
        db.session.commit()

        doc.bump()
        db.session.commit()
        submitted_on = doc.submitted_on
        assert doc.submitted_by == "test_actor"
        assert submitted_on is not None

        doc.title = "Doc submit keep edited"
        doc.submitted_by = "original-submitter"
        db.session.commit()

        assert doc.submitted_by == "original-submitter"
        assert doc.submitted_on == submitted_on

    def test_edit_after_cancel_preserves_cancelled_fields(self):
        doc = Document(title="Doc cancel keep")
        db.session.add(doc)
        db.session.commit()

        doc.bump()
        doc.bump()
        db.session.commit()
        cancelled_on = doc.cancelled_on
        assert doc.cancelled_by == "test_actor"
        assert cancelled_on is not None

        doc.title = "Doc cancel keep edited"
        doc.cancelled_by = "original-canceller"
        db.session.commit()

        assert doc.cancelled_by == "original-canceller"
        assert doc.cancelled_on == cancelled_on

    def test_relationship_change_after_submit_preserves_submitted_fields(self):
        doc = Document(title="Doc submit relationship")
        db.session.add(doc)
        db.session.commit()

        doc.bump()
        db.session.commit()
        submitted_on = doc.submitted_on
        assert submitted_on is not None

        doc.submitted_by = "original-submitter"
        doc.revision = Document(title="Doc submit relationship revision")
        db.session.commit()

        assert doc.submitted_by == "original-submitter"
        assert doc.submitted_on == submitted_on

    def test_relationship_change_after_cancel_preserves_cancelled_fields(self):
        doc = Document(title="Doc cancel relationship")
        db.session.add(doc)
        db.session.commit()

        doc.bump()
        doc.bump()
        db.session.commit()
        cancelled_on = doc.cancelled_on
        assert cancelled_on is not None

        doc.cancelled_by = "original-canceller"
        doc.revision = Document(title="Doc cancel relationship revision")
        db.session.commit()

        assert doc.cancelled_by == "original-canceller"
        assert doc.cancelled_on == cancelled_on

    def test_reassign_same_status_after_expire_does_not_restamp(self):
        doc = Document(title="Doc same status")
        db.session.add(doc)
        db.session.commit()
        doc_id = doc.id

        doc.bump()
        db.session.commit()

        loaded = db.session.get(Document, doc_id)
        assert loaded is not None
        submitted_on = loaded.submitted_on
        assert submitted_on is not None
        loaded.submitted_by = "original-submitter"
        db.session.expire(loaded, ["docstatus"])
        loaded.docstatus = Docstatus.SUBMITTED
        db.session.commit()

        assert loaded.submitted_by == "original-submitter"
        assert loaded.submitted_on == submitted_on

    def test_document_revise(self):
        doc1 = Document(title="Original")
        db.session.add(doc1)
        db.session.commit()

        # Cannot revise DRAFT
        with pytest.raises(ValueError, match="cannot be revised"):
            doc1.revise(Document(title="V2"))

        doc1.bump()  # SUBMITTED
        doc1.bump()  # CANCELLED
        db.session.commit()
        cancelled_by = doc1.cancelled_by
        cancelled_on = doc1.cancelled_on
        assert cancelled_by == "test_actor"
        assert cancelled_on is not None

        doc2 = Document(title="V2")
        revised_doc = doc1.revise(doc2)
        db.session.add(revised_doc)
        db.session.commit()

        assert doc1.docstatus == Docstatus.REVISED
        assert doc1.revision == doc2
        assert doc2.revision_of == doc1
        assert doc2.docstatus == Docstatus.DRAFT
        assert doc1.cancelled_by == cancelled_by
        assert doc1.cancelled_on == cancelled_on

    def test_document_delete(self):
        # Delete DRAFT
        doc = Document(title="Draft to delete")
        db.session.add(doc)
        db.session.commit()
        doc_id = doc.id

        doc.delete(db.session)
        db.session.commit()

        assert db.session.get(Document, doc_id) is None

        # Delete non-DRAFT raises ValueError
        doc_submitted = Document(title="Submitted")
        db.session.add(doc_submitted)
        db.session.commit()
        doc_submitted.bump()
        db.session.commit()

        with pytest.raises(ValueError, match="cannot be deleted"):
            doc_submitted.delete(db.session)

    def test_delete_revision_reverts_parent_status(self):
        doc1 = Document(title="Original")
        db.session.add(doc1)
        db.session.commit()
        doc1.bump()
        doc1.bump()  # CANCELLED
        db.session.commit()

        doc2 = Document(title="V2 Revision")
        doc1.revise(doc2)
        db.session.add(doc2)
        db.session.commit()

        assert doc1.docstatus == Docstatus.REVISED
        doc1.cancelled_by = "previous-canceller"
        doc1.cancelled_on = None
        db.session.commit()
        assert doc1.cancelled_by == "previous-canceller"
        assert doc1.cancelled_on is None

        # Delete revision doc2
        doc2.delete(db.session)
        db.session.commit()

        assert doc1.docstatus == Docstatus.CANCELLED
        # #25 decision: deleting a revision re-stamps the parent's cancelled_* fields.
        assert doc1.cancelled_by == "test_actor"
        assert doc1.cancelled_on is not None


class TestDeleteWithOneActiveDocument:
    """A constraint that allows one active document per title, see issue #167."""

    @pytest.fixture(autouse=True)
    def constraint(self):
        # The transaction of the test session is rolled back afterwards.
        db.session.execute(
            sa.text(
                "CREATE UNIQUE INDEX uix_document_active ON document (title) "
                "WHERE docstatus <> 'REVISED'"
            )
        )
        db.session.commit()

    @pytest.fixture
    def documents(self, constraint):
        parent = Document(title="one active")
        db.session.add(parent)
        parent.bump()
        parent.bump()
        db.session.commit()
        revision = parent.revise(Document(title="one active"))
        db.session.commit()
        return parent, revision

    @pytest.mark.parametrize("parent_loaded", [True, False])
    def test_parent_becomes_active_again(self, documents, parent_loaded):
        parent_id, revision_id = (document.id for document in documents)
        db.session.expunge_all()
        revision = db.session.get_one(Document, revision_id)
        if parent_loaded:
            assert revision.revision_of is not None

        revision.delete(db.session)
        db.session.commit()

        assert db.session.get(Document, revision_id) is None
        parent = db.session.get_one(Document, parent_id)
        assert parent.docstatus == Docstatus.CANCELLED
        assert parent.cancelled_by == "test_actor"

    @pytest.mark.parametrize("revision_loaded", [True, False])
    def test_parent_can_be_revised_again_before_the_commit(
        self, documents, revision_loaded
    ):
        parent, revision = documents
        if revision_loaded:
            assert parent.revision is revision

        revision.delete(db.session)
        replacement = parent.revise(Document(title="one active"))
        db.session.commit()

        assert parent.revision is replacement
        assert parent.docstatus == Docstatus.REVISED


def test_delete_revision_inside_a_flush():
    parent = Document(title="parent")
    db.session.add(parent)
    parent.bump()
    parent.bump()
    db.session.commit()
    revision = parent.revise(Document(title="revision"))
    db.session.commit()
    revision_id = revision.id

    def delete_revision(session, flush_context, instances):
        if revision not in session.deleted:
            revision.delete(session)

    event.listen(db.session(), "before_flush", delete_revision)
    parent.title = "changed"
    db.session.commit()

    assert db.session.get(Document, revision_id) is None
    assert parent.docstatus == Docstatus.CANCELLED
