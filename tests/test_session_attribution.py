"""Attribution and disabling for sessions with unusual binds or statements."""

import contextlib
import itertools
import logging
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import Delete, Insert, Update, event
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from flask_postgresql_audit import core
from flask_postgresql_audit.core import _is_dml_statement
from tests.app import Article, User, audit, db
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


def actors(row_id: int, table_name: str = "article") -> list[str | None]:
    """Return the actor of every activity of a row, oldest first."""
    activity = audit.Activity.__table__
    transaction = audit.Transaction.__table__
    with db.engine.connect() as connection:
        return list(
            connection.scalars(
                sa.select(transaction.c.actor_id)
                .select_from(
                    activity.outerjoin(
                        transaction, activity.c.transaction_id == transaction.c.id
                    )
                )
                .where(
                    activity.c.table_name == table_name,
                    activity.c.row_key == [str(row_id)],
                )
                .order_by(activity.c.id)
            )
        )


def transaction_ids() -> set[int]:
    with db.engine.connect() as connection:
        return set(connection.scalars(sa.select(audit.Transaction.__table__.c.id)))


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
        assert actors(row_id) == ["test_actor"]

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

    def test_direct_writes_on_a_bound_connection(self, row_id):
        insert = sa.insert(Article.__table__)
        with db.engine.connect() as connection, Session(bind=connection) as session:
            with audit.disable(session):
                connection.execute(insert.values(id=row_id, name="a"))
            rename(session, row_id, "b")
            session.commit()
            connection.commit()
        assert actors(row_id) == ["test_actor"]

    @pytest.mark.parametrize("nested", [1, 2])
    def test_savepoint_rolled_back_after_the_block(self, row_id, nested):
        with Session(db.engine) as session:
            session.add(Article(id=row_id, name="a"))
            session.flush()
            with audit.disable(session):
                savepoint = session.begin_nested()
                for _ in range(nested - 1):
                    session.begin_nested()
                rename(session, row_id, "b")
            savepoint.rollback()
            rename(session, row_id, "c")
            session.commit()
        assert actors(row_id) == ["test_actor", "test_actor"]

    @pytest.mark.parametrize("end", ["commit", "rollback"])
    @pytest.mark.parametrize("write", [True, False])
    def test_savepoints_after_the_block(self, row_id, end, write):
        with Session(db.engine) as session:
            with audit.disable(session):
                savepoint = session.begin_nested()
                session.get(Article, row_id)
            later_savepoint = session.begin_nested()
            session.get(Article, row_id)
            if write:
                session.execute(sa.insert(Article).values(id=row_id, name="a"))
            getattr(later_savepoint, end)()
            savepoint.rollback()
            session.execute(sa.insert(Article).values(id=row_id, name="b"))
            session.commit()
        assert actors(row_id) == ["test_actor"]

    @pytest.mark.parametrize("end", ["rollback", "close"])
    def test_external_transaction_after_the_block(self, row_id, end):
        with db.engine.connect() as connection, connection.begin():
            session = Session(connection, join_transaction_mode="create_savepoint")
            with audit.disable(session):
                session.get(Article, row_id)
                session.commit()
                session.get(Article, row_id)
            getattr(session, end)()
            session.execute(sa.insert(Article).values(id=row_id, name="a"))
            session.commit()
            session.close()
        assert actors(row_id) == ["test_actor"]

    def test_sessions_that_share_a_connection(self, row_id):
        with db.engine.connect() as connection, connection.begin():
            first = Session(connection, join_transaction_mode="create_savepoint")
            second = Session(connection, join_transaction_mode="create_savepoint")
            with audit.disable(first):
                second.get(Article, row_id)
                second.commit()
                first.execute(sa.insert(Article).values(id=row_id, name="a"))
            first.commit()
        assert actors(row_id) == []

    @pytest.mark.parametrize("savepoint", [True, False])
    def test_connection_with_a_failed_transaction(self, row_id, savepoint):
        with Session(db.engine) as session:
            if savepoint:
                session.begin_nested()
            with pytest.raises(DBAPIError):
                session.execute(sa.text("SELECT 1 / 0"))
            with audit.disable(session):
                session.rollback()
                session.execute(sa.insert(Article).values(id=row_id, name="a"))
            rename(session, row_id, "b")
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_failed_flush_on_a_bound_connection(self, row_id):
        with db.engine.connect() as connection, Session(connection) as session:
            session.execute(sa.insert(Article).values(id=row_id, name="a"))
            session.commit()
            session.add(Article(id=row_id, name="duplicate"))
            with pytest.raises(DBAPIError):
                session.flush()
            with audit.disable(session):
                session.rollback()
                rename(session, row_id, "b")
            rename(session, row_id, "c")
            session.commit()
            connection.commit()
        assert actors(row_id) == ["test_actor"] * 2

    def test_direct_writes_on_a_connection_from_get_bind(self, row_id):
        with db.engine.connect() as connection:

            class RoutingSession(Session):
                def get_bind(self, *args, **kwargs):
                    return connection

            with RoutingSession() as session:
                with audit.disable(session):
                    connection.execute(
                        sa.insert(Article.__table__).values(id=row_id, name="a")
                    )
                session.commit()
            connection.commit()
        assert actors(row_id) == []

    def test_savepoint_rollback_sends_nothing_unless_disabled(self, row_id):
        statements = []

        def record(conn, cursor, statement, *_):
            statements.append(statement)

        event.listen(db.engine, "before_cursor_execute", record)
        try:
            with Session(db.engine) as session:
                session.add(Article(id=row_id, name="a"))
                session.flush()
                session.begin_nested().rollback()
                session.rollback()
        finally:
            event.remove(db.engine, "before_cursor_execute", record)
        assert not [s for s in statements if "enable_audit" in s and "SET" in s]


