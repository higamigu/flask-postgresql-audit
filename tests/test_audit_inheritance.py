"""Audit configuration, activity and row keys of models that use inheritance."""

import pytest
import sqlalchemy as sa
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import orm

from flask_postgresql_audit import PostgreSQLAudit
from tests.app import JtiChild, JtiParent, audit, db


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
