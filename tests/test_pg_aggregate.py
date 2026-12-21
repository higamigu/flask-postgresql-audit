import pytest
from alembic_utils.exceptions import SQLParseFailure
from sqlalchemy import text

from flask_postgresql_audit.extensions.alembic_utils import PGAggregate
from tests.app import audit, db


@pytest.mark.usefixtures("test_client")
class TestPGAggregate:
    def test_properties_and_signatures(self):
        agg = PGAggregate(
            schema="public",
            signature="custom_sum(numeric)",
            definition="(SFUNC = numeric_add, STYPE = numeric, INITCOND = '0')",
        )
        assert agg.type_ == "aggregate"
        assert agg.literal_signature == '"custom_sum"(numeric)'

    def test_from_sql_parsing(self):
        sql = "CREATE AGGREGATE public.custom_sum(numeric) (SFUNC = numeric_add, STYPE = numeric, INITCOND = '0')"
        agg = PGAggregate.from_sql(sql)

        assert agg.schema == "public"
        assert agg.signature == "custom_sum(numeric)"
        assert (
            agg.definition == "(SFUNC = numeric_add, STYPE = numeric, INITCOND = '0')"
        )

        # Quoted signature in SQL
        sql_quoted = 'CREATE AGGREGATE public."custom_sum"(numeric) (SFUNC = numeric_add, STYPE = numeric)'
        agg_quoted = PGAggregate.from_sql(sql_quoted)
        assert agg_quoted.signature == "custom_sum(numeric)"

        # Invalid SQL raises SQLParseFailure
        with pytest.raises(SQLParseFailure):
            PGAggregate.from_sql("INVALID SQL STATEMENT")

    def test_sql_statement_generation(self):
        agg = PGAggregate(
            schema="public",
            signature="custom_sum(numeric)",
            definition="(SFUNC = numeric_add, STYPE = numeric)",
        )

        create_sql = str(agg.to_sql_statement_create())
        assert (
            create_sql
            == 'CREATE AGGREGATE "public"."custom_sum"(numeric) (SFUNC = numeric_add, STYPE = numeric)'
        )

        create_or_replace = list(agg.to_sql_statement_create_or_replace())
        assert len(create_or_replace) == 1
        assert (
            str(create_or_replace[0])
            == 'CREATE OR REPLACE AGGREGATE "public"."custom_sum"(numeric) (SFUNC = numeric_add, STYPE = numeric)'
        )

        drop_sql = str(agg.to_sql_statement_drop())
        assert drop_sql == 'DROP AGGREGATE "public"."custom_sum"(numeric)'

        drop_cascade_sql = str(agg.to_sql_statement_drop(cascade=True))
        assert (
            drop_cascade_sql == 'DROP AGGREGATE "public"."custom_sum"(numeric) CASCADE'
        )

    def test_from_database(self):
        schema = audit.context["schema_name"]
        prefix = audit.context["schema_prefix"]

        # Create temporary custom aggregate in DB
        db.session.execute(
            text(
                f"""
                CREATE OR REPLACE AGGREGATE {prefix}test_sum(numeric) (
                    SFUNC = numeric_add,
                    STYPE = numeric,
                    INITCOND = '0'
                );
                """
            )
        )
        db.session.commit()

        try:
            aggregates = PGAggregate.from_database(db.session, schema=schema)  # type: ignore
            matching = [
                a for a in aggregates if a.identity.endswith("test_sum(numeric)")
            ]
            assert len(matching) == 1
            assert matching[0].schema == schema
            assert matching[0].definition == (
                "(SFUNC = numeric_add, STYPE = numeric, INITCOND = '0')"
            )
        finally:
            db.session.execute(
                text(f"DROP AGGREGATE IF EXISTS {prefix}test_sum(numeric);")
            )
            db.session.commit()

    def test_from_database_preserves_options_and_roundtrips(self):
        schema = audit.context["schema_name"]
        prefix = audit.context["schema_prefix"]

        statements = [
            f"""
            CREATE OR REPLACE AGGREGATE {prefix}probe_combine(int4) (
                SFUNC = int4pl,
                STYPE = int4,
                COMBINEFUNC = int4pl,
                PARALLEL = SAFE,
                INITCOND = '0'
            );
            """,
            f"""
            CREATE OR REPLACE AGGREGATE {prefix}probe_moving(anyelement) (
                SFUNC = int8inc_any,
                STYPE = int8,
                INITCOND = '0',
                MSFUNC = int8inc_any,
                MINVFUNC = int8dec_any,
                MSTYPE = int8,
                MINITCOND = '0'
            );
            """,
            f"""
            CREATE OR REPLACE AGGREGATE {prefix}probe_internal(anynonarray) (
                SFUNC = array_agg_transfn,
                STYPE = internal,
                FINALFUNC = array_agg_finalfn,
                FINALFUNC_EXTRA,
                PARALLEL = SAFE
            );
            """,
            f"""
            CREATE OR REPLACE AGGREGATE {prefix}probe_serial(numeric) (
                SFUNC = numeric_avg_accum,
                STYPE = internal,
                FINALFUNC = numeric_sum,
                COMBINEFUNC = numeric_avg_combine,
                SERIALFUNC = numeric_avg_serialize,
                DESERIALFUNC = numeric_avg_deserialize,
                PARALLEL = SAFE
            );
            """,
            f"""
            CREATE OR REPLACE AGGREGATE {prefix}probe_ordered(
                float8, float8 ORDER BY float8
            ) (
                SFUNC = ordered_set_transition_multi,
                STYPE = internal,
                FINALFUNC = percentile_disc_final,
                FINALFUNC_MODIFY = READ_WRITE
            );
            """,
            f"""
            CREATE OR REPLACE AGGREGATE {prefix}probe_ordered_ro(
                float8, float8 ORDER BY anyelement
            ) (
                SFUNC = ordered_set_transition_multi,
                STYPE = internal,
                FINALFUNC = percentile_disc_final,
                FINALFUNC_MODIFY = READ_ONLY
            );
            """,
            f"""
            CREATE OR REPLACE AGGREGATE {prefix}probe_hypothetical(
                VARIADIC "any" ORDER BY VARIADIC "any"
            ) (
                SFUNC = ordered_set_transition_multi,
                STYPE = internal,
                FINALFUNC = rank_final,
                FINALFUNC_EXTRA,
                FINALFUNC_MODIFY = READ_WRITE,
                PARALLEL = SAFE,
                HYPOTHETICAL
            );
            """,
        ]

        for statement in statements:
            db.session.execute(text(statement))
        db.session.commit()

        try:
            aggregates = PGAggregate.from_database(db.session, schema=schema)  # type: ignore
            by_schema = [a for a in aggregates if a.schema == schema]
            found = {a.signature.split("(")[0]: a for a in by_schema}

            combine = found["probe_combine"]
            assert "COMBINEFUNC = int4pl" in combine.definition
            assert "PARALLEL = SAFE" in combine.definition
            assert "INITCOND = '0'" in combine.definition

            moving = found["probe_moving"]
            assert "MSFUNC = int8inc_any" in moving.definition
            assert "MINVFUNC = int8dec_any" in moving.definition
            assert "MSTYPE = bigint" in moving.definition
            assert "MINITCOND = '0'" in moving.definition

            internal = found["probe_internal"]
            assert "FINALFUNC = array_agg_finalfn" in internal.definition
            assert "FINALFUNC_EXTRA" in internal.definition
            assert "PARALLEL = SAFE" in internal.definition

            serial = found["probe_serial"]
            assert "FINALFUNC = numeric_sum" in serial.definition
            assert "COMBINEFUNC = numeric_avg_combine" in serial.definition
            assert "SERIALFUNC = numeric_avg_serialize" in serial.definition
            assert "DESERIALFUNC = numeric_avg_deserialize" in serial.definition
            assert "PARALLEL = SAFE" in serial.definition

            ordered = found["probe_ordered"]
            assert ordered.signature == (
                "probe_ordered(double precision, double precision"
                " ORDER BY double precision)"
            )
            assert "FINALFUNC = percentile_disc_final" in ordered.definition

            ordered_ro = found["probe_ordered_ro"]
            assert ordered_ro.signature == (
                "probe_ordered_ro(double precision, double precision"
                " ORDER BY anyelement)"
            )
            assert "FINALFUNC = percentile_disc_final" in ordered_ro.definition
            assert "FINALFUNC_MODIFY = READ_ONLY" in ordered_ro.definition

            hypothetical = found["probe_hypothetical"]
            assert hypothetical.signature == (
                'probe_hypothetical(VARIADIC "any" ORDER BY VARIADIC "any")'
            )
            assert "FINALFUNC = rank_final" in hypothetical.definition
            assert "HYPOTHETICAL" in hypothetical.definition

            for aggregate in (
                combine,
                moving,
                internal,
                serial,
                ordered,
                ordered_ro,
                hypothetical,
            ):
                for statement in aggregate.to_sql_statement_create_or_replace():
                    db.session.execute(statement)
            db.session.commit()

            recreated = PGAggregate.from_database(db.session, schema=schema)  # type: ignore
            recreated_defs = {
                a.signature: a.definition for a in recreated if a.schema == schema
            }
            for aggregate in (
                combine,
                moving,
                internal,
                serial,
                ordered,
                ordered_ro,
                hypothetical,
            ):
                assert recreated_defs[aggregate.signature] == aggregate.definition, (
                    aggregate.signature
                )
        finally:
            for signature in (
                "probe_combine(int4)",
                "probe_moving(anyelement)",
                "probe_internal(anynonarray)",
                "probe_serial(numeric)",
                "probe_ordered(float8, float8 ORDER BY float8)",
                "probe_ordered_ro(float8, float8 ORDER BY anyelement)",
                'probe_hypothetical(VARIADIC "any" ORDER BY VARIADIC "any")',
            ):
                db.session.execute(
                    text(f"DROP AGGREGATE IF EXISTS {prefix}{signature};")
                )
            db.session.commit()
