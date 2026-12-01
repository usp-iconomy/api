"""C10 — the six Fase C flows, end to end through the HTTP API.

Each test walks one of the flows in FASE_C_CURSOS.md §C10 using the real
endpoints and the fake adapter. Where a step belongs to the worker or the
indexer (an on-chain confirmation, a circulation event landing in the
read-model), the test performs exactly the write that component would make,
and nothing more — so the flow is exercised, not simulated away.
"""

import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import falcon.util
import pytest
from falcon import testing
from sqlalchemy import select

from iconomy.accounts.models import User, UserRole
from iconomy.achievements.models import SoulToken
from iconomy.circulation.models import CirculationEvent, Sentiment
from iconomy.core.db import Database
from iconomy.courses.completion import CompletionChecker
from iconomy.distribution_codes.models import DistributionCode, DistributionCodeStatus
from iconomy.enrollments.models import Enrollment, EnrollmentStatus
from iconomy.indexer.models import OnchainIntent, OnchainIntentKind

if TYPE_CHECKING:
    from iconomy.peacecoin.fake import FakePeaceCoin

# ── Helpers ───────────────────────────────────────────────────────────────────


def _member(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
    *,
    email: str,
    role: UserRole,
) -> dict[str, str]:
    """Sign in once (which provisions the user and its wallet), then set the role."""
    headers = as_member(subject=f"c10-{email}", email=email)
    assert client.simulate_get("/auth/me", headers=headers).status_code == 200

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


def _create_course(
    client: testing.TestClient, headers: dict[str, str], **fields: Any
) -> testing.Result:
    body: dict[str, Any] = {
        "title": "Economia Simbólica 101",
        "description": "Introdução à economia simbólica e à circulação de saberes.",
        "workloadHours": 40,
        "accessTypes": ["open"],
    }
    body.update(fields)
    return client.simulate_post("/courses", headers=headers, body=json.dumps(body))


def _submit(client: testing.TestClient, headers: dict[str, str], course_id: str) -> testing.Result:
    return client.simulate_post(f"/courses/{course_id}/submit", headers=headers)


def _review(
    client: testing.TestClient, headers: dict[str, str], course_id: str, **decision: Any
) -> testing.Result:
    return client.simulate_post(
        f"/courses/{course_id}/review", headers=headers, body=json.dumps(decision)
    )


def _enroll(
    client: testing.TestClient,
    headers: dict[str, str],
    course_id: str,
    access_type: str,
    **extra: Any,
) -> testing.Result:
    body: dict[str, Any] = {"accessType": access_type}
    body.update(extra)
    return client.simulate_post(
        f"/courses/{course_id}/enroll", headers=headers, body=json.dumps(body)
    )


def _publish(
    client: testing.TestClient,
    teacher: dict[str, str],
    admin: dict[str, str],
    **fields: Any,
) -> str:
    """Flow 1 in one call, for the flows that start from a published course."""
    created = _create_course(client, teacher, **fields)
    assert created.status_code == 201, created.json
    course_id = str(created.json["id"])
    assert _submit(client, teacher, course_id).status_code == 200
    assert _review(client, admin, course_id, kind="approve").status_code == 200
    return course_id


def _seed_circulation(
    database: Database, user_id: uuid.UUID, wallet: str, *, tokens: int, count: int = 1
) -> None:
    """What the indexer writes when it sees TokensSentWithMessage.

    Stamped now, not in the past: the completion check only counts sends made
    after the member enrolled.
    """

    async def insert() -> None:
        async with database.session() as session:
            for index in range(count):
                session.add(
                    CirculationEvent(
                        tx_hash="0x" + uuid.uuid4().hex.ljust(64, "0")[:64],
                        block_number=100 + index,
                        log_index=index,
                        sender_address=wallet,
                        recipient_address="0x" + "9" * 40,
                        sender_user_id=user_id,
                        amount=tokens * 10**18,
                        bonus=0,
                        message="mensagem longa o bastante para passar",
                        sentiment=Sentiment.NEUTRAL.value,
                        occurred_at=datetime.now(UTC),
                    )
                )

    falcon.util.async_to_sync(insert)


def _activate_codes(database: Database) -> list[DistributionCode]:
    """What the indexer does on DistributionCodeCreated: pending → active."""

    async def run() -> list[DistributionCode]:
        async with database.session() as session:
            codes = list((await session.execute(select(DistributionCode))).scalars().all())
            for index, code in enumerate(codes):
                code.status = DistributionCodeStatus.ACTIVE
                code.onchain_code_id = index + 1
            await session.flush()
            session.expunge_all()
            return codes

    return falcon.util.async_to_sync(run)


