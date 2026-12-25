import logging
import types
import uuid
from typing import cast

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DataError, IntegrityError, OperationalError
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    relationship,
    synonym,
)

from flask_postgresql_audit import Audit, PostgreSQLAudit, core
from flask_postgresql_audit.core import is_session_modified

from .app import (
    Article,
    CascadeChild,
    CascadeParent,
    CompositeKeyArticle,
    Counter,
    File,
    Folder,
    JsonbArticle,
    JtiChild,
    JtiParent,
    NullifyChild,
    PublicThing,
    RenamedPkChild,
    StringKeyArticle,
    Tagged,
    Thing,
    UuidArticle,
    audit,
    db,
)


@pytest.fixture
def audit_getters(monkeypatch):
    monkeypatch.setattr(audit, "get_actor_id", lambda: "test_actor")
    monkeypatch.setattr(audit, "get_client_addr", lambda: "127.0.0.1")


def cleanup_audited_row(model_cls: type[Audit], row_id: int) -> None:
    activity = audit.Activity.__table__
    transaction = audit.Transaction.__table__
    model_table = model_cls.__table__
    schema_name = model_table.schema or "public"
    row_key = [str(row_id)]

    with db.engine.begin() as connection:
        connection.execute(sa.text("SET LOCAL flask_pga.enable_audit = 'false'"))
        connection.execute(sa.delete(model_table).where(model_table.c.id == row_id))
        rows = connection.execute(
            sa.select(activity.c.id, activity.c.transaction_id).where(
                activity.c.schema_name == schema_name,
                activity.c.table_name == model_cls.__tablename__,
                activity.c.row_key == row_key,
            )
        ).all()
        if rows:
            connection.execute(
                sa.delete(activity).where(activity.c.id.in_([row.id for row in rows]))
            )
        tx_ids = {row.transaction_id for row in rows if row.transaction_id is not None}
        if tx_ids:
            connection.execute(
                sa.delete(activity).where(activity.c.transaction_id.in_(tx_ids))
            )
            connection.execute(
                sa.delete(transaction).where(transaction.c.id.in_(tx_ids))
            )


def assert_activity_has_transaction(model_cls: type[Audit], row_id: int) -> None:
    with Session(db.engine) as session:
        activities = session.scalars(
            sa.select(audit.Activity).where(
                audit.Activity.schema_name == (model_cls.__table__.schema or "public"),
                audit.Activity.table_name == model_cls.__tablename__,
                audit.Activity.row_key == [str(row_id)],
            )
        ).all()
        assert len(activities) == 1
        activity = activities[0]
        assert activity.transaction_id is not None
        transaction = session.get(audit.Transaction, activity.transaction_id)
        assert transaction is not None
        assert transaction.actor_id == "test_actor"
        assert str(transaction.client_addr) == "127.0.0.1"


class TestClientAddr:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("", None),
            ("   ", None),
            (None, None),
            ("127.0.0.1", "127.0.0.1"),
            (" 192.0.2.10 ", "192.0.2.10"),
            ("2001:db8::1", "2001:db8::1"),
            ("10.0.0.1/24", "10.0.0.1/24"),
            # PostgreSQL does not accept such a prefix length for IPv6.
            ("2001:db8::1/064", "2001:db8::1/64"),
            ("::1/0128", "::1"),
            ("10.0.0.1/024", "10.0.0.1/24"),
        ],
    )
    def test_client_addr_is_normalized_and_validated(
        self, monkeypatch, value, expected
    ):
        row_id = 880101
        monkeypatch.setattr(audit, "get_actor_id", lambda: "test_actor")
        monkeypatch.setattr(audit, "get_client_addr", lambda: value)
        try:
            with Session(db.engine) as session:
                session.add(Article(id=row_id, name="client-addr"))
                session.commit()

            with Session(db.engine) as session:
                activity = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(row_id)],
                    )
                ).one()
                assert activity.transaction_id is not None
                transaction = session.get(audit.Transaction, activity.transaction_id)
                assert transaction is not None
                if expected is None:
                    assert transaction.client_addr is None
                else:
                    assert str(transaction.client_addr) == expected
        finally:
            cleanup_audited_row(Article, row_id)

    @pytest.mark.parametrize(
        "value",
        [
            "203.0.113.1, 10.0.0.1",
            "fe80::1%eth0",
            "10.0.0.1/255.0.0.0",
        ],
    )
    def test_invalid_client_addr_warns_and_stores_none(
        self, monkeypatch, caplog, value
    ):
        row_id = 880102
        monkeypatch.setattr(audit, "get_actor_id", lambda: "test_actor")
        monkeypatch.setattr(audit, "get_client_addr", lambda: value)
        monkeypatch.setattr(core.logger, "disabled", False)
        try:
            with (
                caplog.at_level(logging.WARNING, logger="flask_postgresql_audit.core"),
                Session(db.engine) as session,
            ):
                session.add(Article(id=row_id, name="invalid-client-addr"))
                session.commit()

            assert "client" in caplog.text.lower()
            with Session(db.engine) as session:
                activity = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(row_id)],
                    )
                ).one()
                assert activity.transaction_id is not None
                transaction = session.get(audit.Transaction, activity.transaction_id)
                assert transaction is not None
                assert transaction.client_addr is None
        finally:
            cleanup_audited_row(Article, row_id)


class TestSessionModified:
    def test_clean_loaded_audit_objects_are_not_inspected(self, article, monkeypatch):
        db.session.expire_all()
        loaded = db.session.scalars(sa.select(Article)).all()
        assert loaded

        def fail(obj):
            raise AssertionError("clean audit object was inspected")

        monkeypatch.setattr("flask_postgresql_audit.core.get_modified_columns", fail)
        assert is_session_modified(db.session()) is False

    def test_dirty_audit_object_is_modified(self, article):
        article.name = "changed"
        assert is_session_modified(db.session()) is True


class TestDescriptorSynonyms:
    def test_descriptor_synonyms_do_not_break_session_modified(self):
        class Desc:
            def __get__(self, obj, cls):
                return obj.x

        class Base(DeclarativeBase):
            pass

        class Plain(Base):
            __tablename__ = "plain_synonym"
            id: Mapped[int] = mapped_column(primary_key=True)
            x: Mapped[int] = mapped_column()
            xs = synonym("x", descriptor=Desc())

        class Audited(Base, Audit):
            __tablename__ = "audited_synonym"
            id: Mapped[int] = mapped_column(primary_key=True)
            x: Mapped[int] = mapped_column()
            xs = synonym("x", descriptor=Desc())

        engine = sa.create_engine("sqlite://")
        Base.metadata.create_all(engine)
        audit.remove_listeners()
        try:
            with Session(engine) as session:
                plain = Plain(id=1, x=1)
                session.add(plain)
                assert is_session_modified(session) is False
                session.flush()
                plain.x = 2
                assert is_session_modified(session) is False
                session.flush()
                session.delete(plain)
                assert is_session_modified(session) is False
                session.flush()

                audited = Audited(id=1, x=1)
                session.add(audited)
                assert is_session_modified(session) is True
                session.flush()
                audited.x = 2
                assert is_session_modified(session) is True
                session.flush()
                session.delete(audited)
                assert is_session_modified(session) is True
                session.flush()
        finally:
            audit.attach_listeners()


