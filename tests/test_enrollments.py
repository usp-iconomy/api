"""The four enrolment routes (C2, RF-04) and the adapter methods behind them.

RN-08 gets explicit coverage: the Token Alma gate must not be reachable by
circulating tokens.
"""

import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import falcon.util
import pytest
from falcon import testing
from sqlalchemy import select

from iconomy.accounts.models import User, UserRole
from iconomy.achievements.models import SoulToken
from iconomy.circulation.models import CirculationEvent, Sentiment
from iconomy.core.db import Database
from iconomy.courses.models import Course, CourseStatus
from iconomy.distribution_codes.models import DistributionCode, DistributionCodeStatus
from iconomy.enrollments.models import Enrollment
from iconomy.indexer.models import OnchainIntent, OnchainIntentKind

if TYPE_CHECKING:
    from iconomy.peacecoin.fake import FakePeaceCoin


# ── Fixtures-as-helpers ──


def _signed_in(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], **tok: object
) -> dict[str, str]:
    headers = as_member(**tok)
    assert client.simulate_get("/auth/me", headers=headers).status_code == 200
    return headers


def _member(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
    *,
    subject: str,
    email: str,
    role: UserRole,
) -> dict[str, str]:
    headers = _signed_in(client, as_member, subject=subject, email=email)

    async def assign() -> None:
        async with database.session() as session:
            user = (await session.execute(select(User).where(User.email == email))).scalar_one()
            user.role = role

    falcon.util.async_to_sync(assign)
    return headers


def _user(database: Database, email: str) -> tuple[uuid.UUID, str]:
    async def read() -> tuple[uuid.UUID, str]:
        async with database.session() as session:
            user = (await session.execute(select(User).where(User.email == email))).scalar_one()
            assert user.wallet_address is not None
            return user.id, user.wallet_address

    return falcon.util.async_to_sync(read)


def _publish_course(database: Database, instructor_id: uuid.UUID, **fields: object) -> uuid.UUID:
    """Insert a published course directly — the review flow is C1's concern."""
    course_id = uuid.uuid4()

    async def insert() -> None:
        async with database.session() as session:
            session.add(
                Course(
                    id=course_id,
                    title=str(fields.get("title", "Curso de Teste")),
                    description="Descrição suficientemente longa para o curso.",
                    instructor_id=instructor_id,
                    workload_hours=20,
                    access_types=list(fields.get("access_types", ["open"])),  # type: ignore[arg-type]
                    min_circulation=fields.get("min_circulation"),  # type: ignore[arg-type]
                    prerequisite_course_id=fields.get("prerequisite_course_id"),  # type: ignore[arg-type]
                    issues_sbt=bool(fields.get("issues_sbt", False)),
                    status=CourseStatus.PUBLISHED,
                    published_at=datetime.now(UTC),
                )
            )

    falcon.util.async_to_sync(insert)
    return course_id


def _enroll(
    client: testing.TestClient,
    headers: dict[str, str],
    course_id: uuid.UUID,
    access_type: str,
    **extra: object,
) -> testing.Result:
    body: dict[str, object] = {"accessType": access_type}
    body.update(extra)
    return client.simulate_post(
        f"/courses/{course_id}/enroll", headers=headers, body=json.dumps(body)
    )


def _seed_circulation(database: Database, user_id: uuid.UUID, wallet: str, tokens: int) -> None:
    async def insert() -> None:
        async with database.session() as session:
            session.add(
                CirculationEvent(
                    tx_hash="0x" + uuid.uuid4().hex.ljust(64, "0")[:64],
                    block_number=1,
                    log_index=0,
                    sender_address=wallet,
                    recipient_address="0x" + "9" * 40,
                    sender_user_id=user_id,
                    amount=tokens * 10**18,
                    bonus=0,
                    message="mensagem longa o bastante",
                    sentiment=Sentiment.NEUTRAL.value,
                    occurred_at=datetime.now(UTC) - timedelta(days=2),
                )
            )

    falcon.util.async_to_sync(insert)


# ── Tipo 1: open ──


