"""Queuing a token grant.

Shared by the operator command (`member grant`) and, from Bloco 3, by member
provisioning. Both need the same thing: an `ADMIN_MINT` intent in the outbox
plus a `token_grants` row the member can read in their statement.

Nothing here touches the chain. The worker submits; the reconciliation
completes the row. That is D5, and it is what makes a grant safe to retry.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from iconomy.accounts.grants import TokenGrant, TokenGrantStatus
from iconomy.accounts.models import User
from iconomy.core.logging import get_logger
from iconomy.core.units import to_wei
from iconomy.indexer.models import OnchainIntent, OnchainIntentKind, OnchainIntentStatus

logger = get_logger(__name__)


async def list_grants(
    session: AsyncSession, user_id: uuid.UUID, *, limit: int = 50
) -> list[TokenGrant]:
    """A member's grants, newest first.

    Failed grants are left out: no tokens arrived, so showing one in the
    statement next to real transfers would be a lie.
    """
    statement = (
        select(TokenGrant)
        .where(
            TokenGrant.user_id == user_id,
            TokenGrant.status != TokenGrantStatus.FAILED,
        )
        .order_by(TokenGrant.occurred_at.desc())
        .limit(limit)
    )
    return list((await session.execute(statement)).scalars().all())


async def queue_grant(
    session: AsyncSession,
    user: User,
    *,
    amount_tokens: int,
    reason: str,
    idempotency_key: str,
) -> TokenGrant | None:
    """Queue a grant of whole tokens for `user`.

    Returns the new row, or None when `idempotency_key` was already used —
    which is what makes running the same grant twice a no-op instead of
    double-crediting someone.

    Raises ValueError if the member has no wallet yet: without one there is
    nowhere to mint to, and silently skipping would hide the problem.
    """
    if user.wallet_address is None:
        raise ValueError(f"{user.email} has no wallet yet; cannot grant tokens")
    if amount_tokens <= 0:
        raise ValueError("grant amount must be greater than zero")

    amount_wei = to_wei(amount_tokens)
    intent_id = uuid.uuid4()

    # ON CONFLICT, not SELECT-then-INSERT: signing in loads several pages at
    # once, each resolving the member in its own transaction, and none of them
    # can see the others' uncommitted row. A plain existence check lets them
    # all through, and the losers raise — which in PostgreSQL aborts the whole
    # transaction, so the member's request fails rather than merely skipping
    # the grant. Catching the error afterwards does not help: by then the
    # session is unusable.
    inserted = await session.execute(
        pg_insert(OnchainIntent)
        .values(
            id=intent_id,
            kind=OnchainIntentKind.ADMIN_MINT,
            idempotency_key=idempotency_key,
            status=OnchainIntentStatus.PENDING,
            payload={"to": user.wallet_address, "amount_wei": str(amount_wei)},
        )
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
        .returning(OnchainIntent.id)
    )
    if inserted.scalar_one_or_none() is None:
        logger.info("grant_already_queued", user_id=str(user.id), key=idempotency_key)
        return None
    grant = TokenGrant(
        user_id=user.id,
        amount=amount_wei,
        reason=reason,
        intent_id=intent_id,
        status=TokenGrantStatus.PENDING,
    )
    session.add(grant)
    await session.flush()
    logger.info(
        "grant_queued",
        user_id=str(user.id),
        amount_tokens=amount_tokens,
        reason=reason,
        intent_id=str(intent_id),
    )
    return grant
