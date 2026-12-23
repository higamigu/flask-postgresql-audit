"""What the triggers write to pga_activity for a row of an audited table."""

import json

import pytest
import sqlalchemy as sa

from flask_postgresql_audit.alembic import entities
from flask_postgresql_audit.utils import postgres_array_literal

from .app import audit, db

TABLE = "trigger_probe"

pytestmark = pytest.mark.usefixtures("test_client")


def execute(statement: str, **parameters):
    return db.session.execute(sa.text(statement), parameters)


def create_audited_table(columns: str, exclude: tuple[str, ...] = ()) -> None:
    execute(f"CREATE TABLE {TABLE} ({columns})")
    context = {
        "table_name": TABLE,
        "table_schema": "public",
        "excluded_columns": postgres_array_literal(exclude),
        **audit.context,
    }
    for factory in (
        entities.trigger_insert_factory,
        entities.trigger_update_factory,
        entities.trigger_delete_factory,
    ):
        db.session.execute(factory(**context).to_sql_statement_create())


def recorded() -> list[tuple]:
    activity = audit.Activity
    rows = db.session.execute(
        sa.select(
            activity.verb, activity.row_key, activity.old_data, activity.changed_data
        )
        .where(activity.table_name == TABLE)
        .order_by(activity.id)
    )
    return [tuple(row) for row in rows]


class TestValuesThatJsonbRejects:
    """A json column accepts values that jsonb does not (#112)."""

    @pytest.mark.parametrize(
        "value",
        [
            '{"a": "x\\u0000y"}',
            '["\\ud800"]',
            "[1e999999]",
        ],
        ids=["nul", "surrogate", "number"],
    )
    def test_are_recorded_as_the_text_of_the_column(self, value):
        create_audited_table("id integer PRIMARY KEY, name text, payload json")

        execute(f"INSERT INTO {TABLE} VALUES (1, 'a', CAST(:v AS json))", v=value)
        execute(f"UPDATE {TABLE} SET name = 'b'")
        execute(f"UPDATE {TABLE} SET payload = '[1]'")
        execute(f"UPDATE {TABLE} SET payload = CAST(:v AS json)", v=value)
        execute(f"DELETE FROM {TABLE}")

        assert execute(f"SELECT count(*) FROM {TABLE}").scalar() == 0
        first = {"id": 1, "name": "a", "payload": value}
        assert recorded() == [
            ("insert", ["1"], {}, first),
            ("update", ["1"], first, {"name": "b"}),
            ("update", ["1"], {**first, "name": "b"}, {"payload": [1]}),
            (
                "update",
                ["1"],
                {"id": 1, "name": "b", "payload": [1]},
                {"payload": value},
            ),
            ("delete", ["1"], {**first, "name": "b"}, {}),
        ]

    def test_do_not_change_how_other_rows_and_columns_are_recorded(self):
        dropped = [
            *("boolean", "smallint", "integer", "bigint", "text", "uuid", "interval"),
            *("name", "macaddr", "timetz", "bigint[]", "json", "point", '"char"'),
        ]
        create_audited_table(
            "id integer PRIMARY KEY, "
            + "".join(f"gone_{n} {type_}, " for n, type_ in enumerate(dropped))
            + 'payload json, "odd ""name" numeric(6, 2), tags text[], other json, '
            "empty json, late boolean"
        )
        for number in range(len(dropped)):
            execute(f"ALTER TABLE {TABLE} DROP COLUMN gone_{number}")
        bad = '{"a": "\\u0000"}'

        execute(
            f"INSERT INTO {TABLE} VALUES "
            """(1, '{"a": 1}', 1.50, '{x,y}', '[2]', NULL, true), """
            "(2, CAST(:bad AS json), 1.50, '{x,y}', '[2]', NULL, true)",
            bad=bad,
        )

        same = {
            'odd "name': 1.5,
            "tags": ["x", "y"],
            "other": [2],
            "empty": None,
            "late": True,
        }
        assert recorded() == [
            ("insert", ["1"], {}, {"id": 1, "payload": {"a": 1}, **same}),
            ("insert", ["2"], {}, {"id": 2, "payload": bad, **same}),
        ]

    def test_inside_arrays_domains_and_composite_types(self):
        execute("CREATE DOMAIN probe_json AS json")
        execute("CREATE TYPE probe_pair AS (number integer, value json)")
        create_audited_table(
            "id integer PRIMARY KEY, items json[], domain probe_json, pair probe_pair"
        )

        execute(
            f"INSERT INTO {TABLE} VALUES (1, ARRAY[CAST(:v AS json)], "
            "CAST(:v AS json), ROW(1, CAST(:v AS json)))",
            v='"\\u0000"',
        )

        ((_, row_key, _, data),) = recorded()
        assert row_key == ["1"]
        assert data == {
            "id": 1,
            "items": '["\\u0000"]',
            "domain": '"\\u0000"',
            "pair": '{"number":1,"value":"\\u0000"}',
        }

    def test_does_not_evaluate_the_constraint_of_a_domain(self):
        """It may call a function that is not on the search_path of the trigger."""
        execute(
            "CREATE FUNCTION probe_limit() RETURNS integer AS 'SELECT 10' LANGUAGE sql"
        )
        execute(
            "CREATE FUNCTION probe_valid(value integer) RETURNS boolean "
            "AS 'BEGIN RETURN value < probe_limit(); END' LANGUAGE plpgsql"
        )
        execute("CREATE DOMAIN probe_number AS integer CHECK (probe_valid(VALUE))")
        create_audited_table("id integer PRIMARY KEY, n probe_number, payload json")

        execute(f"INSERT INTO {TABLE} VALUES (1, 5, '[\"\\u0000\"]')")

        assert recorded() == [
            ("insert", ["1"], {}, {"id": 1, "n": 5, "payload": '["\\u0000"]'})
        ]

    def test_in_an_excluded_column(self):
        create_audited_table(
            "id integer PRIMARY KEY, name text, payload json", exclude=("payload",)
        )

        execute(f"INSERT INTO {TABLE} VALUES (1, 'a', '\"\\u0000\"')")
        execute(f"UPDATE {TABLE} SET payload = '\"\\u0000 other\"'")

        assert recorded() == [("insert", ["1"], {}, {"id": 1, "name": "a"})]


