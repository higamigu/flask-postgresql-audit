import json

import pytest
import sqlalchemy as sa
from sqlalchemy import text

from .app import audit, db

JSONB_SUBTRACT = "SELECT {schema}jsonb_subtract((:new)::jsonb, (:old)::jsonb)"


@pytest.mark.parametrize(
    ("old", "new", "result"),
    (
        ({}, {}, {}),
        ({"age": 13}, {"age": 14}, {"age": 14}),
        ({"name": "Someone"}, {"name": "Someone"}, {}),
        ({"name": "Someone"}, {"name": "Else"}, {"name": "Else"}),
        ({"ids": [1, 2, 3]}, {"ids": [1, 2]}, {"ids": [1, 2]}),
        ({"ids": [1, 2]}, {"ids": []}, {"ids": []}),
        ({"ids": [1, 2]}, {"ids": [1, 2, 3]}, {"ids": [1, 2, 3]}),
        ({"ids": {}}, {"ids": None}, {"ids": None}),
        ({"ids": None}, {"ids": {}}, {"ids": {}}),
        ({"name": "Someone", "age": 15}, {"name": "Else", "age": 15}, {"name": "Else"}),
    ),
)
def test_jsonb_subtract(test_client, old, new, result):
    assert (
        db.session.scalar(
            text(JSONB_SUBTRACT.format(schema=audit.context["schema_prefix"])),
            {"old": json.dumps(old), "new": json.dumps(new)},
        )
        == result
    )


JSONB_ARRAY_SUBTRACT = (
    "SELECT {schema}jsonb_array_subtract((:arg1)::jsonb, (:arg2)::jsonb)"
)


@pytest.mark.parametrize(
    ("arg1", "arg2", "result"),
    (
        ([1, 2, 3], [2], [1, 3]),
        ([1, 2, 3], [1, 2, 3], []),
        ([1, 2, 3], [4, 5], [1, 2, 3]),
        (["a", "b", "c"], ["b"], ["a", "c"]),
        ([], [1, 2], []),
        ([1, 2], [], [1, 2]),
        ([1, 2, 2, 3], [2], [1, 3]),
        ([{"a": 1}, {"b": 2}], [{"a": 1}], [{"b": 2}]),
        ([1, 2, 3], 2, [1, 3]),
        ([1, 2, 3], None, [1, 2, 3]),
        ([1, 2], {"a": 1}, [1, 2]),
        ({"a": 1}, [1, 2], {"a": 1}),
    ),
)
def test_jsonb_array_subtract(test_client, arg1, arg2, result):
    assert (
        db.session.scalar(
            text(JSONB_ARRAY_SUBTRACT.format(schema=audit.context["schema_prefix"])),
            {"arg1": json.dumps(arg1), "arg2": json.dumps(arg2)},
        )
        == result
    )


def test_get_table_relid_is_stable(test_client):
    schema = audit.context["schema_name"]
    volatility = db.session.scalar(
        text(
            """
            SELECT p.provolatile
            FROM pg_proc AS p
            JOIN pg_namespace AS n ON n.oid = p.pronamespace
            WHERE p.proname = 'get_table_relid'
              AND n.nspname = :schema
            """
        ),
        {"schema": schema},
    )
    assert volatility == "s"


def test_audit_functions_harden_search_path_and_catalog_lookups(test_client):
    schema = audit.context["schema_name"]
    create_activity_config = db.session.scalar(
        text(
            """
            SELECT p.proconfig
            FROM pg_proc AS p
            JOIN pg_namespace AS n ON n.oid = p.pronamespace
            WHERE p.proname = 'create_activity'
              AND n.nspname = :schema
            """
        ),
        {"schema": schema},
    )
    assert create_activity_config is not None
    search_paths = [
        [part.strip().strip('"') for part in setting.split("=", 1)[1].split(",")]
        for setting in create_activity_config
        if setting.startswith("search_path=")
    ]
    assert search_paths == [["pg_catalog", "pg_temp"]]

    get_pk_values_definition = db.session.scalar(
        text(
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
    assert get_pk_values_definition is not None
    assert "pg_catalog.pg_index" in get_pk_values_definition
    assert "pg_catalog.pg_attribute" in get_pk_values_definition


def test_temp_shadow_tables_do_not_break_row_keys(test_client):
    with db.engine.connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(
                text(
                    "CREATE TEMP TABLE pg_index ("
                    "indrelid oid, indkey int2vector, indisprimary boolean)"
                )
            )
            connection.execute(
                text(
                    "CREATE TEMP TABLE pg_attribute ("
                    "attrelid oid, attnum smallint, attname text, "
                    "atttypid oid, attisdropped boolean)"
                )
            )
            article_id = connection.scalar(
                text(
                    "INSERT INTO article (name) VALUES ('temp-shadow-probe') "
                    "RETURNING id"
                )
            )
            activity_table = audit.Activity.__table__
            row_key = connection.scalar(
                sa.select(activity_table.c.row_key)
                .where(
                    activity_table.c.table_name == "article",
                    activity_table.c.row_key == [str(article_id)],
                )
                .order_by(activity_table.c.id.desc())
            )
            assert row_key == [str(article_id)]

            direct_key = connection.scalar(
                text(
                    "SELECT "
                    + audit.context["schema_prefix"]
                    + "get_pk_values('article'::regclass, CAST(:data AS jsonb))"
                ),
                {"data": json.dumps({"id": 123})},
            )
            if isinstance(direct_key, str):
                direct_key = json.loads(direct_key)
            assert direct_key == ["123"]
        finally:
            transaction.rollback()


JSONB_DIFF = "SELECT {schema}jsonb_diff((:new)::jsonb, (:old)::jsonb)"


@pytest.mark.parametrize(
    ("old", "new", "result"),
    (
        ({}, {}, {}),
        ({"age": 13}, {"age": 14}, {"age": 14}),
        ({"name": "Someone"}, {"name": "Someone"}, {}),
        (
            {"a": {"b": 1, "c": 2}},
            {"a": {"b": 1, "c": 3}},
            {"a": {"c": 3}},
        ),
        ([2], [1, 2, 3], [1, 3]),
        ([1, 2, 3], [1, 2, 3], []),
        (
            {"tags": [2], "name": "a"},
            {"tags": [1, 2, 3], "name": "a"},
            {"tags": [1, 3]},
        ),
        (
            {"tags": [1, 2], "name": "a"},
            {"tags": [1, 2], "name": "a"},
            {},
        ),
        (
            {"data": {"items": ["b"], "meta": {"v": 1}}},
            {"data": {"items": ["a", "b", "c"], "meta": {"v": 2}}},
            {"data": {"items": ["a", "c"], "meta": {"v": 2}}},
        ),
        (
            [{"id": 1}],
            [{"id": 1}, {"id": 2}],
            [{"id": 2}],
        ),
    ),
)
def test_jsonb_diff(test_client, old, new, result):
    assert (
        db.session.scalar(
            text(JSONB_DIFF.format(schema=audit.context["schema_prefix"])),
            {"old": json.dumps(old), "new": json.dumps(new)},
        )
        == result
    )
