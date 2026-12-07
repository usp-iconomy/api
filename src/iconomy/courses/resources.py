import uuid

import falcon
import falcon.asgi

from iconomy.accounts.service import AccountService
from iconomy.core.errors import ValidationError
from iconomy.core.middleware.authentication import require_identity
from iconomy.core.schemas import read_body
from iconomy.courses.models import SubmissionStatus
from iconomy.courses.schemas import CreateCourseRequest, ReplaceLessonsRequest, ReviewRequest
from iconomy.courses.service import CourseService


def _course_uuid(raw: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw)
    except ValueError as exc:
        raise ValidationError("course_id must be a UUID.") from exc


class CoursesResource:
    """GET /courses — catalogue · POST /courses — create (teacher/admin)."""

    def __init__(self, service: CourseService, accounts: AccountService) -> None:
        self._service = service
        self._accounts = accounts

    async def on_get(self, req: falcon.asgi.Request, resp: falcon.asgi.Response) -> None:
        identity = require_identity(req)
        user = await self._accounts.resolve(identity)
        resp.media = (await self._service.list_catalog(user)).to_media()

    async def on_post(self, req: falcon.asgi.Request, resp: falcon.asgi.Response) -> None:
        identity = require_identity(req)
        user = await self._accounts.resolve(identity)
        body = await read_body(req, CreateCourseRequest)
        course = await self._service.create_course(user, body)
        resp.status = falcon.HTTP_201
        resp.media = course.to_media()


class CourseSubmissionsResource:
    """GET /courses/submissions — the admin review queue."""

    def __init__(self, service: CourseService, accounts: AccountService) -> None:
        self._service = service
        self._accounts = accounts

    async def on_get(self, req: falcon.asgi.Request, resp: falcon.asgi.Response) -> None:
        identity = require_identity(req)
        user = await self._accounts.resolve(identity)

        raw_status = req.get_param("status")
        status: SubmissionStatus | None = None
        if raw_status is not None:
            try:
                status = SubmissionStatus(raw_status)
            except ValueError as exc:
                allowed = ", ".join(s.value for s in SubmissionStatus)
                raise ValidationError(f"status must be one of: {allowed}") from exc

        submissions = await self._service.list_submissions(user, status=status)
        resp.media = [s.to_media() for s in submissions]


class MyCoursesResource:
    """GET /courses/mine — the author's own courses, drafts included."""

    def __init__(self, service: CourseService, accounts: AccountService) -> None:
        self._service = service
        self._accounts = accounts

    async def on_get(self, req: falcon.asgi.Request, resp: falcon.asgi.Response) -> None:
        identity = require_identity(req)
        user = await self._accounts.resolve(identity)
        courses = await self._service.list_mine(user)
        resp.media = [c.to_media() for c in courses]


class CourseSubmitResource:
    """POST /courses/{course_id}/submit — send a draft for review."""

    def __init__(self, service: CourseService, accounts: AccountService) -> None:
        self._service = service
        self._accounts = accounts

    async def on_post(
        self, req: falcon.asgi.Request, resp: falcon.asgi.Response, course_id: str
    ) -> None:
        identity = require_identity(req)
        user = await self._accounts.resolve(identity)
        submission = await self._service.submit_for_review(user, _course_uuid(course_id))
        resp.media = submission.to_media()


class CourseReviewResource:
    """POST /courses/{course_id}/review — admin decision."""

    def __init__(self, service: CourseService, accounts: AccountService) -> None:
        self._service = service
        self._accounts = accounts

    async def on_post(
        self, req: falcon.asgi.Request, resp: falcon.asgi.Response, course_id: str
    ) -> None:
        identity = require_identity(req)
        user = await self._accounts.resolve(identity)
        body = await read_body(req, ReviewRequest)
        submission = await self._service.review_course(user, _course_uuid(course_id), body)
        resp.media = submission.to_media()


class CourseLessonsResource:
    """PUT /courses/{course_id}/lessons — replace the ordered lesson list."""

    def __init__(self, service: CourseService, accounts: AccountService) -> None:
        self._service = service
        self._accounts = accounts

    async def on_put(
        self, req: falcon.asgi.Request, resp: falcon.asgi.Response, course_id: str
    ) -> None:
        identity = require_identity(req)
        user = await self._accounts.resolve(identity)
        course_uuid = _course_uuid(course_id)
        body = await read_body(req, ReplaceLessonsRequest)
        course = await self._service.replace_lessons(user, course_uuid, body)
        resp.media = course.to_media()