class TestNoBackrefCollection:
    def test_passive_deletes_all_skips_cascade_tracking(self):
        class Base(DeclarativeBase):
            pass

        class PassiveFolder(Base):
            __tablename__ = "passive_folder"
            id: Mapped[int] = mapped_column(primary_key=True)
            files: Mapped[list["PassiveFile"]] = relationship(passive_deletes="all")

        class PassiveFile(Base, Audit):
            __tablename__ = "passive_file"
            id: Mapped[int] = mapped_column(primary_key=True)
            folder_id: Mapped[int | None] = mapped_column(
                sa.ForeignKey("passive_folder.id")
            )

        assert core._has_audited_delete_cascade(PassiveFolder(id=1)) is False

    def test_non_audited_parent_collection_change_gets_transaction(self, audit_getters):
        with Session(db.engine) as session:
            folder = Folder(name="no-backref-folder")
            file = File(name="no-backref-file")
            session.add_all([folder, file])
            session.commit()
            folder_id = folder.id
            file_id = file.id

        try:
            with Session(db.engine) as session:
                folder = session.get(Folder, folder_id)
                file = session.get(File, file_id)
                assert folder is not None
                assert file is not None
                folder.files.append(file)
                session.commit()

            with Session(db.engine) as session:
                activities = session.scalars(
                    sa.select(audit.Activity)
                    .where(
                        audit.Activity.table_name == "file",
                        audit.Activity.row_key == [str(file_id)],
                    )
                    .order_by(audit.Activity.id)
                ).all()
                assert [activity.verb for activity in activities] == [
                    "insert",
                    "update",
                ]
                for activity in activities:
                    assert activity.transaction_id is not None
                    transaction = session.get(
                        audit.Transaction, activity.transaction_id
                    )
                    assert transaction is not None
                    assert transaction.actor_id == "test_actor"
                    assert str(transaction.client_addr) == "127.0.0.1"
        finally:
            cleanup_audited_row(File, file_id)
            with db.engine.begin() as connection:
                connection.execute(
                    sa.delete(Folder.__table__).where(Folder.id == folder_id)
                )

    def test_deleting_non_audited_parent_gets_transaction_for_child_update(
        self, audit_getters
    ):
        with Session(db.engine) as session:
            folder = Folder(name="delete-folder")
            file = File(name="child-file")
            folder.files.append(file)
            session.add(folder)
            session.commit()
            folder_id = folder.id
            file_id = file.id

        try:
            with Session(db.engine) as session:
                folder = session.get(Folder, folder_id)
                assert folder is not None
                assert "files" in sa.inspect(folder).unloaded
                session.delete(folder)
                session.commit()

            with Session(db.engine) as session:
                file = session.get(File, file_id)
                assert file is not None
                assert file.folder_id is None
                activities = session.scalars(
                    sa.select(audit.Activity)
                    .where(
                        audit.Activity.table_name == "file",
                        audit.Activity.row_key == [str(file_id)],
                    )
                    .order_by(audit.Activity.id)
                ).all()
                assert [activity.verb for activity in activities] == [
                    "insert",
                    "update",
                ]
                for activity in activities:
                    assert activity.transaction_id is not None
                    transaction = session.get(
                        audit.Transaction, activity.transaction_id
                    )
                    assert transaction is not None
                    assert transaction.actor_id == "test_actor"
                    assert str(transaction.client_addr) == "127.0.0.1"
        finally:
            cleanup_audited_row(File, file_id)
            with db.engine.begin() as connection:
                connection.execute(
                    sa.delete(Folder.__table__).where(Folder.id == folder_id)
                )


