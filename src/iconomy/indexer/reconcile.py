"""Reconciliation of submitted intents (Bloco 4.1).

The outbox submits an intent and leaves it `submitted`; the indexer moves it to
`confirmed` when it sees the matching on-chain event. That works for every kind
except one: `adminMint` emits a plain `Transfer`, which the indexer does not
consume, so a welcome grant would sit `submitted` — and its `token_grants` row
`pending` — for good.

This cron closes that gap and, more generally, keeps nothing stuck in silence:

  - reverted receipt            → the intent fails, and whatever the API wrote
                                  optimistically is undone;
  - success, self-confirming    → confirmed here (the indexer never will);
  - success, indexed kind, old  → the indexer is lagging: log it, but let the
                                  indexer own the transition;
  - no receipt after a long     → stuck: log and alert, never auto-resubmit
    while                         (a resubmit could double-spend).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from iconomy.accounts.grants import TokenGrant, TokenGrantStatus
from iconomy.core.db import Database
from iconomy.core.logging import get_logger
from iconomy.enrollments.models import Enrollment, EnrollmentStatus
from iconomy.indexer.models import OnchainIntent, OnchainIntentKind, OnchainIntentStatus
from iconomy.ops.alerts import Alerter
from iconomy.peacecoin.adapter import PeaceCoinAdapter, TxOutcome

logger = get_logger(__name__)

# Leave a submission alone until it has had a fair chance to be mined and
# indexed. Below this, "still submitted" means nothing is wrong.
MIN_AGE = timedelta(minutes=2)
# A success the indexer still has not picked up after this is worth a warning.
INDEXER_LAG_WARN = timedelta(minutes=10)
# No receipt at all after this: the transaction is lost or dropped.
STUCK_AFTER = timedelta(minutes=30)

BATCH_SIZE = 20

# Kinds the indexer confirms from an on-chain event. Reconciliation only
# *observes* these — it never flips them to confirmed, or it would race the
# indexer and skip the read-model row the event would have written.
INDEXED_KINDS = frozenset(
    {
        OnchainIntentKind.SEND_WITH_MESSAGE,
        OnchainIntentKind.CREATE_DISTRIBUTION_CODE,
        OnchainIntentKind.REDEEM_DISTRIBUTION_CODE,
        OnchainIntentKind.ISSUE_SBT,
    }
)
# Kinds with no indexed event: reconciliation is the only thing that confirms
# them, straight from the receipt.
SELF_CONFIRMING_KINDS = frozenset({OnchainIntentKind.ADMIN_MINT})


class ReconciliationProcessor:
    def __init__(
        self, database: Database, peacecoin: PeaceCoinAdapter, alerter: Alerter | None = None
    ) -> None:
        self._database = database
        self._peacecoin = peacecoin
        self._alerter = alerter

    async def tick(self) -> int:
        """One pass. Returns how many intents changed state."""
        now = datetime.now(UTC)
        async with self._database.session() as session:
            statement = (
                select(OnchainIntent)
                .where(
                    OnchainIntent.status == OnchainIntentStatus.SUBMITTED,
                    OnchainIntent.tx_hash.isnot(None),
                    OnchainIntent.updated_at < now - MIN_AGE,
                )
                .order_by(OnchainIntent.updated_at)
                .limit(BATCH_SIZE)
                .with_for_update(skip_locked=True)
            )
            intents = list((await session.execute(statement)).scalars())
            changed = 0
            for intent in intents:
                if await self._reconcile_one(session, intent, now):
                    changed += 1
            return changed

    async def _reconcile_one(
        self, session: AsyncSession, intent: OnchainIntent, now: datetime
    ) -> bool:
        assert intent.tx_hash is not None
        outcome = await self._peacecoin.transaction_status(intent.tx_hash)
        age = now - intent.updated_at

        if outcome == TxOutcome.REVERTED:
            await self._fail(session, intent, "transaction reverted on-chain")
            return True

        if outcome == TxOutcome.SUCCESS:
            if intent.kind in SELF_CONFIRMING_KINDS:
                await self._confirm_self(session, intent)
                return True
            # Indexed kind that succeeded but is still submitted: the event is
            # on-chain, so the indexer is behind. Flag it, but do not confirm —
            # confirming here would skip the read-model row the indexer writes.
            if age > INDEXER_LAG_WARN:
                logger.error(
                    "indexer_lagging_behind_confirmed_tx",
                    intent_id=str(intent.id),
                    kind=intent.kind.value,
                    tx_hash=intent.tx_hash,
                    age_seconds=int(age.total_seconds()),
                )
            return False

        # PENDING: no receipt. Mark terminally stuck after the deadline so the
        # cron does not repeat the same alert every two minutes. Never resubmit:
        # a transaction without a visible receipt may still be mined later.
        if age > STUCK_AFTER:
            intent.status = OnchainIntentStatus.STUCK
            intent.failure_reason = "no receipt after 30 minutes; manual review required"
            logger.error(
                "intent_stuck_no_receipt",
                intent_id=str(intent.id),
                kind=intent.kind.value,
                tx_hash=intent.tx_hash,
                age_seconds=int(age.total_seconds()),
            )
            if self._alerter is not None:
                await self._alerter.send(
                    f"Intenção {intent.kind.value} presa sem recibo há "
                    f"{int(age.total_seconds() // 60)} min (tx {intent.tx_hash[:12]}…). "
                    "Não será reenviada automaticamente."
                )
            return True
        return False

    async def _confirm_self(self, session: AsyncSession, intent: OnchainIntent) -> None:
        intent.status = OnchainIntentStatus.CONFIRMED
        if intent.kind == OnchainIntentKind.ADMIN_MINT:
            await self._set_grant_status(session, intent, TokenGrantStatus.COMPLETED)
        logger.info(
            "intent_confirmed_by_reconcile", intent_id=str(intent.id), kind=intent.kind.value
        )

    async def _fail(self, session: AsyncSession, intent: OnchainIntent, reason: str) -> None:
        intent.status = OnchainIntentStatus.FAILED
        intent.failure_reason = reason[:500]
        # Undo what the API recorded on the optimistic assumption it would land.
        if intent.kind == OnchainIntentKind.ADMIN_MINT:
            await self._set_grant_status(session, intent, TokenGrantStatus.FAILED)
        elif intent.kind == OnchainIntentKind.REDEEM_DISTRIBUTION_CODE:
            await self._drop_enrollment(session, intent)
        logger.warning(
            "intent_reconciled_failed",
            intent_id=str(intent.id),
            kind=intent.kind.value,
            reason=reason,
        )

    async def _set_grant_status(
        self, session: AsyncSession, intent: OnchainIntent, status: TokenGrantStatus
    ) -> None:
        await session.execute(
            update(TokenGrant).where(TokenGrant.intent_id == intent.id).values(status=status)
        )

    async def _drop_enrollment(self, session: AsyncSession, intent: OnchainIntent) -> None:
        """A reverted redemption means the member never got the tokens, so the
        enrolment it created should not stand."""
        user_id = intent.payload.get("user_id")
        course_id = intent.payload.get("course_id")
        if not user_id or not course_id:
            return
        await session.execute(
            update(Enrollment)
            .where(
                Enrollment.user_id == user_id,
                Enrollment.course_id == course_id,
                Enrollment.status == EnrollmentStatus.ACTIVE,
            )
            .values(status=EnrollmentStatus.DROPPED)
        )
