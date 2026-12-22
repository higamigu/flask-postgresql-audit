"""Session writes that change no audited table, or only through a cascade."""

import itertools
import logging
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.orm import Session

from flask_postgresql_audit import core
from flask_postgresql_audit.core import ImproperlyConfigured
from tests.app import Article, CascadeChild, CascadeParent, audit, db
from tests.test_core import audit_getters, cleanup_audited_row  # noqa: F401
from tests.test_session_attribution import actors, transaction_ids

pytestmark = pytest.mark.usefixtures("test_client", "audit_getters")

_row_ids = itertools.count(880001)


@pytest.fixture
def row_id():
    """A new ID. Rows of these tests that use it are deleted afterwards."""
    row_id = next(_row_ids)
    yield row_id
    cleanup_audited_row(CascadeChild, row_id)
    cleanup_audited_row(Article, row_id)
    with db.engine.begin() as connection:
        connection.execute(
            sa.delete(CascadeParent.__table__).where(CascadeParent.id == row_id)
        )


@pytest.fixture
def family(row_id):
    """An unaudited parent whose deletion cascades to an audited child."""
    with db.engine.begin() as connection:
        connection.execute(sa.text("SET LOCAL flask_pga.enable_audit = 'false'"))
        connection.execute(sa.insert(CascadeParent.__table__).values(id=row_id))
        connection.execute(
            sa.insert(CascadeChild.__table__).values(id=row_id, parent_id=row_id)
        )
    return row_id


@pytest.fixture
def messages(monkeypatch, caplog):
    monkeypatch.setattr(core.logger, "disabled", False)
    caplog.set_level(logging.WARNING, logger=core.logger.name)
    return lambda: [record.getMessage() for record in caplog.records]


def insert_parent(session: Session, row_id: int, how: str) -> None:
    if how == "flush":
        session.add(CascadeParent(id=row_id))
        session.flush()
    elif how == "orm":
        session.execute(sa.insert(CascadeParent).values(id=row_id))
    elif how == "bulk":
        session.execute(sa.insert(CascadeParent), [{"id": row_id}])
    elif how == "core":
        session.execute(sa.insert(CascadeParent.__table__).values(id=row_id))
    else:
        session.execute(
            sa.text("INSERT INTO cascade_parent (id) VALUES (:id)"), {"id": row_id}
        )


def delete_parent(session: Session, row_id: int, how: str) -> None:
    if how == "flush":
        session.delete(session.get_one(CascadeParent, row_id))
        session.flush()
    elif how == "orm":
        session.execute(sa.delete(CascadeParent).where(CascadeParent.id == row_id))
    elif how == "core":
        table = CascadeParent.__table__
        session.execute(sa.delete(table).where(table.c.id == row_id))
    else:
        session.execute(
            sa.text("DELETE FROM cascade_parent WHERE id = :id"), {"id": row_id}
        )


def insert_article_directly(session: Session, row_id: int) -> None:
    session.connection().execute(
        sa.insert(Article.__table__).values(id=row_id, name="a")
    )


class TestTransactionRow:
    @pytest.mark.parametrize("how", ["flush", "orm", "bulk", "core", "text"])
    def test_is_not_written_for_unaudited_tables(self, row_id, how):
        before = transaction_ids()
        with Session(db.engine) as session:
            insert_parent(session, row_id, how)
            session.commit()
        assert transaction_ids() == before

    @pytest.mark.parametrize("how", ["flush", "orm", "core", "text"])
    def test_has_the_actor_of_a_cascade(self, family, how):
        before = transaction_ids()
        with Session(db.engine) as session:
            delete_parent(session, family, how)
            session.commit()
        assert actors(family, "cascade_child") == ["test_actor"]
        assert len(transaction_ids() - before) == 1

    def test_has_the_actor_before_the_commit(self, family):
        """The caller may commit a given connection instead of the session."""
        with db.engine.connect() as connection, Session(connection) as session:
            delete_parent(session, family, "flush")
            connection.commit()
        assert actors(family, "cascade_child") == ["test_actor"]

    def test_has_the_actor_of_a_cascade_in_a_savepoint(self, family):
        with Session(db.engine) as session:
            with session.begin_nested():
                delete_parent(session, family, "orm")
            session.commit()
        assert actors(family, "cascade_child") == ["test_actor"]

    def test_has_the_actor_of_the_write_that_caused_the_cascade(
        self, family, row_id, monkeypatch
    ):
        """An earlier write that caused no activity does not count."""
        with Session(db.engine) as session:
            session.execute(
                sa.update(CascadeParent)
                .where(CascadeParent.id == row_id)
                .values(name="a")
            )
            monkeypatch.setattr(audit, "get_actor_id", lambda: "other_actor")
            delete_parent(session, family, "orm")
            session.commit()
        assert actors(family, "cascade_child") == ["other_actor"]

    @pytest.mark.parametrize("how", ["flush", "orm", "bulk", "core", "text"])
    def test_has_the_actor_of_a_later_direct_write(self, row_id, how):
        with Session(db.engine) as session:
            insert_parent(session, row_id, how)
            insert_article_directly(session, row_id)
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_has_the_actor_of_a_direct_write_after_a_savepoint(self, row_id):
        with Session(db.engine) as session:
            insert_parent(session, row_id, "orm")
            session.begin_nested()
            insert_article_directly(session, row_id)
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_is_shared_with_audited_writes(self, row_id):
        before = transaction_ids()
        with Session(db.engine) as session:
            insert_parent(session, row_id, "flush")
            session.add(Article(id=row_id, name="a"))
            session.commit()
        assert actors(row_id) == ["test_actor"]
        assert len(transaction_ids() - before) == 1

    def test_is_not_written_by_a_flush_without_changes(self, row_id):
        with Session(db.engine) as session:
            insert_parent(session, row_id, "orm")
            parent = session.get_one(CascadeParent, row_id)
            session.commit()
            before = transaction_ids()
            parent.name = parent.name
            session.commit()
        assert transaction_ids() == before