class TestRawAndCascadeAttribution:
    def test_session_raw_sql_statements_keep_attribution(self, audit_getters):
        row_id = 882001
        try:
            with Session(db.engine) as session:
                session.execute(
                    sa.text("INSERT INTO article (id, name) VALUES (:id, :name)"),
                    {"id": row_id, "name": "raw-insert"},
                )
                session.commit()
            with Session(db.engine) as session:
                session.execute(
                    sa.text("UPDATE article SET name = :name WHERE id = :id"),
                    {"id": row_id, "name": "raw-update"},
                )
                session.commit()
            with Session(db.engine) as session:
                session.execute(
                    sa.text("DELETE FROM article WHERE id = :id"),
                    {"id": row_id},
                )
                session.commit()

            with Session(db.engine) as session:
                activities = session.scalars(
                    sa.select(audit.Activity)
                    .where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(row_id)],
                    )
                    .order_by(audit.Activity.id)
                ).all()
                assert [activity.verb for activity in activities] == [
                    "insert",
                    "update",
                    "delete",
                ]
                for activity in activities:
                    assert activity.transaction_id is not None
                    transaction = session.get(
                        audit.Transaction, activity.transaction_id
                    )
                    assert transaction is not None
                    assert transaction.actor_id == "test_actor"
                    assert str(transaction.client_addr) == "127.0.0.1"
        finally:
            cleanup_audited_row(Article, row_id)

    def test_core_connection_raw_sql_gets_placeholder_transaction(self):
        row_id = 882002
        try:
            with db.engine.begin() as connection:
                connection.execute(
                    sa.text("INSERT INTO article (id, name) VALUES (:id, :name)"),
                    {"id": row_id, "name": "raw-core"},
                )

            with Session(db.engine) as session:
                activity = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(row_id)],
                    )
                ).one()
                assert activity.transaction_id is not None
                transaction = session.get(audit.Transaction, activity.transaction_id)
                assert transaction is not None
                assert transaction.actor_id is None
                assert transaction.client_addr is None
        finally:
            cleanup_audited_row(Article, row_id)

    def test_orm_delete_non_audited_parent_cascade_keeps_attribution(
        self, audit_getters
    ):
        parent_id = 883001
        cascade_id = 883011
        nullify_id = 883012
        try:
            with Session(db.engine) as session:
                session.add(CascadeParent(id=parent_id, name="parent"))
                session.flush()
                session.add_all(
                    [
                        CascadeChild(
                            id=cascade_id, parent_id=parent_id, name="cascade"
                        ),
                        NullifyChild(
                            id=nullify_id, parent_id=parent_id, name="nullify"
                        ),
                    ]
                )
                session.commit()

            with Session(db.engine) as session:
                parent = session.get(CascadeParent, parent_id)
                assert parent is not None
                session.delete(parent)
                session.commit()

            with Session(db.engine) as session:
                for model, row_id, expected_verb in (
                    (CascadeChild, cascade_id, "delete"),
                    (NullifyChild, nullify_id, "update"),
                ):
                    activities = session.scalars(
                        sa.select(audit.Activity)
                        .where(
                            audit.Activity.table_name == model.__tablename__,
                            audit.Activity.row_key == [str(row_id)],
                        )
                        .order_by(audit.Activity.id)
                    ).all()
                    assert activities[-1].verb == expected_verb
                    for activity in activities:
                        assert activity.transaction_id is not None
                        transaction = session.get(
                            audit.Transaction, activity.transaction_id
                        )
                        assert transaction is not None
                        assert transaction.actor_id == "test_actor"
                        assert str(transaction.client_addr) == "127.0.0.1"
        finally:
            cleanup_audited_row(CascadeChild, cascade_id)
            cleanup_audited_row(NullifyChild, nullify_id)

    def test_later_session_write_upgrades_placeholder_transaction(self, audit_getters):
        first_id = 885001
        second_id = 885002
        try:
            with Session(db.engine) as session:
                session.connection().execute(
                    sa.text("INSERT INTO article (id, name) VALUES (:id, :name)"),
                    {"id": first_id, "name": "core-in-session"},
                )
                session.add(Article(id=second_id, name="orm-after-core"))
                session.commit()

            with Session(db.engine) as session:
                activities = session.scalars(
                    sa.select(audit.Activity)
                    .where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key.in_([[str(first_id)], [str(second_id)]]),
                    )
                    .order_by(audit.Activity.id)
                ).all()
                assert len(activities) == 2
                transaction_ids = {a.transaction_id for a in activities}
                assert len(transaction_ids) == 1
                assert None not in transaction_ids
                transaction = session.get(
                    audit.Transaction, next(iter(transaction_ids))
                )
                assert transaction is not None
                assert transaction.actor_id == "test_actor"
                assert str(transaction.client_addr) == "127.0.0.1"
        finally:
            cleanup_audited_row(Article, first_id)
            cleanup_audited_row(Article, second_id)

    def test_unrelated_sqlite_session_is_not_audited(self):
        engine = sa.create_engine("sqlite://")

        class Base(DeclarativeBase):
            pass

        class Note(Base):
            __tablename__ = "raw_sqlite_note"
            id: Mapped[int] = mapped_column(primary_key=True)
            name: Mapped[str | None]

        Base.metadata.create_all(engine)
        try:
            with Session(engine) as session:
                session.add(Note(id=1, name="before"))
                session.flush()
                session.execute(
                    sa.text("UPDATE raw_sqlite_note SET name = :name WHERE id = :id"),
                    {"name": "after", "id": 1},
                )
                session.commit()

            with engine.connect() as connection:
                assert (
                    connection.scalar(
                        sa.text("SELECT name FROM raw_sqlite_note WHERE id = 1")
                    )
                    == "after"
                )
        finally:
            engine.dispose()

    def test_unbound_session_for_other_sqlite_bind_is_untouched(self):
        engine = sa.create_engine("sqlite://")

        class Base(DeclarativeBase):
            pass

        class Note(Base):
            __tablename__ = "unbound_sqlite_note"
            id: Mapped[int] = mapped_column(primary_key=True)
            name: Mapped[str | None]

        Base.metadata.create_all(engine)
        try:
            with Session(binds={Note: engine}) as session:
                session.add(Note(id=1, name="before"))
                session.flush()
                session.execute(
                    sa.update(Note).where(Note.id == 1).values(name="after")
                )
                session.commit()

            with engine.connect() as connection:
                assert (
                    connection.scalar(
                        sa.text("SELECT name FROM unbound_sqlite_note WHERE id = 1")
                    )
                    == "after"
                )
        finally:
            engine.dispose()

    def test_mixed_bind_session_audits_only_main_postgres_bind(self, audit_getters):
        sqlite_engine = sa.create_engine("sqlite://")

        class OtherBase(DeclarativeBase):
            pass

        class OtherNote(OtherBase):
            __tablename__ = "mixed_bind_sqlite_note"
            id: Mapped[int] = mapped_column(primary_key=True)
            name: Mapped[str | None]

        OtherBase.metadata.create_all(sqlite_engine)
        row_id = 889001
        try:
            with Session(
                binds={
                    audit.Transaction: db.engine,
                    Article: db.engine,
                    OtherNote: sqlite_engine,
                }
            ) as session:
                with db.engine.connect() as connection:
                    count_before = connection.scalar(
                        sa.select(sa.func.count()).select_from(
                            audit.Transaction.__table__
                        )
                    )
                assert count_before is not None

                session.add(OtherNote(id=1, name="other"))
                session.commit()

                with db.engine.connect() as connection:
                    count_after_other = connection.scalar(
                        sa.select(sa.func.count()).select_from(
                            audit.Transaction.__table__
                        )
                    )
                assert count_after_other == count_before

                session.add(Article(id=row_id, name="mixed-main"))
                session.commit()

            with db.engine.connect() as connection:
                count_after = connection.scalar(
                    sa.select(sa.func.count()).select_from(audit.Transaction.__table__)
                )
            assert count_after == count_before + 1

            with Session(db.engine) as session:
                activity = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(row_id)],
                    )
                ).one()
                assert activity.transaction_id is not None
                transaction = session.get(audit.Transaction, activity.transaction_id)
                assert transaction is not None
                assert transaction.actor_id == "test_actor"
                assert str(transaction.client_addr) == "127.0.0.1"
        finally:
            cleanup_audited_row(Article, row_id)
            sqlite_engine.dispose()

    def test_deeply_nested_cte_scanner_fails_safe(self):
        sql = "WITH x AS (" * 1200 + "SELECT 1" + ")" * 1200 + " SELECT 1"
        assert core._is_dml_statement(sa.text(sql)) is True

    def test_old_transaction_row_is_not_reused_or_overwritten(self, audit_getters):
        core_id = 888001
        session_id = 888002
        prefix = audit.context["schema_prefix"]
        with db.engine.connect() as connection:
            transaction = connection.begin()
            try:
                inserted = connection.execute(
                    sa.text(
                        "INSERT INTO "
                        f"{prefix}pga_transaction "
                        "(native_transaction_id, issued_at, actor_id, client_addr) "
                        "VALUES (pg_current_xact_id(), "
                        "(NOW() AT TIME ZONE 'UTC') - INTERVAL '400 days', "
                        "NULL, NULL) RETURNING id, issued_at"
                    )
                ).one()
                old_tx_id = inserted.id
                old_issued_at = inserted.issued_at

                connection.execute(
                    sa.text("INSERT INTO article (id, name) VALUES (:id, :name)"),
                    {"id": core_id, "name": "core-old-tx"},
                )
                with Session(bind=connection) as session:
                    session.add(Article(id=session_id, name="session-old-tx"))
                    session.flush()

                activity = audit.Activity.__table__
                new_tx_ids = set()
                for row_id in (core_id, session_id):
                    transaction_id = connection.execute(
                        sa.select(activity.c.transaction_id).where(
                            activity.c.table_name == "article",
                            activity.c.row_key == [str(row_id)],
                        )
                    ).scalar_one()
                    assert transaction_id is not None
                    assert transaction_id != old_tx_id
                    new_tx_ids.add(transaction_id)
                assert len(new_tx_ids) == 1
                new_tx = connection.execute(
                    sa.select(audit.Transaction.__table__).where(
                        audit.Transaction.__table__.c.id == next(iter(new_tx_ids))
                    )
                ).one()
                assert new_tx.actor_id == "test_actor"
                assert str(new_tx.client_addr) == "127.0.0.1"

                old = connection.execute(
                    sa.select(audit.Transaction.__table__).where(
                        audit.Transaction.__table__.c.id == old_tx_id
                    )
                ).one()
                assert old.actor_id is None
                assert old.client_addr is None
                assert old.issued_at == old_issued_at
            finally:
                transaction.rollback()

    def test_transaction_lookup_is_independent_of_session_timezone(self, audit_getters):
        row_id = 888003
        try:
            with Session(db.engine) as session:
                session.execute(sa.text("SET TimeZone = 'Pacific/Kiritimati'"))
                session.add(Article(id=row_id, name="kiritimati"))
                session.commit()

            with Session(db.engine) as session:
                activity = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(row_id)],
                    )
                ).one()
                assert activity.transaction_id is not None
                transaction = session.get(audit.Transaction, activity.transaction_id)
                assert transaction is not None
                assert transaction.actor_id == "test_actor"
                assert str(transaction.client_addr) == "127.0.0.1"
        finally:
            cleanup_audited_row(Article, row_id)

    def test_update_jsonb_changed_data_stores_full_new_value(self):
        item = JsonbArticle(meta={"a": 1, "b": 2, "tags": ["x", "y"]})
        db.session.add(item)
        db.session.commit()
        item.meta = {"a": 1, "tags": ["x"]}
        db.session.commit()

        activity = db.session.scalars(
            sa.select(audit.Activity)
            .where(
                audit.Activity.table_name == "jsonb_article",
                audit.Activity.row_key == [str(item.id)],
                audit.Activity.verb == "update",
            )
            .order_by(audit.Activity.id.desc())
        ).first()
        assert activity is not None
        assert activity.old_data["meta"] == {
            "a": 1,
            "b": 2,
            "tags": ["x", "y"],
        }
        assert activity.changed_data["meta"] == {"a": 1, "tags": ["x"]}

    def test_session_cte_insert_keeps_attribution(self, audit_getters):
        row_id = 885003
        try:
            with Session(db.engine) as session:
                session.execute(
                    sa.text(
                        "WITH target AS ("
                        "SELECT :id AS id, :name AS name"
                        ") INSERT INTO article (id, name) "
                        "SELECT id, name FROM target"
                    ),
                    {"id": row_id, "name": "cte-insert"},
                )
                session.commit()

            with Session(db.engine) as session:
                activity = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(row_id)],
                    )
                ).one()
                assert activity.transaction_id is not None
                transaction = session.get(audit.Transaction, activity.transaction_id)
                assert transaction is not None
                assert transaction.actor_id == "test_actor"
                assert str(transaction.client_addr) == "127.0.0.1"
        finally:
            cleanup_audited_row(Article, row_id)

    def test_read_only_cte_query_with_lookalike_keywords_is_not_dml(self):
        with Session(db.engine) as session:
            session.execute(sa.text("SET TRANSACTION READ ONLY"))
            rows = session.execute(
                sa.text(
                    "/* INSERT INTO article VALUES (-1, 'x') */ "
                    'WITH "update" AS ('
                    "SELECT id FROM article "
                    "WHERE id = -1 AND name = 'delete' "
                    "OR name = E'insert' OR name = $$update$$"
                    ') SELECT id FROM "update" FOR UPDATE'
                )
            ).all()
            assert rows == []

    def test_bulk_delete_non_audited_parent_cascade_keeps_attribution(
        self, audit_getters
    ):
        parent_id = 886001
        cascade_id = 886011
        nullify_id = 886012
        try:
            with Session(db.engine) as session:
                session.add(CascadeParent(id=parent_id, name="parent"))
                session.flush()
                session.add_all(
                    [
                        CascadeChild(
                            id=cascade_id, parent_id=parent_id, name="cascade"
                        ),
                        NullifyChild(
                            id=nullify_id, parent_id=parent_id, name="nullify"
                        ),
                    ]
                )
                session.commit()

            with Session(db.engine) as session:
                session.execute(
                    sa.delete(CascadeParent).where(CascadeParent.id == parent_id)
                )
                session.commit()

            with Session(db.engine) as session:
                for model, row_id, expected_verb in (
                    (CascadeChild, cascade_id, "delete"),
                    (NullifyChild, nullify_id, "update"),
                ):
                    activities = session.scalars(
                        sa.select(audit.Activity)
                        .where(
                            audit.Activity.table_name == model.__tablename__,
                            audit.Activity.row_key == [str(row_id)],
                        )
                        .order_by(audit.Activity.id)
                    ).all()
                    assert activities[-1].verb == expected_verb
                    for activity in activities:
                        assert activity.transaction_id is not None
                        transaction = session.get(
                            audit.Transaction, activity.transaction_id
                        )
                        assert transaction is not None
                        assert transaction.actor_id == "test_actor"
                        assert str(transaction.client_addr) == "127.0.0.1"
        finally:
            cleanup_audited_row(CascadeChild, cascade_id)
            cleanup_audited_row(NullifyChild, nullify_id)

    def test_core_empty_delete_does_not_create_placeholder(self):
        with db.engine.begin() as connection:
            before = connection.scalar(
                sa.select(sa.func.count()).select_from(audit.Transaction.__table__)
            )
            connection.execute(
                sa.text("DELETE FROM article WHERE id = :id"), {"id": -1}
            )
            after = connection.scalar(
                sa.select(sa.func.count()).select_from(audit.Transaction.__table__)
            )
            assert after == before

    def test_core_excluded_only_update_does_not_create_placeholder(self):
        row_id = 887001
        try:
            with db.engine.begin() as connection:
                connection.execute(
                    sa.text("INSERT INTO tagged (id, secret) VALUES (:id, :secret)"),
                    {"id": row_id, "secret": "initial"},
                )
            with db.engine.begin() as connection:
                before = connection.scalar(
                    sa.select(sa.func.count()).select_from(audit.Transaction.__table__)
                )
                connection.execute(
                    sa.text("UPDATE tagged SET secret = :secret WHERE id = :id"),
                    {"id": row_id, "secret": "changed"},
                )
                after = connection.scalar(
                    sa.select(sa.func.count()).select_from(audit.Transaction.__table__)
                )
                assert after == before
        finally:
            cleanup_audited_row(Tagged, row_id)

    def test_core_delete_non_audited_parent_cascade_gets_placeholder(self):
        parent_id = 884001
        cascade_id = 884011
        nullify_id = 884012
        try:
            with Session(db.engine) as session:
                session.add(CascadeParent(id=parent_id, name="parent"))
                session.flush()
                session.add_all(
                    [
                        CascadeChild(
                            id=cascade_id, parent_id=parent_id, name="cascade"
                        ),
                        NullifyChild(
                            id=nullify_id, parent_id=parent_id, name="nullify"
                        ),
                    ]
                )
                session.commit()

            with db.engine.begin() as connection:
                connection.execute(
                    sa.text("DELETE FROM cascade_parent WHERE id = :id"),
                    {"id": parent_id},
                )

            with Session(db.engine) as session:
                for model, row_id, expected_verb in (
                    (CascadeChild, cascade_id, "delete"),
                    (NullifyChild, nullify_id, "update"),
                ):
                    activity = session.scalars(
                        sa.select(audit.Activity)
                        .where(
                            audit.Activity.table_name == model.__tablename__,
                            audit.Activity.row_key == [str(row_id)],
                        )
                        .order_by(audit.Activity.id.desc())
                    ).first()
                    assert activity is not None
                    assert activity.verb == expected_verb
                    assert activity.transaction_id is not None
                    transaction = session.get(
                        audit.Transaction, activity.transaction_id
                    )
                    assert transaction is not None
                    assert transaction.actor_id is None
                    assert transaction.client_addr is None
        finally:
            cleanup_audited_row(CascadeChild, cascade_id)
            cleanup_audited_row(NullifyChild, nullify_id)


