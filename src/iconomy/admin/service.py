"""Administrator read models and role management (RF-14, RF-15)."""

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from iconomy.accounts.models import User, UserRole
from iconomy.admin.schemas import (
    CommunityAnalysisResponse,
    CourseCirculationResponse,
    ManagedUserResponse,
    MemberCirculationResponse,
    SentimentCountsResponse,
)
from iconomy.circulation.models import CirculationEvent, Sentiment
from iconomy.circulation.repository import SLIDING_WINDOW_DAYS
from iconomy.core.db import Database
from iconomy.core.errors import ConflictError, ForbiddenError, NotFoundError
from iconomy.core.logging import get_logger
from iconomy.core.units import to_tokens
from iconomy.courses.models import Course
from iconomy.peacecoin.adapter import PeaceCoinAdapter

logger = get_logger(__name__)

# The chain RPC is the slow part; a few reads at once stay fast without hammering it.
BALANCE_READS_AT_ONCE = 8


class RoleUnchangedError(ConflictError):
    code = "role_unchanged"
    title = "The member already has this role"


class SelfRoleChangeError(ForbiddenError):
    code = "self_role_change"
    title = "Administrators cannot change their own role"


@dataclass(frozen=True)
class _Member:
    id: uuid.UUID
    name: str
    email: str
    role: UserRole | None
    joined_at: datetime
    wallet_address: str | None


class AdminService:
    def __init__(self, database: Database, peacecoin: PeaceCoinAdapter) -> None:
        self._database = database
        self._peacecoin = peacecoin

    async def list_users(self, actor: User) -> list[ManagedUserResponse]:
        _require_admin(actor)
        cutoff = datetime.now(UTC) - timedelta(days=SLIDING_WINDOW_DAYS)
        async with self._database.session() as session:
            members = [member for member in await _members(session) if member.role is not None]
            sent = await _sent_by_member(session, cutoff)
        balances = await self._balances(members)
        return [
            ManagedUserResponse(
                id=member.id,
                name=member.name,
                email=member.email,
                role=member.role,
                joined_at=member.joined_at,
                token_balance=balances[member.id],
                sent30d=sent.get(member.id, 0),
            )
            for member in members
            if member.role is not None
        ]

    async def community_analysis(self, actor: User) -> CommunityAnalysisResponse:
        _require_admin(actor)
        now = datetime.now(UTC)
        cutoff = now - timedelta(days=SLIDING_WINDOW_DAYS)
        async with self._database.session() as session:
            members = await _members(session)
            sent = await _sent_by_member(session, cutoff)
            sentiments = await _sentiment_counts(session, cutoff)
            circulated = await _circulated(session, cutoff)
            courses = await _course_circulation(session, cutoff)
        balances = await self._balances(members)
        return CommunityAnalysisResponse(
            period_start=cutoff,
            period_end=now,
            tokens_circulated=circulated,
            # The adapter has no total-supply read; member balances are the supply we can see.
            total_supply=sum(balances.values()),
            sentiment_counts=sentiments,
            members=[
                MemberCirculationResponse(
                    member_id=member.id,
                    name=member.name,
                    balance=balances[member.id],
                    sent=sent.get(member.id, 0),
                )
                for member in members
            ],
            courses=courses,
        )

    async def change_role(self, actor: User, target_id: uuid.UUID, role: UserRole) -> None:
        _require_admin(actor)
        async with self._database.session() as session:
            target = await session.get(User, target_id)
            if target is None or not target.is_active:
                raise NotFoundError("Member not found.")
            if target.role == role:
                raise RoleUnchangedError("This member already has that role.")
            # Also what keeps one administrator standing: the actor is one and cannot be the target.
            if target.id == actor.id:
                raise SelfRoleChangeError("You cannot change your own role.")
            previous = target.role
            target.role = role
        logger.info(
            "role_changed",
            actor=str(actor.id),
            target=str(target_id),
            previous=previous.value if previous else None,
            role=role.value,
        )

    async def _balances(self, members: list[_Member]) -> dict[uuid.UUID, int]:
        gate = asyncio.Semaphore(BALANCE_READS_AT_ONCE)

        async def read(member: _Member) -> int:
            if not member.wallet_address:
                return 0
            async with gate:
                return to_tokens(await self._peacecoin.get_balance(member.wallet_address))

        amounts = await asyncio.gather(*(read(member) for member in members))
        return {member.id: amount for member, amount in zip(members, amounts, strict=True)}


def _require_admin(actor: User) -> None:
    if actor.role != UserRole.ADMIN:
        raise ForbiddenError("Only administrators can use this.")


async def _members(session: AsyncSession) -> list[_Member]:
    result = await session.execute(
        select(User).where(User.is_active.is_(True)).order_by(User.created_at)
    )
    return [
        _Member(user.id, user.name, user.email, user.role, user.created_at, user.wallet_address)
        for user in result.scalars()
    ]


async def _sent_by_member(session: AsyncSession, cutoff: datetime) -> dict[uuid.UUID, int]:
    result = await session.execute(
        select(CirculationEvent.sender_user_id, func.sum(CirculationEvent.amount))
        .where(
            CirculationEvent.occurred_at >= cutoff,
            CirculationEvent.sender_user_id.is_not(None),
        )
        .group_by(CirculationEvent.sender_user_id)
    )
    return {user_id: to_tokens(total) for user_id, total in result.all() if user_id is not None}


async def _sentiment_counts(session: AsyncSession, cutoff: datetime) -> SentimentCountsResponse:
    result = await session.execute(
        select(CirculationEvent.sentiment, func.count())
        .where(CirculationEvent.occurred_at >= cutoff)
        .group_by(CirculationEvent.sentiment)
    )
    counts = {Sentiment(value): total for value, total in result.all()}
    return SentimentCountsResponse(
        positive=counts.get(Sentiment.POSITIVE, 0),
        neutral=counts.get(Sentiment.NEUTRAL, 0),
        negative=counts.get(Sentiment.NEGATIVE, 0),
    )


async def _circulated(session: AsyncSession, cutoff: datetime) -> int:
    total = (
        await session.execute(
            select(func.coalesce(func.sum(CirculationEvent.amount), 0)).where(
                CirculationEvent.occurred_at >= cutoff
            )
        )
    ).scalar_one()
    return to_tokens(total)


async def _course_circulation(
    session: AsyncSession, cutoff: datetime
) -> list[CourseCirculationResponse]:
    result = await session.execute(
        select(CirculationEvent.course_id, func.sum(CirculationEvent.amount))
        .where(
            CirculationEvent.occurred_at >= cutoff,
            CirculationEvent.course_id.is_not(None),
        )
        .group_by(CirculationEvent.course_id)
    )
    by_course: dict[uuid.UUID, int] = {}
    for course_id, total in result.all():
        try:
            by_course[uuid.UUID(str(course_id))] = to_tokens(total)
        except ValueError:
            continue  # An event tagged with something that is not a course id.
    if not by_course:
        return []
    titles = {
        row[0]: row[1]
        for row in (
            await session.execute(select(Course.id, Course.title).where(Course.id.in_(by_course)))
        ).all()
    }
    return [
        CourseCirculationResponse(
            course_id=str(course_id), title=titles[course_id], tokens_circulated=tokens
        )
        for course_id, tokens in by_course.items()
        if course_id in titles
    ]
