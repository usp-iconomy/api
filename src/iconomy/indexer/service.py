"""Chain indexer — materialises on-chain state into Postgres read-models.

Fase B:
  - `TokensSentWithMessage` → row in `circulation_events` + intent reconciliation
  - `DecayApplied` → log only

Fase C (this file):
  - `SBTIssued` → row in `soul_tokens` + mark enrollment COMPLETED
  - `DistributionCodeCreated` → update `distribution_codes` (pending → active)
  - `DistributionCodeRedeemed` → increment `distribution_codes.redemptions_used`
  - `circulation_events.course_id` enrichment via intent payload (C6.4)
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import String as SAString
from sqlalchemy import cast, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from web3 import AsyncHTTPProvider, AsyncWeb3

from iconomy.accounts.models import User
from iconomy.achievements.models import SoulToken
from iconomy.achievements.repository import SoulTokenRepository
from iconomy.circulation.models import CirculationEvent
from iconomy.core.db import Database
from iconomy.core.hexutil import to_hex_string
from iconomy.core.logging import get_logger
from iconomy.courses.models import Course
from iconomy.distribution_codes.models import DistributionCodeStatus
from iconomy.distribution_codes.repository import DistributionCodeRepository
from iconomy.enrollments.models import Enrollment, EnrollmentStatus
from iconomy.indexer.models import (
    IndexerCursor,
    OnchainIntent,
    OnchainIntentStatus,
)
from iconomy.peacecoin.chain import SBT_REGISTRY_ABI, TOKEN_ABI

logger = get_logger(__name__)

# Head confirmations before a block is treated as indexable (reorg guard).
CONFIRMATIONS = 3

# Cap per get_logs call so a long gap does not request thousands of blocks.
MAX_BLOCKS_PER_TICK = 2_000

# When the cursor falls further behind than this, catching up block-by-block is
# hopeless: public RPCs prune history (reth answers `pruned history
# unavailable`) and the backlog would take hundreds of ticks. We then skip
# forward to `RESYNC_WINDOW_BLOCKS` behind the head and log the gap loudly, so
# the lost range is auditable. Only reachable after a long outage.
MAX_CURSOR_LAG_BLOCKS = 50_000
RESYNC_WINDOW_BLOCKS = 500


@dataclass(frozen=True)
class SentEventData:
    """Decoded `TokensSentWithMessage`, plus the surrounding tx context."""

    tx_hash: str
    block_number: int
    log_index: int
    occurred_at: datetime
    from_address: str
    to_address: str
    amount: int
    bonus: int
    message: str
    sentiment: int


@dataclass(frozen=True)
class DecayEventData:
    tx_hash: str
    block_number: int
    log_index: int
    wallet: str
    before: int
    after: int


@dataclass(frozen=True)
class SbtIssuedEventData:
    tx_hash: str
    block_number: int
    log_index: int
    occurred_at: datetime
    to_address: str
    sbt_id: int
    course_id: str
    has_gps: bool


@dataclass(frozen=True)
class DistributionCodeCreatedEventData:
    tx_hash: str
    block_number: int
    log_index: int
    code_id: int
    tokens_per_redeem: int
    valid_until: int  # unix timestamp


@dataclass(frozen=True)
class DistributionCodeRedeemedEventData:
    tx_hash: str
    block_number: int
    log_index: int
    code_id: int
    redeemer: str
    tokens: int


class ChainIndexer:
    """Reads logs from UAIFAIToken and UAIFAISBTRegistry."""

    def __init__(
        self,
        database: Database,
        *,
        rpc_url: str,
        token_address: str,
        sbt_registry_address: str | None = None,
    ) -> None:
        self._database = database
        self._w3 = AsyncWeb3(AsyncHTTPProvider(rpc_url, request_kwargs={"timeout": 10.0}))
        self._token_address = AsyncWeb3.to_checksum_address(token_address)
        self._sbt_registry_address = (
            AsyncWeb3.to_checksum_address(sbt_registry_address) if sbt_registry_address else None
        )
        self._token_contract = self._w3.eth.contract(address=self._token_address, abi=TOKEN_ABI)
        self._sbt_contract = (
            self._w3.eth.contract(address=self._sbt_registry_address, abi=SBT_REGISTRY_ABI)
            if self._sbt_registry_address
            else None
        )

    async def tick(self) -> int:
        """Returns the number of events materialised this tick."""
        try:
            latest = await self._w3.eth.block_number
        except Exception as exc:
            logger.warning("indexer_rpc_unreachable", error=str(exc))
            return 0
        safe = max(latest - CONFIRMATIONS, 0)

        async with self._database.session() as session:
            # Initialise cursors for both contracts.
            all_addresses = [self._token_address]
            if self._sbt_registry_address:
                all_addresses.append(self._sbt_registry_address)
            for addr in all_addresses:
                await self._ensure_cursor(session, addr, safe)

            cursor = await self._get_cursor(session, self._token_address)

            if safe - cursor.last_block > MAX_CURSOR_LAG_BLOCKS:
                skipped_to = safe - RESYNC_WINDOW_BLOCKS
                logger.warning(
                    "indexer_cursor_fast_forwarded",
                    from_block=cursor.last_block,
                    to_block=skipped_to,
                    skipped_blocks=skipped_to - cursor.last_block,
                    reason="cursor lag exceeds what the RPC can serve",
                )
                cursor.last_block = skipped_to

            from_block = cursor.last_block + 1
            if from_block > safe:
                return 0
            to_block = min(safe, from_block + MAX_BLOCKS_PER_TICK - 1)

            try:
                (
                    sent_events,
                    decay_events,
                    code_created_events,
                    code_redeemed_events,
                    sbt_issued_events,
                ) = await self._fetch_logs(from_block, to_block)
            except Exception as exc:
                logger.warning(
                    "indexer_fetch_failed",
                    from_block=from_block,
                    to_block=to_block,
                    error=str(exc),
                )
                return 0

            applied = 0
            for sent in sent_events:
                applied += await self._apply_sent(session, sent)
            for decay in decay_events:
                logger.info(
                    "decay_applied_indexed",
                    wallet=decay.wallet,
                    before=decay.before,
                    after=decay.after,
                    tx_hash=decay.tx_hash,
                )
            for created in code_created_events:
                await self._apply_distribution_code_created(session, created)
            for redeemed in code_redeemed_events:
                await self._apply_distribution_code_redeemed(session, redeemed)
            for sbt in sbt_issued_events:
                applied += await self._apply_sbt_issued(session, sbt)

            cursor.last_block = to_block
            # Keep the SBT registry cursor in sync.
            if self._sbt_registry_address:
                sbt_cursor = await self._get_cursor(session, self._sbt_registry_address)
                if to_block > sbt_cursor.last_block:
                    sbt_cursor.last_block = to_block
            return applied

    async def _fetch_logs(
        self, from_block: int, to_block: int
    ) -> tuple[
        list[SentEventData],
        list[DecayEventData],
        list[DistributionCodeCreatedEventData],
        list[DistributionCodeRedeemedEventData],
        list[SbtIssuedEventData],
    ]:
        sent_raw = await self._token_contract.events.TokensSentWithMessage.get_logs(
            from_block=from_block, to_block=to_block
        )
        decay_raw = await self._token_contract.events.DecayApplied.get_logs(
            from_block=from_block, to_block=to_block
        )
        code_created_raw = await self._token_contract.events.DistributionCodeCreated.get_logs(
            from_block=from_block, to_block=to_block
        )
        code_redeemed_raw = await self._token_contract.events.DistributionCodeRedeemed.get_logs(
            from_block=from_block, to_block=to_block
        )
        sbt_raw = (
            await self._sbt_contract.events.SBTIssued.get_logs(
                from_block=from_block, to_block=to_block
            )
            if self._sbt_contract
            else []
        )

        # Cache block timestamps so a batch with many events in the same block
        # only hits `eth_getBlockByNumber` once.
        block_cache: dict[int, datetime] = {}

        async def ts_for(block_number: int) -> datetime:
            if block_number not in block_cache:
                block = await self._w3.eth.get_block(block_number)
                block_cache[block_number] = datetime.fromtimestamp(block["timestamp"], tz=UTC)
            return block_cache[block_number]

        sent = [
            SentEventData(
                tx_hash=to_hex_string(raw["transactionHash"]),
                block_number=int(raw["blockNumber"]),
                log_index=int(raw["logIndex"]),
                occurred_at=await ts_for(int(raw["blockNumber"])),
                from_address=raw["args"]["from"],
                to_address=raw["args"]["to"],
                amount=int(raw["args"]["amount"]),
                bonus=int(raw["args"]["bonus"]),
                message=raw["args"]["message"],
                sentiment=int(raw["args"]["sentiment"]),
            )
            for raw in sent_raw
        ]
        decay = [
            DecayEventData(
                tx_hash=to_hex_string(raw["transactionHash"]),
                block_number=int(raw["blockNumber"]),
                log_index=int(raw["logIndex"]),
                wallet=raw["args"]["wallet"],
                before=int(raw["args"]["before"]),
                after=int(raw["args"]["after_"]),
            )
            for raw in decay_raw
        ]
        code_created = [
            DistributionCodeCreatedEventData(
                tx_hash=to_hex_string(raw["transactionHash"]),
                block_number=int(raw["blockNumber"]),
                log_index=int(raw["logIndex"]),
                code_id=int(raw["args"]["codeId"]),
                tokens_per_redeem=int(raw["args"]["tokensPerRedeem"]),
                valid_until=int(raw["args"]["validUntil"]),
            )
            for raw in code_created_raw
        ]
        code_redeemed = [
            DistributionCodeRedeemedEventData(
                tx_hash=to_hex_string(raw["transactionHash"]),
                block_number=int(raw["blockNumber"]),
                log_index=int(raw["logIndex"]),
                code_id=int(raw["args"]["codeId"]),
                redeemer=raw["args"]["redeemer"],
                tokens=int(raw["args"]["tokens"]),
            )
            for raw in code_redeemed_raw
        ]
        sbt_issued = [
            SbtIssuedEventData(
                tx_hash=to_hex_string(raw["transactionHash"]),
                block_number=int(raw["blockNumber"]),
                log_index=int(raw["logIndex"]),
                occurred_at=await ts_for(int(raw["blockNumber"])),
                to_address=raw["args"]["to"],
                sbt_id=int(raw["args"]["sbtId"]),
                course_id=raw["args"]["courseId"],
                has_gps=bool(raw["args"]["hasGPS"]),
            )
            for raw in sbt_raw
        ]
        return sent, decay, code_created, code_redeemed, sbt_issued

    # ── TokensSentWithMessage ──────────────────────────────────────────────

    async def _apply_sent(self, session: AsyncSession, event: SentEventData) -> int:
        """Insert the row and confirm any matching outbox intent. Returns 1 on
        a new insert, 0 if the row was already there (idempotency on tx_hash).
        """
        exists = (
            await session.execute(
                select(CirculationEvent.id).where(CirculationEvent.tx_hash == event.tx_hash)
            )
        ).scalar_one_or_none()
        if exists is not None:
            return 0

        sender_user_id = await _resolve_user_id(session, event.from_address)
        recipient_user_id = await _resolve_user_id(session, event.to_address)
        course_id = await _course_id_from_intent(session, event.tx_hash)

        session.add(
            CirculationEvent(
                tx_hash=event.tx_hash,
                block_number=event.block_number,
                log_index=event.log_index,
                sender_address=event.from_address,
                recipient_address=event.to_address,
                sender_user_id=sender_user_id,
                recipient_user_id=recipient_user_id,
                amount=event.amount,
                bonus=event.bonus,
                message=event.message,
                sentiment=event.sentiment,
                occurred_at=event.occurred_at,
                course_id=course_id,
            )
        )
        await _reconcile_intent(session, event.tx_hash)
        return 1

    # ── SBTIssued ─────────────────────────────────────────────────────────

    async def _apply_sbt_issued(self, session: AsyncSession, event: SbtIssuedEventData) -> int:
        """Materialise a SBTIssued event and mark the matching enrollment COMPLETED."""
        repo = SoulTokenRepository(session)
        if await repo.get_by_sbt_id(event.sbt_id) is not None:
            return 0

        holder_user_id = await _resolve_user_id(session, event.to_address)
        course_title = await _resolve_course_title(session, event.course_id)

        await repo.add(
            SoulToken(
                sbt_id=event.sbt_id,
                holder_address=event.to_address,
                holder_user_id=holder_user_id,
                course_id=event.course_id,
                course_title=course_title,
                token_metadata="{}",
                has_gps=event.has_gps,
                issued_at=event.occurred_at,
            )
        )

        if holder_user_id is not None:
            await _complete_enrollment(session, holder_user_id, event.course_id, event.occurred_at)

        await _reconcile_intent(session, event.tx_hash)
        logger.info(
            "sbt_issued_indexed",
            sbt_id=event.sbt_id,
            to=event.to_address,
            course_id=event.course_id,
        )
        return 1

    # ── DistributionCodeCreated ────────────────────────────────────────────

    async def _apply_distribution_code_created(
        self, session: AsyncSession, event: DistributionCodeCreatedEventData
    ) -> None:
        """Activate the pending distribution code row."""
        codes = DistributionCodeRepository(session)
        intent = await _get_submitted_intent_by_tx(session, event.tx_hash)
        if intent is None:
            logger.warning(
                "distribution_code_created_no_intent",
                code_id=event.code_id,
                tx_hash=event.tx_hash,
            )
            return

        # The intent is the exact link: matching by course breaks for codes
        # without a course and for two pending codes on the same course.
        code = await codes.get_by_intent_id(intent.id)
        course_id: str | None = intent.payload.get("course_id") or None
        if code is None and course_id:
            code = await codes.pending_for_course(course_id)
        if code is None:
            logger.warning(
                "distribution_code_created_no_pending_row",
                code_id=event.code_id,
                course_id=course_id,
            )
            return

        code.onchain_code_id = event.code_id
        code.status = DistributionCodeStatus.ACTIVE
        await _reconcile_intent(session, event.tx_hash)
        logger.info(
            "distribution_code_activated",
            code_id=event.code_id,
            course_id=course_id,
        )

    # ── DistributionCodeRedeemed ───────────────────────────────────────────

    async def _apply_distribution_code_redeemed(
        self, session: AsyncSession, event: DistributionCodeRedeemedEventData
    ) -> None:
        """Increment the redemption counter, possibly marking the code exhausted."""
        codes = DistributionCodeRepository(session)
        code = await codes.get_by_onchain_id(event.code_id)
        if code is None:
            logger.warning(
                "distribution_code_redeemed_unknown_code",
                code_id=event.code_id,
            )
            return

        code.redemptions_used = (code.redemptions_used or 0) + 1
        if code.max_redeems > 0 and code.redemptions_used >= code.max_redeems:
            code.status = DistributionCodeStatus.EXHAUSTED

        await _reconcile_intent_for_redemption(session, event.tx_hash, event.redeemer)
        logger.info(
            "distribution_code_redeemed_indexed",
            code_id=event.code_id,
            redeemer=event.redeemer,
            redemptions_used=code.redemptions_used,
        )

    # ── Cursor helpers ─────────────────────────────────────────────────────

    async def _ensure_cursor(self, session: AsyncSession, contract: str, safe: int) -> None:
        row = await self._get_cursor_or_none(session, contract)
        if row is None:
            session.add(IndexerCursor(contract=contract, last_block=safe))
            logger.info("indexer_cursor_initialised", contract=contract, block=safe)
            await session.flush()

    async def _get_cursor(self, session: AsyncSession, contract: str) -> IndexerCursor:
        row = await self._get_cursor_or_none(session, contract)
        assert row is not None, f"cursor for {contract} not initialised"
        return row

    async def _get_cursor_or_none(
        self, session: AsyncSession, contract: str
    ) -> IndexerCursor | None:
        return (
            await session.execute(select(IndexerCursor).where(IndexerCursor.contract == contract))
        ).scalar_one_or_none()


# ── Module-level helpers ───────────────────────────────────────────────────


async def _resolve_user_id(session: AsyncSession, address: str) -> uuid.UUID | None:
    """Case-insensitive lookup — EIP-55 vs lowercase hex differ."""
    return (
        await session.execute(
            select(User.id).where(func.lower(User.wallet_address) == address.lower())
        )
    ).scalar_one_or_none()


async def _resolve_course_title(session: AsyncSession, course_id: str) -> str | None:
    """Look up title from the platform's courses table (may be None for external courses)."""
    return (
        await session.execute(select(Course.title).where(cast(Course.id, SAString) == course_id))
    ).scalar_one_or_none()


