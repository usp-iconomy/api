"""Administrator overview and role management."""

import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import falcon.util
from falcon import testing
from sqlalchemy import select

from iconomy.accounts.models import User, UserRole
from iconomy.circulation.models import CirculationEvent, Sentiment
from iconomy.core.db import Database
from iconomy.core.units import to_wei
from iconomy.courses.models import Course, CourseStatus
from iconomy.peacecoin.fake import FakePeaceCoin

Headers = dict[str, str]


def _signed_in(
    client: testing.TestClient,
    as_member: Callable[..., Headers],
    database: Database,
    *,
    email: str,
    role: UserRole | None,
) -> Headers:
    headers = as_member(subject=f"sub-{email}", email=email)
    assert client.simulate_get("/auth/me", headers=headers).status_code == 200

    async def assign() -> None:
        async with database.session() as session:
            user = (await session.execute(select(User).where(User.email == email))).scalar_one()
            user.role = role

    falcon.util.async_to_sync(assign)
    return headers


def _member(database: Database, email: str) -> tuple[uuid.UUID, str]:
    async def read() -> tuple[uuid.UUID, str]:
        async with database.session() as session:
            user = (await session.execute(select(User).where(User.email == email))).scalar_one()
            assert user.wallet_address is not None
            return user.id, user.wallet_address

    return falcon.util.async_to_sync(read)


def _publish_course(database: Database, instructor_id: uuid.UUID, title: str) -> uuid.UUID:
    course_id = uuid.uuid4()

    async def insert() -> None:
        async with database.session() as session:
            session.add(
                Course(
                    id=course_id,
                    title=title,
                    description="Descrição suficientemente longa para o curso.",
                    instructor_id=instructor_id,
                    workload_hours=10,
                    access_types=["open"],
                    status=CourseStatus.PUBLISHED,
                )
            )

    falcon.util.async_to_sync(insert)
    return course_id


def _send_event(
    database: Database,
    *,
    sender: tuple[uuid.UUID, str],
    recipient: tuple[uuid.UUID, str],
    tokens: int,
    days_ago: int,
    sentiment: Sentiment = Sentiment.POSITIVE,
    course_id: uuid.UUID | None = None,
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
                    message="Obrigada pela ajuda!",
                    sentiment=sentiment.value,
                    occurred_at=datetime.now(UTC) - timedelta(days=days_ago),
                    course_id=str(course_id) if course_id else None,
                )
            )

    falcon.util.async_to_sync(seed)


def test_only_administrators_reach_the_admin_endpoints(
    client: testing.TestClient, as_member: Callable[..., Headers], database: Database
) -> None:
    student = _signed_in(
        client, as_member, database, email="aluna@example.org", role=UserRole.STUDENT
    )
    target_id, _ = _member(database, "aluna@example.org")

    assert client.simulate_get("/admin/users", headers=student).status_code == 403
    assert client.simulate_get("/admin/community", headers=student).status_code == 403
    change = client.simulate_put(
        f"/admin/users/{target_id}/role", headers=student, body=json.dumps({"role": "admin"})
    )
    assert change.status_code == 403
    assert client.simulate_get("/admin/users").status_code == 401


def test_users_list_carries_balance_and_the_last_30_days_of_sending(
    client: testing.TestClient,
    as_member: Callable[..., Headers],
    database: Database,
    peacecoin: FakePeaceCoin,
) -> None:
    admin = _signed_in(client, as_member, database, email="adm@example.org", role=UserRole.ADMIN)
    _signed_in(client, as_member, database, email="aluna@example.org", role=UserRole.STUDENT)
    _signed_in(client, as_member, database, email="novo@example.org", role=None)
    admin_member, student_member = (
        _member(database, "adm@example.org"),
        _member(database, "aluna@example.org"),
    )
    peacecoin.credit(student_member[1], to_wei(50))
    _send_event(database, sender=student_member, recipient=admin_member, tokens=10, days_ago=3)
    _send_event(database, sender=student_member, recipient=admin_member, tokens=100, days_ago=90)

    result = client.simulate_get("/admin/users", headers=admin)

    assert result.status_code == 200, result.json
    by_email = {row["email"]: row for row in result.json}
    assert set(by_email) == {"adm@example.org", "aluna@example.org"}
    assert by_email["aluna@example.org"]["role"] == "student"
    assert by_email["aluna@example.org"]["tokenBalance"] == 50
    assert by_email["aluna@example.org"]["sent30d"] == 10
    assert by_email["adm@example.org"]["sent30d"] == 0
    assert by_email["adm@example.org"]["joinedAt"]


