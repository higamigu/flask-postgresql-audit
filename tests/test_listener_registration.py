from unittest.mock import Mock

from flask_postgresql_audit.extensions.document_staging import attach_listener, listener

from .app import Document, db


def test_repeated_attachment_uses_only_latest_getter():
    previous = Mock(return_value="old")
    current = Mock(return_value="new")
    original_getter = listener._actor_id_getter
    try:
        attach_listener(previous)
        attach_listener(current)
        attach_listener(current)
        doc = Document(title="Draft")
        db.session.add(doc)
        db.session.flush()
        previous.assert_not_called()
        current.assert_called_once_with()
        assert doc.created_by == "new"
    finally:
        listener._actor_id_getter = original_getter
