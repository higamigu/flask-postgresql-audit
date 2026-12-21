import typing as t
from datetime import UTC, datetime

from flask_sqlalchemy.session import Session
from sqlalchemy import event, inspect, orm

from flask_postgresql_audit.core import _default_actor_id

from .enum import Docstatus
from .model import DocumentStaging

_O = t.TypeVar("_O", bound=object)


_actor_id_getter: t.Callable[[], t.Any] = _default_actor_id


def attach_listener(actor_id_getter: t.Callable[[], t.Any] = _default_actor_id):
    """Use one session listener. The latest registration supplies the actor getter."""
    global _actor_id_getter
    _actor_id_getter = actor_id_getter
    if not event.contains(orm.Session, "before_flush", _before_flush):
        event.listen(orm.Session, "before_flush", _before_flush)


def _stamp_transitions(
    obj: DocumentStaging, transitions: t.Iterable[Docstatus]
) -> None:
    for status in transitions:
        if status == Docstatus.SUBMITTED:
            obj.submitted_by = _actor_id_getter()
            obj.submitted_on = datetime.now(UTC)
        elif status == Docstatus.CANCELLED:
            obj.cancelled_by = _actor_id_getter()
            obj.cancelled_on = datetime.now(UTC)


def _before_flush(
    session: Session,
    flush_context: orm.UOWTransaction,
    instances: t.Sequence[_O] | None,
):
    for obj in session.new:
        if isinstance(obj, DocumentStaging):
            if obj.docstatus == Docstatus.DRAFT or obj.docstatus is None:
                obj.created_by = _actor_id_getter()
                obj.created_on = datetime.now(UTC)
            if transitions := inspect(obj).info.pop(
                "_document_staging_transitions", None
            ):
                _stamp_transitions(obj, transitions)
    for obj in session.dirty:
        if isinstance(obj, DocumentStaging):
            if transitions := inspect(obj).info.pop(
                "_document_staging_transitions", None
            ):
                _stamp_transitions(obj, transitions)
                continue
            added = inspect(obj).attrs.docstatus.history.added
            if added == [Docstatus.SUBMITTED]:
                obj.submitted_by = _actor_id_getter()
                obj.submitted_on = datetime.now(UTC)
            if added == [Docstatus.CANCELLED]:
                obj.cancelled_by = _actor_id_getter()
                obj.cancelled_on = datetime.now(UTC)
