"""The actor of a session reaches the audit trigger through transaction settings."""

import contextlib
import itertools
import time
import uuid
from typing import Any

import pytest
import sqlalchemy as sa
from flask_sqlalchemy.session import Session as FlaskSession
from sqlalchemy import event
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.exc import (
    DataError,
    DBAPIError,
    IntegrityError,
    InternalError,
    OperationalError,
    ProgrammingError,
)
from sqlalchemy.ext.horizontal_shard import ShardedSession
from sqlalchemy.orm import Session, mapped_column

from flask_postgresql_audit import Audit, PostgreSQLAudit, core
from flask_postgresql_audit.core import _may_write
from tests.app import (
    Article,
    CascadeChild,
    CascadeParent,
    File,
    Folder,
    Tagged,
    User,
    app,
    audit,
    db,
)
from tests.migration_project import migration_project
from tests.test_core import audit_getters, cleanup_audited_row  # noqa: F401
from tests.test_session_attribution import actors, rename, transaction_ids

pytestmark = pytest.mark.usefixtures("test_client", "audit_getters")

_row_ids = itertools.count(990001)

# SQLAlchemy cannot write with a server-side cursor either.
NOT_STREAMED = {"stream_results": False, "yield_per": None}

# The last ones only reset the settings of this extension.
RESETS = [
    "RESET ALL",
    "reset /* a */ all;",
    "RESET flask_pga.actor_id; RESET flask_pga.enable_audit",
    'RESET "flask_pga"."enable_audit"; RESET "flask_pga"."actor_id"',
    "/* a /* b */ c */ RESET ALL",
    "SET flask_pga.actor_id TO DEFAULT; SET flask_pga.enable_audit = DEFAULT",
]

# The error of the last one is an InternalError, like in a transaction that has failed.
FAILING_STATEMENTS = [
    "SELECT 1 / 0",
    "DO $$ BEGIN RAISE 'failed' USING ERRCODE = 'internal_error'; END $$",
]


@pytest.fixture
def row_id():
    """A new ID. Rows of these tests that use it are deleted afterwards."""
    row_id = next(_row_ids)
    yield row_id
    for model in (Article, CascadeChild, Tagged, User):
        cleanup_audited_row(model, row_id)
    with db.engine.begin() as connection:
        connection.execute(
            sa.delete(CascadeParent.__table__).where(CascadeParent.id == row_id)
        )


@pytest.fixture
def login(monkeypatch):
    """Change the current actor."""
    return lambda actor: monkeypatch.setattr(audit, "get_actor_id", lambda: actor)


@pytest.fixture
def statements():
    """Every statement that is executed on the engine of the application."""
    executed: list[str] = []

    def record(conn, cursor, statement, *_):
        executed.append(statement)

    event.listen(db.engine, "before_cursor_execute", record)
    yield executed
    event.remove(db.engine, "before_cursor_execute", record)


def insert_directly(session: Session, row_id: int, name: str = "a") -> None:
    session.connection().execute(
        sa.insert(Article.__table__).values(id=row_id, name=name)
    )


def rename_directly(session: Session, row_id: int, name: str) -> None:
    table = Article.__table__
    session.connection().execute(
        sa.update(table).where(table.c.id == row_id).values(name=name)
    )


def transactions_of(row_id: int, table_name: str = "article") -> list[tuple]:
    """Return the actor, address and source of every activity of a row."""
    activity = audit.Activity.__table__
    transaction = audit.Transaction.__table__
    with db.engine.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                sa.select(
                    transaction.c.actor_id,
                    sa.func.host(transaction.c.client_addr),
                    transaction.c.source,
                )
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
        ]


