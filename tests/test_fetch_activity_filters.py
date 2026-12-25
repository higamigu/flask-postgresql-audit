"""Tests for fetch_activity() PK lookup, filters (#61), and STI discriminator filtering (#96)."""

from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, ClassVar

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Mapped, Session, mapped_column

from flask_postgresql_audit import Audit, PostgreSQLAudit
from tests.app import (
    Article,
    CompositeKeyArticle,
    JtiChild,
    JtiParent,
    RenamedPkChild,
    User,
    audit,
    db,
)
from tests.migration_project import migration_project
from tests.test_core import audit_getters, cleanup_audited_row  # noqa: F401

pytestmark = pytest.mark.usefixtures("test_client", "audit_getters")

_ids = itertools.count(950001)


@pytest.fixture
def row_id():
    value = next(_ids)
    yield value
    cleanup_audited_row(Article, value)


class TestFetchActivityPkLookup:
    def test_pk_lookup_finds_history_of_deleted_record(self, row_id):
        with Session(db.engine) as session:
            item = Article(id=row_id, name="v1")
            session.add(item)
            session.commit()

        with Session(db.engine) as session:
            item = session.get_one(Article, row_id)
            item.name = "v2"
            session.commit()

        with Session(db.engine) as session:
            session.delete(session.get_one(Article, row_id))
            session.commit()

        # Record no longer exists in article, yet pk lookup finds all 3 events.
        with Session(db.engine) as session:
            assert session.get(Article, row_id) is None
            rows = session.execute(audit.fetch_activity(Article, pk=row_id)).all()
            assert [r.verb for r in rows] == ["delete", "update", "insert"]
            assert all(r.row_key == [str(row_id)] for r in rows)

            # Single-element tuple, single-element list, and single-key mapping
            tuple_rows = session.execute(
                audit.fetch_activity(Article, pk=(row_id,))
            ).all()
            list_rows = session.execute(
                audit.fetch_activity(Article, pk=[row_id])
            ).all()
            dict_rows = session.execute(
                audit.fetch_activity(Article, pk={"id": row_id})
            ).all()
            assert [r.id for r in tuple_rows] == [r.id for r in rows]
            assert [r.id for r in list_rows] == [r.id for r in rows]
            assert [r.id for r in dict_rows] == [r.id for r in rows]

    def test_composite_pk_lookup_by_tuple_and_mapping(self):
        # CompositeKeyArticle defines PrimaryKeyConstraint("b", "a"): mapper.primary_key is (b, a),
        # while PostgreSQL row_key is sorted alphabetically as [a, b].
        a_val = next(_ids)
        b_val = f"key-{a_val}"
        other_a = next(_ids)
        try:
            with Session(db.engine) as session:
                session.add_all(
                    [
                        CompositeKeyArticle(a=a_val, b=b_val, name="target"),
                        CompositeKeyArticle(a=other_a, b=b_val, name="other"),
                    ]
                )
                session.commit()

            with Session(db.engine) as session:
                session.delete(session.get_one(CompositeKeyArticle, (b_val, a_val)))
                session.commit()

            with Session(db.engine) as session:
                by_tuple = session.execute(
                    audit.fetch_activity(CompositeKeyArticle, pk=(b_val, a_val))
                ).all()
                by_dict = session.execute(
                    audit.fetch_activity(
                        CompositeKeyArticle,
                        pk={"a": a_val, "b": b_val},
                    )
                ).all()
                assert [r.verb for r in by_tuple] == ["delete", "insert"]
                assert [r.id for r in by_dict] == [r.id for r in by_tuple]
        finally:
            with db.engine.begin() as conn:
                conn.execute(
                    sa.delete(CompositeKeyArticle.__table__).where(
                        CompositeKeyArticle.b == b_val
                    )
                )
                conn.execute(
                    sa.delete(audit.Activity.__table__).where(
                        audit.Activity.table_name == "composite_key_article",
                        audit.Activity.row_key.in_(
                            [[str(a_val), b_val], [str(other_a), b_val]]
                        ),
                    )
                )

    def test_jti_subclass_pk_lookup_covers_parent_and_child_tables(self):
        child_id = next(_ids)
        renamed_id = next(_ids)
        try:
            with Session(db.engine) as session:
                session.add_all(
                    [
                        JtiChild(id=child_id, name="p1", extra="c1"),
                        RenamedPkChild(id=renamed_id, name="p2", extra="r2"),
                    ]
                )
                session.commit()
            with Session(db.engine) as session:
                session.delete(session.get_one(JtiChild, child_id))
                session.delete(session.get_one(RenamedPkChild, renamed_id))
                session.commit()

            with Session(db.engine) as session:
                rows = session.execute(
                    audit.fetch_activity(JtiChild, pk=child_id)
                ).all()
                assert {r.table_name for r in rows} == {"jti_parent", "jti_child"}
                assert len(rows) == 4

                renamed_rows = session.execute(
                    audit.fetch_activity(RenamedPkChild, pk=renamed_id)
                ).all()
                renamed_by_child_key = session.execute(
                    audit.fetch_activity(RenamedPkChild, pk={"child_id": renamed_id})
                ).all()
                assert {r.table_name for r in renamed_rows} == {
                    "jti_parent",
                    "jti_renamed_child",
                }
                assert len(renamed_rows) == 4
                assert [r.id for r in renamed_by_child_key] == [
                    r.id for r in renamed_rows
                ]
        finally:
            with db.engine.begin() as conn:
                conn.execute(
                    sa.delete(audit.Activity.__table__).where(
                        audit.Activity.table_name.in_(
                            ["jti_parent", "jti_child", "jti_renamed_child"]
                        ),
                        audit.Activity.row_key.in_(
                            [[str(child_id)], [str(renamed_id)]]
                        ),
                    )
                )

    def test_pk_validation_errors(self, row_id):
        with Session(db.engine) as session:
            item = Article(id=row_id, name="x")
            session.add(item)
            session.commit()

            with pytest.raises(TypeError, match="pk"):
                audit.fetch_activity(item, pk=row_id)

        with pytest.raises(ValueError, match="primary key"):
            audit.fetch_activity(Article, pk=(1, 2))
        with pytest.raises(ValueError, match="primary key"):
            audit.fetch_activity(Article, pk=[1, 2])

        with pytest.raises(TypeError, match="composite primary key"):
            audit.fetch_activity(CompositeKeyArticle, pk=123)

        with pytest.raises(ValueError, match="primary key"):
            audit.fetch_activity(CompositeKeyArticle, pk=("only-b",))

        with pytest.raises(ValueError, match="primary key"):
            audit.fetch_activity(CompositeKeyArticle, pk={"a": 1})
        # Descendant JTI column name must not be accepted on the parent class
        with pytest.raises(ValueError, match="primary key"):
            audit.fetch_activity(JtiParent, pk={"child_id": 1})


