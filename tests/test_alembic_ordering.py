from types import SimpleNamespace
from typing import Any, cast

import pytest
import sqlalchemy as sa
from alembic.operations import ops
from alembic_utils.pg_function import PGFunction
from alembic_utils.pg_trigger import PGTrigger
from alembic_utils.reversible_op import CreateOp, DropOp, ReplaceOp

from flask_postgresql_audit.alembic.schema import SchemaDrop, drop_schema
from flask_postgresql_audit.alembic.setup import (
    _checks_references,
    reorder_migration_ops,
)


def _audit_trigger(on_entity: str = "public.foo") -> PGTrigger:
    return PGTrigger(
        schema="public",
        signature="audit_trigger_insert",
        on_entity=on_entity,
        definition=(
            f"AFTER INSERT ON {on_entity} FOR EACH STATEMENT "
            "EXECUTE PROCEDURE public.create_activity()"
        ),
    )


def _user_function() -> PGFunction:
    return PGFunction(
        schema="public",
        signature="user_default()",
        definition="RETURNS text LANGUAGE SQL AS $$ SELECT 'x'::text $$",
    )


def _reorder(upgrade=None, downgrade=None):
    directive = SimpleNamespace(
        upgrade_ops=ops.UpgradeOps(ops=upgrade or []),
        downgrade_ops=ops.DowngradeOps(ops=downgrade or []),
        imports=set(),
    )
    reorder_migration_ops(None, None, [cast(Any, directive)])
    return directive


@pytest.mark.parametrize(
    ("definition", "expected"),
    [
        ("RETURNS text LANGUAGE sql AS $$ SELECT 'x' $$", True),
        ("RETURNS text AS $$ SELECT 'x' $$ LANGUAGE 'sql'", True),
        ("RETURNS TABLE(language text) LANGUAGE sql AS $$ SELECT 'x' $$", True),
        ("RETURNS TABLE(language text) LANGUAGE plpgsql AS $$ BEGIN END $$", False),
        ("RETURNS text AS $$ -- language sql $$ LANGUAGE plpgsql", False),
    ],
)
def test_postgresql_checks_only_the_references_of_sql_functions(definition, expected):
    function = PGFunction(schema="public", signature="f()", definition=definition)
    assert _checks_references(function) is expected


