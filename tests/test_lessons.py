"""Lessons on courses: visible only to enrolled members, and the demo seed."""

import json
import uuid
from collections.abc import Callable

import falcon.util
import pytest
from falcon import testing
from sqlalchemy import select

from iconomy.accounts.models import User, UserRole
from iconomy.core.db import Database
from iconomy.courses.lessons import parse_youtube_id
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


# ── Instructors manage the lessons ──

VIDEO = "dQw4w9WgXcQ"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (VIDEO, VIDEO),
        (f"  {VIDEO}  ", VIDEO),
        (f"https://www.youtube.com/watch?v={VIDEO}", VIDEO),
        (f"https://youtube.com/watch?feature=share&v={VIDEO}&t=42s", VIDEO),
        (f"http://m.youtube.com/watch?v={VIDEO}&list=PL123", VIDEO),
        (f"www.youtube.com/watch?v={VIDEO}", VIDEO),
        (f"https://youtu.be/{VIDEO}", VIDEO),
        (f"https://youtu.be/{VIDEO}?si=abc&t=10", VIDEO),
        (f"https://www.youtube.com/embed/{VIDEO}?start=5", VIDEO),
        (f"https://www.youtube-nocookie.com/embed/{VIDEO}", VIDEO),
        (f"https://www.youtube.com/shorts/{VIDEO}", VIDEO),
        (f"https://www.youtube.com/live/{VIDEO}?feature=shared", VIDEO),
        ("", None),
        ("dQw4w9WgXc", None),
        ("dQw4w9WgXcQQ", None),
        ("not a video id", None),
        (f"https://vimeo.com/{VIDEO}", None),
        (f"https://evil.example/watch?v={VIDEO}", None),
        (f"https://www.youtube.com.evil.example/watch?v={VIDEO}", None),
        ("https://www.youtube.com/watch?v=short", None),
        ("https://www.youtube.com/watch", None),
        ("https://www.youtube.com/channel/UCabcdefghij", None),
        (f"ftp://youtu.be/{VIDEO}", None),
        (f"javascript:alert('{VIDEO}')", None),
    ],
)
def test_parse_youtube_id(raw: str, expected: str | None) -> None:
    assert parse_youtube_id(raw) == expected


def _course_body(**overrides: object) -> str:
    body: dict[str, object] = {
        "title": "Curso com aulas",
        "description": "Descrição suficientemente longa para o curso.",
        "workloadHours": 10,
        "accessTypes": ["open"],
    }
    body.update(overrides)
    return json.dumps(body)


def _put_lessons(
    client: testing.TestClient,
    headers: dict[str, str],
    course_id: uuid.UUID | str,
    lessons: list[dict[str, str]],
) -> testing.Result:
    return client.simulate_put(
        f"/courses/{course_id}/lessons", headers=headers, body=json.dumps({"lessons": lessons})
    )


def _stored_course(database: Database, course_id: uuid.UUID) -> Course:
    async def load() -> Course:
        async with database.session() as session:
            course = await session.get(Course, course_id)
            assert course is not None
            return course

    return falcon.util.async_to_sync(load)