class TestSessionSettings:
    """The recorded values do not depend on the session that wrote them (#113)."""

    SETTINGS = (
        ("TimeZone", "Asia/Jakarta"),
        ("DateStyle", "German"),
        ("IntervalStyle", "sql_standard"),
        ("bytea_output", "escape"),
        ("extra_float_digits", "-3"),
    )

    def test_are_ignored(self):
        create_audited_table(
            "at timestamptz, during tstzrange, took interval, raw bytea, "
            "ratio double precision, PRIMARY KEY (at, during)"
        )
        insert = (
            f"INSERT INTO {TABLE} VALUES ('2026-01-01 00:00+00', "
            "'[2026-01-01 00:00+00,2026-01-02 00:00+00)', '1 day 2 hours', "
            "decode('00ff', 'hex'), 0.1::float8 + 0.2::float8)"
        )
        for name, value in self.SETTINGS:
            execute("SELECT set_config(:name, :value, true)", name=name, value=value)
        execute(insert)

        at = "2026-01-01T00:00:00+00:00"
        during = '["2026-01-01 00:00:00+00","2026-01-02 00:00:00+00")'
        assert recorded() == [
            (
                "insert",
                [at, during],
                {},
                {
                    "at": at,
                    "during": during,
                    "took": "1 day 02:00:00",
                    "raw": "\\x00ff",
                    "ratio": 0.30000000000000004,
                },
            )
        ]

    def test_are_kept_for_the_statements_that_follow(self):
        create_audited_table("id integer PRIMARY KEY")
        for name, value in self.SETTINGS:
            execute("SELECT set_config(:name, :value, true)", name=name, value=value)
        names = [name for name, _ in self.SETTINGS]
        query = "SELECT " + ", ".join(f"current_setting('{name}')" for name in names)
        before = execute(query).one()

        execute(f"INSERT INTO {TABLE} VALUES (1)")

        assert len(recorded()) == 1
        assert execute(query).one() == before


