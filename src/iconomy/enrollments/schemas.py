from enum import StrEnum

from iconomy.core.schemas import Schema
from iconomy.courses.models import AccessType


class EnrollOutcome(StrEnum):
    ENROLLED = "enrolled"
    ALREADY_ENROLLED = "already_enrolled"


class EnrollRequest(Schema):
    """Which of the course's access types the member is invoking. Courses can
    offer several, and the criterion checked depends on this choice."""

    access_type: AccessType
    distribution_code: str | None = None


class EnrollResponse(Schema):
    status: EnrollOutcome
    access_type: AccessType
    # Set for distribution_code enrolments: the redemption is submitted
    # asynchronously, so the UI can follow it like any other intent.
    intent_id: str | None = None