def test_open_course_enrols_without_checks(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    teacher = _member(
        client, as_member, database, subject="e-t1", email="et1@usp.br", role=UserRole.TEACHER
    )
    assert teacher
    instructor_id, _ = _user(database, "et1@usp.br")
    course_id = _publish_course(database, instructor_id)

    student = _member(
        client, as_member, database, subject="e-s1", email="es1@example.org", role=UserRole.STUDENT
    )
    result = _enroll(client, student, course_id, "open")
    assert result.status_code == 200, result.json
    assert result.json["status"] == "enrolled"
    assert result.json["accessType"] == "open"


def test_enrolling_twice_conflicts(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    _member(client, as_member, database, subject="e-t2", email="et2@usp.br", role=UserRole.TEACHER)
    instructor_id, _ = _user(database, "et2@usp.br")
    course_id = _publish_course(database, instructor_id)
    student = _member(
        client, as_member, database, subject="e-s2", email="es2@example.org", role=UserRole.STUDENT
    )

    assert _enroll(client, student, course_id, "open").status_code == 200
    assert _enroll(client, student, course_id, "open").status_code == 409


def test_enrolling_in_an_unpublished_course_is_404(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    student = _member(
        client, as_member, database, subject="e-s3", email="es3@example.org", role=UserRole.STUDENT
    )
    assert _enroll(client, student, uuid.uuid4(), "open").status_code == 404


def test_access_type_not_offered_is_rejected(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    _member(client, as_member, database, subject="e-t3", email="et3@usp.br", role=UserRole.TEACHER)
    instructor_id, _ = _user(database, "et3@usp.br")
    course_id = _publish_course(database, instructor_id, access_types=["open"])
    student = _member(
        client, as_member, database, subject="e-s4", email="es4@example.org", role=UserRole.STUDENT
    )

    result = _enroll(client, student, course_id, "circulation")
    assert result.status_code == 422
    assert "access type" in result.json["detail"].lower()


# ── Tipo 2: circulation (RN-03) ──


def test_circulation_access_admits_when_threshold_is_met(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    _member(client, as_member, database, subject="e-t4", email="et4@usp.br", role=UserRole.TEACHER)
    instructor_id, _ = _user(database, "et4@usp.br")
    course_id = _publish_course(
        database, instructor_id, access_types=["circulation"], min_circulation=50
    )
    student = _member(
        client, as_member, database, subject="e-s5", email="es5@example.org", role=UserRole.STUDENT
    )
    user_id, wallet = _user(database, "es5@example.org")
    _seed_circulation(database, user_id, wallet, tokens=80)

    result = _enroll(client, student, course_id, "circulation")
    assert result.status_code == 200, result.json

    async def read() -> Enrollment:
        async with database.session() as session:
            return (
                await session.execute(select(Enrollment).where(Enrollment.user_id == user_id))
            ).scalar_one()

    enrollment = falcon.util.async_to_sync(read)
    # The value is recorded so a later change does not invalidate the enrolment.
    assert int(enrollment.circulation_at_enroll or 0) == 80 * 10**18


def test_circulation_access_refuses_below_threshold_with_numbers(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    _member(client, as_member, database, subject="e-t5", email="et5@usp.br", role=UserRole.TEACHER)
    instructor_id, _ = _user(database, "et5@usp.br")
    course_id = _publish_course(
        database, instructor_id, access_types=["circulation"], min_circulation=100
    )
    student = _member(
        client, as_member, database, subject="e-s6", email="es6@example.org", role=UserRole.STUDENT
    )
    user_id, wallet = _user(database, "es6@example.org")
    _seed_circulation(database, user_id, wallet, tokens=30)

    result = _enroll(client, student, course_id, "circulation")
    assert result.status_code == 403
    # The member should learn how far off they are, not just that they failed.
    assert "30" in result.json["detail"]
    assert "100" in result.json["detail"]


def test_circulation_outside_the_window_does_not_count(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    _member(client, as_member, database, subject="e-t6", email="et6@usp.br", role=UserRole.TEACHER)
    instructor_id, _ = _user(database, "et6@usp.br")
    course_id = _publish_course(
        database, instructor_id, access_types=["circulation"], min_circulation=50
    )
    student = _member(
        client, as_member, database, subject="e-s7", email="es7@example.org", role=UserRole.STUDENT
    )
    user_id, wallet = _user(database, "es7@example.org")

    async def seed_old() -> None:
        async with database.session() as session:
            session.add(
                CirculationEvent(
                    tx_hash="0x" + "a" * 64,
                    block_number=1,
                    log_index=0,
                    sender_address=wallet,
                    recipient_address="0x" + "9" * 40,
                    sender_user_id=user_id,
                    amount=500 * 10**18,
                    bonus=0,
                    message="mensagem longa o bastante",
                    sentiment=Sentiment.NEUTRAL.value,
                    occurred_at=datetime.now(UTC) - timedelta(days=45),
                )
            )

    falcon.util.async_to_sync(seed_old)

    # 500 UAIFAI circulated, but 45 days ago — RN-03 counts the sliding window.
    assert _enroll(client, student, course_id, "circulation").status_code == 403


# ── Tipo 3: distribution code ──


def _seed_code(
    database: Database,
    course_id: uuid.UUID,
    creator_id: uuid.UUID,
    *,
    plain_code: str = "UAIF-TEST-CODE",
    status: DistributionCodeStatus = DistributionCodeStatus.ACTIVE,
    onchain_code_id: int | None = 1,
    max_redeems: int = 10,
    redemptions_used: int = 0,
    valid_until: datetime | None = None,
) -> None:
    async def insert() -> None:
        async with database.session() as session:
            session.add(
                DistributionCode(
                    onchain_code_id=onchain_code_id,
                    code_hash="0x" + uuid.uuid4().hex.ljust(64, "0")[:64],
                    plain_code=plain_code,
                    course_id=str(course_id),
                    tokens_per_redeem=100 * 10**18,
                    max_redeems=max_redeems,
                    redemptions_used=redemptions_used,
                    valid_from=datetime.now(UTC) - timedelta(days=1),
                    valid_until=valid_until or (datetime.now(UTC) + timedelta(days=30)),
                    status=status,
                    created_by=creator_id,
                )
            )

    falcon.util.async_to_sync(insert)


def test_distribution_code_enrols_and_queues_the_redemption(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    _member(client, as_member, database, subject="e-t7", email="et7@usp.br", role=UserRole.TEACHER)
    instructor_id, _ = _user(database, "et7@usp.br")
    course_id = _publish_course(database, instructor_id, access_types=["distribution_code"])
    _seed_code(database, course_id, instructor_id)
    student = _member(
        client, as_member, database, subject="e-s8", email="es8@example.org", role=UserRole.STUDENT
    )

    result = _enroll(
        client, student, course_id, "distribution_code", distributionCode="UAIF-TEST-CODE"
    )
    assert result.status_code == 200, result.json
    # Tokens arrive asynchronously, so the UI gets an intent to follow.
    assert result.json["intentId"] is not None

    async def read_intent() -> OnchainIntent:
        async with database.session() as session:
            return (
                await session.execute(
                    select(OnchainIntent).where(
                        OnchainIntent.id == uuid.UUID(result.json["intentId"])
                    )
                )
            ).scalar_one()

    intent = falcon.util.async_to_sync(read_intent)
    assert intent.kind == OnchainIntentKind.REDEEM_DISTRIBUTION_CODE
    assert intent.payload["plain_code"] == "UAIF-TEST-CODE"


def test_distribution_code_requires_a_code(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    _member(client, as_member, database, subject="e-t8", email="et8@usp.br", role=UserRole.TEACHER)
    instructor_id, _ = _user(database, "et8@usp.br")
    course_id = _publish_course(database, instructor_id, access_types=["distribution_code"])
    student = _member(
        client, as_member, database, subject="e-s9", email="es9@example.org", role=UserRole.STUDENT
    )

    assert _enroll(client, student, course_id, "distribution_code").status_code == 422


def test_unknown_distribution_code_is_rejected(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    _member(client, as_member, database, subject="e-t9", email="et9@usp.br", role=UserRole.TEACHER)
    instructor_id, _ = _user(database, "et9@usp.br")
    course_id = _publish_course(database, instructor_id, access_types=["distribution_code"])
    student = _member(
        client,
        as_member,
        database,
        subject="e-s10",
        email="es10@example.org",
        role=UserRole.STUDENT,
    )

    result = _enroll(
        client, student, course_id, "distribution_code", distributionCode="UAIF-XXXX-XXXX"
    )
    assert result.status_code == 422
    assert "invalid" in result.json["detail"].lower()


def test_pending_distribution_code_is_not_redeemable_yet(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    """A code whose on-chain creation has not been indexed cannot be used."""
    _member(
        client, as_member, database, subject="e-t10", email="et10@usp.br", role=UserRole.TEACHER
    )
    instructor_id, _ = _user(database, "et10@usp.br")
    course_id = _publish_course(database, instructor_id, access_types=["distribution_code"])
    _seed_code(
        database,
        course_id,
        instructor_id,
        plain_code="UAIF-PEND-ING0",
        status=DistributionCodeStatus.PENDING,
        onchain_code_id=None,
    )
    student = _member(
        client,
        as_member,
        database,
        subject="e-s11",
        email="es11@example.org",
        role=UserRole.STUDENT,
    )

    result = _enroll(
        client, student, course_id, "distribution_code", distributionCode="UAIF-PEND-ING0"
    )
    assert result.status_code == 422
    assert "not active yet" in result.json["detail"]


def test_expired_distribution_code_is_rejected(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    _member(
        client, as_member, database, subject="e-t11", email="et11@usp.br", role=UserRole.TEACHER
    )
    instructor_id, _ = _user(database, "et11@usp.br")
    course_id = _publish_course(database, instructor_id, access_types=["distribution_code"])
    _seed_code(
        database,
        course_id,
        instructor_id,
        plain_code="UAIF-EXPI-RED0",
        valid_until=datetime.now(UTC) - timedelta(days=1),
    )
    student = _member(
        client,
        as_member,
        database,
        subject="e-s12",
        email="es12@example.org",
        role=UserRole.STUDENT,
    )

    result = _enroll(
        client, student, course_id, "distribution_code", distributionCode="UAIF-EXPI-RED0"
    )
    assert result.status_code == 422
    assert "expired" in result.json["detail"].lower()


def test_exhausted_distribution_code_is_rejected(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    _member(
        client, as_member, database, subject="e-t12", email="et12@usp.br", role=UserRole.TEACHER
    )
    instructor_id, _ = _user(database, "et12@usp.br")
    course_id = _publish_course(database, instructor_id, access_types=["distribution_code"])
    _seed_code(
        database,
        course_id,
        instructor_id,
        plain_code="UAIF-EXHA-UST0",
        max_redeems=5,
        redemptions_used=5,
    )
    student = _member(
        client,
        as_member,
        database,
        subject="e-s13",
        email="es13@example.org",
        role=UserRole.STUDENT,
    )

    result = _enroll(
        client, student, course_id, "distribution_code", distributionCode="UAIF-EXHA-UST0"
    )
    assert result.status_code == 422
    assert "limit" in result.json["detail"].lower()


# ── Tipo 4: prerequisite Token Alma (RN-08) ──


def _seed_sbt(
    database: Database, user_id: uuid.UUID, wallet: str, course_id: uuid.UUID, sbt_id: int
) -> None:
    async def insert() -> None:
        async with database.session() as session:
            session.add(
                SoulToken(
                    sbt_id=sbt_id,
                    holder_address=wallet,
                    holder_user_id=user_id,
                    course_id=str(course_id),
                    course_title="Pré-requisito",
                    token_metadata="{}",
                    issued_at=datetime.now(UTC),
                )
            )

    falcon.util.async_to_sync(insert)


def test_sbt_access_admits_a_holder_of_the_prerequisite(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    _member(
        client, as_member, database, subject="e-t13", email="et13@usp.br", role=UserRole.TEACHER
    )
    instructor_id, _ = _user(database, "et13@usp.br")
    prerequisite_id = _publish_course(
        database, instructor_id, title="Pré-requisito", issues_sbt=True
    )
    course_id = _publish_course(
        database,
        instructor_id,
        title="Avançado",
        access_types=["sbt"],
        prerequisite_course_id=prerequisite_id,
    )
    student = _member(
        client,
        as_member,
        database,
        subject="e-s14",
        email="es14@example.org",
        role=UserRole.STUDENT,
    )
    user_id, wallet = _user(database, "es14@example.org")
    _seed_sbt(database, user_id, wallet, prerequisite_id, sbt_id=42)

    result = _enroll(client, student, course_id, "sbt")
    assert result.status_code == 200, result.json

    async def read() -> Enrollment:
        async with database.session() as session:
            return (
                await session.execute(select(Enrollment).where(Enrollment.course_id == course_id))
            ).scalar_one()

    assert falcon.util.async_to_sync(read).prerequisite_sbt_id == 42


def test_sbt_access_refuses_without_the_prerequisite(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    _member(
        client, as_member, database, subject="e-t14", email="et14@usp.br", role=UserRole.TEACHER
    )
    instructor_id, _ = _user(database, "et14@usp.br")
    prerequisite_id = _publish_course(
        database, instructor_id, title="Economia Simbólica", issues_sbt=True
    )
    course_id = _publish_course(
        database,
        instructor_id,
        title="Avançado",
        access_types=["sbt"],
        prerequisite_course_id=prerequisite_id,
    )
    student = _member(
        client,
        as_member,
        database,
        subject="e-s15",
        email="es15@example.org",
        role=UserRole.STUDENT,
    )

    result = _enroll(client, student, course_id, "sbt")
    assert result.status_code == 403
    assert "Economia Simbólica" in result.json["detail"]


def test_rn08_high_circulation_does_not_bypass_the_token_alma_gate(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    """RN-08. A member who has circulated a fortune but holds no prerequisite
    Token Alma must still be refused, on both the sbt and circulation routes.
    """
    _member(
        client, as_member, database, subject="e-t15", email="et15@usp.br", role=UserRole.TEACHER
    )
    instructor_id, _ = _user(database, "et15@usp.br")
    prerequisite_id = _publish_course(
        database, instructor_id, title="Pré-requisito", issues_sbt=True
    )
    course_id = _publish_course(
        database,
        instructor_id,
        title="Trilha fechada",
        access_types=["sbt"],
        prerequisite_course_id=prerequisite_id,
    )
    student = _member(
        client,
        as_member,
        database,
        subject="e-s16",
        email="es16@example.org",
        role=UserRole.STUDENT,
    )
    user_id, wallet = _user(database, "es16@example.org")
    _seed_circulation(database, user_id, wallet, tokens=10_000)

    # The sbt gate is unmoved by circulation.
    assert _enroll(client, student, course_id, "sbt").status_code == 403
    # And circulation is not even an offered route on this course.
    assert _enroll(client, student, course_id, "circulation").status_code == 422


def test_sbt_access_falls_back_to_the_chain_on_cache_miss(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
    peacecoin: "FakePeaceCoin",
) -> None:
    """A lagging indexer must not block an eligible member: with nothing in
    `soul_tokens`, the registry is consulted directly."""
    _member(
        client, as_member, database, subject="e-t16", email="et16@usp.br", role=UserRole.TEACHER
    )
    instructor_id, _ = _user(database, "et16@usp.br")
    prerequisite_id = _publish_course(
        database, instructor_id, title="Pré-requisito", issues_sbt=True
    )
    course_id = _publish_course(
        database,
        instructor_id,
        title="Avançado",
        access_types=["sbt"],
        prerequisite_course_id=prerequisite_id,
    )
    student = _member(
        client,
        as_member,
        database,
        subject="e-s17",
        email="es17@example.org",
        role=UserRole.STUDENT,
    )
    _, wallet = _user(database, "es17@example.org")

    # On-chain only: no row in soul_tokens.
    falcon.util.async_to_sync(peacecoin.issue_sbt, wallet, str(prerequisite_id), "{}", False)

    assert _enroll(client, student, course_id, "sbt").status_code == 200


def test_enroll_requires_a_token(client: testing.TestClient) -> None:
    assert (
        client.simulate_post(
            f"/courses/{uuid.uuid4()}/enroll", body=json.dumps({"accessType": "open"})
        ).status_code
        == 401
    )


# ── C3: adapter methods ──

pytestmark_async = pytest.mark.asyncio


@pytest.mark.asyncio
async def test_fake_adapter_creates_and_redeems_a_code() -> None:
    from iconomy.peacecoin.fake import FakePeaceCoin as Fake

    adapter = Fake()
    await adapter.create_distribution_code(
        code_hash="0x" + "a" * 64,
        tokens_per_redeem=100,
        max_redeems=2,
        valid_from=0,
        valid_until=2**31,
        course_id="course-1",
    )
    code_id = adapter.code_id_for_course("course-1")
    assert code_id is not None

    redeemer = "0x" + "1" * 40
    await adapter.redeem_distribution_code(code_id, "PLAIN", redeemer)
    assert await adapter.get_balance(redeemer) == 100


@pytest.mark.asyncio
async def test_fake_adapter_enforces_one_redeem_per_address() -> None:
    """Mirrors `hasRedeemed[codeId][msg.sender]` on-chain."""
    from iconomy.peacecoin.fake import FakePeaceCoin as Fake

    adapter = Fake()
    await adapter.create_distribution_code(
        code_hash="0x" + "a" * 64,
        tokens_per_redeem=100,
        max_redeems=10,
        valid_from=0,
        valid_until=2**31,
        course_id="course-2",
    )
    code_id = adapter.code_id_for_course("course-2")
    assert code_id is not None
    redeemer = "0x" + "2" * 40

    await adapter.redeem_distribution_code(code_id, "PLAIN", redeemer)
    with pytest.raises(ValueError, match="exhausted"):
        await adapter.redeem_distribution_code(code_id, "PLAIN", redeemer)


@pytest.mark.asyncio
async def test_fake_adapter_enforces_max_redeems() -> None:
    from iconomy.peacecoin.fake import FakePeaceCoin as Fake

    adapter = Fake()
    await adapter.create_distribution_code(
        code_hash="0x" + "a" * 64,
        tokens_per_redeem=10,
        max_redeems=1,
        valid_from=0,
        valid_until=2**31,
        course_id="course-3",
    )
    code_id = adapter.code_id_for_course("course-3")
    assert code_id is not None

    await adapter.redeem_distribution_code(code_id, "PLAIN", "0x" + "3" * 40)
    with pytest.raises(ValueError, match="exhausted"):
        await adapter.redeem_distribution_code(code_id, "PLAIN", "0x" + "4" * 40)


@pytest.mark.asyncio
async def test_fake_adapter_issues_and_finds_sbts() -> None:
    from iconomy.peacecoin.fake import FakePeaceCoin as Fake

    adapter = Fake()
    holder = "0x" + "5" * 40

    assert await adapter.has_sbt_for_course(holder, "course-4") is False
    await adapter.issue_sbt(holder, "course-4", '{"title":"X"}', True)
    assert await adapter.has_sbt_for_course(holder, "course-4") is True
    # Scoped per course.
    assert await adapter.has_sbt_for_course(holder, "course-5") is False
    assert adapter.sbt_count() == 1


@pytest.mark.asyncio
async def test_signer_owner_account_requires_the_owner_key() -> None:
    from iconomy.peacecoin.signer import InMemoryKeyStore, SignerService

    signer = SignerService(InMemoryKeyStore(), relayer_private_key=None)
    assert signer.has_owner is False
    with pytest.raises(RuntimeError, match="contract owner key"):
        _ = signer.owner_account


@pytest.mark.asyncio
async def test_signer_exposes_a_configured_owner() -> None:
    from iconomy.peacecoin.signer import InMemoryKeyStore, SignerService

    key = bytes.fromhex("4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318")
    signer = SignerService(InMemoryKeyStore(), relayer_private_key=None, owner_private_key=key)
    assert signer.has_owner is True
    assert signer.owner_address is not None
    # Owner and relayer are distinct roles, and here only one is set.
    assert signer.has_relayer is False
