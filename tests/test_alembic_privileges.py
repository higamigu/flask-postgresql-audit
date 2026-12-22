import pytest
import sqlalchemy as sa
from alembic.autogenerate import render
from alembic.autogenerate.api import AutogenContext
from alembic.migration import MigrationContext
from sqlalchemy.exc import ProgrammingError

from flask_postgresql_audit.utils import quote_identifier

from .app import audit, db


def _public_execute(connection, schema):
    return connection.scalar(
        sa.text(
            """
            SELECT EXISTS (
                SELECT 1
                FROM pg_catalog.pg_proc AS p
                JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
                CROSS JOIN LATERAL pg_catalog.aclexplode(
                    COALESCE(p.proacl, pg_catalog.acldefault('f', p.proowner))
                ) AS acl
                WHERE n.nspname = :schema
                  AND p.proname = 'create_activity'
                  AND p.pronargs = 0
                  AND acl.grantee = 0
                  AND acl.privilege_type = 'EXECUTE'
            )
            """
        ),
        {"schema": schema},
    )


def test_create_activity_revokes_public_execute_on_fresh_install(test_client):
    schema = audit.context["schema_name"]
    with db.engine.connect() as connection:
        assert _public_execute(connection, schema) is False


def test_privilege_op_renders_quoted_schema_and_keeps_revocation_on_downgrade():
    from flask_postgresql_audit.alembic.privileges import (
        RevokeCreateActivityExecuteOp,
    )

    op = RevokeCreateActivityExecuteOp("Audit-Log")
    assert (
        op.statement
        == 'REVOKE EXECUTE ON FUNCTION "Audit-Log".create_activity() FROM PUBLIC'
    )
    context = AutogenContext(
        MigrationContext.configure(dialect_name="postgresql"), opts={}
    )
    rendered = render.render_op_text(context, op)
    assert "op.execute(" in rendered
    assert "REVOKE EXECUTE ON FUNCTION" in rendered
    assert '"Audit-Log".create_activity() FROM PUBLIC' in rendered
    assert op.reverse().statement == op.statement


def test_privilege_op_is_needed_for_missing_function(test_client):
    from flask_postgresql_audit.alembic.privileges import public_execute_revoke_op

    with db.engine.connect() as connection:
        op = public_execute_revoke_op(connection, "missing_privilege_schema")
    assert op is not None
    assert "missing_privilege_schema.create_activity()" in op.statement


def test_privilege_op_detects_default_acl(test_client):
    from flask_postgresql_audit.alembic.privileges import public_execute_revoke_op

    with db.engine.connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(sa.text("CREATE SCHEMA pga_acl_probe"))
            connection.execute(
                sa.text(
                    "CREATE FUNCTION pga_acl_probe.create_activity() "
                    "RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$"
                )
            )
            assert (
                connection.scalar(
                    sa.text(
                        """
                        SELECT p.proacl IS NULL
                        FROM pg_catalog.pg_proc AS p
                        JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
                        WHERE n.nspname = 'pga_acl_probe'
                          AND p.proname = 'create_activity'
                        """
                    )
                )
                is True
            )
            op = public_execute_revoke_op(connection, "pga_acl_probe")
            assert op is not None
            assert "pga_acl_probe.create_activity()" in op.statement
            connection.execute(sa.text(op.statement))
            assert public_execute_revoke_op(connection, "pga_acl_probe") is None
        finally:
            transaction.rollback()


def test_revoked_execute_blocks_trigger_attachment_but_not_existing_triggers(
    test_client,
):
    schema = audit.context["schema_name"]
    schema_prefix = audit.context["schema_prefix"]
    role = "pga_execute_probe"
    with db.engine.connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(sa.text(f"CREATE ROLE {role}"))
            connection.execute(
                sa.text(
                    f"GRANT USAGE ON SCHEMA {quote_identifier(schema, schema=True)} "
                    f"TO {role}"
                )
            )
            connection.execute(sa.text(f"GRANT USAGE ON SCHEMA public TO {role}"))
            connection.execute(
                sa.text(f"GRANT INSERT, SELECT ON public.article TO {role}")
            )
            connection.execute(
                sa.text(
                    f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}"
                )
            )
            connection.execute(sa.text(f"SET LOCAL ROLE {role}"))
            connection.execute(
                sa.text("CREATE TEMP TABLE pga_execute_probe (id integer)")
            )
            savepoint = connection.begin_nested()
            with pytest.raises(ProgrammingError) as excinfo:
                connection.execute(
                    sa.text(
                        "CREATE TRIGGER pga_execute_probe_trigger "
                        "AFTER INSERT ON pga_execute_probe FOR EACH STATEMENT "
                        f"EXECUTE PROCEDURE {schema_prefix}create_activity('{{}}')"
                    )
                )
            error = excinfo.value.orig
            assert (
                getattr(error, "sqlstate", None) or getattr(error, "pgcode", None)
            ) == "42501"
            savepoint.rollback()

            article_id = connection.scalar(
                sa.text(
                    "INSERT INTO public.article (name) "
                    "VALUES ('role-probe') RETURNING id"
                )
            )
            assert article_id is not None
            connection.execute(sa.text("RESET ROLE"))
            activity_id = connection.scalar(
                sa.text(
                    f"SELECT id FROM {schema_prefix}pga_activity "
                    "WHERE table_name = 'article' "
                    "AND schema_name = 'public' "
                    "AND changed_data ->> 'name' = 'role-probe' "
                    "ORDER BY id DESC LIMIT 1"
                )
            )
            assert activity_id is not None
        finally:
            transaction.rollback()


def test_autogenerated_migration_revokes_existing_public_execute(
    test_client, alembic_config_path
):
    from flask_postgresql_audit.alembic.privileges import public_execute_revoke_op
    from tests.utils import downgrade, revision, upgrade

    schema = audit.context["schema_name"]
    prefix = audit.context["schema_prefix"]
    with db.engine.begin() as connection:
        connection.execute(
            sa.text(f"GRANT EXECUTE ON FUNCTION {prefix}create_activity() TO PUBLIC")
        )
        assert _public_execute(connection, schema) is True

    try:
        with db.engine.connect() as connection:
            op = public_execute_revoke_op(connection, schema)
        assert op is not None
        assert "REVOKE EXECUTE ON FUNCTION" in op.statement

        revision(
            db.engine,
            alembic_config_path,
            autogenerate=True,
            rev_id="2",
            message="revoke execute",
        )
        generated_path = next((alembic_config_path / "versions").glob("2_*.py"))
        generated = generated_path.read_text()
        assert "REVOKE EXECUTE ON FUNCTION" in generated
        assert "create_activity() FROM PUBLIC" in generated

        upgrade(db.engine, alembic_config_path, revision="head")
        with db.engine.connect() as connection:
            assert _public_execute(connection, schema) is False
            assert public_execute_revoke_op(connection, schema) is None

        downgrade(db.engine, alembic_config_path, revision="1")
        with db.engine.connect() as connection:
            assert _public_execute(connection, schema) is False
    finally:
        for revision_file in (alembic_config_path / "versions").glob("2_*.py"):
            revision_file.unlink()
        with db.engine.begin() as connection:
            connection.execute(
                sa.text(
                    f"REVOKE EXECUTE ON FUNCTION {prefix}create_activity() FROM PUBLIC"
                )
            )
            connection.execute(sa.text("UPDATE alembic_version SET version_num = '1'"))