class TestFetchActivityFilters:
    def test_verbs_actor_transaction_since_until_and_changed_columns(self, monkeypatch):
        user_id = next(_ids)
        try:
            # Write 3 distinct transactions with different actors, timestamps, and columns.
            with (
                audit.transaction_context(actor_id="alice"),
                Session(db.engine) as session,
            ):
                session.add(User(id=user_id, name="init", age=20))
                session.commit()

            with (
                audit.transaction_context(actor_id="bob"),
                Session(db.engine) as session,
            ):
                item = session.get_one(User, user_id)
                item.name = "renamed"
                session.commit()

            with (
                audit.transaction_context(actor_id="alice"),
                Session(db.engine) as session,
            ):
                item = session.get_one(User, user_id)
                item.age = 21
                session.commit()

            with Session(db.engine) as session:
                all_rows = session.execute(audit.fetch_activity(User, pk=user_id)).all()
                assert len(all_rows) == 3
                # Newest first: age update (alice), name update (bob), insert (alice)
                r_age, r_name, r_insert = all_rows

                # verbs (single string and iterable)
                assert [
                    r.id
                    for r in session.execute(
                        audit.fetch_activity(User, pk=user_id, verbs="update")
                    ).all()
                ] == [r_age.id, r_name.id]
                assert [
                    r.id
                    for r in session.execute(
                        audit.fetch_activity(
                            User, pk=user_id, verbs=["insert", "delete"]
                        )
                    ).all()
                ] == [r_insert.id]
                assert (
                    session.execute(
                        audit.fetch_activity(User, pk=user_id, verbs=[])
                    ).all()
                    == []
                )

                # actor_id
                assert [
                    r.id
                    for r in session.execute(
                        audit.fetch_activity(User, pk=user_id, actor_id="bob")
                    ).all()
                ] == [r_name.id]

                # transaction_id (single int and iterable)
                assert [
                    r.id
                    for r in session.execute(
                        audit.fetch_activity(
                            User, pk=user_id, transaction_id=r_name.transaction_id
                        )
                    ).all()
                ] == [r_name.id]
                assert [
                    r.id
                    for r in session.execute(
                        audit.fetch_activity(
                            User,
                            pk=user_id,
                            transaction_id=[
                                r_insert.transaction_id,
                                r_age.transaction_id,
                            ],
                        )
                    ).all()
                ] == [r_age.id, r_insert.id]

                # changed_columns (single string and iterable)
                assert [
                    r.id
                    for r in session.execute(
                        audit.fetch_activity(
                            User,
                            pk=user_id,
                            verbs="update",
                            changed_columns="name",
                        )
                    ).all()
                ] == [r_name.id]
                assert [
                    r.id
                    for r in session.execute(
                        audit.fetch_activity(
                            User,
                            pk=user_id,
                            verbs="update",
                            changed_columns=["name", "age"],
                        )
                    ).all()
                ] == [r_age.id, r_name.id]

                # since / until with naive UTC and timezone-aware datetime
                activity_tbl = audit.Activity.__table__
                base_utc = datetime(2026, 6, 1, 12, 0, 0)
                for row, offset_sec in (
                    (r_insert, 0),
                    (r_name, 60),
                    (r_age, 120),
                ):
                    session.execute(
                        sa.update(activity_tbl)
                        .where(activity_tbl.c.id == row.id)
                        .values(issued_at=base_utc + timedelta(seconds=offset_sec))
                    )
                session.flush()

                # Naive UTC bounds (inclusive)
                assert [
                    r.id
                    for r in session.execute(
                        audit.fetch_activity(
                            User,
                            pk=user_id,
                            since=base_utc + timedelta(seconds=30),
                            until=base_utc + timedelta(seconds=90),
                        )
                    ).all()
                ] == [r_name.id]

                # Timezone-aware (+07:00) converted to UTC properly
                tz_plus_7 = timezone(timedelta(hours=7))
                since_aware = (
                    (base_utc + timedelta(seconds=60))
                    .replace(tzinfo=UTC)
                    .astimezone(tz_plus_7)
                )
                assert [
                    r.id
                    for r in session.execute(
                        audit.fetch_activity(User, pk=user_id, since=since_aware)
                    ).all()
                ] == [r_age.id, r_name.id]

                # Chaining .limit() still works
                limited = session.execute(
                    audit.fetch_activity(User, pk=user_id, actor_id="alice").limit(1)
                ).all()
                assert [r.id for r in limited] == [r_age.id]

                # Pure read: getters are NOT invoked when running filtered fetch_activity
                def fail():
                    raise AssertionError("getter called during filtered fetch_activity")

                monkeypatch.setattr(audit, "get_metadata", fail)
                session.execute(
                    audit.fetch_activity(
                        User,
                        pk=user_id,
                        verbs=["update"],
                        actor_id="alice",
                        changed_columns=["age"],
                    )
                ).all()
        finally:
            cleanup_audited_row(User, user_id)

    def test_actor_id_filter_casts_int_and_uuid_on_text_actor_column(self, row_id):
        import uuid

        uid = uuid.uuid4()
        with (
            audit.transaction_context(actor_id=42),
            Session(db.engine) as session,
        ):
            session.add(Article(id=row_id, name="int-actor"))
            session.commit()
        with (
            audit.transaction_context(actor_id=uid),
            Session(db.engine) as session,
        ):
            session.get_one(Article, row_id).name = "uuid-actor"
            session.commit()

        with Session(db.engine) as session:
            int_rows = session.execute(
                audit.fetch_activity(Article, pk=row_id, actor_id=42)
            ).all()
            uuid_rows = session.execute(
                audit.fetch_activity(Article, pk=row_id, actor_id=uid)
            ).all()
            assert [r.verb for r in int_rows] == ["insert"]
            assert [r.verb for r in uuid_rows] == ["update"]

    def test_filter_validation_errors(self):
        with pytest.raises(ValueError, match="verb"):
            audit.fetch_activity(Article, verbs="bogus")
        with pytest.raises(TypeError, match="verbs"):
            audit.fetch_activity(Article, verbs=123)  # ty: ignore[invalid-argument-type]
        with pytest.raises(TypeError, match="transaction_id"):
            audit.fetch_activity(Article, transaction_id=True)
        with pytest.raises(TypeError, match="since"):
            audit.fetch_activity(Article, since="2026-01-01")  # ty: ignore[invalid-argument-type]
        with pytest.raises(TypeError, match="until"):
            audit.fetch_activity(Article, until=12345)  # ty: ignore[invalid-argument-type]
        with pytest.raises(ValueError, match="changed_columns"):
            audit.fetch_activity(Article, changed_columns=[""])