class TestReorderMigrationOps:
    def test_drop_table_upgrade_drops_triggers_before_table(self):
        trigger = _audit_trigger()

        directive = _reorder(
            upgrade=[ops.DropTableOp("foo"), DropOp(trigger)],
        )

        assert [type(op) for op in directive.upgrade_ops.ops] == [
            DropOp,
            ops.DropTableOp,
        ]

    def test_drop_table_downgrade_creates_table_before_triggers(self):
        trigger = _audit_trigger()

        directive = _reorder(
            downgrade=[
                CreateOp(trigger),
                ops.CreateTableOp("foo", [], schema="public"),
            ],
        )

        assert [type(op) for op in directive.downgrade_ops.ops] == [
            ops.CreateTableOp,
            CreateOp,
        ]

    def test_non_audit_pgfunction_keeps_its_position(self):
        user_func = _user_function()
        create_table = ops.CreateTableOp("foo", [], schema="public")

        directive = _reorder(
            upgrade=[CreateOp(user_func), create_table],
        )

        assert [type(op) for op in directive.upgrade_ops.ops] == [
            CreateOp,
            ops.CreateTableOp,
        ]
        assert directive.upgrade_ops.ops[0].target is user_func

    def test_schema_create_first_and_schema_drop_last(self):
        from flask_postgresql_audit.alembic.schema import SchemaCreate

        trigger = _audit_trigger()
        directive = _reorder(
            upgrade=[
                CreateOp(trigger),
                ops.CreateTableOp("foo", [], schema="audit"),
                SchemaCreate("audit"),
            ],
            downgrade=[
                SchemaDrop("audit"),
                DropOp(trigger),
                ops.DropTableOp("foo", schema="audit"),
            ],
        )

        assert isinstance(directive.upgrade_ops.ops[0], SchemaCreate)
        assert isinstance(directive.upgrade_ops.ops[-1], CreateOp)
        assert isinstance(directive.downgrade_ops.ops[0], DropOp)
        assert isinstance(directive.downgrade_ops.ops[-1], SchemaDrop)

    def test_audit_functions_precede_audit_triggers_after_tables(self):
        from flask_postgresql_audit.alembic import entities

        function = entities.create_activity_factory(
            schema_name="public",
            schema_prefix="public.",
            jsonb_subtract_join_type="LEFT",
        )
        trigger = _audit_trigger()
        directive = _reorder(
            upgrade=[
                CreateOp(trigger),
                CreateOp(function),
                ops.CreateTableOp("foo", [], schema="public"),
            ],
        )

        assert [type(op) for op in directive.upgrade_ops.ops] == [
            ops.CreateTableOp,
            CreateOp,
            CreateOp,
        ]
        assert isinstance(directive.upgrade_ops.ops[1].target, PGFunction)
        assert isinstance(directive.upgrade_ops.ops[2].target, PGTrigger)

    def test_replace_audit_entity_is_reordered(self):
        from flask_postgresql_audit.alembic import entities

        function = entities.create_activity_factory(
            schema_name="public",
            schema_prefix="public.",
            jsonb_subtract_join_type="LEFT",
        )
        directive = _reorder(
            upgrade=[
                ReplaceOp(function),
                ops.CreateTableOp("foo", [], schema="public"),
            ],
        )

        assert [type(op) for op in directive.upgrade_ops.ops] == [
            ops.CreateTableOp,
            ReplaceOp,
        ]

    def test_audit_function_drop_after_table_drop(self):
        from flask_postgresql_audit.alembic import entities

        function = entities.create_activity_factory(
            schema_name="public",
            schema_prefix="public.",
            jsonb_subtract_join_type="LEFT",
        )
        directive = _reorder(
            upgrade=[
                DropOp(function),
                ops.DropTableOp("foo", schema="public"),
            ],
        )

        assert [type(op) for op in directive.upgrade_ops.ops] == [
            ops.DropTableOp,
            DropOp,
        ]

    def test_create_activity_privilege_op_follows_audit_function(self):
        from flask_postgresql_audit.alembic import entities
        from flask_postgresql_audit.alembic.privileges import (
            RevokeCreateActivityExecuteOp,
        )

        function = entities.create_activity_factory(
            schema_name="public",
            schema_prefix="public.",
            jsonb_subtract_join_type="LEFT",
        )
        privilege = RevokeCreateActivityExecuteOp("public")
        directive = _reorder(
            upgrade=[privilege, CreateOp(function)],
        )

        assert [type(op) for op in directive.upgrade_ops.ops] == [
            CreateOp,
            RevokeCreateActivityExecuteOp,
        ]

    def test_create_activity_privilege_op_precedes_function_drop_on_downgrade(self):
        from flask_postgresql_audit.alembic import entities
        from flask_postgresql_audit.alembic.privileges import (
            RevokeCreateActivityExecuteOp,
        )

        function = entities.create_activity_factory(
            schema_name="public",
            schema_prefix="public.",
            jsonb_subtract_join_type="LEFT",
        )
        privilege = RevokeCreateActivityExecuteOp("public")
        directive = _reorder(
            downgrade=[DropOp(function), privilege],
        )

        assert [type(op) for op in directive.downgrade_ops.ops] == [
            RevokeCreateActivityExecuteOp,
            DropOp,
        ]


class TestSchemaDrop:
    def test_drop_schema_does_not_cascade(self):
        statements = []
        fake_operations = SimpleNamespace(execute=statements.append)

        drop_schema(cast(Any, fake_operations), SchemaDrop("audit"))

        assert len(statements) == 1
        assert "CASCADE" not in str(statements[0])
        assert "DROP SCHEMA" in str(statements[0])

    def test_drop_schema_can_opt_in_to_cascade(self):
        statements = []
        fake_operations = SimpleNamespace(execute=statements.append)

        drop_schema(cast(Any, fake_operations), SchemaDrop("audit", cascade=True))

        assert len(statements) == 1
        assert "DROP SCHEMA" in str(statements[0])
        assert "CASCADE" in str(statements[0])