class TestWritesWithAnActor:
    def test_direct_write(self, row_id):
        with Session(db.engine) as session:
            insert_directly(session, row_id)
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_driver_statement(self, row_id):
        with Session(db.engine) as session:
            session.connection().exec_driver_sql(
                f"INSERT INTO article (id, name) VALUES ({row_id}, 'a')"
            )
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_legacy_bulk_methods(self, row_id):
        with Session(db.engine) as session:
            session.bulk_save_objects([Article(id=row_id, name="a")])
            session.commit()
            session.bulk_update_mappings(
                sa.inspect(Article), [{"id": row_id, "name": "b"}]
            )
            session.commit()
        assert actors(row_id) == ["test_actor"] * 2

    @pytest.mark.parametrize("textual", [True, False])
    def test_function_that_writes(self, row_id, textual):
        name = f"pga_test_write_{row_id}"
        with Session(db.engine) as session:
            session.execute(
                sa.text(
                    f"CREATE FUNCTION {name}(int) RETURNS void LANGUAGE sql AS "
                    "'INSERT INTO article (id, name) VALUES ($1, ''a'')'"
                )
            )
            if textual:
                session.execute(sa.text(f"SELECT {name}(:id)"), {"id": row_id})
            else:
                session.execute(sa.select(getattr(sa.func, name)(row_id)))
            session.execute(sa.text(f"DROP FUNCTION {name}"))
            session.commit()
        assert actors(row_id) == ["test_actor"]

    @pytest.mark.parametrize("how", ["explain", "execute", "lambda"])
    def test_write_inside_another_statement(self, row_id, how):
        insert = f"INSERT INTO article (id, name) VALUES ({row_id}, 'a')"
        with Session(db.engine) as session:
            if how == "explain":
                session.execute(sa.text(f"EXPLAIN ANALYZE {insert}"))
            elif how == "execute":
                name = f"pga_test_{row_id}"
                # This already looks like a write, so do not let it send the actor.
                with contextlib.closing(
                    session.connection().connection.cursor()
                ) as cursor:
                    cursor.execute(f"PREPARE {name} AS {insert}")
                session.execute(sa.text(f"EXECUTE {name}"))
                session.execute(sa.text(f"DEALLOCATE {name}"))
            else:
                statement = sa.lambda_stmt(
                    lambda: sa.text("INSERT INTO article (id, name) VALUES (:id, 'a')")
                )
                session.execute(statement, {"id": row_id})
            session.commit()
        assert transactions_of(row_id) == [("test_actor", "127.0.0.1", "session")]

    def test_deferred_trigger_that_writes_at_the_commit(self, row_id):
        """The trigger only runs when the transaction is committed."""
        name = f"pga_test_deferred_{row_id}"
        with db.engine.begin() as connection:
            connection.execute(sa.text(f"CREATE TABLE {name} (id int)"))
            connection.exec_driver_sql(
                f"CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS "
                "$$BEGIN INSERT INTO article (id, name) VALUES (new.id, 'a'); "
                "RETURN NULL; END$$"
            )
            connection.exec_driver_sql(
                f"CREATE CONSTRAINT TRIGGER deferred AFTER INSERT ON {name} "
                "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
                f"EXECUTE FUNCTION {name}()"
            )
        try:
            with Session(db.engine) as session:
                session.execute(sa.text(f"INSERT INTO {name} VALUES ({row_id})"))
                session.commit()
        finally:
            with db.engine.begin() as connection:
                connection.execute(sa.text(f"DROP TABLE {name}"))
                connection.execute(sa.text(f"DROP FUNCTION {name}"))
        assert actors(row_id) == ["test_actor"]

    def test_flush_to_a_shard_that_the_chooser_does_not_name(self, row_id):
        """The shard of an instance can differ from the one of a bare mapper."""

        def choose(mapper, instance, clause=None):
            return "a" if instance is None else "b"

        other = sa.create_engine(db.engine.url)
        with ShardedSession(
            shards={"a": db.engine, "b": other},
            shard_chooser=choose,
            identity_chooser=lambda *args, **kwargs: ["a", "b"],
            execute_chooser=lambda context: ["b"],
        ) as session:
            before = transaction_ids()
            session.add(Article(id=row_id, name="a"))
            session.commit()
            session.execute(
                sa.text("UPDATE article SET name = 'b' WHERE id = :id"), {"id": row_id}
            )
            session.commit()
        other.dispose()
        assert actors(row_id) == ["test_actor"] * 2
        assert len(transaction_ids() - before) == 2

    @pytest.mark.parametrize("end", ["COMMIT", "ROLLBACK"])
    def test_write_after_a_textual_end_of_the_transaction(self, row_id, end):
        """SQLAlchemy does not know that this ends the transaction."""
        if db.engine.dialect.driver == "psycopg2":
            pytest.skip("psycopg2 then sends no BEGIN before the next statements")
        with Session(db.engine) as session:
            insert_directly(session, row_id)
            session.execute(sa.text(end))
            session.execute(
                sa.text(
                    "INSERT INTO article (id, name) VALUES (:id, 'b') "
                    "ON CONFLICT (id) DO UPDATE SET name = excluded.name"
                ),
                {"id": row_id},
            )
            session.commit()
        assert actors(row_id) == ["test_actor"] * (2 if end == "COMMIT" else 1)

    def test_write_after_the_audit_tables_were_created(self, row_id, monkeypatch):
        """This statement looks like it may write, and changes what was looked up."""
        prefix = audit.context["schema_prefix"]
        table = f"{prefix}pga_transaction"
        monkeypatch.setattr(audit, "_verified_engines", core.WeakSet())
        with db.engine.connect() as connection:
            transaction = connection.begin()
            with Session(connection) as session:
                session.execute(sa.text(f"ALTER TABLE {table} RENAME TO pga_hidden"))
                session.execute(
                    sa.text(
                        "DO $$ BEGIN "
                        f"ALTER TABLE {prefix}pga_hidden RENAME TO pga_transaction; "
                        "END $$"
                    )
                )
                insert_directly(session, row_id)
                recorded = TestBeforeTheMigration.recorded(connection)
            transaction.rollback()
        assert recorded == [("test_actor", "127.0.0.1")]

    @pytest.mark.parametrize("how", ["direct", "bulk"])
    @pytest.mark.parametrize("autocommit", [True, False])
    def test_flag_that_changes_within_the_transaction(
        self, row_id, monkeypatch, how, autocommit
    ):
        def write(name):
            if how == "direct":
                rename_directly(session, row_id, name)
            else:
                session.bulk_update_mappings(
                    sa.inspect(Article), [{"id": row_id, "name": name}]
                )

        engine = db.engine
        if autocommit:
            engine = engine.execution_options(isolation_level="AUTOCOMMIT")
        with Session(engine) as session:
            insert_directly(session, row_id)
            try:
                audit.pg_audit_enabled = False
                write("b")
                assert len(actors(row_id)) == int(autocommit)
            finally:
                audit.pg_audit_enabled = True
            write("c")
            session.commit()
        assert actors(row_id) == [None if autocommit else "test_actor"] * 2

    def test_rollback_that_undoes_the_end_of_a_disable_block(self, row_id):
        """The next write switches auditing on again, also a direct one."""
        engine = db.engine.execution_options(isolation_level="AUTOCOMMIT")
        with Session(engine) as session:
            connection = session.connection()
            insert_directly(session, row_id)
            with audit.disable(session):
                connection.exec_driver_sql("BEGIN")
                rename_directly(session, row_id, "b")
            connection.exec_driver_sql("ROLLBACK")
            rename_directly(session, row_id, "c")
        assert actors(row_id) == [None, None]

    @pytest.mark.parametrize("how", ["direct", "bulk", "flush"])
    @pytest.mark.parametrize("block", [True, False])
    def test_rollback_that_undoes_switching_off(self, row_id, how, block):
        """The next write switches auditing off again."""
        engine = db.engine.execution_options(isolation_level="AUTOCOMMIT")
        with Session(engine) as session:
            connection = session.connection()
            insert_directly(session, row_id)
            connection.exec_driver_sql("BEGIN")
            try:
                with audit.disable(session) if block else contextlib.nullcontext():
                    audit.pg_audit_enabled = block
                    rename_directly(session, row_id, "b")
                    connection.exec_driver_sql("ROLLBACK")
                    self.write(session, row_id, how)
            finally:
                audit.pg_audit_enabled = True
        assert actors(row_id) == [None]

    @staticmethod
    def write(session, row_id, how):
        if how == "direct":
            rename_directly(session, row_id, "c")
        elif how == "bulk":
            session.bulk_update_mappings(
                sa.inspect(Article), [{"id": row_id, "name": "c"}]
            )
        else:
            session.get_one(Article, row_id).name = "c"
            session.flush()

    @pytest.mark.parametrize("how", ["direct", "bulk", "flush"])
    def test_textual_savepoint_from_a_disable_block(self, row_id, how):
        """Rolling it back restores the setting from inside the block."""
        with Session(db.engine) as session:
            insert_directly(session, row_id)
            with audit.disable(session):
                session.execute(sa.text("SAVEPOINT a"))
            session.execute(sa.text("ROLLBACK TO SAVEPOINT a"))
            self.write(session, row_id, how)
            session.commit()
        assert actors(row_id) == ["test_actor"] * 2

    @pytest.mark.parametrize("how", ["direct", "bulk", "flush"])
    @pytest.mark.parametrize("off_first", [True, False])
    def test_textual_savepoint_from_before_the_flag(self, row_id, how, off_first):
        """Rolling it back restores the setting from when auditing was on."""
        with Session(db.engine) as session:
            insert_directly(session, row_id)
            session.execute(sa.text("SAVEPOINT a"))
            try:
                audit.pg_audit_enabled = False
                rename_directly(session, row_id, "b")
                audit.pg_audit_enabled = not off_first
                session.execute(sa.text("ROLLBACK TO SAVEPOINT a"))
                audit.pg_audit_enabled = False
                self.write(session, row_id, how)
            finally:
                audit.pg_audit_enabled = True
            session.commit()
        assert actors(row_id) == ["test_actor"]

    @pytest.mark.parametrize("how", ["direct", "bulk", "flush"])
    @pytest.mark.parametrize("off", [True, False])
    def test_statement_that_writes_and_rolls_back(self, row_id, how, off):
        """The setting is only wrong after this statement."""
        with Session(db.engine) as session:
            insert_directly(session, row_id)
            if off:
                session.execute(sa.text("SAVEPOINT a"))
                audit.pg_audit_enabled = False
                rename_directly(session, row_id, "b")
            else:
                with audit.disable(session):
                    session.execute(sa.text("SAVEPOINT a"))
            try:
                session.connection().exec_driver_sql(
                    f"UPDATE article SET name = 'x' WHERE id = {row_id}; "
                    "ROLLBACK TO SAVEPOINT a"
                )
                self.write(session, row_id, how)
            finally:
                audit.pg_audit_enabled = True
            session.commit()
        assert actors(row_id) == ["test_actor"] * (1 if off else 2)

    @pytest.mark.parametrize("how", ["direct", "bulk"])
    def test_statement_that_writes_and_ends_an_explicit_transaction(self, row_id, how):
        engine = db.engine.execution_options(isolation_level="AUTOCOMMIT")
        with Session(engine) as session:
            connection = session.connection()
            insert_directly(session, row_id)
            connection.exec_driver_sql("BEGIN")
            with audit.disable(session):
                connection.exec_driver_sql(
                    f"UPDATE article SET name = 'b' WHERE id = {row_id}; ROLLBACK"
                )
                self.write(session, row_id, how)
        assert actors(row_id) == [None]

    def test_connection_after_a_session_with_a_disable_block(self, row_id):
        """Core writes are audited again as well, but have no new actor."""
        table = Article.__table__
        with db.engine.begin() as connection:
            with Session(connection) as session:
                insert_directly(session, row_id)
                with audit.disable(session):
                    session.execute(sa.text("SAVEPOINT a"))
            connection.execute(sa.text("ROLLBACK TO SAVEPOINT a"))
            connection.execute(
                sa.update(table).where(table.c.id == row_id).values(name="b")
            )
        assert actors(row_id) == ["test_actor"] * 2

    @pytest.mark.parametrize("how", ["direct", "bulk", "flush"])
    def test_disabled_session_that_shares_its_connection(self, row_id, how):
        with (
            db.engine.begin() as connection,
            Session(connection) as session,
            Session(connection) as other,
        ):
            insert_directly(session, row_id)
            connection.execute(sa.text("SAVEPOINT a"))
            with audit.disable(session):
                other.execute(sa.text("SELECT 1"))
                session.execute(sa.text("ROLLBACK TO SAVEPOINT a"))
                self.write(session, row_id, how)
            rename_directly(session, row_id, "d")
        assert actors(row_id) == ["test_actor"] * 2

    @pytest.mark.parametrize("how", ["direct", "bulk", "flush"])
    def test_session_that_joins_the_connection_of_a_disabled_one(self, row_id, how):
        with (
            db.engine.connect() as connection,
            Session(connection) as session,
            Session(connection) as other,
        ):
            insert_directly(session, row_id)
            with audit.disable(session):
                connection.commit()
                other.execute(sa.text("SELECT 1"))
                self.write(other, row_id, how)
                connection.commit()
        assert actors(row_id) == ["test_actor"]

    @staticmethod
    def write_with_the_driver(connection, row_id):
        """Such a write does not switch auditing off again."""
        with contextlib.closing(connection.connection.cursor()) as cursor:
            cursor.execute(f"UPDATE article SET name = 'c' WHERE id = {row_id}")

    def test_overlapping_blocks_on_one_connection(self, row_id):
        with (
            db.engine.begin() as connection,
            Session(connection) as session,
            Session(connection) as other,
        ):
            insert_directly(session, row_id)
            other.execute(sa.text("SELECT 1"))
            with audit.disable(session):
                with audit.disable(other):
                    pass
                self.write_with_the_driver(connection, row_id)
            rename_directly(session, row_id, "d")
        assert actors(row_id) == ["test_actor"] * 2

    def test_savepoint_of_another_session_on_the_connection(self, row_id):
        """Rolling it back also undoes that auditing was switched off."""
        with (
            db.engine.begin() as connection,
            Session(connection) as session,
            Session(connection) as other,
        ):
            insert_directly(session, row_id)
            savepoint = other.begin_nested()
            other.execute(sa.text("SELECT 1"))
            with audit.disable(session):
                savepoint.rollback()
                self.write_with_the_driver(connection, row_id)
            rename_directly(session, row_id, "d")
        assert actors(row_id) == ["test_actor"] * 2

    @pytest.mark.parametrize("how", ["rollback", "close", "failed flush"])
    def test_other_session_that_ends_on_the_connection(self, row_id, how):
        """The savepoint of its whole transaction is rolled back."""
        with (
            db.engine.begin() as connection,
            Session(connection) as session,
            Session(connection, join_transaction_mode="create_savepoint") as other,
        ):
            insert_directly(session, row_id)
            other.execute(sa.text("SELECT 1"))
            with audit.disable(session):
                if how == "failed flush":
                    other.add(Article(id=row_id, name="duplicate"))
                    with pytest.raises(IntegrityError):
                        other.flush()
                else:
                    getattr(other, how)()
                self.write_with_the_driver(connection, row_id)
            rename_directly(session, row_id, "d")
        assert actors(row_id) == ["test_actor"] * 2

    @pytest.mark.parametrize("lost", ["by the server", "by the driver"])
    def test_other_session_that_ends_on_a_lost_connection(self, lost):
        """Closing a session does not need the database."""
        with db.engine.connect() as connection:
            session, other = Session(connection), Session(connection)
            session.execute(sa.text("SELECT 1"))
            other.execute(sa.text("SELECT 1"))
            pid = connection.scalar(sa.text("SELECT pg_backend_pid()"))
            with audit.disable(session):
                if lost == "by the server":
                    with db.engine.connect() as admin:
                        admin.execute(sa.select(sa.func.pg_terminate_backend(pid)))
                else:
                    dbapi_connection = connection.connection.dbapi_connection
                    assert dbapi_connection is not None
                    dbapi_connection.close()
                other.close()
            connection.invalidate()

    def test_other_session_that_ends_in_a_savepoint_that_has_ended(self, row_id):
        """SQLAlchemy accepts no statement before the end of the with block."""
        with (
            db.engine.begin() as connection,
            Session(connection) as session,
            Session(connection) as other,
        ):
            insert_directly(session, row_id)
            with audit.disable(session):
                other.execute(sa.text("SELECT 1"))
                with connection.begin_nested() as savepoint:
                    savepoint.rollback()
                    other.close()
                connection.execute(
                    sa.update(Article.__table__)
                    .where(Article.id == row_id)
                    .values(name="b")
                )
            rename_directly(session, row_id, "c")
        assert actors(row_id) == ["test_actor"] * 2

    @pytest.mark.parametrize("statement", FAILING_STATEMENTS)
    def test_error_that_makes_the_transaction_fail_is_not_hidden(
        self, row_id, monkeypatch, statement
    ):
        """The caller would otherwise lose its writes without an error."""
        with (
            db.engine.begin() as connection,
            Session(connection) as session,
            Session(connection) as other,
        ):
            other.execute(sa.text("SELECT 1"))
            with audit.disable(session):
                insert_directly(session, row_id)
                with monkeypatch.context() as patch:
                    # Like a query that is canceled.
                    patch.setattr(audit, "set_local", lambda _: sa.text(statement))
                    with pytest.raises(DBAPIError, match="division by zero|failed"):
                        other.close()

    @pytest.mark.parametrize("errors", [1, 2])
    def test_error_on_one_connection_does_not_affect_the_others(
        self, monkeypatch, caplog, errors
    ):
        """Ending the other session undoes the setting on both connections."""
        set_local = audit.set_local
        # Alembic disables the loggers that exist when it configures its own.
        monkeypatch.setattr(core.logger, "disabled", False)
        statements = iter([sa.text("SELECT 1 / 0")] * errors)
        engine = sa.create_engine(db.engine.url)
        with db.engine.begin() as first, engine.begin() as second:
            binds: Any = {Article: first, CascadeParent: second}
            with (
                Session(binds=binds) as session,
                Session(binds=binds, join_transaction_mode="create_savepoint") as other,
            ):
                for user in (session, other):
                    user.scalars(sa.select(Article.id).limit(1)).all()
                    user.scalars(sa.select(CascadeParent.id).limit(1)).all()
                with audit.disable(session), monkeypatch.context() as patch:
                    patch.setattr(
                        audit,
                        "set_local",
                        lambda value: next(statements, set_local(value)),
                    )
                    with pytest.raises(DBAPIError, match="division by zero"):
                        other.close()
                    setting = sa.text("SHOW flask_pga.enable_audit")
                    # Either connection can be the first. 3 is a failed transaction.
                    settings = [
                        connection.scalar(setting)
                        for connection in (first, second)
                        if core._transaction_status(
                            connection.connection.dbapi_connection
                        )
                        != 3
                    ]
                    assert settings == ["false"] * (2 - errors)
        engine.dispose()
        # Only one error can be raised.
        assert caplog.text.count("division by zero") == errors - 1

    def test_error_does_not_keep_other_connections_disabled(self, monkeypatch):
        """The savepoint restores the setting from a block that has ended."""
        set_local = audit.set_local
        statements = iter([sa.text("SELECT 1 / 0")])
        engine = sa.create_engine(db.engine.url)
        with db.engine.begin() as shared, engine.begin() as own:
            binds: Any = {Article: shared, CascadeParent: own}
            with (
                Session(shared) as holder,
                Session(binds=binds, join_transaction_mode="create_savepoint") as other,
            ):
                holder.execute(sa.text("SELECT 1"))
                with audit.disable(other):
                    savepoint = other.begin_nested()
                    other.scalars(sa.select(Article.id).limit(1)).all()
                    other.scalars(sa.select(CascadeParent.id).limit(1)).all()
                with audit.disable(holder), monkeypatch.context() as patch:
                    patch.setattr(
                        audit,
                        "set_local",
                        lambda value: next(statements, set_local(value)),
                    )
                    with pytest.raises(DBAPIError, match="division by zero"):
                        savepoint.rollback()
                    setting = sa.text("SHOW flask_pga.enable_audit")
                    assert own.scalar(setting) == "true"
        engine.dispose()

    @pytest.mark.parametrize("statement", FAILING_STATEMENTS)
    def test_error_at_the_end_of_a_block_is_not_hidden(
        self, row_id, monkeypatch, statement
    ):
        """PostgreSQL would turn the COMMIT into a rollback, without an error."""
        with Session(db.engine) as session, monkeypatch.context() as patch:
            block = audit.disable(session)
            block.__enter__()
            insert_directly(session, row_id)
            patch.setattr(audit, "set_local", lambda _: sa.text(statement))
            with pytest.raises(DBAPIError, match="division by zero|failed"):
                block.__exit__(None, None, None)
        assert audit.pg_audit_enabled

    @pytest.mark.parametrize("statement", FAILING_STATEMENTS)
    def test_error_at_the_beginning_of_a_block_is_not_hidden(
        self, row_id, monkeypatch, statement
    ):
        with Session(db.engine) as session, monkeypatch.context() as patch:
            insert_directly(session, row_id)
            patch.setattr(audit, "set_local", lambda _: sa.text(statement))
            with (
                pytest.raises(DBAPIError, match="division by zero|failed"),
                audit.disable(session),
            ):
                pytest.fail("the transaction has failed")
        assert audit.pg_audit_enabled

    def test_error_at_the_end_of_a_block_keeps_the_one_of_the_block(
        self, monkeypatch, caplog
    ):
        monkeypatch.setattr(core.logger, "disabled", False)
        with (
            Session(db.engine) as session,
            monkeypatch.context() as patch,
            pytest.raises(LookupError),
            audit.disable(session),
        ):
            session.execute(sa.text("SELECT 1"))
            patch.setattr(audit, "set_local", lambda _: sa.text("SELECT 1 / 0"))
            raise LookupError
        assert audit.pg_audit_enabled
        assert "division by zero" in caplog.text

    def test_block_that_begins_on_a_lost_connection(self):
        """The application may connect again after this error."""
        with Session(db.engine) as session:
            pid = session.scalar(sa.select(sa.func.pg_backend_pid()))
            with db.engine.connect() as admin:
                admin.execute(sa.select(sa.func.pg_terminate_backend(pid)))
            with pytest.raises(OperationalError), audit.disable(session):
                pytest.fail("the connection is lost")
            session.invalidate()
        assert audit.pg_audit_enabled

    def test_block_that_ends_in_a_failed_transaction(self):
        """The caller knows about this error already."""
        with (
            Session(db.engine) as session,
            audit.disable(session),
            pytest.raises(DBAPIError, match="division by zero"),
        ):
            session.connection().execute(sa.text("SELECT 1 / 0"))
        assert audit.pg_audit_enabled

    @pytest.mark.parametrize("when", ["begin", "end"])
    @pytest.mark.parametrize("errors", [1, 2])
    def test_error_of_a_block_does_not_affect_other_connections(
        self, monkeypatch, caplog, when, errors
    ):
        set_local = audit.set_local
        monkeypatch.setattr(core.logger, "disabled", False)
        statements = iter([sa.text("SELECT 1 / 0")] * errors)
        engine = sa.create_engine(db.engine.url)
        with (
            db.engine.begin() as first,
            engine.begin() as second,
            Session(binds={Article: first, CascadeParent: second}) as session,
            monkeypatch.context() as patch,
        ):
            session.scalars(sa.select(Article.id).limit(1)).all()
            session.scalars(sa.select(CascadeParent.id).limit(1)).all()

            def fail_first():
                patch.setattr(
                    audit, "set_local", lambda value: next(statements, set_local(value))
                )

            if when == "begin":
                fail_first()
            block = audit.disable(session)
            with pytest.raises(DBAPIError, match="division by zero"):
                block.__enter__()
                fail_first()
                block.__exit__(None, None, None)
            settings = [
                connection.scalar(sa.text("SHOW flask_pga.enable_audit"))
                for connection in (first, second)
                # 3 is a failed transaction.
                if core._transaction_status(connection.connection.dbapi_connection) != 3
            ]
            assert settings == ["true"] * (2 - errors)
        engine.dispose()
        assert caplog.text.count("division by zero") == errors - 1

    def test_other_session_ends_in_a_failed_transaction(self, row_id):
        """The setting is repeated when the transaction can be used again."""
        with (
            db.engine.begin() as connection,
            Session(connection) as session,
            Session(connection) as other,
        ):
            session.execute(sa.text("SELECT 1"))
            other.execute(sa.text("SELECT 1"))
            savepoint = connection.begin_nested()
            with audit.disable(session):
                with pytest.raises(DBAPIError, match="division by zero"):
                    connection.execute(sa.text("SELECT 1 / 0"))
                other.close()
                savepoint.rollback()
                insert_directly(session, row_id)
            rename_directly(session, row_id, "b")
        assert actors(row_id) == ["test_actor"]

    def test_block_that_ends_in_a_savepoint_that_has_ended(self, row_id):
        """SQLAlchemy accepts no statement here either."""
        with db.engine.begin() as connection, Session(connection) as session:
            session.execute(sa.text("SELECT 1"))
            with connection.begin_nested() as savepoint, audit.disable(session):
                savepoint.rollback()
            insert_directly(session, row_id)
        assert actors(row_id) == ["test_actor"]

    def test_block_that_begins_in_a_failed_transaction(self, row_id):
        """Auditing can only be switched off after the rollback."""
        with (
            db.engine.connect() as connection,
            Session(connection) as session,
            Session(connection) as other,
        ):
            insert_directly(session, row_id)
            connection.commit()
            other.execute(sa.text("SELECT 1"))
            with pytest.raises(ProgrammingError):
                session.execute(sa.text("SELECT missing"))
            with audit.disable(session):
                connection.rollback()
                rename_directly(other, row_id, "b")
                connection.commit()
            rename_directly(session, row_id, "c")
            connection.commit()
        assert actors(row_id) == ["test_actor"] * 2

    def test_session_that_begins_on_the_connection_of_a_disabled_one(self, row_id):
        with (
            db.engine.connect() as connection,
            Session(connection) as session,
            Session(connection) as other,
        ):
            insert_directly(session, row_id)
            with audit.disable(session):
                connection.commit()
                other.execute(sa.text("SELECT 1"))
                self.write_with_the_driver(connection, row_id)
                connection.commit()
        assert actors(row_id) == ["test_actor"]

    @pytest.mark.parametrize("how", ["direct", "bulk", "flush"])
    def test_driver_that_rolls_back_an_explicit_transaction(self, row_id, how):
        engine = db.engine.execution_options(isolation_level="AUTOCOMMIT")
        with Session(engine) as session:
            connection = session.connection()
            insert_directly(session, row_id)
            connection.exec_driver_sql("BEGIN")
            with audit.disable(session):
                dbapi_connection: Any = connection.connection
                dbapi_connection.rollback()
                if connection.dialect.driver == "psycopg2":
                    # It ignores a transaction that it did not begin.
                    with contextlib.closing(dbapi_connection.cursor()) as cursor:
                        cursor.execute("ROLLBACK")
                self.write(session, row_id, how)
        assert actors(row_id) == [None]

    @pytest.mark.parametrize("how", ["invalidate", "close"])
    def test_other_connection_that_cannot_be_used(self, row_id, how):
        """Switching auditing off must not fail for a connection that is lost."""
        other = sa.create_engine(db.engine.url)
        with Session(binds={Article: db.engine, User: other}) as session:
            lost = session.connection(bind_arguments={"mapper": User})
            session.execute(sa.insert(Article).values(id=row_id, name="a"))
            getattr(lost, how)()
            try:
                audit.pg_audit_enabled = False
                session.execute(
                    sa.update(Article).where(Article.id == row_id).values(name="b")
                )
            finally:
                audit.pg_audit_enabled = True
            session.connection(bind_arguments={"mapper": Article}).commit()
        other.dispose()
        assert actors(row_id) == ["test_actor"]

    @pytest.mark.parametrize("how", ["direct", "bulk", "flush"])
    def test_driver_that_ends_the_transaction_while_disabled(self, row_id, how):
        with Session(db.engine) as session:
            insert_directly(session, row_id)
            with audit.disable(session):
                dbapi_connection: Any = session.connection().connection
                dbapi_connection.commit()
                self.write(session, row_id, how)
            session.commit()
        assert actors(row_id) == ["test_actor"]

    @pytest.mark.parametrize("read", [True, False])
    def test_write_after_the_driver_ended_the_transaction(self, row_id, read):
        with Session(db.engine) as session:
            insert_directly(session, row_id)
            dbapi_connection: Any = session.connection().connection
            dbapi_connection.commit()
            if read:
                session.execute(sa.text("SELECT 1"))
            rename_directly(session, row_id, "b")
            session.commit()
        assert actors(row_id) == ["test_actor"] * 2

    @pytest.mark.parametrize("announced", [True, False])
    def test_cursor_of_the_driver(self, row_id, announced):
        """SQLAlchemy does not see these statements, for example COPY."""
        with Session(db.engine) as session:
            if announced:
                audit.insert_transaction(session)
            with contextlib.closing(session.connection().connection.cursor()) as cursor:
                cursor.execute(f"INSERT INTO article (id, name) VALUES ({row_id}, 'a')")
            session.commit()
        assert actors(row_id) == ["test_actor" if announced else None]

    def test_statement_that_ends_a_transaction_and_writes(self, row_id):
        engine = sa.create_engine(db.engine.url, isolation_level="AUTOCOMMIT")
        with Session(engine) as session:
            connection = session.connection()
            connection.exec_driver_sql("BEGIN")
            insert_directly(session, row_id)
            connection.exec_driver_sql("COMMIT")
            connection.exec_driver_sql("BEGIN")
            rename_directly(session, row_id, "b")
            connection.exec_driver_sql("COMMIT")
        engine.dispose()
        assert actors(row_id) == ["test_actor"] * 2


