"""Tests for configurable actor_cls foreign-key policy (#35)."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy as sa
from alembic import command
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from flask_postgresql_audit import Audit, PostgreSQLAudit, core
from tests.app import audit
from tests.migration_project import migration_project


class TestActorFkValidation:
    def test_actor_fk_rejects_non_bool(self):
        with pytest.raises(TypeError, match="actor_fk"):
            PostgreSQLAudit(actor_cls="User", actor_fk="no")  # ty: ignore[invalid-argument-type]

    def test_actor_ondelete_rejects_non_string_and_unknown_action(self):
        with pytest.raises(TypeError, match="actor_ondelete"):
            PostgreSQLAudit(actor_cls="User", actor_ondelete=123)  # ty: ignore[invalid-argument-type]
        with pytest.raises(ValueError, match="actor_ondelete"):
            PostgreSQLAudit(actor_cls="User", actor_ondelete="IGNORE")
        with pytest.raises(ValueError, match="actor_ondelete"):
            PostgreSQLAudit(actor_cls="User", actor_ondelete="SET DEFAULT")

    def test_actor_ondelete_rejected_when_actor_fk_false(self):
        with pytest.raises(ValueError, match="actor_ondelete"):
            PostgreSQLAudit(actor_cls="User", actor_fk=False, actor_ondelete="SET NULL")

    def test_reinit_with_different_actor_fk_or_ondelete_raises(self):
        app = Flask("actor-fk-reinit")
        app.config["SQLALCHEMY_DATABASE_URI"] = (
            "postgresql+psycopg://postgres:postgres@localhost:5432/postgres"
        )
        db = SQLAlchemy(app)

        class Account(db.Model):  # ty: ignore[unsupported-base]
            __tablename__ = "acct_reinit"
            id: Mapped[int] = mapped_column(primary_key=True)

        a1 = PostgreSQLAudit(actor_cls="Account", actor_fk=True)
        a1.init_app(app, db)
        a2 = PostgreSQLAudit(actor_cls="Account", actor_fk=False)
        a3 = PostgreSQLAudit(
            actor_cls="Account", actor_fk=True, actor_ondelete="SET NULL"
        )
        try:
            with pytest.raises(core.ImproperlyConfigured, match="actor_fk"):
                a2.init_app(app, db)
            with pytest.raises(core.ImproperlyConfigured, match="actor_ondelete"):
                a3.init_app(app, db)
        finally:
            a1.remove_listeners()


class TestActorFkBehavior:
    def test_default_actor_fk_true_blocks_actor_deletion_and_names_constraint(
        self, tmp_path
    ):
        current: list[int | None] = [None]
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_cls="Account",
            actor_id_getter=lambda: current[0],
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Account(project.db.Model):  # ty: ignore[unsupported-base]
                __tablename__ = "acct_default"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "item_default"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            project.init_audit()
            project.revision("1")
            project.upgrade()

            schema = local_audit.schema_name or "public"
            fks = sa.inspect(project.db.engine).get_foreign_keys(
                "pga_transaction", schema=schema
            )
            assert len(fks) == 1
            assert fks[0]["name"] == "pga_transaction_actor_id_fkey"

            with Session(project.db.engine) as s:
                acct = Account(id=1, name="alice")
                s.add(acct)
                s.flush()
                current[0] = 1
                s.add(Item(id=10, name="hello"))
                s.commit()

            with Session(project.db.engine) as s:
                acct = s.get_one(Account, 1)
                s.delete(acct)
                with pytest.raises(IntegrityError):
                    s.commit()
                s.rollback()

    @pytest.mark.parametrize(
        ("pk_type", "pk_value"),
        [(sa.Integer(), 7), (UUID(as_uuid=True), uuid.UUID(int=99))],
        ids=["int", "uuid"],
    )
    def test_actor_fk_false_allows_deleting_actor_and_preserves_history(
        self, tmp_path, pk_type, pk_value
    ):
        current: list[object] = [None]
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_cls="Account",
            actor_fk=False,
            actor_id_getter=lambda: current[0],
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Account(project.db.Model):  # ty: ignore[unsupported-base]
                __tablename__ = "acct_nofk"
                id = mapped_column(pk_type, primary_key=True)
                name: Mapped[str]

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "item_nofk"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            project.init_audit()
            project.revision("1")
            project.upgrade()
            project.check()

            schema = local_audit.schema_name or "public"
            assert (
                sa.inspect(project.db.engine).get_foreign_keys(
                    "pga_transaction", schema=schema
                )
                == []
            )

            with Session(project.db.engine) as s:
                s.add(Account(id=pk_value, name="bob"))
                s.flush()
                current[0] = pk_value
                s.add(Item(id=1, name="doc"))
                s.commit()

            # Viewonly relationship resolves while actor exists
            with Session(project.db.engine) as s:
                tx = s.scalars(sa.select(local_audit.Transaction)).one()
                assert tx.actor_id == pk_value
                assert tx.actor is not None
                assert tx.actor.name == "bob"

            # Hard-deleting the actor succeeds and preserves actor_id in history
            with Session(project.db.engine) as s:
                s.delete(s.get_one(Account, pk_value))
                s.commit()

            with Session(project.db.engine) as s:
                tx = s.scalars(sa.select(local_audit.Transaction)).one()
                assert tx.actor_id == pk_value
                assert tx.actor is None
                rows = s.execute(local_audit.fetch_activity(Item)).all()
                assert len(rows) == 1
                assert rows[0].transaction_actor == pk_value

    def test_actor_ondelete_set_null_allows_deleting_actor(self, tmp_path):
        current: list[int | None] = [None]
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_cls="Account",
            actor_fk=True,
            actor_ondelete="set null",
            actor_id_getter=lambda: current[0],
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Account(project.db.Model):  # ty: ignore[unsupported-base]
                __tablename__ = "acct_setnull"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "item_setnull"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            project.init_audit()
            project.revision("1")
            project.upgrade()
            project.check()

            schema = local_audit.schema_name or "public"
            fks = sa.inspect(project.db.engine).get_foreign_keys(
                "pga_transaction", schema=schema
            )
            assert len(fks) == 1
            assert fks[0]["options"].get("ondelete") == "SET NULL"

            with Session(project.db.engine) as s:
                s.add(Account(id=1, name="carol"))
                s.flush()
                current[0] = 1
                s.add(Item(id=1, name="doc"))
                s.commit()

            with Session(project.db.engine) as s:
                s.delete(s.get_one(Account, 1))
                s.commit()

            with Session(project.db.engine) as s:
                rows = s.execute(local_audit.fetch_activity(Item)).all()
                assert len(rows) == 1
                assert rows[0].transaction_actor is None

    def test_audited_actor_self_deletion_with_set_null_and_transaction_context(
        self, tmp_path
    ):
        """With actor_ondelete='SET NULL', an audited actor can delete their own
        account by wrapping the delete in transaction_context(actor_id=None)."""
        current: list[int | None] = [None]
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_cls="Account",
            actor_fk=True,
            actor_ondelete="SET NULL",
            actor_id_getter=lambda: current[0],
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Account(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "acct_selfdel"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            project.init_audit()
            project.revision("1")
            project.upgrade()

            with Session(project.db.engine) as s:
                s.add(Account(id=1, name="self"))
                s.commit()

            current[0] = 1
            with (
                local_audit.transaction_context(actor_id=None, reason="gdpr-erasure"),
                Session(project.db.engine) as s,
            ):
                s.delete(s.get_one(Account, 1))
                s.commit()

            with Session(project.db.engine) as s:
                rows = s.execute(local_audit.fetch_activity(Account)).all()
                assert rows[0].verb == "delete"
                assert rows[0].transaction_actor is None
                assert rows[0].transaction_extra_data == {"reason": "gdpr-erasure"}

    def test_toggling_actor_fk_locks_actor_table_first_under_live_writes(
        self, tmp_path
    ):
        """Toggling actor_fk on an audited actor model locks the actor table before
        pga_transaction so it does not deadlock with concurrent actor writes."""
        import concurrent.futures
        import threading

        from sqlalchemy.exc import SQLAlchemyError

        first = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_cls="Account",
            actor_fk=True,
            actor_id_getter=lambda: 1,
        )
        with migration_project(tmp_path / "m", first) as project:

            class Account(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "acct_live_fk"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            project.init_audit()
            project.revision("1")
            project.upgrade()
            project.execute("INSERT INTO acct_live_fk (id, name) VALUES (1, 'init')")

            app2 = Flask("acct-live-fk-2")
            app2.config["SQLALCHEMY_DATABASE_URI"] = project.app.config[
                "SQLALCHEMY_DATABASE_URI"
            ]
            db2 = SQLAlchemy(app2)

            class Account2(db2.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "acct_live_fk"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            nxt = PostgreSQLAudit(
                schema_name=audit.schema_name,
                actor_cls="Account2",
                actor_fk=False,
                actor_id_getter=lambda: 1,
            )
            orig_db, orig_audit = project.db, project.audit
            orig_audit.remove_listeners()
            try:
                nxt.init_app(app2, db2)
                with app2.app_context():
                    project.db = db2
                    project.audit = nxt
                    rev2 = project.revision("2")
                    assert "LOCK TABLE" in rev2

                    engine = db2.engine
                    for action in (
                        lambda: project.upgrade(),
                        lambda: project.downgrade("1"),
                        lambda: project.upgrade(),
                    ):
                        started = threading.Event()
                        stop = threading.Event()
                        errors: list[Exception] = []

                        def writer(
                            idx: int,
                            _started=started,
                            _stop=stop,
                            _errors=errors,
                            _engine=engine,
                        ) -> None:
                            counter = 0
                            while not _stop.is_set():
                                try:
                                    with Session(_engine) as s:
                                        s.execute(
                                            sa.text(
                                                "UPDATE acct_live_fk SET name = :n WHERE id = 1"
                                            ),
                                            {"n": f"w{idx}-{counter}"},
                                        )
                                        s.commit()
                                    _started.set()
                                    counter += 1
                                except SQLAlchemyError as exc:
                                    _errors.append(exc)
                                    return

                        with concurrent.futures.ThreadPoolExecutor(
                            max_workers=4
                        ) as executor:
                            futures = [executor.submit(writer, i) for i in range(4)]
                            started.wait(timeout=5)
                            try:
                                action()
                            finally:
                                stop.set()
                            for fut in futures:
                                fut.result()

                        assert errors == []
            finally:
                project.db, project.audit = orig_db, orig_audit
                nxt.remove_listeners()
                with app2.app_context():
                    db2.engine.dispose()

    def test_quoted_non_default_actor_schema_toggle_online_and_offline(self, tmp_path):
        """Toggling actor_fk / actor_ondelete with an actor model in a quoted,
        non-default schema outside search_path works both online and in offline
        `--sql` mode, and create-only uses SHARE ROW EXCLUSIVE on the actor table."""
        from typing import ClassVar

        actor_schema = "My Auth"
        first = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_cls="Account",
            actor_fk=True,
        )
        with migration_project(tmp_path / "m", first) as project:
            project.include_schemas = True
            project.execute(f'CREATE SCHEMA "{actor_schema}"')

            class Account(project.db.Model):  # ty: ignore[unsupported-base]
                __tablename__ = "acct_quoted"
                __table_args__: ClassVar[dict[str, str]] = {"schema": actor_schema}
                id: Mapped[int] = mapped_column(primary_key=True)

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "item_quoted_actor"
                id: Mapped[int] = mapped_column(primary_key=True)

            project.init_audit()
            project.revision("1")
            project.upgrade()

            def switch_audit(rev_id: str, **audit_kwargs) -> str:
                app2 = Flask(f"quoted-actor-{rev_id}")
                app2.config["SQLALCHEMY_DATABASE_URI"] = project.app.config[
                    "SQLALCHEMY_DATABASE_URI"
                ]
                db2 = SQLAlchemy(app2)

                class Account2(db2.Model):  # ty: ignore[unsupported-base]
                    __tablename__ = "acct_quoted"
                    __table_args__: ClassVar[dict[str, str]] = {"schema": actor_schema}
                    id: Mapped[int] = mapped_column(primary_key=True)

                class Item2(db2.Model, Audit):  # ty: ignore[unsupported-base]
                    __tablename__ = "item_quoted_actor"
                    id: Mapped[int] = mapped_column(primary_key=True)

                nxt = PostgreSQLAudit(
                    schema_name=audit.schema_name,
                    actor_cls="Account2",
                    **audit_kwargs,
                )
                orig_db, orig_audit = project.db, project.audit
                orig_audit.remove_listeners()
                try:
                    nxt.init_app(app2, db2)
                    with app2.app_context():
                        project.db = db2
                        project.audit = nxt
                        return project.revision(rev_id)
                finally:
                    project.db, project.audit = orig_db, orig_audit
                    nxt.remove_listeners()
                    with app2.app_context():
                        db2.engine.dispose()

            # 1 -> 2: drop FK (actor_fk=True -> False); test offline --sql!
            rev2 = switch_audit("2", actor_fk=False)
            assert "%" not in rev2
            assert "SHARE ROW EXCLUSIVE MODE" in rev2  # downgrade create-only lock
            assert "My Auth" in rev2
            project.apply_offline(command.upgrade, "1:2")
            project.apply_offline(command.downgrade, "2:1")
            project.upgrade()

            # 2 -> 3: recreate FK with SET NULL in quoted schema; test online + offline
            rev3 = switch_audit("3", actor_fk=True, actor_ondelete="SET NULL")
            assert '"My Auth".acct_quoted' in rev3
            assert "SHARE ROW EXCLUSIVE MODE" in rev3
            project.apply_offline(command.upgrade, "2:3")
            project.apply_offline(command.downgrade, "3:2")
            project.upgrade()

            # 3 -> 4: change actor_ondelete (drop + create); locks new then old then tx
            rev4 = switch_audit("4", actor_fk=True, actor_ondelete="RESTRICT")
            assert '"My Auth".acct_quoted' in rev4
            assert "pg_catalog.pg_constraint" in rev4
            project.apply_offline(command.upgrade, "3:4")
            project.downgrade("1")
            project.upgrade()

    def test_actor_fk_and_ondelete_migrations_roundtrip(self, tmp_path):
        """Switching actor_fk True -> False -> True and changing actor_ondelete
        all generate clean upgrade/downgrade migrations."""
        schema = audit.schema_name or "public"
        first = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_cls="Account",
            actor_fk=True,
        )
        with migration_project(tmp_path / "m", first) as project:

            class Account(project.db.Model):  # ty: ignore[unsupported-base]
                __tablename__ = "acct_mig"
                id: Mapped[int] = mapped_column(primary_key=True)

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "item_mig"
                id: Mapped[int] = mapped_column(primary_key=True)

            project.init_audit()
            project.revision("1")
            project.upgrade()

            def switch_audit(rev_id: str, **audit_kwargs) -> str:
                app2 = Flask(f"acct-mig-{rev_id}")
                app2.config["SQLALCHEMY_DATABASE_URI"] = project.app.config[
                    "SQLALCHEMY_DATABASE_URI"
                ]
                db2 = SQLAlchemy(app2)

                class Account2(db2.Model):  # ty: ignore[unsupported-base]
                    __tablename__ = "acct_mig"
                    id: Mapped[int] = mapped_column(primary_key=True)

                class Item2(db2.Model, Audit):  # ty: ignore[unsupported-base]
                    __tablename__ = "item_mig"
                    id: Mapped[int] = mapped_column(primary_key=True)

                nxt = PostgreSQLAudit(
                    schema_name=audit.schema_name,
                    actor_cls="Account2",
                    **audit_kwargs,
                )
                orig_db, orig_audit = project.db, project.audit
                orig_audit.remove_listeners()
                try:
                    nxt.init_app(app2, db2)
                    with app2.app_context():
                        project.db = db2
                        project.audit = nxt
                        src = project.revision(rev_id)
                        project.upgrade()
                        project.check()
                        return src
                finally:
                    project.db, project.audit = orig_db, orig_audit
                    nxt.remove_listeners()
                    with app2.app_context():
                        db2.engine.dispose()

            # 1 -> 2: actor_fk=True -> False (drops FK)
            rev2 = switch_audit("2", actor_fk=False)
            assert "pga_transaction_actor_id_fkey" in rev2
            assert (
                sa.inspect(project.db.engine).get_foreign_keys(
                    "pga_transaction", schema=schema
                )
                == []
            )

            # 2 -> 3: actor_fk=False -> True with ondelete="SET NULL" (creates named FK)
            rev3 = switch_audit("3", actor_fk=True, actor_ondelete="SET NULL")
            assert "pga_transaction_actor_id_fkey" in rev3
            assert "drop_constraint(None" not in rev3
            fks = sa.inspect(project.db.engine).get_foreign_keys(
                "pga_transaction", schema=schema
            )
            assert len(fks) == 1
            assert fks[0]["options"].get("ondelete") == "SET NULL"

            # Downgrade 3 -> 2 -> 1 -> upgrade back to head
            project.downgrade("2")
            assert (
                sa.inspect(project.db.engine).get_foreign_keys(
                    "pga_transaction", schema=schema
                )
                == []
            )
            project.downgrade("1")
            fks = sa.inspect(project.db.engine).get_foreign_keys(
                "pga_transaction", schema=schema
            )
            assert len(fks) == 1
            assert fks[0]["options"].get("ondelete") is None
            project.upgrade()

    @pytest.mark.parametrize("is_audited", [False, True])
    @pytest.mark.parametrize("autocommit", [False, True])
    @pytest.mark.parametrize("is_new", [True, False])
    @pytest.mark.parametrize("other_change", [None, "new table", "xid8"])
    def test_switching_actor_cls_and_dropping_the_old_table(
        self, tmp_path, other_change, is_new, autocommit, is_audited
    ):
        """The foreign key must be dropped before the table that it refers to.

        A downgrade must create that table before the foreign key.
        """
        bases = (Audit,) if is_audited else ()

        models = []  # The registry of SQLAlchemy keeps only weak references.

        def define_models(db, *names: str) -> None:
            for name in names:
                attributes = {
                    "__tablename__": name.lower(),
                    "id": sa.Column(sa.Integer, primary_key=True),
                }
                models.append(type(name, (db.Model, *bases), attributes))

        def referred_tables() -> list[str]:
            keys = sa.inspect(project.db.engine).get_foreign_keys(
                "pga_transaction", schema=audit.schema_name or "public"
            )
            return [key["referred_table"] for key in keys]

        first = PostgreSQLAudit(schema_name=audit.schema_name, actor_cls="Member")
        second = PostgreSQLAudit(schema_name=audit.schema_name, actor_cls="Person")
        with migration_project(tmp_path / "m", first) as project:
            define_models(project.db, "Member", *([] if is_new else ["Person"]))
            project.init_audit()
            project.revision("1")
            project.upgrade()
            if other_change == "xid8":  # The layout of releases before 1.3.3
                prefix = f"{audit.schema_name}." if audit.schema_name else ""
                project.execute(
                    f"ALTER TABLE {prefix}pga_transaction "
                    "ALTER native_transaction_id TYPE bigint USING 1"
                )
                project.execute(
                    f"ALTER TABLE {prefix}pga_activity ADD COLUMN stray integer"
                )
            with project.next_version(second) as db:
                define_models(db, "Person")
                if other_change == "new table":
                    define_models(db, "Invoice")
                project.init_audit()
                downgrade = project.revision("2").split("def downgrade")[1]
                restored_key = downgrade.index("pga_transaction DROP CONSTRAINT")
                assert downgrade.index("create_table('member'") < restored_key
                if other_change == "xid8":  # Audited writes lock them in this order.
                    assert restored_key < downgrade.index("add_column('pga_activity'")
                if autocommit:
                    project.execution_options = {"isolation_level": "AUTOCOMMIT"}
                for _ in range(2):
                    project.upgrade()
                    assert referred_tables() == ["person"]
                    project.check()
                    project.downgrade("1")
                    assert referred_tables() == ["member"]
                project.apply_offline(command.upgrade, "1:2")
                project.apply_offline(command.downgrade, "2:1")
                assert referred_tables() == ["member"]

    def test_downgrade_changes_the_actor_before_the_activities(self, tmp_path):
        """Audited writes lock pga_transaction before pga_activity."""

        def define_models(db, *names: str) -> list[type]:
            return [
                type(
                    name,
                    (db.Model,),
                    {
                        "__tablename__": name.lower(),
                        "id": sa.Column(sa.Integer, primary_key=True),
                    },
                )
                for name in names
            ]

        first = PostgreSQLAudit(schema_name=audit.schema_name, actor_cls="Member")
        second = PostgreSQLAudit(schema_name=audit.schema_name, actor_cls="Person")
        prefix = f"{audit.schema_name}." if audit.schema_name else ""
        with migration_project(tmp_path / "m", first) as project:
            models = define_models(project.db, "Member")
            project.init_audit()
            project.revision("1")
            project.upgrade()
            with project.db.engine.begin() as connection:
                connection.exec_driver_sql(
                    f"ALTER TABLE {prefix}pga_transaction "
                    "ALTER native_transaction_id TYPE bigint USING 1"
                )
                connection.exec_driver_sql(
                    f"ALTER TABLE {prefix}pga_activity ADD COLUMN stray integer"
                )
            with project.next_version(second) as db:
                models += define_models(db, "Member", "Person")
                project.init_audit()
                downgrade = project.revision("2").split("def downgrade")[1]
                assert downgrade.index("pga_transaction DROP CONSTRAINT") < (
                    downgrade.index("add_column('pga_activity'")
                )
                project.upgrade()
                project.check()
                project.downgrade("1")

    @pytest.mark.parametrize("name", ["act%r", "act$$r"])
    def test_actor_table_with_a_special_name(self, tmp_path, name):
        def define_model(db) -> type:
            attributes = {
                "__tablename__": name,
                "id": sa.Column(sa.Integer, primary_key=True),
            }
            return type("Member", (db.Model,), attributes)

        first = PostgreSQLAudit(schema_name=audit.schema_name, actor_cls="Member")
        second = PostgreSQLAudit(
            schema_name=audit.schema_name, actor_cls="Member", actor_ondelete="SET NULL"
        )
        with migration_project(tmp_path / "m", first) as project:
            models = [define_model(project.db)]
            project.init_audit()
            project.revision("1")
            project.upgrade()
            with project.next_version(second) as db:
                models.append(define_model(db))
                project.init_audit()
                project.revision("2")
                project.upgrade()
                project.check()
                project.downgrade("1")