class TestAuditEntityDetection:
    def test_audit_function_fallback_respects_schema(self, monkeypatch):
        from flask_postgresql_audit.alembic import setup as setup_module

        monkeypatch.setattr(setup_module, "_audit_schemas", {"audit"})
        user_func = PGFunction(
            schema="public",
            signature="jsonb_diff(arg1 jsonb, arg2 jsonb)",
            definition="RETURNS jsonb LANGUAGE SQL AS $$ SELECT '{}'::jsonb $$",
        )
        create_table = ops.CreateTableOp("foo", [], schema="public")

        directive = _reorder(
            upgrade=[CreateOp(user_func), create_table],
        )

        assert [type(op) for op in directive.upgrade_ops.ops] == [
            CreateOp,
            ops.CreateTableOp,
        ]
        assert directive.upgrade_ops.ops[0].target is user_func

    def test_audit_function_fallback_reorders_matching_schema(self, monkeypatch):
        from flask_postgresql_audit.alembic import setup as setup_module

        monkeypatch.setattr(setup_module, "_audit_schemas", {"audit"})
        audit_func = PGFunction(
            schema="audit",
            signature="jsonb_diff(arg1 jsonb, arg2 jsonb)",
            definition="RETURNS jsonb LANGUAGE SQL AS $$ SELECT '{}'::jsonb $$",
        )
        create_table = ops.CreateTableOp("foo", [], schema="audit")

        directive = _reorder(
            upgrade=[CreateOp(audit_func), create_table],
        )

        assert [type(op) for op in directive.upgrade_ops.ops] == [
            ops.CreateTableOp,
            CreateOp,
        ]
        assert directive.upgrade_ops.ops[1].target is audit_func


class TestXid8RenderItem:
    def _context(self, opts=None):
        from alembic.autogenerate.api import AutogenContext
        from alembic.migration import MigrationContext

        base_opts = {
            "alembic_module_prefix": "op.",
            "sqlalchemy_module_prefix": "sa.",
            "user_module_prefix": None,
        }
        base_opts.update(opts or {})
        return AutogenContext(
            MigrationContext.configure(dialect_name="postgresql"),
            opts=base_opts,
        )

    def test_wrapper_adds_import_without_reorder_hook(self):
        from alembic.autogenerate import render

        from flask_postgresql_audit.alembic.setup import _install_render_item
        from flask_postgresql_audit.types import XID8

        context = self._context()
        _install_render_item(context)

        rendered = render._repr_type(XID8(), context)

        assert rendered == "flask_postgresql_audit.types.XID8()"
        assert "import flask_postgresql_audit.types" in context.imports

    def test_wrapper_preserves_existing_render_item(self):
        from alembic.autogenerate import render

        from flask_postgresql_audit.alembic.setup import _install_render_item
        from flask_postgresql_audit.types import XID8

        calls = []

        def user_render_item(type_, obj, context):
            calls.append((type_, obj))
            return False

        context = self._context({"render_item": user_render_item})
        _install_render_item(context)

        rendered = render._repr_type(XID8(), context)

        assert rendered == "flask_postgresql_audit.types.XID8()"
        assert len(calls) == 1
        assert calls[0][0] == "type"
        assert isinstance(calls[0][1], XID8)
        assert "import flask_postgresql_audit.types" in context.imports

    def test_wrapper_overrides_custom_user_module_prefix(self):
        from alembic.autogenerate import render

        from flask_postgresql_audit.alembic.setup import _install_render_item
        from flask_postgresql_audit.types import XID8

        context = self._context({"user_module_prefix": "custom."})
        _install_render_item(context)

        rendered = render._repr_type(XID8(), context)

        assert rendered == "flask_postgresql_audit.types.XID8()"
        assert "import flask_postgresql_audit.types" in context.imports


