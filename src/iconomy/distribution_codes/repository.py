"""Distribution code lookups."""

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from iconomy.distribution_codes.models import DistributionCode, DistributionCodeStatus


class DistributionCodeRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_plain_code(self, plain_code: str) -> DistributionCode | None:
        """Codes are typed by hand, so match case-insensitively."""
        statement = select(DistributionCode).where(
            DistributionCode.plain_code == plain_code.strip().upper()
        )
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def get_by_onchain_id(self, onchain_code_id: int) -> DistributionCode | None:
        statement = select(DistributionCode).where(
            DistributionCode.onchain_code_id == onchain_code_id
        )
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def get_by_intent_id(self, intent_id: uuid.UUID) -> DistributionCode | None:
        statement = select(DistributionCode).where(DistributionCode.intent_id == intent_id)
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def list_newest_first(self) -> list[DistributionCode]:
        statement = select(DistributionCode).order_by(DistributionCode.created_at.desc())
        return list((await self._session.execute(statement)).scalars())

    async def pending_for_course(self, course_id: str) -> DistributionCode | None:
        """The code whose `createDistributionCode` has not been indexed yet."""
        statement = select(DistributionCode).where(
            DistributionCode.course_id == course_id,
            DistributionCode.status == DistributionCodeStatus.PENDING,
        )
        return (await self._session.execute(statement)).scalar_one_or_none()

    @staticmethod
    def rejection_reason(code: DistributionCode) -> str | None:
        """Why this code cannot be redeemed right now, or None if it can.

        Mirrors the contract's own guards so a member gets a readable message
        instead of a reverted transaction minutes later.
        """
        now = datetime.now(UTC)
        if code.status == DistributionCodeStatus.PENDING:
            return "This code is not active yet. Try again in a few minutes."
        if code.status == DistributionCodeStatus.EXHAUSTED:
            return "This code has reached its redemption limit."
        if code.status == DistributionCodeStatus.EXPIRED or now > code.valid_until:
            return "This code has expired."
        if now < code.valid_from:
            return "This code is not valid yet."
        if code.max_redeems > 0 and code.redemptions_used >= code.max_redeems:
            return "This code has reached its redemption limit."
        return None
