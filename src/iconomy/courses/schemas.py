"""Course payloads. Field names mirror `Course`, `CourseSubmission` and
`CourseReviewEvent` in front/src/types/domain.ts; `to_camel` does the casing.
"""

import uuid
from datetime import datetime

from pydantic import Field, field_validator

from iconomy.core.schemas import Schema
from iconomy.courses.lessons import parse_youtube_id
from iconomy.courses.models import AccessType, CourseStatus, ReviewDecision, SubmissionStatus

MIN_TITLE_LENGTH = 3
MIN_REVIEW_NOTE_LENGTH = 10
MAX_TITLE_LENGTH = 200
MAX_LESSONS = 50

# Which decisions must justify themselves. Approving needs no note; sending a
# course back or rejecting it does, because the teacher has to act on it.
DECISIONS_REQUIRING_NOTE = frozenset({ReviewDecision.REQUEST_CHANGES, ReviewDecision.REJECT})


class LessonRequest(Schema):
    """`youtubeUrl` takes a YouTube link or a bare video id; only the id is kept.
    `id` names a lesson the course already has, so it keeps its identity."""

    id: str | None = None
    title: str = Field(max_length=MAX_TITLE_LENGTH)
    youtube_url: str

    @field_validator("title")
    @classmethod
    def _title_long_enough(cls, value: str) -> str:
        if len(value) < MIN_TITLE_LENGTH:
            raise ValueError(f"must have at least {MIN_TITLE_LENGTH} characters")
        return value

    @field_validator("youtube_url")
    @classmethod
    def _to_video_id(cls, value: str) -> str:
        video_id = parse_youtube_id(value)
        if video_id is None:
            raise ValueError("must be a YouTube link or an 11-character video id")
        return video_id

    @property
    def youtube_id(self) -> str:
        return self.youtube_url


class ReplaceLessonsRequest(Schema):
    lessons: list[LessonRequest] = Field(max_length=MAX_LESSONS)

    @field_validator("lessons")
    @classmethod
    def _distinct_ids(cls, value: list[LessonRequest]) -> list[LessonRequest]:
        ids = [lesson.id for lesson in value if lesson.id is not None]
        if len(set(ids)) != len(ids):
            raise ValueError("lesson ids must not repeat")
        return value


class CreateCourseRequest(Schema):
    title: str
    description: str
    workload_hours: int = Field(gt=0)
    access_types: list[AccessType] = Field(min_length=1)

    # Conditional on access_types; the service checks the pairing.
    min_circulation: int | None = Field(default=None, gt=0)
    prerequisite_course_id: uuid.UUID | None = None

    issues_sbt: bool = False
    in_person: bool = False

    # Completion criteria, inline so creating a course is one request.
    min_attendance_pct: int | None = Field(default=None, ge=0, le=100)
    required_activities: int | None = Field(default=None, ge=0)
    min_token_sends: int | None = Field(default=None, ge=0)

    lessons: list[LessonRequest] = Field(default_factory=list, max_length=MAX_LESSONS)

    @field_validator("title", "description")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if len(stripped) < MIN_TITLE_LENGTH:
            raise ValueError(f"must have at least {MIN_TITLE_LENGTH} characters")
        return stripped

    @field_validator("access_types")
    @classmethod
    def _no_duplicates(cls, value: list[AccessType]) -> list[AccessType]:
        if len(set(value)) != len(value):
            raise ValueError("access types must not repeat")
        return value


class LessonResponse(Schema):
    """Matches `Lesson` in domain.ts."""

    id: str
    title: str
    youtube_id: str


class CourseResponse(Schema):
    """Matches `Course` in domain.ts, plus `minCirculation` so the catalogue
    can tell the member how far they are from the Tipo 2 threshold."""

    id: uuid.UUID
    title: str
    instructor: str
    description: str
    access_types: list[AccessType]
    participants: int
    workload_hours: int
    issues_sbt: bool
    in_person: bool
    min_circulation: int | None = None

    # Tipo 4 (RN-08): the catalogue names the Token Alma a member still needs,
    # so the gate is visible before they try to enrol.
    prerequisite_course_id: uuid.UUID | None = None
    prerequisite_title: str | None = None

    # Empty for members who are not enrolled, so a gated course does not leak.
    lessons: list[LessonResponse] = Field(default_factory=list)


class CourseCatalogResponse(Schema):
    """Matches `CourseCatalogData` in front/src/data/contracts.ts."""

    courses: list[CourseResponse]
    enrolled_course_ids: list[uuid.UUID]


class MyCourseResponse(Schema):
    """A course from its author's side, where `draft` is a real state and the
    reviewer's last comment is what tells them what to fix."""

    course: CourseResponse
    status: CourseStatus
    last_note: str | None = None


class ReviewRequest(Schema):
    kind: ReviewDecision
    note: str | None = None

    @field_validator("note")
    @classmethod
    def _strip(cls, value: str | None) -> str | None:
        return value.strip() if value else None


class CourseReviewEventResponse(Schema):
    """Matches `CourseReviewEvent` in domain.ts, which speaks in resulting
    statuses rather than in the action that produced them."""

    status: SubmissionStatus
    at: datetime
    actor_name: str
    note: str | None = None


class CourseSubmissionResponse(Schema):
    """Matches `CourseSubmission` in domain.ts, plus `id` for the review
    actions to address."""

    id: uuid.UUID
    course: CourseResponse
    submitted_by: str
    status: SubmissionStatus
    history: list[CourseReviewEventResponse]