def _grant_sbt(database: Database, user_id: uuid.UUID, wallet: str, course_id: str) -> None:
    """What the indexer writes when it sees SBTIssued."""

    async def insert() -> None:
        async with database.session() as session:
            session.add(
                SoulToken(
                    sbt_id=int(uuid.uuid4().int % 1_000_000),
                    holder_address=wallet,
                    holder_user_id=user_id,
                    course_id=course_id,
                    course_title="Pré-requisito",
                    token_metadata="{}",
                    has_gps=False,
                    issued_at=datetime.now(UTC),
                )
            )

    falcon.util.async_to_sync(insert)


def _enrollment(database: Database, user_id: uuid.UUID, course_id: str) -> Enrollment:
    async def read() -> Enrollment:
        async with database.session() as session:
            row = (
                await session.execute(
                    select(Enrollment).where(
                        Enrollment.user_id == user_id,
                        Enrollment.course_id == uuid.UUID(course_id),
                    )
                )
            ).scalar_one()
            session.expunge(row)
            return row

    return falcon.util.async_to_sync(read)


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


@pytest.fixture
def teacher(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> dict[str, str]:
    return _member(client, as_member, database, email="docente@usp.br", role=UserRole.TEACHER)


@pytest.fixture
def admin(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> dict[str, str]:
    return _member(client, as_member, database, email="admin@usp.br", role=UserRole.ADMIN)


@pytest.fixture
def student(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> dict[str, str]:
    return _member(client, as_member, database, email="aluno@example.org", role=UserRole.STUDENT)


# ── Flow 1: creation and publication ─────────────────────────────────────────


def test_flow_1_teacher_creates_and_admin_publishes(
    client: testing.TestClient,
    database: Database,
    teacher: dict[str, str],
    admin: dict[str, str],
    student: dict[str, str],
) -> None:
    created = _create_course(
        client,
        teacher,
        accessTypes=["open", "circulation"],
        minCirculation=50,
        issuesSbt=True,
        minTokenSends=3,
    )
    assert created.status_code == 201, created.json
    course_id = str(created.json["id"])

    # A draft is nobody's business but its author's.
    assert course_id not in [
        c["id"] for c in client.simulate_get("/courses", headers=student).json["courses"]
    ]
    mine = client.simulate_get("/courses/mine", headers=teacher)
    assert mine.status_code == 200
    assert [c["status"] for c in mine.json] == ["draft"]

    assert _submit(client, teacher, course_id).status_code == 200

    queue = client.simulate_get("/courses/submissions", headers=admin)
    assert queue.status_code == 200
    assert [s["course"]["id"] for s in queue.json] == [course_id]
    assert queue.json[0]["status"] == "pending_review"

    approved = _review(client, admin, course_id, kind="approve")
    assert approved.status_code == 200
    assert approved.json["status"] == "published"

    catalog = client.simulate_get("/courses", headers=student)
    published = [c for c in catalog.json["courses"] if c["id"] == course_id]
    assert len(published) == 1
    assert published[0]["minCirculation"] == 50
    assert published[0]["instructor"] == "Membro de Teste"


def test_flow_1_changes_requested_returns_the_course_to_its_author(
    client: testing.TestClient,
    teacher: dict[str, str],
    admin: dict[str, str],
) -> None:
    created = _create_course(client, teacher)
    course_id = str(created.json["id"])
    _submit(client, teacher, course_id)

    short = _review(client, admin, course_id, kind="request_changes", note="curto")
    assert short.status_code == 422

    sent_back = _review(
        client, admin, course_id, kind="request_changes", note="Detalhe melhor o módulo 3."
    )
    assert sent_back.status_code == 200
    assert sent_back.json["status"] == "changes_requested"

    mine = client.simulate_get("/courses/mine", headers=teacher).json
    assert mine[0]["status"] == "changes_requested"
    assert mine[0]["lastNote"] == "Detalhe melhor o módulo 3."

    # The author can send it back in, which is what the drafts screen offers.
    assert _submit(client, teacher, course_id).status_code == 200
    assert (
        client.simulate_get("/courses/mine", headers=teacher).json[0]["status"] == "pending_review"
    )


def test_flow_1_only_teachers_create_and_only_admins_review(
    client: testing.TestClient,
    teacher: dict[str, str],
    student: dict[str, str],
) -> None:
    assert _create_course(client, student).status_code == 403

    course_id = str(_create_course(client, teacher).json["id"])
    _submit(client, teacher, course_id)
    assert _review(client, teacher, course_id, kind="approve").status_code == 403
    assert client.simulate_get("/courses/submissions", headers=student).status_code == 403


# ── Flow 2: Tipo 1, open ─────────────────────────────────────────────────────


def test_flow_2_open_enrolment_needs_no_criterion(
    client: testing.TestClient,
    database: Database,
    teacher: dict[str, str],
    admin: dict[str, str],
    student: dict[str, str],
) -> None:
    course_id = _publish(client, teacher, admin, accessTypes=["open"])

    result = _enroll(client, student, course_id, "open")
    assert result.status_code == 200, result.json
    assert result.json["status"] == "enrolled"

    catalog = client.simulate_get("/courses", headers=student).json
    assert course_id in catalog["enrolledCourseIds"]
    assert _enroll(client, student, course_id, "open").status_code == 409


def test_flow_2_an_access_type_the_course_does_not_offer_is_refused(
    client: testing.TestClient,
    teacher: dict[str, str],
    admin: dict[str, str],
    student: dict[str, str],
) -> None:
    course_id = _publish(client, teacher, admin, accessTypes=["open"])
    assert _enroll(client, student, course_id, "circulation").status_code == 422


# ── Flow 3: Tipo 2, circulation (RN-03) ──────────────────────────────────────


def test_flow_3_circulation_enrolment_reads_the_sliding_window(
    client: testing.TestClient,
    database: Database,
    teacher: dict[str, str],
    admin: dict[str, str],
    student: dict[str, str],
) -> None:
    course_id = _publish(client, teacher, admin, accessTypes=["circulation"], minCirculation=50)
    user_id, wallet = _user(database, "aluno@example.org")

    # Below the threshold: refused, and told by how much.
    _seed_circulation(database, user_id, wallet, tokens=10)
    refused = _enroll(client, student, course_id, "circulation")
    assert refused.status_code == 403, refused.json
    assert refused.json["context"] == {"circulated": 10, "required": 50}

    # RN-03 counts what was sent, so more sends cross the line.
    _seed_circulation(database, user_id, wallet, tokens=20, count=2)
    accepted = _enroll(client, student, course_id, "circulation")
    assert accepted.status_code == 200, accepted.json

    # The criterion is recorded as it stood at enrolment.
    enrollment = _enrollment(database, user_id, course_id)
    assert enrollment.circulation_at_enroll == 50 * 10**18


def test_flow_3_an_old_send_falls_out_of_the_thirty_day_window(
    client: testing.TestClient,
    database: Database,
    teacher: dict[str, str],
    admin: dict[str, str],
    student: dict[str, str],
) -> None:
    course_id = _publish(client, teacher, admin, accessTypes=["circulation"], minCirculation=50)
    user_id, wallet = _user(database, "aluno@example.org")

    async def insert_old() -> None:
        async with database.session() as session:
            session.add(
                CirculationEvent(
                    tx_hash="0x" + uuid.uuid4().hex.ljust(64, "0")[:64],
                    block_number=1,
                    log_index=0,
                    sender_address=wallet,
                    recipient_address="0x" + "9" * 40,
                    sender_user_id=user_id,
                    amount=500 * 10**18,
                    bonus=0,
                    message="envio antigo o bastante",
                    sentiment=Sentiment.NEUTRAL.value,
                    occurred_at=datetime.now(UTC) - timedelta(days=45),
                )
            )

    falcon.util.async_to_sync(insert_old)

    refused = _enroll(client, student, course_id, "circulation")
    assert refused.status_code == 403
    assert refused.json["context"]["circulated"] == 0


# ── Flow 4: Tipo 3, distribution code ────────────────────────────────────────


def test_flow_4_publishing_generates_a_code_that_enrols_once_active(
    client: testing.TestClient,
    database: Database,
    teacher: dict[str, str],
    admin: dict[str, str],
    student: dict[str, str],
) -> None:
    course_id = _publish(client, teacher, admin, accessTypes=["distribution_code"])

    # Approval queues createDistributionCode and stores the code as pending.
    assert len(_intents(database, OnchainIntentKind.CREATE_DISTRIBUTION_CODE)) == 1

    async def read_codes() -> list[tuple[str, str, str]]:
        async with database.session() as session:
            rows = (await session.execute(select(DistributionCode))).scalars().all()
            return [(c.plain_code, c.status, c.course_id or "") for c in rows]

    codes = falcon.util.async_to_sync(read_codes)
    assert len(codes) == 1
    plain_code, status, code_course = codes[0]
    assert status == DistributionCodeStatus.PENDING
    assert code_course == course_id

    # While the chain has not confirmed it, redeeming is refused rather than reverted.
    too_early = _enroll(
        client, student, course_id, "distribution_code", distributionCode=plain_code
    )
    assert too_early.status_code == 422
    assert "not active yet" in too_early.json["detail"]

    _activate_codes(database)

    accepted = _enroll(client, student, course_id, "distribution_code", distributionCode=plain_code)
    assert accepted.status_code == 200, accepted.json
    # The tokens arrive asynchronously, so the member gets an intent to follow.
    assert accepted.json["intentId"] is not None
    assert len(_intents(database, OnchainIntentKind.REDEEM_DISTRIBUTION_CODE)) == 1


def test_flow_4_a_wrong_expired_or_exhausted_code_is_refused(
    client: testing.TestClient,
    database: Database,
    teacher: dict[str, str],
    admin: dict[str, str],
    student: dict[str, str],
) -> None:
    course_id = _publish(client, teacher, admin, accessTypes=["distribution_code"])
    codes = _activate_codes(database)
    plain_code = codes[0].plain_code

    assert (
        _enroll(
            client, student, course_id, "distribution_code", distributionCode="UAIF-NOPE"
        ).status_code
        == 422
    )
    assert _enroll(client, student, course_id, "distribution_code").status_code == 422

    async def expire() -> None:
        async with database.session() as session:
            code = (await session.execute(select(DistributionCode))).scalar_one()
            code.valid_until = datetime.now(UTC) - timedelta(days=1)

    falcon.util.async_to_sync(expire)
    expired = _enroll(client, student, course_id, "distribution_code", distributionCode=plain_code)
    assert expired.status_code == 422
    assert "expired" in expired.json["detail"]

    async def exhaust() -> None:
        async with database.session() as session:
            code = (await session.execute(select(DistributionCode))).scalar_one()
            code.valid_until = datetime.now(UTC) + timedelta(days=1)
            code.redemptions_used = code.max_redeems

    falcon.util.async_to_sync(exhaust)
    exhausted = _enroll(
        client, student, course_id, "distribution_code", distributionCode=plain_code
    )
    assert exhausted.status_code == 422
    assert "limit" in exhausted.json["detail"]


# ── Flow 5: Tipo 4, SBT prerequisite (RN-08) ─────────────────────────────────


def test_flow_5_the_token_alma_gate_is_the_only_way_in(
    client: testing.TestClient,
    database: Database,
    teacher: dict[str, str],
    admin: dict[str, str],
    student: dict[str, str],
) -> None:
    prerequisite_id = _publish(
        client, teacher, admin, title="Curso A", accessTypes=["open"], issuesSbt=True
    )
    advanced_id = _publish(
        client,
        teacher,
        admin,
        title="Curso B",
        accessTypes=["sbt"],
        prerequisiteCourseId=prerequisite_id,
    )

    # The catalogue names the gate, so the member sees it before trying.
    catalog = client.simulate_get("/courses", headers=student).json["courses"]
    advanced = next(c for c in catalog if c["id"] == advanced_id)
    assert advanced["prerequisiteCourseId"] == prerequisite_id
    assert advanced["prerequisiteTitle"] == "Curso A"

    user_id, wallet = _user(database, "aluno@example.org")

    refused = _enroll(client, student, advanced_id, "sbt")
    assert refused.status_code == 403, refused.json
    assert refused.json["context"]["prerequisiteTitle"] == "Curso A"
    assert refused.json["context"]["prerequisiteCourseId"] == prerequisite_id

    # RN-08: circulating a great deal does not stand in for the Token Alma.
    _seed_circulation(database, user_id, wallet, tokens=10_000)
    still_refused = _enroll(client, student, advanced_id, "sbt")
    assert still_refused.status_code == 403
    # Nor does the course accept circulation as an alternative route.
    assert _enroll(client, student, advanced_id, "circulation").status_code == 422

    # Completing course A is the only thing that opens course B.
    _grant_sbt(database, user_id, wallet, prerequisite_id)
    accepted = _enroll(client, student, advanced_id, "sbt")
    assert accepted.status_code == 200, accepted.json


# ── Flow 6: completion and automatic SBT issuance (RF-05) ────────────────────


def test_flow_6_meeting_the_criterion_queues_the_token_alma(
    client: testing.TestClient,
    database: Database,
    teacher: dict[str, str],
    admin: dict[str, str],
    student: dict[str, str],
) -> None:
    course_id = _publish(
        client, teacher, admin, accessTypes=["open"], issuesSbt=True, minTokenSends=3
    )
    assert _enroll(client, student, course_id, "open").status_code == 200
    user_id, wallet = _user(database, "aluno@example.org")

    checker = CompletionChecker(database)

    # Two sends is short of the three the course asks for.
    _seed_circulation(database, user_id, wallet, tokens=5, count=2)
    assert falcon.util.async_to_sync(checker.check_all) == 0
    assert _enrollment(database, user_id, course_id).status == EnrollmentStatus.ACTIVE

    _seed_circulation(database, user_id, wallet, tokens=5)
    assert falcon.util.async_to_sync(checker.check_all) == 1

    intents = _intents(database, OnchainIntentKind.ISSUE_SBT)
    assert len(intents) == 1
    assert intents[0].payload["to"] == wallet
    assert intents[0].payload["course_id"] == course_id
    assert intents[0].idempotency_key == f"sbt:{user_id}:{course_id}"
    assert _enrollment(database, user_id, course_id).status == EnrollmentStatus.COMPLETING

    # A second pass must not queue a second Token Alma for the same course.
    assert falcon.util.async_to_sync(checker.check_all) == 0
    assert len(_intents(database, OnchainIntentKind.ISSUE_SBT)) == 1


def test_flow_6_the_issued_token_alma_reaches_the_member(
    client: testing.TestClient,
    database: Database,
    teacher: dict[str, str],
    admin: dict[str, str],
    student: dict[str, str],
) -> None:
    course_id = _publish(
        client, teacher, admin, accessTypes=["open"], issuesSbt=True, minTokenSends=1
    )
    _enroll(client, student, course_id, "open")
    user_id, wallet = _user(database, "aluno@example.org")

    assert client.simulate_get("/achievements", headers=student).json == []

    # Once the indexer has seen SBTIssued, the achievement is the member's.
    _grant_sbt(database, user_id, wallet, course_id)
    achievements = client.simulate_get("/achievements", headers=student)
    assert achievements.status_code == 200
    assert len(achievements.json) == 1
    assert achievements.json[0]["courseId"] == course_id
    assert achievements.json[0]["hasGps"] is False


def test_flow_6_a_course_with_no_criteria_never_auto_completes(
    client: testing.TestClient,
    database: Database,
    teacher: dict[str, str],
    admin: dict[str, str],
    student: dict[str, str],
) -> None:
    """A course that issues a Token Alma but configures no criterion needs a
    human decision; the cron must not hand one out on its own."""
    course_id = _publish(client, teacher, admin, accessTypes=["open"], issuesSbt=True)
    _enroll(client, student, course_id, "open")
    user_id, wallet = _user(database, "aluno@example.org")
    _seed_circulation(database, user_id, wallet, tokens=5, count=10)

    assert falcon.util.async_to_sync(CompletionChecker(database).check_all) == 0
    assert _intents(database, OnchainIntentKind.ISSUE_SBT) == []


def test_flow_6_a_course_without_a_token_alma_is_left_alone(
    client: testing.TestClient,
    database: Database,
    teacher: dict[str, str],
    admin: dict[str, str],
    student: dict[str, str],
) -> None:
    course_id = _publish(client, teacher, admin, accessTypes=["open"], issuesSbt=False)
    _enroll(client, student, course_id, "open")
    user_id, wallet = _user(database, "aluno@example.org")
    _seed_circulation(database, user_id, wallet, tokens=5, count=5)

    assert falcon.util.async_to_sync(CompletionChecker(database).check_all) == 0


# ── The course a member is enrolled in can name itself in the feed ───────────


def test_sending_inside_a_course_tags_the_circulation_intent(
    client: testing.TestClient,
    database: Database,
    peacecoin: "FakePeaceCoin",
    teacher: dict[str, str],
    admin: dict[str, str],
    student: dict[str, str],
) -> None:
    """C6.4 — the courseId the form sends is what lets the indexer fill
    circulation_events.course_id, so the feed can name the course."""
    course_id = _publish(client, teacher, admin, accessTypes=["open"])
    _enroll(client, student, course_id, "open")
    teacher_id, _ = _user(database, "docente@usp.br")
    _, student_wallet = _user(database, "aluno@example.org")
    peacecoin.credit(student_wallet, 100 * 10**18)

    sent = client.simulate_post(
        "/circulation/send",
        headers=student,
        body=json.dumps(
            {
                "toMemberId": str(teacher_id),
                "amount": 1,
                "message": "Obrigada pela facilitação de hoje!",
                "courseId": course_id,
            }
        ),
    )
    assert sent.status_code == 202, sent.json

    intents = _intents(database, OnchainIntentKind.SEND_WITH_MESSAGE)
    assert len(intents) == 1
    assert intents[0].payload["course_id"] == course_id
