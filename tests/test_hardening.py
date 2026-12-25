"""Tests for audit trail hardening, revoke_cmd removal, and disable_roles (#45)."""

from __future__ import annotations

import contextlib
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Mapped, Session, mapped_column

from flask_postgresql_audit import Audit, PostgreSQLAudit
from tests.app import audit
from tests.migration_project import migration_project


class TestDeadRevokeCmdRemoved:
    def test_context_does_not_include_revoke_cmd(self):
        local_audit = PostgreSQLAudit(schema_name="audit")
        assert "revoke_cmd" not in local_audit.context


class TestDisableRolesOption:
    @pytest.mark.parametrize(
        "bad_roles",
        ["admin", b"admin", [123], [""], ['a"b'], ["a\\b"], ["role:1"], ["role%1"]],
    )
    def test_invalid_disable_roles_rejected(self, bad_roles):
        with pytest.raises((TypeError, ValueError)):
            PostgreSQLAudit(disable_roles=bad_roles)  # type: ignore[arg-type]

    def test_disable_roles_blocks_unprivileged_role_and_allows_listed_role(
        self, tmp_path
    ):
        admin_role = f"pga_admin_{uuid.uuid4().hex[:10]}"
        app_role = f"pga_app_{uuid.uuid4().hex[:10]}"
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_id_getter=lambda: "hardened_actor",
            client_address_getter=lambda: "127.0.0.1",
            disable_roles=[admin_role],
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "hard_item"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            project.init_audit()
            project.revision("1")
            project.upgrade()
            project.check()

            schema = local_audit.context["schema_prefix"].rstrip(".")
            with project.db.engine.begin() as conn:
                for role in (admin_role, app_role):
                    conn.execute(sa.text(f"CREATE ROLE {role}"))
                    conn.execute(
                        sa.text(f"GRANT USAGE ON SCHEMA public, {schema} TO {role}")
                    )
                    conn.execute(
                        sa.text(
                            f"GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE "
                            f"ON hard_item TO {role}"
                        )
                    )
            try:
                # App role attempts to bypass auditing via audit.disable(),
                # pg_audit_enabled = False, AND raw SET LOCAL
                with Session(project.db.engine) as s:
                    s.execute(sa.text(f"SET LOCAL ROLE {app_role}"))
                    with local_audit.disable(s):
                        s.add(Item(id=1, name="app_disable"))
                        s.flush()
                    s.execute(sa.text("SET LOCAL flask_pga.enable_audit = 'false'"))
                    s.execute(
                        sa.update(Item.__table__)
                        .where(Item.id == 1)
                        .values(name="app_guc")
                    )
                    s.commit()

                with Session(project.db.engine) as s:
                    s.execute(sa.text(f"SET LOCAL ROLE {app_role}"))
                    try:
                        local_audit.pg_audit_enabled = False
                        s.execute(
                            sa.update(Item.__table__)
                            .where(Item.id == 1)
                            .values(name="app_flag")
                        )
                        s.commit()
                    finally:
                        local_audit.pg_audit_enabled = True

                # Admin role in disable_roles CAN disable auditing, and
                # insert_transaction() inside disable() leaves no unused row.
                with project.db.engine.connect() as conn:
                    tx_before = conn.scalar(
                        sa.select(sa.func.count()).select_from(
                            local_audit.Transaction.__table__
                        )
                    )
                with Session(project.db.engine) as s:
                    s.execute(sa.text(f"SET LOCAL ROLE {admin_role}"))
                    with local_audit.disable(s):
                        local_audit.insert_transaction(s)
                        s.add(Item(id=2, name="admin_disabled"))
                        s.flush()
                    s.commit()
                with project.db.engine.connect() as conn:
                    tx_after = conn.scalar(
                        sa.select(sa.func.count()).select_from(
                            local_audit.Transaction.__table__
                        )
                    )
                assert tx_after == tx_before

                # Admin role normal write IS still audited
                with Session(project.db.engine) as s:
                    s.execute(sa.text(f"SET LOCAL ROLE {admin_role}"))
                    s.add(Item(id=3, name="admin_audited"))
                    s.commit()

                with Session(project.db.engine) as s:
                    rows = s.execute(local_audit.fetch_activity(Item)).all()
                    recorded = [
                        (r.row_key, r.verb, r.transaction_actor) for r in reversed(rows)
                    ]
                    assert recorded == [
                        (["1"], "insert", "hardened_actor"),
                        (["1"], "update", "hardened_actor"),
                        (["1"], "update", "hardened_actor"),
                        (["3"], "insert", "hardened_actor"),
                    ]
            finally:
                with project.db.engine.begin() as conn:
                    for role in (admin_role, app_role):
                        conn.execute(sa.text(f"DROP OWNED BY {role}"))
                        conn.execute(sa.text(f"DROP ROLE {role}"))

    def test_empty_disable_roles_prevents_everyone_from_disabling(self, tmp_path):
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_id_getter=lambda: "always_on",
            disable_roles=[],
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "always_on_item"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            project.init_audit()
            project.revision("1")
            project.upgrade()
            project.check()

            with Session(project.db.engine) as s:
                with local_audit.disable(s):
                    s.add(Item(id=1, name="still_audited"))
                    s.flush()
                s.commit()

            with Session(project.db.engine) as s:
                rows = s.execute(local_audit.fetch_activity(Item)).all()
                assert len(rows) == 1
                assert rows[0].verb == "insert"
                assert rows[0].transaction_actor == "always_on"

            # insert_transaction() also keeps sending the actor when disable_roles is set
            with Session(project.db.engine) as s:
                with local_audit.disable(s):
                    local_audit.insert_transaction(s)
                    with contextlib.closing(
                        s.connection().connection.cursor()
                    ) as cursor:
                        cursor.execute(
                            "INSERT INTO always_on_item (id, name) VALUES (2, 'copy')"
                        )
                s.commit()

            with Session(project.db.engine) as s:
                rows = s.execute(local_audit.fetch_activity(Item)).all()
                by_key = {tuple(r.row_key): r.transaction_actor for r in rows}
                assert by_key[("2",)] == "always_on"