class TestResetSettings:
    """These statements also reset what was sent for the trigger."""

    @pytest.mark.parametrize("statement", RESETS)
    def test_actor_is_sent_again(self, row_id, statement):
        """The first write is not audited, so no row exists for the transaction."""
        with Session(db.engine) as session:
            session.execute(sa.text("UPDATE article SET name = 'a' WHERE false"))
            session.execute(sa.text(statement))
            session.add(Article(id=row_id, name="a"))
            session.commit()
        assert transactions_of(row_id) == [("test_actor", "127.0.0.1", "session")]

    @pytest.mark.parametrize("statement", RESETS)
    def test_auditing_stays_off(self, row_id, statement):
        with Session(db.engine) as session:
            with audit.disable(session):
                insert_directly(session, row_id)
                session.execute(sa.text(statement))
                rename_directly(session, row_id, "b")
            rename_directly(session, row_id, "c")
            session.commit()
        assert actors(row_id) == ["test_actor"]

    @pytest.mark.parametrize("statement", [*RESETS, "DISCARD ALL"])
    def test_auditing_stays_off_in_autocommit_mode(self, row_id, statement):
        # DISCARD ALL also drops prepared statements, which psycopg before 3.3.5 does
        # not notice in autocommit mode.
        is_psycopg = db.engine.dialect.driver == "psycopg"
        engine = sa.create_engine(
            db.engine.url,
            isolation_level="AUTOCOMMIT",
            connect_args={"prepare_threshold": None} if is_psycopg else {},
        )
        with Session(engine) as session:
            connection = session.connection()
            with audit.disable(session):
                insert_directly(session, row_id)
                for part in statement.split(";"):
                    if part:
                        connection.exec_driver_sql(part)
                rename_directly(session, row_id, "b")
        engine.dispose()
        assert actors(row_id) == []


