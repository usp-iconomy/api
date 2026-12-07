from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING

import falcon.util
from falcon import testing
from sqlalchemy import func, select

from iconomy.accounts.models import User
from iconomy.accounts.service import AccountService
from iconomy.core.db import Database
from iconomy.core.errors import ConflictError
from iconomy.core.security.tokens import Identity

if TYPE_CHECKING:
    from iconomy.peacecoin.fake import FakePeaceCoin


def _auth_me(client: testing.TestClient, headers: dict[str, str]) -> dict[str, object]:
    result = client.simulate_get("/auth/me", headers=headers)
    assert result.status_code == 200, result.json
    return result.json


def test_sign_in_provisions_wallet_address(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]]
) -> None:
    headers = as_member()

    body = _auth_me(client, headers)
    user = body["user"]

    assert isinstance(user["walletAddress"], str)
    assert user["walletAddress"].startswith("0x")
    assert len(user["walletAddress"]) == 42


def test_wallet_address_is_stable_across_sign_ins(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]]
) -> None:
    headers = as_member(subject="stable-subject")

    first = _auth_me(client, headers)["user"]
    second = _auth_me(client, headers)["user"]

    assert first["walletAddress"] == second["walletAddress"]


def test_new_members_start_with_empty_profile_lists(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]]
) -> None:
    body = _auth_me(client, as_member())
    user = body["user"]

    assert user["community"] is None
    assert user["skillsOffered"] == []
    assert user["skillsWanted"] == []


def _service(database: Database, peacecoin: FakePeaceCoin) -> AccountService:
    return AccountService(database, institutional_domain="usp.br", peacecoin=peacecoin)


def _user_count(database: Database) -> int:
    async def count() -> int:
        async with database.session() as session:
            return (await session.execute(select(func.count()).select_from(User))).scalar_one()

    return falcon.util.async_to_sync(count)


def test_concurrent_first_sign_ins_provision_one_member(
    database: Database, peacecoin: FakePeaceCoin
) -> None:
    # The front fires several requests in parallel on the first sign-in.
    accounts = _service(database, peacecoin)
    identity = Identity(
        subject="race-subject", email="corrida@example.org", email_verified=True, name="Corrida"
    )

    async def sign_in_in_parallel() -> list[User]:
        return await asyncio.gather(*(accounts.resolve(identity) for _ in range(4)))

    users = falcon.util.async_to_sync(sign_in_in_parallel)

    assert len({user.id for user in users}) == 1
    assert len({user.wallet_address for user in users}) == 1
    assert _user_count(database) == 1


def test_concurrent_sign_ins_of_two_subjects_with_one_email_still_conflict(
    database: Database, peacecoin: FakePeaceCoin
) -> None:
    accounts = _service(database, peacecoin)

    async def sign_in_in_parallel() -> list[User | BaseException]:
        return await asyncio.gather(
            *(
                accounts.resolve(
                    Identity(
                        subject=subject, email="dupla@example.org", email_verified=True, name="D"
                    )
                )
                for subject in ("s-a", "s-b")
            ),
            return_exceptions=True,
        )

    results = falcon.util.async_to_sync(sign_in_in_parallel)

    assert sum(isinstance(result, User) for result in results) == 1
    assert sum(isinstance(result, ConflictError) for result in results) == 1
    assert _user_count(database) == 1
