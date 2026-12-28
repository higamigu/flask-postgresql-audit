import typing as t
from datetime import UTC, datetime
from inspect import getattr_static, isdatadescriptor, ismemberdescriptor

import sqlalchemy as sa
from sqlalchemy import event, orm
from sqlalchemy.dialects.postgresql import ENUM as PGEnum
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm.exc import UnmappedColumnError
from sqlalchemy.orm.instrumentation import manager_of_class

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
    def _configure_staging_class(
        class_: type[t.Any], table: sa.Table, *, is_imperative: bool = False
    ):
        # An imperative mapping may be another one of the class, or of its parent.
        if is_imperative or not getattr(class_, "__staging_configured__", False):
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
                    not is_imperative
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


def _mapping_config(class_: type[t.Any]) -> t.Any:
    # SQLAlchemy has no public way to tell the style of a mapping.
    scan = getattr(manager_of_class(class_), "declarative_scan", None)
    return scan() if scan is not None else None


def _is_mapped_imperatively(class_: type[t.Any]) -> bool:
    # If SQLAlchemy renames this class, the mapping raises an error: see
    # _on_document_staging_mapper_constructed().
    return type(_mapping_config(class_)).__name__ == "_ImperativeMapperConfig"


def _inherits_staging_columns(mapper: orm.Mapper[t.Any]) -> bool:
    return (
        mapper.inherits is not None
        and not mapper.concrete
        and issubclass(mapper.inherits.class_, DocumentStaging)
    )


def _has_own_descriptor(class_: type[t.Any], name: str) -> bool:
    """Return whether the application stores an attribute itself, as a property does."""
    attribute = getattr_static(class_, name, None)
    return (
        isdatadescriptor(attribute)
        and not isinstance(attribute, orm.QueryableAttribute)
        # A slot of a dataclass
        and not ismemberdescriptor(attribute)
    )


def _can_map(mapper: orm.Mapper[t.Any], class_: type[t.Any], name: str) -> bool:
    """Return whether nothing else handles an attribute, which may have a plain value."""
    if name in mapper._init_properties or _has_own_descriptor(class_, name):
        return False
    attribute = getattr_static(class_, name, None)
    if (
        attribute is not vars(DocumentStaging).get(name)
        and not isinstance(attribute, orm.QueryableAttribute)
        and not ismemberdescriptor(attribute)
        and (
            isinstance(attribute, (orm.MappedColumn, orm.MapperProperty, sa.Column))
            or hasattr(type(attribute), "__get__")
        )
    ):
        raise ArgumentError(
            f"{class_.__name__} is mapped imperatively, which ignores the definition of "
            f"{name!r} in the class; add it to the table or the properties of the mapping"
        )
    return True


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


def _on_document_staging_mapper_instrument(
    mapper: orm.Mapper[t.Any], class_: type[t.Any]
) -> None:
    if not issubclass(class_, DocumentStaging):
        return
    table = t.cast(sa.Table, mapper.local_table)
    if not _is_mapped_imperatively(class_):
        DocumentStaging._configure_staging_class(class_, table)
    elif not _inherits_staging_columns(mapper):
        columns = set(table.columns)
        DocumentStaging._configure_staging_class(class_, table, is_imperative=True)
        _add_staging_properties(mapper, class_, table, columns)


def _add_staging_properties(
    mapper: orm.Mapper[t.Any],
    class_: type[t.Any],
    table: sa.Table,
    own_columns: set[sa.Column[t.Any]],
) -> None:
    """Add what only a declarative mapping takes from the attributes of the class.

    This happens before SQLAlchemy reads the columns of the table, and those of a join
    with the table of a parent.
    """
    names = {name for column in own_columns for name in (column.name, column.key)}
    # Also if the mapping excludes the column of the revision
    prefix = mapper.column_prefix or ""
    properties = {
        f"{prefix}{column.key}": column
        for column in table.columns
        if column not in own_columns
    }
    for column in _staging_columns():
        if column.name not in names and _can_map(mapper, class_, column.name):
            table.append_column(column)
            properties[column.name] = column
    for name, column in properties.items():
        if _can_map(mapper, class_, name):
            mapper._init_properties[name] = orm.column_property(column)
        if mapper.persist_selectable is not table:
            # The join of a parent with this table may have been read before.
            mapper.persist_selectable._refresh_for_new_column(column)
    for name, relationship in (
        ("revision", _revision_relationship),
        ("revision_of", _revision_of_relationship),
    ):
        if _can_map(mapper, class_, name):
            mapper._init_properties[name] = relationship(class_)


def _on_document_staging_mapper_constructed(
    mapper: orm.Mapper[t.Any], class_: type[t.Any]
) -> None:
    """Check that the values of a class with an existing table are stored."""
    if not issubclass(class_, DocumentStaging):
        return
    status = getattr_static(class_, "docstatus")
    if not _is_mapped_imperatively(class_):
        is_declarative = hasattr(_mapping_config(class_), "declared_columns")
        if status is vars(DocumentStaging)["docstatus"] and not is_declarative:
            raise ArgumentError(f"DocumentStaging cannot map {class_.__name__}")
        if hasattr(class_, "__tablename__"):
            # These could lose values before 1.5.1, too. An error would break them.
            return
    for column in _staging_columns():
        name = column.name
        if not mapper.has_property(name) and not _has_own_descriptor(class_, name):
            raise ArgumentError(
                f"{class_.__name__} must map the column {name!r} of the table "
                f"{mapper.local_table} as {name!r}, because DocumentStaging uses this "
                "name; pass it in the properties of the mapping"
            )
    if not isinstance(status, orm.InstrumentedAttribute):
        raise ArgumentError(
            f"{class_.__name__} must map 'docstatus' as a column, because "
            "DocumentStaging reads its history"
        )
    for column in class_.__staging_fk_keys__:
        try:
            mapper.get_property_by_column(t.cast("sa.Column[t.Any]", column))
        except UnmappedColumnError as error:
            raise ArgumentError(
                f"{class_.__name__} must map the column {column.name!r} of the table "
                f"{mapper.local_table}, because DocumentStaging links revisions with it"
            ) from error
    # The listener compares the status with the old one, also if that is not loaded.
    event.listen(status, "set", _ignore_set, active_history=True)


def _ignore_set(*_: t.Any) -> None:
    pass


event.listen(orm.Mapper, "instrument_class", _on_document_staging_mapper_instrument)
event.listen(
    orm.Mapper, "after_mapper_constructed", _on_document_staging_mapper_constructed
)