class TestSentStatements:
    @staticmethod
    def sent(statements: list[str]) -> list[str]:
        return [
            statement
            for statement in statements
            if "set_config" in statement or "pga_transaction" in statement
        ]

    def test_one_per_transaction(self, row_id, statements):
        with Session(db.engine) as session:
            for name in ("a", "b", "c"):
                session.merge(Article(id=row_id, name=name))
                session.flush()
                rename(session, row_id, f"{name}{name}")
                rename_directly(session, row_id, f"{name}{name}{name}")
            session.commit()
        assert len(self.sent(statements)) == 1
        assert len(actors(row_id)) == 9

    def test_none_for_reads(self, row_id, statements, monkeypatch):
        """The getter may be expensive, or fail where nothing is written."""

        def fail():
            raise AssertionError("called for a read")

        monkeypatch.setattr(audit, "get_actor_id", fail)
        monkeypatch.setattr(audit, "get_client_addr", fail)
        with Session(db.engine) as session:
            session.get(Article, row_id)
            session.scalars(sa.select(Article).where(Article.id.in_([1, 2]))).all()
            session.scalar(sa.select(sa.func.count()).select_from(Article))
            session.scalar(
                sa.select(sa.func.coalesce(sa.func.max(Article.id), 0)).where(
                    sa.exists().where(Article.name == "insert (")
                )
            )
            session.execute(sa.text("SELECT id FROM article WHERE (id = 1)"))
            session.execute(sa.text("SELECT pg_advisory_xact_lock(990001)"))
            session.begin_nested()
            session.execute(sa.text("LOCK TABLE article IN ROW EXCLUSIVE MODE"))
            session.commit()
        assert self.sent(statements) == []

    @pytest.mark.parametrize(
        "statement",
        [
            "SET TRANSACTION ISOLATION LEVEL SERIALIZABLE; -- before the update",
            "SET TRANSACTION ISOLATION LEVEL SERIALIZABLE /* ; route='/update' */",
            "/* a /* b */ ; update */ SET TRANSACTION ISOLATION LEVEL SERIALIZABLE",
        ],
    )
    def test_transaction_settings_with_comments_can_come_first(self, statement):
        """Some tools for tracing add a comment to every statement."""
        with Session(db.engine) as session:
            session.execute(sa.text("SET LOCAL application_name = 'job; (update)'"))
            session.execute(sa.text(statement))
            level = session.scalar(sa.text("SHOW transaction_isolation"))
        assert level == "serializable"

    def test_transaction_settings_can_come_first(self, row_id):
        """PostgreSQL rejects them after a query."""
        with Session(db.engine) as session:
            session.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
            session.add(Article(id=row_id, name="a"))
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_retention_does_not_need_an_actor(self, monkeypatch):
        def fail():
            raise AssertionError("called for the audit tables")

        monkeypatch.setattr(audit, "get_actor_id", fail)
        with Session(db.engine) as session:
            session.execute(sa.delete(audit.Activity).where(audit.Activity.id < 0))
            session.execute(
                sa.delete(audit.Transaction.__table__).where(audit.Transaction.id < 0)
            )

    def test_insert_transaction_sends_the_actor_once(self, row_id, statements):
        with Session(db.engine) as session:
            audit.insert_transaction(session)
            insert_directly(session, row_id)
            session.commit()
        assert len([s for s in statements if "set_config" in s]) == 1

    def test_database_without_the_audit_tables(self, monkeypatch):
        """It is checked once per transaction, and does not need an actor."""

        def fail():
            raise AssertionError("called for another database")

        monkeypatch.setattr(audit, "get_actor_id", fail)
        monkeypatch.setattr(audit, "_verified_engines", core.WeakSet())
        monkeypatch.setattr(audit.Transaction.__table__, "name", "pga_missing")
        executed: list[str] = []
        engine = sa.create_engine(db.engine.url)
        event.listen(
            engine, "before_cursor_execute", lambda c, k, sql, *_: executed.append(sql)
        )
        with Session(engine) as session:
            session.execute(sa.text("CREATE TEMP TABLE other (id int)"))
            executed.clear()
            for _ in range(3):
                session.execute(sa.text("INSERT INTO other VALUES (1)"))
        engine.dispose()
        assert len([sql for sql in executed if "native_transaction_id" in sql]) == 1

    def test_connection_after_the_session(self, row_id):
        """A later transaction on the connection does not belong to the session."""
        with db.engine.connect() as connection:
            with Session(connection) as session:
                insert_directly(session, row_id)
                session.commit()
            connection.commit()
            table = Article.__table__
            connection.execute(
                sa.update(table).where(table.c.id == row_id).values(name="b")
            )
            connection.commit()
        assert actors(row_id) == ["test_actor", None]

    def test_connection_after_a_session_that_only_read(self, row_id):
        with db.engine.begin() as connection:
            with Session(connection) as session:
                session.execute(sa.text("SELECT 1"))
            connection.execute(sa.insert(Article.__table__).values(id=row_id, name="a"))
        assert transactions_of(row_id) == [(None, None, "trigger")]

    def test_connection_after_a_session_in_the_same_transaction(self, row_id, login):
        """The transaction keeps the actor that the session has sent."""
        table = Article.__table__
        with db.engine.begin() as connection:
            with Session(connection) as session:
                login("alice")
                insert_directly(session, row_id)
            login("bob")
            connection.execute(
                sa.update(table).where(table.c.id == row_id).values(name="b")
            )
        assert actors(row_id) == ["alice", "alice"]

    @pytest.mark.parametrize("how", ["direct", "bulk"])
    def test_session_after_its_connection_was_committed(self, row_id, how):
        with db.engine.connect() as connection, Session(connection) as session:
            insert_directly(session, row_id)
            connection.commit()
            if how == "direct":
                rename_directly(session, row_id, "b")
            else:
                session.bulk_update_mappings(
                    sa.inspect(Article), [{"id": row_id, "name": "b"}]
                )
            connection.commit()
        assert actors(row_id) == ["test_actor"] * 2

    def test_earlier_session_after_a_later_one_on_its_connection(self, row_id):
        with db.engine.connect() as connection, Session(connection) as session:
            insert_directly(session, row_id)
            with Session(connection) as other:
                other.execute(sa.text("SELECT 1"))
            connection.commit()
            rename_directly(session, row_id, "b")
            connection.commit()
        assert actors(row_id) == ["test_actor"] * 2


class TestReadOnlyTransaction:
    """Like on a hot standby, nothing can be written."""

    @pytest.fixture(params=["statement", "option"])
    def session(self, request, monkeypatch):
        monkeypatch.setattr(audit, "_verified_engines", core.WeakSet())
        engine = db.engine
        if request.param == "option":
            engine = engine.execution_options(postgresql_readonly=True)
        with Session(engine) as session:
            if request.param == "statement":
                session.execute(sa.text("SET TRANSACTION READ ONLY"))
            yield session

    def test_function_that_may_write(self, session):
        """The actor is sent before it, which must not write a row."""
        assert session.scalar(sa.text("SELECT abs(-1)")) == 1
        assert session.scalar(sa.select(sa.func.abs(Article.id)).limit(1)) is None
        actor = sa.text("SELECT current_setting('flask_pga.actor_id', true)")
        assert session.scalar(actor) == "test_actor"

    def test_insert_transaction(self, session):
        """It is only needed before a write, which would fail as well."""
        with pytest.raises(InternalError, match="in a read-only transaction"):
            audit.insert_transaction(session)


