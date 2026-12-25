"""Tests for audit.transaction_context(), metadata_getter, and extra_data (#47)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import itertools
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Mapped, Session, mapped_column

from flask_postgresql_audit import Audit, PostgreSQLAudit
from tests.app import Article, audit, db
from tests.migration_project import migration_project
from tests.test_core import audit_getters, cleanup_audited_row  # noqa: F401

pytestmark = pytest.mark.usefixtures("test_client", "audit_getters")

_row_ids = itertools.count(940001)


@pytest.fixture
def row_id():
    value = next(_row_ids)
    yield value
    cleanup_audited_row(Article, value)


def tx_details(row_id: int) -> list[tuple[Any, Any, Any, Any]]:
    """Return (actor_id, client_addr, extra_data, source) for each activity of row_id."""
    activity = audit.Activity.__table__
    transaction = audit.Transaction.__table__
    with db.engine.connect() as conn:
        return [
            (row[0], row[1], row[2], row[3])
            for row in conn.execute(
                sa.select(
                    transaction.c.actor_id,
                    sa.func.host(transaction.c.client_addr),
                    transaction.c.extra_data,
                    transaction.c.source,
                )
                .select_from(
                    activity.outerjoin(
                        transaction, activity.c.transaction_id == transaction.c.id
                    )
                )
                .where(
                    activity.c.table_name == "article",
                    activity.c.row_key == [str(row_id)],
                )
                .order_by(activity.c.id)
            )
        ]


class TestTransactionContextBlock:
    def test_overrides_actor_client_addr_and_sets_extra_data(self, row_id):
        with (
            audit.transaction_context(
                actor_id="system:nightly-sync",
                client_addr="10.0.0.5",
                reason="re-sync from ERP",
                batch=42,
            ),
            Session(db.engine) as session,
        ):
            session.add(Article(id=row_id, name="synced"))
            session.commit()

        assert tx_details(row_id) == [
            (
                "system:nightly-sync",
                "10.0.0.5",
                {"reason": "re-sync from ERP", "batch": 42},
                "session",
            )
        ]

        # Exposed via fetch_activity() and audit.Transaction.extra_data
        with Session(db.engine) as session:
            item = session.get_one(Article, row_id)
            rows = session.execute(audit.fetch_activity(item)).all()
            assert len(rows) == 1
            assert rows[0].transaction_actor == "system:nightly-sync"
            assert str(rows[0].transaction_addr) == "10.0.0.5"
            assert rows[0].transaction_extra_data == {
                "reason": "re-sync from ERP",
                "batch": 42,
            }
            tx = session.get_one(audit.Transaction, rows[0].transaction_id)
            assert tx.extra_data == {"reason": "re-sync from ERP", "batch": 42}

    def test_works_without_flask_request_context(self, row_id, monkeypatch):
        """Simulates CLI/Celery jobs where getters return None."""
        monkeypatch.setattr(audit, "get_actor_id", lambda: None)
        monkeypatch.setattr(audit, "get_client_addr", lambda: None)
        with (
            audit.transaction_context(actor_id="cli:migrate", task="backfill"),
            Session(db.engine) as session,
        ):
            session.add(Article(id=row_id, name="cli"))
            session.commit()
        assert tx_details(row_id) == [
            ("cli:migrate", None, {"task": "backfill"}, "session")
        ]

    def test_nested_blocks_inherit_merge_and_restore_on_exception(self, row_id):
        with (
            audit.transaction_context(
                actor_id="outer-actor", client_addr="10.1.0.1", job="sync", step="init"
            ),
            Session(db.engine) as session,
        ):
            session.add(Article(id=row_id, name="v1"))
            session.flush()

            with (
                pytest.raises(RuntimeError, match="boom"),
                audit.transaction_context(step="nested", detail="extra"),
            ):
                session.get_one(Article, row_id).name = "v2"
                session.flush()
                raise RuntimeError("boom")

            # Outer context is restored after exception
            session.get_one(Article, row_id).name = "v3"
            session.commit()

        assert tx_details(row_id) == [
            ("outer-actor", "10.1.0.1", {"job": "sync", "step": "init"}, "session"),
            (
                "outer-actor",
                "10.1.0.1",
                {"job": "sync", "step": "nested", "detail": "extra"},
                "session",
            ),
            ("outer-actor", "10.1.0.1", {"job": "sync", "step": "init"}, "session"),
        ]

    def test_explicit_none_overrides_actor_even_mid_transaction(self, row_id):
        with Session(db.engine) as session:
            session.add(Article(id=row_id, name="with_actor"))
            session.flush()
            with audit.transaction_context(
                actor_id=None, client_addr=None, note="anon"
            ):
                session.get_one(Article, row_id).name = "cleared"
                session.flush()
            session.commit()

        assert tx_details(row_id) == [
            ("test_actor", "127.0.0.1", None, "session"),
            (None, None, {"note": "anon"}, "session"),
        ]

    def test_same_extra_data_reuses_transaction_row_and_change_starts_new_row(
        self, row_id
    ):
        with Session(db.engine) as session:
            with audit.transaction_context(actor_id="job", step=1):
                session.add(Article(id=row_id, name="a"))
                session.flush()
                session.get_one(Article, row_id).name = "b"
                session.flush()
            with audit.transaction_context(actor_id="job", step=2):
                session.get_one(Article, row_id).name = "c"
                session.flush()
            session.commit()

        with db.engine.connect() as conn:
            tx_ids = list(
                conn.scalars(
                    sa.select(audit.Activity.transaction_id)
                    .where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(row_id)],
                    )
                    .order_by(audit.Activity.id)
                )
            )
        assert len(tx_ids) == 3
        assert tx_ids[0] == tx_ids[1]
        assert tx_ids[1] != tx_ids[2]
        assert tx_details(row_id) == [
            ("job", "127.0.0.1", {"step": 1}, "session"),
            ("job", "127.0.0.1", {"step": 1}, "session"),
            ("job", "127.0.0.1", {"step": 2}, "session"),
        ]

    def test_insert_transaction_and_direct_client_extra_data(self, row_id):
        with (
            audit.transaction_context(actor_id="copy-job", batch="b1"),
            Session(db.engine) as session,
        ):
            audit.insert_transaction(session)
            with contextlib.closing(session.connection().connection.cursor()) as cursor:
                cursor.execute(
                    f"INSERT INTO article (id, name) VALUES ({row_id}, 'copied')"
                )
            session.commit()

        # Direct client setting and clearing flask_pga.extra_data
        with db.engine.begin() as conn:
            conn.execute(
                sa.text(
                    """SELECT set_config('flask_pga.extra_data', '{"ticket":"INC-1"}', true)"""
                )
            )
            conn.execute(
                sa.update(Article.__table__)
                .where(Article.id == row_id)
                .values(name="direct1")
            )
            conn.execute(sa.text("SELECT set_config('flask_pga.extra_data', '', true)"))
            conn.execute(
                sa.update(Article.__table__)
                .where(Article.id == row_id)
                .values(name="direct2")
            )

        assert tx_details(row_id) == [
            ("copy-job", "127.0.0.1", {"batch": "b1"}, "session"),
            (None, None, {"ticket": "INC-1"}, "trigger"),
            (None, None, None, "trigger"),
        ]

    def test_exiting_block_mid_transaction_restores_none_actor_and_extra_data(
        self, row_id, monkeypatch
    ):
        monkeypatch.setattr(audit, "get_actor_id", lambda: None)
        monkeypatch.setattr(audit, "get_client_addr", lambda: None)
        with Session(db.engine) as session:
            with audit.transaction_context(actor_id="job-1", step=1):
                session.add(Article(id=row_id, name="inside"))
                session.flush()
            session.get_one(Article, row_id).name = "outside"
            session.commit()

        assert tx_details(row_id) == [
            ("job-1", None, {"step": 1}, "session"),
            (None, None, None, "session"),
        ]

    def test_savepoint_rollback_and_ddl_do_not_leak_exited_context(
        self, row_id, monkeypatch
    ):
        monkeypatch.setattr(audit, "get_actor_id", lambda: None)
        monkeypatch.setattr(audit, "get_client_addr", lambda: None)

        # Savepoint rollback after exiting block (normal flush and insert_transaction)
        with Session(db.engine) as session:
            with audit.transaction_context(actor_id="job", reason="x"):
                session.add(Article(id=row_id, name="v1"))
                session.flush()
            sp = session.begin_nested()
            session.execute(sa.text("SELECT 1"))
            sp.rollback()
            session.get_one(Article, row_id).name = "v2"
            session.flush()

            # Same via DDL resetting Python sent cache + insert_transaction()
            with audit.transaction_context(actor_id="job2", reason="y"):
                session.get_one(Article, row_id).name = "v3"
                session.flush()
            session.execute(sa.text("CREATE TEMP TABLE pga_ctx_ddl_tmp (x int)"))
            session.execute(sa.text("DROP TABLE pga_ctx_ddl_tmp"))
            audit.insert_transaction(session)
            with contextlib.closing(session.connection().connection.cursor()) as cursor:
                cursor.execute(f"UPDATE article SET name = 'v4' WHERE id = {row_id}")
            session.commit()

        assert tx_details(row_id) == [
            ("job", None, {"reason": "x"}, "session"),
            (None, None, None, "session"),
            ("job2", None, {"reason": "y"}, "session"),
            (None, None, None, "session"),
        ]

    def test_logout_then_context_block_restores_kept_actor_and_supports_client_addr(
        self, row_id, monkeypatch
    ):
        current_actor: list[str | None] = ["alice"]
        current_addr: list[str | None] = ["10.0.0.1"]
        monkeypatch.setattr(audit, "get_actor_id", lambda: current_actor[0])
        monkeypatch.setattr(audit, "get_client_addr", lambda: current_addr[0])

        with Session(db.engine) as session:
            # 1. Write as alice
            session.add(Article(id=row_id, name="v1"))
            session.flush()
            # 2. Log out: keeps alice and 10.0.0.1
            current_actor[0] = None
            current_addr[0] = None
            session.get_one(Article, row_id).name = "v2"
            session.flush()
            # 3. Override actor in block
            with audit.transaction_context(actor_id="system", step="override"):
                session.get_one(Article, row_id).name = "v3"
                session.flush()
            # 4. After block: kept actor alice and 10.0.0.1 are restored, extra cleared
            session.get_one(Article, row_id).name = "v4"
            session.flush()
            # 5. Override only client_addr + metadata after logout
            with audit.transaction_context(client_addr="10.0.0.9", note="proxy"):
                session.get_one(Article, row_id).name = "v5"
                session.flush()
            # 6. Savepoint rollback then exit metadata-only block: no leak
            sp = session.begin_nested()
            session.execute(sa.text("SELECT 1"))
            sp.rollback()
            session.get_one(Article, row_id).name = "v6"
            session.commit()

        assert tx_details(row_id) == [
            ("alice", "10.0.0.1", None, "session"),
            ("alice", "10.0.0.1", None, "session"),
            ("system", None, {"step": "override"}, "session"),
            ("alice", "10.0.0.1", None, "session"),
            ("alice", "10.0.0.9", {"note": "proxy"}, "session"),
            ("alice", "10.0.0.1", None, "session"),
        ]

    @pytest.mark.parametrize("override_addr", ["9.9.9.9", None], ids=["ip", "none"])
    def test_client_addr_override_while_logged_in_does_not_leak_after_logout(
        self, row_id, monkeypatch, override_addr
    ):
        current_actor: list[str | None] = ["alice"]
        current_addr: list[str | None] = ["10.0.0.1"]
        monkeypatch.setattr(audit, "get_actor_id", lambda: current_actor[0])
        monkeypatch.setattr(audit, "get_client_addr", lambda: current_addr[0])

        with Session(db.engine) as session:
            session.add(Article(id=row_id, name="v1"))
            session.flush()
            with audit.transaction_context(client_addr=override_addr):
                session.get_one(Article, row_id).name = "v2"
                session.flush()
            # Exit block AND log out in the same transaction
            current_actor[0] = None
            current_addr[0] = None
            session.get_one(Article, row_id).name = "v3"
            session.commit()

        assert tx_details(row_id) == [
            ("alice", "10.0.0.1", None, "session"),
            ("alice", override_addr, None, "session"),
            ("alice", "10.0.0.1", None, "session"),
        ]

    def test_explicit_client_addr_tolerates_failing_getter_when_logged_in(
        self, row_id, monkeypatch
    ):
        monkeypatch.setattr(audit, "get_actor_id", lambda: "alice")

        def broken_addr():
            raise RuntimeError("no request context")

        monkeypatch.setattr(audit, "get_client_addr", broken_addr)
        with (
            audit.transaction_context(client_addr="10.0.0.5"),
            Session(db.engine) as session,
        ):
            session.add(Article(id=row_id, name="ok"))
            session.commit()

        assert tx_details(row_id) == [("alice", "10.0.0.5", None, "session")]

    def test_thread_and_async_isolation(self):
        row_ids = [next(_row_ids) for _ in range(4)]
        engine = db.engine
        try:

            def worker(idx: int) -> None:
                with (
                    audit.transaction_context(actor_id=f"thr-{idx}", worker=idx),
                    Session(engine) as session,
                ):
                    session.add(Article(id=row_ids[idx], name=f"t{idx}"))
                    session.commit()

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                list(ex.map(worker, range(4)))

            for idx, rid in enumerate(row_ids):
                assert tx_details(rid) == [
                    (f"thr-{idx}", "127.0.0.1", {"worker": idx}, "session")
                ]

            # Asyncio task isolation via ContextVar
            observed: dict[str, Any] = {}

            async def run_task(name: str, delay: float) -> None:
                with audit.transaction_context(actor_id=name, task=name):
                    await asyncio.sleep(delay)
                    vals = audit._actor_values()
                    observed[name] = (vals["actor_id"], vals["extra_data"])

            async def main() -> None:
                await asyncio.gather(run_task("a", 0.02), run_task("b", 0.01))

            asyncio.run(main())
            assert observed == {
                "a": ("a", '{"task": "a"}'),
                "b": ("b", '{"task": "b"}'),
            }
        finally:
            for rid in row_ids:
                cleanup_audited_row(Article, rid)

    def test_context_is_isolated_between_audit_instances(self):
        other = PostgreSQLAudit(
            actor_id_getter=lambda: "other-actor",
            client_address_getter=lambda: None,
        )
        with audit.transaction_context(actor_id="main-override", scope="main"):
            assert audit._actor_values()["actor_id"] == "main-override"
            assert other._actor_values()["actor_id"] == "other-actor"
            assert other._actor_values()["extra_data"] is None

    def test_serializable_and_truncate_preserve_extra_data(self, tmp_path):
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_id_getter=lambda: None,
            client_address_getter=lambda: None,
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "ctx_ser_item"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            project.init_audit()
            project.revision("1")
            project.upgrade()

            ser_engine = project.db.engine.execution_options(
                isolation_level="SERIALIZABLE"
            )
            with (
                local_audit.transaction_context(
                    actor_id="ser-job", mode="serializable"
                ),
                Session(ser_engine) as s,
            ):
                s.add(Item(id=1, name="a"))
                s.commit()

            with (
                local_audit.transaction_context(actor_id="trunc-job", reason="purge"),
                Session(project.db.engine) as s,
            ):
                s.execute(sa.text("TRUNCATE TABLE ctx_ser_item"))
                s.commit()

            with Session(project.db.engine) as s:
                rows = s.execute(local_audit.fetch_activity(Item)).all()
                assert [
                    (r.verb, r.transaction_actor, r.transaction_extra_data)
                    for r in rows
                ] == [
                    ("truncate", "trunc-job", {"reason": "purge"}),
                    ("insert", "ser-job", {"mode": "serializable"}),
                ]

    def test_rejects_non_jsonb_serializable_extra_data_eagerly(self):
        with pytest.raises(TypeError), audit.transaction_context(bad=object()):
            pass
        for bad_val in (float("nan"), float("inf"), "a\x00b", "\ud800"):
            with pytest.raises(ValueError), audit.transaction_context(bad=bad_val):
                pass
        # Literal backslash-u0000 text (not a NUL byte) is valid JSONB.
        with audit.transaction_context(literal=r"\u0000"):
            assert audit._actor_values()["extra_data"] == r'{"literal": "\\u0000"}'


class TestMetadataGetter:
    def test_metadata_getter_merges_with_transaction_context(self, tmp_path):
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_id_getter=lambda: "req-user",
            client_address_getter=lambda: "127.0.0.1",
            metadata_getter=lambda: {"request_id": "req-1", "source": "web"},
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "meta_item"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            project.init_audit()
            project.revision("1")
            project.upgrade()

            with Session(project.db.engine) as s:
                s.add(Item(id=1, name="from_getter"))
                s.commit()

            with (
                local_audit.transaction_context(source="override", reason="admin"),
                Session(project.db.engine) as s,
            ):
                s.add(Item(id=2, name="merged"))
                s.commit()

            with Session(project.db.engine) as s:
                rows = s.execute(local_audit.fetch_activity(Item)).all()
                by_key = {tuple(r.row_key): r.transaction_extra_data for r in rows}
                assert by_key[("1",)] == {"request_id": "req-1", "source": "web"}
                assert by_key[("2",)] == {
                    "request_id": "req-1",
                    "source": "override",
                    "reason": "admin",
                }

    def test_metadata_getter_not_called_on_reads(self, row_id, monkeypatch):
        with Session(db.engine) as session:
            session.add(Article(id=row_id, name="readable"))
            session.commit()

        def fail():
            raise AssertionError("metadata_getter called on read")

        monkeypatch.setattr(audit, "get_metadata", fail)
        with Session(db.engine) as session:
            session.execute(sa.text("SELECT 1")).all()
            session.execute(audit.fetch_activity(Article)).all()
            item = session.get_one(Article, row_id)
            rows = session.execute(audit.fetch_activity(item)).all()
            assert len(rows) == 1

    def test_invalid_metadata_getter_and_return_type(self, row_id, monkeypatch):
        with pytest.raises(TypeError, match="metadata_getter"):
            PostgreSQLAudit(metadata_getter="not_callable")  # ty: ignore[invalid-argument-type]

        monkeypatch.setattr(audit, "get_metadata", lambda: ["not", "a", "mapping"])
        with Session(db.engine) as session:
            session.add(Article(id=row_id, name="bad"))
            with pytest.raises(TypeError, match="mapping"):
                session.flush()


class TestExtraDataExpandContract:
    def test_extra_data_column_is_deferred_on_transaction(self):
        assert "extra_data" not in str(sa.select(audit.Transaction))

    def test_fetch_activity_works_before_extra_data_column_migration(self, row_id):
        """1.5.0 code running against a 1.4.1 database (without extra_data column)
        must still write and read via fetch_activity() cleanly."""
        prefix = audit.context["schema_prefix"]
        with db.engine.connect() as conn:
            tx = conn.begin()
            try:
                conn.execute(
                    sa.text(
                        f"ALTER TABLE {prefix}pga_transaction DROP COLUMN extra_data"
                    )
                )
                # Replace trigger with one that does not write extra_data (like 1.4.1)
                conn.exec_driver_sql(
                    f"""
                    CREATE OR REPLACE FUNCTION {prefix}create_activity() RETURNS trigger AS $$
                    DECLARE _tx_id bigint;
                    BEGIN
                        INSERT INTO {prefix}pga_transaction(native_transaction_id, issued_at, actor_id, source)
                        VALUES (
                            pg_current_xact_id(),
                            statement_timestamp() AT TIME ZONE 'UTC',
                            nullif(current_setting('flask_pga.actor_id', true), ''),
                            coalesce(nullif(current_setting('flask_pga.source', true), ''), 'trigger')
                        ) RETURNING id INTO _tx_id;
                        INSERT INTO {prefix}pga_activity(schema_name, table_name, relid, issued_at,
                            native_transaction_id, verb, row_key, old_data, changed_data, transaction_id)
                        SELECT TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_RELID,
                            statement_timestamp() AT TIME ZONE 'UTC', pg_current_xact_id(),
                            'insert', jsonb_build_array(n.id::text), '{{}}'::jsonb, to_jsonb(n.*), _tx_id
                        FROM new_table AS n;
                        RETURN NULL;
                    END;
                    $$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
                    """
                )
                with (
                    Session(conn) as session,
                    audit.transaction_context(actor_id="pre-mig", reason="ok"),
                ):
                    audit.insert_transaction(session)
                    item = Article(id=row_id, name="pre")
                    session.add(item)
                    session.flush()
                    rows = session.execute(audit.fetch_activity(item)).all()
                    assert len(rows) == 1
                    assert rows[0].transaction_actor == "pre-mig"
                    assert rows[0].transaction_extra_data is None
            finally:
                tx.rollback()
