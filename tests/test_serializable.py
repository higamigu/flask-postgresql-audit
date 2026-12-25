"""Tests for SERIALIZABLE isolation and transaction-local caching (#187)."""

from __future__ import annotations

import concurrent.futures
import contextlib
import itertools

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Mapped, Session, mapped_column

from flask_postgresql_audit import Audit, PostgreSQLAudit
from tests.app import Article, audit, db
from tests.migration_project import migration_project
from tests.test_core import audit_getters, cleanup_audited_row  # noqa: F401
from tests.test_session_attribution import actors

pytestmark = pytest.mark.usefixtures("test_client", "audit_getters")

_row_ids = itertools.count(960001)


@pytest.fixture
def row_id():
    value = next(_row_ids)
    yield value
    cleanup_audited_row(Article, value)


class TestSerializableIsolation:
    def test_two_overlapping_serializable_sessions_succeed_on_small_table(
        self, tmp_path
    ):
        """Exact #187 reproduction: small analyzed pga_transaction + two overlapping SERIALIZABLE sessions."""
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_id_getter=lambda: "ser_actor",
            client_address_getter=lambda: "127.0.0.1",
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "ser_item"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            project.init_audit()
            project.revision("1")
            project.upgrade()

            with project.db.engine.begin() as conn:
                conn.execute(sa.text("SET LOCAL flask_pga.enable_audit = 'false'"))
                conn.execute(
                    sa.text(
                        "INSERT INTO ser_item (id, name) "
                        "SELECT g, 'init' FROM generate_series(1, 20000) g"
                    )
                )
            with Session(project.db.engine) as s:
                s.get_one(Item, 1).name = "seed"
                s.commit()
            prefix = local_audit.context["schema_prefix"]
            with project.db.engine.begin() as conn:
                conn.execute(sa.text("ANALYZE ser_item"))
                conn.execute(sa.text(f"ANALYZE {prefix}pga_transaction"))
                conn.execute(sa.text(f"ANALYZE {prefix}pga_activity"))

            engine = project.db.engine.execution_options(isolation_level="SERIALIZABLE")
            with Session(engine) as a, Session(engine) as b:
                a.get_one(Item, 1000).name = "a"
                b.get_one(Item, 19000).name = "b"
                a.flush()
                b.flush()
                a.commit()
                b.commit()

            with Session(project.db.engine) as s:
                rows_a = s.execute(
                    local_audit.fetch_activity(s.get_one(Item, 1000))
                ).all()
                rows_b = s.execute(
                    local_audit.fetch_activity(s.get_one(Item, 19000))
                ).all()
                assert len(rows_a) == 1 and rows_a[0].transaction_actor == "ser_actor"
                assert len(rows_b) == 1 and rows_b[0].transaction_actor == "ser_actor"

    @pytest.mark.parametrize("mode", ["session", "core", "multi_write"])
    def test_concurrent_serializable_writes_to_unrelated_rows_have_zero_failures(
        self, tmp_path, mode
    ):
        """Concurrent SERIALIZABLE writers modifying disjoint rows must not fail on audit tables."""
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_id_getter=lambda: "ser_worker",
            client_address_getter=lambda: "127.0.0.1",
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "ser_conc_item"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            project.init_audit()
            project.revision("1")
            project.upgrade()

            with project.db.engine.begin() as conn:
                conn.execute(sa.text("SET LOCAL flask_pga.enable_audit = 'false'"))
                conn.execute(
                    sa.text(
                        "INSERT INTO ser_conc_item (id, name) "
                        "SELECT g, 'init' FROM generate_series(1, 20000) g"
                    )
                )
            prefix = local_audit.context["schema_prefix"]
            with project.db.engine.begin() as conn:
                conn.execute(sa.text("ANALYZE ser_conc_item"))
                conn.execute(sa.text(f"ANALYZE {prefix}pga_transaction"))
                conn.execute(sa.text(f"ANALYZE {prefix}pga_activity"))

            engine = project.db.engine.execution_options(isolation_level="SERIALIZABLE")

            def worker(idx: int) -> int:
                failures = 0
                rid = 1000 + idx * 3000
                for step in range(25):
                    try:
                        if mode == "session":
                            with Session(engine) as s:
                                s.get_one(Item, rid).name = f"s-{step}"
                                s.commit()
                        elif mode == "core":
                            with engine.begin() as c:
                                c.execute(
                                    sa.text(
                                        "UPDATE ser_conc_item SET name = :n WHERE id = :id"
                                    ),
                                    {"n": f"c-{step}", "id": rid},
                                )
                        else:
                            with Session(engine) as s:
                                item = s.get_one(Item, rid)
                                item.name = f"m1-{step}"
                                s.flush()
                                item.name = f"m2-{step}"
                                s.commit()
                    except OperationalError:
                        failures += 1
                return failures

            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
                total_failures = sum(executor.map(worker, range(6)))

            assert total_failures == 0

            # Multi-write transactions must still share one pga_transaction per commit
            if mode == "multi_write":
                with project.db.engine.connect() as conn:
                    tx_count = conn.scalar(
                        sa.select(sa.func.count()).select_from(
                            local_audit.Transaction.__table__
                        )
                    )
                    act_count = conn.scalar(
                        sa.select(sa.func.count()).select_from(
                            local_audit.Activity.__table__
                        )
                    )
                    assert act_count == 6 * 25 * 2
                    assert tx_count == 6 * 25

    def test_insert_transaction_in_serializable_mode(self, tmp_path):
        """insert_transaction() avoids scanning pga_transaction under SERIALIZABLE."""
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_id_getter=lambda: "copy_actor",
            client_address_getter=lambda: "127.0.0.1",
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "ser_copy_item"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            project.init_audit()
            project.revision("1")
            project.upgrade()

            with project.db.engine.begin() as conn:
                conn.execute(sa.text("SET LOCAL flask_pga.enable_audit = 'false'"))
                conn.execute(
                    sa.text(
                        "INSERT INTO ser_copy_item (id, name) "
                        "SELECT g, 'init' FROM generate_series(1, 20000) g"
                    )
                )
            prefix = local_audit.context["schema_prefix"]
            with project.db.engine.begin() as conn:
                conn.execute(sa.text("ANALYZE ser_copy_item"))
                conn.execute(sa.text(f"ANALYZE {prefix}pga_transaction"))

            engine = project.db.engine.execution_options(isolation_level="SERIALIZABLE")
            with Session(engine) as a, Session(engine) as b:
                local_audit.insert_transaction(a)
                local_audit.insert_transaction(b)
                a.get_one(Item, 1000).name = "a"
                b.get_one(Item, 19000).name = "b"
                a.flush()
                b.flush()
                a.commit()
                b.commit()