class TestEnabledFlag:
    @pytest.fixture(autouse=True)
    def restore_flag(self):
        yield
        audit.pg_audit_enabled = True

    @pytest.mark.parametrize("write", ["flush", "dml", "text"])
    def test_writes_are_recorded_again_in_an_open_transaction(self, row_id, write):
        with Session(db.engine) as session:
            audit.pg_audit_enabled = False
            session.execute(sa.insert(Article).values(id=row_id, name="a"))
            audit.pg_audit_enabled = True
            if write == "flush":
                session.get_one(Article, row_id).name = "b"
                session.flush()
            elif write == "dml":
                rename(session, row_id, "b")
            else:
                session.execute(
                    sa.text("UPDATE article SET name = 'b' WHERE id = :id"),
                    {"id": row_id},
                )
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_disabled_session_stays_disabled(self, row_id):
        with Session(db.engine) as session:
            audit.pg_audit_enabled = False
            session.execute(sa.insert(Article).values(id=row_id, name="a"))
            audit.pg_audit_enabled = True
            with audit.disable(session):
                rename(session, row_id, "b")
            rename(session, row_id, "c")
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_session_without_a_bind_for_the_transaction_table(self, row_id):
        with Session(binds={Article: db.engine}) as session:
            audit.pg_audit_enabled = False
            session.execute(sa.insert(Article).values(id=row_id, name="a"))
            audit.pg_audit_enabled = True
            rename(session, row_id, "b")
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_savepoint_after_the_flag_was_restored(self, row_id):
        with Session(db.engine) as session:
            audit.pg_audit_enabled = False
            session.execute(sa.insert(Article).values(id=row_id, name="a"))
            audit.pg_audit_enabled = True
            with session.begin_nested():
                rename(session, row_id, "b")
            rename(session, row_id, "c")
            session.commit()
        assert actors(row_id) == ["test_actor"] * 2

    def test_savepoint_from_before_the_flag_was_restored(self, row_id):
        with Session(db.engine) as session:
            audit.pg_audit_enabled = False
            session.execute(sa.insert(Article).values(id=row_id, name="a"))
            savepoint = session.begin_nested()
            audit.pg_audit_enabled = True
            rename(session, row_id, "b")
            savepoint.rollback()
            rename(session, row_id, "c")
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_setting_is_sent_once(self, row_id):
        statements = []

        def record(conn, cursor, statement, *_):
            statements.append(statement)

        with Session(db.engine) as session:
            audit.pg_audit_enabled = False
            session.execute(sa.insert(Article).values(id=row_id, name="a"))
            audit.pg_audit_enabled = True
            event.listen(db.engine, "before_cursor_execute", record)
            try:
                for name in ("b", "c", "d"):
                    rename(session, row_id, name)
            finally:
                event.remove(db.engine, "before_cursor_execute", record)
            session.commit()
        assert len([s for s in statements if "enable_audit" in s]) == 1

    @pytest.mark.parametrize("write", ["flush", "dml", "text"])
    def test_writes_are_not_recorded_in_a_transaction_from_before(self, row_id, write):
        with Session(db.engine) as session:
            session.execute(sa.text("SELECT 1"))
            audit.pg_audit_enabled = False
            if write == "flush":
                session.add(Article(id=row_id, name="a"))
                session.flush()
            elif write == "dml":
                session.execute(sa.insert(Article).values(id=row_id, name="a"))
            else:
                session.execute(
                    sa.text("INSERT INTO article (id, name) VALUES (:id, 'a')"),
                    {"id": row_id},
                )
            session.commit()
        assert actors(row_id) == []

    def test_disabling_is_sent_once(self, row_id):
        statements = []

        def record(conn, cursor, statement, *_):
            statements.append(statement)

        with Session(db.engine) as session:
            session.execute(sa.insert(Article).values(id=row_id, name="a"))
            audit.pg_audit_enabled = False
            event.listen(db.engine, "before_cursor_execute", record)
            try:
                for name in ("b", "c", "d"):
                    rename(session, row_id, name)
            finally:
                event.remove(db.engine, "before_cursor_execute", record)
            session.commit()
        assert actors(row_id) == ["test_actor"]
        assert len([s for s in statements if "enable_audit" in s]) == 1

    @pytest.mark.parametrize("already_begun", [True, False])
    def test_flag_stays_off_after_a_disable_block(self, row_id, already_begun):
        with Session(db.engine) as session:
            if already_begun:
                session.execute(sa.text("SELECT 1"))
            audit.pg_audit_enabled = False
            with audit.disable(session):
                session.execute(sa.text("SELECT 1"))
            session.execute(sa.insert(Article).values(id=row_id, name="a"))
            audit.pg_audit_enabled = True
            rename(session, row_id, "b")
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_direct_write_after_a_disable_block_while_the_flag_is_off(self, row_id):
        with Session(db.engine) as session:
            audit.pg_audit_enabled = False
            with audit.disable(session):
                session.execute(sa.text("SELECT 1"))
            session.connection().execute(
                sa.insert(Article.__table__).values(id=row_id, name="a")
            )
            session.commit()
        assert actors(row_id) == []

    def test_flag_turned_off_inside_a_savepoint(self, row_id):
        with Session(db.engine) as session:
            session.execute(sa.text("SELECT 1"))
            savepoint = session.begin_nested()
            audit.pg_audit_enabled = False
            session.execute(sa.insert(Article).values(id=row_id, name="a"))
            savepoint.rollback()
            session.execute(sa.insert(Article).values(id=row_id, name="b"))
            session.commit()
        assert actors(row_id) == []


