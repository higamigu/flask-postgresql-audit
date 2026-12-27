import keyword
import re

from alembic_utils.pg_function import PGFunction
from alembic_utils.pg_trigger import PGTrigger

from ..utils import parse_template, quote_sql_literal
from .trigger import (
    QuotedPGTrigger,
    _has_colon_argument,
    quoted_table_name,
    requires_quoted_trigger,
)

AUDIT_ENTITY_MARKER = "_pg_audit_entity"

AUDIT_FUNCTION_SIGNATURES = frozenset(
    {
        "audit_columns_to_jsonb(row_data record, table_row anyelement)",
        "audit_row_to_jsonb(row_data record, relid oid)",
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
    sql = parse_template("create_activity.sql", **context)
    return _audit_entity(
        PGFunction(
            schema=context["schema_name"],
            signature="create_activity()",
            definition=sql["definition"],
        )
    )


def audit_columns_to_jsonb_factory(**context):
    sql = parse_template("audit_columns_to_jsonb.sql", **context)
    return _audit_entity(
        PGFunction(
            schema=context["schema_name"],
            signature="audit_columns_to_jsonb(row_data record, table_row anyelement)",
            definition=sql["definition"],
        )
    )


def audit_row_to_jsonb_factory(**context):
    context["audit_columns_to_jsonb_literal"] = quote_sql_literal(
        f"{context['schema_prefix']}audit_columns_to_jsonb"
    )
    sql = parse_template("audit_row_to_jsonb.sql", **context)
    return _audit_entity(
        PGFunction(
            schema=context["schema_name"],
            signature="audit_row_to_jsonb(row_data record, relid oid)",
            definition=sql["definition"],
        )
    )


def _trigger_entity(signature: str, **context):
    schema, table = context["table_schema"], context["table_name"]
    quote_table = requires_quoted_trigger(schema, table)
    if quote_table:
        context["table_name"] = quoted_table_name(schema, table)
    context.setdefault(
        "trigger_when",
        f"WHEN ({context['schema_prefix']}get_setting('flask_pga.enable_audit', 'true')::bool)\n",
    )
    sql = parse_template(f"{signature}.sql", **context)
    trigger_class = PGTrigger
    if quote_table or _has_colon_argument(sql["definition"]):
        trigger_class = QuotedPGTrigger
    return _audit_entity(
        trigger_class(
            schema=schema,
            signature=signature,
            on_entity=f"{schema}.{table}",
            definition=sql["definition"],
        )
    )


def trigger_delete_factory(**context):
    return _trigger_entity("audit_trigger_delete", **context)


def trigger_insert_factory(**context):
    return _trigger_entity("audit_trigger_insert", **context)


def trigger_update_factory(**context):
    return _trigger_entity("audit_trigger_update", **context)


def trigger_truncate_factory(**context):
    return _trigger_entity("audit_trigger_truncate", **context)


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