@pytest.mark.usefixtures("test_client")
def test_dropping_audited_table_ops_apply_and_reverse_on_database():
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from tests.app import audit, db

    schema = "public"
    table_name = "pga_ordering_probe"
    prefix = audit.context["schema_prefix"]
    trigger = PGTrigger(
        schema=schema,
        signature="audit_trigger_insert",
        on_entity=f"{schema}.{table_name}",
        definition=(
            f"AFTER INSERT ON {schema}.{table_name} FOR EACH ROW "
            f"EXECUTE PROCEDURE {prefix}create_activity()"
        ),
    )
    create_table = ops.CreateTableOp(
        table_name,
        [sa.Column("id", sa.Integer, primary_key=True), sa.Column("name", sa.Text)],
        schema=schema,
    )

    connection = db.session.connection()
    connection.execute(sa.text(f"DROP TABLE IF EXISTS {schema}.{table_name} CASCADE"))
    connection.execute(
        sa.text(f"CREATE TABLE {schema}.{table_name} (id integer PRIMARY KEY)")
    )
    connection.execute(trigger.to_sql_statement_create())

    directive = cast(
        Any,
        SimpleNamespace(
            upgrade_ops=ops.UpgradeOps(
                ops=[
                    ops.DropTableOp(table_name, schema=schema),
                    DropOp(trigger),
                ]
            ),
            downgrade_ops=ops.DowngradeOps(ops=[CreateOp(trigger), create_table]),
            imports=set(),
        ),
    )
    reorder_migration_ops(None, None, [directive])

    operations = Operations(MigrationContext.configure(connection))
    for operation in directive.upgrade_ops.ops:
        operations.invoke(operation)

    inspector = sa.inspect(connection)
    assert table_name not in inspector.get_table_names(schema=schema)

    for operation in directive.downgrade_ops.ops:
        operations.invoke(operation)

    inspector = sa.inspect(connection)
    assert table_name in inspector.get_table_names(schema=schema)
    trigger_count = connection.scalar(
        sa.text(
            """
            SELECT count(*) FROM pg_trigger
            WHERE tgname = 'audit_trigger_insert'
              AND tgrelid = to_regclass(:table_name)
            """
        ),
        {"table_name": f"{schema}.{table_name}"},
    )
    assert trigger_count == 1

    connection.execute(sa.text(f"DROP TABLE IF EXISTS {schema}.{table_name} CASCADE"))


@pytest.mark.usefixtures("test_client")
def test_get_pk_values_upgrade_and_downgrade_reorders_composite_keys(
    alembic_config_path,
):
    from tests.app import audit, db
    from tests.utils import downgrade, revision, upgrade

    prefix = audit.context["schema_prefix"]
    with db.engine.begin() as connection:
        connection.execute(
            sa.text(
                f"CREATE OR REPLACE FUNCTION {prefix}get_pk_values("
                "relid oid, row_data jsonb) RETURNS jsonb AS $$\n"
                "    DECLARE\n"
                "        pk_columns text [];\n"
                "        pk_values jsonb;\n"
                "    BEGIN\n"
                "        SELECT array_agg(a.attname ORDER BY a.attnum) INTO pk_columns\n"
                "        FROM pg_catalog.pg_index AS i\n"
                "            JOIN pg_catalog.pg_attribute AS a ON a.attrelid = i.indrelid\n"
                "                AND a.attnum = ANY(i.indkey)\n"
                "        WHERE i.indrelid = relid\n"
                "            AND i.indisprimary;\n\n"
                "        IF pk_columns IS NULL THEN\n"
                "            RETURN '[]'::jsonb;\n"
                "        END IF;\n\n"
                "        SELECT jsonb_agg(row_data->>col) INTO pk_values\n"
                "        FROM unnest(pk_columns) AS col;\n\n"
                "        RETURN pk_values;\n"
                "    END;\n"
                "$$ LANGUAGE plpgsql"
            )
        )

    def function_definition() -> str:
        schema = audit.context["schema_name"]
        with db.engine.connect() as connection:
            definition = connection.scalar(
                sa.text(
                    """
                    SELECT pg_get_functiondef(p.oid)
                    FROM pg_proc AS p
                    JOIN pg_namespace AS n ON n.oid = p.pronamespace
                    WHERE p.proname = 'get_pk_values'
                      AND n.nspname = :schema
                    """
                ),
                {"schema": schema},
            )
        assert definition is not None
        return definition

    try:
        revision(
            db.engine,
            alembic_config_path,
            autogenerate=True,
            rev_id="2",
            message="pk order",
        )
        generated_path = next((alembic_config_path / "versions").glob("2_*.py"))
        generated = generated_path.read_text()
        assert "get_pk_values" in generated
        assert "ORDER BY a.attname" in generated

        upgrade(db.engine, alembic_config_path, revision="head")
        assert "ORDER BY a.attname" in function_definition()

        downgrade(db.engine, alembic_config_path, revision="1")
        assert "ORDER BY a.attnum" in function_definition()

        # Leave the database consistent with the current model metadata again.
        upgrade(db.engine, alembic_config_path, revision="head")
        assert "ORDER BY a.attname" in function_definition()
    finally:
        for revision_file in (alembic_config_path / "versions").glob("2_*.py"):
            revision_file.unlink()
        from flask_postgresql_audit.alembic import entities

        try:
            with db.engine.begin() as connection:
                for statement in entities.get_pk_values(
                    **audit.context
                ).to_sql_statement_create_or_replace():
                    connection.execute(statement)
        finally:
            with db.engine.begin() as connection:
                connection.execute(
                    sa.text("UPDATE alembic_version SET version_num = '1'")
                )


