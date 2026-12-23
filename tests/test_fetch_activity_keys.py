"""How fetch_activity() finds the activities of an instance."""

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy import orm
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from flask_postgresql_audit import core

from .app import Booking, Reading, StringKeyArticle, audit, db

NOON = datetime(2026, 3, 29, 12, tzinfo=UTC)

pytestmark = pytest.mark.usefixtures("test_client")


def set_time_zone(name: str) -> None:
    db.session.execute(
        sa.text("SELECT set_config('TimeZone', :name, true)"), {"name": name}
    )


def fetched_verbs(obj) -> list[str]:
    return [row.verb for row in db.session.execute(audit.fetch_activity(obj))]


class TestTimeZone:
    @pytest.mark.parametrize("at", [NOON, NOON.replace(microsecond=120)])
    @pytest.mark.parametrize("reader", ["UTC", "America/St_Johns", "Asia/Kathmandu"])
    def test_timestamp_key(self, reader, at):
        set_time_zone("Asia/Jakarta")
        reading = Reading(sensor=1, at=at, value=1)
        db.session.add(reading)
        db.session.flush()
        set_time_zone("Europe/Berlin")
        reading.value = 2
        db.session.flush()

        set_time_zone(reader)

        assert fetched_verbs(reading) == ["update", "insert"]

    @pytest.mark.parametrize(
        "during",
        [
            Range(NOON, NOON + timedelta(hours=1)),
            Range(NOON, NOON.replace(microsecond=5), bounds="[]"),
            Range(NOON, None, bounds="()"),
            Range(None, NOON, bounds="(]"),
            Range(None, None, bounds="()"),
            Range(empty=True),
        ],
        ids=str,
    )
    def test_range_key(self, during):
        set_time_zone("Asia/Jakarta")
        booking = Booking(during=during)
        db.session.add(booking)
        db.session.flush()

        set_time_zone("America/St_Johns")

        assert fetched_verbs(booking) == ["insert"]

    def test_finds_keys_recorded_in_the_time_zone_of_the_reader(self):
        """Keys from before 1.4.0, or before its migration, look like this."""
        set_time_zone("Asia/Jakarta")
        reading = Reading(sensor=1, at=NOON)
        db.session.add(reading)
        db.session.flush()
        activity = audit.Activity.__table__
        db.session.execute(
            sa.insert(activity).values(
                schema_name="public",
                table_name="reading",
                relid=0,
                issued_at=NOON.replace(tzinfo=None),
                verb="old",
                row_key=["2026-03-29T19:00:00+07:00", "1"],
            )
        )

        assert fetched_verbs(reading) == ["old", "insert"]

    @pytest.mark.parametrize(
        "value",
        [
            "infinity",
            "-infinity",
            "0044-03-15 12:00:00.5+00 BC",
            "20260-01-01 00:00+00",
            "1890-01-01 00:00+00",
        ],
    )
    @pytest.mark.parametrize("type_", ["timestamptz", "tstzrange"])
    def test_text_is_the_same_as_in_a_utc_session(self, value, type_):
        """Python cannot represent some of these, so there is no model for them."""
        literal = value if type_ == "timestamptz" else f'["{value}",)'
        column = {
            "timestamptz": postgresql.TIMESTAMP(timezone=True),
            "tstzrange": postgresql.TSTZRANGE(),
        }[type_]
        expression = core._utc_key_text(
            sa.literal_column(f"CAST('{literal}' AS {type_})", column)
        )
        assert expression is not None
        set_time_zone("UTC")
        expected = db.session.scalar(
            sa.text(f"SELECT to_jsonb(CAST('{literal}' AS {type_})) #>> '{{}}'")
        )

        set_time_zone("America/St_Johns")

        assert db.session.scalar(sa.select(expression)) == expected

    @pytest.mark.parametrize(
        "type_", [postgresql.TIMESTAMP(timezone=True), postgresql.TSTZRANGE()], ids=str
    )
    def test_null_stays_null(self, type_):
        """An outer join returns null for the key of a row that does not exist."""
        expression = core._utc_key_text(sa.cast(sa.null(), type_))
        assert expression is not None

        assert db.session.scalar(sa.select(expression)) is None

    def test_type_decorator_as_a_variant(self):
        class Timestamp(sa.TypeDecorator):
            impl = sa.DateTime(timezone=True)
            cache_ok = True

        type_ = sa.String().with_variant(Timestamp(), "postgresql")

        assert core._utc_key_text(sa.column("at", type_)) is not None

    def test_type_decorator(self):
        class Timestamp(sa.TypeDecorator):
            impl = sa.Text
            cache_ok = True

            def load_dialect_impl(self, dialect):
                return dialect.type_descriptor(sa.DateTime(timezone=True))

        class Base(DeclarativeBase):
            pass

        class Decorated(Base):
            __tablename__ = "decorated"
            at: Mapped[datetime] = mapped_column(Timestamp, primary_key=True)

        set_time_zone("Asia/Jakarta")
        keys = core._row_key_expressions(sa.inspect(Decorated), (NOON,))

        assert [db.session.scalar(sa.select(key)) for key in keys] == [
            ["2026-03-29T12:00:00+00:00"],
            ["2026-03-29T19:00:00+07:00"],
        ]

    def test_row_key_column_matches_the_recorded_key(self):
        set_time_zone("Asia/Jakarta")
        db.session.add(Reading(sensor=1, at=NOON))
        db.session.add(Booking(during=Range(NOON, None)))
        db.session.commit()
        db.session.expunge_all()

        for model in (Reading, Booking):
            obj = db.session.scalars(
                sa.select(model).options(orm.undefer_group("__audit__"))
            ).one()
            (row,) = db.session.execute(audit.fetch_activity(obj))
            assert obj.__audit_rowkey__ == row.row_key


