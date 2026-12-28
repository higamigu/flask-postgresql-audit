"""How fetch_activity() finds the activities of an instance."""

import re
import typing as t
from datetime import UTC, date, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy import orm
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from flask_postgresql_audit import Audit, core

from .app import Booking, Reading, StringKeyArticle, audit, db
from .migration_project import migration_project

NOON = datetime(2026, 3, 29, 12, tzinfo=UTC)

pytestmark = pytest.mark.usefixtures("test_client")

TIMESTAMPS = [
    "2026-03-29 12:00:00",
    "2026-12-03 01:02:03.456",
    "0044-03-15 12:00:00.5 BC",
    "20260-01-01 00:00",
    "infinity",
]
DATES = ["2026-03-29", "0044-03-15 BC", "20260-01-02", "infinity", "-infinity"]


def ranges(lowers: list[str], upper: str) -> list[str]:
    return [
        *(f'["{lower}",)' for lower in lowers),
        f'("{lowers[0]}","{upper}"]',
        f'(,"{upper}")',
        "(,)",
        "empty",
    ]


DATE_RANGES = ranges(DATES, "2026-04-30")
TIMESTAMP_RANGES = ranges(TIMESTAMPS, "2026-04-30 12:30")
INTERVALS = [
    "0",
    "1 year",
    "1 year 2 mons 3 days 04:05:06.789",
    "-1 year -2 mons +3 days -04:05:06.789",
    "-1 days +02:03:04",
    "1 day -00:00:00.000001",
    "-2 mons 1 day",
    "-1 year 00:01",
    "-1 mon",
    "1 mon -1 day",
    "100 days 123:45:10",
    "00:00:10.5",
    "-1000000:00:00",
    "-178000000 years",
]
BYTEA = ["", r"\x00ff", r"\x61625c27"]


def arrays(values: list[str]) -> list[str]:
    quoted = [
        '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"' for value in values
    ]
    return ["{}", "{NULL}", "{" + ",".join([*quoted, "NULL"]) + "}"]


