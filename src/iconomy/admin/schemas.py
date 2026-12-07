import uuid
from datetime import datetime

from pydantic import Field

from iconomy.accounts.models import UserRole
from iconomy.core.schemas import Schema


class ManagedUserResponse(Schema):
    id: uuid.UUID
    name: str
    email: str
    role: UserRole
    joined_at: datetime
    token_balance: int
    # to_camel would write `sent30D`; the web contract is `sent30d`.
    sent30d: int = Field(alias="sent30d")


class ChangeRoleRequest(Schema):
    role: UserRole


class SentimentCountsResponse(Schema):
    positive: int
    neutral: int
    negative: int


class MemberCirculationResponse(Schema):
    member_id: uuid.UUID
    name: str
    balance: int
    sent: int


class CourseCirculationResponse(Schema):
    course_id: str
    title: str
    tokens_circulated: int


class CommunityAnalysisResponse(Schema):
    period_start: datetime
    period_end: datetime
    tokens_circulated: int
    total_supply: int
    sentiment_counts: SentimentCountsResponse
    members: list[MemberCirculationResponse]
    courses: list[CourseCirculationResponse]
