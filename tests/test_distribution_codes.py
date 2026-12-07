"""Scholarship codes: admins issue them, members redeem them (RF-09)."""

import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import falcon.util
from falcon import testing
from sqlalchemy import select

from iconomy.accounts.models import User, UserRole
from iconomy.core.db import Database
from iconomy.courses.models import Course, CourseStatus
from iconomy.distribution_codes.models import DistributionCode, DistributionCodeStatus
from iconomy.enrollments.models import Enrollment
from iconomy.indexer.models import OnchainIntent, OnchainIntentKind, OnchainIntentStatus
from iconomy.indexer.service import ChainIndexer, DistributionCodeCreatedEventData

Headers = dict[str, str]
TOKEN = "0xeCc07c56B92eb6FcF1Fe276d306D236285721F5B"


def _signed_in(
    client: testing.TestClient,
    as_member: Callable[..., Headers],
    database: Database,
    *,
    email: str,
    role: UserRole,
) -> Headers:
    headers = as_member(subject=f"sub-{email}", email=email)
    assert client.simulate_get("/auth/me", headers=headers).status_code == 200

    async def assign() -> None:
        async with database.session() as session:
            user = (await session.execute(select(User).where(User.email == email))).scalar_one()
            user.role = role

    falcon.util.async_to_sync(assign)
    return headers


def _publish_course(database: Database, *, access_types: list[str], title: str = "Curso") -> str:
    course_id = uuid.uuid4()

    async def insert() -> None:
        async with database.session() as session:
            instructor = (await session.execute(select(User).limit(1))).scalar_one()
            session.add(
                Course(
                    id=course_id,
                    title=title,
                    description="Descrição suficientemente longa para o curso.",
                    instructor_id=instructor.id,
                    workload_hours=10,
                    access_types=access_types,
                    status=CourseStatus.PUBLISHED,
                    published_at=datetime.now(UTC),
                )
            )

    falcon.util.async_to_sync(insert)
    return str(course_id)


def _new_code(**overrides: Any) -> str:
    now = datetime.now(UTC)
    body: dict[str, Any] = {
        "name": "Turma piloto",
        "tokensPerRedemption": 200,
        "maxRedemptions": 5,
        "validFrom": (now - timedelta(days=1)).isoformat(),
        "validUntil": (now + timedelta(days=30)).isoformat(),
    }
    body.update(overrides)
    return json.dumps(body)


def _activate(database: Database, plain_code: str, onchain_id: int = 1) -> None:
    """What the indexer does on DistributionCodeCreated."""

    async def run() -> None:
        async with database.session() as session:
            code = (
                await session.execute(
                    select(DistributionCode).where(DistributionCode.plain_code == plain_code)
                )
            ).scalar_one()
            code.status = DistributionCodeStatus.ACTIVE
            code.onchain_code_id = onchain_id

    falcon.util.async_to_sync(run)


def _redeem(client: testing.TestClient, headers: Headers, code: str) -> testing.Result:
    return client.simulate_post(
        "/distribution-codes/redeem", headers=headers, body=json.dumps({"code": code})
    )


def _intents(database: Database, kind: OnchainIntentKind) -> list[OnchainIntent]:
    async def read() -> list[OnchainIntent]:
        async with database.session() as session:
            rows = list(
                (await session.execute(select(OnchainIntent).where(OnchainIntent.kind == kind)))
                .scalars()
                .all()
            )
            session.expunge_all()
            return rows

    return falcon.util.async_to_sync(read)


def _error_code(result: testing.Result) -> str:
    return str(result.json["type"]).rsplit("/", 1)[1]


def test_only_administrators_manage_codes(
    client: testing.TestClient, as_member: Callable[..., Headers], database: Database
) -> None:
    student = _signed_in(
        client, as_member, database, email="aluna@example.org", role=UserRole.STUDENT
    )

    assert client.simulate_get("/admin/distribution-codes", headers=student).status_code == 403
    created = client.simulate_post("/admin/distribution-codes", headers=student, body=_new_code())
    assert created.status_code == 403
    assert client.simulate_get("/admin/distribution-codes").status_code == 401
    assert client.simulate_post("/distribution-codes/redeem").status_code == 401


