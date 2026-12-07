from datetime import datetime

from iconomy.core.schemas import Schema


class WindowedCountResponse(Schema):
    """The last 30 days against the 30 days before them."""

    current: int
    previous: int


class TotalCountResponse(Schema):
    total: int
    recent: int


class ActivityResponse(Schema):
    id: str
    occurred_at: datetime
    event: str
    participants: int
    impact: str


class ImpactResponse(Schema):
    period_days: int
    participants: WindowedCountResponse
    tokens_circulated: WindowedCountResponse
    soul_tokens: TotalCountResponse
    courses: TotalCountResponse
    activity: list[ActivityResponse]
