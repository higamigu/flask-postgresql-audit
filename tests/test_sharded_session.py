import pytest
import sqlalchemy as sa
from sqlalchemy.ext.horizontal_shard import ShardedSession, set_shard_id

from .app import Article, audit, db


@pytest.mark.parametrize("textual", [True, False])
def test_mapperless_write_reaches_shard_chooser(textual):
    table = sa.table("shard_probe", sa.column("id"))
    with db.engine.connect() as connection, connection.begin():
        connection.exec_driver_sql(
            "CREATE TEMP TABLE shard_probe (id integer) ON COMMIT DROP"
        )
        connection.execute(table.insert().values(id=1))
        with ShardedSession(
            shards={"a": connection},
            shard_chooser=lambda mapper, instance, clause=None: "a",
            identity_chooser=lambda *args, **kwargs: ["a"],
            execute_chooser=lambda context: ["a"],
            join_transaction_mode="create_savepoint",
        ) as session:
            statement = (
                sa.text("DELETE FROM shard_probe WHERE id = 1")
                if textual
                else table.delete().where(table.c.id == 1)
            )
            session.execute(statement)
            assert connection.execute(sa.select(table.c.id)).all() == []


@pytest.mark.parametrize("textual", [True, False])
@pytest.mark.parametrize("targeted", [False, True])
def test_sharded_audited_insert(monkeypatch, targeted, textual):
    """Check each shard's audit row before rolling both transactions back."""
    monkeypatch.setattr(audit, "get_actor_id", lambda: "test_actor")
    monkeypatch.setattr(audit, "get_client_addr", lambda: "127.0.0.1")
    transactions = audit.Transaction.__table__
    activities = audit.Activity.__table__
    articles = Article.__table__
    other = sa.create_engine(db.engine.url, poolclass=sa.pool.NullPool)
    with db.engine.connect() as a, other.connect() as b:
        # Distinct uncommitted transactions isolate the shards on one test database.
        a.begin()
        b.begin()
        with ShardedSession(
            shards={"a": a, "b": b},
            shard_chooser=lambda mapper, instance, clause=None: "a",
            identity_chooser=lambda *args, **kwargs: ["a", "b"],
            execute_chooser=lambda context: ["a", "b"],
            join_transaction_mode="create_savepoint",
        ) as session:
            session.execute(
                sa.text(
                    "INSERT INTO article (name) VALUES ('Sharded article') RETURNING id"
                )
                if textual
                else articles.insert()
                .values(name="Sharded article")
                .returning(articles.c.id),
                bind_arguments={"shard_id": "b"} if targeted else {},
            )
            for connection in (a, b):
                current = (
                    transactions.c.native_transaction_id == sa.func.pg_current_xact_id()
                )
                if targeted and connection is a:
                    # An unused audit transaction on the default shard is also a bug.
                    assert (
                        connection.scalar(sa.select(transactions.c.id).where(current))
                        is None
                    )
                    continue
                rows = connection.execute(
                    sa.select(transactions.c.actor_id, transactions.c.client_addr)
                    .join(activities, activities.c.transaction_id == transactions.c.id)
                    .where(
                        current,
                        activities.c.table_name == articles.name,
                    )
                ).all()
                assert len(rows) == 1
                assert rows[0].actor_id == "test_actor"
                assert str(rows[0].client_addr) == "127.0.0.1"


@pytest.fixture
def shards(monkeypatch):
    """Two uncommitted transactions on one database, which act as shards."""
    monkeypatch.setattr(audit, "get_actor_id", lambda: "test_actor")
    other = sa.create_engine(db.engine.url, poolclass=sa.pool.NullPool)
    with db.engine.connect() as a, other.connect() as b:
        a.begin()
        b.begin()
        yield {"a": a, "b": b}


def sharded_session(shards, cls=ShardedSession, execute_chooser=lambda context: ["a"]):
    return cls(
        shards=shards,
        shard_chooser=lambda mapper, instance, clause=None: "a",
        identity_chooser=lambda *args, **kwargs: ["a", "b"],
        execute_chooser=execute_chooser,
        join_transaction_mode="create_savepoint",
    )


def recorded_actors(connection: sa.Connection) -> list[str | None]:
    """Return the actor of each article activity in the current transaction."""
    transactions = audit.Transaction.__table__
    activities = audit.Activity.__table__
    return list(
        connection.scalars(
            sa.select(transactions.c.actor_id)
            .select_from(
                activities.outerjoin(
                    transactions,
                    activities.c.transaction_id == transactions.c.id,
                )
            )
            .where(
                activities.c.native_transaction_id == sa.func.pg_current_xact_id(),
                activities.c.table_name == "article",
            )
            .order_by(activities.c.id)
        )
    )


class DefaultShardSession(ShardedSession):
    """Sends statements without a mapper to a default shard."""

    def get_bind(self, mapper=None, *, shard_id=None, **kw):
        if mapper is None and shard_id is None:
            shard_id = "a"
        return super().get_bind(mapper, shard_id=shard_id, **kw)


INSERTS = {
    "text": lambda: sa.text("INSERT INTO article (name) VALUES ('Sharded')"),
    "core": lambda: sa.insert(Article.__table__).values(name="Sharded"),
    "orm": lambda: sa.insert(Article).values(name="Sharded"),
}


@pytest.mark.parametrize("insert", INSERTS)
def test_session_that_chooses_a_default_shard_keeps_the_actor(shards, insert):
    with sharded_session(shards, DefaultShardSession) as session:
        session.execute(INSERTS[insert]())
        assert recorded_actors(shards["a"]) == ["test_actor"]


@pytest.mark.parametrize("insert", INSERTS)
@pytest.mark.parametrize("named_by", ["bind_arguments", "option", "execution_options"])
def test_named_shard_records_the_actor(shards, insert, named_by):
    statement = INSERTS[insert]()
    arguments = {}
    if named_by == "bind_arguments":
        arguments = {"bind_arguments": {"shard_id": "b"}}
    elif named_by == "option":
        statement = statement.options(set_shard_id("b"))
    else:
        arguments = {"execution_options": {"_sa_shard_id": "b"}}
    with sharded_session(shards) as session:
        session.execute(statement, **arguments)
        assert recorded_actors(shards["b"]) == ["test_actor"]
        assert recorded_actors(shards["a"]) == []


def test_core_dml_ignores_an_identity_token(shards):
    """SQLAlchemy uses it only for ORM DML, so the write goes to the other shard."""
    transactions = audit.Transaction.__table__
    with sharded_session(shards) as session:
        session.execute(
            sa.update(Article.__table__).values(name="Sharded"),
            execution_options={"identity_token": "b"},
        )
        assert (
            shards["b"].scalar(
                sa.select(transactions.c.id).where(
                    transactions.c.native_transaction_id == sa.func.pg_current_xact_id()
                )
            )
            is None
        )


def test_orm_update_with_an_identity_token_records_the_actor(shards):
    row = {"id": 880001, "name": "Sharded"}
    shards["b"].execute(sa.insert(Article.__table__).values(**row))
    with sharded_session(shards) as session:
        session.execute(
            sa.update(Article)
            .where(Article.id == row["id"])
            .values(name="Changed")
            .execution_options(identity_token="b", synchronize_session=False)
        )
        assert recorded_actors(shards["b"]) == ["test_actor"] * 2
