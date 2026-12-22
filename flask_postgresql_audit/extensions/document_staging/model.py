import typing as t
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy import event, orm
from sqlalchemy.dialects.postgresql import ENUM as PGEnum

from flask_postgresql_audit.typing import OMap

from .enum import Docstatus


def _clear_staging_transitions(state: t.Any, attrs: t.Sequence[str] | None) -> None:
    if attrs is None or "docstatus" in attrs:
        state.info.pop("_document_staging_transitions", None)


def _utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class DocumentStaging:
    __staging_configured__: t.ClassVar[bool]
    __staging_fk_keys__: t.ClassVar[list[sa.ColumnClause[t.Any]]]

    __bump_transitions__: t.ClassVar[dict[Docstatus, Docstatus]] = {
        Docstatus.DRAFT: Docstatus.SUBMITTED,
        Docstatus.SUBMITTED: Docstatus.CANCELLED,
    }

    if t.TYPE_CHECKING:
        __table__: sa.Table
        __tablename__: str

        def __init__(self, **kw: t.Any): ...

    def __init_subclass__(cls, *args, **kwargs) -> None:
        event.listen(cls, "expire", _clear_staging_transitions, raw=True)
        super().__init_subclass__(*args, **kwargs)

    @staticmethod
    def _configure_staging_class(class_: type[t.Any]):
        if not getattr(class_, "__staging_configured__", False):
            table = class_.__table__

            pk_cols: list[sa.ColumnClause[t.Any]] = []
            fk_cols: list[sa.ColumnClause[t.Any]] = []

            for pk in table.primary_key.columns:
                fk_name = f"revision_{pk.name}"
                fk = table.c.get(fk_name)
                if fk is None:
                    fk = next(
                        (column for column in table.columns if column.name == fk_name),
                        None,
                    )
                if fk is None:
                    fk = sa.Column(fk_name, pk.type, nullable=True)
                    table.append_column(fk)

                if not hasattr(class_, fk.key) and not hasattr(class_, fk.name):
                    setattr(class_, fk.name, orm.mapped_column(pk.type, nullable=True))

                pk_cols.append(pk)
                fk_cols.append(fk)

            fk_const_name = f"{class_.__tablename__}_revision_fkey"
            fk_keys = {column.key for column in fk_cols}
            has_revision_fk = any(
                isinstance(constraint, sa.ForeignKeyConstraint)
                and (
                    constraint.name == fk_const_name
                    or set(constraint.column_keys) == fk_keys
                )
                for constraint in table.constraints
            )
            if not has_revision_fk:
                table.append_constraint(
                    sa.ForeignKeyConstraint(
                        fk_cols,
                        pk_cols,
                        name=fk_const_name,
                        ondelete="SET NULL",
                    )
                )

            class_.__staging_fk_keys__ = fk_cols
            class_.__staging_configured__ = True

    docstatus: orm.Mapped[Docstatus] = orm.mapped_column(
        PGEnum(Docstatus, name="docstatus_enum", create_type=True),
        default=Docstatus.DRAFT,
        active_history=True,
    )

    created_on: OMap[datetime] = orm.mapped_column(default=_utc_now)
    created_by: OMap[str]

    submitted_by: OMap[str]
    submitted_on: OMap[datetime]

    cancelled_by: OMap[str]
    cancelled_on: OMap[datetime]

    @orm.declared_attr
    @classmethod
    def revision(cls) -> "orm.Mapped[t.Self | None]":
        return orm.relationship(
            cls,
            uselist=False,
            foreign_keys=lambda: cls.__staging_fk_keys__,
            back_populates="revision_of",
        )

    @orm.declared_attr
    @classmethod
    def revision_of(cls) -> "orm.Mapped[t.Self | None]":
        return orm.relationship(
            cls,
            uselist=False,
            foreign_keys=lambda: cls.__staging_fk_keys__,
            remote_side=lambda: list(cls.__table__.primary_key.columns),
            back_populates="revision",
        )

    def _record_transition(self, status: Docstatus) -> None:
        sa.inspect(self).info.setdefault("_document_staging_transitions", []).append(
            status
        )

    def bump(self):
        if self.docstatus is None:
            self.docstatus = Docstatus.DRAFT
        if self.docstatus not in self.__bump_transitions__:
            msg = f"Invalid docstatus: {self.docstatus.name} cannot be bumped"
            raise ValueError(msg)
        new_status = self.__bump_transitions__[self.docstatus]
        self.docstatus = new_status
        self._record_transition(new_status)

    def revise(self, new_doc: t.Self):
        status = self.docstatus if self.docstatus is not None else Docstatus.DRAFT
        if status != Docstatus.CANCELLED:
            msg = f"Invalid docstatus: {status.name} cannot be revised"
            raise ValueError(msg)
        self.docstatus = Docstatus.REVISED
        self._record_transition(Docstatus.REVISED)
        self.revision = new_doc
        return new_doc

    def delete(self, session: orm.Session | orm.scoped_session[t.Any]):
        status = self.docstatus if self.docstatus is not None else Docstatus.DRAFT
        if status != Docstatus.DRAFT:
            msg = f"Invalid docstatus: {status.name} cannot be deleted"
            raise ValueError(msg)
        actual_session = _resolve_session(session)
        state = sa.inspect(self)
        parent = self.revision_of
        if state.pending:
            if parent is not None:
                parent.revision = None
            actual_session.expunge(self)
        elif state.transient:
            if parent is not None:
                parent.revision = None
        elif state.persistent:
            actual_session.delete(self)
            # A flush sends updates before deletes, but a constraint may allow only one
            # of both documents to be active. A before_flush listener cannot flush.
            if parent is not None and not actual_session._flushing:
                actual_session.flush()
        if parent is not None:
            parent.docstatus = Docstatus.CANCELLED
            parent._record_transition(Docstatus.CANCELLED)


def _resolve_session(session: orm.Session | orm.scoped_session[t.Any]) -> orm.Session:
    if isinstance(session, orm.scoped_session):
        return session()
    return session


def _on_document_staging_mapper_instrument(
    mapper: orm.Mapper[t.Any], class_: type[t.Any]
) -> None:
    if issubclass(class_, DocumentStaging):
        DocumentStaging._configure_staging_class(class_)


event.listen(orm.Mapper, "instrument_class", _on_document_staging_mapper_instrument)