class TestUpdateTriggerMatching:
    def test_multi_row_update_pairs_rows_by_primary_key(self):
        first_id = 990001
        second_id = 990002
        try:
            with Session(db.engine) as session:
                session.add_all(
                    [
                        Article(id=first_id, name="one"),
                        Article(id=second_id, name="two"),
                    ]
                )
                session.commit()
                session.execute(
                    sa.text(
                        "UPDATE article SET name = CASE "
                        "WHEN id = :first_id THEN 'changed' ELSE name END "
                        "WHERE id IN (:first_id, :second_id)"
                    ),
                    {"first_id": first_id, "second_id": second_id},
                )
                session.commit()

            with Session(db.engine) as session:
                activities = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.table_name == "article",
                        audit.Activity.verb == "update",
                    )
                ).all()
                by_key = {tuple(activity.row_key): activity for activity in activities}
                assert set(by_key) == {(str(first_id),)}
                first = by_key[(str(first_id),)]
                assert first.old_data["name"] == "one"
                assert first.changed_data == {"name": "changed"}
                assert first.transaction_id is not None
        finally:
            cleanup_audited_row(Article, first_id)
            cleanup_audited_row(Article, second_id)

    def test_primary_key_update_records_delete_and_insert(self):
        old_id = 990003
        new_id = 990013
        try:
            with Session(db.engine) as session:
                session.add(Article(id=old_id, name="before"))
                session.commit()
                session.execute(
                    sa.text(
                        "UPDATE article SET id = :new_id, name = 'after' "
                        "WHERE id = :old_id"
                    ),
                    {"old_id": old_id, "new_id": new_id},
                )
                session.commit()

            with Session(db.engine) as session:
                old_activities = session.scalars(
                    sa.select(audit.Activity)
                    .where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(old_id)],
                    )
                    .order_by(audit.Activity.id)
                ).all()
                assert [activity.verb for activity in old_activities] == [
                    "insert",
                    "delete",
                ]
                assert all(
                    activity.transaction_id is not None for activity in old_activities
                )
                assert old_activities[-1].old_data["id"] == old_id
                assert old_activities[-1].old_data["name"] == "before"
                assert old_activities[-1].changed_data == {}

                new_activity = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(new_id)],
                    )
                ).one()
                assert new_activity.verb == "insert"
                assert new_activity.old_data == {}
                assert new_activity.changed_data["id"] == new_id
                assert new_activity.changed_data["name"] == "after"
                assert new_activity.transaction_id is not None
        finally:
            cleanup_audited_row(Article, old_id)
            cleanup_audited_row(Article, new_id)

    def test_core_primary_key_update_uses_placeholder_transaction(self):
        old_id = 990004
        new_id = 990014
        try:
            with db.engine.begin() as connection:
                connection.execute(
                    sa.text("INSERT INTO article (id, name) VALUES (:id, :name)"),
                    {"id": old_id, "name": "before-core"},
                )
            with db.engine.begin() as connection:
                transaction = audit.Transaction.__table__
                before = connection.scalar(
                    sa.select(sa.func.count()).select_from(transaction)
                )
                connection.execute(
                    sa.text(
                        "UPDATE article SET id = :new_id, name = 'after-core' "
                        "WHERE id = :old_id"
                    ),
                    {"old_id": old_id, "new_id": new_id},
                )
                after = connection.scalar(
                    sa.select(sa.func.count()).select_from(transaction)
                )
                assert before is not None
                assert after == before + 1

                activity = audit.Activity.__table__
                rows = connection.execute(
                    sa.select(activity.c.verb, activity.c.transaction_id)
                    .where(
                        activity.c.table_name == "article",
                        activity.c.row_key.in_([[str(old_id)], [str(new_id)]]),
                    )
                    .order_by(activity.c.id)
                ).all()
                assert [row.verb for row in rows] == ["insert", "delete", "insert"]
                assert rows[1].transaction_id is not None
                assert rows[2].transaction_id == rows[1].transaction_id
                assert rows[1].transaction_id != rows[0].transaction_id
        finally:
            cleanup_audited_row(Article, old_id)
            cleanup_audited_row(Article, new_id)

    def test_update_without_primary_key_records_delete_and_insert_pairs(self):
        table_name = "no_pk_update_probe"
        prefix = audit.context["schema_prefix"]
        db.session.execute(sa.text(f"DROP TABLE IF EXISTS {table_name} CASCADE"))
        db.session.execute(sa.text(f"CREATE TABLE {table_name} (a integer, b text)"))
        db.session.execute(
            sa.text(
                f"CREATE TRIGGER no_pk_update_insert AFTER INSERT ON {table_name} "
                "REFERENCING NEW TABLE AS new_table FOR EACH STATEMENT "
                f"EXECUTE PROCEDURE {prefix}create_activity()"
            )
        )
        db.session.execute(
            sa.text(
                f"CREATE TRIGGER no_pk_update_update AFTER UPDATE ON {table_name} "
                "REFERENCING OLD TABLE AS old_table NEW TABLE AS new_table "
                f"FOR EACH STATEMENT EXECUTE PROCEDURE {prefix}create_activity()"
            )
        )
        db.session.execute(
            sa.text(
                f"CREATE TRIGGER no_pk_update_delete AFTER DELETE ON {table_name} "
                "REFERENCING OLD TABLE AS old_table FOR EACH STATEMENT "
                f"EXECUTE PROCEDURE {prefix}create_activity()"
            )
        )
        db.session.execute(
            sa.text(
                f"INSERT INTO {table_name} (a, b) VALUES "
                "(1, 'one'), (2, 'two'), (3, 'three')"
            )
        )
        db.session.execute(sa.text(f"UPDATE {table_name} SET b = 'changed'"))

        activities = db.session.scalars(
            sa.select(audit.Activity)
            .where(audit.Activity.table_name == table_name)
            .order_by(audit.Activity.id)
        ).all()
        assert len(activities) == 9
        assert [activity.verb for activity in activities].count("insert") == 6
        assert [activity.verb for activity in activities].count("delete") == 3
        assert [activity.verb for activity in activities].count("update") == 0
        assert all(activity.row_key == [] for activity in activities)
        assert all(activity.transaction_id is not None for activity in activities)