class TestStreamedResults:
    """A server-side cursor cannot execute SHOW, SET or a write."""

    @pytest.fixture(params=["stream_results", "yield_per"])
    def session(self, request, monkeypatch):
        """A session whose connection uses such a cursor for every statement."""
        monkeypatch.setattr(audit, "_verified_engines", core.WeakSet())
        value = True if request.param == "stream_results" else 10
        with Session(db.engine) as session:
            session.connection(execution_options={request.param: value})
            yield session

    def test_function_call(self, session, row_id):
        """The first statement of a process that may write checks the audit tables."""
        statement = sa.text("SELECT abs(:id)")
        assert session.scalar(statement, {"id": -row_id}) == row_id

    def test_function_that_writes(self, session, row_id):
        name = f"pga_test_write_{row_id}"
        with db.engine.begin() as connection:
            connection.exec_driver_sql(
                f"CREATE FUNCTION {name}() RETURNS int LANGUAGE sql AS "
                f"'INSERT INTO article (id, name) VALUES ({row_id}, ''a'') RETURNING id'"
            )
        try:
            assert session.scalar(sa.text(f"SELECT {name}()")) == row_id
            session.commit()
        finally:
            with db.engine.begin() as connection:
                connection.exec_driver_sql(f"DROP FUNCTION {name}")
        assert actors(row_id) == ["test_actor"]

    @pytest.mark.parametrize("how", ["disable", "flag"])
    def test_switching_auditing_off_and_on(self, session, row_id, how):
        connection = session.connection()

        def write(name: str) -> None:
            connection.exec_driver_sql(
                f"INSERT INTO article (id, name) VALUES ({row_id}, '{name}') "
                "ON CONFLICT (id) DO UPDATE SET name = excluded.name",
                execution_options=NOT_STREAMED,
            )

        if how == "disable":
            with audit.disable(session):
                write("a")
        else:
            try:
                audit.pg_audit_enabled = False
                write("a")
            finally:
                audit.pg_audit_enabled = True
        write("b")
        session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_insert_transaction(self, session, row_id):
        audit.insert_transaction(session)
        with contextlib.closing(session.connection().connection.cursor()) as cursor:
            cursor.execute(f"INSERT INTO article (id, name) VALUES ({row_id}, 'a')")
        session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_disable_in_autocommit_mode(self, row_id):
        """With psycopg2, the commit ends an explicit transaction as text."""
        options = {"isolation_level": "AUTOCOMMIT", "stream_results": True}
        with Session(db.engine) as session:
            connection = session.connection(execution_options=options)
            with audit.disable(session):
                connection.exec_driver_sql("BEGIN", execution_options=NOT_STREAMED)
                connection.exec_driver_sql(
                    f"INSERT INTO article (id, name) VALUES ({row_id}, 'a')",
                    execution_options=NOT_STREAMED,
                )
                session.commit()
        with db.engine.connect() as connection:
            count = sa.select(sa.func.count()).where(Article.id == row_id)
            assert connection.scalar(count) == 1
        assert actors(row_id) == []


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("INSERT INTO a VALUES (1)", True),
        ("  /* x */ update a set b = 1", True),
        ("WITH d AS (DELETE FROM a RETURNING *) SELECT * FROM d", True),
        ("MERGE INTO a USING b ON true WHEN MATCHED THEN DO NOTHING", True),
        ("COPY a FROM STDIN", True),
        ("CALL p()", True),
        ("EXECUTE prepared", True),
        ("SELECT f(1)", True),
        ('SELECT "My Function" (1)', True),
        ("SELECT s.f (1)", True),
        ("SELECT * FROM f()", True),
        ("SELECT public.filter(1)", True),
        ('SELECT "public" . filter(1)', True),
        ("SELECT pg_custom_write(1)", True),
        ("SELECT pg_catalog.count(*), pg_catalog.pg_typeof(1)", False),
        ("SELECT pg_catalog.sign(1), pg_catalog.encode('a', 'hex')", False),
        ("SELECT sign(1)", True),
        ("SELECT public.sign(1)", True),
        ("SELECT pg_catalog.set_config('a.b', 'c', true)", True),
        ("SELECT * FROM unnest('{1}'::int[]) WITH ORDINALITY AS a(b, c)", False),
        ("SELECT CAST(a AS timestamp(3)) FROM b", False),
        ("SELECT a AS b, f(1)", True),
        ("SELECT a.alias f(1)", True),
        ("SELECT -- the same as\n f(1)", True),
        ("SELECT -- the same as\r f(1)", True),
        ("SELECT -- see pg_catalog.\n sign(1)", True),
        ("SET LOCAL x = 1; SELECT f(1)", True),
        ("SELECT a.b FROM a WHERE a.b IN (1) AND (a.c = 1 OR (a.d))", False),
        ("SELECT count(*), max(a), now() FROM a", False),
        ("SELECT a FROM b LEFT JOIN (SELECT 1) c ON (true)", False),
        ("SELECT a FROM b WHERE c = %(c_1)s LIMIT %(param_1)s", False),
        ("SELECT pg_advisory_lock(1)", False),
        ("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE", False),
        ("-- app\nset local x = 'f(1)' ;", False),
        ("LOCK TABLE a IN SHARE UPDATE EXCLUSIVE MODE", False),
        ("SAVEPOINT sa_savepoint_1", False),
        ("ROLLBACK TO SAVEPOINT sa_savepoint_1", False),
        ("PREPARE TRANSACTION 'update'", False),
        ("SET LOCAL x = 1; -- before the update", False),
        ("SET LOCAL x = 1 /* ; update */", False),
        ("SET LOCAL x = 1 -- ; update", False),
        ("SET LOCAL x = 1 /* a /* b */ ; update */", False),
        ("SET LOCAL x = 'a; (update)'; /* f(1) */ ", False),
        ("SET LOCAL x = 'it''s; f(1)'", False),
        (r"SET LOCAL x = E'it\'s; f(1)'", False),
        ('SET LOCAL "a;b" = 1 /* f(1) */', False),
        ("SET LOCAL x = 1; LOCK TABLE a IN SHARE UPDATE EXCLUSIVE MODE;", False),
        ("SET LOCAL x = ';'; UPDATE a SET b = ';'", True),
        ("SET LOCAL x = 1; /* a */ SELECT f(1) -- ;", True),
        (r"SET LOCAL x = E'\''; UPDATE a SET b = 'c'", True),
        (r"SET LOCAL x = '\'; UPDATE a SET b = 'c'", True),
        ("SET LOCAL x = $$'$$; UPDATE a SET b = ''", True),
        ("SET LOCAL x = $a$ /* $a$; UPDATE a SET b = '*/'", True),
        ("SET LOCAL x = $é1$'$é1$; UPDATE a SET b = ''", True),
        ("SAVEPOINT a$$; UPDATE a SET b = 1; RELEASE SAVEPOINT a$$", True),
        ("SAVEPOINT é$b$; UPDATE a SET b = 1; RELEASE SAVEPOINT é$b$", True),
        ("SET LOCAL x = $é$; UPDATE a$é$", False),
        ("/* a /* b */ ; update */ SET LOCAL x = 1", False),
        ("/* a /* b */ */ UPDATE a SET b = 1", True),
        ("-- a\r/* b */ SET LOCAL x = 'f(1)'", False),
    ],
)
def test_statements_that_may_write(sql, expected):
    assert _may_write(sql) is expected


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("COMMIT", True),
        ("/* a /* b */ c */ RESET ALL", True),
        ("SELECT 1; /* a /* b */ c */ commit", True),
        ("SELECT 1; -- a\n rollback", True),
        ("SET /* ; */ x TO DEFAULT", True),
        ("SELECT '/*'; COMMIT; SELECT '*/'", True),
        ("SELECT $a$ /* $a$; COMMIT /* b */", True),
        (r"SELECT E'\' /*'; COMMIT /* b */", True),
        ('SELECT "/*"; COMMIT /* b */', True),
        # A DO block can end the transaction too.
        ("DO $$ BEGIN PERFORM 1; COMMIT; END $$", True),
        ("DO $$ BEGIN PERFORM 1; /* a /* b */ c */ COMMIT; END $$", True),
        ("DO 'BEGIN PERFORM 1; -- a\nCOMMIT; END'", True),
        ("DO 'BEGIN PERFORM ''--''; RESET ALL; END'", True),
        ("DO 'BEGIN PERFORM ''/*''; COMMIT; END'", True),
        ("DO 'BEGIN PERFORM ''--''; /* a */ COMMIT; END'", True),
        (r"DO E'BEGIN PERFORM \'--\'; /* a */ COMMIT; END'", True),
        (r"DO E'BEGIN PERFORM 1; -- a\nCOMMIT; END'", True),
        (r"DO E'BEGIN PERFORM \x27--\x27; COMMIT; END'", True),
        (r"DO E'BEGIN PERFORM \'\'; -- a\n COMMIT /* a */; xEND'", True),
        (r"DO E'BEGIN PERFORM \x27/*\47; /**/ COMMIT /**/; xEND'", True),
        (r"DO E'BEGIN PERFORM \u0027/*\U00000027; /**/ COMMIT /**/; xEND'", True),
        (r"DO E'BEGIN PERFORM 1; /**/\tCOMMIT /**/; xEND'", True),
        (r"DO E'BEGIN PERFORM 1;\n\tCOMMIT; xEND'", True),
        (r"SELECT E'\UFFFFFFFF -- a'", False),
        ("SELECT 1", False),
        ("SELECT 1 /* ; COMMIT */", False),
        ("SELECT 1 /* a /* b */ ; COMMIT */", False),
        ("SELECT 1 -- ; COMMIT", False),
    ],
)
def test_statements_that_end_the_settings(sql, expected):
    assert core._ends_settings(sql) is expected


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT '{'a' * 200_000}'",
        "/* a */ " * 200 + "SELECT 1",
        " " * 9000 + "SELECT 1",
        f"SET LOCAL a.b = '{'(' * 200_000}'",
        "SET LOCAL a = 1; " * 10_000,
        f"SELECT '{';/*' * 100_000}'",
        f"SELECT '{';/*' * 100_000}' /* a */",
        "SELECT 1 /* " + ";/*" * 100_000,
        f"SET LOCAL a.b = '{';/*' * 100_000}(' /* a */",
        "SELECT '" + "".join(f"$a{n}$" for n in range(50_000)) + "' /* a */",
        "SELECT '" + "''" * 200_000 + "' /* a */",
    ],
    ids=[
        "literal",
        "comments",
        "spaces",
        "setting",
        "settings",
        "unterminated comments in a literal",
        "unterminated comments in a literal, and a comment",
        "nested comments",
        "unterminated comments in a setting",
        "dollar signs",
        "quotes",
    ],
)
def test_long_statement_is_searched_quickly(sql):
    """Such as a file in hexadecimal digits. This took minutes or longer."""
    started = time.perf_counter()
    assert not _may_write(sql)
    assert not core._ends_settings(sql)
    assert time.perf_counter() - started < 2


class TestUnusedRows:
    """Only the trigger knows whether a write records an activity."""

    @pytest.fixture
    def count(self):
        """Return how many transaction rows were added."""
        before = transaction_ids()
        return lambda: len(transaction_ids() - before)

    def test_write_that_matches_no_row(self, count):
        with Session(db.engine) as session:
            rename(session, 0, "a")
            session.commit()
        assert count() == 0

    def test_same_values(self, row_id):
        with Session(db.engine) as session:
            session.add(Article(id=row_id, name="a"))
            session.commit()
            before = transaction_ids()
            rename(session, row_id, "a")
            session.commit()
        assert transaction_ids() == before

    def test_only_excluded_columns(self, row_id):
        with Session(db.engine) as session:
            tagged = Tagged(id=row_id, secret="a")
            session.add(tagged)
            session.commit()
            before = transaction_ids()
            tagged.secret = "b"
            session.commit()
        assert transaction_ids() == before

    def test_parent_of_audited_objects(self, count):
        with Session(db.engine) as session:
            folder = Folder(name="unused-rows")
            session.add(folder)
            session.commit()
            session.delete(folder)
            session.commit()
        assert count() == 0
        assert File.__table__ is not None