class TestTransactionCacheSafety:
    def test_forged_tx_ref_cannot_attach_to_another_transaction(self, row_id):
        """A forged cached transaction ref must never attach activities to another tx's row."""
        with Session(db.engine) as session:
            session.add(Article(id=row_id, name="first"))
            session.commit()

        prefix = audit.context["schema_prefix"]
        with db.engine.connect() as conn:
            row = conn.execute(
                sa.text(
                    f"SELECT t.id, t.ctid::text FROM {prefix}pga_transaction AS t "
                    f"JOIN {prefix}pga_activity AS a ON a.transaction_id = t.id "
                    "WHERE a.table_name = 'article' AND a.row_key = :rk "
                    "ORDER BY a.id DESC LIMIT 1"
                ),
                {"rk": f'["{row_id}"]'},
            ).one()
            old_tx_id, old_ctid = row

        with db.engine.begin() as conn:
            conn.execute(
                sa.text("SELECT set_config('flask_pga._tx_ref', :ref, true)"),
                {"ref": f"{old_tx_id},{old_ctid}"},
            )
            conn.execute(
                sa.update(Article.__table__)
                .where(Article.id == row_id)
                .values(name="forged")
            )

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
        assert len(tx_ids) == 2
        assert tx_ids[0] == old_tx_id
        assert tx_ids[1] != old_tx_id
        assert actors(row_id) == ["test_actor", None]

    @pytest.mark.parametrize(
        "bad_ref",
        [
            "not-a-ref",
            "99999999999999999999999999999,(0,1)",
            "1,(4294967296,1)",
            "1,(999999,1)",
            "1,(0,0)",
        ],
    )
    def test_malformed_tx_ref_is_ignored_without_error(self, row_id, bad_ref):
        with db.engine.begin() as conn:
            conn.execute(
                sa.text("SELECT set_config('flask_pga._tx_ref', :ref, true)"),
                {"ref": bad_ref},
            )
            conn.execute(sa.insert(Article.__table__).values(id=row_id, name="safe"))
        assert actors(row_id) == [None]

    def test_savepoint_rollback_restores_tx_ref(self, row_id):
        """Rolling back a savepoint that created the first pga_transaction row must not reuse its rolled-back ID."""
        with db.engine.begin() as conn:
            sp = conn.begin_nested()
            conn.execute(sa.insert(Article.__table__).values(id=row_id, name="sp"))
            sp.rollback()
            conn.execute(sa.insert(Article.__table__).values(id=row_id, name="after"))

        with db.engine.connect() as conn:
            rows = conn.execute(
                sa.select(audit.Activity.transaction_id, audit.Transaction.id)
                .select_from(audit.Activity)
                .outerjoin(
                    audit.Transaction,
                    audit.Activity.transaction_id == audit.Transaction.id,
                )
                .where(
                    audit.Activity.table_name == "article",
                    audit.Activity.row_key == [str(row_id)],
                )
            ).all()
        assert len(rows) == 1
        assert rows[0][0] is not None
        assert rows[0][0] == rows[0][1]

    def test_driver_cursor_reset_all_keeps_actor_in_read_committed(self, row_id):
        """A raw driver-cursor RESET ALL clears _tx_ref; in READ COMMITTED the
        non-serializable fallback still recovers the session's transaction row."""
        with Session(db.engine) as session:
            session.add(Article(id=row_id, name="before_reset"))
            session.flush()
            with contextlib.closing(session.connection().connection.cursor()) as cursor:
                cursor.execute("RESET ALL")
            session.get_one(Article, row_id).name = "after_reset"
            session.commit()
        assert actors(row_id) == ["test_actor", "test_actor"]

    def test_insert_transaction_attributes_earlier_row_without_tx_ref_in_read_committed(
        self, row_id
    ):
        """If an older trigger wrote a placeholder row without setting _tx_ref,
        insert_transaction() in READ COMMITTED still finds and attributes it."""
        with db.engine.begin() as conn:
            conn.execute(sa.insert(Article.__table__).values(id=row_id, name="direct"))
            # Simulate a pre-1.5.0 trigger that did not set flask_pga._tx_ref.
            conn.execute(sa.text("SELECT set_config('flask_pga._tx_ref', '', true)"))
            with Session(conn) as session:
                audit.insert_transaction(session)
        assert actors(row_id) == ["test_actor"]


