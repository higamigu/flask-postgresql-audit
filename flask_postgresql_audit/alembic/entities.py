import keyword
import re

from alembic_utils.pg_function import PGFunction
from alembic_utils.pg_trigger import PGTrigger

from ..utils import parse_template, quote_sql_literal

AUDIT_ENTITY_MARKER = "_pg_audit_entity"

AUDIT_FUNCTION_SIGNATURES = frozenset(
    {
        "create_activity()",
        "get_pk_values(relid oid, row_data jsonb)",
        "get_setting(setting text, fallback text)",
        "get_table_relid(tablename text)",
        "jsonb_array_subtract(arg1 jsonb, arg2 jsonb)",
        "jsonb_diff(arg1 jsonb, arg2 jsonb)",
        "jsonb_subtract(arg1 jsonb, arg2 jsonb)",
    }
)


def _safe_variable_name(entity) -> str:
    # Non-word characters are normalized to underscores; distinct schema
    # names such as Audit-Log and audit_log can therefore share a variable name.
    schema_name = re.sub(r"\W", "_", entity.schema.lower())
    object_name = re.sub(r"\W", "_", entity.signature.split("(", 1)[0].strip().lower())
    if isinstance(entity, PGTrigger):
        _, _, entity_name = entity.on_entity.lower().partition(".")
        entity_name = re.sub(r"\W", "_", entity_name)
        name = f"{schema_name}_{entity_name}_{object_name}"
    else:
        name = f"{schema_name}_{object_name}"
    if name and name[0].isdigit():
        name = f"_{name}"
    return name


def apply_safe_variable_name(entity):
    default_name = entity.to_variable_name()
    if (
        isinstance(default_name, str)
        and default_name.isidentifier()
        and not keyword.iskeyword(default_name)
    ):
        return entity
    entity.to_variable_name = lambda entity=entity: _safe_variable_name(entity)
    return entity


def _audit_entity(entity):
    """Mark entities created by this package so migration ops can recognize them."""
    setattr(entity, AUDIT_ENTITY_MARKER, True)
    return apply_safe_variable_name(entity)


def create_activity_factory(**context):
    context.setdefault(
        "activity_id_seq_literal",
        quote_sql_literal(f"{context.get('schema_prefix', '')}pga_activity_id_seq"),
    )
    sql = parse_template("create_activity.sql", **context)
    return _audit_entity(
        PGFunction(
            schema=context["schema_name"],
            signature="create_activity()",
            definition=sql["definition"],
        )
    )


def trigger_delete_factory(**context):
    sql = parse_template("audit_trigger_delete.sql", **context)
    return _audit_entity(
        PGTrigger(
            schema=context["table_schema"],
            signature="audit_trigger_delete",
            on_entity=f"{context['table_schema']}.{context['table_name']}",
            definition=sql["definition"],
        )
    )


def trigger_insert_factory(**context):
    sql = parse_template("audit_trigger_insert.sql", **context)
    return _audit_entity(
        PGTrigger(
            schema=context["table_schema"],
            signature="audit_trigger_insert",
            on_entity=f"{context['table_schema']}.{context['table_name']}",
            definition=sql["definition"],
        )
    )


def trigger_update_factory(**context):
    sql = parse_template("audit_trigger_update.sql", **context)
    return _audit_entity(
        PGTrigger(
            schema=context["table_schema"],
            signature="audit_trigger_update",
            on_entity=f"{context['table_schema']}.{context['table_name']}",
            definition=sql["definition"],
        )
    )


def get_pk_values(**context):
    sql = parse_template("get_pk_values.sql", **context)
    return _audit_entity(
        PGFunction(
            schema=context["schema_name"],
            signature="get_pk_values(relid oid, row_data jsonb)",
            definition=sql["definition"],
        )
    )


def get_table_relid(**context):
    sql = parse_template("get_table_relid.sql", **context)
    return _audit_entity(
        PGFunction(
            schema=context["schema_name"],
            signature="get_table_relid(tablename text)",
            definition=sql["definition"],
        )
    )


def get_setting_factory(**context):
    sql = parse_template("get_setting.sql", **context)
    return _audit_entity(
        PGFunction(
            schema=context["schema_name"],
            signature="get_setting(setting text, fallback text)",
            definition=sql["definition"],
        )
    )


def jsonb_subtract_factory(**context):
    context.setdefault("jsonb_subtract_join_type", "LEFT")
    sql = parse_template("jsonb_subtract.sql", **context)
    return _audit_entity(
        PGFunction(
            schema=context["schema_name"],
            signature="jsonb_subtract(arg1 jsonb, arg2 jsonb)",
            definition=sql["definition"],
        )
    )


def jsonb_array_subtract_factory(**context):
    sql = parse_template("jsonb_array_subtract.sql", **context)
    return _audit_entity(
        PGFunction(
            schema=context["schema_name"],
            signature="jsonb_array_subtract(arg1 jsonb, arg2 jsonb)",
            definition=sql["definition"],
        )
    )


def jsonb_diff_factory(**context):
    context.setdefault("jsonb_subtract_join_type", "LEFT")
    sql = parse_template("jsonb_diff.sql", **context)
    return _audit_entity(
        PGFunction(
            schema=context["schema_name"],
            signature="jsonb_diff(arg1 jsonb, arg2 jsonb)",
            definition=sql["definition"],
        )
    )
