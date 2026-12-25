from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import BigInteger, Text
from sqlalchemy.dialects.postgresql import INET, JSONB
from sqlalchemy.orm import Mapped, declared_attr, mapped_column

from .types import XID8
from .typing import OMap


class ActivityBase:
    if TYPE_CHECKING:
        transaction_id: Mapped[int]
        transaction: Mapped["TransactionBase"]

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    schema_name: OMap[str] = mapped_column(Text)
    table_name: OMap[str] = mapped_column(Text)

    relid: OMap[int]
    issued_at: OMap[datetime]
    native_transaction_id: OMap[int] = mapped_column(XID8, index=True)
    verb: OMap[str] = mapped_column(Text)

    row_key: OMap[list[str]] = mapped_column(JSONB, default=[], server_default="[]")
    old_data: OMap[dict] = mapped_column(JSONB, default={}, server_default="{}")
    changed_data: OMap[dict] = mapped_column(JSONB, default={}, server_default="{}")

    def __repr__(self):
        return (
            f"<{self.__class__.__name__} table_name={self.table_name!r} id={self.id!r}>"
        )


class TransactionBase:
    if TYPE_CHECKING:
        actor_id: declared_attr[Any]

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    native_transaction_id: OMap[int] = mapped_column(XID8)
    issued_at: OMap[datetime]
    client_addr: OMap[str] = mapped_column(INET)
    # "session" if a Session sent the actor, even if it had none, otherwise "trigger".
    # NULL for rows from before 1.4.0, whose origin is not known. Deferred, because the
    # column does not exist until the migration has run.
    source: OMap[str] = mapped_column(Text, deferred=True)
    # Optional JSONB metadata from metadata_getter / audit.transaction_context().
    # Deferred, because the column does not exist until the 1.5.0 migration has run.
    extra_data: OMap[dict[str, Any]] = mapped_column(JSONB, deferred=True)

    def __repr__(self):
        return (
            f"<{self.__class__.__name__} id={self.id!r} issued_at={self.issued_at!r}>"
        )