class TestAutocommit:
    @pytest.fixture(params=["engine", "session"])
    def new_session(self, request):
        """Open sessions that use AUTOCOMMIT, set in different ways."""
        options = {"isolation_level": "AUTOCOMMIT"}

        def new_session():
            if request.param == "engine":
                return Session(db.engine.execution_options(**options))
            session = Session(db.engine)
            session.connection(execution_options=options)
            return session

        return new_session

    @pytest.fixture(autouse=True)
    def messages(self, monkeypatch, caplog):
        monkeypatch.setattr(core.logger, "disabled", False)
        monkeypatch.setattr(
            audit, "_warned_autocommit_pools", core.WeakSet(), raising=False
        )
        caplog.set_level(logging.WARNING, logger="flask_postgresql_audit.core")
        return caplog

    def test_only_the_row_of_the_activity_is_written(self, row_id, new_session):
        before = transaction_ids()
        with new_session() as session:
            session.add(Article(id=row_id, name="a"))
            session.commit()
        with new_session() as session:
            rename(session, row_id, "b")
            session.commit()
        activity = audit.Activity.__table__
        with db.engine.connect() as connection:
            used = connection.scalars(
                sa.select(activity.c.transaction_id).where(
                    activity.c.table_name == "article",
                    activity.c.row_key == [str(row_id)],
                )
            ).all()
        assert len(used) == 2
        assert transaction_ids() - before == set(used)
        assert actors(row_id) == [None, None]

    def test_warns_once_per_database(self, row_id, new_session, messages):
        for name in ("a", "b"):
            with new_session() as session:
                session.merge(Article(id=row_id, name=name))
                session.commit()
        assert messages.text.count("AUTOCOMMIT") == 1

    def test_transactions_of_the_same_engine_keep_the_actor(self, row_id, new_session):
        with new_session() as session:
            session.add(Article(id=row_id, name="a"))
            session.commit()
        with Session(db.engine) as session:
            rename(session, row_id, "b")
            session.commit()
        assert actors(row_id) == [None, "test_actor"]

    def test_driver_without_a_transaction_status_is_not_skipped(self, messages):
        """Drivers such as pg8000 do not tell whether BEGIN was sent."""
        connection: Any = SimpleNamespace(
            connection=SimpleNamespace(autocommit=True, dbapi_connection=object()),
            engine=db.engine,
        )
        assert audit._is_autocommit(connection) is False
        assert "AUTOCOMMIT" not in messages.text

    @pytest.mark.parametrize("begin", ["event", "statement"])
    def test_explicit_transaction_keeps_the_actor(self, row_id, messages, begin):
        engine = sa.create_engine(db.engine.url, isolation_level="AUTOCOMMIT")
        if begin == "event":
            event.listen(engine, "begin", lambda c: c.exec_driver_sql("BEGIN"))
            event.listen(engine, "commit", lambda c: c.exec_driver_sql("COMMIT"))
        with Session(engine) as session:
            if begin == "statement":
                session.execute(sa.text("BEGIN"))
            session.add(Article(id=row_id, name="a"))
            session.flush()
            rename(session, row_id, "b")
            if begin == "statement":
                session.execute(sa.text("COMMIT"))
            session.commit()
        engine.dispose()
        assert actors(row_id) == ["test_actor"] * 2
        assert "AUTOCOMMIT" not in messages.text


