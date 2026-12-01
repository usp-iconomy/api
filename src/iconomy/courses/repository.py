"""Course, submission and criteria queries."""

import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from iconomy.accounts.models import User
from iconomy.courses.models import (
    CompletionCriteria,
    Course,
    CourseReviewEvent,
    CourseStatus,
    CourseSubmission,
    SubmissionStatus,
)


class CourseRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, course: Course) -> Course:
        self._session.add(course)
        await self._session.flush()
        return course

    async def get(self, course_id: uuid.UUID) -> Course | None:
        return await self._session.get(Course, course_id)

    async def list_published(self, *, limit: int = 50, offset: int = 0) -> list[tuple[Course, str]]:
        """Published courses with the instructor's name, newest first."""
        statement = (
            select(Course, User.name)
            .join(User, Course.instructor_id == User.id)
            .where(Course.status == CourseStatus.PUBLISHED)
            .order_by(Course.published_at.desc())
            .limit(limit)
            .offset(offset)
        )
        return [(course, name) for course, name in (await self._session.execute(statement)).all()]

    async def titles_for(self, course_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        """Titles by id, so a catalogue can name prerequisites without N queries."""
        if not course_ids:
            return {}
        rows = await self._session.execute(
            select(Course.id, Course.title).where(Course.id.in_(course_ids))
        )
        return {course_id: title for course_id, title in rows.all()}

    async def list_for_instructor(
        self, instructor_id: uuid.UUID, *, limit: int = 50
    ) -> list[Course]:
        """Every course this instructor owns, whatever its status, newest first."""
        statement = (
            select(Course)
            .where(Course.instructor_id == instructor_id)
            .order_by(Course.created_at.desc())
            .limit(limit)
        )
        return list((await self._session.execute(statement)).scalars().all())

    async def last_review_note(self, course_id: uuid.UUID) -> str | None:
        """The most recent reviewer comment, which is what a returned course needs to show."""
        statement = (
            select(CourseReviewEvent.note)
            .join(CourseSubmission, CourseReviewEvent.submission_id == CourseSubmission.id)
            .where(CourseSubmission.course_id == course_id, CourseReviewEvent.note.isnot(None))
            .order_by(CourseReviewEvent.created_at.desc())
            .limit(1)
        )
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def instructor_name(self, course: Course) -> str:
        name = (
            await self._session.execute(select(User.name).where(User.id == course.instructor_id))
        ).scalar_one_or_none()
        return name or "Desconhecido"

    # ── Submissions ──

    async def add_submission(self, submission: CourseSubmission) -> CourseSubmission:
        self._session.add(submission)
        await self._session.flush()
        return submission

    async def open_submission_for(self, course_id: uuid.UUID) -> CourseSubmission | None:
        """The round still awaiting a decision, if any."""
        statement = select(CourseSubmission).where(
            CourseSubmission.course_id == course_id,
            CourseSubmission.status == SubmissionStatus.PENDING_REVIEW,
        )
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def latest_submission_for(self, course_id: uuid.UUID) -> CourseSubmission | None:
        statement = (
            select(CourseSubmission)
            .where(CourseSubmission.course_id == course_id)
            .order_by(CourseSubmission.created_at.desc())
            .limit(1)
        )
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def list_submissions(
        self,
        *,
        status: SubmissionStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[tuple[CourseSubmission, Course, str]]:
        """Review queue: submission, its course, and the submitter's name."""
        statement = (
            select(CourseSubmission, Course, User.name)
            .join(Course, CourseSubmission.course_id == Course.id)
            .join(User, CourseSubmission.submitted_by == User.id)
            .order_by(CourseSubmission.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        if status is not None:
            statement = statement.where(CourseSubmission.status == status)
        rows = (await self._session.execute(statement)).all()
        return [(sub, course, name) for sub, course, name in rows]

    # ── Review history ──

    async def add_review_event(self, event: CourseReviewEvent) -> CourseReviewEvent:
        self._session.add(event)
        await self._session.flush()
        return event

    async def review_events_for(
        self, submission_id: uuid.UUID
    ) -> list[tuple[CourseReviewEvent, str]]:
        """Oldest first, with the reviewer's name, as the UI renders it."""
        statement = (
            select(CourseReviewEvent, User.name)
            .join(User, CourseReviewEvent.actor_id == User.id)
            .where(CourseReviewEvent.submission_id == submission_id)
            .order_by(CourseReviewEvent.created_at)
        )
        rows = (await self._session.execute(statement)).all()
        return [(event, name) for event, name in rows]

    # ── Completion criteria ──

    async def save_criteria(self, criteria: CompletionCriteria) -> CompletionCriteria:
        self._session.add(criteria)
        await self._session.flush()
        return criteria

    async def criteria_for(self, course_id: uuid.UUID) -> CompletionCriteria | None:
        statement = select(CompletionCriteria).where(CompletionCriteria.course_id == course_id)
        return (await self._session.execute(statement)).scalar_one_or_none()
