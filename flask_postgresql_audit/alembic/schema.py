import json

from alembic.autogenerate import renderers
from alembic.autogenerate.api import AutogenContext
from alembic.operations import MigrateOperation, Operations
from sqlalchemy import text

# Operations #


class SchemaOperation(MigrateOperation):
    def __init__(self, schema_name) -> None:
        self.schema_name = schema_name

    @classmethod
    def invoke_for_schema(cls, operations: Operations, schema_name: str):
        return operations.invoke(cls(schema_name))


@Operations.register_operation("create_schema", "invoke_for_schema")
class SchemaCreate(SchemaOperation):
    def reverse(self) -> MigrateOperation:
        return SchemaDrop(self.schema_name)

    def to_diff_tuple(self) -> tuple[str, str]:
        return ("create_schema", self.schema_name)


@Operations.register_operation("drop_schema", "invoke_for_schema")
class SchemaDrop(SchemaOperation):
    def __init__(self, schema_name, cascade: bool = False) -> None:
        super().__init__(schema_name)
        self.cascade = cascade

    @classmethod
    def invoke_for_schema(
        cls, operations: Operations, schema_name: str, cascade: bool = False
    ):
        return operations.invoke(cls(schema_name, cascade=cascade))

    def reverse(self) -> MigrateOperation:
        return SchemaCreate(self.schema_name)

    def to_diff_tuple(self) -> tuple[str, str]:
        return ("drop_schema", self.schema_name)


# Implementations #


def _quoted_schema_name(schema_name: str) -> str:
    return '"' + schema_name.replace('"', '""') + '"'


@Operations.implementation_for(SchemaCreate)
def create_schema(operations: Operations, operation: SchemaCreate):
    quoted = _quoted_schema_name(operation.schema_name)
    stmt = f"""
        CREATE SCHEMA {quoted};
        REVOKE ALL ON SCHEMA {quoted} FROM public;
    """
    operations.execute(text(stmt))


@Operations.implementation_for(SchemaDrop)
def drop_schema(operations: Operations, operation: SchemaDrop):
    cascade = " CASCADE" if operation.cascade else ""
    quoted = _quoted_schema_name(operation.schema_name)
    stmt = f"DROP SCHEMA {quoted}{cascade};"
    operations.execute(text(stmt))


# Render #


@renderers.dispatch_for(SchemaCreate)
def render_create_schema(autogen_context: AutogenContext, op: SchemaCreate) -> str:
    return f"op.create_schema({json.dumps(op.schema_name)})"


@renderers.dispatch_for(SchemaDrop)
def render_drop_schema(autogen_context: AutogenContext, op: SchemaDrop) -> str:
    if op.cascade:
        return f"op.drop_schema({json.dumps(op.schema_name)}, cascade=True)"
    return f"op.drop_schema({json.dumps(op.schema_name)})"
