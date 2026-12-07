"""Queues a distribution code on-chain, shared by course publication and admins."""

import uuid
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from iconomy.core.units import to_wei
from iconomy.distribution_codes.codes import generate_plain_code, hash_code
from iconomy.distribution_codes.models import DistributionCode
from iconomy.indexer.models import OnchainIntent, OnchainIntentKind, OnchainIntentStatus


async def queue_code(
    session: AsyncSession,
    *,
    creator_id: uuid.UUID,
    course_id: str | None,
    name: str | None,
    tokens: int,
    max_redeems: int,
    valid_from: datetime,
    valid_until: datetime,
) -> DistributionCode:
    """The plain text is generated here because the contract only stores its
    hash. The code stays `pending`, and unredeemable, until the indexer sees
    `DistributionCodeCreated` for this intent."""
    plain_code = generate_plain_code()
    code_hash = hash_code(plain_code)
    tokens_wei = to_wei(tokens)

    intent_id = uuid.uuid4()
    session.add(
        OnchainIntent(
            id=intent_id,
            kind=OnchainIntentKind.CREATE_DISTRIBUTION_CODE,
            idempotency_key=str(intent_id),
            status=OnchainIntentStatus.PENDING,
            payload={
                "code_hash": code_hash,
                "tokens_per_redeem": str(tokens_wei),
                "max_redeems": max_redeems,
                "valid_from": int(valid_from.timestamp()),
                "valid_until": int(valid_until.timestamp()),
                # The contract takes a free-form string, so "no course" is empty.
                "course_id": course_id or "",
            },
        )
    )
    # The code row carries an FK to the intent, so the intent has to exist first.
    await session.flush()
    code = DistributionCode(
        code_hash=code_hash,
        plain_code=plain_code,
        name=name,
        course_id=course_id,
        tokens_per_redeem=tokens_wei,
        max_redeems=max_redeems,
        valid_from=valid_from,
        valid_until=valid_until,
        created_by=creator_id,
        intent_id=intent_id,
    )
    session.add(code)
    return code