class TestFetchActivitySTIDiscriminator:
    def test_sti_subclass_filters_by_polymorphic_discriminator(self, tmp_path):
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_id_getter=lambda: "tester",
            client_address_getter=lambda: None,
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Vehicle(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "sti_vehicle"
                id: Mapped[int] = mapped_column(primary_key=True)
                kind: Mapped[str] = mapped_column("vehicle_kind", sa.String(32))
                name: Mapped[str]
                __mapper_args__: ClassVar[dict[str, Any]] = {
                    "polymorphic_on": "kind",
                    "polymorphic_identity": "vehicle",
                }

            class Car(Vehicle):
                __mapper_args__: ClassVar[dict[str, Any]] = {
                    "polymorphic_identity": "car"
                }

            class SportsCar(Car):
                __mapper_args__: ClassVar[dict[str, Any]] = {
                    "polymorphic_identity": "sports_car"
                }

            class Truck(Vehicle):
                __mapper_args__: ClassVar[dict[str, Any]] = {
                    "polymorphic_identity": "truck"
                }

            project.init_audit()
            project.revision("1")
            project.upgrade()

            with Session(project.db.engine) as s:
                s.add_all(
                    [
                        Vehicle(id=1, name="generic"),
                        Car(id=2, name="civic"),
                        SportsCar(id=3, name="porsche"),
                        Truck(id=4, name="volvo"),
                    ]
                )
                s.commit()

            # Update non-discriminator column (discriminator only in old_data)
            with Session(project.db.engine) as s:
                s.get_one(Car, 2).name = "accord"
                s.get_one(SportsCar, 3).name = "ferrari"
                s.get_one(Truck, 4).name = "scania"
                s.commit()

            # Delete truck id=4, then reuse id=4 for a Car!
            with Session(project.db.engine) as s:
                s.delete(s.get_one(Truck, 4))
                s.commit()
            with Session(project.db.engine) as s:
                s.add(Car(id=4, name="reused-car"))
                s.commit()

            with Session(project.db.engine) as s:
                # Base class returns ALL activities for the table
                all_rows = s.execute(local_audit.fetch_activity(Vehicle)).all()
                assert len(all_rows) == 9

                # Car returns Car + descendant SportsCar (ids 2, 3, and reused 4's Car insert)
                car_rows = s.execute(local_audit.fetch_activity(Car)).all()
                assert {(r.verb, tuple(r.row_key)) for r in car_rows} == {
                    ("insert", ("2",)),
                    ("update", ("2",)),
                    ("insert", ("3",)),
                    ("update", ("3",)),
                    ("insert", ("4",)),
                }

                # SportsCar returns only SportsCar (id 3)
                sports_rows = s.execute(local_audit.fetch_activity(SportsCar)).all()
                assert [(r.verb, tuple(r.row_key)) for r in sports_rows] == [
                    ("update", ("3",)),
                    ("insert", ("3",)),
                ]

                # Truck returns only Truck (id 4 insert/update/delete, NOT the reused Car!)
                truck_rows = s.execute(local_audit.fetch_activity(Truck)).all()
                assert [(r.verb, tuple(r.row_key)) for r in truck_rows] == [
                    ("delete", ("4",)),
                    ("update", ("4",)),
                    ("insert", ("4",)),
                ]

                # Instance query on Car(id=4) excludes prior deleted Truck(id=4)!
                reused_car = s.get_one(Car, 4)
                inst_rows = s.execute(local_audit.fetch_activity(reused_car)).all()
                assert [(r.verb, tuple(r.row_key)) for r in inst_rows] == [
                    ("insert", ("4",))
                ]

                # Class + pk query on Truck(pk=4) finds only the deleted Truck's history!
                pk_truck_rows = s.execute(local_audit.fetch_activity(Truck, pk=4)).all()
                assert [(r.verb, tuple(r.row_key)) for r in pk_truck_rows] == [
                    ("delete", ("4",)),
                    ("update", ("4",)),
                    ("insert", ("4",)),
                ]

            # TRUNCATE is visible to STI subclass class queries (not pk/instance queries)
            with Session(project.db.engine) as s:
                s.execute(sa.text("TRUNCATE TABLE sti_vehicle"))
                s.commit()

            with Session(project.db.engine) as s:
                car_trunc = s.execute(
                    local_audit.fetch_activity(Car, verbs="truncate")
                ).all()
                assert [r.verb for r in car_trunc] == ["truncate"]
                # pk lookup still excludes table-wide TRUNCATE (row_key='[]')
                assert (
                    s.execute(
                        local_audit.fetch_activity(Car, pk=2, verbs="truncate")
                    ).all()
                    == []
                )

    def test_sti_skips_discriminator_filter_when_base_excludes_discriminator(
        self, tmp_path
    ):
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_id_getter=lambda: "tester",
            client_address_getter=lambda: None,
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Base(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "sti_excl_base"
                __audit_args__: ClassVar[dict[str, Any]] = {
                    "exclude": ["kind", "secret"]
                }
                id: Mapped[int] = mapped_column(primary_key=True)
                kind: Mapped[str]
                name: Mapped[str]
                secret: Mapped[str | None]
                __mapper_args__: ClassVar[dict[str, Any]] = {
                    "polymorphic_on": "kind",
                    "polymorphic_identity": "base",
                }

            class Sub(Base):
                __audit_args__: ClassVar[dict[str, Any]] = {"exclude": ["secret"]}
                __mapper_args__: ClassVar[dict[str, Any]] = {
                    "polymorphic_identity": "sub"
                }

            project.init_audit()
            project.revision("1")
            project.upgrade()

            with Session(project.db.engine) as s:
                s.add(Sub(id=1, name="hello", secret="s"))
                s.commit()

            with Session(project.db.engine) as s:
                rows = s.execute(local_audit.fetch_activity(Sub)).all()
                assert len(rows) == 1
                assert rows[0].verb == "insert"

    def test_sti_integer_discriminator_and_type_change_update(self, tmp_path):
        local_audit = PostgreSQLAudit(
            schema_name=audit.schema_name,
            actor_id_getter=lambda: "tester",
            client_address_getter=lambda: None,
        )
        with migration_project(tmp_path / "m", local_audit) as project:

            class Node(project.db.Model, Audit):  # ty: ignore[unsupported-base]
                __tablename__ = "sti_int_node"
                id: Mapped[int] = mapped_column(primary_key=True)
                kind: Mapped[int]
                label: Mapped[str]
                __mapper_args__: ClassVar[dict[str, Any]] = {
                    "polymorphic_on": "kind",
                    "polymorphic_identity": 0,
                }

            class FolderNode(Node):
                __mapper_args__: ClassVar[dict[str, Any]] = {"polymorphic_identity": 1}

            class FileNode(Node):
                __mapper_args__: ClassVar[dict[str, Any]] = {"polymorphic_identity": 2}

            project.init_audit()
            project.revision("1")
            project.upgrade()

            with Session(project.db.engine) as s:
                s.add_all(
                    [FolderNode(id=1, label="docs"), FileNode(id=2, label="a.txt")]
                )
                s.commit()

            # Change discriminator of id=1 from 1 (FolderNode) to 2 (FileNode)
            with Session(project.db.engine) as s:
                s.execute(sa.update(Node.__table__).where(Node.id == 1).values(kind=2))
                s.commit()

            with Session(project.db.engine) as s:
                folder_rows = s.execute(local_audit.fetch_activity(FolderNode)).all()
                file_rows = s.execute(local_audit.fetch_activity(FileNode)).all()
                # Transition update is visible to both FolderNode (old) and FileNode (new)
                assert [(r.verb, tuple(r.row_key)) for r in folder_rows] == [
                    ("update", ("1",)),
                    ("insert", ("1",)),
                ]
                assert [(r.verb, tuple(r.row_key)) for r in file_rows] == [
                    ("update", ("1",)),
                    ("insert", ("2",)),
                ]