class TestHardenedRoleIntegration:
    def test_minimal_privilege_app_role_cannot_tamper_with_audit_trail(self, tmp_path):
        """An app role with only audited-table DML + SELECT on audit tables can write/read
        activities with actor attribution, but cannot UPDATE/DELETE/TRUNCATE audit tables
        or disable triggers."""
        app_role = f"pga_minapp_{uuid.uuid4().hex[:10]}"
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_id_getter=lambda: "minapp_actor",
            client_address_getter=lambda: "127.0.0.1",
            disable_roles=[],
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "minapp_item"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            project.init_audit()
            project.revision("1")
            project.upgrade()

            schema = local_audit.context["schema_prefix"].rstrip(".")
            prefix = local_audit.context["schema_prefix"]
            with project.db.engine.begin() as conn:
                conn.execute(sa.text(f"CREATE ROLE {app_role}"))
                conn.execute(
                    sa.text(f"GRANT USAGE ON SCHEMA public, {schema} TO {app_role}")
                )
                conn.execute(
                    sa.text(
                        f"GRANT SELECT, INSERT, UPDATE, DELETE ON minapp_item TO {app_role}"
                    )
                )
                conn.execute(
                    sa.text(
                        f"GRANT SELECT ON {prefix}pga_activity, {prefix}pga_transaction "
                        f"TO {app_role}"
                    )
                )
                conn.execute(
                    sa.text(
                        f"REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON "
                        f"{prefix}pga_activity, {prefix}pga_transaction FROM {app_role}, PUBLIC"
                    )
                )
            try:
                # 1. App role can write audited rows with attribution AND read fetch_activity()
                with Session(project.db.engine) as s:
                    s.execute(sa.text(f"SET LOCAL ROLE {app_role}"))
                    item = Item(id=1, name="hello")
                    s.add(item)
                    s.flush()
                    rows = s.execute(local_audit.fetch_activity(item)).all()
                    assert len(rows) == 1
                    assert rows[0].verb == "insert"
                    assert rows[0].transaction_actor == "minapp_actor"
                    s.commit()

                # 2. App role cannot tamper with audit tables or disable triggers
                tamper_statements = [
                    f"DELETE FROM {prefix}pga_activity",
                    f"UPDATE {prefix}pga_activity SET verb = 'fake'",
                    f"TRUNCATE {prefix}pga_activity",
                    f"DELETE FROM {prefix}pga_transaction",
                    f"UPDATE {prefix}pga_transaction SET actor_id = 'fake'",
                    "ALTER TABLE minapp_item DISABLE TRIGGER ALL",
                ]
                for stmt in tamper_statements:
                    with Session(project.db.engine) as s:
                        s.execute(sa.text(f"SET LOCAL ROLE {app_role}"))
                        with pytest.raises(ProgrammingError):
                            s.execute(sa.text(stmt))
                        s.rollback()
            finally:
                with project.db.engine.begin() as conn:
                    conn.execute(sa.text(f"DROP OWNED BY {app_role}"))
                    conn.execute(sa.text(f"DROP ROLE {app_role}"))

    def test_minimal_privilege_app_role_with_insert_transaction_grants(self, tmp_path):
        """With the documented insert_transaction() grants (including sequence USAGE),
        insert_transaction() + raw driver cursor writes keep actor attribution while
        DELETE/TRUNCATE on pga_transaction and all writes on pga_activity stay denied."""
        app_role = f"pga_copyapp_{uuid.uuid4().hex[:10]}"
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_id_getter=lambda: "copyapp_actor",
            client_address_getter=lambda: "127.0.0.1",
            disable_roles=[],
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "copyapp_item"
                id: Mapped[int] = mapped_column(primary_key=True)
                name: Mapped[str]

            project.init_audit()
            project.revision("1")
            project.upgrade()

            schema = local_audit.context["schema_prefix"].rstrip(".")
            prefix = local_audit.context["schema_prefix"]
            with project.db.engine.begin() as conn:
                conn.execute(sa.text(f"CREATE ROLE {app_role}"))
                conn.execute(
                    sa.text(f"GRANT USAGE ON SCHEMA public, {schema} TO {app_role}")
                )
                conn.execute(
                    sa.text(
                        f"GRANT SELECT, INSERT, UPDATE, DELETE ON copyapp_item TO {app_role}"
                    )
                )
                conn.execute(
                    sa.text(
                        f"GRANT SELECT ON {prefix}pga_activity, {prefix}pga_transaction "
                        f"TO {app_role}"
                    )
                )
                conn.execute(
                    sa.text(
                        f"REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON "
                        f"{prefix}pga_activity, {prefix}pga_transaction FROM {app_role}, PUBLIC"
                    )
                )
                conn.execute(
                    sa.text(
                        f"GRANT INSERT, UPDATE ON {prefix}pga_transaction TO {app_role}"
                    )
                )
                conn.execute(
                    sa.text(
                        f"GRANT USAGE ON SEQUENCE {prefix}pga_transaction_id_seq "
                        f"TO {app_role}"
                    )
                )
            try:
                with Session(project.db.engine) as s:
                    s.execute(sa.text(f"SET LOCAL ROLE {app_role}"))
                    local_audit.insert_transaction(s)
                    with contextlib.closing(
                        s.connection().connection.cursor()
                    ) as cursor:
                        cursor.execute(
                            "INSERT INTO copyapp_item (id, name) VALUES (1, 'via_cursor')"
                        )
                    s.commit()

                with Session(project.db.engine) as s:
                    rows = s.execute(local_audit.fetch_activity(Item)).all()
                    assert len(rows) == 1
                    assert rows[0].transaction_actor == "copyapp_actor"

                for stmt in (
                    f"DELETE FROM {prefix}pga_transaction",
                    f"TRUNCATE {prefix}pga_transaction",
                    f"DELETE FROM {prefix}pga_activity",
                    f"UPDATE {prefix}pga_activity SET verb = 'fake'",
                ):
                    with Session(project.db.engine) as s:
                        s.execute(sa.text(f"SET LOCAL ROLE {app_role}"))
                        with pytest.raises(ProgrammingError):
                            s.execute(sa.text(stmt))
                        s.rollback()
            finally:
                with project.db.engine.begin() as conn:
                    conn.execute(sa.text(f"DROP OWNED BY {app_role}"))
                    conn.execute(sa.text(f"DROP ROLE {app_role}"))
