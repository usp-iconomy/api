import uuid
from datetime import datetime

from pydantic import Field

from iconomy.core.schemas import Schema

MAX_TOKENS = 1_000_000
MAX_REDEMPTIONS = 100_000


class DistributionCodeResponse(Schema):
    code: str
    name: str
    tokens_per_redemption: int
    max_redemptions: int
    redemptions_used: int
    valid_from: datetime
    valid_until: datetime
    course_id: str | None
    # False until the chain confirms the code; it cannot be redeemed before.
    confirmed: bool


class CreateDistributionCodeRequest(Schema):
    name: str = Field(min_length=1, max_length=120)
    tokens_per_redemption: int = Field(gt=0, le=MAX_TOKENS)
    max_redemptions: int = Field(gt=0, le=MAX_REDEMPTIONS)
    valid_from: datetime
    valid_until: datetime
    course_id: uuid.UUID | None = None


class RedeemCodeRequest(Schema):
    code: str = Field(min_length=1, max_length=40)


class RedeemCodeResponse(Schema):
    tokens: int
    course_id: str | None
    course_title: str | None
    enrolled: bool
    # The tokens arrive asynchronously, so the UI follows this like any intent.
    intent_id: str