class TestNewRowsWithoutTrackedChanges:
    def test_server_default_only_row_gets_transaction(self, audit_getters):
        with Session(db.engine) as session:
            counter = Counter()
            session.add(counter)
            session.commit()
            counter_id = counter.id

        try:
            assert_activity_has_transaction(Counter, counter_id)
        finally:
            cleanup_audited_row(Counter, counter_id)

    def test_excluded_only_row_gets_transaction(self, audit_getters):
        with Session(db.engine) as session:
            tagged = Tagged(secret="hidden")
            session.add(tagged)
            session.commit()
            tagged_id = tagged.id

        try:
            assert_activity_has_transaction(Tagged, tagged_id)
        finally:
            cleanup_audited_row(Tagged, tagged_id)


class TestDeferredAuditColumns:
    def test_select_does_not_load_audit_columns(self, article):
        db.session.expire_all()
        loaded = db.session.scalars(sa.select(Article)).one()
        state = sa.inspect(loaded)
        assert "__audit_relid__" in state.unloaded
        assert "__audit_rowkey__" in state.unloaded

    def test_fetch_activity_uses_identity_without_loading_rowkey(self, article):
        db.session.expire_all()
        loaded = db.session.scalars(
            sa.select(Article).where(Article.id == article.id)
        ).one()
        state = sa.inspect(loaded)
        assert "__audit_rowkey__" in state.unloaded
        assert "__audit_relid__" in state.unloaded

        rows = db.session.execute(audit.fetch_activity(loaded)).all()
        assert len(rows) == 1
        assert rows[0].verb == "insert"
        assert "__audit_rowkey__" in state.unloaded
        assert "__audit_relid__" in state.unloaded

    def test_fetch_activity_matches_uuid_primary_key(self):
        row_id = uuid.uuid4()
        item = UuidArticle(id=row_id, name="uuid-article")
        db.session.add(item)
        db.session.commit()
        loaded = db.session.get(UuidArticle, row_id)
        assert loaded is not None
        assert "__audit_rowkey__" in sa.inspect(loaded).unloaded

        rows = db.session.execute(audit.fetch_activity(loaded)).all()
        assert len(rows) == 1
        assert rows[0].verb == "insert"

    def test_fetch_activity_matches_string_primary_key(self):
        item = StringKeyArticle(id="abc", name="string-key")
        db.session.add(item)
        db.session.commit()
        loaded = db.session.get(StringKeyArticle, "abc")
        assert loaded is not None

        rows = db.session.execute(audit.fetch_activity(loaded)).all()
        assert len(rows) == 1
        assert rows[0].verb == "insert"

    def test_fetch_activity_matches_composite_key_in_name_order(self):
        item = CompositeKeyArticle(a=1, b="z", name="composite-key")
        db.session.add(item)
        db.session.commit()
        loaded = db.session.scalars(sa.select(CompositeKeyArticle)).one()
        activity = db.session.scalars(
            sa.select(audit.Activity).where(
                audit.Activity.table_name == "composite_key_article"
            )
        ).one()
        assert activity.row_key == ["1", "z"]

        rows = db.session.execute(audit.fetch_activity(loaded)).all()
        assert len(rows) == 1
        assert rows[0].verb == "insert"

    def test_fetch_activity_matches_composite_key_when_physical_order_differs(self):
        from flask_postgresql_audit.alembic import entities
        from flask_postgresql_audit.utils import postgres_array_literal

        table_name = "composite_key_reversed_order"

        class Base(DeclarativeBase):
            pass

        class ReorderedMember(Base, Audit):
            __tablename__ = table_name
            __table_args__ = (sa.PrimaryKeyConstraint("user_id", "tenant_id"),)
            tenant_id: Mapped[int]
            user_id: Mapped[int]
            role: Mapped[str | None]

        table = cast(sa.Table, ReorderedMember.__table__)

        connection = db.session.connection()
        connection.execute(
            sa.text(
                f"CREATE TABLE {table_name} "
                "(user_id integer, tenant_id integer, role text, "
                "PRIMARY KEY (user_id, tenant_id))"
            )
        )
        context = {
            **audit.context,
            "table_name": table_name,
            "table_schema": audit._resolve_table_schema(table),
            "excluded_columns": postgres_array_literal([]),
        }
        for factory in (
            entities.trigger_insert_factory,
            entities.trigger_update_factory,
            entities.trigger_delete_factory,
        ):
            connection.execute(factory(**context).to_sql_statement_create())

        first = ReorderedMember(tenant_id=1, user_id=2, role="one-two")
        second = ReorderedMember(tenant_id=2, user_id=1, role="two-one")
        db.session.add_all([first, second])
        db.session.commit()

        activities = db.session.scalars(
            sa.select(audit.Activity)
            .where(audit.Activity.table_name == table_name)
            .order_by(audit.Activity.id)
        ).all()
        row_keys_by_role = {
            activity.changed_data["role"]: activity.row_key for activity in activities
        }
        assert row_keys_by_role == {
            "one-two": ["1", "2"],
            "two-one": ["2", "1"],
        }

        first_rows = db.session.execute(audit.fetch_activity(first)).all()
        assert [row.changed_data["role"] for row in first_rows] == ["one-two"]
        second_rows = db.session.execute(audit.fetch_activity(second)).all()
        assert [row.changed_data["role"] for row in second_rows] == ["two-one"]

    def test_fetch_activity_sorts_mixed_case_composite_key_by_name(self):
        from flask_postgresql_audit.alembic import entities
        from flask_postgresql_audit.utils import postgres_array_literal

        table_name = "mixed_case_composite_key"

        class Base(DeclarativeBase):
            pass

        class MixedCaseMember(Base, Audit):
            __tablename__ = table_name
            __table_args__ = (sa.PrimaryKeyConstraint("B", "a"),)
            a: Mapped[int]
            upper_b: Mapped[int] = mapped_column("B")
            role: Mapped[str | None]

        connection = db.session.connection()
        connection.execute(
            sa.text(
                f'CREATE TABLE {table_name} (a integer, "B" integer, role text, '
                'PRIMARY KEY ("B", a))'
            )
        )
        context = {
            **audit.context,
            "table_name": table_name,
            "table_schema": audit._resolve_table_schema(
                cast(sa.Table, MixedCaseMember.__table__)
            ),
            "excluded_columns": postgres_array_literal([]),
        }
        for factory in (
            entities.trigger_insert_factory,
            entities.trigger_update_factory,
            entities.trigger_delete_factory,
        ):
            connection.execute(factory(**context).to_sql_statement_create())

        item = MixedCaseMember(a=1, upper_b=2, role="mixed")
        db.session.add(item)
        db.session.commit()

        activity = db.session.scalars(
            sa.select(audit.Activity).where(audit.Activity.table_name == table_name)
        ).one()
        assert activity.row_key == ["2", "1"]

        rows = db.session.execute(audit.fetch_activity(item)).all()
        assert [row.changed_data["role"] for row in rows] == ["mixed"]

    def test_fetch_activity_with_only_transient_objects_matches_nothing(self):
        transient = Article(name="transient")
        assert db.session.execute(audit.fetch_activity([transient])).all() == []

    def test_fetch_activity_mixed_classes_in_one_list(self):
        first = Article(name="first")
        uuid_item = UuidArticle(id=uuid.uuid4(), name="mixed-uuid")
        second = Article(name="second")
        db.session.add_all([first, uuid_item, second])
        db.session.commit()

        stmt = audit.fetch_activity([first, uuid_item, second])
        assert str(stmt.compile()).count("row_key IN") == 2
        rows = db.session.execute(stmt).all()
        assert len(rows) == 3

    def test_row_key_expression_rejects_unmapped_local_pk_column(self):
        table = sa.Table(
            "unmapped_key_table",
            sa.MetaData(),
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("extra", sa.Integer, primary_key=True),
        )
        mapper = types.SimpleNamespace(
            primary_key=(table.c.id,),
            _equivalent_columns={},
            local_table=table,
        )
        with pytest.raises(core.ImproperlyConfigured, match="extra"):
            core._row_key_expression(mapper, (1,))  # ty: ignore[invalid-argument-type]

    def test_joined_table_audit_columns_load_for_child(self):
        parent = JtiParent(id=1, kind="jti_parent", name="parent")
        child = JtiChild(id=2, kind="jti_child", extra="child")
        db.session.add_all([parent, child])
        db.session.commit()
        expected_relid = db.session.scalar(sa.text("SELECT 'jti_child'::regclass::oid"))
        assert child.__audit_relid__ == expected_relid
        assert child.__audit_rowkey__ == ["2"]

        db.session.expunge_all()
        loaded = db.session.get(JtiChild, 2)
        assert loaded is not None
        assert loaded.__audit_relid__ == expected_relid
        assert loaded.__audit_rowkey__ == ["2"]

    def test_fetch_activity_for_joined_table_renamed_pk_child(self):
        child = RenamedPkChild(
            id=3, child_id=3, kind="jti_renamed_child", extra="renamed"
        )
        db.session.add(child)
        db.session.commit()
        loaded = db.session.get(RenamedPkChild, 3)
        assert loaded is not None
        assert loaded.__audit_rowkey__ == ["3"]

        rows = db.session.execute(audit.fetch_activity(loaded)).all()
        assert len(rows) == 2
        assert {row.table_name for row in rows} == {"jti_parent", "jti_renamed_child"}

    def test_fetch_activity_for_joined_table_includes_inherited_tables(self):
        child = JtiChild(id=41, kind="jti_child", name="before", extra="before")
        db.session.add(child)
        db.session.commit()

        rows = db.session.execute(audit.fetch_activity(child)).all()
        assert {row.table_name for row in rows} == {"jti_parent", "jti_child"}
        assert {row.row_key[0] for row in rows} == {"41"}
        assert {row.schema_name for row in rows} == {"public"}

        class_rows = db.session.execute(audit.fetch_activity(JtiChild)).all()
        assert {row.table_name for row in class_rows} == {"jti_parent", "jti_child"}

        parent_rows = db.session.execute(audit.fetch_activity(JtiParent)).all()
        assert parent_rows
        assert {row.table_name for row in parent_rows} == {"jti_parent"}

        child.name = "after"
        db.session.commit()
        rows = db.session.execute(audit.fetch_activity(child)).all()
        parent_verbs = {row.verb for row in rows if row.table_name == "jti_parent"}
        assert "update" in parent_verbs


