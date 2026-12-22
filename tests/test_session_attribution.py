"""Attribution and disabling for sessions with unusual binds or statements."""

import itertools
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from tests.app import Article, audit, db
from tests.test_core import audit_getters, cleanup_audited_row  # noqa: F401

pytestmark = pytest.mark.usefixtures("test_client", "audit_getters")

_row_ids = itertools.count(770001)


class SqliteBase(DeclarativeBase):
    pass


class SqliteNote(SqliteBase):
    __tablename__ = "lite_note"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str | None]


@pytest.fixture
def row_id():
    row_id = next(_row_ids)
    yield row_id
    cleanup_audited_row(Article, row_id)


@pytest.fixture
def sqlite_engine():
    engine = sa.create_engine("sqlite://")
    SqliteBase.metadata.create_all(engine)
    yield engine
    engine.dispose()


def actors(row_id: int) -> list[str | None]:
    """Return the actor of every activity of an article, oldest first."""
    activity = audit.Activity.__table__
    transaction = audit.Transaction.__table__
    with db.engine.connect() as connection:
        return list(
            connection.scalars(
                sa.select(transaction.c.actor_id)
                .select_from(activity.outerjoin(transaction))
                .where(
                    activity.c.table_name == "article",
                    activity.c.row_key == [str(row_id)],
                )
                .order_by(activity.c.id)
            )
        )


def rename(session: Session, row_id: int, name: str) -> None:
    session.execute(sa.update(Article).where(Article.id == row_id).values(name=name))


class TestDisable:
    def test_other_dialects_are_left_alone(self, sqlite_engine, row_id):
        binds: dict[Any, Any] = {Article: db.engine, audit.Transaction: db.engine}
        with Session(sqlite_engine, binds=binds) as session:
            with audit.disable(session):
                session.add(SqliteNote(id=1, name="note"))
                session.add(Article(id=row_id, name="a"))
                session.commit()
                assert session.get(SqliteNote, 1) is not None
            rename(session, row_id, "b")
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_session_without_postgresql(self, sqlite_engine):
        with Session(sqlite_engine) as session:
            session.add(SqliteNote(id=1))
            session.flush()
            with audit.disable(session):
                session.add(SqliteNote(id=2))
                session.commit()

    @pytest.mark.parametrize("bind_transaction", [True, False])
    @pytest.mark.parametrize("already_begun", [True, False])
    def test_session_with_only_mapped_binds(
        self, row_id, bind_transaction, already_begun
    ):
        binds: dict[Any, Any] = {Article: db.engine}
        if bind_transaction:
            binds[audit.Transaction] = db.engine
        with Session(binds=binds) as session:
            if already_begun:
                assert session.get(Article, row_id) is None
            with audit.disable(session):
                session.add(Article(id=row_id, name="a"))
                session.flush()
            rename(session, row_id, "b")
            session.commit()
        assert actors(row_id) == ["test_actor" if bind_transaction else None]

    def test_savepoint_rollback_with_only_mapped_binds(self, row_id):
        binds: dict[Any, Any] = {Article: db.engine, audit.Transaction: db.engine}
        with Session(binds=binds) as session:
            with audit.disable(session):
                session.add(Article(id=row_id, name="a"))
                session.flush()
                savepoint = session.begin_nested()
                rename(session, row_id, "b")
                savepoint.rollback()
                rename(session, row_id, "c")
            session.commit()
        assert actors(row_id) == []
