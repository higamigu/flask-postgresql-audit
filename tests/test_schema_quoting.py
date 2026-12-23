from types import SimpleNamespace
from typing import Any, cast

import pytest
import sqlalchemy as sa
from alembic_utils.replaceable_entity import registry as alembic_registry
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Mapped, mapped_column

from flask_postgresql_audit import Audit, PostgreSQLAudit
from flask_postgresql_audit.alembic import entities
from flask_postgresql_audit.alembic.schema import (
    SchemaCreate,
    SchemaDrop,
    create_schema,
    drop_schema,
)
from flask_postgresql_audit.utils import (
    load_template,
    postgres_array_literal,
)


class TestQuotedSchemaNames:
    @pytest.mark.parametrize(
        ("schema_name", "quoted"),
        [
            ("public", "public"),
            ("audit", "audit"),
            ("Audit", '"Audit"'),
            ("audit-log", '"audit-log"'),
        ],
    )
    def test_context_and_templates_quote_schema(self, schema_name, quoted):
        audit = PostgreSQLAudit(schema_name=schema_name)
        context = audit.context

        assert context["schema_name"] == schema_name
        assert context["schema_prefix"] == f"{quoted}."
        assert f"REVOKE ALL ON {quoted}.pga_activity" in context["revoke_cmd"]

        rendered = load_template("create_activity.sql").substitute(**context)
        assert f"FUNCTION {quoted}.create_activity()" in rendered
        assert f"INSERT INTO {quoted}.pga_activity" in rendered

        function = entities.create_activity_factory(**context)
        create_sql = str(function.to_sql_statement_create())
        assert f'"{schema_name}"."create_activity"' in create_sql

    def test_names_in_dynamic_sql_are_literals(self):
        context = PostgreSQLAudit(schema_name="it's").context

        definition = entities.audit_row_to_jsonb_factory(**context).definition

        assert """'"it''s".audit_columns_to_jsonb'""" in definition

    @pytest.mark.parametrize("schema_name", ['a"b', "a\\b"])
    def test_schema_name_with_unsupported_characters_is_rejected(self, schema_name):
        with pytest.raises(ValueError, match="alembic_utils"):
            PostgreSQLAudit(schema_name=schema_name)

    def test_default_schema_with_unsupported_characters_is_rejected(self):
        with pytest.raises(ValueError, match="alembic_utils"):
            PostgreSQLAudit(default_schema='a"b')

    def test_schema_ddl_escapes_embedded_quotes(self):
        statements = []
        fake_operations = SimpleNamespace(execute=statements.append)

        create_schema(cast(Any, fake_operations), SchemaCreate('a"b'))
        assert len(statements) == 1
        assert 'CREATE SCHEMA "a""b"' in str(statements[0])
        assert 'REVOKE ALL ON SCHEMA "a""b" FROM public' in str(statements[0])

        statements.clear()
        drop_schema(cast(Any, fake_operations), SchemaDrop('a"b'))
        assert len(statements) == 1
        assert str(statements[0]) == 'DROP SCHEMA "a""b";'

    def test_schema_ops_report_diff_tuples(self):
        from alembic.operations import ops as alembic_ops

        upgrade = alembic_ops.UpgradeOps(
            ops=[SchemaCreate("audit"), SchemaDrop("old_audit")]
        )
        assert upgrade.as_diffs() == [
            ("create_schema", "audit"),
            ("drop_schema", "old_audit"),
        ]
        assert SchemaCreate('a"b').to_diff_tuple() == ("create_schema", 'a"b')
        assert SchemaDrop("audit").to_diff_tuple() == ("drop_schema", "audit")

    def test_excluded_columns_array_literal(self):
        assert postgres_array_literal([]) == "'{}'"
        assert postgres_array_literal(["secret"]) == "'{secret}'"
        assert postgres_array_literal(["null", "NULL"]) == '\'{"null","NULL"}\''
        literal = postgres_array_literal(["weird name", 'a"b', "a'b", "a,b"])
        assert literal.startswith("'") and literal.endswith("'")
        assert '"weird name"' in literal
        assert "a''b" in literal
        assert '\\"b' in literal

    def test_trigger_definition_uses_quoted_schema_and_excluded_columns(self):
        audit = PostgreSQLAudit(schema_name="Audit-Log")
        context = {
            **audit.context,
            "table_name": "article",
            "table_schema": "public",
            "excluded_columns": postgres_array_literal(["secret", "weird name"]),
        }
        trigger = entities.trigger_insert_factory(**context)

        assert '"Audit-Log".get_setting' in trigger.definition
        assert '"Audit-Log".create_activity' in trigger.definition
        assert "weird name" in trigger.definition


