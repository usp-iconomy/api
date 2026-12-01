"""Wire schemas for the achievements (SBT) module."""

import uuid
from datetime import datetime

from iconomy.core.schemas import Schema


class SoulTokenResponse(Schema):
    """Matches SoulToken in front/src/types/domain.ts."""

    id: uuid.UUID
    sbt_id: int
    course_id: str
    course_title: str | None
    has_gps: bool
    issued_at: datetime
