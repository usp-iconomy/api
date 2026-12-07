import uuid

import falcon.asgi

from iconomy.accounts.service import AccountService
from iconomy.admin.schemas import ChangeRoleRequest
from iconomy.admin.service import AdminService
from iconomy.core.errors import ValidationError
from iconomy.core.middleware.authentication import require_identity
from iconomy.core.schemas import read_body


class CommunityAnalysisResource:
    """GET /admin/community — the administrator's 30-day overview."""

    def __init__(self, service: AdminService, accounts: AccountService) -> None:
        self._service = service
        self._accounts = accounts

    async def on_get(self, req: falcon.asgi.Request, resp: falcon.asgi.Response) -> None:
        user = await self._accounts.resolve(require_identity(req))
        resp.media = (await self._service.community_analysis(user)).to_media()


class ManagedUsersResource:
    """GET /admin/users — every member that already chose a role."""

    def __init__(self, service: AdminService, accounts: AccountService) -> None:
        self._service = service
        self._accounts = accounts

    async def on_get(self, req: falcon.asgi.Request, resp: falcon.asgi.Response) -> None:
        user = await self._accounts.resolve(require_identity(req))
        resp.media = [member.to_media() for member in await self._service.list_users(user)]


class ManagedUserRoleResource:
    """PUT /admin/users/{user_id}/role — administrator changes a member's role."""

    def __init__(self, service: AdminService, accounts: AccountService) -> None:
        self._service = service
        self._accounts = accounts

    async def on_put(
        self, req: falcon.asgi.Request, resp: falcon.asgi.Response, user_id: str
    ) -> None:
        user = await self._accounts.resolve(require_identity(req))
        body = await read_body(req, ChangeRoleRequest)
        try:
            target_id = uuid.UUID(user_id)
        except ValueError as exc:
            raise ValidationError("user_id must be a UUID.") from exc
        await self._service.change_role(user, target_id, body.role)
        resp.media = {"id": str(target_id), "role": body.role.value}