def test_drop_activity_fk_is_ordered_after_triggers():
    """Dropping pga_activity_transaction_id_fkey must run after trigger creation
    so 1.4.x -> 1.5.0 upgrades do not deadlock with concurrent audited writes."""
    drop_fk = ops.ModifyTableOps(
        "pga_activity",
        ops=[
            ops.DropConstraintOp(
                "pga_activity_transaction_id_fkey",
                "pga_activity",
                type_="foreignkey",
            )
        ],
    )
    add_col_and_drop_fk = ops.ModifyTableOps(
        "pga_activity",
        ops=[
            ops.AddColumnOp("pga_activity", sa.Column("note", sa.Text)),
            ops.DropConstraintOp(
                "pga_activity_transaction_id_fkey",
                "pga_activity",
                type_="foreignkey",
            ),
        ],
    )
    func = PGFunction(
        schema="public",
        signature="create_activity()",
        definition="RETURNS TRIGGER AS $$ BEGIN RETURN NULL; END; $$ LANGUAGE plpgsql",
    )
    trigger = PGTrigger(
        schema="public",
        signature="audit_trigger_truncate",
        on_entity="public.article",
        definition=(
            "AFTER TRUNCATE ON public.article FOR EACH STATEMENT "
            "EXECUTE FUNCTION public.create_activity()"
        ),
    )

    for modify_op in (drop_fk, add_col_and_drop_fk):
        directive = cast(
            Any,
            SimpleNamespace(
                upgrade_ops=ops.UpgradeOps(
                    ops=[modify_op, ReplaceOp(func), CreateOp(trigger)]
                ),
                downgrade_ops=ops.DowngradeOps(ops=[]),
                imports=set(),
            ),
        )
        reorder_migration_ops(None, None, [directive])
        ordered = directive.upgrade_ops.ops
        trigger_idx = next(i for i, o in enumerate(ordered) if isinstance(o, CreateOp))
        fk_drop = ordered[-1]
        assert len(ordered) - 1 > trigger_idx
        assert isinstance(fk_drop, ops.ExecuteSQLOp)
        # In one statement, because AUTOCOMMIT mode ends a lock with its statement.
        assert (
            fk_drop.sqltext == "DO $$ BEGIN LOCK TABLE pga_transaction, pga_activity "
            "IN ACCESS EXCLUSIVE MODE; ALTER TABLE pga_activity DROP CONSTRAINT "
            "pga_activity_transaction_id_fkey; END $$"
        )

    # Custom/quoted schema gets properly quoted table names in LOCK TABLE.
    quoted_drop_fk = ops.ModifyTableOps(
        "pga_activity",
        ops=[
            ops.DropConstraintOp(
                "pga_activity_transaction_id_fkey",
                "pga_activity",
                type_="foreignkey",
                schema="Audit-Log",
            )
        ],
        schema="Audit-Log",
    )
    quoted_directive = cast(
        Any,
        SimpleNamespace(
            upgrade_ops=ops.UpgradeOps(ops=[quoted_drop_fk]),
            downgrade_ops=ops.DowngradeOps(ops=[]),
            imports=set(),
        ),
    )
    reorder_migration_ops(None, None, [quoted_directive])
    q_ordered = quoted_directive.upgrade_ops.ops
    assert [op.sqltext for op in q_ordered] == [
        (
            'DO $$ BEGIN LOCK TABLE "Audit-Log".pga_transaction, '
            '"Audit-Log".pga_activity IN ACCESS EXCLUSIVE MODE; '
            'ALTER TABLE "Audit-Log".pga_activity DROP CONSTRAINT '
            "pga_activity_transaction_id_fkey; END $$"
        )
    ]

    # Creating the pga_activity -> pga_transaction FK also runs after triggers
    # (and splits from unrelated pga_activity ops) and uses ACCESS EXCLUSIVE lock.
    create_fk = ops.ModifyTableOps(
        "pga_activity",
        ops=[
            ops.CreateForeignKeyOp(
                "pga_activity_transaction_id_fkey",
                "pga_activity",
                "pga_transaction",
                ["transaction_id"],
                ["id"],
            )
        ],
    )
    add_col_and_create_fk = ops.ModifyTableOps(
        "pga_activity",
        ops=[
            ops.AddColumnOp("pga_activity", sa.Column("note", sa.Text)),
            ops.CreateForeignKeyOp(
                "pga_activity_transaction_id_fkey",
                "pga_activity",
                "pga_transaction",
                ["transaction_id"],
                ["id"],
            ),
        ],
    )
    for fk_op in (create_fk, add_col_and_create_fk):
        create_directive = cast(
            Any,
            SimpleNamespace(
                upgrade_ops=ops.UpgradeOps(ops=[fk_op, CreateOp(trigger)]),
                downgrade_ops=ops.DowngradeOps(ops=[]),
                imports=set(),
            ),
        )
        reorder_migration_ops(None, None, [create_directive])
        c_ordered = create_directive.upgrade_ops.ops
        c_trigger_idx = next(
            i for i, o in enumerate(c_ordered) if isinstance(o, CreateOp)
        )
        c_fk = c_ordered[-1]
        assert len(c_ordered) - 1 > c_trigger_idx
        assert isinstance(c_fk, ops.ExecuteSQLOp)
        assert (
            c_fk.sqltext == "DO $$ BEGIN LOCK TABLE pga_transaction, pga_activity "
            "IN ACCESS EXCLUSIVE MODE; ALTER TABLE pga_activity ADD CONSTRAINT "
            "pga_activity_transaction_id_fkey FOREIGN KEY(transaction_id) "
            "REFERENCES pga_transaction (id); END $$"
        )


