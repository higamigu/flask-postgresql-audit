"""Audit configuration, activity and row keys of models that use inheritance."""

import pytest
import sqlalchemy as sa
from sqlalchemy import orm

from tests.app import JtiChild, JtiParent, db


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
