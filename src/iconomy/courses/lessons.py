"""YouTube lessons of a course: parsing what the instructor pastes, and keeping
lesson ids stable across edits so the player's position survives a reorder."""

import re
import uuid
from collections.abc import Sequence
from typing import Protocol
from urllib.parse import parse_qs, urlsplit

_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_WATCH_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtube-nocookie.com",
        "www.youtube-nocookie.com",
    }
)
_SHORT_HOSTS = frozenset({"youtu.be", "www.youtu.be"})
_PATH_PREFIXES = ("embed", "shorts", "live", "v")


def parse_youtube_id(raw: str) -> str | None:
    """The 11-character video id in a bare id or a YouTube URL, or None."""
    value = raw.strip()
    if _VIDEO_ID.fullmatch(value):
        return value

    url = urlsplit(value if "://" in value else f"https://{value}")
    if url.scheme not in ("http", "https"):
        return None
    host = (url.hostname or "").lower()
    segments = [part for part in url.path.split("/") if part]

    candidate: str | None = None
    if host in _SHORT_HOSTS and len(segments) == 1:
        candidate = segments[0]
    elif host in _WATCH_HOSTS:
        if segments == ["watch"]:
            candidate = next(iter(parse_qs(url.query).get("v", [])), None)
        elif len(segments) == 2 and segments[0] in _PATH_PREFIXES:
            candidate = segments[1]

    return candidate if candidate and _VIDEO_ID.fullmatch(candidate) else None


class _LessonInput(Protocol):
    @property
    def id(self) -> str | None: ...
    @property
    def title(self) -> str: ...
    @property
    def youtube_id(self) -> str: ...


class UnknownLessonError(ValueError):
    def __init__(self, lesson_id: str) -> None:
        super().__init__(lesson_id)
        self.lesson_id = lesson_id


def merge_lessons(
    current: Sequence[dict[str, str]], incoming: Sequence[_LessonInput]
) -> list[dict[str, str]]:
    """The new ordered list. A lesson that names an id the course already has
    keeps it; one without an id gets a fresh one."""
    known = {lesson["id"] for lesson in current}
    merged: list[dict[str, str]] = []
    for lesson in incoming:
        if lesson.id is not None and lesson.id not in known:
            raise UnknownLessonError(lesson.id)
        merged.append(
            {
                "id": lesson.id or uuid.uuid4().hex,
                "title": lesson.title,
                "youtube_id": lesson.youtube_id,
            }
        )
    return merged