class TestDefaultSchemaResolution:
    def test_default_table_schema_uses_current_schema(self, monkeypatch):
        audit = PostgreSQLAudit()
        table = sa.Table(
            "default_schema_table",
            sa.MetaData(),
            sa.Column("id", sa.Integer, primary_key=True),
        )
        monkeypatch.setattr(audit, "_resolve_default_schema", lambda: "tenant_schema")
        assert audit._resolve_table_schema(table) == "tenant_schema"

    @pytest.mark.usefixtures("test_client")
    def test_model_without_table_schema_is_audited_in_current_schema(self):
        from tests.app import DefaultConfig
        from tests.app import audit as global_audit
        from tests.app import db as global_db

        schema = "tenant_default"
        audit_schema = global_audit.schema_name or "public"
        local_app = Flask("tenant")
        local_app.config["SQLALCHEMY_DATABASE_URI"] = (
            DefaultConfig.SQLALCHEMY_DATABASE_URI
        )
        local_app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
            "connect_args": {"options": f"-c search_path={schema},public"}
        }
        local_db = SQLAlchemy()
        local_audit = PostgreSQLAudit(
            schema_name=audit_schema,
            actor_id_getter=lambda: "tenant_actor",
            client_address_getter=lambda: "127.0.0.1",
        )

        class Base(local_db.Model):  # ty: ignore[unsupported-base]
            __abstract__ = True

        class TenantArticle(Base, Audit):
            __tablename__ = "tenant_article"
            id: Mapped[int] = mapped_column(primary_key=True)
            name: Mapped[str | None]

        original_entities = alembic_registry._entities.copy()
        prefix = global_audit.context["schema_prefix"]
        with global_db.engine.begin() as connection:
            connection.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))

        global_audit.remove_listeners()
        local_db.init_app(local_app)
        try:
            local_audit.init_app(local_app, local_db)
            assert local_audit._resolve_table_schema(TenantArticle.__table__) == schema
            triggers = [
                entity
                for entity in local_audit.pg_audit_entities
                if isinstance(entity, entities.PGTrigger)
                and "tenant_article" in entity.identity
            ]
            assert len(triggers) == 3
            assert {trigger.schema for trigger in triggers} == {schema}

            with local_app.app_context():
                with local_db.engine.begin() as connection:
                    connection.execute(
                        sa.text(
                            "CREATE TABLE tenant_article "
                            "(id serial PRIMARY KEY, name text)"
                        )
                    )
                    for trigger in triggers:
                        connection.execute(trigger.to_sql_statement_create())
                item = TenantArticle(name="tenant")
                local_db.session.add(item)
                local_db.session.commit()

                rows = local_db.session.execute(local_audit.fetch_activity(item)).all()
                assert len(rows) == 1
                assert rows[0].verb == "insert"
                assert rows[0].transaction_actor == "tenant_actor"
                class_rows = local_db.session.execute(
                    local_audit.fetch_activity(TenantArticle)
                ).all()
                assert len(class_rows) == 1
                assert class_rows[0].verb == "insert"
                activity = local_db.session.scalars(
                    sa.select(local_audit.Activity).where(
                        local_audit.Activity.table_name == "tenant_article"
                    )
                ).one()
                assert activity.schema_name == schema
                assert activity.transaction_id is not None
        finally:
            local_audit.remove_listeners()
            global_audit.attach_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            with global_db.engine.begin() as connection:
                transaction_ids = [
                    row[0]
                    for row in connection.execute(
                        sa.text(
                            f"SELECT transaction_id FROM {prefix}pga_activity "
                            "WHERE schema_name = :schema"
                        ),
                        {"schema": schema},
                    ).all()
                    if row[0] is not None
                ]
                connection.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
                connection.execute(
                    sa.text(
                        f"DELETE FROM {prefix}pga_activity WHERE schema_name = :schema"
                    ),
                    {"schema": schema},
                )
                for transaction_id in set(transaction_ids):
                    connection.execute(
                        sa.text(f"DELETE FROM {prefix}pga_transaction WHERE id = :id"),
                        {"id": transaction_id},
                    )


