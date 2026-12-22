import typing as t

from flask_sqlalchemy.session import Session
from sqlalchemy import event, inspect, orm

from flask_postgresql_audit.core import _default_actor_id

from .enum import Docstatus
from .model import DocumentStaging, _utc_now

_O = t.TypeVar("_O", bound=object)


_actor_id_getter: t.Callable[[], t.Any] = _default_actor_id


def attach_listener(actor_id_getter: t.Callable[[], t.Any] = _default_actor_id):
    """Use one session listener for all DocumentStaging models in this process.

    The latest registration supplies the actor getter. Intermediate transition
    stamping covers changes made through bump(), revise() and delete(); direct
    docstatus assignments are stamped from the final transition only.
    """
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
            obj.submitted_on = _utc_now()
        elif status == Docstatus.CANCELLED:
            obj.cancelled_by = _actor_id_getter()
            obj.cancelled_on = _utc_now()


def _before_flush(
    session: Session,
    flush_context: orm.UOWTransaction,
    instances: t.Sequence[_O] | None,
):
    for obj in session.new:
        if isinstance(obj, DocumentStaging):
            obj.created_by = _actor_id_getter()
            obj.created_on = _utc_now()
            transitions = inspect(obj).info.pop("_document_staging_transitions", None)
            if transitions:
                if (
                    transitions[0] in (Docstatus.CANCELLED, Docstatus.REVISED)
                    and obj.submitted_on is None
                ):
                    obj.submitted_by = _actor_id_getter()
                    obj.submitted_on = _utc_now()
                if transitions[0] == Docstatus.REVISED and obj.cancelled_on is None:
                    obj.cancelled_by = _actor_id_getter()
                    obj.cancelled_on = _utc_now()
                _stamp_transitions(obj, transitions)
                if (
                    obj.docstatus == Docstatus.SUBMITTED
                    and Docstatus.SUBMITTED not in transitions
                ):
                    _stamp_transitions(obj, [Docstatus.SUBMITTED])
                elif (
                    obj.docstatus == Docstatus.CANCELLED
                    and Docstatus.CANCELLED not in transitions
                ):
                    _stamp_transitions(obj, [Docstatus.CANCELLED])
            elif obj.docstatus == Docstatus.SUBMITTED:
                _stamp_transitions(obj, [Docstatus.SUBMITTED])
            elif obj.docstatus == Docstatus.CANCELLED:
                _stamp_transitions(obj, [Docstatus.CANCELLED])
    for obj in session.dirty:
        if isinstance(obj, DocumentStaging):
            state = inspect(obj)
            transitions = state.info.pop("_document_staging_transitions", None) or []
            if transitions:
                _stamp_transitions(obj, transitions)
            added = state.attrs.docstatus.history.added
            if not added:
                continue
            if transitions and transitions[-1] == added[-1]:
                continue
            if added == [Docstatus.SUBMITTED]:
                obj.submitted_by = _actor_id_getter()
                obj.submitted_on = _utc_now()
            if added == [Docstatus.CANCELLED]:
                obj.cancelled_by = _actor_id_getter()
                obj.cancelled_on = _utc_now()