class TestChangedActor:
    @pytest.mark.parametrize("how", ["flush", "orm", "direct", "bulk"])
    def test_each_write_has_its_actor(self, row_id, login, how):
        with Session(db.engine) as session:
            login("alice")
            session.add(Article(id=row_id, name="a"))
            session.flush()
            for actor in ("bob", "alice"):
                login(actor)
                if how == "flush":
                    session.get_one(Article, row_id).name = actor
                    session.flush()
                elif how == "orm":
                    rename(session, row_id, actor)
                elif how == "direct":
                    rename_directly(session, row_id, actor)
                else:
                    session.bulk_update_mappings(
                        sa.inspect(Article), [{"id": row_id, "name": actor}]
                    )
            session.commit()
        assert actors(row_id) == ["alice", "bob", "alice"]

    def test_writes_of_one_actor_share_a_row(self, row_id, login):
        before = transaction_ids()
        with Session(db.engine) as session:
            for actor in ("alice", "bob"):
                login(actor)
                session.merge(Article(id=row_id, name=actor))
                session.flush()
                rename(session, row_id, f"{actor}2")
            session.commit()
        assert actors(row_id) == ["alice", "alice", "bob", "bob"]
        assert len(transaction_ids() - before) == 2

    def test_login(self, row_id, login):
        login(None)
        with Session(db.engine) as session:
            session.add(Article(id=row_id, name="a"))
            session.flush()
            login("alice")
            rename(session, row_id, "b")
            session.commit()
        assert actors(row_id) == [None, "alice"]

    @pytest.mark.parametrize("written", [True, False])
    def test_logout_keeps_the_previous_actor(self, row_id, login, written, monkeypatch):
        with Session(db.engine) as session:
            login("alice")
            if written:
                session.add(User(id=row_id, name="u"))
            else:
                session.add(CascadeParent(id=row_id))
            session.flush()
            login(None)
            monkeypatch.setattr(audit, "get_client_addr", lambda: None)
            session.add(Article(id=row_id, name="a"))
            session.flush()
            rename_directly(session, row_id, "b")
            login("bob")
            rename(session, row_id, "c")
            session.commit()
        assert actors(row_id) == ["alice", "alice", "bob"]

    def test_changed_client_address(self, row_id, monkeypatch):
        with Session(db.engine) as session:
            session.add(Article(id=row_id, name="a"))
            session.flush()
            monkeypatch.setattr(audit, "get_client_addr", lambda: "192.0.2.7")
            rename(session, row_id, "b")
            session.commit()
        assert transactions_of(row_id) == [
            ("test_actor", "127.0.0.1", "session"),
            ("test_actor", "192.0.2.7", "session"),
        ]

    @pytest.mark.parametrize("how", ["orm", "direct"])
    def test_savepoint_that_is_rolled_back(self, row_id, login, how):
        write = rename if how == "orm" else rename_directly
        with Session(db.engine) as session:
            login("alice")
            session.add(Article(id=row_id, name="a"))
            session.flush()
            savepoint = session.begin_nested()
            login("bob")
            write(session, row_id, "b")
            savepoint.rollback()
            write(session, row_id, "c")
            login("alice")
            write(session, row_id, "d")
            session.commit()
        assert actors(row_id) == ["alice", "bob", "alice"]

    def test_savepoint_with_comments_added_to_each_statement(self, row_id, login):
        """Tracing tools add them, and the listener may see them."""

        def comment(conn, cursor, statement, parameters, *_):
            return f"/* a; b */ -- c\n {statement}", parameters

        with db.engine.connect() as connection:
            event.listen(connection, "before_cursor_execute", comment, retval=True)
            with Session(connection) as session:
                login("alice")
                session.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
                savepoint = session.begin_nested()
                insert_directly(session, row_id)
                savepoint.rollback()
                insert_directly(session, row_id)
                session.commit()
            connection.commit()
        assert actors(row_id) == ["alice"]

    def test_first_write_in_a_savepoint_that_is_rolled_back(self, row_id):
        with Session(db.engine) as session:
            savepoint = session.begin_nested()
            insert_directly(session, row_id)
            savepoint.rollback()
            insert_directly(session, row_id)
            session.commit()
        assert actors(row_id) == ["test_actor"]

    def test_released_savepoint(self, row_id, login):
        with Session(db.engine) as session:
            login("alice")
            session.add(Article(id=row_id, name="a"))
            session.flush()
            with session.begin_nested():
                login("bob")
                rename(session, row_id, "b")
            rename_directly(session, row_id, "c")
            session.commit()
        assert actors(row_id) == ["alice", "bob", "bob"]


class TestGetterThatUsesTheSession:
    """Like the default getter with Flask-Login, whose user loader runs a query."""

    @pytest.fixture
    def user(self, row_id):
        with db.engine.begin() as connection:
            connection.execute(sa.insert(User.__table__).values(id=row_id, name="u"))
        return row_id

    @pytest.fixture
    def session(self, user, monkeypatch):
        """A session. The getter loads the user with it, but only once."""
        loaded: list[User] = []
        with Session(db.engine) as session:

            def current_user_id():
                if not loaded:
                    loaded.append(session.get_one(User, user))
                return str(loaded[0].id)

            monkeypatch.setattr(audit, "get_actor_id", current_user_id)
            session.info["load"] = current_user_id
            yield session

    @pytest.mark.parametrize("how", ["flush", "orm", "direct", "bulk"])
    @pytest.mark.parametrize("loaded_first", [True, False])
    def test_write(self, session, row_id, how, loaded_first):
        if loaded_first:
            session.info["load"]()
        if how == "flush":
            session.add(Article(id=row_id, name="a"))
        elif how == "orm":
            session.execute(sa.insert(Article).values(id=row_id, name="a"))
        elif how == "direct":
            insert_directly(session, row_id)
        else:
            session.bulk_save_objects([Article(id=row_id, name="a")])
        session.commit()
        assert actors(row_id) == [str(row_id)]

    def test_is_called_once_per_flush(self, row_id, monkeypatch):
        calls = []
        monkeypatch.setattr(audit, "get_actor_id", lambda: calls.append(1) or "actor")
        with Session(db.engine) as session:
            parent = CascadeParent(id=row_id)
            session.add_all([parent, Article(id=row_id, name="a")])
            session.add(CascadeChild(id=row_id, parent_id=row_id))
            session.commit()
        assert len(calls) == 1
        assert actors(row_id) == ["actor"]

    def test_does_not_flush(self, user, row_id, monkeypatch):
        """Pending objects would be written before the actor is sent."""
        with Session(db.engine) as session:

            def current_user():
                session.scalars(sa.select(User).where(User.id == user)).one()
                return "alice"

            monkeypatch.setattr(audit, "get_actor_id", current_user)
            session.add(Article(id=row_id, name="a"))
            session.connection().execute(
                sa.insert(CascadeParent.__table__).values(id=row_id)
            )
            session.commit()
        assert actors(row_id) == ["alice"]

    @pytest.mark.parametrize("how", ["error", "no work"])
    def test_flush_that_does_not_start(self, row_id, login, how):
        """SQLAlchemy reports the start of this flush, but not its end."""

        def stop(session, *_):
            if how == "error":
                raise LookupError("no flush")
            session.expunge_all()

        with Session(db.engine) as session:
            login("alice")
            session.add(Article(id=row_id, name="a"))
            event.listen(session, "before_flush", stop)
            with contextlib.suppress(LookupError):
                session.flush()
            event.remove(session, "before_flush", stop)
            session.expunge_all()
            login("bob")
            session.bulk_save_objects([Article(id=row_id, name="b")])
            session.commit()
        assert actors(row_id) == ["bob"]

    def test_error_makes_the_write_fail(self, row_id, monkeypatch):
        def fail():
            raise LookupError("no user")

        with Session(db.engine) as session:
            with monkeypatch.context() as patch:
                patch.setattr(audit, "get_actor_id", fail)
                with pytest.raises(LookupError):
                    insert_directly(session, row_id)
            insert_directly(session, row_id)
            session.commit()
        assert actors(row_id) == ["test_actor"]