class TestQuotedSchemaIntegration:
    @pytest.mark.usefixtures("test_client")
    def test_quoted_audit_schema_end_to_end(self):
        from tests.app import DefaultConfig
        from tests.app import audit as global_audit
        from tests.app import db as global_db

        schema = "Audit-Log"
        local_app = Flask("quoted-audit")
        local_app.config["SQLALCHEMY_DATABASE_URI"] = (
            DefaultConfig.SQLALCHEMY_DATABASE_URI
        )
        local_db = SQLAlchemy()
        local_audit = PostgreSQLAudit(
            schema_name=schema,
            actor_id_getter=lambda: "quoted_actor",
            client_address_getter=lambda: "127.0.0.1",
        )

        class Base(local_db.Model):  # ty: ignore[unsupported-base]
            __abstract__ = True

        class QuotedArticle(Base, Audit):
            __tablename__ = "quoted_article_probe"
            id: Mapped[int] = mapped_column(primary_key=True)
            name: Mapped[str | None]

        original_entities = alembic_registry._entities.copy()
        with global_db.engine.begin() as connection:
            connection.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))

        global_audit.remove_listeners()
        local_db.init_app(local_app)
        try:
            local_audit.init_app(local_app, local_db)
            triggers = [
                entity
                for entity in local_audit.pg_audit_entities
                if isinstance(entity, entities.PGTrigger)
                and "quoted_article_probe" in entity.identity
            ]
            functions = [
                entity
                for entity in local_audit.pg_audit_entities
                if isinstance(entity, entities.PGFunction)
            ]
            assert len(triggers) == 3
            assert functions

            with local_app.app_context():
                local_audit.Transaction.__table__.create(local_db.engine)
                local_audit.Activity.__table__.create(local_db.engine)
                with local_db.engine.begin() as connection:
                    for function in functions:
                        connection.execute(function.to_sql_statement_create())
                    connection.execute(
                        sa.text(
                            "CREATE TABLE public.quoted_article_probe "
                            "(id serial PRIMARY KEY, name text)"
                        )
                    )
                    for trigger in triggers:
                        connection.execute(trigger.to_sql_statement_create())

                item = QuotedArticle(name="quoted")
                local_db.session.add(item)
                local_db.session.commit()

                rows = local_db.session.execute(local_audit.fetch_activity(item)).all()
                assert len(rows) == 1
                assert rows[0].verb == "insert"
                assert rows[0].transaction_actor == "quoted_actor"
                class_rows = local_db.session.execute(
                    local_audit.fetch_activity(QuotedArticle)
                ).all()
                assert len(class_rows) == 1
                assert class_rows[0].verb == "insert"
                activity = local_db.session.scalars(
                    sa.select(local_audit.Activity).where(
                        local_audit.Activity.table_name == "quoted_article_probe"
                    )
                ).one()
                assert activity.schema_name == "public"
                assert activity.transaction_id is not None
        finally:
            local_audit.remove_listeners()
            global_audit.attach_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            with global_db.engine.begin() as connection:
                connection.execute(
                    sa.text("DROP TABLE IF EXISTS public.quoted_article_probe CASCADE")
                )
                connection.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))