def test_drop_activity_fk_stays_before_drop_table():
    """When pga_activity itself is dropped, its FK drop must stay before DropTableOp."""
    drop_fk = ops.ModifyTableOps(
        "pga_activity",
        ops=[
            ops.DropConstraintOp(
                "pga_activity_transaction_id_fkey",
                "pga_activity",
                type_="foreignkey",
            )
        ],
    )
    drop_table = ops.DropTableOp("pga_activity")
    directive = cast(
        Any,
        SimpleNamespace(
            upgrade_ops=ops.UpgradeOps(ops=[drop_fk, drop_table]),
            downgrade_ops=ops.DowngradeOps(ops=[]),
            imports=set(),
        ),
    )
    reorder_migration_ops(None, None, [directive])
    ordered = directive.upgrade_ops.ops
    assert ordered.index(drop_fk) < ordered.index(drop_table)


def test_pga_transaction_column_add_and_drop_ordering_around_triggers_and_function():
    """1.4.x -> 1.5.0 adds extra_data to pga_transaction AFTER triggers and BEFORE
    ReplaceOp(create_activity); downgrade reverts create_activity BEFORE dropping it."""
    from alembic_utils.reversible_op import RevertOp

    add_extra = ops.ModifyTableOps(
        "pga_transaction",
        ops=[ops.AddColumnOp("pga_transaction", sa.Column("extra_data", sa.JSON))],
    )
    drop_extra = ops.ModifyTableOps(
        "pga_transaction",
        ops=[ops.DropColumnOp("pga_transaction", "extra_data")],
    )
    drop_fk = ops.ModifyTableOps(
        "pga_activity",
        ops=[
            ops.DropConstraintOp(
                "pga_activity_transaction_id_fkey",
                "pga_activity",
                type_="foreignkey",
            )
        ],
    )
    create_fk = ops.ModifyTableOps(
        "pga_activity",
        ops=[
            ops.CreateForeignKeyOp(
                "pga_activity_transaction_id_fkey",
                "pga_activity",
                "pga_transaction",
                ["transaction_id"],
                ["id"],
            )
        ],
    )
    func = PGFunction(
        schema="public",
        signature="create_activity()",
        definition="RETURNS TRIGGER AS $$ BEGIN RETURN NULL; END; $$ LANGUAGE plpgsql",
    )
    trigger = PGTrigger(
        schema="public",
        signature="audit_trigger_truncate",
        on_entity="public.article",
        definition=(
            "AFTER TRUNCATE ON public.article FOR EACH STATEMENT "
            "EXECUTE FUNCTION public.create_activity()"
        ),
    )

    directive = _reorder(
        upgrade=[add_extra, drop_fk, ReplaceOp(func), CreateOp(trigger)],
        downgrade=[drop_extra, create_fk, RevertOp(func), DropOp(trigger)],
    )
    up = directive.upgrade_ops.ops
    assert up.index(next(o for o in up if isinstance(o, CreateOp))) < up.index(
        add_extra
    )
    assert up.index(add_extra) < up.index(
        next(o for o in up if isinstance(o, ReplaceOp))
    )
    # The foreign key changes last, together with the lock.
    assert isinstance(up[-1], ops.ExecuteSQLOp)
    assert "DROP CONSTRAINT pga_activity_transaction_id_fkey" in up[-1].sqltext

    down = directive.downgrade_ops.ops
    assert down.index(next(o for o in down if isinstance(o, DropOp))) < down.index(
        next(o for o in down if isinstance(o, RevertOp))
    )
    assert down.index(next(o for o in down if isinstance(o, RevertOp))) < down.index(
        drop_extra
    )
    assert isinstance(down[-1], ops.ExecuteSQLOp)
    assert "ADD CONSTRAINT pga_activity_transaction_id_fkey" in down[-1].sqltext