class TestIndexes:
    def plan(self, statement) -> str:
        """Return the plan for a table with some rows.

        All indexes of an empty table cost the same once autovacuum has seen it.
        """
        table = audit.Activity.__table__
        number = sa.func.generate_series(1, 2000).column_valued("number")
        db.session.execute(
            sa.insert(table).from_select(
                ["schema_name", "table_name", "row_key", "transaction_id"],
                sa.select(
                    sa.literal("public"),
                    sa.literal("string_key_article"),
                    sa.func.jsonb_build_array(sa.cast(number, sa.Text)),
                    sa.null(),
                ),
            )
        )
        db.session.execute(sa.text(f"ANALYZE {table.fullname}"))
        sql = statement.compile(db.engine, compile_kwargs={"render_postcompile": True})
        rows = db.session.connection().exec_driver_sql(f"EXPLAIN {sql}", sql.params)
        return "\n".join(rows.scalars())

    @pytest.mark.parametrize("count", [1, 3])
    def test_activities_of_instances_are_found_by_key(self, count):
        """Without an index, this reads the whole table (#36)."""
        articles = [StringKeyArticle(id=f"key {n}") for n in range(count)]
        db.session.add_all(articles)
        db.session.flush()

        plan = self.plan(audit.fetch_activity(articles))

        assert "ix_pga_activity_row" in plan
        condition = plan.split("ix_pga_activity_row", 1)[1]
        assert "jsonb_hash_extended" in condition.split("Index Cond:", 1)[1]

    def test_activities_of_a_transaction_are_found_by_its_id(self):
        activity = audit.Activity
        plan = self.plan(sa.select(activity.id).where(activity.transaction_id == 1))

        assert "ix_pga_activity_transaction_id" in plan

    def test_do_not_limit_the_length_of_keys(self):
        """A B-tree entry has at most 2704 bytes. The table's own index compresses."""
        article = StringKeyArticle(id="long key " * 5000)
        db.session.add(article)
        db.session.flush()

        assert fetched_verbs(article) == ["insert"]