class TestQuotedSchemaMigration:
    @pytest.mark.usefixtures("test_client")
    def test_hyphenated_schema_migration_compiles_and_runs(self, tmp_path):
        import shutil
        import uuid

        from alembic import command
        from alembic.config import Config

        from tests.app import DefaultConfig
        from tests.app import audit as global_audit
        from tests.app import db as global_db
        from tests.utils import REPO_ROOT

        schema = "Audit-Log"
        table_name = "quoted_migration_article"
        temp_database = f"pga_quoted_migration_{uuid.uuid4().hex[:12]}"
        with global_db.engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as connection:
            connection.execute(sa.text(f'CREATE DATABASE "{temp_database}"'))
        local_app = Flask("quoted-migration")
        local_app.config["SQLALCHEMY_DATABASE_URI"] = (
            sa.engine.make_url(DefaultConfig.SQLALCHEMY_DATABASE_URI)
            .set(database=temp_database)
            .render_as_string(hide_password=False)
        )
        local_db = SQLAlchemy()
        local_audit = PostgreSQLAudit(schema_name=schema)

        class Base(local_db.Model):  # ty: ignore[unsupported-base]
            __abstract__ = True

        class QuotedMigrationArticle(Base, Audit):
            __tablename__ = table_name
            id: Mapped[int] = mapped_column(primary_key=True)
            name: Mapped[str | None]

        from flask_postgresql_audit.alembic import setup as alembic_setup

        original_entities = alembic_registry._entities.copy()
        original_blind_entities = list(alembic_setup._blind_entities)
        alembic_setup._blind_entities.clear()

        global_audit.remove_listeners()
        local_db.init_app(local_app)
        cfg_dir = tmp_path / "migrations"
        cfg_dir.mkdir()
        (cfg_dir / "versions").mkdir()
        shutil.copy(REPO_ROOT / "tests/migrations/alembic.ini", cfg_dir / "alembic.ini")
        shutil.copy(
            REPO_ROOT / "tests/migrations/script.py.mako",
            cfg_dir / "script.py.mako",
        )
        (cfg_dir / "env.py").write_text(
            """
from alembic import context
from flask_postgresql_audit.alembic import (
    chain_revision_directives,
    reorder_migration_ops,
)

target_metadata = context.config.attributes["target_metadata"]
connection = context.config.attributes["connection"]


def process_revision_directives(context, revision, directives):
    pass


ALLOWED_TABLES = {
    ("public", "quoted_migration_article"),
    ("Audit-Log", "pga_activity"),
    ("Audit-Log", "pga_transaction"),
    ("public", "local_alembic_version"),
}


def include_name(name, type_, parent_names):
    if type_ == "table":
        schema = parent_names.get("schema_name") or "public"
        return (schema, name) in ALLOWED_TABLES
    return True


context.configure(
    connection=connection,
    target_metadata=target_metadata,
    include_schemas=True,
    include_name=include_name,
    version_table="local_alembic_version",
    process_revision_directives=chain_revision_directives(
        reorder_migration_ops,
        process_revision_directives,
    ),
)
with context.begin_transaction():
    context.run_migrations()
"""
        )

        def run_alembic(
            name: str, *, rev_id: str = "1", message: str = "quoted schema"
        ) -> None:
            config = Config(cfg_dir / "alembic.ini")
            config.set_main_option("script_location", str(cfg_dir))
            config.set_main_option(
                "sqlalchemy.url", local_db.engine.url.render_as_string(False)
            )
            with local_db.engine.begin() as connection:
                config.attributes["connection"] = connection
                config.attributes["target_metadata"] = local_db.metadata
                if name == "revision":
                    command.revision(
                        config,
                        autogenerate=True,
                        rev_id=rev_id,
                        message=message,
                    )
                elif name == "upgrade":
                    command.upgrade(config, "head")
                elif name == "downgrade":
                    command.downgrade(config, "base")

        try:
            alembic_registry._entities.clear()
            local_audit.init_app(local_app, local_db)
            with local_app.app_context():
                run_alembic("revision")
                generated_path = next((cfg_dir / "versions").glob("1_*.py"))
                generated = generated_path.read_text()
                compile(generated, str(generated_path), "exec")
                assert "audit_log_get_table_relid" in generated

                run_alembic("upgrade")
                inspector = sa.inspect(local_db.engine)
                assert {"pga_activity", "pga_transaction"} <= set(
                    inspector.get_table_names(schema=schema)
                )
                assert table_name in inspector.get_table_names(schema="public")

                with local_db.engine.begin() as connection:
                    connection.execute(
                        sa.text(
                            'CREATE OR REPLACE FUNCTION "Audit-Log".get_setting('
                            "setting text, fallback text) RETURNS text AS $$ "
                            "SELECT coalesce(nullif(current_setting(setting, 't'), "
                            "''), fallback) || '' $$ LANGUAGE SQL"
                        )
                    )
                run_alembic("revision", rev_id="2", message="change function")
                generated_path = next((cfg_dir / "versions").glob("2_*.py"))
                generated = generated_path.read_text()
                compile(generated, str(generated_path), "exec")
                assert "audit_log_get_setting" in generated
                assert "audit-log_" not in generated

                run_alembic("upgrade")
                run_alembic("downgrade")
                inspector = sa.inspect(local_db.engine)
                assert schema not in inspector.get_schema_names()
                assert table_name not in inspector.get_table_names(schema="public")
        finally:
            local_audit.remove_listeners()
            global_audit.attach_listeners()
            alembic_registry._entities.clear()
            alembic_registry._entities.update(original_entities)
            alembic_setup._blind_entities[:] = original_blind_entities
            with local_app.app_context():
                local_db.engine.dispose()
            with global_db.engine.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as connection:
                connection.execute(
                    sa.text(f'DROP DATABASE IF EXISTS "{temp_database}" WITH (FORCE)')
                )


