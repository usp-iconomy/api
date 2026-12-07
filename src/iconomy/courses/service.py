"""Course creation, the review flow, and the catalogue (RF-03, RF-05)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from iconomy.accounts.models import User, UserRole
from iconomy.config import Settings
from iconomy.core.db import Database
from iconomy.core.errors import ConflictError, ForbiddenError, NotFoundError, ValidationError
from iconomy.core.logging import get_logger
from iconomy.courses.lessons import UnknownLessonError, merge_lessons
from iconomy.courses.models import (
    AccessType,
    CompletionCriteria,
    Course,
    CourseReviewEvent,
    CourseStatus,
    CourseSubmission,
    ReviewDecision,
    SubmissionStatus,
)
from iconomy.courses.repository import CourseRepository
from iconomy.courses.schemas import (
    DECISIONS_REQUIRING_NOTE,
    MIN_REVIEW_NOTE_LENGTH,
    CourseCatalogResponse,
    CourseResponse,
    CourseReviewEventResponse,
    CourseSubmissionResponse,
    CreateCourseRequest,
    LessonRequest,
    LessonResponse,
    MyCourseResponse,
    ReplaceLessonsRequest,
    ReviewRequest,
)
from iconomy.distribution_codes.codes import generate_plain_code, hash_code
from iconomy.distribution_codes.models import DistributionCode
from iconomy.enrollments.repository import EnrollmentRepository
from iconomy.indexer.models import OnchainIntent, OnchainIntentKind, OnchainIntentStatus

logger = get_logger(__name__)

# Who may author a course.
AUTHOR_ROLES = frozenset({UserRole.TEACHER, UserRole.ADMIN})

# Statuses a course can be submitted from.
SUBMITTABLE_STATUSES = frozenset({CourseStatus.DRAFT, CourseStatus.CHANGES_REQUESTED})

# Decision → where the course and its submission land.
_OUTCOMES: dict[ReviewDecision, tuple[CourseStatus, SubmissionStatus]] = {
    ReviewDecision.APPROVE: (CourseStatus.PUBLISHED, SubmissionStatus.PUBLISHED),
    ReviewDecision.REQUEST_CHANGES: (
        CourseStatus.CHANGES_REQUESTED,
        SubmissionStatus.CHANGES_REQUESTED,
    ),
    ReviewDecision.REJECT: (CourseStatus.REJECTED, SubmissionStatus.REJECTED),
}


class CourseService:
    def __init__(self, database: Database, settings: Settings) -> None:
        self._database = database
        self._settings = settings

    # ── Creation (RF-03) ──

    async def create_course(self, author: User, request: CreateCourseRequest) -> CourseResponse:
        if author.role not in AUTHOR_ROLES:
            raise ForbiddenError("Only teachers and administrators can create courses.")

        async with self._database.session() as session:
            courses = CourseRepository(session)
            await self._validate_access_fields(courses, request)

            course = await courses.add(
                Course(
                    title=request.title,
                    description=request.description,
                    instructor_id=author.id,
                    workload_hours=request.workload_hours,
                    access_types=[t.value for t in request.access_types],
                    min_circulation=request.min_circulation,
                    prerequisite_course_id=request.prerequisite_course_id,
                    issues_sbt=request.issues_sbt,
                    in_person=request.in_person,
                    lessons=_merge(course_lessons=[], incoming=request.lessons),
                    status=CourseStatus.DRAFT,
                )
            )
            if request.issues_sbt:
                await courses.save_criteria(
                    CompletionCriteria(
                        course_id=course.id,
                        min_attendance_pct=request.min_attendance_pct,
                        required_activities=request.required_activities,
                        min_token_sends=request.min_token_sends,
                    )
                )
            logger.info("course_created", course_id=str(course.id), author=str(author.id))
            # Fresh course: nobody is enrolled yet.
            return _to_course_response(course, author.name, participants=0, show_lessons=True)

    # ── Lessons ──

    async def replace_lessons(
        self, editor: User, course_id: uuid.UUID, request: ReplaceLessonsRequest
    ) -> MyCourseResponse:
        """Lessons are content, not access or economic rules, so editing them
        never sends the course back to review: a published course stays
        published, and a pending one is reviewed with the latest list."""
        async with self._database.session() as session:
            courses = CourseRepository(session)
            course = await courses.get(course_id)
            if course is None:
                raise NotFoundError("Course not found.")
            if course.instructor_id != editor.id and editor.role != UserRole.ADMIN:
                raise ForbiddenError("Only the course's instructor can edit its lessons.")

            course.lessons = _merge(course_lessons=course.lessons, incoming=request.lessons)
            logger.info(
                "course_lessons_replaced",
                course_id=str(course.id),
                editor=str(editor.id),
                lessons=len(course.lessons),
                status=course.status.value,
            )

            participants = await EnrollmentRepository(session).count_participants_by_course(
                [course.id]
            )
            prerequisite_titles = await courses.titles_for(
                [course.prerequisite_course_id] if course.prerequisite_course_id else []
            )
            return MyCourseResponse(
                course=_to_course_response(
                    course,
                    await courses.instructor_name(course),
                    participants.get(course.id, 0),
                    prerequisite_titles.get(course.prerequisite_course_id)
                    if course.prerequisite_course_id
                    else None,
                    show_lessons=True,
                ),
                status=CourseStatus(course.status),
                last_note=await courses.last_review_note(course.id),
            )

    async def _validate_access_fields(
        self, courses: CourseRepository, request: CreateCourseRequest
    ) -> None:
        """Each access type brings its own required field (RF-03)."""
        if AccessType.CIRCULATION in request.access_types and request.min_circulation is None:
            raise ValidationError("A minimum circulation is required for circulation-based access.")
        if AccessType.SBT not in request.access_types:
            return

        if request.prerequisite_course_id is None:
            raise ValidationError("A prerequisite course is required for Token Alma access.")
        prerequisite = await courses.get(request.prerequisite_course_id)
        if prerequisite is None:
            raise ValidationError("The prerequisite course does not exist.")
        if not prerequisite.issues_sbt:
            # Otherwise the gate could never open — RN-08 would be unsatisfiable.
            raise ValidationError("The prerequisite course must issue a Token Alma.")

    # ── Submission and review ──

    async def submit_for_review(
        self, submitter: User, course_id: uuid.UUID
    ) -> CourseSubmissionResponse:
        async with self._database.session() as session:
            courses = CourseRepository(session)
            course = await courses.get(course_id)
            if course is None:
                raise NotFoundError("Course not found.")
            is_owner = course.instructor_id == submitter.id
            if not is_owner and submitter.role != UserRole.ADMIN:
                raise ForbiddenError("Only the course's instructor can submit it for review.")
            if course.status not in SUBMITTABLE_STATUSES:
                raise ConflictError(
                    "This course cannot be submitted in its current state.",
                    status=course.status.value,
                )

            submission = await courses.add_submission(
                CourseSubmission(
                    course_id=course.id,
                    submitted_by=submitter.id,
                    status=SubmissionStatus.PENDING_REVIEW,
                )
            )
            course.status = CourseStatus.PENDING_REVIEW
            logger.info("course_submitted", course_id=str(course.id))
            return await self._to_submission_response(
                session, courses, submission, course, submitter.name
            )

    async def review_course(
        self, reviewer: User, course_id: uuid.UUID, request: ReviewRequest
    ) -> CourseSubmissionResponse:
        if reviewer.role != UserRole.ADMIN:
            raise ForbiddenError("Only administrators can review courses.")
        if request.kind in DECISIONS_REQUIRING_NOTE and (
            request.note is None or len(request.note) < MIN_REVIEW_NOTE_LENGTH
        ):
            raise ValidationError(
                f"A note of at least {MIN_REVIEW_NOTE_LENGTH} characters is required "
                "when requesting changes or rejecting."
            )

        async with self._database.session() as session:
            courses = CourseRepository(session)
            course = await courses.get(course_id)
            if course is None:
                raise NotFoundError("Course not found.")
            submission = await courses.open_submission_for(course_id)
            if submission is None:
                raise NotFoundError("This course has no submission awaiting review.")

            course_status, submission_status = _OUTCOMES[request.kind]
            course.status = course_status
            submission.status = submission_status

            if request.kind == ReviewDecision.APPROVE:
                course.published_at = datetime.now(UTC)
                if AccessType.DISTRIBUTION_CODE.value in course.access_types:
                    await self._queue_distribution_code(session, course, reviewer)

            await courses.add_review_event(
                CourseReviewEvent(
                    submission_id=submission.id,
                    actor_id=reviewer.id,
                    decision=request.kind,
                    note=request.note,
                )
            )
            logger.info(
                "course_reviewed",
                course_id=str(course.id),
                decision=request.kind.value,
                status=course_status.value,
            )
            submitter_name = await _user_name(session, submission.submitted_by)
            return await self._to_submission_response(
                session, courses, submission, course, submitter_name
            )

    async def _queue_distribution_code(
        self, session: AsyncSession, course: Course, creator: User
    ) -> None:
        """Publishing a Tipo 3 course mints its scholarship code on-chain.

        The code is generated here so the plain text exists somewhere — the
        contract only ever stores its keccak hash. It stays `pending` and
        unredeemable until the indexer sees `DistributionCodeCreated`.
        """
        plain_code = generate_plain_code()
        valid_from = datetime.now(UTC)
        valid_until = valid_from + timedelta(days=self._settings.distribution_code_validity_days)
        tokens_wei = self._settings.distribution_code_tokens * 10**18

        intent_id = uuid.uuid4()
        session.add(
            OnchainIntent(
                id=intent_id,
                kind=OnchainIntentKind.CREATE_DISTRIBUTION_CODE,
                idempotency_key=str(intent_id),
                status=OnchainIntentStatus.PENDING,
                payload={
                    "code_hash": hash_code(plain_code),
                    "tokens_per_redeem": str(tokens_wei),
                    "max_redeems": self._settings.distribution_code_max_redeems,
                    "valid_from": int(valid_from.timestamp()),
                    "valid_until": int(valid_until.timestamp()),
                    "course_id": str(course.id),
                },
            )
        )
        # The code row carries an FK to the intent, so the intent has to exist
        # before it is inserted.
        await session.flush()
        session.add(
            DistributionCode(
                code_hash=hash_code(plain_code),
                plain_code=plain_code,
                course_id=str(course.id),
                tokens_per_redeem=tokens_wei,
                max_redeems=self._settings.distribution_code_max_redeems,
                valid_from=valid_from,
                valid_until=valid_until,
                created_by=creator.id,
                intent_id=intent_id,
            )
        )
        logger.info("distribution_code_queued", course_id=str(course.id), intent_id=str(intent_id))

    # ── Reads ──

    async def list_catalog(self, user: User) -> CourseCatalogResponse:
        async with self._database.session() as session:
            courses = CourseRepository(session)
            rows = await courses.list_published()
            enrollments = EnrollmentRepository(session)
            course_ids = [course.id for course, _ in rows]
            participants = await enrollments.count_participants_by_course(course_ids)
            enrolled = await enrollments.course_ids_for(user.id)
            enrolled_set = set(enrolled)
            prerequisite_titles = await courses.titles_for(
                [c.prerequisite_course_id for c, _ in rows if c.prerequisite_course_id is not None]
            )
            return CourseCatalogResponse(
                courses=[
                    _to_course_response(
                        course,
                        name,
                        participants.get(course.id, 0),
                        prerequisite_titles.get(course.prerequisite_course_id)
                        if course.prerequisite_course_id
                        else None,
                        show_lessons=course.id in enrolled_set,
                    )
                    for course, name in rows
                ],
                enrolled_course_ids=enrolled,
            )

    async def list_mine(self, author: User) -> list[MyCourseResponse]:
        """The author's own courses, drafts included, so they can send them for review."""
        if author.role not in (UserRole.TEACHER, UserRole.ADMIN):
            raise ForbiddenError("Only teachers and administrators own courses.")
        async with self._database.session() as session:
            courses = CourseRepository(session)
            rows = await courses.list_for_instructor(author.id)
            participants = await EnrollmentRepository(session).count_participants_by_course(
                [course.id for course in rows]
            )
            prerequisite_titles = await courses.titles_for(
                [c.prerequisite_course_id for c in rows if c.prerequisite_course_id is not None]
            )
            return [
                MyCourseResponse(
                    course=_to_course_response(
                        course,
                        author.name,
                        participants.get(course.id, 0),
                        prerequisite_titles.get(course.prerequisite_course_id)
                        if course.prerequisite_course_id
                        else None,
                        show_lessons=True,
                    ),
                    status=CourseStatus(course.status),
                    last_note=await courses.last_review_note(course.id),
                )
                for course in rows
            ]

    async def list_submissions(
        self, reviewer: User, *, status: SubmissionStatus | None = None
    ) -> list[CourseSubmissionResponse]:
        if reviewer.role != UserRole.ADMIN:
            raise ForbiddenError("Only administrators can see the review queue.")
        async with self._database.session() as session:
            courses = CourseRepository(session)
            rows = await courses.list_submissions(status=status)
            return [
                await self._to_submission_response(session, courses, sub, course, name)
                for sub, course, name in rows
            ]

    async def _to_submission_response(
        self,
        session: AsyncSession,
        courses: CourseRepository,
        submission: CourseSubmission,
        course: Course,
        submitter_name: str,
    ) -> CourseSubmissionResponse:
        instructor = await courses.instructor_name(course)
        participants = await EnrollmentRepository(session).count_participants_by_course([course.id])
        events = await courses.review_events_for(submission.id)
        # The submission itself opens the history, as the UI expects.
        history = [
            CourseReviewEventResponse(
                status=SubmissionStatus.PENDING_REVIEW,
                at=submission.created_at,
                actor_name=submitter_name,
            )
        ]
        history.extend(
            CourseReviewEventResponse(
                status=_OUTCOMES[event.decision][1],
                at=event.created_at,
                actor_name=actor_name,
                note=event.note,
            )
            for event, actor_name in events
        )
        return CourseSubmissionResponse(
            id=submission.id,
            course=_to_course_response(
                course, instructor, participants.get(course.id, 0), show_lessons=True
            ),
            submitted_by=submitter_name,
            status=submission.status,
            history=history,
        )


def _merge(
    *, course_lessons: list[dict[str, str]], incoming: list[LessonRequest]
) -> list[dict[str, str]]:
    try:
        return merge_lessons(course_lessons, incoming)
    except UnknownLessonError as exc:
        raise ValidationError(
            "A lesson id does not belong to this course.", lesson_id=exc.lesson_id
        ) from exc


async def _user_name(session: AsyncSession, user_id: uuid.UUID) -> str:
    user = await session.get(User, user_id)
    return user.name if user else "Desconhecido"


def _to_course_response(
    course: Course,
    instructor: str,
    participants: int,
    prerequisite_title: str | None = None,
    *,
    show_lessons: bool = False,
) -> CourseResponse:
    return CourseResponse(
        id=course.id,
        title=course.title,
        instructor=instructor,
        description=course.description,
        access_types=[AccessType(t) for t in course.access_types],
        participants=participants,
        workload_hours=course.workload_hours,
        issues_sbt=course.issues_sbt,
        in_person=course.in_person,
        min_circulation=course.min_circulation,
        prerequisite_course_id=course.prerequisite_course_id,
        prerequisite_title=prerequisite_title,
        lessons=[LessonResponse(**lesson) for lesson in course.lessons] if show_lessons else [],
    )
