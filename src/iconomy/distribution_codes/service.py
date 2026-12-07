"""Scholarship codes (RF-09): admins issue them, members redeem them."""

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from iconomy.accounts.models import User, UserRole
from iconomy.core.db import Database
from iconomy.core.errors import ConflictError, ForbiddenError, ValidationError
from iconomy.core.logging import get_logger
from iconomy.core.units import to_tokens
from iconomy.courses.models import AccessType, Course, CourseStatus
from iconomy.distribution_codes.issuance import queue_code
from iconomy.distribution_codes.models import DistributionCode, DistributionCodeStatus
from iconomy.distribution_codes.repository import DistributionCodeRepository
from iconomy.distribution_codes.schemas import (
    CreateDistributionCodeRequest,
    DistributionCodeResponse,
    RedeemCodeResponse,
)
from iconomy.enrollments.models import Enrollment
from iconomy.enrollments.repository import EnrollmentRepository
from iconomy.indexer.models import OnchainIntent, OnchainIntentKind, OnchainIntentStatus

logger = get_logger(__name__)

UNNAMED = "Código de distribuição"


class DistributionCodeService:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def list_codes(self, actor: User) -> list[DistributionCodeResponse]:
        _require_admin(actor)
        async with self._database.session() as session:
            rows = await DistributionCodeRepository(session).list_newest_first()
            titles = await _course_titles(session, [row.course_id for row in rows])
            return [_to_response(row, titles) for row in rows]

    async def create_code(
        self, actor: User, request: CreateDistributionCodeRequest
    ) -> DistributionCodeResponse:
        _require_admin(actor)
        if request.valid_from.tzinfo is None or request.valid_until.tzinfo is None:
            raise ValidationError("Dates must include a time zone.")
        if request.valid_until < request.valid_from:
            raise ValidationError("The end cannot be before the start.")
        if request.valid_until < datetime.now(UTC):
            raise ValidationError("The end date has already passed.")

        async with self._database.session() as session:
            course_id: str | None = None
            titles: dict[str, str] = {}
            if request.course_id is not None:
                course = await session.get(Course, request.course_id)
                if course is None or course.status != CourseStatus.PUBLISHED:
                    raise ValidationError("The linked course is not published.")
                if AccessType.DISTRIBUTION_CODE.value not in course.access_types:
                    raise ValidationError("The linked course does not accept scholarship codes.")
                course_id = str(course.id)
                titles[course_id] = course.title

            code = await queue_code(
                session,
                creator_id=actor.id,
                course_id=course_id,
                name=request.name,
                tokens=request.tokens_per_redemption,
                max_redeems=request.max_redemptions,
                valid_from=request.valid_from,
                valid_until=request.valid_until,
            )
            await session.flush()
            await session.refresh(code)
            logger.info("distribution_code_created", actor=str(actor.id), course_id=course_id)
            return _to_response(code, titles)

    async def redeem(self, user: User, plain_code: str) -> RedeemCodeResponse:
        if user.wallet_address is None:
            raise ConflictError("Your wallet is still being provisioned.")

        async with self._database.session() as session:
            codes = DistributionCodeRepository(session)
            code = await codes.get_by_plain_code(plain_code)
            if code is None:
                raise ValidationError("Invalid distribution code.")
            reason = codes.rejection_reason(code)
            if reason is not None:
                raise ValidationError(reason)
            if code.onchain_code_id is None:
                raise ValidationError("This code is not active yet. Try again in a few minutes.")
            if await _already_redeemed(session, user.id, code.onchain_code_id):
                raise ValidationError("You have already redeemed this code.")

            course = await _linked_course(session, code)
            enrolled = False
            if course is not None:
                enrollments = EnrollmentRepository(session)
                if await enrollments.get(user.id, course.id) is None:
                    await enrollments.add(
                        Enrollment(
                            course_id=course.id,
                            user_id=user.id,
                            access_type=AccessType.DISTRIBUTION_CODE,
                            distribution_code_id=code.onchain_code_id,
                        )
                    )
                    enrolled = True

            intent_id = uuid.uuid4()
            payload = {
                "code_id": code.onchain_code_id,
                "plain_code": code.plain_code,
                "redeemer": user.wallet_address,
                "user_id": str(user.id),
            }
            if enrolled and course is not None:
                # Lets a reverted redemption drop the enrolment it created.
                payload["course_id"] = str(course.id)
            session.add(
                OnchainIntent(
                    id=intent_id,
                    kind=OnchainIntentKind.REDEEM_DISTRIBUTION_CODE,
                    idempotency_key=str(intent_id),
                    status=OnchainIntentStatus.PENDING,
                    payload=payload,
                )
            )
            logger.info("distribution_code_redeem_queued", user_id=str(user.id))
            return RedeemCodeResponse(
                tokens=to_tokens(code.tokens_per_redeem),
                course_id=str(course.id) if course else None,
                course_title=course.title if course else None,
                enrolled=enrolled,
                intent_id=str(intent_id),
            )


def _require_admin(actor: User) -> None:
    if actor.role != UserRole.ADMIN:
        raise ForbiddenError("Only administrators can use this.")


def _to_response(row: DistributionCode, titles: dict[str, str]) -> DistributionCodeResponse:
    return DistributionCodeResponse(
        code=row.plain_code,
        name=row.name or titles.get(row.course_id or "", UNNAMED),
        tokens_per_redemption=to_tokens(row.tokens_per_redeem),
        max_redemptions=row.max_redeems,
        redemptions_used=row.redemptions_used,
        valid_from=row.valid_from,
        valid_until=row.valid_until,
        course_id=row.course_id,
        confirmed=row.status != DistributionCodeStatus.PENDING,
    )


async def _course_titles(session: AsyncSession, course_ids: list[str | None]) -> dict[str, str]:
    ids: list[uuid.UUID] = []
    for raw in course_ids:
        try:
            if raw:
                ids.append(uuid.UUID(raw))
        except ValueError:
            continue  # On-chain course ids are free-form strings.
    if not ids:
        return {}
    result = await session.execute(select(Course.id, Course.title).where(Course.id.in_(ids)))
    return {str(course_id): title for course_id, title in result.all()}


async def _linked_course(session: AsyncSession, code: DistributionCode) -> Course | None:
    if not code.course_id:
        return None
    try:
        course = await session.get(Course, uuid.UUID(code.course_id))
    except ValueError:
        return None
    if course is None or course.status != CourseStatus.PUBLISHED:
        return None
    return course


async def _already_redeemed(
    session: AsyncSession, user_id: uuid.UUID, onchain_code_id: int
) -> bool:
    """The contract keeps `hasRedeemed[codeId][msg.sender]`; a repeat would
    revert minutes later, so refuse it now. A failed intent does not count."""
    statement = select(OnchainIntent.id).where(
        OnchainIntent.kind == OnchainIntentKind.REDEEM_DISTRIBUTION_CODE,
        OnchainIntent.status != OnchainIntentStatus.FAILED,
        OnchainIntent.payload["user_id"].astext == str(user_id),
        OnchainIntent.payload["code_id"].astext == str(onchain_code_id),
    )
    return (await session.execute(statement)).first() is not None