class TestAuditFunctionNamespace:
    @pytest.mark.parametrize(
        ("schema_name", "expected"),
        [
            ("Audit-Log", '"Audit-Log".some_function('),
            ("AuditLog", '"AuditLog".some_function('),
            ("user", '"user".some_function('),
        ],
    )
    def test_func_property_quotes_schema(self, schema_name, expected):
        audit = PostgreSQLAudit(schema_name=schema_name)
        statement = sa.select(audit.func.some_function(1)).compile(
            dialect=postgresql.dialect()
        )
        assert expected in str(statement)

    def test_public_func_property_stays_unquoted(self):
        audit = PostgreSQLAudit(schema_name="public")
        statement = sa.select(audit.func.some_function(1)).compile(
            dialect=postgresql.dialect()
        )
        assert "some_function(" in str(statement)
        assert '"public".some_function(' not in str(statement)

    def test_func_property_preserves_type_kwarg(self):
        audit = PostgreSQLAudit(schema_name="audit")
        expression = audit.func.jsonb_diff(1, 2, type_=postgresql.JSONB)
        assert isinstance(expression.type, postgresql.JSONB)
        assert isinstance(expression.comparator, postgresql.JSONB.Comparator)
        statement = sa.select(expression).compile(dialect=postgresql.dialect())
        assert "audit.jsonb_diff(" in str(statement)

        key_check = sa.select(expression.has_key("k")).compile(
            dialect=postgresql.dialect()
        )
        assert "?" in str(key_check)
        assert "->>" in str(
            sa.select(expression["k"].astext).compile(dialect=postgresql.dialect())
        )

    def test_func_property_keeps_unquoted_function_name(self):
        audit = PostgreSQLAudit(schema_name="audit")
        statement = sa.select(audit.func.MyFn(1)).compile(dialect=postgresql.dialect())
        assert "audit.MyFn(" in str(statement)

    def test_explicit_default_schema_skips_lookup(self):
        audit = PostgreSQLAudit(default_schema="tenant_default_override")
        assert audit._audit_schema_name() == "tenant_default_override"
        assert audit._resolve_default_schema() == "tenant_default_override"