class TestFetchActivityInputsAndProjection:
    def test_fetch_activity_after_flush_before_commit(self):
        item = Article(name="flush-before-commit")
        db.session.add(item)
        db.session.flush()

        rows = db.session.execute(audit.fetch_activity(item)).all()

        assert len(rows) == 1
        assert rows[0].verb == "insert"

    def test_fetch_activity_for_deleted_instance(self):
        item = Article(name="deleted-before-fetch")
        db.session.add(item)
        db.session.commit()
        db.session.delete(item)
        db.session.flush()

        rows = db.session.execute(audit.fetch_activity(item)).all()

        assert {row.verb for row in rows} == {"insert", "delete"}

    def test_fetch_activity_for_detached_expired_instance(self):
        item = Article(name="detached-expired")
        db.session.add(item)
        db.session.commit()
        row_id = item.id
        db.session.expire(item)
        db.session.expunge(item)
        assert sa.inspect(item).expired

        rows = db.session.execute(audit.fetch_activity(item)).all()

        assert len(rows) == 1
        assert rows[0].row_key == [str(row_id)]

    def test_fetch_activity_projection_includes_identity_columns(self, article):
        row = db.session.execute(audit.fetch_activity(article)).one()

        assert row.schema_name == "public"
        assert row.row_key == [str(article.id)]
        assert row.transaction_id is not None
        assert row.transaction_extra_data is None
        assert row._fields == (
            "id",
            "verb",
            "table_name",
            "activity_timestamp",
            "transaction_timestamp",
            "transaction_addr",
            "transaction_actor",
            "old_data",
            "changed_data",
            "schema_name",
            "row_key",
            "transaction_id",
            "transaction_extra_data",
        )

    def test_fetch_activity_rejects_invalid_inputs(self, article):
        invalid_inputs = [
            "article",
            b"article",
            Folder,
            Folder(name="not-audited"),
            [article, "not-an-audit-instance"],
            (article, Folder(name="not-audited")),
        ]
        for invalid in invalid_inputs:
            with pytest.raises(TypeError, match="fetch_activity"):
                audit.fetch_activity(invalid)  # ty: ignore[invalid-argument-type]


