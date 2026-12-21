import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from .app import Article, Counter, Tagged, audit, db


@pytest.fixture
def audit_getters(monkeypatch):
    monkeypatch.setattr(audit, "get_actor_id", lambda: "test_actor")
    monkeypatch.setattr(audit, "get_client_addr", lambda: "127.0.0.1")


def cleanup_audited_row(model_cls: type, row_id: int) -> None:
    activity = audit.Activity.__table__
    transaction = audit.Transaction.__table__
    model_table = model_cls.__table__
    row_key = [str(row_id)]

    with Session(db.engine) as session:
        session.execute(sa.delete(model_table).where(model_table.c.id == row_id))
        rows = session.execute(
            sa.select(activity.c.id, activity.c.transaction_id).where(
                activity.c.table_name == model_cls.__tablename__,
                activity.c.row_key == row_key,
            )
        ).all()
        if rows:
            session.execute(
                sa.delete(activity).where(activity.c.id.in_([row.id for row in rows]))
            )
        tx_ids = {
            row.transaction_id for row in rows if row.transaction_id is not None
        }
        if tx_ids:
            session.execute(
                sa.delete(transaction).where(transaction.c.id.in_(tx_ids))
            )
        session.commit()


def assert_activity_has_transaction(model_cls: type, row_id: int) -> None:
    with Session(db.engine) as session:
        activities = session.scalars(
            sa.select(audit.Activity).where(
                audit.Activity.table_name == model_cls.__tablename__,
                audit.Activity.row_key == [str(row_id)],
            )
        ).all()
        assert len(activities) == 1
        activity = activities[0]
        assert activity.transaction_id is not None
        transaction = session.get(audit.Transaction, activity.transaction_id)
        assert transaction is not None
        assert transaction.actor_id == "test_actor"
        assert str(transaction.client_addr) == "127.0.0.1"


class TestNewRowsWithoutTrackedChanges:
    def test_server_default_only_row_gets_transaction(self, audit_getters):
        with Session(db.engine) as session:
            counter = Counter()
            session.add(counter)
            session.commit()
            counter_id = counter.id

        try:
            assert_activity_has_transaction(Counter, counter_id)
        finally:
            cleanup_audited_row(Counter, counter_id)

    def test_excluded_only_row_gets_transaction(self, audit_getters):
        with Session(db.engine) as session:
            tagged = Tagged(secret="hidden")
            session.add(tagged)
            session.commit()
            tagged_id = tagged.id

        try:
            assert_activity_has_transaction(Tagged, tagged_id)
        finally:
            cleanup_audited_row(Tagged, tagged_id)


class TestAuditDisable:
    def test_nested_disable_restores_state(self, audit_getters):
        row_id = 880001
        try:
            with Session(db.engine) as session:
                with audit.disable(session):
                    with audit.disable(session):
                        pass
                    assert audit.pg_audit_enabled is False
                    session.add(Article(id=row_id, name="nested-disabled"))
                    session.commit()
                assert audit.pg_audit_enabled is True

            with Session(db.engine) as session:
                activities = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(row_id)],
                    )
                ).all()
                assert activities == []
        finally:
            cleanup_audited_row(Article, row_id)

    def test_disable_survives_commit(self, audit_getters):
        row_ids = [880011, 880012, 880013]
        try:
            with Session(db.engine) as session:
                with audit.disable(session):
                    session.add(Article(id=row_ids[0], name="disabled-commit-1"))
                    session.commit()
                    session.add(Article(id=row_ids[1], name="disabled-commit-2"))
                    session.commit()
                assert audit.pg_audit_enabled is True

            with Session(db.engine) as session:
                session.add(Article(id=row_ids[2], name="enabled-after-disable"))
                session.commit()

            with Session(db.engine) as session:
                disabled_activities = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key.in_(
                            [[str(row_id)] for row_id in row_ids[:2]]
                        ),
                    )
                ).all()
                assert disabled_activities == []

                enabled_activities = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(row_ids[2])],
                    )
                ).all()
                assert len(enabled_activities) == 1
                assert enabled_activities[0].transaction_id is not None
        finally:
            for row_id in row_ids:
                cleanup_audited_row(Article, row_id)


class TestBulkOrmStatements:
    def test_bulk_update_and_delete_create_transaction_rows(self, audit_getters):
        name = "bulk-update-delete"
        with Session(db.engine) as session:
            article = Article(name=name)
            session.add(article)
            session.commit()
            article_id = article.id

        try:
            with Session(db.engine) as session:
                session.execute(
                    sa.update(Article)
                    .where(Article.id == article_id)
                    .values(name=f"{name}-updated")
                )
                session.commit()

            with Session(db.engine) as session:
                session.execute(sa.delete(Article).where(Article.id == article_id))
                session.commit()

            with Session(db.engine) as session:
                activities = session.scalars(
                    sa.select(audit.Activity)
                    .where(audit.Activity.table_name == "article")
                    .where(audit.Activity.row_key == [str(article_id)])
                    .order_by(audit.Activity.id)
                ).all()

                assert [activity.verb for activity in activities] == [
                    "insert",
                    "update",
                    "delete",
                ]
                for activity in activities:
                    assert activity.transaction_id is not None
                    transaction = session.get(audit.Transaction, activity.transaction_id)
                    assert transaction is not None
                    assert transaction.actor_id == "test_actor"
                    assert str(transaction.client_addr) == "127.0.0.1"
        finally:
            cleanup_audited_row(Article, article_id)