class TestStatementResult:
    def test_returned_rows(self, row_id):
        statement = sa.insert(CascadeParent).values(id=row_id, name="a")
        with Session(db.engine) as session:
            row = session.execute(
                statement.returning(CascadeParent.id, CascadeParent.name)
            ).one()
        assert tuple(row) == (row_id, "a")

    def test_returned_scalar(self, row_id):
        statement = sa.insert(CascadeParent).values(id=row_id)
        with Session(db.engine) as session:
            assert session.scalar(statement.returning(CascadeParent.id)) == row_id

    def test_returned_objects(self, row_id):
        statement = sa.insert(CascadeParent).returning(CascadeParent)
        with Session(db.engine) as session:
            parents = session.scalars(statement, [{"id": row_id, "name": "a"}]).all()
            assert [parent.name for parent in parents] == ["a"]
            assert parents[0] is session.get(CascadeParent, row_id)

    def test_rowcount(self, family):
        with Session(db.engine) as session:
            result: Any = session.execute(
                sa.text("DELETE FROM cascade_parent WHERE id = :id"), {"id": family}
            )
            assert result.rowcount == 1

    def test_listeners_added_later_still_run(self, row_id):
        seen = []

        def listener(state):
            seen.append(state.is_insert)

        with Session(db.engine) as session:
            event.listen(session, "do_orm_execute", listener)
            insert_parent(session, row_id, "orm")
        assert seen == [True]


class TestCommit:
    def test_after_a_failed_direct_statement(self, row_id):
        """PostgreSQL turns this commit into a rollback, without an error."""
        with Session(db.engine) as session:
            insert_parent(session, row_id, "flush")
            with pytest.raises(DBAPIError):
                session.connection().execute(sa.text("SELECT 1 / 0"))
            session.commit()
        with Session(db.engine) as session:
            assert session.get(CascadeParent, row_id) is None

    def test_does_not_hide_other_errors(self, row_id):
        """Hiding one would let the commit silently discard the write."""
        prefix = audit.context["schema_prefix"]
        with db.engine.connect() as connection:
            transaction = connection.begin()
            with Session(connection) as session:
                insert_parent(session, row_id, "flush")
                connection.execute(
                    sa.text(f"ALTER TABLE {prefix}pga_transaction RENAME TO renamed")
                )
                with pytest.raises(ProgrammingError, match="pga_transaction"):
                    session.commit()
            transaction.rollback()


@pytest.fixture
def unmigrated():
    """A connection to a database that still has the column type from before 1.2.0."""
    prefix = audit.context["schema_prefix"]
    with db.engine.connect() as connection:
        transaction = connection.begin()
        connection.execute(
            sa.text(
                f"ALTER TABLE {prefix}pga_transaction ALTER COLUMN "
                "native_transaction_id TYPE bigint USING "
                "native_transaction_id::text::bigint"
            )
        )
        verified = set(audit._verified_binds)
        audit._verified_binds.clear()
        yield connection
        transaction.rollback()
        audit._verified_binds.update(verified)


class TestBeforeTheXid8Migration:
    @pytest.mark.parametrize("how", ["flush", "orm", "bulk", "core"])
    def test_unaudited_writes_succeed(self, unmigrated, row_id, how):
        with Session(unmigrated) as session:
            insert_parent(session, row_id, how)
            session.flush()
            assert session.get(CascadeParent, row_id) is not None

    def test_unaudited_write_in_a_cte_succeeds(self, unmigrated, row_id):
        insert = sa.insert(CascadeParent).values(id=row_id).returning(CascadeParent.id)
        with Session(unmigrated) as session:
            assert session.scalar(sa.select(insert.cte())) == row_id

    def test_warns_once_per_bind(self, unmigrated, row_id, messages):
        with Session(unmigrated) as session:
            insert_parent(session, row_id, "flush")
            session.execute(
                sa.update(CascadeParent)
                .where(CascadeParent.id == row_id)
                .values(name="a")
            )
        assert len([m for m in messages() if "bigint-to-xid8" in m]) == 1

    @pytest.mark.parametrize("how", ["flush", "orm", "core"])
    def test_audited_writes_fail(self, unmigrated, row_id, how):
        with (
            Session(unmigrated) as session,
            pytest.raises(ImproperlyConfigured, match="xid8 is required"),
        ):
            if how == "flush":
                session.add(Article(id=row_id, name="a"))
                session.flush()
            else:
                target: Any = Article if how == "orm" else Article.__table__
                session.execute(sa.insert(target).values(id=row_id, name="a"))

    @pytest.mark.parametrize(
        "statement",
        [
            sa.text("INSERT INTO cascade_parent (id) VALUES (1)"),
            sa.insert(sa.table("article", sa.column("id"))).values(id=1),
            sa.insert(CascadeParent)
            .values(id=1)
            .add_cte(sa.delete(Article).where(Article.id == 1).cte()),
            sa.insert(CascadeParent)
            .values(id=1)
            .add_cte(sa.text("DELETE FROM article WHERE id = 1").columns().cte()),
        ],
        ids=["text", "same-name", "audited-cte", "text-cte"],
    )
    def test_writes_that_may_be_audited_fail(self, unmigrated, statement):
        with (
            Session(unmigrated) as session,
            pytest.raises(ImproperlyConfigured, match="xid8 is required"),
        ):
            session.execute(statement)