class TestNonDefaultSchema:
    def test_model_outside_search_path_can_be_queried(self):
        row_id = 881001
        try:
            with Session(db.engine) as session:
                session.add(Thing(id=row_id, name="off-path"))
                session.commit()

            with Session(db.engine) as session:
                expected_relid = session.scalar(
                    sa.text("SELECT 'probe_other.thing'::regclass::oid")
                )
                loaded = session.scalars(
                    sa.select(Thing).where(Thing.id == row_id)
                ).one()
                assert loaded.name == "off-path"
                assert loaded.__audit_relid__ == expected_relid
        finally:
            cleanup_audited_row(Thing, row_id)

    def test_fetch_activity_filters_by_schema(self):
        probe_id = 881011
        public_id = 881011
        try:
            with Session(db.engine) as session:
                session.add_all(
                    [
                        Thing(id=probe_id, name="probe"),
                        PublicThing(id=public_id, name="public"),
                    ]
                )
                session.commit()

            with Session(db.engine) as session:
                all_activities = session.scalars(
                    sa.select(audit.Activity)
                    .where(audit.Activity.table_name == "thing")
                    .where(audit.Activity.schema_name.in_(["probe_other", "public"]))
                ).all()
                probe_activity_ids = {
                    activity.id
                    for activity in all_activities
                    if activity.schema_name == "probe_other"
                }
                public_activity_ids = {
                    activity.id
                    for activity in all_activities
                    if activity.schema_name == "public"
                }
                assert probe_activity_ids
                assert public_activity_ids

                probe_ids = set(
                    session.execute(audit.fetch_activity(Thing)).scalars().all()
                )
                assert probe_ids == probe_activity_ids

                public_ids = set(
                    session.execute(audit.fetch_activity(PublicThing)).scalars().all()
                )
                assert public_ids == public_activity_ids

                probe_instance = session.get(Thing, probe_id)
                public_instance = session.get(PublicThing, public_id)
                assert probe_instance is not None
                assert public_instance is not None

                probe_instance_ids = set(
                    session.execute(audit.fetch_activity(probe_instance))
                    .scalars()
                    .all()
                )
                assert probe_instance_ids == probe_activity_ids

                public_instance_ids = set(
                    session.execute(audit.fetch_activity(public_instance))
                    .scalars()
                    .all()
                )
                assert public_instance_ids == public_activity_ids
        finally:
            cleanup_audited_row(Thing, probe_id)
            cleanup_audited_row(PublicThing, public_id)


class TestAuditDisable:
    def test_nested_disable_restores_state(self, audit_getters):
        row_id = 880001
        try:
            with Session(db.engine) as session:
                with audit.disable(session):
                    with audit.disable(session):
                        pass
                    assert audit.pg_audit_enabled is False
                    session.add(Article(id=row_id, name="nested-disabled"))
                    session.commit()
                assert audit.pg_audit_enabled is True

            with Session(db.engine) as session:
                activities = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(row_id)],
                    )
                ).all()
                assert activities == []
        finally:
            cleanup_audited_row(Article, row_id)

    def test_other_session_starting_inside_disable_is_re_enabled(self, audit_getters):
        row_id = 880021
        try:
            with Session(db.engine) as session1, Session(db.engine) as session2:
                with audit.disable(session1):
                    session2.execute(sa.text("SELECT 1"))
                session2.add(Article(id=row_id, name="after-disable-other-session"))
                session2.commit()

            with Session(db.engine) as session:
                activities = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.schema_name == "public",
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(row_id)],
                    )
                ).all()
                assert len(activities) == 1
                activity = activities[0]
                assert activity.verb == "insert"
                assert activity.transaction_id is not None
                transaction = session.get(audit.Transaction, activity.transaction_id)
                assert transaction is not None
                assert transaction.actor_id == "test_actor"
                assert str(transaction.client_addr) == "127.0.0.1"
        finally:
            cleanup_audited_row(Article, row_id)

    def test_other_session_bulk_insert_inside_disable_gets_transaction(
        self, audit_getters
    ):
        row_id = 880063
        try:
            with (
                Session(db.engine) as session1,
                Session(db.engine) as session2,
                audit.disable(session1),
            ):
                session2.execute(
                    sa.insert(Article).values(id=row_id, name="other-bulk-session")
                )
                session2.commit()

            assert_activity_has_transaction(Article, row_id)
        finally:
            cleanup_audited_row(Article, row_id)

    def test_other_session_with_open_transaction_stays_audited_inside_disable(
        self, audit_getters
    ):
        row_id = 880061
        try:
            with Session(db.engine) as session1, Session(db.engine) as session2:
                session2.execute(sa.text("SELECT 1"))
                with audit.disable(session1):
                    session2.add(Article(id=row_id, name="other-open-session"))
                    session2.commit()

            assert_activity_has_transaction(Article, row_id)
        finally:
            cleanup_audited_row(Article, row_id)

    def test_other_session_starting_inside_disable_stays_audited_inside_disable(
        self, audit_getters
    ):
        row_id = 880062
        try:
            with (
                Session(db.engine) as session1,
                Session(db.engine) as session2,
                audit.disable(session1),
            ):
                session2.execute(sa.text("SELECT 1"))
                session2.add(Article(id=row_id, name="other-new-session"))
                session2.commit()

            assert_activity_has_transaction(Article, row_id)
        finally:
            cleanup_audited_row(Article, row_id)

    def test_savepoint_rollback_inside_disable_keeps_triggers_disabled(
        self, audit_getters
    ):
        row_id = 880073
        try:
            with Session(db.engine) as session:
                savepoint = session.begin_nested()
                session.execute(sa.text("SELECT 1"))
                with audit.disable(session):
                    savepoint.rollback()
                    session.add(Article(id=row_id, name="after-savepoint"))
                    session.commit()
                assert audit.pg_audit_enabled is True

            with Session(db.engine) as session:
                activities = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(row_id)],
                    )
                ).all()
                assert activities == []
        finally:
            cleanup_audited_row(Article, row_id)

    def test_savepoint_inside_disable_rollback_keeps_triggers_disabled(
        self, audit_getters
    ):
        row_id = 880074
        try:
            with Session(db.engine) as session, audit.disable(session):
                savepoint = session.begin_nested()
                session.execute(sa.text("SELECT 1"))
                savepoint.rollback()
                session.add(Article(id=row_id, name="after-savepoint-inside-disable"))
                session.commit()

            with Session(db.engine) as session:
                activities = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(row_id)],
                    )
                ).all()
                assert activities == []
        finally:
            cleanup_audited_row(Article, row_id)

    def test_savepoint_rollback_after_failed_flush_keeps_triggers_disabled(
        self, audit_getters
    ):
        existing_id = 880075
        row_id = 880076
        try:
            with Session(db.engine) as session:
                session.add(Article(id=existing_id, name="existing-savepoint"))
                session.commit()

            with Session(db.engine) as session:
                savepoint = session.begin_nested()
                session.execute(sa.text("SELECT 1"))
                with audit.disable(session):
                    with pytest.raises(IntegrityError):
                        session.add(Article(id=existing_id, name="duplicate-savepoint"))
                        session.flush()
                    savepoint.rollback()
                    session.add(Article(id=row_id, name="after-failed-savepoint"))
                    session.commit()

            with Session(db.engine) as session:
                assert session.get(Article, row_id) is not None
                activities = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(row_id)],
                    )
                ).all()
                assert activities == []
        finally:
            cleanup_audited_row(Article, existing_id)
            cleanup_audited_row(Article, row_id)

    def test_database_error_inside_disable_propagates(self, audit_getters):
        row_id = 880081
        try:
            with Session(db.engine) as session:
                session.add(Article(id=row_id, name="existing-error"))
                session.commit()

            with Session(db.engine) as session:
                with audit.disable(session):
                    session.add(Article(id=row_id, name="duplicate-error"))
                    with pytest.raises(IntegrityError):
                        session.flush()
                session.rollback()
        finally:
            cleanup_audited_row(Article, row_id)

    def test_failed_flush_inside_savepoint_keeps_disable_state(self, audit_getters):
        existing_id = 880083
        disabled_id = 880084
        try:
            with Session(db.engine) as session:
                session.add(Article(id=existing_id, name="existing-savepoint-error"))
                session.commit()

            with Session(db.engine) as session, audit.disable(session):
                try:
                    with session.begin_nested():
                        session.add(
                            Article(id=existing_id, name="duplicate-in-savepoint")
                        )
                        session.flush()
                except IntegrityError:
                    pass
                session.add(Article(id=disabled_id, name="after-savepoint-error"))
                session.commit()

            with Session(db.engine) as session:
                assert session.get(Article, disabled_id) is not None
                activities = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(disabled_id)],
                    )
                ).all()
                assert activities == []
        finally:
            cleanup_audited_row(Article, existing_id)
            cleanup_audited_row(Article, disabled_id)

    def test_rollback_inside_disable_does_not_start_transaction(self, audit_getters):
        with Session(db.engine) as session, audit.disable(session):
            session.execute(sa.text("SELECT 1"))
            session.rollback()
            assert not session.in_transaction()

    def test_begin_after_rollback_inside_disable(self, audit_getters):
        row_id = 880085
        try:
            with Session(db.engine) as session, audit.disable(session):
                session.rollback()
                with session.begin():
                    session.add(Article(id=row_id, name="begin-after-rollback"))

            with Session(db.engine) as session:
                assert session.get(Article, row_id) is not None
                activities = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(row_id)],
                    )
                ).all()
                assert activities == []
        finally:
            cleanup_audited_row(Article, row_id)

    def test_write_after_rollback_and_disable_exit_is_audited(self, audit_getters):
        row_id = 880086
        try:
            with Session(db.engine) as session, audit.disable(session):
                session.rollback()

            with Session(db.engine) as session:
                session.add(Article(id=row_id, name="after-rollback-disable"))
                session.commit()

            assert_activity_has_transaction(Article, row_id)
        finally:
            cleanup_audited_row(Article, row_id)

    def test_failed_transaction_does_not_block_other_connections(self, audit_getters):
        row_id = 880031
        try:
            with Session(db.engine) as session1, Session(db.engine) as session2:
                with audit.disable(session1):
                    session2.execute(sa.text("SELECT 1"))
                    with pytest.raises(DataError):
                        session1.execute(sa.text("SELECT 1/0"))
                session1.rollback()
                session2.add(Article(id=row_id, name="after-failed-tx-disable"))
                session2.commit()

            assert_activity_has_transaction(Article, row_id)
        finally:
            cleanup_audited_row(Article, row_id)

    def test_disconnect_does_not_block_other_connections(self, audit_getters):
        row_id = 880041
        try:
            with Session(db.engine) as session1, Session(db.engine) as session2:
                with pytest.raises(OperationalError), audit.disable(session1):
                    session2.execute(sa.text("SELECT 1"))
                    pid = session1.execute(sa.text("SELECT pg_backend_pid()")).scalar()
                    with db.engine.connect() as killer:
                        killer.execute(
                            sa.text("SELECT pg_terminate_backend(:pid)"),
                            {"pid": pid},
                        )
                        killer.commit()
                    session1.execute(sa.text("SELECT 1"))
                session1.rollback()
                session2.add(Article(id=row_id, name="after-disconnect-disable"))
                session2.commit()

            assert_activity_has_transaction(Article, row_id)
        finally:
            cleanup_audited_row(Article, row_id)

    def test_disable_survives_commit(self, audit_getters):
        row_ids = [880011, 880012, 880013]
        try:
            with Session(db.engine) as session:
                with audit.disable(session):
                    session.add(Article(id=row_ids[0], name="disabled-commit-1"))
                    session.commit()
                    session.add(Article(id=row_ids[1], name="disabled-commit-2"))
                    session.commit()
                assert audit.pg_audit_enabled is True

            with Session(db.engine) as session:
                session.add(Article(id=row_ids[2], name="enabled-after-disable"))
                session.commit()

            with Session(db.engine) as session:
                disabled_activities = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key.in_(
                            [[str(row_id)] for row_id in row_ids[:2]]
                        ),
                    )
                ).all()
                assert disabled_activities == []

                enabled_activities = session.scalars(
                    sa.select(audit.Activity).where(
                        audit.Activity.table_name == "article",
                        audit.Activity.row_key == [str(row_ids[2])],
                    )
                ).all()
                assert len(enabled_activities) == 1
                assert enabled_activities[0].transaction_id is not None
        finally:
            for row_id in row_ids:
                cleanup_audited_row(Article, row_id)


