import typing as t

import sqlalchemy as sa
from sqlalchemy import ForeignKey
from sqlalchemy.orm import declared_attr, mapped_column, relationship

from .base import ActivityBase, TransactionBase
from .typing import OMap

if t.TYPE_CHECKING:
    from sqlalchemy.orm import DeclarativeBase, Mapper

    T = t.TypeVar("T")
    TBase = t.TypeVar("TBase", bound=type[DeclarativeBase])


ACTIVITY_ROW_INDEX = "ix_pga_activity_row"
ACTIVITY_TRANSACTION_INDEX = "ix_pga_activity_transaction_id"


class PGAuditFactoryError(Exception):
    pass


def activity_model_factory(
    base_cls: "type[DeclarativeBase]",
    transaction_cls: type[TransactionBase],
    activity_base: type[ActivityBase] = ActivityBase,
    schema_name: str | None = None,
    transaction_fk: bool = False,
    **kwargs,
):
    class PGAuditActivity(base_cls, activity_base):  # ty: ignore[unsupported-base]
        __tablename__ = "pga_activity"
        __table_args__: t.ClassVar[tuple[t.Any, ...]] = (
            # A hash, because an entry of a B-tree index has at most 2704 bytes, and
            # row_key can be longer than that.
            sa.Index(
                ACTIVITY_ROW_INDEX,
                "schema_name",
                "table_name",
                sa.text("jsonb_hash_extended(row_key, 0)"),
                "id",
            ),
            sa.Index(ACTIVITY_TRANSACTION_INDEX, "transaction_id"),
            {"schema": schema_name},
        )

        @declared_attr
        def transaction_id(cls):
            if transaction_fk:
                return mapped_column(
                    sa.BigInteger,
                    sa.ForeignKey(
                        transaction_cls.id,
                        name="pga_activity_transaction_id_fkey",
                    ),
                )
            return mapped_column(sa.BigInteger)

        @declared_attr
        def transaction(cls):
            if transaction_fk:
                return relationship(transaction_cls, backref="activities")
            return relationship(
                transaction_cls,
                primaryjoin=lambda: cls.transaction_id == transaction_cls.id,
                foreign_keys=lambda: [cls.transaction_id],
                backref="activities",
            )

    return PGAuditActivity


def transaction_model_factory(
    base_cls: "type[DeclarativeBase]",
    actor_cls: type | None = None,
    transaction_base: type[TransactionBase] = TransactionBase,
    schema_name: str | None = None,
    actor_fk: bool = True,
    actor_ondelete: str | None = None,
    **kwargs,
):
    if actor_cls:
        actor_mapper: Mapper[DeclarativeBase] = sa.inspect(actor_cls)
        if len(actor_mapper.primary_key) != 1:
            raise PGAuditFactoryError(
                "PGAudit does not support actor class"
                f"with composite PK: {actor_cls.__name__}"
            )

        actor_pk = actor_mapper.primary_key[0]

    class PGAuditTransaction(base_cls, transaction_base):  # ty: ignore[unsupported-base]
        __tablename__ = "pga_transaction"

        @declared_attr
        def actor_id(cls) -> OMap[t.Any]:
            if actor_cls:
                if actor_fk:
                    return mapped_column(
                        actor_pk.type,
                        ForeignKey(
                            actor_pk,
                            name="pga_transaction_actor_id_fkey",
                            ondelete=actor_ondelete,
                        ),
                    )
                return mapped_column(actor_pk.type)
            return mapped_column(sa.Text)

        if actor_cls:

            @declared_attr
            def actor(cls):
                if actor_fk:
                    return relationship(actor_cls, viewonly=True)
                return relationship(
                    actor_cls,
                    primaryjoin=lambda: cls.__table__.c.actor_id == actor_pk,
                    foreign_keys=lambda: [cls.__table__.c.actor_id],
                    viewonly=True,
                )

        @declared_attr.directive
        @classmethod
        def __table_args__(cls):
            return (
                sa.Index(
                    "pga_transaction_native_transaction_id_idx",
                    cls.native_transaction_id,
                ),
                {"schema": schema_name},
            )

    return PGAuditTransaction
