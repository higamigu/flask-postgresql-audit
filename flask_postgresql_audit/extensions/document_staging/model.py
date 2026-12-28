import typing as t
from datetime import UTC, datetime
from inspect import getattr_static

import sqlalchemy as sa
from sqlalchemy import event, orm
from sqlalchemy.dialects.postgresql import ENUM as PGEnum
from sqlalchemy.exc import ArgumentError

from flask_postgresql_audit.typing import OMap

from .enum import Docstatus


def _clear_staging_transitions(state: t.Any, attrs: t.Sequence[str] | None) -> None:
    if attrs is None or "docstatus" in attrs:
        state.info.pop("_document_staging_transitions", None)


def _utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _revision_relationship(class_: type[t.Any]) -> "orm.Relationship[t.Any]":
    return orm.relationship(
        class_,
        uselist=False,
        foreign_keys=lambda: class_.__staging_fk_keys__,
        back_populates="revision_of",
    )


def _revision_of_relationship(class_: type[t.Any]) -> "orm.Relationship[t.Any]":
    return orm.relationship(
        class_,
        uselist=False,
        foreign_keys=lambda: class_.__staging_fk_keys__,
        remote_side=lambda: list(
            orm.class_mapper(class_, configure=False).local_table.primary_key
        ),
        back_populates="revision",
    )


class DocumentStaging:
    __staging_configured__: t.ClassVar[bool]
    __staging_uses_table__: t.ClassVar[bool]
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
    def _configure_staging_class(class_: type[t.Any], table: sa.Table):
        # A class that is mapped to an existing table. Otherwise, the declarative mapping
        # has replaced this attribute. The class can be mapped again to another table.
        uses_table = _is_plain_attribute(class_, "docstatus")
        class_.__staging_uses_table__ = uses_table
        if uses_table or not getattr(class_, "__staging_configured__", False):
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

                if (
                    not uses_table
                    and not hasattr(class_, fk.key)
                    and not hasattr(class_, fk.name)
                ):
                    setattr(class_, fk.name, orm.mapped_column(pk.type, nullable=True))

                pk_cols.append(pk)
                fk_cols.append(fk)

            name = getattr(class_, "__tablename__", None) or table.name
            fk_const_name = f"{name}_revision_fkey"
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
        return _revision_relationship(cls)

    @orm.declared_attr
    @classmethod
    def revision_of(cls) -> "orm.Mapped[t.Self | None]":
        return _revision_of_relationship(cls)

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
        table = t.cast(sa.Table, mapper.local_table)
        DocumentStaging._configure_staging_class(class_, table)


event.listen(orm.Mapper, "instrument_class", _on_document_staging_mapper_instrument)


def _staging_columns() -> list[sa.Column[t.Any]]:
    """Return the columns that a declarative mapping creates from DocumentStaging."""
    return [
        sa.Column(
            "docstatus",
            PGEnum(Docstatus, name="docstatus_enum", create_type=True),
            default=Docstatus.DRAFT,
            nullable=False,
        ),
        sa.Column("created_on", sa.DateTime, default=_utc_now),
        sa.Column("created_by", sa.String),
        sa.Column("submitted_by", sa.String),
        sa.Column("submitted_on", sa.DateTime),
        sa.Column("cancelled_by", sa.String),
        sa.Column("cancelled_on", sa.DateTime),
    ]


def _is_plain_attribute(class_: type[t.Any], name: str) -> bool:
    """Return whether an attribute is not mapped, and may be replaced by a mapping.

    That is the declaration of DocumentStaging itself, of which some are annotations
    without an attribute, or the default value of a dataclass field.
    """
    attribute = getattr_static(class_, name, None)
    return attribute is vars(DocumentStaging).get(name) or isinstance(
        attribute, (Docstatus, str, datetime, type(None))
    )


def _add_property(
    mapper: orm.Mapper[t.Any], name: str, prop: orm.MapperProperty[t.Any]
) -> None:
    # In the future, SQLAlchemy will not replace the default value of a dataclass field.
    # It is not needed there, because __init__() has its own reference.
    if name in vars(mapper.class_):
        delattr(mapper.class_, name)
    mapper.add_property(name, prop)


def _on_document_staging_mapper_constructed(
    mapper: orm.Mapper[t.Any], class_: type[t.Any]
) -> None:
    """Map what only a declarative mapping takes from the attributes of the class."""
    if not issubclass(class_, DocumentStaging) or not class_.__staging_uses_table__:
        return
    table = t.cast(sa.Table, mapper.local_table)
    names = {name for column in table.columns for name in (column.name, column.key)}
    for column in _staging_columns():
        if not _is_plain_attribute(class_, column.name):
            continue  # It is mapped, or the application has its own attribute.
        if column.name in names:
            # The listener would set an attribute that is not stored.
            raise ArgumentError(
                f"{class_.__name__} must map the column {column.name!r} of the table "
                f"{table.name!r} as {column.name!r}, because DocumentStaging uses this "
                "name; pass it in the properties of the mapping"
            )
        table.append_column(column)
        _add_property(mapper, column.name, orm.column_property(column))
    if _is_plain_attribute(class_, "revision"):
        _add_property(mapper, "revision", _revision_relationship(class_))
    if _is_plain_attribute(class_, "revision_of"):
        _add_property(mapper, "revision_of", _revision_of_relationship(class_))
    # The listener compares the status with the old one, also if that is not loaded.
    event.listen(class_.docstatus, "set", _ignore_set, active_history=True)


def _ignore_set(*_: t.Any) -> None:
    pass


event.listen(
    orm.Mapper, "after_mapper_constructed", _on_document_staging_mapper_constructed
)