def test_admin_issues_a_code_that_waits_for_the_chain(
    client: testing.TestClient, as_member: Callable[..., Headers], database: Database
) -> None:
    admin = _signed_in(client, as_member, database, email="adm@example.org", role=UserRole.ADMIN)

    created = client.simulate_post("/admin/distribution-codes", headers=admin, body=_new_code())

    assert created.status_code == 201, created.json
    assert created.json["name"] == "Turma piloto"
    assert created.json["tokensPerRedemption"] == 200
    assert created.json["maxRedemptions"] == 5
    assert created.json["redemptionsUsed"] == 0
    assert created.json["courseId"] is None
    assert created.json["confirmed"] is False
    assert created.json["code"].startswith("UAIF-")

    listed = client.simulate_get("/admin/distribution-codes", headers=admin).json
    assert [row["code"] for row in listed] == [created.json["code"]]
    queued = _intents(database, OnchainIntentKind.CREATE_DISTRIBUTION_CODE)
    assert len(queued) == 1
    assert queued[0].payload["course_id"] == ""
    assert queued[0].payload["tokens_per_redeem"] == str(200 * 10**18)


def test_a_code_can_target_only_a_published_course_that_accepts_codes(
    client: testing.TestClient, as_member: Callable[..., Headers], database: Database
) -> None:
    admin = _signed_in(client, as_member, database, email="adm@example.org", role=UserRole.ADMIN)
    open_only = _publish_course(database, access_types=["open"])
    scholarship = _publish_course(
        database, access_types=["distribution_code"], title="Curso com bolsa"
    )

    refused = client.simulate_post(
        "/admin/distribution-codes", headers=admin, body=_new_code(courseId=open_only)
    )
    unknown = client.simulate_post(
        "/admin/distribution-codes", headers=admin, body=_new_code(courseId=str(uuid.uuid4()))
    )
    accepted = client.simulate_post(
        "/admin/distribution-codes", headers=admin, body=_new_code(courseId=scholarship)
    )

    assert refused.status_code == 422
    assert unknown.status_code == 422
    assert accepted.status_code == 201, accepted.json
    assert accepted.json["courseId"] == scholarship


def test_invalid_code_drafts_are_refused(
    client: testing.TestClient, as_member: Callable[..., Headers], database: Database
) -> None:
    admin = _signed_in(client, as_member, database, email="adm@example.org", role=UserRole.ADMIN)
    now = datetime.now(UTC)

    def post(**overrides: Any) -> int:
        result = client.simulate_post(
            "/admin/distribution-codes", headers=admin, body=_new_code(**overrides)
        )
        return int(result.status_code)

    assert post(validUntil=(now - timedelta(days=2)).isoformat()) == 422
    assert post(validFrom=(now + timedelta(days=40)).isoformat()) == 422
    assert post(validFrom="2030-01-01T00:00:00", validUntil="2030-02-01T00:00:00") == 422
    assert post(tokensPerRedemption=0) == 422
    assert post(maxRedemptions=-1) == 422
    assert post(name="   ") == 422


def test_a_member_redeems_a_code_and_the_tokens_are_queued(
    client: testing.TestClient, as_member: Callable[..., Headers], database: Database
) -> None:
    admin = _signed_in(client, as_member, database, email="adm@example.org", role=UserRole.ADMIN)
    student = _signed_in(
        client, as_member, database, email="aluna@example.org", role=UserRole.STUDENT
    )
    code = client.simulate_post("/admin/distribution-codes", headers=admin, body=_new_code()).json[
        "code"
    ]
    _activate(database, code)

    result = _redeem(client, student, code.lower())

    assert result.status_code == 200, result.json
    assert result.json["tokens"] == 200
    assert result.json["courseId"] is None
    assert result.json["enrolled"] is False
    queued = _intents(database, OnchainIntentKind.REDEEM_DISTRIBUTION_CODE)
    assert [row.id for row in queued] == [uuid.UUID(result.json["intentId"])]
    assert queued[0].payload["code_id"] == 1
    assert "course_id" not in queued[0].payload

    again = _redeem(client, student, code)
    assert (again.status_code, _error_code(again)) == (422, "validation_error")
    assert len(_intents(database, OnchainIntentKind.REDEEM_DISTRIBUTION_CODE)) == 1


def test_redeeming_a_course_code_also_enrols_the_member(
    client: testing.TestClient, as_member: Callable[..., Headers], database: Database
) -> None:
    admin = _signed_in(client, as_member, database, email="adm@example.org", role=UserRole.ADMIN)
    student = _signed_in(
        client, as_member, database, email="aluna@example.org", role=UserRole.STUDENT
    )
    course_id = _publish_course(
        database, access_types=["distribution_code"], title="Curso com bolsa"
    )
    code = client.simulate_post(
        "/admin/distribution-codes", headers=admin, body=_new_code(courseId=course_id)
    ).json["code"]
    _activate(database, code)

    result = _redeem(client, student, code)

    assert result.status_code == 200, result.json
    assert result.json["courseId"] == course_id
    assert result.json["courseTitle"] == "Curso com bolsa"
    assert result.json["enrolled"] is True
    queued = _intents(database, OnchainIntentKind.REDEEM_DISTRIBUTION_CODE)
    assert queued[0].payload["course_id"] == course_id

    async def enrolments() -> int:
        async with database.session() as session:
            rows = (await session.execute(select(Enrollment))).scalars().all()
            return len(list(rows))

    assert falcon.util.async_to_sync(enrolments) == 1