class TestGeneratedColumns:
    @pytest.mark.parametrize(
        ("other_columns", "other_values"),
        [
            ("", {}),
            (
                """, payload json DEFAULT '"\\u0000"'""",
                {"payload": '"\\u0000"'},
            ),
        ],
        ids=["plain", "with json"],
    )
    def test_virtual_columns_are_left_out(self, other_columns, other_values):
        """Triggers do not see their values, so they were recorded as null (#114)."""
        if execute("SHOW server_version_num").scalar_one() < "180000":
            pytest.skip("PostgreSQL 18 added virtual generated columns")
        create_audited_table(
            "id integer PRIMARY KEY, a integer, "
            "doubled integer GENERATED ALWAYS AS (a * 2) VIRTUAL, "
            "tripled integer GENERATED ALWAYS AS (a * 3) STORED" + other_columns
        )

        execute(f"INSERT INTO {TABLE} (id, a) VALUES (1, 5)")
        execute(f"UPDATE {TABLE} SET a = 6")
        execute(f"DELETE FROM {TABLE}")

        first = {"id": 1, "a": 5, "tripled": 15, **other_values}
        second = {**first, "a": 6, "tripled": 18}
        assert recorded() == [
            ("insert", ["1"], {}, first),
            ("update", ["1"], first, {"a": 6, "tripled": 18}),
            ("delete", ["1"], second, {}),
        ]