class TestDisabledAutocommit:
    """``SET LOCAL`` has no effect where every statement is its own transaction."""

    @pytest.fixture(autouse=True)
    def enabled_flag(self):
        yield
        audit.pg_audit_enabled = True

    @pytest.fixture(params=["engine", "session"])
    def pool(self, request):
        """A pool with one connection, and a function that opens such a session."""
        engine = sa.create_engine(db.engine.url, pool_size=1, max_overflow=0)
        options = {"isolation_level": "AUTOCOMMIT"}

        def new_session():
            if request.param == "engine":
                return Session(engine.execution_options(**options))
            session = Session(engine)
            session.connection(execution_options=options)
            return session

        yield SimpleNamespace(engine=engine, new_session=new_session)
        engine.dispose()

    @staticmethod
    def rename_directly(connection: sa.Connection, row_id: int, name: str) -> None:
        table = Article.__table__
        connection.execute(
            sa.update(table).where(table.c.id == row_id).values(name=name)
        )

    def test_flag_stops_auditing(self, row_id, pool):
        audit.pg_audit_enabled = False
        with pool.new_session() as session:
            session.add(Article(id=row_id, name="a"))
            session.commit()
        with pool.new_session() as session:
            rename(session, row_id, "b")
            session.commit()
        assert actors(row_id) == []

    def test_flag_can_be_set_again_in_an_open_session(self, row_id, pool):
        audit.pg_audit_enabled = False
        with pool.new_session() as session:
            session.add(Article(id=row_id, name="a"))
            session.flush()
            audit.pg_audit_enabled = True
            rename(session, row_id, "b")
            session.commit()
        assert len(actors(row_id)) == 1

    def test_disable_stops_auditing_for_the_block_only(self, row_id, pool):
        with pool.new_session() as session:
            with audit.disable(session):
                session.add(Article(id=row_id, name="a"))
                session.flush()
                rename(session, row_id, "b")
            assert actors(row_id) == []
            rename(session, row_id, "c")
            session.commit()
        assert len(actors(row_id)) == 1

    def test_next_user_of_the_pooled_connection_is_audited(self, row_id, pool):
        audit.pg_audit_enabled = False
        with pool.new_session() as session:
            session.add(Article(id=row_id, name="a"))
            pid = session.scalar(sa.text("SELECT pg_backend_pid()"))
            session.commit()
        audit.pg_audit_enabled = True
        with pool.engine.begin() as connection:
            assert connection.scalar(sa.text("SELECT pg_backend_pid()")) == pid
            self.rename_directly(connection, row_id, "b")
        assert len(actors(row_id)) == 1

    @pytest.mark.parametrize("end", ["commit", "rollback", "close"])
    def test_given_connection_is_audited_after_the_transaction(self, row_id, end):
        engine = db.engine.execution_options(isolation_level="AUTOCOMMIT")
        with engine.connect() as connection:
            audit.pg_audit_enabled = False
            with Session(connection) as session:
                session.add(Article(id=row_id, name="a"))
                session.flush()
                getattr(session, end)()
            audit.pg_audit_enabled = True
            assert not connection.in_transaction()
            self.rename_directly(connection, row_id, "b")
        assert len(actors(row_id)) == 1

    def test_rolling_back_an_explicit_transaction_does_not_disable(self, row_id, pool):
        """The rollback restores the setting, and the next commit resets it."""
        with pool.new_session() as session:
            with audit.disable(session):
                session.add(Article(id=row_id, name="a"))
                session.flush()
                session.execute(sa.text("BEGIN"))
            session.execute(sa.text("ROLLBACK"))
            session.commit()
        with pool.engine.begin() as connection:
            self.rename_directly(connection, row_id, "b")
        assert len(actors(row_id)) == 1

    @pytest.mark.parametrize("switch", ["disable", "flag"])
    @pytest.mark.parametrize("end", ["session.rollback", "session.close", "rollback"])
    def test_given_connection_is_audited_after_an_explicit_transaction(
        self, row_id, switch, end
    ):
        """SQLAlchemy reports a rollback before the driver does it."""
        engine = db.engine.execution_options(isolation_level="AUTOCOMMIT")
        with engine.connect() as connection:
            session = Session(connection)
            if switch == "disable":
                with audit.disable(session):
                    session.add(Article(id=row_id, name="a"))
                    session.flush()
                    session.execute(sa.text("BEGIN"))
            else:
                audit.pg_audit_enabled = False
                session.add(Article(id=row_id, name="a"))
                session.flush()
                session.execute(sa.text("BEGIN"))
                audit.pg_audit_enabled = True
            if end == "rollback":
                connection.rollback()
            else:
                getattr(session, end.removeprefix("session."))()
            self.rename_directly(connection, row_id, "b")
            session.close()
        assert len(actors(row_id)) == 1

    @pytest.mark.parametrize("switch", ["disable", "flag"])
    def test_pooled_connection_is_audited_after_an_explicit_transaction(
        self, row_id, pool, switch
    ):
        with pool.new_session() as session:
            with contextlib.ExitStack() as stack:
                if switch == "disable":
                    stack.enter_context(audit.disable(session))
                else:
                    audit.pg_audit_enabled = False
                session.add(Article(id=row_id, name="a"))
                session.flush()
                session.execute(sa.text("BEGIN"))
            audit.pg_audit_enabled = True
            session.rollback()
        with pool.engine.begin() as connection:
            self.rename_directly(connection, row_id, "b")
        assert len(actors(row_id)) == 1

    @pytest.mark.parametrize("end", ["rollback", "close"])
    @pytest.mark.parametrize("reset", ["reset", "missed"])
    def test_rolled_back_writes_stay_rolled_back(
        self, row_id, pool, monkeypatch, end, reset
    ):
        """psycopg2 does not roll back a transaction that it did not begin itself."""
        with monkeypatch.context() as patch, pool.new_session() as session:
            if reset == "missed":
                patch.setattr(core, "_enable_after_rollback", lambda connection: None)
            with audit.disable(session):
                session.execute(sa.text("SELECT 1"))
                session.execute(sa.text("BEGIN"))
                session.add(Article(id=row_id, name="a"))
                session.flush()
            getattr(session, end)()
        table = Article.__table__
        with pool.engine.connect() as connection:
            assert connection.scalar(sa.text("SELECT 1")) == 1
        with db.engine.connect() as connection:
            stored = connection.scalars(
                sa.select(table.c.id).where(table.c.id == row_id)
            )
            assert stored.all() == []

    def test_committed_writes_are_stored(self, row_id, pool):
        """psycopg2 does not commit a transaction that it did not begin itself."""
        with pool.new_session() as session:
            with audit.disable(session):
                session.execute(sa.text("SELECT 1"))
                session.execute(sa.text("BEGIN"))
                session.add(Article(id=row_id, name="a"))
                session.flush()
            session.commit()
        with db.engine.begin() as connection:
            self.rename_directly(connection, row_id, "b")
        assert len(actors(row_id)) == 1

    def test_direct_write_before_the_commit_keeps_the_actor(self, row_id, pool):
        """The actor is added in the transaction that the commit ends."""
        with pool.new_session() as session:
            with audit.disable(session):
                session.add(Article(id=row_id, name="a"))
                session.flush()
                session.execute(sa.text("BEGIN"))
            session.execute(sa.text("SELECT set_config('app.x', '1', true)"))
            session.execute(sa.text("UPDATE folder SET name = 'x' WHERE id = -1"))
            self.rename_directly(session.connection(), row_id, "b")
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_failed_commit_is_reported(self, row_id):
        """It must also not leave auditing off on a given connection."""
        engine = db.engine.execution_options(isolation_level="AUTOCOMMIT")
        with engine.connect() as connection, Session(connection) as session:
            audit.pg_audit_enabled = False
            session.add(Article(id=row_id, name="a"))
            session.flush()
            session.execute(sa.text("BEGIN"))
            session.execute(
                sa.text(
                    "CREATE TEMP TABLE deferred (id int UNIQUE DEFERRABLE "
                    "INITIALLY DEFERRED) ON COMMIT DROP"
                )
            )
            session.execute(sa.text("INSERT INTO deferred VALUES (1), (1)"))
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()
            audit.pg_audit_enabled = True
            self.rename_directly(connection, row_id, "b")
        assert len(actors(row_id)) == 1

    def test_given_connection_is_audited_after_committing_a_failed_transaction(
        self, row_id
    ):
        engine = db.engine.execution_options(isolation_level="AUTOCOMMIT")
        with engine.connect() as connection, Session(connection) as session:
            with audit.disable(session):
                session.add(Article(id=row_id, name="a"))
                session.flush()
                session.execute(sa.text("BEGIN"))
                with pytest.raises(DBAPIError):
                    session.execute(sa.text("SELECT 1/0"))
                session.commit()
            self.rename_directly(connection, row_id, "b")
        assert len(actors(row_id)) == 1

    def test_stays_disabled_in_the_next_explicit_transaction(self, row_id, pool):
        with pool.new_session() as session:
            session.execute(sa.text("BEGIN"))
            with audit.disable(session):
                session.execute(sa.text("COMMIT"))
                session.execute(sa.text("BEGIN"))
                session.add(Article(id=row_id, name="a"))
                session.flush()
                session.execute(sa.text("COMMIT"))
            assert actors(row_id) == []
            rename(session, row_id, "b")
            session.commit()
        assert len(actors(row_id)) == 1

    def test_failed_explicit_transaction_can_be_ended_while_disabled(self, row_id):
        """psycopg2 keeps such a transaction open when the session rolls back."""
        engine = db.engine.execution_options(isolation_level="AUTOCOMMIT")
        with engine.connect() as connection, Session(connection) as session:
            session.execute(sa.text("BEGIN"))
            with pytest.raises(DBAPIError):
                session.execute(sa.text("SELECT 1/0"))
            session.rollback()
            audit.pg_audit_enabled = False
            session.execute(sa.text("ROLLBACK"))
            session.add(Article(id=row_id, name="a"))
            session.commit()
            audit.pg_audit_enabled = True
            self.rename_directly(connection, row_id, "b")
        assert len(actors(row_id)) == 1

    def test_can_be_disabled_again_in_the_same_transaction(self, row_id, pool):
        with pool.new_session() as session:
            with audit.disable(session):
                session.add(Article(id=row_id, name="a"))
                session.flush()
                session.execute(sa.text("BEGIN"))
            rename(session, row_id, "b")
            audit.pg_audit_enabled = False
            rename(session, row_id, "c")
            session.execute(sa.text("COMMIT"))
            rename(session, row_id, "d")
            session.commit()
        assert len(actors(row_id)) == 1

    def test_session_is_audited_after_a_textual_rollback(self, row_id, pool):
        with pool.new_session() as session:
            with audit.disable(session):
                session.add(Article(id=row_id, name="a"))
                session.flush()
                session.execute(sa.text("BEGIN"))
            session.execute(sa.text("ROLLBACK"))
            rename(session, row_id, "b")
            session.commit()
        assert len(actors(row_id)) == 1

    def test_transaction_that_sqlalchemy_keeps_is_not_rolled_back(self, row_id):
        engine = sa.create_engine(
            db.engine.url,
            isolation_level="AUTOCOMMIT",
            skip_autocommit_rollback=True,
        )
        with engine.connect() as connection, Session(connection) as session:
            with audit.disable(session):
                session.execute(sa.text("SELECT 1"))
                session.execute(sa.text("BEGIN"))
                session.add(Article(id=row_id, name="a"))
                session.flush()
            session.rollback()
            connection.exec_driver_sql("COMMIT")
            connection.commit()
            self.rename_directly(connection, row_id, "b")
        engine.dispose()
        assert len(actors(row_id)) == 1

    def test_stays_disabled_after_an_explicit_commit(self, row_id, pool):
        """``SET LOCAL`` ends with the transaction that was open before the block."""
        with pool.new_session() as session:
            session.execute(sa.text("BEGIN"))
            with audit.disable(session):
                session.add(Article(id=row_id, name="a"))
                session.flush()
                session.execute(sa.text("COMMIT"))
                rename(session, row_id, "b")
            assert actors(row_id) == []
            rename(session, row_id, "c")
            session.commit()
        assert len(actors(row_id)) == 1

    def test_pool_enables_a_connection_whose_reset_was_missed(
        self, row_id, pool, monkeypatch
    ):
        audit.pg_audit_enabled = False
        with monkeypatch.context() as patch, pool.new_session() as session:
            patch.setattr(core, "_enable_in_autocommit", lambda connection: None)
            session.add(Article(id=row_id, name="a"))
            pid = session.scalar(sa.text("SELECT pg_backend_pid()"))
            session.commit()
        audit.pg_audit_enabled = True
        with pool.engine.begin() as connection:
            assert connection.scalar(sa.text("SELECT pg_backend_pid()")) == pid
            self.rename_directly(connection, row_id, "b")
        assert len(actors(row_id)) == 1

    def test_connection_is_discarded_if_it_cannot_be_enabled(
        self, row_id, pool, monkeypatch, caplog
    ):
        monkeypatch.setattr(core.logger, "disabled", False)
        audit.pg_audit_enabled = False
        with monkeypatch.context() as patch, pool.new_session() as session:
            patch.setattr(core, "_RESET_AUDIT", "RESET not.a.setting.at.all.")
            session.add(Article(id=row_id, name="a"))
            pid = session.scalar(sa.text("SELECT pg_backend_pid()"))
            session.commit()
            session.close()
        audit.pg_audit_enabled = True
        assert "could not be switched on again" in caplog.text
        with pool.engine.begin() as connection:
            assert connection.scalar(sa.text("SELECT pg_backend_pid()")) != pid
            self.rename_directly(connection, row_id, "b")
        assert len(actors(row_id)) == 1


