"""Read-model repository for SoulTokens (Token Alma), materialised by the
indexer from `SBTIssued` events."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from iconomy.achievements.models import SoulToken


class SoulTokenRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, soul_token: SoulToken) -> None:
        self._session.add(soul_token)
        await self._session.flush()

    async def get_by_sbt_id(self, sbt_id: int) -> SoulToken | None:
        return (
            await self._session.execute(select(SoulToken).where(SoulToken.sbt_id == sbt_id))
        ).scalar_one_or_none()

    async def list_for_user(self, user_id: uuid.UUID) -> list[SoulToken]:
        rows = (
            await self._session.execute(
                select(SoulToken)
                .where(SoulToken.holder_user_id == user_id)
                .order_by(SoulToken.issued_at.desc())
            )
        ).scalars()
        return list(rows)