class TestTransactionForeignKeyOption:
    def test_default_has_no_db_fk_but_orm_relationship_works(self, tmp_path):
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_id_getter=lambda: "rel_actor",
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "fk_default_item"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            project.init_audit()
            project.revision("1")
            project.upgrade()

            schema = local_audit.schema_name or "public"
            fks = sa.inspect(project.db.engine).get_foreign_keys(
                "pga_activity", schema=schema
            )
            assert fks == []

            with Session(project.db.engine) as s:
                s.add(Item(id=1, name="x"))
                s.commit()
                act = s.scalars(sa.select(local_audit.Activity)).one()
                assert act.transaction is not None
                assert act.transaction.actor_id == "rel_actor"
                assert act in act.transaction.activities

    def test_transaction_fk_true_keeps_db_foreign_key(self, tmp_path):
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            transaction_fk=True,
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "fk_optin_item"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            project.init_audit()
            project.revision("1")
            project.upgrade()

            schema = local_audit.schema_name or "public"
            fks = sa.inspect(project.db.engine).get_foreign_keys(
                "pga_activity", schema=schema
            )
            assert len(fks) == 1
            assert fks[0]["referred_table"] == "pga_transaction"

    def test_transaction_fk_rejects_non_bool(self):
        with pytest.raises(TypeError, match="transaction_fk"):
            PostgreSQLAudit(transaction_fk="yes")  # ty: ignore[invalid-argument-type]

    def test_switching_transaction_fk_false_to_true_roundtrips(self, tmp_path):
        """Enabling transaction_fk=True on an existing DB must generate a named FK
        whose downgrade() succeeds without manual edits."""
        schema = audit.schema_name or "public"
        first_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            transaction_fk=False,
        )
        with migration_project(tmp_path / "m", first_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "fk_toggle_item"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            project.init_audit()
            project.revision("1")
            project.upgrade()
            assert (
                sa.inspect(project.db.engine).get_foreign_keys(
                    "pga_activity", schema=schema
                )
                == []
            )

            # Switch metadata to transaction_fk=True by adding the named FK
            # through a fresh audit bound to the same database URL.
            second_audit = PostgreSQLAudit(
                schema_name=audit.schema_name,
                transaction_fk=True,
            )
            from flask import Flask
            from flask_sqlalchemy import SQLAlchemy

            app2 = Flask("fk-toggle-2")
            app2.config["SQLALCHEMY_DATABASE_URI"] = project.app.config[
                "SQLALCHEMY_DATABASE_URI"
            ]
            db2 = SQLAlchemy(app2)

            class Item2(db2.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "fk_toggle_item"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            orig_db = project.db
            first_audit.remove_listeners()
            try:
                second_audit.init_app(app2, db2)
                with app2.app_context():
                    project.db = db2
                    project.audit = second_audit
                    rev2 = project.revision("2")
                    assert "pga_activity_transaction_id_fkey" in rev2
                    assert "drop_constraint(None" not in rev2
                    project.upgrade()
                    project.check()
                    assert (
                        len(
                            sa.inspect(db2.engine).get_foreign_keys(
                                "pga_activity", schema=schema
                            )
                        )
                        == 1
                    )
                    project.downgrade("1")
                    assert (
                        sa.inspect(db2.engine).get_foreign_keys(
                            "pga_activity", schema=schema
                        )
                        == []
                    )
                    project.upgrade()
                    project.check()
            finally:
                project.db = orig_db
                project.audit = first_audit
                second_audit.remove_listeners()
                with app2.app_context():
                    db2.engine.dispose()