def test_community_analysis_summarises_the_last_30_days(
    client: testing.TestClient,
    as_member: Callable[..., Headers],
    database: Database,
    peacecoin: FakePeaceCoin,
) -> None:
    admin = _signed_in(client, as_member, database, email="adm@example.org", role=UserRole.ADMIN)
    _signed_in(client, as_member, database, email="aluna@example.org", role=UserRole.STUDENT)
    _signed_in(client, as_member, database, email="novo@example.org", role=None)
    admin_member = _member(database, "adm@example.org")
    student_member = _member(database, "aluna@example.org")
    newcomer = _member(database, "novo@example.org")
    peacecoin.credit(student_member[1], to_wei(200))
    peacecoin.credit(newcomer[1], to_wei(30))
    course_id = _publish_course(database, admin_member[0], "Curso que circula")
    _send_event(
        database,
        sender=student_member,
        recipient=admin_member,
        tokens=40,
        days_ago=2,
        course_id=course_id,
    )
    _send_event(
        database,
        sender=student_member,
        recipient=admin_member,
        tokens=10,
        days_ago=5,
        sentiment=Sentiment.NEGATIVE,
    )
    _send_event(database, sender=student_member, recipient=admin_member, tokens=999, days_ago=60)

    result = client.simulate_get("/admin/community", headers=admin)

    assert result.status_code == 200, result.json
    body = result.json
    assert body["tokensCirculated"] == 50
    assert body["totalSupply"] == 230
    assert body["sentimentCounts"] == {"positive": 1, "neutral": 0, "negative": 1}
    assert len(body["members"]) == 3
    student = next(row for row in body["members"] if row["balance"] == 200)
    assert student["sent"] == 50
    assert body["courses"] == [
        {"courseId": str(course_id), "title": "Curso que circula", "tokensCirculated": 40}
    ]
    assert body["periodStart"] < body["periodEnd"]


def test_an_administrator_changes_a_role_and_the_list_reflects_it(
    client: testing.TestClient, as_member: Callable[..., Headers], database: Database
) -> None:
    admin = _signed_in(client, as_member, database, email="adm@example.org", role=UserRole.ADMIN)
    _signed_in(client, as_member, database, email="aluna@example.org", role=UserRole.STUDENT)
    target_id, _ = _member(database, "aluna@example.org")

    result = client.simulate_put(
        f"/admin/users/{target_id}/role", headers=admin, body=json.dumps({"role": "teacher"})
    )

    assert result.status_code == 200, result.json
    assert result.json == {"id": str(target_id), "role": "teacher"}
    roles = {
        row["email"]: row["role"] for row in client.simulate_get("/admin/users", headers=admin).json
    }
    assert roles["aluna@example.org"] == "teacher"


def test_role_changes_refuse_the_cases_the_screen_already_blocks(
    client: testing.TestClient, as_member: Callable[..., Headers], database: Database
) -> None:
    admin = _signed_in(client, as_member, database, email="adm@example.org", role=UserRole.ADMIN)
    _signed_in(client, as_member, database, email="aluna@example.org", role=UserRole.STUDENT)
    own_id, _ = _member(database, "adm@example.org")
    student_id, _ = _member(database, "aluna@example.org")

    def put(target: uuid.UUID | str, role: str) -> testing.Result:
        return client.simulate_put(
            f"/admin/users/{target}/role", headers=admin, body=json.dumps({"role": role})
        )

    same = put(student_id, "student")
    assert (same.status_code, same.json["type"].rsplit("/", 1)[1]) == (409, "role_unchanged")
    myself = put(own_id, "student")
    assert (myself.status_code, myself.json["type"].rsplit("/", 1)[1]) == (403, "self_role_change")
    assert put(uuid.uuid4(), "teacher").status_code == 404
    assert put("not-a-uuid", "teacher").status_code == 422
    assert put(student_id, "emperor").status_code == 422