# Text input of values by type.
RECORDED_WITH_FIXED_SETTINGS: dict[sa.types.TypeEngine, list[str]] = {
    postgresql.TIMESTAMP(timezone=True): TIMESTAMPS,
    postgresql.DATERANGE(): DATE_RANGES,
    postgresql.TSRANGE(): TIMESTAMP_RANGES,
    postgresql.TSTZRANGE(): TIMESTAMP_RANGES,
    postgresql.DATEMULTIRANGE(): ["{}", *(f"{{{range_}}}" for range_ in DATE_RANGES)],
    postgresql.TSMULTIRANGE(): [
        "{}",
        "{[2026-03-01,2026-03-02),[2025-03-01,2025-03-02),(2027-01-01,)}",
    ],
    postgresql.TSTZMULTIRANGE(): [
        "{}",
        "{[2026-03-01,2026-03-02),[2025-03-01,2025-03-02),(2027-01-01,)}",
    ],
    postgresql.INTERVAL(): INTERVALS,
    postgresql.BYTEA(): BYTEA,
    postgresql.ARRAY(postgresql.TIMESTAMP(timezone=True)): arrays(TIMESTAMPS),
    postgresql.ARRAY(postgresql.DATERANGE()): arrays(DATE_RANGES),
    postgresql.ARRAY(postgresql.TSTZRANGE()): arrays(TIMESTAMP_RANGES),
    postgresql.ARRAY(postgresql.INTERVAL()): arrays(INTERVALS),
    postgresql.ARRAY(postgresql.BYTEA()): arrays(BYTEA),
}
SETTINGS_OF_THE_TRIGGERS = {
    "TimeZone": "UTC",
    "DateStyle": "ISO, MDY",
    "IntervalStyle": "postgres",
    "bytea_output": "hex",
}
OTHER_SETTINGS = [
    {
        "TimeZone": "America/St_Johns",
        "DateStyle": style,
        "IntervalStyle": interval_style,
        "bytea_output": "escape",
    }
    for style, interval_style in [
        ("German", "sql_standard"),
        ("SQL, DMY", "iso_8601"),
        ("Postgres, MDY", "postgres_verbose"),
    ]
]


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
        expression = core._recorded_text(
            sa.literal_column(f"CAST('{literal}' AS {type_})", column)
        )
        assert expression is not None
        set_time_zone("UTC")
        expected = db.session.scalar(
            sa.text(f"SELECT to_jsonb(CAST('{literal}' AS {type_})) #>> '{{}}'")
        )

        set_time_zone("America/St_Johns")

        assert db.session.scalar(sa.select(expression)) == expected

    @pytest.mark.parametrize("type_", RECORDED_WITH_FIXED_SETTINGS, ids=str)
    def test_null_stays_null(self, type_):
        """An outer join returns null for the key of a row that does not exist."""
        expression = core._recorded_text(sa.cast(sa.null(), type_))
        assert expression is not None

        assert db.session.scalar(sa.select(expression)) is None

    def test_type_decorator_as_a_variant(self):
        class Timestamp(sa.TypeDecorator):
            impl = sa.DateTime(timezone=True)
            cache_ok = True

        type_ = sa.String().with_variant(Timestamp(), "postgresql")

        assert core._recorded_text(sa.column("at", type_)) is not None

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
        query = core._select_row_keys(sa.inspect(Decorated), [(NOON,)])

        assert db.session.scalars(query).all() == [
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


class TestOtherSettings:
    """The triggers record all values with the same settings."""

    @staticmethod
    def set(settings: dict[str, str], session: t.Any = None) -> None:
        for name, value in settings.items():
            (session or db.session).execute(
                sa.select(sa.func.set_config(name, value, True))
            )

    @pytest.mark.parametrize(
        ("type_", "values"),
        list(RECORDED_WITH_FIXED_SETTINGS.items()),
        ids=map(str, RECORDED_WITH_FIXED_SETTINGS),
    )
    def test_text_is_the_one_that_is_recorded(self, type_, values):
        table = sa.Table(
            "pga_test_values",
            sa.MetaData(),
            sa.Column("id", sa.Integer),
            sa.Column("value", type_),
            prefixes=["TEMPORARY"],
        )
        expression = core._recorded_text(table.c.value)
        assert expression is not None
        # Text input depends on the settings as well.
        self.set(SETTINGS_OF_THE_TRIGGERS)
        db.session.execute(sa.schema.CreateTable(table))
        for id, value in enumerate(values):
            literal = sa.cast(sa.literal(value, sa.Text), type_)
            db.session.execute(
                sa.insert(table).from_select(
                    ["id", "value"], sa.select(sa.literal(id), literal)
                )
            )

        def texts(text: sa.ColumnElement[str] | None) -> list[str]:
            assert text is not None
            query = sa.select(text).select_from(table).order_by(table.c.id)
            return list(db.session.scalars(query))

        recorded = texts(core._json_text(table.c.value))
        for settings in [SETTINGS_OF_THE_TRIGGERS, *OTHER_SETTINGS]:
            self.set(settings)
            assert texts(expression) == recorded

    def test_domain(self):
        db.session.execute(sa.text("CREATE DOMAIN pga_test_at AS timestamptz"))
        type_ = postgresql.DOMAIN("pga_test_at", sa.DateTime(timezone=True))
        text = core._recorded_text(sa.cast(sa.literal(NOON), type_))
        assert text is not None
        for settings in OTHER_SETTINGS:
            self.set(settings)
            assert db.session.scalar(sa.select(text)) == "2026-03-29T12:00:00+00:00"

    @pytest.mark.parametrize("reader", OTHER_SETTINGS, ids=lambda s: s["DateStyle"])
    def test_activities_are_found(self, tmp_path, reader):
        """The writer has other settings than the triggers and the reader."""
        writer = OTHER_SETTINGS[0]
        if db.engine.dialect.driver == "psycopg2":
            # It cannot read dates in another style.
            writer, reader = ({**s, "DateStyle": "ISO"} for s in (writer, reader))
        with migration_project(tmp_path / "m") as project:

            class Item(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "item"
                days: Mapped[Range[date]] = mapped_column(
                    postgresql.DATERANGE, primary_key=True
                )
                every: Mapped[timedelta] = mapped_column(primary_key=True)
                data: Mapped[bytes] = mapped_column(primary_key=True)
                at: Mapped[tuple[datetime, ...]] = mapped_column(
                    postgresql.ARRAY(sa.DateTime(timezone=True), as_tuple=True),
                    primary_key=True,
                )

            project.init_audit()
            project.revision("1")
            project.upgrade()
            with Session(project.db.engine, expire_on_commit=False) as session:
                self.set(writer, session)
                items = [
                    Item(
                        days=Range(date(2026, 3, day), None),
                        every=timedelta(days=day, hours=2),
                        data=b"\\x\0",
                        at=(NOON, NOON + timedelta(days=day)),
                    )
                    for day in (1, 2, 3)
                ]
                session.add_all(items)
                session.commit()
                self.set(reader, session)

                fetch = project.audit.fetch_activity
                (row,) = session.execute(fetch(items[0]))
                assert len(session.execute(fetch(items[:2])).all()) == 2

                alias = orm.aliased(Item)
                keys = session.scalars(
                    sa.select(alias.__audit_rowkey__).order_by(alias.days)
                ).all()
                assert keys[0] == row.row_key
                # In the order of the column names.
                assert row.row_key == [
                    '["2026-03-29T12:00:00+00:00", "2026-03-30T12:00:00+00:00"]',
                    "\\x5c7800",
                    "[2026-03-01,)",
                    "1 day 02:00:00",
                ]

    @pytest.mark.parametrize("type_", [sa.Integer(), sa.Text(), sa.Date(), sa.Uuid()])
    def test_types_that_do_not_depend_on_settings(self, type_):
        assert core._recorded_text(sa.column("id", type_)) is None
        assert core._recorded_text(sa.column("id", sa.ARRAY(type_))) is None

    @pytest.mark.parametrize("days", [-2, -1, 0, 1])
    @pytest.mark.parametrize("seconds", [0, 1.5, 3600, 86399])
    @pytest.mark.parametrize("reader", OTHER_SETTINGS, ids=lambda s: s["IntervalStyle"])
    def test_interval_with_different_signs(self, reader, days, seconds):
        """In the SQL standard, one sign at the beginning applies to the whole value."""

        class Base(DeclarativeBase):
            pass

        class Job(Base):
            __tablename__ = "job"
            every: Mapped[timedelta] = mapped_column(primary_key=True)

        every = timedelta(days=days, seconds=seconds)
        query = core._select_row_keys(sa.inspect(Job), [(every,)])
        self.set(SETTINGS_OF_THE_TRIGGERS)
        value = sa.func.make_interval(0, 0, 0, days, 0, 0, seconds)
        recorded = db.session.scalar(sa.select(core._json_text(value)))

        self.set(reader)

        assert db.session.scalars(query).first() == [recorded]


class TestIndexes:
    def plan(self, statement, table_name: str = "string_key_article") -> str:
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
                    sa.literal(table_name),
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

    @staticmethod
    def conditions_of_activities(plan: str) -> str:
        """Return the conditions that PostgreSQL evaluates for each activity."""
        assert "ix_pga_activity_row" in plan
        lines = [
            line for line in plan.splitlines() if re.search(r"(Cond|Filter):", line)
        ]
        assert any("Index Cond:" in line and "jsonb_hash" in line for line in lines)
        return "\n".join(lines)

    def test_keys_of_many_instances_are_calculated_once(self):
        """Not once per activity, which takes quadratic time (#193)."""
        articles = [StringKeyArticle(id=f"key {n}") for n in range(3)]
        db.session.add_all(articles)
        db.session.flush()

        plan = self.plan(audit.fetch_activity(articles))

        assert "to_jsonb" not in self.conditions_of_activities(plan)
        assert "jsonb_build_array" not in self.conditions_of_activities(plan)

    @pytest.mark.parametrize("count", [1, 3])
    def test_keys_that_depend_on_settings_are_calculated_once(self, count):
        """Not once per activity, because the expressions are expensive."""
        readings = [Reading(sensor=n, at=NOON) for n in range(count)]
        db.session.add_all(readings)
        db.session.flush()
        statement = audit.fetch_activity(readings)

        plan = self.plan(statement, "reading")

        assert "regexp_replace" not in self.conditions_of_activities(plan)

    @pytest.mark.parametrize(
        ("type_", "value"),
        [
            (postgresql.INTERVAL(), timedelta(days=1)),
            (postgresql.DATERANGE(), Range(date(2026, 3, 29), None)),
            (sa.LargeBinary(), b"a"),
        ],
        ids=str,
    )
    def test_number_of_parameters(self, type_, value):
        """psycopg 3 allows 65535, so each object must only add its own key."""

        class Base(DeclarativeBase):
            pass

        class Item(Audit, Base):
            __tablename__ = "item"
            id: Mapped[t.Any] = mapped_column(type_, primary_key=True)

        def parameters(count: int) -> int:
            items = [Item(id=value) for _ in range(count)]
            for item in items:
                orm.make_transient_to_detached(item)
            statement = audit.fetch_activity(items).compile(
                db.engine, compile_kwargs={"render_postcompile": True}
            )
            return len(statement.params)

        assert parameters(12) - parameters(2) == 10

    def test_statement_for_one_instance_can_be_cached(self):
        """Compiling it takes longer than executing it."""
        reading = Reading(sensor=1, at=NOON)
        db.session.add(reading)
        db.session.flush()

        assert audit.fetch_activity(reading)._generate_cache_key() is not None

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


class TestReadingDoesNotNeedAnActor:
    """The getters may be expensive, or fail outside of a request."""

    @pytest.fixture
    def session(self, monkeypatch):
        def fail():
            raise AssertionError("called for a query that only reads")

        monkeypatch.setattr(audit, "get_actor_id", fail)
        monkeypatch.setattr(audit, "get_client_addr", fail)
        with Session(db.engine) as session:
            yield session

    @pytest.mark.parametrize("count", [1, 2])
    @pytest.mark.parametrize("type_", RECORDED_WITH_FIXED_SETTINGS, ids=str)
    def test_key(self, session, type_, count):
        class Base(DeclarativeBase):
            pass

        class Keyed(Base):
            __tablename__ = "keyed"
            id = mapped_column(type_, primary_key=True)

        row_key = audit.Activity.__table__.c.row_key
        condition = core._has_row_key(row_key, sa.inspect(Keyed), [(None,)] * count)

        assert session.scalars(sa.select(row_key).where(condition)).all() == []

    def test_activities(self, session):
        at = NOON.replace(year=1999)
        for query in (
            audit.fetch_activity(Reading, pk=(1, at)),
            audit.fetch_activity(Booking, pk=Range(at, None)),
        ):
            assert session.execute(query).all() == []
