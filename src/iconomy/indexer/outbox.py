"""Outbox processor — drains pending intents and submits them on-chain.

Called by a worker cron. Uses `SELECT ... FOR UPDATE SKIP LOCKED` so multiple
worker replicas never grab the same intent, and crashes mid-batch leave the
lock behind (the next run picks the row up again).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from iconomy.accounts.grants import TokenGrant
from iconomy.core.db import Database
from iconomy.core.logging import get_logger
from iconomy.indexer.models import OnchainIntent, OnchainIntentKind, OnchainIntentStatus
from iconomy.peacecoin.adapter import PeaceCoinAdapter

logger = get_logger(__name__)

BATCH_SIZE = 10

# How many times to retry a submission before giving up. Keeps a transient RPC
# fault from permanently failing a member's transfer, while still bounding the
# damage from a genuinely broken intent (bad payload, reverting contract call).
MAX_ATTEMPTS = 5


class PermanentIntentError(Exception):
    """Raised for failures retrying cannot fix — an unknown intent kind, a
    malformed payload. These go straight to FAILED instead of burning retries.
    """


def _field(payload: dict[str, Any], key: str, cast: Callable[[Any], Any] = str) -> Any:
    """Read one payload field, or fail the intent for good.

    A payload missing a field, or carrying the wrong type, reads the same way
    on every retry — so this is permanent, not something to burn five attempts
    and several minutes of the member's patience on.
    """
    try:
        return cast(payload[key])
    except (KeyError, TypeError, ValueError) as exc:
        raise PermanentIntentError(f"malformed payload: {key}") from exc


class OutboxProcessor:
    def __init__(self, database: Database, peacecoin: PeaceCoinAdapter) -> None:
        self._database = database
        self._peacecoin = peacecoin

    async def tick(self) -> int:
        """One pass over the queue. Returns how many intents it touched."""
        async with self._database.session() as session:
            statement = (
                select(OnchainIntent)
                .where(OnchainIntent.status == OnchainIntentStatus.PENDING)
                .order_by(OnchainIntent.created_at)
                .limit(BATCH_SIZE)
                .with_for_update(skip_locked=True)
            )
            intents = list((await session.execute(statement)).scalars())
            for intent in intents:
                await self._submit_one(session, intent)
        return len(intents)

    async def _submit_one(self, session: AsyncSession, intent: OnchainIntent) -> None:
        intent.attempts += 1
        try:
            tx_hash = await self._dispatch(intent)
        except Exception as exc:
            intent.failure_reason = str(exc)[:500]
            terminal = isinstance(exc, PermanentIntentError) or intent.attempts >= MAX_ATTEMPTS
            # Staying PENDING is what makes the next tick pick it up again.
            intent.status = OnchainIntentStatus.FAILED if terminal else OnchainIntentStatus.PENDING
            logger.warning(
                "intent_submission_failed",
                intent_id=str(intent.id),
                kind=intent.kind.value,
                attempts=intent.attempts,
                will_retry=not terminal,
                error=str(exc),
            )
            return
        intent.status = OnchainIntentStatus.SUBMITTED
        intent.tx_hash = tx_hash
        if intent.kind == OnchainIntentKind.ADMIN_MINT:
            await session.execute(
                update(TokenGrant).where(TokenGrant.intent_id == intent.id).values(tx_hash=tx_hash)
            )
        logger.info(
            "intent_submitted",
            intent_id=str(intent.id),
            kind=intent.kind.value,
            tx_hash=tx_hash,
        )

    async def _dispatch(self, intent: OnchainIntent) -> str:
        """Map intent kind → adapter call."""
        p = intent.payload
        if intent.kind == OnchainIntentKind.SEND_WITH_MESSAGE:
            return await self._peacecoin.send_with_message(
                _field(p, "from"),
                _field(p, "to"),
                _field(p, "amount_wei", int),
                _field(p, "message"),
                _field(p, "sentiment", int),
            )
        if intent.kind == OnchainIntentKind.CREATE_DISTRIBUTION_CODE:
            return await self._peacecoin.create_distribution_code(
                course_id=_field(p, "course_id"),
                code_hash=_field(p, "code_hash"),
                tokens_per_redeem=_field(p, "tokens_per_redeem", int),
                max_redeems=_field(p, "max_redeems", int),
                valid_from=_field(p, "valid_from", int),
                valid_until=_field(p, "valid_until", int),
            )
        if intent.kind == OnchainIntentKind.REDEEM_DISTRIBUTION_CODE:
            return await self._peacecoin.redeem_distribution_code(
                code_id=_field(p, "code_id", int),
                plain_code=_field(p, "plain_code"),
                redeemer_address=_field(p, "redeemer"),
            )
        if intent.kind == OnchainIntentKind.ADMIN_MINT:
            return await self._peacecoin.admin_mint(
                to_address=_field(p, "to"),
                amount_wei=_field(p, "amount_wei", int),
            )
        if intent.kind == OnchainIntentKind.ISSUE_SBT:
            return await self._peacecoin.issue_sbt(
                to_address=_field(p, "to"),
                course_id=_field(p, "course_id"),
                metadata=p.get("metadata", "{}"),
                has_gps=bool(p.get("has_gps", False)),
            )
        raise PermanentIntentError(f"unsupported intent kind: {intent.kind.value}")
