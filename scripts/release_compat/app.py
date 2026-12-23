"""Application used by check_release_compat.py.

It runs under both the previous release and the current checkout, so it may use
only API that exists in both.
"""

import os

import sqlalchemy as sa
from flask import Flask
from flask_sqlalchemy import SQLAlchemy

from flask_postgresql_audit import Audit, PostgreSQLAudit

ACTOR = "compat-actor"
CLIENT_ADDR = "192.0.2.10"

app = Flask(__name__)
app.config["SQLALCHEMY_DATABASE_URI"] = os.environ["COMPAT_DATABASE_URL"]
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
    "connect_args": {"options": "-c TimeZone=Asia/Jakarta"}
}

db = SQLAlchemy()
audit = PostgreSQLAudit(
    schema_name=os.environ.get("COMPAT_SCHEMA") or None,
    actor_id_getter=lambda: ACTOR,
    client_address_getter=lambda: CLIENT_ADDR,
)


class Item(db.Model, Audit):  # ty: ignore[unsupported-base]
    __tablename__ = "compat_item"

    id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.Text)


class Membership(db.Model, Audit):  # ty: ignore[unsupported-base]
    """Composite key whose column order differs from its name order."""

    __tablename__ = "compat_membership"

    tenant_id = sa.Column(sa.Integer, primary_key=True, autoincrement=False)
    account_id = sa.Column(sa.Integer, primary_key=True, autoincrement=False)
    name = sa.Column(sa.Text)


class Reading(db.Model, Audit):  # ty: ignore[unsupported-base]
    """Key whose text depends on the time zone of the session."""

    __tablename__ = "compat_reading"

    at = sa.Column(sa.DateTime(timezone=True), primary_key=True)
    name = sa.Column(sa.Text)


db.init_app(app)
audit.init_app(app, db)
