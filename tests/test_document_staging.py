import pytest
import sqlalchemy as sa
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.orm import Mapped, mapped_column

from flask_postgresql_audit.extensions.document_staging import (
    Docstatus,
    DocumentStaging,
)

from .app import Document, db


class TestDocumentStagingExplicitRevision:
    def test_explicit_revision_column_maps(self):
        local_db = SQLAlchemy()

        class ExplicitRevisionDocument(
            local_db.Model,  # ty: ignore[unsupported-base]
            DocumentStaging,
        ):
            __tablename__ = "explicit_revision_document"
            id: Mapped[int] = mapped_column(primary_key=True)
            title: Mapped[str]
            revision_id: Mapped[int | None] = mapped_column(
                index=True, comment="revision link"
            )

        column = ExplicitRevisionDocument.__table__.c["revision_id"]
        assert column.index is True
        assert column.comment == "revision link"
        fk_names = [
            constraint.name
            for constraint in ExplicitRevisionDocument.__table__.constraints
            if isinstance(constraint, sa.ForeignKeyConstraint)
        ]
        assert fk_names == ["explicit_revision_document_revision_fkey"]


@pytest.mark.usefixtures("test_client")
class TestDocumentStaging:
    def test_document_creation(self):
        doc = Document(title="Doc 1")
        db.session.add(doc)
        db.session.commit()

        assert doc.docstatus == Docstatus.DRAFT
        assert doc.created_by == "test_actor"
        assert doc.created_on is not None

    def test_document_bump_lifecycle(self):
        doc = Document(title="Doc 2")
        db.session.add(doc)
        db.session.commit()

        # DRAFT -> SUBMITTED
        doc.bump()
        db.session.commit()
        assert doc.docstatus == Docstatus.SUBMITTED
        assert doc.submitted_by == "test_actor"
        assert doc.submitted_on is not None

        # SUBMITTED -> CANCELLED
        doc.bump()
        db.session.commit()
        assert doc.docstatus == Docstatus.CANCELLED
        assert doc.cancelled_by == "test_actor"
        assert doc.cancelled_on is not None

        # Bumping CANCELLED raises ValueError
        with pytest.raises(ValueError, match="cannot be bumped"):
            doc.bump()

    def test_edit_after_submit_preserves_submitted_fields(self):
        doc = Document(title="Doc submit keep")
        db.session.add(doc)
        db.session.commit()

        doc.bump()
        db.session.commit()
        submitted_on = doc.submitted_on
        assert doc.submitted_by == "test_actor"
        assert submitted_on is not None

        doc.title = "Doc submit keep edited"
        doc.submitted_by = "original-submitter"
        db.session.commit()

        assert doc.submitted_by == "original-submitter"
        assert doc.submitted_on == submitted_on

    def test_edit_after_cancel_preserves_cancelled_fields(self):
        doc = Document(title="Doc cancel keep")
        db.session.add(doc)
        db.session.commit()

        doc.bump()
        doc.bump()
        db.session.commit()
        cancelled_on = doc.cancelled_on
        assert doc.cancelled_by == "test_actor"
        assert cancelled_on is not None

        doc.title = "Doc cancel keep edited"
        doc.cancelled_by = "original-canceller"
        db.session.commit()

        assert doc.cancelled_by == "original-canceller"
        assert doc.cancelled_on == cancelled_on

    def test_document_revise(self):
        doc1 = Document(title="Original")
        db.session.add(doc1)
        db.session.commit()

        # Cannot revise DRAFT
        with pytest.raises(ValueError, match="cannot be revised"):
            doc1.revise(Document(title="V2"))

        doc1.bump()  # SUBMITTED
        doc1.bump()  # CANCELLED
        db.session.commit()

        doc2 = Document(title="V2")
        revised_doc = doc1.revise(doc2)
        db.session.add(revised_doc)
        db.session.commit()

        assert doc1.docstatus == Docstatus.REVISED
        assert doc1.revision == doc2
        assert doc2.revision_of == doc1
        assert doc2.docstatus == Docstatus.DRAFT

    def test_document_delete(self):
        # Delete DRAFT
        doc = Document(title="Draft to delete")
        db.session.add(doc)
        db.session.commit()
        doc_id = doc.id

        doc.delete(db.session)
        db.session.commit()

        assert db.session.get(Document, doc_id) is None

        # Delete non-DRAFT raises ValueError
        doc_submitted = Document(title="Submitted")
        db.session.add(doc_submitted)
        db.session.commit()
        doc_submitted.bump()
        db.session.commit()

        with pytest.raises(ValueError, match="cannot be deleted"):
            doc_submitted.delete(db.session)

    def test_delete_revision_reverts_parent_status(self):
        doc1 = Document(title="Original")
        db.session.add(doc1)
        db.session.commit()
        doc1.bump()
        doc1.bump()  # CANCELLED
        db.session.commit()

        doc2 = Document(title="V2 Revision")
        doc1.revise(doc2)
        db.session.add(doc2)
        db.session.commit()

        assert doc1.docstatus == Docstatus.REVISED

        # Delete revision doc2
        doc2.delete(db.session)
        db.session.commit()

        assert doc1.docstatus == Docstatus.CANCELLED
