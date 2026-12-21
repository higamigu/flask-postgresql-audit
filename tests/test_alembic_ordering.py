from types import SimpleNamespace
from typing import Any, cast

from alembic.operations import ops
from alembic_utils.pg_function import PGFunction
from alembic_utils.pg_trigger import PGTrigger
from alembic_utils.reversible_op import CreateOp, DropOp, ReplaceOp

from flask_postgresql_audit.alembic.schema import SchemaDrop, drop_schema
from flask_postgresql_audit.alembic.setup import reorder_migration_ops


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


class TestSchemaDrop:
    def test_drop_schema_does_not_cascade(self):
        statements = []
        fake_operations = SimpleNamespace(execute=statements.append)

        drop_schema(cast(Any, fake_operations), SchemaDrop("audit"))

        assert len(statements) == 1
        assert "CASCADE" not in str(statements[0])
        assert "DROP SCHEMA" in str(statements[0])