class TestRoutingByClause:
    @pytest.fixture
    def follower(self):
        """An engine that rejects writes, like a replica."""
        follower = sa.create_engine(
            db.engine.url, execution_options={"postgresql_readonly": True}
        )
        yield follower
        follower.dispose()

    @pytest.mark.parametrize("routed", [(Insert, Update, Delete), (Update, Delete)])
    @pytest.mark.parametrize("verified", [True, False])
    def test_dml_keeps_the_actor(self, row_id, follower, routed, verified):
        class RoutingSession(Session):
            def get_bind(self, mapper=None, clause=None, **kwargs):
                if self._flushing or isinstance(clause, routed):
                    return db.engine
                return follower

        if not verified:
            audit._verified_engines.clear()
        with RoutingSession() as session:
            session.add(Article(id=row_id, name="a"))
            session.commit()
            rename(session, row_id, "b")
            session.commit()
            session.execute(sa.delete(Article).where(Article.id == row_id))
            session.commit()
            if Insert in routed:
                session.execute(sa.insert(Article).values(id=row_id, name="c"))
                session.commit()
        writes = 4 if Insert in routed else 3
        assert actors(row_id) == ["test_actor"] * writes
        assert follower not in audit._verified_engines

    def test_bulk_dml_uses_the_bind_of_the_mapper(self, row_id):
        """SQLAlchemy ignores the clause for these, so they go to the other engine."""
        other = sa.create_engine(db.engine.url)

        class RoutingSession(Session):
            def get_bind(self, mapper=None, clause=None, **kwargs):
                return db.engine if isinstance(clause, (Insert, Update)) else other

        before = transaction_ids()
        with RoutingSession() as session:
            session.execute(sa.insert(Article), [{"id": row_id, "name": "a"}])
            session.commit()
            session.execute(sa.update(Article), [{"id": row_id, "name": "b"}])
            session.commit()
        other.dispose()
        assert actors(row_id) == ["test_actor"] * 2
        assert len(transaction_ids() - before) == 2

    def test_bulk_dml_of_a_model_routed_by_its_mapper(self, row_id, follower):
        class RoutingSession(Session):
            def get_bind(self, mapper=None, clause=None, **kwargs):
                is_article = mapper is not None and mapper.class_ is Article
                if is_article or isinstance(clause, (Insert, Update)):
                    return db.engine
                return follower

        with RoutingSession() as session:
            session.execute(sa.insert(Article), [{"id": row_id, "name": "a"}])
            session.commit()
            session.execute(sa.update(Article), [{"id": row_id, "name": "b"}])
            session.commit()
        assert actors(row_id) == ["test_actor"] * 2

    @pytest.mark.parametrize("use_connection", [True, False])
    def test_bulk_dml_written_to_another_bind(self, row_id, use_connection):
        """The actor is sent to the connection that the write uses."""
        other = sa.create_engine(db.engine.url)

        class RoutingSession(Session):
            def get_bind(self, mapper=None, clause=None, **kwargs):
                if mapper is not None and mapper.class_ is Article and clause is None:
                    return other
                return super().get_bind(mapper=mapper, clause=clause, **kwargs)

        before = transaction_ids()
        with db.engine.connect() as connection:
            bind = connection if use_connection else db.engine
            with RoutingSession(bind) as session:
                session.execute(sa.insert(Article), [{"id": row_id, "name": "a"}])
                session.commit()
        other.dispose()
        assert actors(row_id) == ["test_actor"]
        assert len(transaction_ids() - before) == 1

    def test_bulk_dml_with_a_connection_as_bind_argument(self, row_id):
        with db.engine.connect() as connection, Session(db.engine) as session:
            session.execute(
                sa.insert(Article),
                [{"id": row_id, "name": "a"}],
                bind_arguments={"bind": connection},
            )
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_text_routed_to_the_leader_keeps_the_actor(self, row_id, follower):
        class RoutingSession(Session):
            def get_bind(self, mapper=None, clause=None, **kwargs):
                if isinstance(clause, (sa.TextClause, Insert, Update, Delete)):
                    return db.engine
                return follower

        with RoutingSession() as session:
            session.execute(
                sa.text("INSERT INTO article (id, name) VALUES (:id, 'a')"),
                {"id": row_id},
            )
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_transaction_table_in_another_database(self, row_id, sqlite_engine):
        binds: dict[Any, Any] = {
            Article: db.engine,
            audit.Transaction: sqlite_engine,
        }
        with Session(db.engine, binds=binds) as session:
            session.execute(sa.insert(Article).values(id=row_id, name="a"))
            session.commit()
        assert actors(row_id) == ["test_actor"]


