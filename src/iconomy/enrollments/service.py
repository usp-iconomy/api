"""The four enrolment routes (RF-04).

Each access type has its own gate, and the gate it checks is the one the member
asked for — a course offering several does not let one substitute for another.
That matters most for RN-08: Token Alma prerequisites must not be reachable by
circulating tokens or by any other means.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from iconomy.accounts.models import User
from iconomy.achievements.models import SoulToken
from iconomy.circulation.repository import CirculationRepository
from iconomy.core.db import Database
from iconomy.core.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from iconomy.core.logging import get_logger
from iconomy.core.units import to_tokens
from iconomy.courses.models import AccessType, Course, CourseStatus
from iconomy.courses.repository import CourseRepository
from iconomy.distribution_codes.models import DistributionCode
from iconomy.distribution_codes.repository import DistributionCodeRepository
from iconomy.enrollments.models import Enrollment
from iconomy.enrollments.repository import EnrollmentRepository
from iconomy.enrollments.schemas import EnrollOutcome, EnrollRequest, EnrollResponse
from iconomy.indexer.models import OnchainIntent, OnchainIntentKind, OnchainIntentStatus
from iconomy.peacecoin.adapter import PeaceCoinAdapter

logger = get_logger(__name__)


class EnrollmentService:
    def __init__(self, database: Database, peacecoin: PeaceCoinAdapter) -> None:
        self._database = database
        self._peacecoin = peacecoin

    async def enroll(
        self, user: User, course_id: uuid.UUID, request: EnrollRequest
    ) -> EnrollResponse:
        if user.wallet_address is None:
            raise ConflictError("Your wallet is still being provisioned.")

        async with self._database.session() as session:
            course = await CourseRepository(session).get(course_id)
            if course is None or course.status != CourseStatus.PUBLISHED:
                raise NotFoundError("This course is not available for enrolment.")

            enrollments = EnrollmentRepository(session)
            if await enrollments.get(user.id, course_id) is not None:
                raise ConflictError("You are already enrolled in this course.")

            if request.access_type.value not in course.access_types:
                raise ValidationError(
                    "This course does not offer that access type.",
                    offered=course.access_types,
                )

            enrollment, intent_id = await self._admit(session, user, course, request)
            await enrollments.add(enrollment)
            logger.info(
                "member_enrolled",
                course_id=str(course_id),
                user_id=str(user.id),
                access_type=request.access_type.value,
            )
            return EnrollResponse(
                status=EnrollOutcome.ENROLLED,
                access_type=request.access_type,
                intent_id=str(intent_id) if intent_id else None,
            )

    async def _admit(
        self,
        session: AsyncSession,
        user: User,
        course: Course,
        request: EnrollRequest,
    ) -> tuple[Enrollment, uuid.UUID | None]:
        """Run the gate for the requested access type and build the enrolment."""
        match request.access_type:
            case AccessType.OPEN:
                return self._admit_open(user, course), None
            case AccessType.CIRCULATION:
                return await self._admit_circulation(session, user, course), None
            case AccessType.DISTRIBUTION_CODE:
                return await self._admit_distribution_code(session, user, course, request)
            case AccessType.SBT:
                return await self._admit_sbt(session, user, course), None

    # ── Tipo 1: open ──

    def _admit_open(self, user: User, course: Course) -> Enrollment:
        """No gate. Publishing the course was the decision."""
        return Enrollment(course_id=course.id, user_id=user.id, access_type=AccessType.OPEN)

    # ── Tipo 2: 30-day circulation (RN-03) ──

    async def _admit_circulation(
        self, session: AsyncSession, user: User, course: Course
    ) -> Enrollment:
        """Reads the sliding-window read-model, never the contract.

        `meetsCirculationCriteria` on-chain uses a fixed 30-day bucket that
        resets at epoch boundaries, so it would answer differently — and
        wrongly, for our purposes. RN-03 asks for circulation *history*.
        """
        assert user.wallet_address is not None  # checked by the caller
        minimum = course.min_circulation
        if minimum is None:
            # A course offering circulation access without a threshold is a
            # configuration bug, not something to silently let through.
            raise ValidationError("This course has no circulation threshold configured.")

        circulated_wei = await CirculationRepository(session).circulation_30d(user.wallet_address)
        circulated = to_tokens(circulated_wei)
        if circulated < minimum:
            raise ForbiddenError(
                f"Insufficient circulation. You circulated {circulated} UAIFAI in the "
                f"last 30 days; this course requires {minimum}.",
                circulated=circulated,
                required=minimum,
            )
        return Enrollment(
            course_id=course.id,
            user_id=user.id,
            access_type=AccessType.CIRCULATION,
            circulation_at_enroll=circulated_wei,
        )

    # ── Tipo 3: distribution code ──

    async def _admit_distribution_code(
        self,
        session: AsyncSession,
        user: User,
        course: Course,
        request: EnrollRequest,
    ) -> tuple[Enrollment, uuid.UUID]:
        """Validates the code locally, then queues the on-chain redemption.

        The tokens arrive asynchronously: the worker submits
        `redeemDistributionCode` signed by the member, and the indexer confirms
        it. The enrolment itself is immediate so the member is not left waiting.
        """
        assert user.wallet_address is not None
        if not request.distribution_code or not request.distribution_code.strip():
            raise ValidationError("A distribution code is required for this access type.")

        codes = DistributionCodeRepository(session)
        code = await codes.get_by_plain_code(request.distribution_code)
        if code is None or code.course_id != str(course.id):
            raise ValidationError("Invalid distribution code for this course.")

        reason = codes.rejection_reason(code)
        if reason is not None:
            raise ValidationError(reason)

        # The contract keeps `hasRedeemed[codeId][msg.sender]`, so a second
        # redemption by the same wallet reverts. Catch it here instead.
        if await self._already_redeemed(session, user.id, code):
            raise ValidationError("You have already redeemed this code.")

        intent_id = uuid.uuid4()
        session.add(
            OnchainIntent(
                id=intent_id,
                kind=OnchainIntentKind.REDEEM_DISTRIBUTION_CODE,
                idempotency_key=str(intent_id),
                status=OnchainIntentStatus.PENDING,
                payload={
                    "code_id": code.onchain_code_id,
                    "plain_code": code.plain_code,
                    "redeemer": user.wallet_address,
                    "course_id": str(course.id),
                    "user_id": str(user.id),
                },
            )
        )
        return (
            Enrollment(
                course_id=course.id,
                user_id=user.id,
                access_type=AccessType.DISTRIBUTION_CODE,
                distribution_code_id=code.onchain_code_id,
            ),
            intent_id,
        )

    async def _already_redeemed(
        self, session: AsyncSession, user_id: uuid.UUID, code: DistributionCode
    ) -> bool:
        if code.onchain_code_id is None:
            return False
        statement = select(Enrollment.id).where(
            Enrollment.user_id == user_id,
            Enrollment.distribution_code_id == code.onchain_code_id,
        )
        return (await session.execute(statement)).scalar_one_or_none() is not None

    # ── Tipo 4: prerequisite Token Alma (RN-08) ──

    async def _admit_sbt(self, session: AsyncSession, user: User, course: Course) -> Enrollment:
        """Checks the prerequisite SBT — cache first, chain as the fallback.

        RN-08: this gate has no alternative. No amount of circulation, and no
        payment, substitutes for having completed the prerequisite course.
        """
        assert user.wallet_address is not None
        prerequisite_id = course.prerequisite_course_id
        if prerequisite_id is None:
            raise ValidationError("This course has no prerequisite configured.")

        prerequisite = await CourseRepository(session).get(prerequisite_id)
        prerequisite_title = prerequisite.title if prerequisite else "o curso pré-requisito"

        sbt_id = await self._find_prerequisite_sbt(session, user, str(prerequisite_id))
        if sbt_id is None:
            raise ForbiddenError(
                f"You need the Token Alma from '{prerequisite_title}' to enrol.",
                prerequisite_course_id=str(prerequisite_id),
                prerequisite_title=prerequisite_title,
            )
        return Enrollment(
            course_id=course.id,
            user_id=user.id,
            access_type=AccessType.SBT,
            prerequisite_sbt_id=sbt_id,
        )

    async def _find_prerequisite_sbt(
        self, session: AsyncSession, user: User, prerequisite_course_id: str
    ) -> int | None:
        """The indexed SBT id, or None. Falls back to the chain on a cache miss
        so a lagging indexer never wrongly blocks an eligible member."""
        assert user.wallet_address is not None
        cached = (
            await session.execute(
                select(SoulToken.sbt_id).where(
                    SoulToken.holder_user_id == user.id,
                    SoulToken.course_id == prerequisite_course_id,
                )
            )
        ).scalar_one_or_none()
        if cached is not None:
            return int(cached)

        try:
            on_chain = await self._peacecoin.has_sbt_for_course(
                user.wallet_address, prerequisite_course_id
            )
        except Exception as exc:
            # Cache said no and the chain is unreachable: refuse rather than
            # guess, so RN-08 is never relaxed by an outage.
            logger.warning("sbt_check_unavailable", error=str(exc))
            return None
        # The registry's view only answers yes/no, so we have no id to record.
        return 0 if on_chain else None
