"""Token grants — points handed to a member by the platform rather than by
another person.

Two things produce a grant: the welcome grant at sign-up, and an operator
running `member grant`. Both go through the outbox (D5), so the row here
starts `pending` and is completed when the submission is confirmed.

The table exists so the member can be told *why* their balance changed. A
balance that appears with no explanation is worse than no balance at all.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import DateTime, ForeignKey, Numeric, String, func
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from iconomy.circulation.models import UINT256_DIGITS
from iconomy.core.db import Base


class TokenGrantStatus(StrEnum):
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"


class TokenGrant(Base):
    __tablename__ = "token_grants"

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("users.id"), index=True
    )
    # Wei-like units, as everywhere else on the wire to the chain. Numeric,
    # not BigInteger: a thousand tokens is 10^21, well past int64.
    amount: Mapped[int] = mapped_column(Numeric(precision=UINT256_DIGITS, scale=0))
    # Shown to the member in their statement, so it is written in PT-BR.
    reason: Mapped[str] = mapped_column(String(200))
    intent_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("onchain_intents.id"), default=None, index=True
    )
    tx_hash: Mapped[str | None] = mapped_column(String(66), default=None)
    status: Mapped[TokenGrantStatus] = mapped_column(
        String(20), default=TokenGrantStatus.PENDING, index=True
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