class TestExplicitBind:
    @pytest.mark.parametrize("use_connection", [True, False])
    def test_get_bind_without_a_bind_parameter(self, row_id, use_connection):
        with db.engine.connect() as connection:

            class RoutingSession(Session):
                def get_bind(self, mapper=None, clause=None):  # ty: ignore[incompatible-method-override]
                    return connection if use_connection else db.engine

            audit._verified_engines.clear()
            with RoutingSession() as session:
                session.add(Article(id=row_id, name="a"))
                session.commit()
                rename(session, row_id, "b")
                session.commit()
            connection.commit()
        assert actors(row_id) == ["test_actor"] * 2

    @pytest.mark.parametrize("extra_arguments", [True, False])
    @pytest.mark.parametrize("verified", [True, False])
    def test_get_bind_routes_only_the_model_to_a_connection(
        self, row_id, extra_arguments, verified
    ):
        with db.engine.connect() as connection:

            def route(mapper):
                is_article = mapper is not None and mapper.class_ is Article
                return connection if is_article else db.engine

            class RoutingSession(Session):
                def get_bind(self, mapper=None, clause=None):  # ty: ignore[incompatible-method-override]
                    return route(mapper)

            class RoutingSessionWithExtraArguments(Session):
                def get_bind(self, mapper=None, clause=None, **kwargs):
                    return route(mapper)

            if not verified:
                audit._verified_engines.clear()
            session_class = (
                RoutingSessionWithExtraArguments if extra_arguments else RoutingSession
            )
            with session_class() as session:
                session.add(Article(id=row_id, name="a"))
                session.commit()
                rename(session, row_id, "b")
                session.commit()
            connection.commit()
        assert actors(row_id) == ["test_actor"] * 2

    @pytest.mark.parametrize("article_first", [True, False])
    @pytest.mark.parametrize("bind", ["connection", "options-connection", "options"])
    def test_flush_with_several_binds(self, row_id, bind, article_first):
        engine = db.engine
        if bind != "connection":
            engine = engine.execution_options(isolation_level="SERIALIZABLE")
        with engine.connect() as connection:
            article_bind = engine if bind == "options" else connection
            with Session(db.engine, binds={Article: article_bind}) as session:
                rows = [Article(id=row_id, name="a"), User(id=row_id, name="u")]
                for row in rows if article_first else reversed(rows):
                    session.add(row)
                session.commit()
            connection.commit()
        recorded = actors(row_id), actors(row_id, "user")
        cleanup_audited_row(User, row_id)
        # The other engine is a separate transaction, which gets its own row.
        assert recorded == (["test_actor"], ["test_actor"])

    def test_unchanged_object_on_a_read_only_engine(self, row_id):
        with db.engine.begin() as connection:
            connection.execute(sa.insert(Article.__table__).values(id=row_id, name="a"))
        read_only = db.engine.execution_options(postgresql_readonly=True)
        with Session(db.engine, binds={Article: read_only}) as session:
            article = session.get_one(Article, row_id)
            article.name = article.name
            session.add(User(id=row_id, name="u"))
            session.commit()
        recorded = actors(row_id, "user")
        cleanup_audited_row(User, row_id)
        assert recorded == ["test_actor"]

    def test_mapper_bound_to_a_connection_of_the_default_bind(self, row_id):
        with (
            db.engine.connect() as connection,
            Session(db.engine, binds={Article: connection}) as session,
        ):
            session.add(Article(id=row_id, name="a"))
            session.commit()
            connection.commit()
        assert actors(row_id) == ["test_actor"]

    def test_connection_bind_argument_keeps_attribution(self, row_id):
        with db.engine.connect() as connection, Session(db.engine) as session:
            bind_arguments = {"bind": connection}
            session.execute(
                sa.insert(Article).values(id=row_id, name="a"),
                bind_arguments=bind_arguments,
            )
            session.execute(
                sa.text("UPDATE article SET name = 'b' WHERE id = :id"),
                {"id": row_id},
                bind_arguments=bind_arguments,
            )
            session.commit()
        assert actors(row_id) == ["test_actor"] * 2

    def test_connection_bind_argument_before_a_flush(self, row_id):
        with db.engine.connect() as connection, Session(db.engine) as session:
            session.execute(
                sa.insert(Article).values(id=row_id, name="a"),
                bind_arguments={"bind": connection},
            )
            session.get_one(Article, row_id).name = "b"
            session.commit()
        assert actors(row_id) == ["test_actor"] * 2

    def test_connection_bound_session_accepts_its_engine(self, row_id):
        with db.engine.connect() as connection, Session(connection) as session:
            session.execute(
                sa.insert(Article).values(id=row_id, name="a"),
                bind_arguments={"bind": db.engine},
            )
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_another_bind_does_not_create_a_transaction_row(self, sqlite_engine):
        with Session(db.engine) as session, sqlite_engine.connect() as connection:
            session.execute(
                sa.insert(SqliteNote).values(id=1),
                bind_arguments={"bind": connection},
            )
            assert not session.scalar(
                sa.select(sa.exists().where(_is_current_transaction()))
            )


