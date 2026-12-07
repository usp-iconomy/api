import falcon
import falcon.asgi

from iconomy.accounts.service import AccountService
from iconomy.core.middleware.authentication import require_identity
from iconomy.core.schemas import read_body
from iconomy.distribution_codes.schemas import CreateDistributionCodeRequest, RedeemCodeRequest
from iconomy.distribution_codes.service import DistributionCodeService


class AdminDistributionCodesResource:
    """GET /admin/distribution-codes — list · POST — issue a new code."""

    def __init__(self, service: DistributionCodeService, accounts: AccountService) -> None:
        self._service = service
        self._accounts = accounts

    async def on_get(self, req: falcon.asgi.Request, resp: falcon.asgi.Response) -> None:
        user = await self._accounts.resolve(require_identity(req))
        resp.media = [row.to_media() for row in await self._service.list_codes(user)]

    async def on_post(self, req: falcon.asgi.Request, resp: falcon.asgi.Response) -> None:
        user = await self._accounts.resolve(require_identity(req))
        body = await read_body(req, CreateDistributionCodeRequest)
        resp.status = falcon.HTTP_201
        resp.media = (await self._service.create_code(user, body)).to_media()


class RedeemDistributionCodeResource:
    """POST /distribution-codes/redeem — a member spends a scholarship code."""

    def __init__(self, service: DistributionCodeService, accounts: AccountService) -> None:
        self._service = service
        self._accounts = accounts

    async def on_post(self, req: falcon.asgi.Request, resp: falcon.asgi.Response) -> None:
        user = await self._accounts.resolve(require_identity(req))
        body = await read_body(req, RedeemCodeRequest)
        resp.media = (await self._service.redeem(user, body.code)).to_media()
