"""Course creation, review flow and catalogue (C1).

Drives the real app so validation, authorisation and persistence are all
exercised through HTTP, the way the front will hit them.
"""

import json
import uuid
from collections.abc import Callable

import falcon.util
from falcon import testing
from sqlalchemy import select

from iconomy.accounts.models import User, UserRole
from iconomy.core.db import Database
from iconomy.courses.models import Course, CourseStatus
from iconomy.distribution_codes.models import DistributionCode, DistributionCodeStatus
from iconomy.indexer.models import OnchainIntent, OnchainIntentKind


def _signed_in(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], **tok: object
) -> dict[str, str]:
    headers = as_member(**tok)
    assert client.simulate_get("/auth/me", headers=headers).status_code == 200
    return headers


def _with_role(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
    *,
    subject: str,
    email: str,
    role: UserRole,
) -> dict[str, str]:
    """Sign a member in and force their role.

    `admin` is deliberately not self-assignable through the API, so the test
    writes it straight to the row rather than pretending the endpoint allows it.
    """
    headers = _signed_in(client, as_member, subject=subject, email=email)

    async def assign() -> None:
        async with database.session() as session:
            user = (await session.execute(select(User).where(User.email == email))).scalar_one()
            user.role = role

    falcon.util.async_to_sync(assign)
    return headers


def _course_body(**overrides: object) -> str:
    body: dict[str, object] = {
        "title": "Economia Simbólica 101",
        "description": "Introdução à economia simbólica e ao reconhecimento.",
        "workloadHours": 40,
        "accessTypes": ["open"],
    }
    body.update(overrides)
    return json.dumps(body)


def _create(
    client: testing.TestClient, headers: dict[str, str], **overrides: object
) -> testing.Result:
    return client.simulate_post("/courses", headers=headers, body=_course_body(**overrides))


# ── Creation (RF-03) ──


