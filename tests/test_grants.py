"""Token grants (Bloco 1.4) — the path that gives a member their first points.

Covers the three things the pilot depends on: the grant is queued through the
outbox and not straight to the chain, running the same grant twice does not
double-credit, and the member can see in their statement why their balance
changed.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import falcon.util
import pytest
from falcon import testing
from sqlalchemy import select

from iconomy.accounts.grant_service import queue_grant
from iconomy.accounts.grants import TokenGrant, TokenGrantStatus
from iconomy.accounts.models import User
from iconomy.app import create_app
from iconomy.config import Settings
from iconomy.core.db import Database
from iconomy.core.units import to_wei
from iconomy.indexer.models import OnchainIntent, OnchainIntentKind, OnchainIntentStatus
from iconomy.indexer.outbox import OutboxProcessor

if TYPE_CHECKING:
    from iconomy.peacecoin.fake import FakePeaceCoin


def _signed_in(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], email: str
) -> dict[str, str]:
    headers = as_member(subject=f"grant-{email}", email=email)
    assert client.simulate_get("/auth/me", headers=headers).status_code == 200
    return headers


def _user(database: Database, email: str) -> User:
    async def read() -> User:
        async with database.session() as session:
            user = (await session.execute(select(User).where(User.email == email))).scalar_one()
            session.expunge(user)
            return user

    return falcon.util.async_to_sync(read)


def _grant(database: Database, email: str, amount: int, reason: str) -> TokenGrant | None:
    async def run() -> TokenGrant | None:
        async with database.session() as session:
            user = (await session.execute(select(User).where(User.email == email))).scalar_one()
            row = await queue_grant(
                session,
                user,
                amount_tokens=amount,
                reason=reason,
                idempotency_key=f"grant:{email}:{reason}",
            )
            if row is not None:
                session.expunge(row)
            return row

    return falcon.util.async_to_sync(run)


def _intents(database: Database) -> list[OnchainIntent]:
    async def read() -> list[OnchainIntent]:
        async with database.session() as session:
            rows = list(
                (
                    await session.execute(
                        select(OnchainIntent).where(
                            OnchainIntent.kind == OnchainIntentKind.ADMIN_MINT
                        )
                    )
                )
                .scalars()
                .all()
            )
            session.expunge_all()
            return rows

    return falcon.util.async_to_sync(read)


# ── Queuing ───────────────────────────────────────────────────────────────────


def test_grant_queues_an_intent_instead_of_calling_the_chain(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
    peacecoin: FakePeaceCoin,
) -> None:
    _signed_in(client, as_member, "g1@example.org")
    user = _user(database, "g1@example.org")
    assert user.wallet_address is not None

    row = _grant(database, "g1@example.org", 1000, "boas-vindas")

    assert row is not None
    assert row.status == TokenGrantStatus.PENDING
    assert row.amount == to_wei(1000)

    intents = _intents(database)
    assert len(intents) == 1
    assert intents[0].payload["to"] == user.wallet_address
    assert int(intents[0].payload["amount_wei"]) == to_wei(1000)
    assert intents[0].status == OnchainIntentStatus.PENDING

    # Nothing reached the chain yet: that is the worker's job.
    assert falcon.util.async_to_sync(peacecoin.get_balance, user.wallet_address) == 0


def test_the_same_grant_twice_does_not_double_credit(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    _signed_in(client, as_member, "g2@example.org")

    first = _grant(database, "g2@example.org", 1000, "boas-vindas")
    second = _grant(database, "g2@example.org", 1000, "boas-vindas")

    assert first is not None
    assert second is None
    assert len(_intents(database)) == 1


def test_a_different_reason_is_a_different_grant(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    _signed_in(client, as_member, "g3@example.org")

    assert _grant(database, "g3@example.org", 1000, "boas-vindas") is not None
    assert _grant(database, "g3@example.org", 500, "oficina de setembro") is not None
    assert len(_intents(database)) == 2


def test_a_member_without_a_wallet_is_refused(database: Database) -> None:
    async def run() -> None:
        async with database.session() as session:
            user = User(
                id=uuid.uuid4(),
                external_subject="no-wallet",
                email="g4@example.org",
                name="Sem Carteira",
                is_institutional=False,
            )
            session.add(user)
            await session.flush()
            with pytest.raises(ValueError, match="no wallet"):
                await queue_grant(
                    session,
                    user,
                    amount_tokens=100,
                    reason="teste",
                    idempotency_key="grant:g4:teste",
                )

    falcon.util.async_to_sync(run)


def test_a_grant_of_zero_or_less_is_refused(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    _signed_in(client, as_member, "g5@example.org")

    async def run() -> None:
        async with database.session() as session:
            user = (
                await session.execute(select(User).where(User.email == "g5@example.org"))
            ).scalar_one()
            with pytest.raises(ValueError, match="greater than zero"):
                await queue_grant(session, user, amount_tokens=0, reason="x", idempotency_key="k")

    falcon.util.async_to_sync(run)


# ── The worker submits it ─────────────────────────────────────────────────────


def test_the_worker_mints_a_queued_grant(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
    peacecoin: FakePeaceCoin,
) -> None:
    _signed_in(client, as_member, "g6@example.org")
    user = _user(database, "g6@example.org")
    assert user.wallet_address is not None
    _grant(database, "g6@example.org", 1000, "boas-vindas")

    touched = falcon.util.async_to_sync(OutboxProcessor(database, peacecoin).tick)

    assert touched == 1
    assert falcon.util.async_to_sync(peacecoin.get_balance, user.wallet_address) == to_wei(1000)
    assert _intents(database)[0].status == OnchainIntentStatus.SUBMITTED

    async def read_grant_tx_hash() -> str | None:
        async with database.session() as session:
            grant = (await session.execute(select(TokenGrant))).scalar_one()
            return grant.tx_hash

    assert falcon.util.async_to_sync(read_grant_tx_hash) == _intents(database)[0].tx_hash


# ── The member can see why their balance changed ──────────────────────────────


def test_the_statement_explains_the_grant(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    headers = _signed_in(client, as_member, "g7@example.org")
    _grant(database, "g7@example.org", 1000, "boas-vindas ao piloto")

    result = client.simulate_get("/circulation/transactions", headers=headers)

    assert result.status_code == 200
    assert len(result.json) == 1
    entry = result.json[0]
    assert entry["kind"] == "received"
    assert entry["amount"] == 1000
    assert "boas-vindas ao piloto" in entry["description"]
    # Still pending on-chain, and the statement says so rather than implying
    # the points have landed.
    assert entry["status"] == "pending"


def test_a_completed_grant_reads_as_completed(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    headers = _signed_in(client, as_member, "g8@example.org")
    _grant(database, "g8@example.org", 1000, "boas-vindas")

    async def complete() -> None:
        async with database.session() as session:
            grant = (await session.execute(select(TokenGrant))).scalar_one()
            grant.status = TokenGrantStatus.COMPLETED

    falcon.util.async_to_sync(complete)

    entry = client.simulate_get("/circulation/transactions", headers=headers).json[0]
    assert entry["status"] == "completed"


def test_a_failed_grant_is_left_out_of_the_statement(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    headers = _signed_in(client, as_member, "g9@example.org")
    _grant(database, "g9@example.org", 1000, "boas-vindas")

    async def fail() -> None:
        async with database.session() as session:
            grant = (await session.execute(select(TokenGrant))).scalar_one()
            grant.status = TokenGrantStatus.FAILED

    falcon.util.async_to_sync(fail)

    assert client.simulate_get("/circulation/transactions", headers=headers).json == []


def test_the_statement_is_ordered_newest_first(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    headers = _signed_in(client, as_member, "g10@example.org")
    _grant(database, "g10@example.org", 1000, "boas-vindas")
    _grant(database, "g10@example.org", 500, "oficina de setembro")

    async def age_the_first() -> None:
        async with database.session() as session:
            grant = (
                await session.execute(select(TokenGrant).where(TokenGrant.reason == "boas-vindas"))
            ).scalar_one()
            grant.occurred_at = datetime.now(UTC) - timedelta(days=3)

    falcon.util.async_to_sync(age_the_first)

    rows = client.simulate_get("/circulation/transactions", headers=headers).json

    assert [r["amount"] for r in rows] == [500, 1000]


# ── Welcome grant on provisioning (Bloco 3) ───────────────────────────────────
#
# Someone who registers starts with nothing, and nothing is what they can do:
# access is earned by circulating, and you cannot circulate zero.


def _app_with_welcome(
    settings: Settings,
    database: Database,
    key_source: object,
    peacecoin: FakePeaceCoin,
    *,
    tokens: int,
    allowlist: list[str] | None = None,
) -> testing.TestClient:
    tuned = settings.model_copy(
        update={
            "welcome_grant_tokens": tokens,
            "welcome_grant_email_allowlist": allowlist or [],
        }
    )
    return testing.TestClient(
        create_app(
            tuned,
            database=database,
            key_source=key_source,  # type: ignore[arg-type]
            peacecoin=peacecoin,
        )
    )


def test_registering_queues_the_welcome_grant(
    settings: Settings,
    database: Database,
    key_source: object,
    peacecoin: FakePeaceCoin,
    as_member: Callable[..., dict[str, str]],
) -> None:
    client = _app_with_welcome(settings, database, key_source, peacecoin, tokens=1000)
    _signed_in(client, as_member, "w1@example.org")

    intents = _intents(database)
    assert len(intents) == 1
    assert int(intents[0].payload["amount_wei"]) == to_wei(1000)
    assert intents[0].idempotency_key.startswith("welcome:")


def test_signing_in_again_does_not_grant_twice(
    settings: Settings,
    database: Database,
    key_source: object,
    peacecoin: FakePeaceCoin,
    as_member: Callable[..., dict[str, str]],
) -> None:
    client = _app_with_welcome(settings, database, key_source, peacecoin, tokens=1000)
    headers = _signed_in(client, as_member, "w2@example.org")

    for _ in range(3):
        assert client.simulate_get("/auth/me", headers=headers).status_code == 200

    assert len(_intents(database)) == 1


def test_an_email_outside_the_allowlist_gets_nothing(
    settings: Settings,
    database: Database,
    key_source: object,
    peacecoin: FakePeaceCoin,
    as_member: Callable[..., dict[str, str]],
) -> None:
    client = _app_with_welcome(
        settings, database, key_source, peacecoin, tokens=1000, allowlist=["convidada@example.org"]
    )

    _signed_in(client, as_member, "estranha@example.org")
    assert _intents(database) == []

    # The invited one still registers normally, and does get the points.
    _signed_in(client, as_member, "convidada@example.org")
    assert len(_intents(database)) == 1


def test_zero_tokens_switches_the_whole_thing_off(
    settings: Settings,
    database: Database,
    key_source: object,
    peacecoin: FakePeaceCoin,
    as_member: Callable[..., dict[str, str]],
) -> None:
    client = _app_with_welcome(settings, database, key_source, peacecoin, tokens=0)
    _signed_in(client, as_member, "w3@example.org")

    assert _intents(database) == []


def test_a_member_whose_wallet_arrived_late_still_gets_the_points(
    settings: Settings,
    database: Database,
    key_source: object,
    peacecoin: FakePeaceCoin,
    as_member: Callable[..., dict[str, str]],
) -> None:
    """A sign-in that happened before the chain was reachable leaves a member
    with no wallet. The back-fill gives them one — and the grant has to follow,
    or they are stranded at zero for good."""
    client = _app_with_welcome(settings, database, key_source, peacecoin, tokens=1000)
    headers = _signed_in(client, as_member, "w4@example.org")

    async def strip_wallet() -> None:
        async with database.session() as session:
            user = (
                await session.execute(select(User).where(User.email == "w4@example.org"))
            ).scalar_one()
            user.wallet_address = None
            for grant in (await session.execute(select(TokenGrant))).scalars().all():
                await session.delete(grant)
            for intent in (await session.execute(select(OnchainIntent))).scalars().all():
                await session.delete(intent)

    falcon.util.async_to_sync(strip_wallet)
    assert _intents(database) == []

    assert client.simulate_get("/auth/me", headers=headers).status_code == 200

    assert _user(database, "w4@example.org").wallet_address is not None
    assert len(_intents(database)) == 1


def test_the_profile_says_the_points_are_on_their_way(
    settings: Settings,
    database: Database,
    key_source: object,
    peacecoin: FakePeaceCoin,
    as_member: Callable[..., dict[str, str]],
) -> None:
    client = _app_with_welcome(settings, database, key_source, peacecoin, tokens=1000)
    headers = _signed_in(client, as_member, "w5@example.org")

    wallet = client.simulate_get("/wallet/me", headers=headers)

    assert wallet.status_code == 200
    # Balance is still zero on-chain — the worker has not submitted yet.
    assert wallet.json["tokenBalance"] == 0
    assert wallet.json["pendingGrantTokens"] == 1000


def test_the_profile_stops_announcing_once_the_points_land(
    settings: Settings,
    database: Database,
    key_source: object,
    peacecoin: FakePeaceCoin,
    as_member: Callable[..., dict[str, str]],
) -> None:
    client = _app_with_welcome(settings, database, key_source, peacecoin, tokens=1000)
    headers = _signed_in(client, as_member, "w6@example.org")

    falcon.util.async_to_sync(OutboxProcessor(database, peacecoin).tick)

    async def complete() -> None:
        async with database.session() as session:
            grant = (await session.execute(select(TokenGrant))).scalar_one()
            grant.status = TokenGrantStatus.COMPLETED

    falcon.util.async_to_sync(complete)

    wallet = client.simulate_get("/wallet/me", headers=headers)
    assert wallet.json["tokenBalance"] == 1000
    assert wallet.json["pendingGrantTokens"] == 0


# ── A allowlist vem do .env, e o .env não é JSON ──────────────────────────────


def test_the_allowlist_reads_a_plain_comma_separated_env_value(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    """Whoever edits the server's .env writes `a@x.org,b@y.org`, not JSON.
    Without NoDecode, pydantic-settings tries to parse it as JSON first and
    the application refuses to boot."""
    monkeypatch.setenv(
        "WELCOME_GRANT_EMAIL_ALLOWLIST", "Convidada@example.org, outra@example.org ,"
    )
    monkeypatch.setenv("WELCOME_GRANT_TOKENS", "500")
    monkeypatch.delenv("DEBUG", raising=False)

    parsed = Settings(
        database_url=str(settings.database_url),
        redis_url=str(settings.redis_url),
        oidc_issuer=str(settings.oidc_issuer),
        _env_file=None,
    )

    # Lower-cased and trimmed, because an invitation must not fail on a space.
    assert parsed.welcome_grant_email_allowlist == ["convidada@example.org", "outra@example.org"]
    assert parsed.welcome_grant_tokens == 500


def test_an_empty_allowlist_means_everyone(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    monkeypatch.setenv("WELCOME_GRANT_EMAIL_ALLOWLIST", "")
    monkeypatch.delenv("DEBUG", raising=False)

    parsed = Settings(
        database_url=str(settings.database_url),
        redis_url=str(settings.redis_url),
        oidc_issuer=str(settings.oidc_issuer),
        _env_file=None,
    )

    assert parsed.welcome_grant_email_allowlist == []


# ── A corrida que derrubava o primeiro acesso ────────────────────────────────


def test_an_overlapping_transaction_does_not_raise_or_duplicate(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    """The real race: the profile page loads member, wallet and statement at
    once, each resolving the member in its own transaction. The second one
    cannot see the first's uncommitted intent, so a SELECT-then-INSERT lets it
    through and it raises on flush — which in PostgreSQL aborts its whole
    transaction, failing the member's request instead of merely skipping the
    grant.

    Interleaved on purpose: the second attempt starts while the first is still
    open, and only finishes after the first commits.
    """
    _signed_in(client, as_member, "race@example.org")
    user = _user(database, "race@example.org")
    key = f"welcome:{user.id}"

    async def overlapping() -> tuple[object, object]:
        first_cm = database.session()
        second_cm = database.session()
        first = await first_cm.__aenter__()
        second = await second_cm.__aenter__()
        try:
            u1 = await first.get(User, user.id)
            u2 = await second.get(User, user.id)
            assert u1 is not None and u2 is not None

            one = await queue_grant(
                first, u1, amount_tokens=1000, reason="boas-vindas", idempotency_key=key
            )
            # Starts now, before the first commits; blocks on the unique index.
            pending = asyncio.create_task(
                queue_grant(
                    second, u2, amount_tokens=1000, reason="boas-vindas", idempotency_key=key
                )
            )
            await asyncio.sleep(0.1)
            await first_cm.__aexit__(None, None, None)
            two = await asyncio.wait_for(pending, timeout=10)
            await second_cm.__aexit__(None, None, None)
            return one, two
        except BaseException:
            await first_cm.__aexit__(None, None, None)
            await second_cm.__aexit__(None, None, None)
            raise

    one, two = falcon.util.async_to_sync(overlapping)

    assert one is not None
    assert two is None, "the loser must bow out, not raise"
    assert len(_intents(database)) == 1

    async def count_grants() -> int:
        async with database.session() as session:
            return len((await session.execute(select(TokenGrant))).scalars().all())

    assert falcon.util.async_to_sync(count_grants) == 1


def test_a_duplicate_grant_leaves_the_session_usable(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    """The decisive property: after the second attempt bows out, the same
    transaction can still do work. With a raised unique violation it could
    not — which is what turned a skipped grant into a failed request."""
    _signed_in(client, as_member, "race2@example.org")
    user = _user(database, "race2@example.org")
    _grant(database, "race2@example.org", 1000, "boas-vindas")

    async def retry_then_keep_working() -> str | None:
        async with database.session() as session:
            attached = await session.get(User, user.id)
            assert attached is not None
            again = await queue_grant(
                session,
                attached,
                amount_tokens=1000,
                reason="boas-vindas",
                idempotency_key="grant:race2@example.org:boas-vindas",
            )
            assert again is None
            # Still usable: this is the part that was broken.
            attached.name = "Depois da corrida"
            await session.flush()
            return (await session.execute(select(User.name).where(User.id == user.id))).scalar_one()

    assert falcon.util.async_to_sync(retry_then_keep_working) == "Depois da corrida"
