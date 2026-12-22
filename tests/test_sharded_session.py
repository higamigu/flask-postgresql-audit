import pytest
import sqlalchemy as sa
from sqlalchemy.ext.horizontal_shard import ShardedSession

from .app import db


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
