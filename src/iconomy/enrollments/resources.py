import uuid

import falcon
import falcon.asgi

from iconomy.accounts.service import AccountService
from iconomy.core.errors import ValidationError
from iconomy.core.middleware.authentication import require_identity
from iconomy.core.schemas import read_body
from iconomy.enrollments.schemas import EnrollRequest
from iconomy.enrollments.service import EnrollmentService


class EnrollResource:
    """POST /courses/{course_id}/enroll — the four access routes (RF-04)."""

    def __init__(self, service: EnrollmentService, accounts: AccountService) -> None:
        self._service = service
        self._accounts = accounts

    async def on_post(
        self, req: falcon.asgi.Request, resp: falcon.asgi.Response, course_id: str
    ) -> None:
        identity = require_identity(req)
        user = await self._accounts.resolve(identity)
        try:
            parsed = uuid.UUID(course_id)
        except ValueError as exc:
            raise ValidationError("course_id must be a UUID.") from exc
        body = await read_body(req, EnrollRequest)
        resp.media = (await self._service.enroll(user, parsed, body)).to_media()