def _is_current_transaction():
    return (
        audit.Transaction.__table__.c.native_transaction_id
        == sa.func.pg_current_xact_id()
    )


class TestNestedDml:
    @staticmethod
    def insert(row_id: int):
        return sa.insert(Article).values(id=row_id, name="a").returning(Article.id)

    @pytest.mark.parametrize(
        "build",
        [
            lambda dml: sa.select(dml.cte()),
            lambda dml: sa.select(sa.select(dml.cte()).cte("outer")),
            lambda dml: sa.select(sa.literal(1)).add_cte(dml.cte()),
            lambda dml: sa.select(sa.select(dml.cte("a")).subquery()),
            lambda dml: sa.union_all(sa.select(dml.cte("a")), sa.select(sa.literal(1))),
        ],
        ids=["cte", "nested-cte", "independent-cte", "subquery", "union"],
    )
    def test_dml_in_a_select_keeps_attribution(self, row_id, build):
        with Session(db.engine) as session:
            session.execute(build(self.insert(row_id))).all()
            session.commit()
        assert actors(row_id) == ["test_actor"]

    @pytest.mark.parametrize("as_cte", [True, False])
    def test_textual_dml_with_columns_keeps_attribution(self, row_id, as_cte):
        statement = sa.text(
            f"INSERT INTO article (id, name) VALUES ({row_id}, 'a') RETURNING id"
        ).columns(sa.column("id", sa.Integer))
        if as_cte:
            statement = sa.select(statement.cte())
        with Session(db.engine) as session:
            session.execute(statement).all()
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_textual_dml_as_orm_statement_keeps_attribution(self, row_id):
        statement = sa.text(
            f"INSERT INTO article (id, name) VALUES ({row_id}, 'a') RETURNING id, name"
        )
        with Session(db.engine) as session:
            session.scalars(sa.select(Article).from_statement(statement)).all()
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_shared_ctes_are_visited_once(self):
        stage = sa.select(Article.id).cte("stage_0")
        for number in range(1, 30):
            previous = stage
            stage = (
                sa.select(previous.c.id)
                .where(
                    previous.c.id
                    > sa.select(sa.func.min(previous.c.id)).scalar_subquery()
                )
                .cte(f"stage_{number}")
            )
        assert not _is_dml_statement(sa.select(stage))

    def test_statement_that_is_not_a_clause(self):
        with Session(db.engine) as session:
            session.execute(sa.text("CREATE TEMP SEQUENCE pga_test_seq"))
            assert session.scalar(sa.Sequence("pga_test_seq")) == 1

    def test_reads_work_in_a_read_only_transaction(self):
        names = sa.select(Article.name).cte("insert")
        with Session(db.engine) as session:
            session.execute(sa.text("SET TRANSACTION READ ONLY"))
            session.execute(sa.select(names).where(sa.text("true"))).all()
            session.scalars(sa.select(Article).order_by(sa.text("name"))).all()


