import os
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar

from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import DateTime, ForeignKey, PrimaryKeyConstraint, Table, Uuid
from sqlalchemy.dialects.postgresql import JSONB, TSTZRANGE, Range
from sqlalchemy.orm import Mapped, mapped_column, relationship

from flask_postgresql_audit import Audit, PostgreSQLAudit
from flask_postgresql_audit.extensions.document_staging import (
    DocumentStaging,
    attach_listener,
)

attach_listener(actor_id_getter=lambda: "test_actor")


class DefaultConfig:
    DB_USER = os.environ.get("POSTGRES_USER", "postgres")
    DB_PASSWORD = os.environ.get("POSTGRES_PASSWORD", "postgres")
    DB_NAME = os.environ.get("POSTGRES_DB", "pg_audit_test")
    DB_PORT = os.environ.get("POSTGRES_PORT", "5432")
    DB_DRIVER = os.environ.get("POSTGRES_DRIVER", "psycopg")

    SQLALCHEMY_DATABASE_URI = f"postgresql+{DB_DRIVER}://{DB_USER}:{DB_PASSWORD}@localhost:{DB_PORT}/{DB_NAME}"
    SQLALCHEMY_ECHO = False

    # An empty SCHEMA_NAME means "use the default schema", not a schema
    # literally named "". Passing "" down to SQLAlchemy puts the audit tables
    # in an "" schema, which autogenerate cannot match against reflection.
    PGA_SCHEMA_NAME = os.environ.get("SCHEMA_NAME") or None


db = SQLAlchemy()
audit = PostgreSQLAudit(schema_name=DefaultConfig.PGA_SCHEMA_NAME)


class BaseModel(db.Model):  # ty: ignore[unsupported-base]
    __abstract__: bool = True

    if TYPE_CHECKING:
        __table__: Table
        __tablename__: str

        __table_args__: tuple | dict

        def __init__(self, **kw: Any): ...


class User(BaseModel, Audit):
    __tablename__ = "user"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    age: Mapped[int | None]


class Article(BaseModel, Audit):
    __tablename__ = "article"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]


class JsonbArticle(BaseModel, Audit):
    __tablename__ = "jsonb_article"
    id: Mapped[int] = mapped_column(primary_key=True)
    meta: Mapped[dict] = mapped_column(JSONB)


class UuidArticle(BaseModel, Audit):
    __tablename__ = "uuid_article"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    name: Mapped[str | None]


class StringKeyArticle(BaseModel, Audit):
    __tablename__ = "string_key_article"
    id: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str | None]


class CompositeKeyArticle(BaseModel, Audit):
    __tablename__ = "composite_key_article"
    a: Mapped[int]
    b: Mapped[str]
    name: Mapped[str | None]
    __table_args__ = (PrimaryKeyConstraint("b", "a"),)


class Reading(BaseModel, Audit):
    __tablename__ = "reading"
    sensor: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    value: Mapped[int | None]


class Booking(BaseModel, Audit):
    __tablename__ = "booking"
    during: Mapped[Range[datetime]] = mapped_column(TSTZRANGE, primary_key=True)
    guest: Mapped[str | None]


class JtiParent(BaseModel, Audit):
    __tablename__ = "jti_parent"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column()
    name: Mapped[str | None]
    __mapper_args__ = {  # noqa: RUF012
        "polymorphic_identity": "jti_parent",
        "polymorphic_on": "kind",
    }


class JtiChild(JtiParent):
    __tablename__ = "jti_child"
    id: Mapped[int] = mapped_column(ForeignKey("jti_parent.id"), primary_key=True)
    extra: Mapped[str | None]
    __mapper_args__ = {"polymorphic_identity": "jti_child"}  # noqa: RUF012


class RenamedPkChild(JtiParent):
    __tablename__ = "jti_renamed_child"
    child_id: Mapped[int] = mapped_column(ForeignKey("jti_parent.id"), primary_key=True)
    extra: Mapped[str | None]
    __mapper_args__ = {"polymorphic_identity": "jti_renamed_child"}  # noqa: RUF012


class Counter(BaseModel, Audit):
    __tablename__ = "counter"
    id: Mapped[int] = mapped_column(primary_key=True)
    hits: Mapped[int] = mapped_column(server_default="0")


class Tagged(BaseModel, Audit):
    __tablename__ = "tagged"
    __audit_args__: ClassVar[dict[str, Any]] = {"exclude": ["secret"]}
    id: Mapped[int] = mapped_column(primary_key=True)
    secret: Mapped[str | None]


class Thing(BaseModel, Audit):
    __tablename__ = "thing"
    __table_args__ = {"schema": "probe_other"}  # noqa: RUF012
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str | None]


class PublicThing(BaseModel, Audit):
    __tablename__ = "thing"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str | None]


class Folder(BaseModel):
    __tablename__ = "folder"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str | None]
    files: Mapped[list["File"]] = relationship()


class File(BaseModel, Audit):
    __tablename__ = "file"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str | None]
    folder_id: Mapped[int | None] = mapped_column(ForeignKey("folder.id"))


class CascadeParent(BaseModel):
    __tablename__ = "cascade_parent"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str | None]
    cascade_children: Mapped[list["CascadeChild"]] = relationship(passive_deletes="all")


class CascadeChild(BaseModel, Audit):
    __tablename__ = "cascade_child"
    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("cascade_parent.id", ondelete="CASCADE")
    )
    name: Mapped[str | None]


class NullifyChild(BaseModel, Audit):
    __tablename__ = "nullify_child"
    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("cascade_parent.id", ondelete="SET NULL")
    )
    name: Mapped[str | None]


class Document(BaseModel, DocumentStaging, Audit):
    __tablename__ = "document"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str]


app = Flask(__name__)

app.config.from_object(DefaultConfig)
app.secret_key = "secret"
app.debug = True

db.init_app(app)
audit.init_app(app, db)
