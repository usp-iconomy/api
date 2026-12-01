"""HTTP resource for GET /achievements."""

import falcon
import falcon.asgi

from iconomy.accounts.service import AccountService
from iconomy.achievements.repository import SoulTokenRepository
from iconomy.achievements.schemas import SoulTokenResponse
from iconomy.core.db import Database
from iconomy.core.middleware.authentication import require_identity


class AchievementsResource:
    def __init__(self, database: Database, accounts: AccountService) -> None:
        self._database = database
        self._accounts = accounts

    async def on_get(self, req: falcon.asgi.Request, resp: falcon.asgi.Response) -> None:
        identity = require_identity(req)
        user = await self._accounts.resolve(identity)
        async with self._database.session() as session:
            tokens = await SoulTokenRepository(session).list_for_user(user.id)
        resp.media = [
            SoulTokenResponse(
                id=t.id,
                sbt_id=t.sbt_id,
                course_id=t.course_id,
                course_title=t.course_title,
                has_gps=t.has_gps,
                issued_at=t.issued_at,
            ).to_media()
            for t in tokens
        ]