class TestSource:
    def test_session(self, row_id):
        with Session(db.engine) as session:
            session.add(Article(id=row_id, name="a"))
            session.commit()
        assert transactions_of(row_id) == [("test_actor", "127.0.0.1", "session")]

    def test_anonymous_session(self, row_id, monkeypatch):
        monkeypatch.setattr(audit, "get_actor_id", lambda: None)
        monkeypatch.setattr(audit, "get_client_addr", lambda: None)
        with Session(db.engine) as session:
            session.add(Article(id=row_id, name="a"))
            session.commit()
        assert transactions_of(row_id) == [(None, None, "session")]

    def test_other_connection(self, row_id):
        with db.engine.begin() as connection:
            connection.execute(sa.insert(Article.__table__).values(id=row_id, name="a"))
        assert transactions_of(row_id) == [(None, None, "trigger")]

    def test_other_client_that_names_an_actor(self, row_id):
        """Follow "Other database clients" in the README."""
        with db.engine.begin() as connection:
            connection.execute(
                sa.text("SELECT set_config('flask_pga.actor_id', 'nightly-job', true)")
            )
            connection.execute(sa.insert(Article.__table__).values(id=row_id, name="a"))
        with db.engine.begin() as connection:
            table = Article.__table__
            connection.execute(
                sa.update(table).where(table.c.id == row_id).values(name="b")
            )
        assert transactions_of(row_id) == [
            ("nightly-job", None, "trigger"),
            (None, None, "trigger"),
        ]

    def test_other_client_clearing_actor_id_starts_unattributed_row(self, row_id):
        """Clearing flask_pga.actor_id to '' in direct SQL must not reuse earlier actor (#197)."""
        with db.engine.begin() as connection:
            connection.execute(
                sa.text("SELECT set_config('flask_pga.actor_id', 'nightly-job', true)")
            )
            connection.execute(sa.insert(Article.__table__).values(id=row_id, name="a"))
            connection.execute(
                sa.text("SELECT set_config('flask_pga.actor_id', '', true)")
            )
            table = Article.__table__
            connection.execute(
                sa.update(table).where(table.c.id == row_id).values(name="b")
            )
        assert transactions_of(row_id) == [
            ("nightly-job", None, "trigger"),
            (None, None, "trigger"),
        ]

    def test_other_client_clearing_client_addr_starts_unattributed_row(self, row_id):
        """Clearing flask_pga.client_addr to '' in direct SQL must not reuse earlier addr (#197)."""
        with db.engine.begin() as connection:
            connection.execute(
                sa.text("SELECT set_config('flask_pga.client_addr', '10.0.0.1', true)")
            )
            connection.execute(sa.insert(Article.__table__).values(id=row_id, name="a"))
            connection.execute(
                sa.text("SELECT set_config('flask_pga.client_addr', '', true)")
            )
            table = Article.__table__
            connection.execute(
                sa.update(table).where(table.c.id == row_id).values(name="b")
            )
        assert transactions_of(row_id) == [
            (None, "10.0.0.1", "trigger"),
            (None, None, "trigger"),
        ]

    def test_other_client_clearing_actor_id_keeps_client_addr(self, row_id):
        """Clearing actor_id while keeping client_addr starts a new row with NULL actor (#197)."""
        with db.engine.begin() as connection:
            connection.execute(
                sa.text(
                    "SELECT set_config('flask_pga.actor_id', 'nightly-job', true), "
                    "set_config('flask_pga.client_addr', '10.0.0.1', true)"
                )
            )
            connection.execute(sa.insert(Article.__table__).values(id=row_id, name="a"))
            connection.execute(
                sa.text("SELECT set_config('flask_pga.actor_id', '', true)")
            )
            table = Article.__table__
            connection.execute(
                sa.update(table).where(table.c.id == row_id).values(name="b")
            )
        assert transactions_of(row_id) == [
            ("nightly-job", "10.0.0.1", "trigger"),
            (None, "10.0.0.1", "trigger"),
        ]

    @pytest.mark.parametrize("anonymous", [True, False])
    def test_session_that_joins_a_transaction(self, row_id, monkeypatch, anonymous):
        """The row of the trigger gets the actor, and so do its activities."""
        if anonymous:
            monkeypatch.setattr(audit, "get_actor_id", lambda: None)
            monkeypatch.setattr(audit, "get_client_addr", lambda: None)
        with db.engine.begin() as connection:
            connection.execute(sa.insert(Article.__table__).values(id=row_id, name="a"))
            with Session(connection) as session:
                rename(session, row_id, "b")
                session.commit()
        row = (None, None) if anonymous else ("test_actor", "127.0.0.1")
        assert transactions_of(row_id) == [(*row, "session")] * 2

    def test_row_of_an_anonymous_session_is_kept(self, row_id, login, monkeypatch):
        """Only a row of the trigger may get another actor."""
        login(None)
        monkeypatch.setattr(audit, "get_client_addr", lambda: None)
        with Session(db.engine) as session:
            session.add(Article(id=row_id, name="a"))
            session.flush()
            login("alice")
            rename(session, row_id, "b")
            session.commit()
        assert transactions_of(row_id) == [
            (None, None, "session"),
            ("alice", None, "session"),
        ]

    def test_insert_transaction_writes_the_row(self, row_id):
        with Session(db.engine) as session:
            audit.insert_transaction(session)
            audit.insert_transaction(session)
            table = audit.Transaction.__table__
            assert session.execute(
                sa.select(table.c.actor_id, table.c.source).where(
                    table.c.native_transaction_id == sa.func.pg_current_xact_id()
                )
            ).all() == [("test_actor", "session")]
            before = transaction_ids()
            insert_directly(session, row_id)
            session.commit()
        assert len(transaction_ids() - before) == 1

    def test_insert_transaction_keeps_the_row_of_an_anonymous_session(
        self, row_id, login, monkeypatch
    ):
        login(None)
        monkeypatch.setattr(audit, "get_client_addr", lambda: None)
        with Session(db.engine) as session:
            insert_directly(session, row_id)
            login("alice")
            audit.insert_transaction(session)
            rename_directly(session, row_id, "b")
            session.commit()
        assert actors(row_id) == [None, "alice"]

    def test_insert_transaction_after_a_logout(self, row_id, login, monkeypatch):
        """The row has the actor that the transaction keeps."""
        with Session(db.engine) as session:
            login("alice")
            session.connection().execute(
                sa.insert(CascadeParent.__table__).values(id=row_id)
            )
            login(None)
            monkeypatch.setattr(audit, "get_client_addr", lambda: None)
            before = transaction_ids()
            audit.insert_transaction(session)
            with contextlib.closing(session.connection().connection.cursor()) as cursor:
                cursor.execute(f"INSERT INTO article (id, name) VALUES ({row_id}, 'a')")
            session.commit()
        assert transactions_of(row_id) == [("alice", "127.0.0.1", "session")]
        assert len(transaction_ids() - before) == 1

    def test_insert_transaction_keeps_the_row_of_another_client(
        self, row_id, login, monkeypatch
    ):
        """An anonymous session does not replace an actor that was named with SQL."""
        login(None)
        monkeypatch.setattr(audit, "get_client_addr", lambda: None)
        with db.engine.begin() as connection:
            connection.execute(sa.insert(Article.__table__).values(id=row_id, name="a"))
            connection.execute(
                sa.text("SELECT set_config('flask_pga.actor_id', 'nightly-job', true)")
            )
            with Session(connection) as session:
                audit.insert_transaction(session)
                rename_directly(session, row_id, "b")
        assert transactions_of(row_id) == [
            (None, None, "trigger"),
            ("nightly-job", None, "trigger"),
        ]

    def test_insert_transaction_keeps_rows_before_the_newest(self, row_id):
        """Only the newest row can get the actor, as in the trigger."""
        with db.engine.begin() as connection:
            connection.execute(sa.insert(Article.__table__).values(id=row_id, name="a"))
            connection.execute(
                sa.text("SELECT set_config('flask_pga.actor_id', 'nightly-job', true)")
            )
            table = Article.__table__
            connection.execute(
                sa.update(table).where(table.c.id == row_id).values(name="b")
            )
            with Session(connection) as session:
                audit.insert_transaction(session)
        assert transactions_of(row_id) == [
            (None, None, "trigger"),
            ("nightly-job", None, "trigger"),
        ]

    def test_is_not_loaded_with_the_other_columns(self):
        """The column does not exist until the migration has run."""
        assert "source" not in str(sa.select(audit.Transaction))


class TestPrivileges:
    def test_role_that_can_only_write_the_audited_table(self, row_id):
        """The trigger function has the privileges of its owner."""
        role = f"pga_writer_{uuid.uuid4().hex[:12]}"
        schema = audit.context["schema_prefix"].rstrip(".")
        with db.engine.begin() as connection:
            for statement in (
                f"CREATE ROLE {role}",
                f"GRANT USAGE ON SCHEMA public, {schema} TO {role}",
                f"GRANT SELECT, INSERT, UPDATE ON article TO {role}",
            ):
                connection.execute(sa.text(statement))
        try:
            with Session(db.engine) as session:
                session.execute(sa.text(f"SET LOCAL ROLE {role}"))
                session.add(Article(id=row_id, name="a"))
                session.flush()
                rename(session, row_id, "b")
                session.commit()
        finally:
            with db.engine.begin() as connection:
                connection.execute(sa.text(f"DROP OWNED BY {role}"))
                connection.execute(sa.text(f"DROP ROLE {role}"))
        assert actors(row_id) == ["test_actor"] * 2


class TestActorTypes:
    @pytest.mark.parametrize(
        ("type_", "values"),
        [
            (sa.BigInteger(), [2**40, 7]),
            (sa.String(8), ["alice", "bob's"]),
            (sa.Enum("red", "blue", name="pga_colour"), ["red", "blue"]),
            (UUID(as_uuid=True), [uuid.UUID(int=1), uuid.UUID(int=2)]),
        ],
        ids=["bigint", "varchar", "enum", "uuid"],
    )
    @pytest.mark.parametrize("schema_name", [None, "Audit-Log"])
    def test_actor_model(self, tmp_path, type_, values, schema_name):
        current: list[Any] = [None]
        audit = PostgreSQLAudit(
            schema_name=schema_name,
            actor_cls="Person",
            actor_id_getter=lambda: current[0],
            client_address_getter=lambda: None,
        )
        with migration_project(tmp_path / "migrations", audit) as project:

            class Person(project.db.Model):  # ty: ignore[unsupported-base]
                __tablename__ = "person"
                id = mapped_column(type_, primary_key=True)

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "item"
                id = mapped_column(sa.Integer, primary_key=True)

            project.init_audit()
            project.revision("1")
            project.upgrade()
            with Session(project.db.engine) as session:
                session.add_all([Person(id=value) for value in values])
                session.flush()
                for number, value in enumerate(values):
                    current[0] = value
                    session.add(Item(id=number))
                    session.flush()
                session.commit()
                activity, transaction = audit.Activity, audit.Transaction
                assert (
                    session.scalars(
                        sa.select(transaction.actor_id)
                        .join(activity, activity.transaction_id == transaction.id)
                        .order_by(activity.id)
                    ).all()
                    == values
                )

                if isinstance(type_, sa.String) and not isinstance(type_, sa.Enum):
                    current[0] = "much too long"
                    session.add(Item(id=100))
                    with pytest.raises(DataError, match="too long"):
                        session.flush()

    def test_empty_actor_is_no_actor(self, row_id, login):
        login("")
        with Session(db.engine) as session:
            session.add(Article(id=row_id, name="a"))
            session.commit()
        assert actors(row_id) == [None]

    def test_empty_actor_keeps_the_previous_actor(self, row_id, login):
        with Session(db.engine) as session:
            login("alice")
            insert_directly(session, row_id)
            login("")
            rename_directly(session, row_id, "b")
            session.commit()
        assert actors(row_id) == ["alice", "alice"]

    @pytest.mark.parametrize("actor", [12, 0, uuid.UUID(int=42)], ids=str)
    @pytest.mark.parametrize("announced", [True, False])
    def test_other_type_in_a_text_column(self, row_id, login, actor, announced):
        """The default getter returns the ID of the user as it is."""
        login(actor)
        with Session(db.engine) as session:
            if announced:
                audit.insert_transaction(session)
            session.add(Article(id=row_id, name="a"))
            session.commit()
        assert actors(row_id) == [str(actor)]


def test_removed_listeners_do_not_affect_open_sessions(row_id):
    """Connections that are still open keep their listener."""
    try:
        with Session(db.engine) as session:
            insert_directly(session, row_id)
            session.commit()
            session.connection()
            audit.remove_listeners()
            rename_directly(session, row_id, "b")
            session.commit()
    finally:
        audit.attach_listeners()
    assert actors(row_id) == ["test_actor", None]


def test_first_audit_provides_the_actor(row_id):
    """Every PostgreSQLAudit object listens to all sessions of the process."""
    other = PostgreSQLAudit(actor_id_getter=lambda: "other", schema_name="audit")
    other.Transaction = audit.Transaction
    other.Activity = audit.Activity
    other.pg_audit_classes = set()
    other.attach_listeners()
    try:
        with Session(db.engine) as session:
            session.add(Article(id=row_id, name="a"))
            session.commit()
    finally:
        other.remove_listeners()
    assert actors(row_id) == ["test_actor"]


