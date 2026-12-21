from types import SimpleNamespace
from typing import Any, cast

import pytest
import sqlalchemy as sa
from alembic_utils.replaceable_entity import registry as alembic_registry
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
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
    quote_sql_literal,
)


class TestQuotedSchemaNames:
    @pytest.mark.parametrize(
        ("schema_name", "quoted"),
        [
            ("public", "public"),
            ("audit", "audit"),
            ("Audit", '"Audit"'),
            ("audit-log", '"audit-log"'),
            ('a"b', '"a""b"'),
        ],
    )
    def test_context_and_templates_quote_schema(self, schema_name, quoted):
        audit = PostgreSQLAudit(schema_name=schema_name)
        context = audit.context

        assert context["schema_name"] == schema_name
        assert context["schema_prefix"] == f"{quoted}."
        assert f"REVOKE ALL ON {quoted}.activity" in context["revoke_cmd"]
        assert context["activity_id_seq_literal"] == quote_sql_literal(
            f"{quoted}.pga_activity_id_seq"
        )

        rendered = load_template("create_activity.sql").substitute(**context)
        assert f"FUNCTION {quoted}.create_activity()" in rendered
        assert f"INSERT INTO {quoted}.pga_activity" in rendered
        assert f"nextval({context['activity_id_seq_literal']})" in rendered

        if '"' not in schema_name:
            function = entities.create_activity_factory(**context)
            create_sql = str(function.to_sql_statement_create())
            assert f'"{schema_name}"."create_activity"' in create_sql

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

    def test_excluded_columns_array_literal(self):
        assert postgres_array_literal([]) == "'{}'"
        assert postgres_array_literal(["secret"]) == "'{secret}'"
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
            assert (
                local_audit._resolve_table_schema(TenantArticle.__table__) == schema
            )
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

                rows = local_db.session.execute(
                    local_audit.fetch_activity(item)
                ).all()
                assert len(rows) == 1
                assert rows[0].verb == "insert"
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
                connection.execute(
                    sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
                )
                connection.execute(
                    sa.text(
                        f"DELETE FROM {prefix}pga_activity "
                        "WHERE schema_name = :schema"
                    ),
                    {"schema": schema},
                )
                for transaction_id in set(transaction_ids):
                    connection.execute(
                        sa.text(
                            f"DELETE FROM {prefix}pga_transaction WHERE id = :id"
                        ),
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

                rows = local_db.session.execute(
                    local_audit.fetch_activity(item)
                ).all()
                assert len(rows) == 1
                assert rows[0].verb == "insert"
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
                connection.execute(
                    sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
                )