def test_a_course_is_created_with_lessons(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    teacher = _signed_in(
        client, as_member, database, email="prof@example.org", role=UserRole.TEACHER
    )
    result = client.simulate_post(
        "/courses",
        headers=teacher,
        body=_course_body(
            lessons=[
                {"title": "Introdução", "youtubeUrl": f"https://youtu.be/{VIDEO}?t=3"},
                {"title": "Segunda aula", "youtubeUrl": "ZlAL9kXtcmk"},
            ]
        ),
    )

    assert result.status_code == 201, result.json
    lessons = result.json["lessons"]
    assert [(lesson["title"], lesson["youtubeId"]) for lesson in lessons] == [
        ("Introdução", VIDEO),
        ("Segunda aula", "ZlAL9kXtcmk"),
    ]
    assert len({lesson["id"] for lesson in lessons}) == 2
    stored = _stored_course(database, uuid.UUID(result.json["id"]))
    assert [lesson["youtube_id"] for lesson in stored.lessons] == [VIDEO, "ZlAL9kXtcmk"]


def test_a_course_is_created_without_lessons(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    teacher = _signed_in(
        client, as_member, database, email="prof@example.org", role=UserRole.TEACHER
    )
    result = client.simulate_post("/courses", headers=teacher, body=_course_body())

    assert result.status_code == 201, result.json
    assert result.json["lessons"] == []


@pytest.mark.parametrize(
    ("lessons", "field"),
    [
        ([{"title": "Introdução", "youtubeUrl": "https://vimeo.com/123"}], "lessons.0.youtubeUrl"),
        ([{"title": "ab", "youtubeUrl": VIDEO}], "lessons.0.title"),
        ([{"title": "x" * 201, "youtubeUrl": VIDEO}], "lessons.0.title"),
        ([{"title": "Introdução"}], "lessons.0.youtubeUrl"),
        ([{"title": "Introdução", "youtubeUrl": VIDEO}] * 51, "lessons"),
    ],
)
def test_creation_rejects_invalid_lessons(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
    lessons: list[dict[str, str]],
    field: str,
) -> None:
    teacher = _signed_in(
        client, as_member, database, email="prof@example.org", role=UserRole.TEACHER
    )
    result = client.simulate_post("/courses", headers=teacher, body=_course_body(lessons=lessons))

    assert result.status_code == 422, result.json
    assert field in [error["field"] for error in result.json["context"]["fields"]]


def test_creation_does_not_accept_lesson_ids(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    teacher = _signed_in(
        client, as_member, database, email="prof@example.org", role=UserRole.TEACHER
    )
    result = client.simulate_post(
        "/courses",
        headers=teacher,
        body=_course_body(lessons=[{"id": "1", "title": "Introdução", "youtubeUrl": VIDEO}]),
    )

    assert result.status_code == 422, result.json


def test_the_instructor_replaces_lessons_keeping_ids(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    teacher = _signed_in(
        client, as_member, database, email="prof@example.org", role=UserRole.TEACHER
    )
    course_id = _publish(
        database,
        "prof@example.org",
        lessons=[
            {"id": "1", "title": "Introdução", "youtube_id": "ZlAL9kXtcmk"},
            {"id": "2", "title": "Motivação", "youtube_id": "PdVC1_9YxsM"},
            {"id": "3", "title": "Sai do curso", "youtube_id": "Ssqqfw7KvLg"},
        ],
    )

    result = _put_lessons(
        client,
        teacher,
        course_id,
        [
            {"id": "2", "title": "Motivação (revista)", "youtubeUrl": "PdVC1_9YxsM"},
            {"title": "Nova aula", "youtubeUrl": f"https://www.youtube.com/watch?v={VIDEO}"},
            {"id": "1", "title": "Introdução", "youtubeUrl": "ZlAL9kXtcmk"},
        ],
    )

    assert result.status_code == 200, result.json
    assert result.json["status"] == "published"
    lessons = result.json["course"]["lessons"]
    assert [lesson["title"] for lesson in lessons] == [
        "Motivação (revista)",
        "Nova aula",
        "Introdução",
    ]
    assert lessons[0]["id"] == "2"
    assert lessons[2]["id"] == "1"
    assert lessons[1]["id"] not in {"1", "2", "3"}
    assert lessons[1]["youtubeId"] == VIDEO
    stored = _stored_course(database, course_id)
    assert [lesson["id"] for lesson in stored.lessons] == ["2", lessons[1]["id"], "1"]
    assert stored.status == CourseStatus.PUBLISHED

    again = _put_lessons(
        client,
        teacher,
        course_id,
        [
            {"id": lesson["id"], "title": lesson["title"], "youtubeUrl": lesson["youtubeId"]}
            for lesson in lessons
        ],
    )
    assert [lesson["id"] for lesson in again.json["course"]["lessons"]] == [
        lesson["id"] for lesson in lessons
    ]


def test_enrolled_members_see_the_edited_lessons(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    teacher = _signed_in(
        client, as_member, database, email="prof@example.org", role=UserRole.TEACHER
    )
    student = _signed_in(
        client, as_member, database, email="aluna@example.org", role=UserRole.STUDENT
    )
    course_id = _publish(database, "prof@example.org", lessons=LESSONS)
    _enroll(client, student, course_id)

    _put_lessons(client, teacher, course_id, [{"title": "Outra aula", "youtubeUrl": VIDEO}])

    lessons = _catalogue(client, student)[str(course_id)]["lessons"]
    assert [lesson["youtubeId"] for lesson in lessons] == [VIDEO]  # type: ignore[union-attr]


def test_lessons_can_be_cleared(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    teacher = _signed_in(
        client, as_member, database, email="prof@example.org", role=UserRole.TEACHER
    )
    course_id = _publish(database, "prof@example.org", lessons=LESSONS)

    result = _put_lessons(client, teacher, course_id, [])

    assert result.status_code == 200, result.json
    assert result.json["course"]["lessons"] == []


def test_an_admin_edits_lessons_of_any_course(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    _signed_in(client, as_member, database, email="prof@example.org", role=UserRole.TEACHER)
    admin = _signed_in(client, as_member, database, email="adm@example.org", role=UserRole.ADMIN)
    course_id = _publish(database, "prof@example.org", lessons=LESSONS)

    result = _put_lessons(client, admin, course_id, [{"title": "Da admin", "youtubeUrl": VIDEO}])

    assert result.status_code == 200, result.json
    assert result.json["course"]["lessons"][0]["title"] == "Da admin"


@pytest.mark.parametrize("role", [UserRole.TEACHER, UserRole.STUDENT])
def test_others_cannot_edit_lessons(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
    role: UserRole,
) -> None:
    _signed_in(client, as_member, database, email="prof@example.org", role=UserRole.TEACHER)
    other = _signed_in(client, as_member, database, email="outra@example.org", role=role)
    course_id = _publish(database, "prof@example.org", lessons=LESSONS)

    result = _put_lessons(client, other, course_id, [{"title": "Invasão", "youtubeUrl": VIDEO}])

    assert result.status_code == 403, result.json
    assert _stored_course(database, course_id).lessons == LESSONS


def test_editing_lessons_of_an_unknown_course_is_404(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    teacher = _signed_in(
        client, as_member, database, email="prof@example.org", role=UserRole.TEACHER
    )

    assert _put_lessons(client, teacher, uuid.uuid4(), []).status_code == 404
    assert _put_lessons(client, teacher, "not-a-uuid", []).status_code == 422


def test_editing_lessons_requires_a_token(client: testing.TestClient) -> None:
    assert (
        client.simulate_put(f"/courses/{uuid.uuid4()}/lessons", json={"lessons": []}).status_code
        == 401
    )


@pytest.mark.parametrize(
    "lessons",
    [
        [{"id": "99", "title": "Intrusa", "youtubeUrl": VIDEO}],
        [
            {"id": "1", "title": "Introdução", "youtubeUrl": VIDEO},
            {"id": "1", "title": "Repetida", "youtubeUrl": VIDEO},
        ],
        [{"title": "Link ruim", "youtubeUrl": "https://example.org/video"}],
    ],
)
def test_replacing_rejects_invalid_lists(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
    lessons: list[dict[str, str]],
) -> None:
    teacher = _signed_in(
        client, as_member, database, email="prof@example.org", role=UserRole.TEACHER
    )
    course_id = _publish(database, "prof@example.org", lessons=LESSONS)

    result = _put_lessons(client, teacher, course_id, lessons)

    assert result.status_code == 422, result.json
    assert _stored_course(database, course_id).lessons == LESSONS


def test_editing_a_pending_course_keeps_it_in_review(
    client: testing.TestClient,
    as_member: Callable[..., dict[str, str]],
    database: Database,
) -> None:
    teacher = _signed_in(
        client, as_member, database, email="prof@example.org", role=UserRole.TEACHER
    )
    admin = _signed_in(client, as_member, database, email="adm@example.org", role=UserRole.ADMIN)
    created = client.simulate_post("/courses", headers=teacher, body=_course_body())
    course_id = created.json["id"]
    assert client.simulate_post(f"/courses/{course_id}/submit", headers=teacher).status_code == 200

    result = _put_lessons(client, teacher, course_id, [{"title": "Aula nova", "youtubeUrl": VIDEO}])

    assert result.status_code == 200, result.json
    assert result.json["status"] == "pending_review"
    queue = client.simulate_get("/courses/submissions", headers=admin).json
    assert queue[0]["course"]["lessons"][0]["youtubeId"] == VIDEO