async def _complete_enrollment(
    session: AsyncSession, user_id: uuid.UUID, course_id: str, occurred_at: datetime
) -> None:
    """Close the enrollment for this (user, course) pair: the Token Alma landed.

    Matches COMPLETING as well as ACTIVE. The usual path is the completion
    cron moving the row to COMPLETING and queuing the SBT, so by the time the
    event arrives ACTIVE no longer matches — an enrollment that only accepted
    ACTIVE here would sit in COMPLETING for good. ACTIVE stays in the clause
    for an SBT issued outside the cron, by hand.
    """
    await session.execute(
        update(Enrollment)
        .where(
            Enrollment.user_id == user_id,
            cast(Enrollment.course_id, SAString) == course_id,
            Enrollment.status.in_((EnrollmentStatus.ACTIVE, EnrollmentStatus.COMPLETING)),
        )
        .values(status=EnrollmentStatus.COMPLETED, completed_at=occurred_at)
    )


async def _course_id_from_intent(session: AsyncSession, tx_hash: str) -> str | None:
    """Find a submitted intent whose tx_hash matches; return its course_id if any."""
    intent = await _get_submitted_intent_by_tx(session, tx_hash)
    if intent is None:
        return None
    return intent.payload.get("course_id")


async def _get_submitted_intent_by_tx(session: AsyncSession, tx_hash: str) -> OnchainIntent | None:
    return (
        await session.execute(
            select(OnchainIntent).where(
                func.lower(OnchainIntent.tx_hash) == tx_hash.lower(),
                OnchainIntent.status == OnchainIntentStatus.SUBMITTED,
            )
        )
    ).scalar_one_or_none()


