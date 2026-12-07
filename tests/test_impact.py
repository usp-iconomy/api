"""Platform-wide impact numbers, readable by any signed-in member."""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import falcon.util
from falcon import testing
from sqlalchemy import select

from iconomy.accounts.models import User, UserRole
from iconomy.achievements.models import SoulToken
from iconomy.circulation.models import CirculationEvent
from iconomy.core.db import Database
from iconomy.core.units import to_wei
from iconomy.courses.models import Course, CourseStatus

Headers = dict[str, str]


def _signed_in(
    client: testing.TestClient, as_member: Callable[..., Headers], email: str
) -> Headers:
    headers = as_member(subject=f"sub-{email}", email=email)
    assert client.simulate_get("/auth/me", headers=headers).status_code == 200
    return headers


def _member(database: Database, email: str) -> tuple[uuid.UUID, str]:
    async def read() -> tuple[uuid.UUID, str]:
        async with database.session() as session:
            user = (await session.execute(select(User).where(User.email == email))).scalar_one()
            assert user.wallet_address is not None
            return user.id, user.wallet_address

    return falcon.util.async_to_sync(read)


def _send(
    database: Database,
    sender: tuple[uuid.UUID, str],
    recipient: tuple[uuid.UUID, str],
    tokens: int,
    days_ago: int,
) -> None:
    async def seed() -> None:
        async with database.session() as session:
            session.add(
                CirculationEvent(
                    tx_hash=f"0x{uuid.uuid4().hex}".ljust(66, "0"),
                    block_number=1,
                    log_index=0,
                    sender_address=sender[1],
                    recipient_address=recipient[1],
                    sender_user_id=sender[0],
                    recipient_user_id=recipient[0],
                    amount=to_wei(tokens),
                    bonus=0,
                    message="Obrigada!",
                    occurred_at=datetime.now(UTC) - timedelta(days=days_ago),
                )
            )

    falcon.util.async_to_sync(seed)


def _soul_token(
    database: Database, holder: tuple[uuid.UUID, str], sbt_id: int, days_ago: int
) -> None:
    async def seed() -> None:
        async with database.session() as session:
            session.add(
                SoulToken(
                    sbt_id=sbt_id,
                    holder_address=holder[1],
                    holder_user_id=holder[0],
                    course_id=str(uuid.uuid4()),
                    token_metadata="{}",
                    issued_at=datetime.now(UTC) - timedelta(days=days_ago),
                )
            )

    falcon.util.async_to_sync(seed)


def _course(database: Database, instructor_id: uuid.UUID, published_days_ago: int | None) -> None:
    async def seed() -> None:
        async with database.session() as session:
            session.add(
                Course(
                    id=uuid.uuid4(),
                    title="Curso de teste",
                    description="Descrição suficientemente longa para o curso.",
                    instructor_id=instructor_id,
                    workload_hours=10,
                    access_types=["open"],
                    status=CourseStatus.PUBLISHED
                    if published_days_ago is not None
                    else CourseStatus.DRAFT,
                    published_at=(
                        datetime.now(UTC) - timedelta(days=published_days_ago)
                        if published_days_ago is not None
                        else None
                    ),
                )
            )

    falcon.util.async_to_sync(seed)


def test_impact_needs_a_signed_in_member(client: testing.TestClient) -> None:
    assert client.simulate_get("/impact").status_code == 401


def test_a_new_platform_reports_zeros_and_no_activity(
    client: testing.TestClient, as_member: Callable[..., Headers]
) -> None:
    result = client.simulate_get("/impact", headers=_signed_in(client, as_member, "a@example.org"))

    assert result.status_code == 200, result.json
    assert result.json == {
        "periodDays": 30,
        "participants": {"current": 0, "previous": 0},
        "tokensCirculated": {"current": 0, "previous": 0},
        "soulTokens": {"total": 0, "recent": 0},
        "courses": {"total": 0, "recent": 0},
        "activity": [],
    }


def test_impact_compares_the_last_30_days_with_the_30_before(
    client: testing.TestClient, as_member: Callable[..., Headers], database: Database
) -> None:
    headers = _signed_in(client, as_member, "adm@example.org")
    _signed_in(client, as_member, "aluna@example.org")
    _signed_in(client, as_member, "novo@example.org")
    admin, student, newcomer = (
        _member(database, "adm@example.org"),
        _member(database, "aluna@example.org"),
        _member(database, "novo@example.org"),
    )
    _send(database, student, admin, tokens=40, days_ago=2)
    _send(database, student, newcomer, tokens=10, days_ago=2)
    _send(database, admin, student, tokens=25, days_ago=45)
    _send(database, admin, student, tokens=1000, days_ago=90)
    _soul_token(database, student, sbt_id=1, days_ago=3)
    _soul_token(database, student, sbt_id=2, days_ago=3)
    _soul_token(database, admin, sbt_id=3, days_ago=200)
    _course(database, admin[0], published_days_ago=5)
    _course(database, admin[0], published_days_ago=100)
    _course(database, admin[0], published_days_ago=None)

    body = client.simulate_get("/impact", headers=headers).json

    assert body["participants"] == {"current": 3, "previous": 2}
    assert body["tokensCirculated"] == {"current": 50, "previous": 25}
    assert body["soulTokens"] == {"total": 3, "recent": 2}
    assert body["courses"] == {"total": 2, "recent": 1}


def test_activity_lists_each_day_newest_first_with_distinct_participants(
    client: testing.TestClient, as_member: Callable[..., Headers], database: Database
) -> None:
    headers = _signed_in(client, as_member, "adm@example.org")
    _signed_in(client, as_member, "aluna@example.org")
    admin, student = _member(database, "adm@example.org"), _member(database, "aluna@example.org")
    _send(database, student, admin, tokens=5, days_ago=1)
    _send(database, admin, student, tokens=5, days_ago=1)
    _send(database, student, admin, tokens=5, days_ago=6)
    _soul_token(database, student, sbt_id=1, days_ago=3)

    activity = client.simulate_get("/impact", headers=headers).json["activity"]

    assert [(row["event"], row["participants"], row["impact"]) for row in activity] == [
        ("Circulação de tokens", 2, "2 reconhecimentos entre membros"),
        ("Tokens Alma emitidos", 1, "1 conquista registrada"),
        ("Circulação de tokens", 2, "1 reconhecimento entre membros"),
    ]
    assert len({row["id"] for row in activity}) == 3
    assert all(row["occurredAt"] for row in activity)


def test_the_member_role_does_not_matter(
    client: testing.TestClient, as_member: Callable[..., Headers], database: Database
) -> None:
    headers = _signed_in(client, as_member, "aluna@example.org")

    async def assign() -> None:
        async with database.session() as session:
            user = (
                await session.execute(select(User).where(User.email == "aluna@example.org"))
            ).scalar_one()
            user.role = UserRole.STUDENT

    falcon.util.async_to_sync(assign)

    assert client.simulate_get("/impact", headers=headers).status_code == 200
