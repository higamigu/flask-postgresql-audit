"""Migrations that write through a Session, see issue #160.

The audit tables may not exist yet when such a revision runs, or no longer on
downgrade, or still have the column type of a version before 1.2.0.
"""

import pytest
from sqlalchemy.orm import Mapped, mapped_column

from flask_postgresql_audit import Audit, PostgreSQLAudit
from tests.migration_project import migration_project

pytestmark = pytest.mark.usefixtures("test_client")

REVISION = """
import sqlalchemy as sa
from alembic import op
from sqlalchemy.orm import Session

revision = {revision!r}
down_revision = {down_revision!r}

note = sa.table("note", sa.column("text", sa.String))
article = sa.table("article", sa.column("id", sa.Integer))


def write(text, article_id=None):
    with Session(op.get_bind()) as session:
        session.execute(sa.insert(note).values(text=text))
        if article_id is not None:
            session.execute(sa.insert(article).values(id=article_id))
        session.commit()


def upgrade():
    {upgrade}


def downgrade():
    {downgrade}
"""

CREATE_NOTE = 'op.create_table("note", sa.Column("text", sa.String))'


@pytest.fixture(params=[None, "audit"], ids=["schemaDefault", "schemaAudit"])
def project(request, tmp_path):
    audit = PostgreSQLAudit(
        schema_name=request.param, actor_id_getter=lambda: "migration"
    )
    with migration_project(tmp_path / "migrations", audit) as project:

        class Article(project.db.Model, Audit):  # ty: ignore[unsupported-base]
            __tablename__ = "article"
            id: Mapped[int] = mapped_column(primary_key=True)

        # In the metadata, so that autogenerate does not propose dropping it.
        project.db.Table("note", project.db.Column("text", project.db.String))
        project.init_audit()
        yield project


def write_revision(project, revision, down_revision, upgrade, downgrade="pass"):
    source = REVISION.format(
        revision=revision,
        down_revision=down_revision,
        upgrade=upgrade,
        downgrade=downgrade,
    )
    (project.directory / "versions" / f"{revision}_test.py").write_text(source)


def transaction_table(project) -> str:
    return f"{project.audit.context['schema_prefix']}pga_transaction"


def actors(project) -> list[str | None]:
    """Return the actor of every activity."""
    prefix = project.audit.context["schema_prefix"]
    return project.scalars(
        f"SELECT t.actor_id FROM {prefix}pga_activity AS a "
        f"LEFT JOIN {prefix}pga_transaction AS t ON t.id = a.transaction_id"
    )


def test_session_writes_before_and_after_the_audit_tables_exist(project):
    write_revision(
        project,
        "1",
        None,
        f'{CREATE_NOTE}; write("before")',
        'write("downgrade before"); op.drop_table("note")',
    )
    project.upgrade()
    project.revision("2")
    write_revision(project, "3", "2", 'write("after", 1)', 'write("downgrade after")')
    project.upgrade()

    assert actors(project) == ["migration"]

    # Each of these runs all revisions on one connection, on which the tables
    # disappear or appear between two writes.
    project.downgrade("base")
    project.upgrade()

    assert project.scalars("SELECT text FROM note") == ["before", "after"]
    assert actors(project) == ["migration"]


def test_session_writes_before_the_xid8_migration(project):
    write_revision(project, "1", None, CREATE_NOTE)
    project.upgrade()
    project.revision("2")
    project.upgrade()

    table = transaction_table(project)
    alter = f"ALTER TABLE {table} ALTER COLUMN native_transaction_id TYPE"
    using = "USING native_transaction_id::text"
    write_revision(
        project,
        "3",
        "2",
        f"op.execute({f'{alter} bigint {using}::bigint'!r}); write('bigint'); "
        f"op.execute({f'{alter} xid8 {using}::xid8'!r}); write('xid8', 1)",
    )
    project.upgrade()

    assert project.scalars("SELECT text FROM note") == ["bigint", "xid8"]
    assert actors(project) == ["migration"]
