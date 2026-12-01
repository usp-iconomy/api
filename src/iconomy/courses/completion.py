"""Completion checker (RF-05) — C7.

Runs as a cron every 5 minutes. For each ACTIVE enrollment in a course that
issues an SBT, it checks the configured completion criteria and, if they are
all met, queues an ISSUE_SBT intent and advances the enrollment to COMPLETING.

The intent is confirmed by the outbox → adapter → indexer pipeline:
  `process_pending_intents` submits `issueSBT`
  → `index_chain_events` sees `SBTIssued`
  → `_apply_sbt_issued` writes `soul_tokens` and flips enrollment to COMPLETED.

Fase C implements only `min_token_sends`. The other criteria
(`min_attendance_pct`, `required_activities`) require Fase E attendance
tracking and are stored but not evaluated here.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from iconomy.accounts.models import User
from iconomy.circulation.models import CirculationEvent
from iconomy.core.db import Database
from iconomy.core.logging import get_logger
from iconomy.courses.models import CompletionCriteria, Course
from iconomy.enrollments.models import Enrollment, EnrollmentStatus
from iconomy.indexer.models import OnchainIntent, OnchainIntentKind, OnchainIntentStatus

logger = get_logger(__name__)

# Batch ceiling so a cold start with many stale enrollments does not time out.
BATCH_SIZE = 50


class CompletionChecker:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def check_all(self) -> int:
        """One pass. Returns the number of SBT intents queued this run."""
        async with self._database.session() as session:
            candidates = await self._load_candidates(session)
            queued = 0
            for enrollment, course, criteria, wallet in candidates:
                if await self._criteria_met(session, enrollment, criteria):
                    await self._queue_sbt(session, enrollment, course, wallet)
                    enrollment.status = EnrollmentStatus.COMPLETING
                    queued += 1
                    logger.info(
                        "sbt_intent_queued",
                        course_id=str(enrollment.course_id),
                        user_id=str(enrollment.user_id),
                    )
            return queued

    # ── Helpers ───────────────────────────────────────────────────────────────

    async def _load_candidates(
        self, session: AsyncSession
    ) -> list[tuple[Enrollment, Course, CompletionCriteria | None, str]]:
        """ACTIVE enrollments in SBT-issuing courses, with criteria and wallet."""
        statement = (
            select(Enrollment, Course, CompletionCriteria, User.wallet_address)
            .join(Course, Enrollment.course_id == Course.id)
            .join(User, Enrollment.user_id == User.id)
            .outerjoin(CompletionCriteria, CompletionCriteria.course_id == Course.id)
            .where(
                Course.issues_sbt.is_(True),
                Enrollment.status == EnrollmentStatus.ACTIVE,
                User.wallet_address.isnot(None),
            )
            .limit(BATCH_SIZE)
        )
        rows = (await session.execute(statement)).all()
        return [(e, c, crit, w) for e, c, crit, w in rows]

    async def _criteria_met(
        self,
        session: AsyncSession,
        enrollment: Enrollment,
        criteria: CompletionCriteria | None,
    ) -> bool:
        """Return True only if every *configured* criterion is satisfied.

        A course with no criteria row and `issues_sbt=True` requires a manual
        admin action — auto-completion never fires for it.
        """
        if criteria is None:
            return False

        has_any_criterion = any(
            v is not None
            for v in (
                criteria.min_token_sends,
                criteria.min_attendance_pct,
                criteria.required_activities,
            )
        )
        if not has_any_criterion:
            return False

        if criteria.min_token_sends is not None:
            sends = await self._count_sends_since(
                session, enrollment.user_id, enrollment.enrolled_at
            )
            if sends < criteria.min_token_sends:
                return False

        # min_attendance_pct and required_activities: Fase E (not evaluated yet).

        return True

    async def _count_sends_since(
        self, session: AsyncSession, user_id: uuid.UUID, since: object
    ) -> int:
        result = await session.execute(
            select(func.count()).where(
                CirculationEvent.sender_user_id == user_id,
                CirculationEvent.occurred_at >= since,
            )
        )
        return int(result.scalar_one())

    async def _queue_sbt(
        self,
        session: AsyncSession,
        enrollment: Enrollment,
        course: Course,
        wallet_address: str,
    ) -> None:
        intent_id = uuid.uuid4()
        session.add(
            OnchainIntent(
                id=intent_id,
                kind=OnchainIntentKind.ISSUE_SBT,
                # Idempotency: at most one SBT per (user, course).
                idempotency_key=f"sbt:{enrollment.user_id}:{enrollment.course_id}",
                status=OnchainIntentStatus.PENDING,
                payload={
                    "to": wallet_address,
                    "course_id": str(enrollment.course_id),
                    "metadata": "{}",
                    "has_gps": course.in_person,
                },
            )
        )