class TestSchemaTranslateMap:
    @pytest.mark.parametrize(
        "translate_map",
        [
            {None: "pga_tenant"},
            {None: "pga_tenant", "audit": "pga_tenant"},
            # SQLAlchemy requires the same use of None for every map.
            {None: None, "unrelated": "pga_tenant"},
        ],
        ids=["default", "audit", "unrelated"],
    )
    def test_audit_statements_are_not_translated(self, translate_map):
        transactions = f"{audit.context['schema_prefix']}pga_transaction"
        with db.engine.connect() as connection:
            connection.execute(sa.text("CREATE SCHEMA pga_tenant"))
            connection.execute(
                sa.text("CREATE TABLE pga_tenant.article (LIKE public.article)")
            )
            connection.execution_options(schema_translate_map=translate_map)
            with Session(connection) as session:
                session.add(Article(id=1, name="a"))
                session.flush()
                session.execute(sa.update(Article).values(name="b"))
                # The tenant's table has no trigger that would write the row.
                actor = sa.text("SELECT current_setting('flask_pga.actor_id', true)")
                assert session.scalar(actor) == "test_actor"
                audit.insert_transaction(session)
                rows = session.execute(
                    sa.text(
                        f"SELECT actor_id FROM {transactions} "
                        "WHERE native_transaction_id = pg_current_xact_id()"
                    )
                )
                assert rows.scalars().all() == ["test_actor"]
                session.rollback()


def test_reused_transaction_id_does_not_fail_with_the_old_constraint():
    """1.2.x created a unique constraint that 1.3.0 replaces with an index."""
    transactions = f"{audit.context['schema_prefix']}pga_transaction"
    with db.engine.connect() as connection:
        connection.execute(
            sa.text(
                f"ALTER TABLE {transactions} ADD CONSTRAINT old_unique "
                "UNIQUE (native_transaction_id)"
            )
        )
        connection.execute(
            sa.text(
                f"INSERT INTO {transactions} (native_transaction_id, issued_at) "
                "VALUES (pg_current_xact_id(), now() - interval '2 days')"
            )
        )
        with Session(connection) as session:
            with audit.disable(session):
                pass
            audit.insert_transaction(session)
            count = session.scalar(
                sa.select(sa.func.count())
                .select_from(audit.Transaction.__table__)
                .where(_is_current_transaction())
            )
            assert count == 1
            session.rollback()
