"""Application used by check_release_compat.py.

It runs under both the previous release and the current checkout, so it may use
only API that exists in both.
"""

import os
import typing as t

import sqlalchemy as sa
from alembic_utils.replaceable_entity import register_entities
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.orm import Mapped, mapped_column

from flask_postgresql_audit import Audit, PostgreSQLAudit
from flask_postgresql_audit.extensions.alembic_utils import PGAggregate
from flask_postgresql_audit.extensions.document_staging import (
    DocumentStaging,
    attach_listener,
)

USE_ACTOR_CLS = os.environ.get("COMPAT_ACTOR_CLS", "1") != "0"
ACTOR_ID = 1
ACTOR_NAME = "compat-actor"
ACTOR: int | str = ACTOR_ID if USE_ACTOR_CLS else ACTOR_NAME
CLIENT_ADDR = "192.0.2.10"
AUDIT_SCHEMA = os.environ.get("COMPAT_SCHEMA") or None
AGGREGATE_SCHEMA = "public"

app = Flask(__name__)
app.config["SQLALCHEMY_DATABASE_URI"] = os.environ["COMPAT_DATABASE_URL"]
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
    "connect_args": {"options": "-c TimeZone=Asia/Jakarta"}
}

db = SQLAlchemy()
audit = PostgreSQLAudit(
    schema_name=AUDIT_SCHEMA,
    actor_cls="Account" if USE_ACTOR_CLS else None,
    actor_id_getter=lambda: ACTOR,
    client_address_getter=lambda: CLIENT_ADDR,
)

Account: type[t.Any] | None = None
if USE_ACTOR_CLS:

    class Account(db.Model):  # ty: ignore[unsupported-base]
        __tablename__ = "compat_account"

        id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
        name: Mapped[str | None] = mapped_column(sa.Text)


class Item(db.Model, Audit):  # ty: ignore[unsupported-base]
    __tablename__ = "compat_item"
    __audit_args__: t.ClassVar[dict[str, t.Any]] = {"exclude": ["secret"]}

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    name: Mapped[str | None] = mapped_column(sa.Text)
    secret: Mapped[str | None] = mapped_column(sa.Text)


class Membership(db.Model, Audit):  # ty: ignore[unsupported-base]
    """Composite key whose column order differs from its name order."""

    __tablename__ = "compat_membership"

    tenant_id: Mapped[int] = mapped_column(
        sa.Integer, primary_key=True, autoincrement=False
    )
    account_id: Mapped[int] = mapped_column(
        sa.Integer, primary_key=True, autoincrement=False
    )
    name: Mapped[str | None] = mapped_column(sa.Text)


class Reading(db.Model, Audit):  # ty: ignore[unsupported-base]
    """Key whose text depends on the time zone of the session."""

    __tablename__ = "compat_reading"

    at: Mapped[t.Any] = mapped_column(sa.DateTime(timezone=True), primary_key=True)
    name: Mapped[str | None] = mapped_column(sa.Text)


class StagedDocument(db.Model, DocumentStaging, Audit):  # ty: ignore[unsupported-base]
    __tablename__ = "compat_document"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    title: Mapped[str | None] = mapped_column(sa.Text)


compat_sum = PGAggregate(
    schema=AGGREGATE_SCHEMA,
    signature="compat_sum(numeric)",
    definition="(SFUNC = numeric_add, STYPE = numeric, INITCOND = '0')",
)

db.init_app(app)
audit.init_app(app, db)
attach_listener(actor_id_getter=lambda: ACTOR_NAME)
register_entities([compat_sum])
