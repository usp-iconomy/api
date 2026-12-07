"""Lessons on courses: visible only to enrolled members, and the demo seed."""

import json
import uuid
from collections.abc import Callable

import falcon.util
from falcon import testing
from sqlalchemy import select

from iconomy.accounts.models import User, UserRole
from iconomy.core.db import Database
from iconomy.courses.models import Course, CourseStatus
from iconomy.ops.courses import DEMO_COURSES, seed_demo

LESSONS = [{"id": "1", "title": "Introdução", "youtube_id": "ZlAL9kXtcmk"}]


def _signed_in(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
    *,
    email: str,
    role: UserRole,
) -> dict[str, str]:
    headers = as_member(subject=f"sub-{email}", email=email)
    assert client.simulate_get("/auth/me", headers=headers).status_code == 200

    async def assign() -> None:
        async with database.session() as session:
            user = (await session.execute(select(User).where(User.email == email))).scalar_one()
            user.role = role

    falcon.util.async_to_sync(assign)
    return headers


def _publish(database: Database, instructor_email: str, **fields: object) -> uuid.UUID:
    course_id = uuid.uuid4()

    async def insert() -> None:
        async with database.session() as session:
            instructor = (
                await session.execute(select(User).where(User.email == instructor_email))
            ).scalar_one()
            session.add(
                Course(
                    id=course_id,
                    title="Curso com aulas",
                    description="Descrição suficientemente longa para o curso.",
                    instructor_id=instructor.id,
                    workload_hours=10,
                    access_types=["open"],
                    status=CourseStatus.PUBLISHED,
                    **fields,
                )
            )

    falcon.util.async_to_sync(insert)
    return course_id


def _enroll(client: testing.TestClient, headers: dict[str, str], course_id: uuid.UUID) -> None:
    result = client.simulate_post(
        f"/courses/{course_id}/enroll", headers=headers, body=json.dumps({"accessType": "open"})
    )
    assert result.status_code == 200, result.json


def _catalogue(client: testing.TestClient, headers: dict[str, str]) -> dict[str, dict[str, object]]:
    result = client.simulate_get("/courses", headers=headers)
    assert result.status_code == 200, result.json
    return {course["id"]: course for course in result.json["courses"]}


def test_lessons_stay_hidden_until_the_member_enrols(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    _signed_in(client, as_member, database, email="prof@example.org", role=UserRole.TEACHER)
    student = _signed_in(
        client, as_member, database, email="aluna@example.org", role=UserRole.STUDENT
    )
    course_id = _publish(database, "prof@example.org", lessons=LESSONS)

    before = _catalogue(client, student)[str(course_id)]
    assert before["lessons"] == []

    _enroll(client, student, course_id)

    after = _catalogue(client, student)[str(course_id)]
    assert after["lessons"] == [{"id": "1", "title": "Introdução", "youtubeId": "ZlAL9kXtcmk"}]


def test_a_course_without_lessons_answers_an_empty_list(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    _signed_in(client, as_member, database, email="prof@example.org", role=UserRole.TEACHER)
    student = _signed_in(
        client, as_member, database, email="aluna@example.org", role=UserRole.STUDENT
    )
    course_id = _publish(database, "prof@example.org")
    _enroll(client, student, course_id)

    assert _catalogue(client, student)[str(course_id)]["lessons"] == []


def test_the_author_sees_the_lessons_of_their_own_course(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    teacher = _signed_in(
        client, as_member, database, email="prof@example.org", role=UserRole.TEACHER
    )
    _publish(database, "prof@example.org", lessons=LESSONS)

    mine = client.simulate_get("/courses/mine", headers=teacher)
    assert mine.status_code == 200, mine.json
    assert mine.json[0]["course"]["lessons"][0]["youtubeId"] == "ZlAL9kXtcmk"


def test_seed_demo_publishes_three_courses_with_three_lessons_once(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    _signed_in(client, as_member, database, email="prof@example.org", role=UserRole.TEACHER)
    student = _signed_in(
        client, as_member, database, email="aluna@example.org", role=UserRole.STUDENT
    )

    first = falcon.util.async_to_sync(seed_demo, database, "prof@example.org")
    again = falcon.util.async_to_sync(seed_demo, database, "prof@example.org")

    assert len(first) == len(DEMO_COURSES) == 3
    assert again == []
    catalogue = list(_catalogue(client, student).values())
    assert [course["title"] for course in catalogue] == [str(c["title"]) for c in DEMO_COURSES]
    assert all(len(spec["lessons"]) == 3 for spec in DEMO_COURSES)  # type: ignore[arg-type]

    _enroll(client, student, uuid.UUID(str(catalogue[0]["id"])))
    enrolled = _catalogue(client, student)
    assert len(enrolled[str(catalogue[0]["id"])]["lessons"]) == 3  # type: ignore[arg-type]
    assert enrolled[str(catalogue[1]["id"])]["lessons"] == []