def test_codes_that_cannot_be_redeemed_say_why(
    client: testing.TestClient, as_member: Callable[..., Headers], database: Database
) -> None:
    admin = _signed_in(client, as_member, database, email="adm@example.org", role=UserRole.ADMIN)
    student = _signed_in(
        client, as_member, database, email="aluna@example.org", role=UserRole.STUDENT
    )
    pending = client.simulate_post(
        "/admin/distribution-codes", headers=admin, body=_new_code()
    ).json["code"]
    expired = client.simulate_post(
        "/admin/distribution-codes",
        headers=admin,
        body=_new_code(validUntil=(datetime.now(UTC) + timedelta(seconds=1)).isoformat()),
    ).json["code"]
    _activate(database, expired, onchain_id=2)

    async def age() -> None:
        async with database.session() as session:
            row = (
                await session.execute(
                    select(DistributionCode).where(DistributionCode.plain_code == expired)
                )
            ).scalar_one()
            row.valid_until = datetime.now(UTC) - timedelta(minutes=1)

    falcon.util.async_to_sync(age)

    assert _redeem(client, student, pending).status_code == 422
    assert _redeem(client, student, expired).status_code == 422
    assert _redeem(client, student, "UAIF-NOPE-NOPE").status_code == 422
    assert _intents(database, OnchainIntentKind.REDEEM_DISTRIBUTION_CODE) == []


def test_a_reverted_redemption_can_be_tried_again(
    client: testing.TestClient, as_member: Callable[..., Headers], database: Database
) -> None:
    admin = _signed_in(client, as_member, database, email="adm@example.org", role=UserRole.ADMIN)
    student = _signed_in(
        client, as_member, database, email="aluna@example.org", role=UserRole.STUDENT
    )
    code = client.simulate_post("/admin/distribution-codes", headers=admin, body=_new_code()).json[
        "code"
    ]
    _activate(database, code)
    first = _redeem(client, student, code)

    async def fail() -> None:
        async with database.session() as session:
            intent = await session.get(OnchainIntent, uuid.UUID(first.json["intentId"]))
            assert intent is not None
            intent.status = OnchainIntentStatus.FAILED

    falcon.util.async_to_sync(fail)

    assert _redeem(client, student, code).status_code == 200


def test_the_indexer_activates_a_code_that_has_no_course(
    client: testing.TestClient, as_member: Callable[..., Headers], database: Database
) -> None:
    admin = _signed_in(client, as_member, database, email="adm@example.org", role=UserRole.ADMIN)
    code = client.simulate_post("/admin/distribution-codes", headers=admin, body=_new_code()).json[
        "code"
    ]
    tx_hash = "0x" + "ab" * 32

    async def submit() -> None:
        async with database.session() as session:
            intent = (
                await session.execute(
                    select(OnchainIntent).where(
                        OnchainIntent.kind == OnchainIntentKind.CREATE_DISTRIBUTION_CODE
                    )
                )
            ).scalar_one()
            intent.status = OnchainIntentStatus.SUBMITTED
            intent.tx_hash = tx_hash

    falcon.util.async_to_sync(submit)
    indexer = ChainIndexer(database, rpc_url="http://unused", token_address=TOKEN)
    event = DistributionCodeCreatedEventData(
        tx_hash=tx_hash,
        block_number=10,
        log_index=0,
        code_id=7,
        tokens_per_redeem=200 * 10**18,
        valid_until=int((datetime.now(UTC) + timedelta(days=30)).timestamp()),
    )

    async def run() -> None:
        async with database.session() as session:
            await indexer._apply_distribution_code_created(session, event)

    falcon.util.async_to_sync(run)

    listed = client.simulate_get("/admin/distribution-codes", headers=admin).json
    assert [(row["code"], row["confirmed"]) for row in listed] == [(code, True)]

    async def read() -> int | None:
        async with database.session() as session:
            row = (
                await session.execute(
                    select(DistributionCode).where(DistributionCode.plain_code == code)
                )
            ).scalar_one()
            return row.onchain_code_id

    assert falcon.util.async_to_sync(read) == 7