async def _reconcile_intent(session: AsyncSession, tx_hash: str) -> None:
    """Mark the matching submitted intent as CONFIRMED, if any."""
    await session.execute(
        update(OnchainIntent)
        .where(
            func.lower(OnchainIntent.tx_hash) == tx_hash.lower(),
            OnchainIntent.status == OnchainIntentStatus.SUBMITTED,
        )
        .values(status=OnchainIntentStatus.CONFIRMED)
    )


async def _reconcile_intent_for_redemption(
    session: AsyncSession, tx_hash: str, redeemer: str
) -> None:
    """Confirm a REDEEM_DISTRIBUTION_CODE intent by tx_hash.

    The same code can be redeemed by many people; each redemption has its own
    intent keyed by (redeemer address), so we narrow by tx_hash which is unique.
    """
    await _reconcile_intent(session, tx_hash)


# Explicit re-export so worker.py's `from iconomy.indexer.service import ChainIndexer`
# still works unchanged.
__all__ = [
    "CONFIRMATIONS",
    "ChainIndexer",
    "DecayEventData",
    "DistributionCodeCreatedEventData",
    "DistributionCodeRedeemedEventData",
    "SbtIssuedEventData",
    "SentEventData",
]


# `Any` is referenced in type hints via dataclass fields read from web3 logs;
# keep the import so mypy does not warn when logs expose `Any`-typed args.
_ = Any