class TestStatements:
    def catalog_scans(self) -> int:
        return execute(
            "SELECT sum(seq_scan + coalesce(idx_scan, 0)) "
            "FROM pg_stat_xact_sys_tables WHERE relname = 'pg_index'"
        ).scalar_one()

    def test_key_columns_are_not_looked_up_for_every_row(self):
        """This made bulk writes about twenty times slower (#43)."""
        create_audited_table(
            "tenant integer, id integer, n integer, PRIMARY KEY (tenant, id)"
        )
        execute(f"INSERT INTO {TABLE} VALUES (0, 0, 0)")
        execute(f"UPDATE {TABLE} SET n = n + 1")
        execute(f"DELETE FROM {TABLE}")

        before = self.catalog_scans()
        execute(f"INSERT INTO {TABLE} SELECT 1, n, n FROM generate_series(1, 500) n")
        execute(f"UPDATE {TABLE} SET n = n + 1")
        execute(f"DELETE FROM {TABLE}")
        scans = self.catalog_scans() - before

        assert len(recorded()) == 3 + 1500
        assert scans < 100

    def test_columns_included_in_the_index_are_not_part_of_the_key(self):
        """fetch_activity() cannot know them, and they are not unique."""
        create_audited_table(
            "b integer, a integer, extra text, PRIMARY KEY (b, a) INCLUDE (extra)"
        )

        execute(f"INSERT INTO {TABLE} VALUES (1, 2, 'x')")
        execute(f"UPDATE {TABLE} SET extra = 'y'")

        assert [(verb, key) for verb, key, *_ in recorded()] == [
            ("insert", ["2", "1"]),
            ("update", ["2", "1"]),
        ]
        prefix = audit.context["schema_prefix"]
        assert execute(
            f"SELECT {prefix}get_pk_values('{TABLE}'::regclass, to_jsonb(t)) "
            f"FROM {TABLE} AS t"
        ).scalar_one() == ["2", "1"]

    def test_column_names_cannot_clash_with_names_in_the_function(self):
        names = [
            *("excluded_columns", "key_columns", "virtual_columns", "may_contain_json"),
            *("audit_transaction_id", "excluded_cols", "_transaction_id", "tg_relid"),
            *("tg_op", "tg_argv", "row_key", "data", "old_data", "changed_data"),
            *("verb", "source", "key", "name", "position", "value", "changed", "id"),
            *("old_table", "new_table", "old_rows", "new_rows", "activities", "row"),
            *("row_data", "relid", "item", "result", "column_definitions"),
        ]
        columns = ", ".join(f'"{name}" text' for name in names)
        create_audited_table(f'{columns}, payload json, PRIMARY KEY ("id")')
        listed = ", ".join(f'"{name}"' for name in names)
        values = ", ".join(f"'{name}'" for name in names)

        execute(
            f"INSERT INTO {TABLE} ({listed}, payload) VALUES ({values}, :payload)",
            payload='"\\u0000"',
        )
        execute(f"""UPDATE {TABLE} SET payload = '1', "key_columns" = 'new'""")
        execute(f"DELETE FROM {TABLE}")

        first = {**{name: name for name in names}, "payload": '"\\u0000"'}
        changes = {"payload": 1, "key_columns": "new"}
        assert recorded() == [
            ("insert", ["id"], {}, first),
            ("update", ["id"], first, changes),
            ("delete", ["id"], {**first, **changes}, {}),
        ]

    @pytest.mark.parametrize("value", ["[1]", '["\\u0000"]'], ids=["valid", "rejected"])
    def test_columns_can_change_between_statements(self, value):
        """The function keeps the plans of its statements."""
        create_audited_table("id integer PRIMARY KEY, a integer, payload json")
        insert = f"INSERT INTO {TABLE} VALUES (:id, 1, CAST(:value AS json))"
        execute(insert, id=1, value=value)
        execute(f"ALTER TABLE {TABLE} ADD COLUMN b integer DEFAULT 7")
        execute(insert, id=2, value=value)
        execute(f"ALTER TABLE {TABLE} DROP COLUMN a")
        execute(f"UPDATE {TABLE} SET b = 8 WHERE id = 1")
        execute(f"ALTER TABLE {TABLE} RENAME COLUMN id TO key")
        execute(f"DELETE FROM {TABLE} WHERE key = 2")

        payload = json.loads(value) if value == "[1]" else value
        assert recorded() == [
            ("insert", ["1"], {}, {"id": 1, "a": 1, "payload": payload}),
            ("insert", ["2"], {}, {"id": 2, "a": 1, "payload": payload, "b": 7}),
            ("update", ["1"], {"id": 1, "payload": payload, "b": 7}, {"b": 8}),
            ("delete", ["2"], {"key": 2, "payload": payload, "b": 7}, {}),
        ]

    def test_values_are_recorded_like_postgresql_converts_them(self):
        values = {
            "i": "9007199254740993::bigint",
            "num": "1.500::numeric",
            "nan": "'NaN'::numeric",
            "inf": "'-Infinity'::float8",
            "ts": "'2026-01-01 01:02:03.4'::timestamp",
            "u": "'0b1e8c5e-9d0c-4d9f-8f3c-2a4a0e0d5c11'::uuid",
            "arr": "ARRAY[[1,2],[3,NULL]]",
            "doc": '\'{"b": 1.0, "a": null}\'::jsonb',
            "js": '\'{"b": 1.0, "b": 2}\'::json',
            "ip": "'10.0.0.1/8'::inet",
            "none": "NULL::text",
        }
        select = ", ".join(f"{value} AS {name}" for name, value in values.items())
        execute(f"CREATE TEMP TABLE probe_values AS SELECT 1 AS id, {select}")
        columns = execute(
            "SELECT string_agg(attname || ' ' || atttypid::regtype, ', ' ORDER BY attnum)"
            " FROM pg_attribute WHERE attrelid = 'probe_values'::regclass AND attnum > 0"
        ).scalar_one()
        create_audited_table(f"{columns}, PRIMARY KEY (id)")

        execute(f"INSERT INTO {TABLE} SELECT * FROM probe_values")

        assert execute(
            "SELECT activity.changed_data::text = row_to_json(v)::jsonb::text "
            f"FROM {audit.context['schema_prefix']}pga_activity AS activity, "
            "probe_values AS v WHERE table_name = :name",
            name=TABLE,
        ).scalars().all() == [True]


def test_functions_state_their_volatility(test_client):
    """The planner calls functions without it for every row, in one process (#43)."""
    rows = execute(
        "SELECT proname, provolatile::text, proparallel::text FROM pg_proc "
        "WHERE pronamespace = to_regnamespace(:schema)",
        schema=json.dumps(audit.context["schema_name"]),
    )
    markers = {name: volatility + parallel for name, volatility, parallel in rows}
    expected = {
        "get_pk_values": "ss",
        "get_setting": "ss",
        "get_table_relid": "ss",
        "jsonb_array_subtract": "is",
        "jsonb_diff": "is",
        "jsonb_subtract": "is",
    }
    assert {name: markers.get(name) for name in expected} == expected
