import falcon.asgi

from iconomy.accounts.service import AccountService
from iconomy.core.middleware.authentication import require_identity
from iconomy.impact.service import ImpactService


class ImpactResource:
    """GET /impact — platform-wide numbers for any signed-in member."""

    def __init__(self, service: ImpactService, accounts: AccountService) -> None:
        self._service = service
        self._accounts = accounts

    async def on_get(self, req: falcon.asgi.Request, resp: falcon.asgi.Response) -> None:
        await self._accounts.resolve(require_identity(req))
        resp.media = (await self._service.overview()).to_media()
