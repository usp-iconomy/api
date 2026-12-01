"""Enrolment queries. Lives here rather than in `courses` because both the
catalogue and the enrolment flows read it."""

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from iconomy.enrollments.models import Enrollment, EnrollmentStatus

# Statuses that still occupy a seat. A dropped enrolment frees it; a completed
# one keeps it, since the member did take the course.
OCCUPYING_STATUSES = (
    EnrollmentStatus.ACTIVE,
    EnrollmentStatus.COMPLETING,
    EnrollmentStatus.COMPLETED,
)


class EnrollmentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, user_id: uuid.UUID, course_id: uuid.UUID) -> Enrollment | None:
        statement = select(Enrollment).where(
            Enrollment.user_id == user_id, Enrollment.course_id == course_id
        )
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def add(self, enrollment: Enrollment) -> Enrollment:
        self._session.add(enrollment)
        await self._session.flush()
        return enrollment

    async def course_ids_for(self, user_id: uuid.UUID) -> list[uuid.UUID]:
        statement = select(Enrollment.course_id).where(
            Enrollment.user_id == user_id,
            Enrollment.status.in_(OCCUPYING_STATUSES),
        )
        return list((await self._session.execute(statement)).scalars())

    async def count_participants_by_course(
        self, course_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, int]:
        """One grouped query for the whole catalogue, instead of N counts."""
        if not course_ids:
            return {}
        statement = (
            select(Enrollment.course_id, func.count())
            .where(
                Enrollment.course_id.in_(course_ids),
                Enrollment.status.in_(OCCUPYING_STATUSES),
            )
            .group_by(Enrollment.course_id)
        )
        rows = (await self._session.execute(statement)).all()
        return {course_id: count for course_id, count in rows}