class TestBulkOrmStatements:
    def test_bulk_update_and_delete_create_transaction_rows(self, audit_getters):
        name = "bulk-update-delete"
        with Session(db.engine) as session:
            article = Article(name=name)
            session.add(article)
            session.commit()
            article_id = article.id

        try:
            with Session(db.engine) as session:
                session.execute(
                    sa.update(Article)
                    .where(Article.id == article_id)
                    .values(name=f"{name}-updated")
                )
                session.commit()

            with Session(db.engine) as session:
                session.execute(sa.delete(Article).where(Article.id == article_id))
                session.commit()

            with Session(db.engine) as session:
                activities = session.scalars(
                    sa.select(audit.Activity)
                    .where(audit.Activity.table_name == "article")
                    .where(audit.Activity.row_key == [str(article_id)])
                    .order_by(audit.Activity.id)
                ).all()

                assert [activity.verb for activity in activities] == [
                    "insert",
                    "update",
                    "delete",
                ]
                for activity in activities:
                    assert activity.transaction_id is not None
                    transaction = session.get(
                        audit.Transaction, activity.transaction_id
                    )
                    assert transaction is not None
                    assert transaction.actor_id == "test_actor"
                    assert str(transaction.client_addr) == "127.0.0.1"
        finally:
            cleanup_audited_row(Article, article_id)


class TestJsonbSubtractVerboseOption:
    def test_changed_data_trigger_ignores_verbose_option(self):
        from flask_postgresql_audit.alembic import entities

        context = PostgreSQLAudit(jsonb_subtract_verbose=True).context
        assert context["jsonb_subtract_join_type"] == "FULL"
        definition = entities.create_activity_factory(**context).definition
        assert "jsonb_subtract(" not in definition
        assert "jsonb_diff(" not in definition
        assert "jsonb_typeof" not in definition

    def test_false_does_not_enable_full_outer_join(self):
        assert "jsonb_subtract_join_type" not in PostgreSQLAudit().context
        assert (
            "jsonb_subtract_join_type"
            not in PostgreSQLAudit(jsonb_subtract_verbose=False).context
        )
        assert (
            PostgreSQLAudit(jsonb_subtract_verbose=True).context[
                "jsonb_subtract_join_type"
            ]
            == "FULL"
        )

    def test_factories_render_join_type_from_context(self):
        from flask_postgresql_audit.alembic import entities

        for factory in (
            entities.jsonb_subtract_factory,
            entities.jsonb_diff_factory,
        ):
            assert (
                "LEFT OUTER JOIN"
                in factory(
                    **PostgreSQLAudit(jsonb_subtract_verbose=False).context
                ).definition
            )
            assert "LEFT OUTER JOIN" in factory(**PostgreSQLAudit().context).definition
            assert (
                "FULL OUTER JOIN"
                in factory(
                    **PostgreSQLAudit(jsonb_subtract_verbose=True).context
                ).definition
            )
