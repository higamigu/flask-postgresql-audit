import pytest
import sqlalchemy as sa
from sqlalchemy.ext.horizontal_shard import ShardedSession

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
                if not targeted:
                    assert rows == [(None, None)]
                else:
                    assert len(rows) == 1
                    assert rows[0].actor_id == "test_actor"
                    assert str(rows[0].client_addr) == "127.0.0.1"