def _downgrade_db_to_1_4_layout(project: Any, prefix: str, tables: tuple[str, ...]):
    """Put a fresh 1.5.0 migration_project DB into the real 1.4.x layout:
    no extra_data column, 1.4.x create_activity(), activity FK present, no truncate."""
    project.execute(f"ALTER TABLE {prefix}pga_transaction DROP COLUMN extra_data")
    project.execute(
        f"""
        CREATE OR REPLACE FUNCTION {prefix}create_activity() RETURNS trigger AS $$
        DECLARE
            _tx_id bigint;
            _actor text := nullif(current_setting('flask_pga.actor_id', true), '');
            _src text := coalesce(nullif(current_setting('flask_pga.source', true), ''), 'trigger');
        BEGIN
            INSERT INTO {prefix}pga_transaction(native_transaction_id, issued_at, actor_id, source)
            VALUES (pg_current_xact_id(), statement_timestamp() AT TIME ZONE 'UTC', _actor, _src)
            RETURNING id INTO _tx_id;
            IF TG_OP = 'UPDATE' THEN
                INSERT INTO {prefix}pga_activity(schema_name, table_name, relid, issued_at,
                    native_transaction_id, verb, row_key, old_data, changed_data, transaction_id)
                SELECT TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_RELID,
                    statement_timestamp() AT TIME ZONE 'UTC', pg_current_xact_id(),
                    'update', jsonb_build_array(n.id::text), to_jsonb(o.*), to_jsonb(n.*), _tx_id
                FROM new_table AS n JOIN old_table AS o ON o.id = n.id;
            ELSIF TG_OP = 'INSERT' THEN
                INSERT INTO {prefix}pga_activity(schema_name, table_name, relid, issued_at,
                    native_transaction_id, verb, row_key, old_data, changed_data, transaction_id)
                SELECT TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_RELID,
                    statement_timestamp() AT TIME ZONE 'UTC', pg_current_xact_id(),
                    'insert', jsonb_build_array(n.id::text), '{{}}'::jsonb, to_jsonb(n.*), _tx_id
                FROM new_table AS n;
            END IF;
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        """
    )
    project.execute(
        f"ALTER TABLE {prefix}pga_activity "
        "ADD CONSTRAINT pga_activity_transaction_id_fkey "
        f"FOREIGN KEY (transaction_id) REFERENCES {prefix}pga_transaction (id)"
    )
    for table in tables:
        project.execute(f"DROP TRIGGER audit_trigger_truncate ON {table}")


