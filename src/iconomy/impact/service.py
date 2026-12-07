"""Platform-wide impact numbers behind the member dashboard (RF-11, RF-15)."""

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select

from iconomy.achievements.models import SoulToken
from iconomy.circulation.models import CirculationEvent
from iconomy.circulation.repository import SLIDING_WINDOW_DAYS
from iconomy.core.db import Database
from iconomy.core.units import to_tokens
from iconomy.courses.models import Course, CourseStatus
from iconomy.impact.schemas import (
    ActivityResponse,
    ImpactResponse,
    TotalCountResponse,
    WindowedCountResponse,
)

ACTIVITY_ROWS = 10


@dataclass
class _Day:
    last: datetime
    people: set[str] = field(default_factory=set)
    count: int = 0


class ImpactService:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def overview(self) -> ImpactResponse:
        cutoff = datetime.now(UTC) - timedelta(days=SLIDING_WINDOW_DAYS)
        before = cutoff - timedelta(days=SLIDING_WINDOW_DAYS)
        async with self._database.session() as session:
            events = (
                await session.execute(
                    select(
                        CirculationEvent.occurred_at,
                        CirculationEvent.sender_user_id,
                        CirculationEvent.recipient_user_id,
                        CirculationEvent.amount,
                    ).where(CirculationEvent.occurred_at >= before)
                )
            ).all()
            souls = (
                await session.execute(
                    select(SoulToken.issued_at, SoulToken.holder_address).where(
                        SoulToken.issued_at >= cutoff
                    )
                )
            ).all()
            souls_total = (await session.execute(select(func.count(SoulToken.id)))).scalar_one()
            published = Course.status == CourseStatus.PUBLISHED
            courses_total = (
                await session.execute(select(func.count(Course.id)).where(published))
            ).scalar_one()
            courses_recent = (
                await session.execute(
                    select(func.count(Course.id)).where(published, Course.published_at >= cutoff)
                )
            ).scalar_one()

        # shortcut: aggregated in Python, fine for tens of thousands of events per 60 days;
        # move to SQL group-by when the feed outgrows that.
        people: dict[bool, set[uuid.UUID]] = {True: set(), False: set()}
        wei: dict[bool, int] = {True: 0, False: 0}
        circulation_days: dict[date, _Day] = {}
        for occurred_at, sender, recipient, amount in events:
            recent = occurred_at >= cutoff
            members = {member for member in (sender, recipient) if member is not None}
            people[recent] |= members
            wei[recent] += int(amount)
            if recent:
                day = circulation_days.setdefault(_utc_day(occurred_at), _Day(occurred_at))
                day.last = max(day.last, occurred_at)
                day.people |= {str(member) for member in members}
                day.count += 1

        soul_days: dict[date, _Day] = {}
        for issued_at, holder in souls:
            day = soul_days.setdefault(_utc_day(issued_at), _Day(issued_at))
            day.last = max(day.last, issued_at)
            day.people.add(holder)
            day.count += 1

        activity = [
            _activity("circulation", day, row, "Circulação de tokens", _recognitions)
            for day, row in circulation_days.items()
        ] + [
            _activity("soul", day, row, "Tokens Alma emitidos", _achievements)
            for day, row in soul_days.items()
        ]
        activity.sort(key=lambda row: row.occurred_at, reverse=True)

        return ImpactResponse(
            period_days=SLIDING_WINDOW_DAYS,
            participants=WindowedCountResponse(
                current=len(people[True]), previous=len(people[False])
            ),
            tokens_circulated=WindowedCountResponse(
                current=to_tokens(wei[True]), previous=to_tokens(wei[False])
            ),
            soul_tokens=TotalCountResponse(total=souls_total, recent=len(souls)),
            courses=TotalCountResponse(total=courses_total, recent=courses_recent),
            activity=activity[:ACTIVITY_ROWS],
        )


def _utc_day(moment: datetime) -> date:
    return moment.astimezone(UTC).date()


def _activity(
    kind: str, day: date, row: _Day, event: str, describe: Callable[[int], str]
) -> ActivityResponse:
    return ActivityResponse(
        id=f"{kind}-{day.isoformat()}",
        occurred_at=row.last,
        event=event,
        participants=len(row.people),
        impact=describe(row.count),
    )


def _recognitions(count: int) -> str:
    return (
        f"{count} reconhecimento entre membros"
        if count == 1
        else f"{count} reconhecimentos entre membros"
    )


def _achievements(count: int) -> str:
    return f"{count} conquista registrada" if count == 1 else f"{count} conquistas registradas"