def test_teacher_creates_an_open_course(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    headers = _with_role(
        client, as_member, database, subject="t1", email="t1@usp.br", role=UserRole.TEACHER
    )
    result = _create(client, headers)

    assert result.status_code == 201, result.json
    assert result.json["title"] == "Economia Simbólica 101"
    assert result.json["accessTypes"] == ["open"]
    assert result.json["participants"] == 0
    assert result.json["instructor"]


def test_student_cannot_create_a_course(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    headers = _with_role(
        client, as_member, database, subject="s1", email="s1@example.org", role=UserRole.STUDENT
    )
    assert _create(client, headers).status_code == 403


def test_creation_rejects_empty_access_types(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    headers = _with_role(
        client, as_member, database, subject="t2", email="t2@usp.br", role=UserRole.TEACHER
    )
    assert _create(client, headers, accessTypes=[]).status_code == 422


def test_creation_rejects_short_title(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    headers = _with_role(
        client, as_member, database, subject="t3", email="t3@usp.br", role=UserRole.TEACHER
    )
    assert _create(client, headers, title="ab").status_code == 422


def test_creation_rejects_non_positive_workload(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    headers = _with_role(
        client, as_member, database, subject="t4", email="t4@usp.br", role=UserRole.TEACHER
    )
    assert _create(client, headers, workloadHours=0).status_code == 422


def test_circulation_access_requires_min_circulation(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    headers = _with_role(
        client, as_member, database, subject="t5", email="t5@usp.br", role=UserRole.TEACHER
    )
    result = _create(client, headers, accessTypes=["circulation"])
    assert result.status_code == 422
    assert "circulation" in result.json["detail"].lower()


def test_sbt_access_requires_a_prerequisite(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    headers = _with_role(
        client, as_member, database, subject="t6", email="t6@usp.br", role=UserRole.TEACHER
    )
    result = _create(client, headers, accessTypes=["sbt"])
    assert result.status_code == 422
    assert "prerequisite" in result.json["detail"].lower()


def test_sbt_prerequisite_must_exist(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    headers = _with_role(
        client, as_member, database, subject="t7", email="t7@usp.br", role=UserRole.TEACHER
    )
    result = _create(
        client,
        headers,
        accessTypes=["sbt"],
        prerequisiteCourseId=str(uuid.uuid4()),
    )
    assert result.status_code == 422
    assert "does not exist" in result.json["detail"]


def test_sbt_prerequisite_must_issue_a_soul_token(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    headers = _with_role(
        client, as_member, database, subject="t8", email="t8@usp.br", role=UserRole.TEACHER
    )
    # A prerequisite that issues nothing could never open the gate (RN-08).
    plain = _create(client, headers, title="Curso sem Token Alma", issuesSbt=False)
    assert plain.status_code == 201

    result = _create(
        client,
        headers,
        title="Curso com trilha",
        accessTypes=["sbt"],
        prerequisiteCourseId=plain.json["id"],
    )
    assert result.status_code == 422
    assert "Token Alma" in result.json["detail"]


def test_issuing_course_stores_completion_criteria(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    from iconomy.courses.models import CompletionCriteria

    headers = _with_role(
        client, as_member, database, subject="t9", email="t9@usp.br", role=UserRole.TEACHER
    )
    created = _create(client, headers, issuesSbt=True, minTokenSends=3)
    assert created.status_code == 201

    async def read() -> CompletionCriteria:
        async with database.session() as session:
            return (
                await session.execute(
                    select(CompletionCriteria).where(
                        CompletionCriteria.course_id == uuid.UUID(created.json["id"])
                    )
                )
            ).scalar_one()

    criteria = falcon.util.async_to_sync(read)
    assert criteria.min_token_sends == 3


# ── Submission and review ──


def _course_status(database: Database, course_id: str) -> CourseStatus:
    async def read() -> CourseStatus:
        async with database.session() as session:
            course = await session.get(Course, uuid.UUID(course_id))
            assert course is not None
            return course.status

    return falcon.util.async_to_sync(read)


def test_submit_moves_course_to_pending_review(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    headers = _with_role(
        client, as_member, database, subject="t10", email="t10@usp.br", role=UserRole.TEACHER
    )
    course_id = _create(client, headers).json["id"]

    result = client.simulate_post(f"/courses/{course_id}/submit", headers=headers)
    assert result.status_code == 200, result.json
    assert result.json["status"] == "pending_review"
    # The submission itself opens the history.
    assert len(result.json["history"]) == 1
    assert _course_status(database, course_id) == CourseStatus.PENDING_REVIEW


def test_another_teacher_cannot_submit_someone_elses_course(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    owner = _with_role(
        client, as_member, database, subject="t11", email="t11@usp.br", role=UserRole.TEACHER
    )
    course_id = _create(client, owner).json["id"]
    intruder = _with_role(
        client, as_member, database, subject="t12", email="t12@usp.br", role=UserRole.TEACHER
    )

    assert client.simulate_post(f"/courses/{course_id}/submit", headers=intruder).status_code == 403


def test_submitting_twice_conflicts(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    headers = _with_role(
        client, as_member, database, subject="t13", email="t13@usp.br", role=UserRole.TEACHER
    )
    course_id = _create(client, headers).json["id"]
    assert client.simulate_post(f"/courses/{course_id}/submit", headers=headers).status_code == 200
    assert client.simulate_post(f"/courses/{course_id}/submit", headers=headers).status_code == 409


def test_admin_approves_and_course_is_published(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    teacher = _with_role(
        client, as_member, database, subject="t14", email="t14@usp.br", role=UserRole.TEACHER
    )
    course_id = _create(client, teacher).json["id"]
    client.simulate_post(f"/courses/{course_id}/submit", headers=teacher)

    admin = _with_role(
        client, as_member, database, subject="a1", email="a1@usp.br", role=UserRole.ADMIN
    )
    result = client.simulate_post(
        f"/courses/{course_id}/review", headers=admin, body=json.dumps({"kind": "approve"})
    )
    assert result.status_code == 200, result.json
    assert result.json["status"] == "published"
    assert [h["status"] for h in result.json["history"]] == ["pending_review", "published"]
    assert _course_status(database, course_id) == CourseStatus.PUBLISHED


def test_non_admin_cannot_review(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    teacher = _with_role(
        client, as_member, database, subject="t15", email="t15@usp.br", role=UserRole.TEACHER
    )
    course_id = _create(client, teacher).json["id"]
    client.simulate_post(f"/courses/{course_id}/submit", headers=teacher)

    assert (
        client.simulate_post(
            f"/courses/{course_id}/review", headers=teacher, body=json.dumps({"kind": "approve"})
        ).status_code
        == 403
    )


def test_request_changes_requires_a_long_enough_note(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    teacher = _with_role(
        client, as_member, database, subject="t16", email="t16@usp.br", role=UserRole.TEACHER
    )
    course_id = _create(client, teacher).json["id"]
    client.simulate_post(f"/courses/{course_id}/submit", headers=teacher)
    admin = _with_role(
        client, as_member, database, subject="a2", email="a2@usp.br", role=UserRole.ADMIN
    )

    short = client.simulate_post(
        f"/courses/{course_id}/review",
        headers=admin,
        body=json.dumps({"kind": "request_changes", "note": "curto"}),
    )
    assert short.status_code == 422

    ok = client.simulate_post(
        f"/courses/{course_id}/review",
        headers=admin,
        body=json.dumps(
            {"kind": "request_changes", "note": "Detalhe melhor a ementa do módulo 3."}
        ),
    )
    assert ok.status_code == 200
    assert ok.json["status"] == "changes_requested"
    assert _course_status(database, course_id) == CourseStatus.CHANGES_REQUESTED


def test_changes_requested_course_can_be_resubmitted(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    teacher = _with_role(
        client, as_member, database, subject="t17", email="t17@usp.br", role=UserRole.TEACHER
    )
    course_id = _create(client, teacher).json["id"]
    client.simulate_post(f"/courses/{course_id}/submit", headers=teacher)
    admin = _with_role(
        client, as_member, database, subject="a3", email="a3@usp.br", role=UserRole.ADMIN
    )
    client.simulate_post(
        f"/courses/{course_id}/review",
        headers=admin,
        body=json.dumps({"kind": "request_changes", "note": "Faltou a bibliografia."}),
    )

    again = client.simulate_post(f"/courses/{course_id}/submit", headers=teacher)
    assert again.status_code == 200
    assert again.json["status"] == "pending_review"


def test_review_without_open_submission_is_404(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    teacher = _with_role(
        client, as_member, database, subject="t18", email="t18@usp.br", role=UserRole.TEACHER
    )
    course_id = _create(client, teacher).json["id"]  # never submitted
    admin = _with_role(
        client, as_member, database, subject="a4", email="a4@usp.br", role=UserRole.ADMIN
    )

    assert (
        client.simulate_post(
            f"/courses/{course_id}/review", headers=admin, body=json.dumps({"kind": "approve"})
        ).status_code
        == 404
    )


def test_approving_a_code_course_queues_the_distribution_code(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    """Publishing a Tipo 3 course must mint its scholarship code on-chain."""
    teacher = _with_role(
        client, as_member, database, subject="t19", email="t19@usp.br", role=UserRole.TEACHER
    )
    course_id = _create(client, teacher, accessTypes=["open", "distribution_code"]).json["id"]
    client.simulate_post(f"/courses/{course_id}/submit", headers=teacher)
    admin = _with_role(
        client, as_member, database, subject="a5", email="a5@usp.br", role=UserRole.ADMIN
    )
    client.simulate_post(
        f"/courses/{course_id}/review", headers=admin, body=json.dumps({"kind": "approve"})
    )

    async def read() -> tuple[DistributionCode, OnchainIntent]:
        async with database.session() as session:
            code = (
                await session.execute(
                    select(DistributionCode).where(DistributionCode.course_id == course_id)
                )
            ).scalar_one()
            intent = await session.get(OnchainIntent, code.intent_id)
            assert intent is not None
            return code, intent

    code, intent = falcon.util.async_to_sync(read)
    # Unredeemable until the chain confirms it exists.
    assert code.status == DistributionCodeStatus.PENDING
    assert code.plain_code.startswith("UAIF-")
    assert code.code_hash.startswith("0x")
    assert intent.kind == OnchainIntentKind.CREATE_DISTRIBUTION_CODE
    assert intent.payload["course_id"] == course_id


def test_approving_an_open_course_queues_no_code(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    teacher = _with_role(
        client, as_member, database, subject="t20", email="t20@usp.br", role=UserRole.TEACHER
    )
    course_id = _create(client, teacher).json["id"]
    client.simulate_post(f"/courses/{course_id}/submit", headers=teacher)
    admin = _with_role(
        client, as_member, database, subject="a6", email="a6@usp.br", role=UserRole.ADMIN
    )
    client.simulate_post(
        f"/courses/{course_id}/review", headers=admin, body=json.dumps({"kind": "approve"})
    )

    async def count() -> int:
        async with database.session() as session:
            rows = await session.execute(select(DistributionCode))
            return len(list(rows.scalars()))

    assert falcon.util.async_to_sync(count) == 0


# ── Catalogue and queue ──


def test_catalogue_lists_only_published_courses(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    teacher = _with_role(
        client, as_member, database, subject="t21", email="t21@usp.br", role=UserRole.TEACHER
    )
    published_id = _create(client, teacher, title="Curso publicado").json["id"]
    _create(client, teacher, title="Curso rascunho")  # stays draft
    client.simulate_post(f"/courses/{published_id}/submit", headers=teacher)
    admin = _with_role(
        client, as_member, database, subject="a7", email="a7@usp.br", role=UserRole.ADMIN
    )
    client.simulate_post(
        f"/courses/{published_id}/review", headers=admin, body=json.dumps({"kind": "approve"})
    )

    student = _with_role(
        client, as_member, database, subject="s2", email="s2@example.org", role=UserRole.STUDENT
    )
    catalogue = client.simulate_get("/courses", headers=student)
    assert catalogue.status_code == 200, catalogue.json
    titles = [c["title"] for c in catalogue.json["courses"]]
    assert titles == ["Curso publicado"]
    assert catalogue.json["enrolledCourseIds"] == []


def test_catalogue_requires_a_token(client: testing.TestClient) -> None:
    assert client.simulate_get("/courses").status_code == 401


def test_review_queue_is_admin_only(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    teacher = _with_role(
        client, as_member, database, subject="t22", email="t22@usp.br", role=UserRole.TEACHER
    )
    course_id = _create(client, teacher).json["id"]
    client.simulate_post(f"/courses/{course_id}/submit", headers=teacher)

    assert client.simulate_get("/courses/submissions", headers=teacher).status_code == 403

    admin = _with_role(
        client, as_member, database, subject="a8", email="a8@usp.br", role=UserRole.ADMIN
    )
    queue = client.simulate_get("/courses/submissions?status=pending_review", headers=admin)
    assert queue.status_code == 200, queue.json
    assert len(queue.json) == 1
    assert queue.json[0]["course"]["id"] == course_id
    assert queue.json[0]["submittedBy"]


def test_review_queue_rejects_an_unknown_status(
    client: testing.TestClient, as_member: Callable[..., dict[str, str]], database: Database
) -> None:
    admin = _with_role(
        client, as_member, database, subject="a9", email="a9@usp.br", role=UserRole.ADMIN
    )
    assert (
        client.simulate_get("/courses/submissions?status=nonsense", headers=admin).status_code
        == 422
    )