def test_upgrade_dropping_activity_fk_does_not_deadlock_under_live_writes(tmp_path):
    """Upgrading from a 1.4.x layout (FK present, no truncate trigger) to 1.5.0
    must not deadlock against concurrent audited writes — including writes to an
    opted-out (truncate=False) table and an FK-drop-only migration."""
    import concurrent.futures
    import threading
    from typing import ClassVar

    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.orm import Mapped, Session, mapped_column

    from flask_postgresql_audit import Audit, PostgreSQLAudit
    from tests.app import audit as global_audit
    from tests.migration_project import migration_project

    local_audit = PostgreSQLAudit(
        schema_name=global_audit.schema_name,
        actor_id_getter=lambda: "writer",
        transaction_fk=False,
    )
    with migration_project(tmp_path / "m", local_audit) as project:

        class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
            __tablename__ = "live_mig_item"
            id: Mapped[int] = mapped_column(primary_key=True)
            name: Mapped[str]

        class OptOutItem(project.db.Model, Audit):  # ty: ignore[unsupported-base]
            __tablename__ = "live_mig_optout"
            __audit_args__: ClassVar[dict[str, Any]] = {"truncate": False}
            id: Mapped[int] = mapped_column(primary_key=True)
            name: Mapped[str]

        project.init_audit()
        project.revision("1")
        project.upgrade()

        # Put DB into real 1.4.x state: no extra_data column, 1.4.x function,
        # FK present, and no audit_trigger_truncate.
        prefix = local_audit.context["schema_prefix"]
        _downgrade_db_to_1_4_layout(project, prefix, ("live_mig_item",))
        project.execute("INSERT INTO live_mig_item (id, name) VALUES (1, 'init')")
        project.execute("INSERT INTO live_mig_optout (id, name) VALUES (1, 'init')")

        # Generate the 1.4.x -> 1.5.0 upgrade revision.
        rev2_src = project.revision("2")
        assert "extra_data" in rev2_src

        engine = project.db.engine

        def run_under_writers(tables: tuple[str, ...]) -> None:
            started = threading.Event()
            stop = threading.Event()
            errors: list[Exception] = []

            def writer(idx: int) -> None:
                table = tables[idx % len(tables)]
                counter = 0
                while not stop.is_set():
                    try:
                        with Session(engine) as s:
                            s.execute(
                                sa.text(f"UPDATE {table} SET name = :n WHERE id = 1"),
                                {"n": f"w{idx}-{counter}"},
                            )
                            s.commit()
                        started.set()
                        counter += 1
                    except SQLAlchemyError as exc:
                        errors.append(exc)
                        return

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
                futures = [executor.submit(writer, i) for i in range(4)]
                started.wait(timeout=5)
                try:
                    project.upgrade()
                finally:
                    stop.set()
                for fut in futures:
                    fut.result()

            assert errors == []

        # Scenario 1: 1.4.x -> 1.5.0 upgrade with concurrent writers on both the
        # regular audited table and the truncate=False opted-out table.
        run_under_writers(("live_mig_item", "live_mig_optout"))
        project.downgrade("1")
        project.upgrade()

        # Scenario 2: FK-drop-only migration (no trigger creation at all) under
        # live single-table writers.
        project.execute(
            f"ALTER TABLE {prefix}pga_activity "
            "ADD CONSTRAINT pga_activity_transaction_id_fkey "
            f"FOREIGN KEY (transaction_id) REFERENCES {prefix}pga_transaction (id)"
        )
        rev3_src = project.revision("3")
        assert "LOCK TABLE" in rev3_src
        assert "audit_trigger_truncate" not in rev3_src
        run_under_writers(("live_mig_optout",))
        project.downgrade("2")


def test_upgrade_dropping_activity_fk_works_in_autocommit(tmp_path):
    """The generated 1.4.x -> 1.5.0 upgrade must succeed on an AUTOCOMMIT engine."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy.orm import Mapped, mapped_column

    from flask_postgresql_audit import Audit, PostgreSQLAudit
    from tests.app import audit as global_audit
    from tests.migration_project import migration_project

    local_audit = PostgreSQLAudit(
        schema_name=global_audit.schema_name,
        transaction_fk=False,
    )
    with migration_project(tmp_path / "m", local_audit) as project:

        class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
            __tablename__ = "autocommit_mig_item"
            id: Mapped[int] = mapped_column(primary_key=True)
            name: Mapped[str]

        project.init_audit()
        project.revision("1")
        project.upgrade()

        prefix = local_audit.context["schema_prefix"]
        _downgrade_db_to_1_4_layout(project, prefix, ("autocommit_mig_item",))
        rev2_src = project.revision("2")
        assert "extra_data" in rev2_src

        autocommit_engine = project.db.engine.execution_options(
            isolation_level="AUTOCOMMIT"
        )
        with autocommit_engine.connect() as conn:
            cfg = Config()
            cfg.set_main_option("script_location", str(project.directory))
            cfg.attributes["connection"] = conn
            cfg.attributes["target_metadata"] = project.db.metadata
            cfg.attributes["include_schemas"] = project.include_schemas
            cfg.attributes["include_name"] = project._include_name
            command.upgrade(cfg, "head")
            command.downgrade(cfg, "1")
            command.upgrade(cfg, "head")

        schema = local_audit.schema_name or "public"
        assert (
            sa.inspect(project.db.engine).get_foreign_keys(
                "pga_activity", schema=schema
            )
            == []
        )