class TestTwoDatabases:
    """Each has its own SQLAlchemy and PostgreSQLAudit object, in one process."""

    @pytest.fixture(params=[True, False], ids=["global_first", "own_first"])
    def global_first(self, request) -> bool:
        """Whether the global audit object listens to sessions before the other one."""
        return request.param

    @staticmethod
    @contextlib.contextmanager
    def second_app(directory, global_first: bool, schema_name: str | None):
        own = PostgreSQLAudit(actor_id_getter=lambda: "own", schema_name=schema_name)
        with migration_project(directory, own) as project:

            class Note(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "note"
                id = mapped_column(sa.Integer, primary_key=True)

            project.model = Note
            if global_first:
                audit.attach_listeners()
            project.init_audit()
            audit.attach_listeners()
            yield project

    @pytest.fixture
    def project(self, tmp_path, login, global_first, row_id):
        login("global")
        schema_name = audit.schema_name
        with self.second_app(tmp_path / "m", global_first, schema_name) as project:
            project.revision("1")
            project.upgrade()
            yield project

    @staticmethod
    def recorded(project) -> list[str | None]:
        activity = project.audit.Activity.__table__
        transaction = project.audit.Transaction.__table__
        statement = (
            sa.select(transaction.c.actor_id)
            .select_from(
                activity.outerjoin(
                    transaction, activity.c.transaction_id == transaction.c.id
                )
            )
            .order_by(activity.c.id)
        )
        with project.db.engine.connect() as connection:
            return list(connection.scalars(statement))

    @pytest.mark.parametrize("how", ["flush", "direct"])
    def test_each_session_has_the_actor_of_its_audit(
        self, project, monkeypatch, row_id, how
    ):
        with app.app_context():
            with FlaskSession(db) as session:
                insert_directly(session, row_id)
                session.commit()
            assert actors(row_id) == ["global"]

        def fail():
            raise AssertionError("called for another database")

        monkeypatch.setattr(audit, "get_actor_id", fail)
        session = project.db.session
        for id in (1, 2):
            if how == "flush":
                session.add(project.model(id=id))
            else:
                session.connection().execute(
                    sa.insert(project.model.__table__).values(id=id)
                )
            session.commit()
        assert self.recorded(project) == ["own", "own"]

    def test_flush_after_a_plain_session(self, project, monkeypatch, global_first):
        """The other audit object then knows the database, but is still not asked."""
        with Session(project.db.engine) as session:
            session.add(project.model(id=1))
            session.commit()

        def fail():
            raise AssertionError("called for the session of another audit object")

        monkeypatch.setattr(audit, "get_actor_id", fail)
        project.db.session.add(project.model(id=2))
        project.db.session.commit()
        first = "global" if global_first else "own"
        assert self.recorded(project) == [first, "own"]

    def test_sessions_that_share_a_connection(self, project, global_first):
        """A plain session has the actor of the audit that listens first."""
        statement = sa.insert(project.model.__table__)
        with (
            project.db.engine.begin() as connection,
            Session(connection) as plain,
            project.db.session() as own,
        ):
            for id in range(4):
                session = plain if id % 2 else own
                bind = {"bind": connection}
                session.execute(statement, {"id": id}, bind_arguments=bind)
        first = "global" if global_first else "own"
        assert self.recorded(project) == ["own", first] * 2

    def test_database_that_only_the_other_audit_knows(
        self, tmp_path, row_id, login, global_first
    ):
        login("global")
        engine = db.engine
        with self.second_app(tmp_path / "m", global_first, "pga_missing") as project:
            session = project.db.session
            connection = session.connection(bind_arguments={"bind": engine})
            connection.execute(sa.insert(Article.__table__).values(id=row_id, name="a"))
            session.commit()
        assert actors(row_id) == ["global"]


# What matters here about the trigger function of 1.3.x: it uses the newest row of the
# transaction, and does not know the settings.
TRIGGER_FUNCTION_OF_1_3 = """
CREATE OR REPLACE FUNCTION {prefix}create_activity() RETURNS trigger AS $$
DECLARE
    _transaction_id bigint;
    _verb text := lower(TG_OP);
BEGIN
    _transaction_id := (
        SELECT id
        FROM {prefix}pga_transaction
        WHERE native_transaction_id = pg_current_xact_id()
            AND issued_at >= (now() AT TIME ZONE 'UTC')
        ORDER BY issued_at DESC
        LIMIT 1
    );
    IF _transaction_id IS NULL THEN
        INSERT INTO {prefix}pga_transaction(native_transaction_id, issued_at)
        VALUES (pg_current_xact_id(), statement_timestamp() AT TIME ZONE 'UTC')
        RETURNING id INTO _transaction_id;
    END IF;
    IF TG_OP = 'DELETE' THEN
        INSERT INTO {prefix}pga_activity(table_name, verb, row_key,
            native_transaction_id, transaction_id)
        SELECT TG_TABLE_NAME, _verb, jsonb_build_array(o.id::text),
            pg_current_xact_id(), _transaction_id
        FROM old_table AS o;
    ELSE
        INSERT INTO {prefix}pga_activity(table_name, verb, row_key,
            native_transaction_id, transaction_id)
        SELECT TG_TABLE_NAME, _verb, jsonb_build_array(n.id::text),
            pg_current_xact_id(), _transaction_id
        FROM new_table AS n;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
"""


class TestBeforeTheMigration:
    """1.4.0 may be deployed before its migration is applied."""

    @pytest.fixture
    def connection(self):
        """A connection to a database that has the tables and trigger of 1.3.x."""
        prefix = audit.context["schema_prefix"]
        with db.engine.connect() as connection:
            transaction = connection.begin()
            connection.execute(
                sa.text(f"ALTER TABLE {prefix}pga_transaction DROP COLUMN source")
            )
            connection.exec_driver_sql(TRIGGER_FUNCTION_OF_1_3.format(prefix=prefix))
            yield connection
            transaction.rollback()

    @staticmethod
    def recorded(connection, table_name="article") -> list[tuple]:
        activity, transaction = audit.Activity.__table__, audit.Transaction.__table__
        return [
            tuple(row)
            for row in connection.execute(
                sa.select(
                    transaction.c.actor_id, sa.func.host(transaction.c.client_addr)
                )
                .select_from(
                    activity.outerjoin(
                        transaction, activity.c.transaction_id == transaction.c.id
                    )
                )
                .where(
                    activity.c.native_transaction_id == sa.func.pg_current_xact_id(),
                    activity.c.table_name == table_name,
                )
                .order_by(activity.c.id)
            )
        ]

    @pytest.mark.parametrize("how", ["flush", "orm", "text", "direct", "bulk"])
    def test_write_has_the_actor(self, connection, row_id, how):
        with Session(connection) as session:
            if how == "flush":
                session.add(Article(id=row_id, name="a"))
                session.flush()
            elif how == "orm":
                session.execute(sa.insert(Article).values(id=row_id, name="a"))
            elif how == "text":
                session.execute(
                    sa.text(f"INSERT INTO article (id, name) VALUES ({row_id}, 'a')")
                )
            elif how == "direct":
                insert_directly(session, row_id)
            else:
                session.bulk_save_objects([Article(id=row_id, name="a")])
        assert self.recorded(connection) == [("test_actor", "127.0.0.1")]

    @pytest.mark.parametrize("actor", [12, uuid.UUID(int=42)], ids=str)
    def test_other_type_in_a_text_column(self, connection, row_id, login, actor):
        login(actor)
        with Session(connection) as session:
            session.add(Article(id=row_id, name="a"))
            session.flush()
        assert self.recorded(connection) == [(str(actor), "127.0.0.1")]

    def test_cascade_has_the_actor(self, connection, row_id):
        with Session(connection) as session:
            with audit.disable(session):
                session.add(CascadeParent(id=row_id))
                session.flush()
                session.add(CascadeChild(id=row_id, parent_id=row_id))
                session.flush()
            session.execute(sa.delete(CascadeParent).where(CascadeParent.id == row_id))
        assert self.recorded(connection, "cascade_child") == [
            ("test_actor", "127.0.0.1")
        ]

    def test_changed_actor(self, connection, row_id, login):
        with Session(connection) as session:
            for actor in ("alice", "bob", "alice", None):
                login(actor)
                session.merge(
                    Article(id=row_id, name=f"{len(self.recorded(connection))}")
                )
                session.flush()
        assert [actor for actor, _ in self.recorded(connection)] == [
            "alice",
            "bob",
            "alice",
            "alice",
        ]

    def test_savepoint_that_is_rolled_back(self, connection, row_id, login):
        with Session(connection, join_transaction_mode="create_savepoint") as session:
            login("alice")
            session.add(Article(id=row_id, name="a"))
            session.flush()
            savepoint = session.begin_nested()
            login("bob")
            rename(session, row_id, "b")
            savepoint.rollback()
            rename(session, row_id, "c")
            assert [actor for actor, _ in self.recorded(connection)] == ["alice", "bob"]

    def test_earlier_direct_write_gets_the_actor(self, connection, row_id):
        connection.execute(sa.insert(Article.__table__).values(id=row_id, name="a"))
        with Session(connection) as session:
            rename(session, row_id, "b")
        assert self.recorded(connection) == [("test_actor", "127.0.0.1")] * 2

    def test_unique_constraint_of_1_2_keeps_the_first_actor(
        self, connection, row_id, login
    ):
        prefix = audit.context["schema_prefix"]
        connection.execute(
            sa.text(
                f"ALTER TABLE {prefix}pga_transaction ADD CONSTRAINT old_unique "
                "UNIQUE (native_transaction_id)"
            )
        )
        with Session(connection) as session:
            for actor in ("alice", "bob"):
                login(actor)
                session.merge(Article(id=row_id, name=actor))
                session.flush()
        assert [actor for actor, _ in self.recorded(connection)] == ["alice"] * 2

    def test_reads_do_not_write(self, connection):
        with Session(connection) as session:
            session.execute(sa.text("SET TRANSACTION READ ONLY"))
            session.execute(sa.text("SELECT version(), 'insert into article'")).all()

    def test_audit_rows_can_be_read(self, connection, row_id):
        with Session(connection) as session:
            session.add(Article(id=row_id, name="a"))
            session.flush()
            transaction = session.scalars(
                sa.select(audit.Transaction).order_by(audit.Transaction.id.desc())
            ).first()
            assert transaction is not None
            assert transaction.actor_id == "test_actor"
            article = session.get_one(Article, row_id)
            assert session.execute(audit.fetch_activity(article)) is not None

    def test_retention_does_not_add_a_row(self, connection):
        table = audit.Transaction.__table__
        with Session(connection) as session:
            session.execute(sa.delete(table).where(table.c.id < 0))
            current = table.c.native_transaction_id == sa.func.pg_current_xact_id()
            assert session.scalars(sa.select(table.c.id).where(current)).all() == []


@contextlib.contextmanager
def settings_of_1_4_code(connection: sa.Connection):
    """Send transaction settings like 1.4.x, which does not set ``flask_pga._tx_ref``."""
    connection.execute(
        sa.text(
            "SELECT set_config('flask_pga.actor_id', 'old_code', true), "
            "set_config('flask_pga.client_addr', '127.0.0.1', true), "
            "set_config('flask_pga.source', 'session', true)"
        )
    )
    yield


@pytest.mark.parametrize("direct_write_first", [True, False])
def test_code_of_the_previous_release_after_the_migration(row_id, direct_write_first):
    before = transaction_ids()
    table = Article.__table__
    insert = sa.insert(table).values(id=row_id, name="a")
    with db.engine.begin() as connection:
        if direct_write_first:
            connection.execute(insert)
        with settings_of_1_4_code(connection):
            if not direct_write_first:
                connection.execute(insert)
            connection.execute(
                sa.update(table).where(table.c.id == row_id).values(name="b")
            )
    assert actors(row_id) == ["old_code"] * 2
    assert len(transaction_ids() - before) == 1
