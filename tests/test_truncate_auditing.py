"""Tests for TRUNCATE auditing (#46)."""

from __future__ import annotations

from typing import Any, ClassVar

import pytest
import sqlalchemy as sa
from sqlalchemy import orm
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from flask_postgresql_audit import Audit, PostgreSQLAudit, core
from flask_postgresql_audit.alembic import setup as alembic_setup
from tests.app import audit
from tests.migration_project import migration_project


class TestTruncateAuditing:
    def test_truncate_records_single_activity_with_actor(self, tmp_path):
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_id_getter=lambda: "trunc_actor",
            client_address_getter=lambda: "127.0.0.1",
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "trunc_item"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            project.init_audit()
            project.revision("1")
            project.upgrade()
            project.check()

            with Session(project.db.engine) as s:
                s.add_all([Item(id=1, name="a"), Item(id=2, name="b")])
                s.commit()

            with Session(project.db.engine) as s:
                s.execute(sa.text("TRUNCATE TABLE trunc_item"))
                s.commit()

            with Session(project.db.engine) as s:
                rows = s.execute(local_audit.fetch_activity(Item)).all()
                trunc_rows = [r for r in rows if r.verb == "truncate"]
                assert len(trunc_rows) == 1
                row = trunc_rows[0]
                assert row.table_name == "trunc_item"
                assert row.row_key == []
                assert row.old_data == {}
                assert row.changed_data == {}
                assert row.transaction_actor == "trunc_actor"
                assert str(row.transaction_addr) == "127.0.0.1"
                assert row.transaction_id is not None

    def test_truncate_on_empty_table_still_records_activity(self, tmp_path):
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_id_getter=lambda: "trunc_empty",
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "trunc_empty_item"
                id: Mapped[int] = mapped_column(primary_key=True)

            project.init_audit()
            project.revision("1")
            project.upgrade()

            with Session(project.db.engine) as s:
                s.execute(sa.text("TRUNCATE TABLE trunc_empty_item"))
                s.commit()

            with Session(project.db.engine) as s:
                rows = s.execute(local_audit.fetch_activity(Item)).all()
                assert len(rows) == 1
                assert rows[0].verb == "truncate"
                assert rows[0].row_key == []
                assert rows[0].transaction_actor == "trunc_empty"

    def test_truncate_multiple_tables_shares_transaction_row(self, tmp_path):
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_id_getter=lambda: "multi_trunc",
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class TableA(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "trunc_a"
                id: Mapped[int] = mapped_column(primary_key=True)

            class TableB(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "trunc_b"
                id: Mapped[int] = mapped_column(primary_key=True)

            project.init_audit()
            project.revision("1")
            project.upgrade()

            with Session(project.db.engine) as s:
                s.execute(sa.text("TRUNCATE TABLE trunc_a, trunc_b"))
                s.commit()

            with Session(project.db.engine) as s:
                acts = s.scalars(
                    sa.select(local_audit.Activity).order_by(local_audit.Activity.id)
                ).all()
                assert [a.verb for a in acts] == ["truncate", "truncate"]
                assert {a.table_name for a in acts} == {"trunc_a", "trunc_b"}
                assert acts[0].transaction_id == acts[1].transaction_id

    def test_truncate_respects_disable(self, tmp_path):
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_id_getter=lambda: "trunc_disabled",
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "trunc_dis_item"
                id: Mapped[int] = mapped_column(primary_key=True)

            project.init_audit()
            project.revision("1")
            project.upgrade()

            with Session(project.db.engine) as s:
                with local_audit.disable(s):
                    s.execute(sa.text("TRUNCATE TABLE trunc_dis_item"))
                s.commit()

            with Session(project.db.engine) as s:
                assert s.execute(local_audit.fetch_activity(Item)).all() == []

    def test_truncate_opt_out_via_audit_args(self, tmp_path):
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_id_getter=lambda: "opt_out",
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "trunc_optout_item"
                __audit_args__: ClassVar[dict[str, Any]] = {"truncate": False}
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            project.init_audit()
            project.revision("1")
            project.upgrade()
            project.check()

            with Session(project.db.engine) as s:
                s.add(Item(id=1, name="a"))
                s.commit()
            with Session(project.db.engine) as s:
                s.execute(sa.text("TRUNCATE TABLE trunc_optout_item"))
                s.commit()

            with Session(project.db.engine) as s:
                verbs = [r.verb for r in s.execute(local_audit.fetch_activity(Item))]
                assert verbs == ["insert"]

            # Verify no audit_trigger_truncate trigger exists on the table
            with project.db.engine.connect() as conn:
                triggers = list(
                    conn.scalars(
                        sa.text(
                            "SELECT tgname FROM pg_trigger t "
                            "JOIN pg_class c ON c.oid = t.tgrelid "
                            "WHERE NOT t.tgisinternal AND c.relname = 'trunc_optout_item'"
                        )
                    )
                )
                assert "audit_trigger_truncate" not in triggers
                assert set(triggers) == {
                    "audit_trigger_insert",
                    "audit_trigger_update",
                    "audit_trigger_delete",
                }

    def test_truncate_migration_downgrade_removes_trigger(self, tmp_path):
        local_audit = PostgreSQLAudit(schema_name=audit.schema_name)
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "trunc_mig_item"
                id: Mapped[int] = mapped_column(primary_key=True)

            project.init_audit()
            project.revision("1")
            project.upgrade()
            project.downgrade("base")

            with project.db.engine.connect() as conn:
                triggers = list(
                    conn.scalars(
                        sa.text(
                            "SELECT tgname FROM pg_trigger "
                            "WHERE tgname = 'audit_trigger_truncate'"
                        )
                    )
                )
                assert triggers == []


class TestTruncateArgsValidation:
    @pytest.mark.parametrize("bad_value", [0, 1, "false", None, []])
    def test_non_bool_truncate_raises_improperly_configured(self, bad_value):
        class Base(DeclarativeBase):
            pass

        class Model(Base, Audit):
            __tablename__ = "bad_truncate_arg"
            __audit_args__: ClassVar[dict[str, Any]] = {"truncate": bad_value}
            id: Mapped[int] = mapped_column(primary_key=True)

        orm.configure_mappers()
        local_audit = PostgreSQLAudit(schema_name="public")
        with pytest.raises(core.ImproperlyConfigured, match="truncate.*bool"):
            alembic_setup._trigger_entities_for_model(local_audit, Model)

    def test_sti_subclass_conflicting_truncate_raises_improperly_configured(self):
        class Base(DeclarativeBase):
            pass

        class Parent(Base, Audit):
            __tablename__ = "sti_trunc_parent"
            id: Mapped[int] = mapped_column(primary_key=True)
            kind: Mapped[str]
            __mapper_args__ = {  # noqa: RUF012
                "polymorphic_identity": "parent",
                "polymorphic_on": "kind",
            }

        class Child(Parent):
            __audit_args__: ClassVar[dict[str, Any]] = {"truncate": False}
            __mapper_args__ = {"polymorphic_identity": "child"}  # noqa: RUF012

        orm.configure_mappers()
        with pytest.raises(core.ImproperlyConfigured, match="truncate.*Parent"):
            core._validate_audit_args(Child)
