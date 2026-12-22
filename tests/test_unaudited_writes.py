"""Session writes that change no audited table, or only through a cascade."""

import functools
import gc
import itertools
import logging
import sys
import uuid
import weakref
from typing import Any, cast

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError, IntegrityError, PendingRollbackError
from sqlalchemy.orm import DeclarativeBase, Session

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

    @pytest.mark.parametrize("how", ["flush", "orm", "core", "text"])
    def test_has_the_actor_of_a_cascade_when_the_connection_commits(self, family, how):
        with db.engine.connect() as connection, Session(connection) as session:
            delete_parent(session, family, how)
            # Not only at the commit: the row is complete right after the write.
            table = audit.Transaction.__table__
            assert session.scalars(
                sa.select(table.c.actor_id).where(
                    table.c.native_transaction_id == sa.func.pg_current_xact_id()
                )
            ).all() == ["test_actor"]
            connection.commit()
        assert actors(family, "cascade_child") == ["test_actor"]

    def test_keeps_the_actor_after_a_write_without_one(self, row_id, monkeypatch):
        """For example an unaudited write after a logout."""
        with Session(db.engine) as session:
            insert_parent(session, row_id, "orm")
            monkeypatch.setattr(audit, "get_actor_id", lambda: None)
            session.execute(
                sa.update(CascadeParent)
                .where(CascadeParent.id == row_id)
                .values(name="a")
            )
            insert_article_directly(session, row_id)
            session.commit()
        assert actors(row_id) == ["test_actor"]

    @pytest.mark.parametrize("direct_write", [True, False])
    def test_keeps_the_actor_for_an_audited_write_without_one(
        self, row_id, monkeypatch, direct_write
    ):
        with Session(db.engine) as session:
            insert_parent(session, row_id, "orm")
            if direct_write:
                insert_article_directly(session, row_id)
            monkeypatch.setattr(audit, "get_actor_id", lambda: None)
            session.execute(sa.insert(CascadeChild).values(id=row_id, parent_id=row_id))
            session.commit()
        assert actors(row_id, "cascade_child") == ["test_actor"]
        assert actors(row_id) == ["test_actor"] * direct_write

    @pytest.mark.parametrize("audited", [True, False])
    def test_does_not_give_a_direct_write_the_next_actor(
        self, row_id, monkeypatch, audited
    ):
        with Session(db.engine) as session:
            insert_parent(session, row_id, "orm")
            insert_article_directly(session, row_id)
            monkeypatch.setattr(audit, "get_actor_id", lambda: "other_actor")
            if audited:
                session.execute(sa.insert(CascadeChild).values(id=row_id))
            else:
                session.execute(
                    sa.update(CascadeParent)
                    .where(CascadeParent.id == row_id)
                    .values(name="a")
                )
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_does_not_give_an_anonymous_direct_write_the_next_actor(
        self, row_id, monkeypatch
    ):
        monkeypatch.setattr(audit, "get_actor_id", lambda: None)
        with Session(db.engine) as session:
            insert_parent(session, row_id, "orm")
            insert_article_directly(session, row_id)
            monkeypatch.setattr(audit, "get_actor_id", lambda: "other_actor")
            session.execute(sa.delete(CascadeParent).where(CascadeParent.id == 0))
            session.commit()
        assert actors(row_id) == [None]

    @pytest.mark.parametrize("strict", ["wrapper", "wrapped"])
    def test_with_a_decorated_get_bind(self, row_id, strict):
        """Both functions must accept the arguments, whichever is inspected."""

        def get_bind_strictly(self, mapper=None, clause=None):
            return db.engine

        def get_bind(self, *args, **kwargs):
            return db.engine

        if strict == "wrapper":
            wrapper = functools.wraps(get_bind)(get_bind_strictly)
        else:

            @functools.wraps(get_bind_strictly)
            def wrapper(*args, **kwargs):
                return get_bind_strictly(*args, **kwargs)

        with type("RoutingSession", (Session,), {"get_bind": wrapper})() as session:
            insert_parent(session, row_id, "orm")
            insert_article_directly(session, row_id)
            session.commit()
        assert actors(row_id) == ["test_actor"]

    @pytest.mark.skipif(
        sys.version_info < (3, 14), reason="annotations are evaluated earlier"
    )
    def test_with_a_get_bind_whose_annotations_cannot_be_evaluated(self, row_id):
        """For example with names that are only imported for type checking."""

        class RoutingSession(Session):
            def get_bind(self, mapper: Missing = None, **kw):  # noqa: F821  # ty: ignore
                return db.engine

        with RoutingSession() as session:
            insert_parent(session, row_id, "orm")
            insert_article_directly(session, row_id)
            session.commit()
        assert actors(row_id) == ["test_actor"]

    @pytest.mark.parametrize("error", [TypeError, ValueError])
    def test_with_a_get_bind_that_calls_a_stricter_function(self, row_id, error):
        """Its own signature does not show which arguments it accepts."""

        class RoutingSession(Session):
            def get_bind(self, *args, **kwargs):
                if not kwargs.keys() <= {"mapper", "clause"}:
                    raise error(f"unexpected arguments: {kwargs}")
                return self.choose_engine(*args, **kwargs)

            def choose_engine(self, mapper=None, clause=None):
                return db.engine

        with RoutingSession() as session:
            insert_parent(session, row_id, "orm")
            insert_article_directly(session, row_id)
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_with_a_cached_get_bind(self, family):
        """The cache accepts all arguments, so nothing has to wait for the commit."""

        class RoutingSession(Session):
            @functools.lru_cache  # noqa: B019
            def get_bind(self, mapper=None, clause=None, **kw):
                return db.engine

        table = audit.Transaction.__table__
        with RoutingSession() as session:
            delete_parent(session, family, "orm")
            assert session.scalars(
                sa.select(table.c.actor_id).where(
                    table.c.native_transaction_id == sa.func.pg_current_xact_id()
                )
            ).all() == ["test_actor"]

    def test_with_a_get_bind_that_is_not_hashable(self, row_id):
        class Router:
            __hash__: Any = None

            def __call__(self, *args, **kwargs):
                return db.engine

        with Session() as session:
            cast(Any, session).get_bind = Router()
            insert_parent(session, row_id, "orm")
            insert_article_directly(session, row_id)
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_does_not_keep_the_session_of_a_get_bind_function(self, row_id):
        session = Session()
        reference = weakref.ref(session)
        cast(Any, session).get_bind = lambda *_, session=session, **__: db.engine
        insert_parent(session, row_id, "orm")
        session.close()
        del session
        gc.collect()
        assert reference() is None

    @pytest.mark.parametrize("how", ["flush", "orm", "bulk", "core", "text"])
    def test_with_a_get_bind_that_takes_no_other_arguments(self, row_id, how):
        class RoutingSession(Session):
            def get_bind(self, mapper=None, clause=None):  # ty: ignore[incompatible-method-override]
                return db.engine

        before = transaction_ids()
        with RoutingSession() as session:
            insert_parent(session, row_id, how)
            session.commit()
            assert transaction_ids() == before
            delete_parent(session, row_id, "orm" if how == "bulk" else how)
            insert_article_directly(session, row_id)
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_needs_no_statements_without_an_actor_and_address(
        self, row_id, monkeypatch
    ):
        """Background workers often have neither."""
        monkeypatch.setattr(audit, "get_actor_id", lambda: None)
        monkeypatch.setattr(audit, "get_client_addr", lambda: None)
        statements = []

        def record(conn, cursor, statement, *_):
            statements.append(statement)

        with db.engine.connect() as connection:
            event.listen(connection, "before_cursor_execute", record)
            with Session(connection) as session:
                insert_parent(session, row_id, "orm")
                update = sa.update(CascadeParent).values(name="a")
                session.execute(update.where(CascadeParent.id == row_id))
                session.commit()
        assert not [s for s in statements if "pga_transaction" in s]

    def test_has_the_actor_of_a_textual_write_in_a_flush_listener(self, row_id):
        """An unaudited flush whose listener writes to an audited table."""

        def write(session, flush_context, instances):
            session.execute(
                sa.text(
                    "INSERT INTO article (id, name) VALUES (:id, 'a') "
                    "ON CONFLICT (id) DO UPDATE SET name = excluded.name"
                ),
                {"id": row_id},
            )

        with Session(db.engine) as session:
            event.listen(session, "before_flush", write)
            session.add(CascadeParent(id=row_id))
            session.commit()
        assert actors(row_id) == ["test_actor"]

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
    @pytest.mark.parametrize(
        "event_name", ["after_flush", "after_flush_postexec", "before_commit"]
    )
    def test_direct_writes_in_a_listener_keep_the_actor(self, row_id, event_name):
        """These run after the listeners of the audit."""
        written = []

        def write(session, *_):
            if not written:
                written.append(True)
                insert_article_directly(session, row_id)

        with Session(db.engine) as session:
            session.execute(
                sa.update(CascadeParent).where(CascadeParent.id == 0).values(name="a")
            )
            event.listen(session, event_name, write)
            session.add(CascadeParent(id=row_id))
            session.commit()
        assert written
        assert actors(row_id) == ["test_actor"]

    @pytest.mark.parametrize("commit_session", [True, False])
    def test_of_a_given_connection(self, row_id, commit_session):
        """Direct writes may follow the last use of the session."""
        with (
            db.engine.connect() as connection,
            connection.begin() as transaction,
            Session(connection) as session,
        ):
            insert_parent(session, row_id, "orm")
            if commit_session:
                session.commit()
            connection.execute(sa.insert(Article.__table__).values(id=row_id, name="a"))
            transaction.commit()
        assert actors(row_id) == ["test_actor"]

    def test_of_the_session_after_the_connection(self, row_id):
        """Nothing may begin a transaction on a connection that was committed."""
        with db.engine.connect() as connection:
            outer = connection.begin()
            with Session(connection) as session:
                insert_parent(session, row_id, "orm")
                outer.commit()
                session.commit()
                assert not connection.in_transaction()
                with connection.begin():
                    pass

    def test_of_a_given_connection_before_the_next_write(self, family):
        """The session does not know that its connection was committed."""
        with db.engine.connect() as connection, Session(connection) as session:
            insert_parent(session, 0, "orm")
            session.execute(sa.delete(CascadeParent).where(CascadeParent.id == 0))
            connection.commit()
            delete_parent(session, family, "text")
            connection.commit()
        assert actors(family, "cascade_child") == ["test_actor"]

    def test_forgets_the_actor_of_a_savepoint_that_was_rolled_back(
        self, row_id, monkeypatch
    ):
        with Session(db.engine) as session:
            savepoint = session.begin_nested()
            insert_parent(session, row_id, "orm")
            savepoint.rollback()
            monkeypatch.setattr(audit, "get_actor_id", lambda: None)
            session.execute(sa.insert(Article).values(id=row_id, name="a"))
            session.commit()
        assert actors(row_id) == [None]

    def test_forgets_a_rolled_back_actor_without_a_client_address(
        self, row_id, monkeypatch
    ):
        with Session(db.engine) as session:
            savepoint = session.begin_nested()
            insert_parent(session, row_id, "orm")
            savepoint.rollback()
            monkeypatch.setattr(audit, "get_actor_id", lambda: None)
            monkeypatch.setattr(audit, "get_client_addr", lambda: None)
            session.execute(sa.insert(Article).values(id=row_id, name="a"))
            session.commit()
        assert actors(row_id) == [None]

    def test_keeps_the_actor_of_a_write_after_the_savepoint(self, row_id, monkeypatch):
        with Session(db.engine) as session:
            insert_parent(session, row_id, "orm")
            savepoint = session.begin_nested()
            session.execute(sa.select(1))  # sends the SAVEPOINT
            savepoint.rollback()
            session.execute(sa.delete(CascadeParent).where(CascadeParent.id == 0))
            monkeypatch.setattr(audit, "get_actor_id", lambda: None)
            session.execute(sa.insert(Article).values(id=row_id, name="a"))
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_keeps_the_actor_of_a_write_before_the_savepoint(self, row_id):
        with Session(db.engine) as session:
            insert_parent(session, row_id, "orm")
            savepoint = session.begin_nested()
            session.execute(sa.select(1))  # sends the SAVEPOINT
            savepoint.rollback()
            insert_article_directly(session, row_id)
            session.commit()
        assert actors(row_id) == ["test_actor"]

    @pytest.mark.parametrize("how", ["flush", "orm", "unaudited"])
    def test_keeps_the_actor_from_before_a_savepoint_after_a_logout(
        self, row_id, monkeypatch, how
    ):
        with Session(db.engine) as session:
            insert_parent(session, row_id, "flush")
            savepoint = session.begin_nested()
            session.execute(sa.select(1))  # sends the SAVEPOINT
            savepoint.rollback()
            monkeypatch.setattr(audit, "get_actor_id", lambda: None)
            if how == "flush":
                session.add(Article(id=row_id, name="a"))
            elif how == "orm":
                session.execute(sa.insert(Article).values(id=row_id, name="a"))
            else:
                session.execute(sa.delete(CascadeParent).where(CascadeParent.id == 0))
                insert_article_directly(session, row_id)
            session.commit()
        assert actors(row_id) == ["test_actor"]

    @pytest.mark.parametrize("release_inner", [True, False])
    @pytest.mark.parametrize("audited", [True, False])
    def test_forgets_only_the_actor_of_the_savepoint_that_was_rolled_back(
        self, row_id, monkeypatch, audited, release_inner
    ):
        with Session(db.engine) as session:
            insert_parent(session, row_id, "orm")
            monkeypatch.setattr(audit, "get_actor_id", lambda: "other_actor")
            savepoint = session.begin_nested()
            session.execute(sa.select(1))  # sends the SAVEPOINT
            inner = session.begin_nested()
            if audited:
                session.execute(sa.insert(CascadeChild).values(id=row_id))
            else:
                session.execute(sa.delete(CascadeParent).where(CascadeParent.id == 0))
            if release_inner:
                inner.commit()
            savepoint.rollback()
            insert_article_directly(session, row_id)
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_keeps_the_actor_of_a_savepoint_when_an_inner_one_is_rolled_back(
        self, row_id, monkeypatch
    ):
        with Session(db.engine) as session:
            session.begin_nested()
            insert_parent(session, row_id, "orm")
            inner = session.begin_nested()
            session.execute(sa.select(1))  # sends the SAVEPOINT
            inner.rollback()
            monkeypatch.setattr(audit, "get_actor_id", lambda: None)
            session.execute(sa.insert(Article).values(id=row_id, name="a"))
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_after_a_failed_commit_of_the_connection(self, row_id):
        """The next write reports the failed transaction as it does without audits."""
        with db.engine.connect() as connection, Session(connection) as session:
            insert_parent(session, row_id, "orm")
            session.execute(
                sa.text(
                    "CREATE TEMPORARY TABLE deferred_check "
                    "(id int UNIQUE DEFERRABLE INITIALLY DEFERRED)"
                )
            )
            connection.execute(sa.text("INSERT INTO deferred_check VALUES (1), (1)"))
            with pytest.raises(IntegrityError):
                connection.commit()
            with pytest.raises(PendingRollbackError):
                insert_parent(session, row_id, "orm")

    def test_forgets_the_actor_of_an_earlier_transaction(self, row_id):
        with db.engine.connect() as connection:
            with Session(connection) as session:
                insert_parent(session, row_id, "orm")
                session.rollback()
            with connection.begin():
                connection.execute(
                    sa.insert(Article.__table__).values(id=row_id, name="a")
                )
        assert actors(row_id) == [None]

    def test_in_a_transaction_that_became_read_only(self, row_id, messages):
        with Session(db.engine) as session:
            insert_parent(session, row_id, "orm")
            session.execute(sa.text("SET TRANSACTION READ ONLY"))
            session.commit()
        with Session(db.engine) as session:
            assert session.get(CascadeParent, row_id) is not None
        assert messages() == []

    @pytest.mark.parametrize("prepare", [True, False])
    def test_with_two_phases(self, row_id, monkeypatch, prepare):
        """The server may not allow prepared transactions, so only see what is sent."""
        seen = []

        def record(dialect, connection, *_, **__):
            table = audit.Transaction.__table__
            seen.append(
                connection.scalars(
                    sa.select(table.c.actor_id).where(
                        table.c.native_transaction_id == sa.func.pg_current_xact_id()
                    )
                ).all()
            )

        dialect = type(db.engine.dialect)
        monkeypatch.setattr(dialect, "do_begin_twophase", lambda *args: None)
        monkeypatch.setattr(dialect, "do_prepare_twophase", record)
        monkeypatch.setattr(dialect, "do_commit_twophase", record)
        with db.engine.connect() as connection:
            transaction = connection.begin_twophase()
            with Session(connection) as session:
                insert_parent(session, row_id, "orm")
                insert_article_directly(session, row_id)
                if prepare:
                    transaction.prepare()
                transaction.commit()
        assert seen == [["test_actor"]] * (1 + prepare)

    def test_inside_the_block_of_a_savepoint_that_was_rolled_back(
        self, row_id, messages
    ):
        """No statement is possible there, so a direct write may stay anonymous."""
        with db.engine.connect() as connection:
            outer = connection.begin()
            with Session(connection) as session:
                insert_parent(session, row_id, "orm")
                with connection.begin_nested() as savepoint:
                    savepoint.rollback()
                    outer.commit()
        with Session(db.engine) as session:
            assert session.get(CascadeParent, row_id) is not None
        (message,) = messages()
        assert "Could not check whether audited changes" in message

    def test_after_a_failed_direct_statement(self, row_id, messages):
        """PostgreSQL turns this commit into a rollback, without an error."""
        with Session(db.engine) as session:
            insert_parent(session, row_id, "flush")
            with pytest.raises(DBAPIError):
                session.connection().execute(sa.text("SELECT 1 / 0"))
            session.commit()
        with Session(db.engine) as session:
            assert session.get(CascadeParent, row_id) is None
        assert messages() == []

    @pytest.fixture
    def role(self):
        """A role without privileges on the audit tables."""
        role = f"pga_no_access_{uuid.uuid4().hex[:12]}"
        with db.engine.begin() as connection:
            connection.execute(sa.text(f"CREATE ROLE {role}"))
        yield role
        with db.engine.begin() as connection:
            connection.execute(sa.text(f"DROP ROLE {role}"))

    def test_by_a_role_without_access_keeps_the_write(self, row_id, role, messages):
        with Session(db.engine) as session:
            insert_parent(session, row_id, "orm")
            session.execute(sa.text(f"SET LOCAL ROLE {role}"))
            session.commit()
        with Session(db.engine) as session:
            assert session.get(CascadeParent, row_id) is not None
        (message,) = messages()
        assert "permission denied" in message

    def test_after_the_audit_tables_were_renamed(self, row_id, messages):
        """A migration can also drop them, see test_session_in_migrations.py."""
        table = f"{audit.context['schema_prefix']}pga_transaction"
        renamed = table.replace("pga_transaction", "renamed")
        with Session(db.engine) as session:
            insert_parent(session, row_id, "orm")
            session.execute(sa.text(f"ALTER TABLE {table} RENAME TO renamed"))
            session.commit()
        with db.engine.begin() as connection:
            connection.execute(
                sa.text(f"ALTER TABLE {renamed} RENAME TO pga_transaction")
            )
        with Session(db.engine) as session:
            assert session.get(CascadeParent, row_id) is not None
        assert messages() == []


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

    @pytest.mark.parametrize("same_table", [True, False])
    def test_flush_of_another_class_for_an_audited_table_fails(
        self, unmigrated, row_id, same_table
    ):
        class Base(DeclarativeBase):
            pass

        class PlainArticle(Base):
            __table__ = (
                Article.__table__
                if same_table
                else Article.__table__.to_metadata(Base.metadata)
            )

        with (
            Session(unmigrated) as session,
            pytest.raises(ImproperlyConfigured, match="xid8 is required"),
        ):
            session.add(PlainArticle(id=row_id, name="a"))
            session.flush()
