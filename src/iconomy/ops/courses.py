"""`python -m iconomy.ops.courses <comando>` — operator commands on the catalogue.

    seed-demo --instructor-email X    publica os 3 cursos de demonstração com aulas

Each course is open access and issues no SBT, so enrolling needs no chain
call. Re-running skips titles the instructor already owns.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from iconomy.accounts.models import User
from iconomy.config import get_settings
from iconomy.core.db import Database
from iconomy.courses.models import AccessType, Course, CourseStatus

CREDIT = "Aulas do canal Cibersegurança USP, do Prof. Dr. Marcos Simplicio (Poli-USP)."


def _lessons(*items: tuple[str, str]) -> list[dict[str, str]]:
    return [
        {"id": f"{position}", "title": title, "youtube_id": youtube_id}
        for position, (title, youtube_id) in enumerate(items, start=1)
    ]


# In catalogue order. IDs are public YouTube videos confirmed embeddable.
DEMO_COURSES: list[dict[str, object]] = [
    {
        "title": "Blockchain, Criptomoedas e Tecnologias Descentralizadas",
        "description": f"Do que é uma blockchain ao seu funcionamento, sem o hype. {CREDIT}",
        "workload_hours": 12,
        "lessons": _lessons(
            ("Introdução", "ZlAL9kXtcmk"),
            ("Motivação para blockchains", "PdVC1_9YxsM"),
            ("Blockchain sem o hype: funcionamento", "Ssqqfw7KvLg"),
        ),
    },
    {
        "title": "Sistemas Digitais I",
        "description": (
            f"PCS3115 da Poli-USP: tecnologia CMOS, portas lógicas e transistores. {CREDIT}"
        ),
        "workload_hours": 8,
        "lessons": _lessons(
            ("Tecnologias CMOS (1): portas lógicas", "RHoxgNLVohk"),
            ("Tecnologias CMOS (2): transistores, conceitos básicos", "_wid0RwsLFk"),
            ("Tecnologias CMOS (3): construção de portas lógicas", "-XGesBzZ3cU"),
        ),
    },
    {
        "title": "Webconferências de Revisão",
        "description": (
            "Revisões da Univesp em segurança da informação, engenharia de computação "
            f"e programação. {CREDIT}"
        ),
        "workload_hours": 6,
        "lessons": _lessons(
            ("Revisão de Segurança da Informação", "OQJRZLpACIo"),
            ("Tópicos Avançados em Engenharia de Computação I", "xG6iR5mAXMo"),
            ("Programação de Computadores", "s7Jk6fcjbKg"),
        ),
    },
]


async def seed_demo(database: Database, email: str) -> list[str]:
    """Returns the titles it created."""
    created: list[str] = []
    async with database.session() as session:
        instructor = (
            await session.execute(select(User).where(User.email == email.strip().lower()))
        ).scalar_one_or_none()
        if instructor is None:
            raise SystemExit(f"Nenhum membro com o e-mail {email!r}.")

        owned = set(
            (
                await session.execute(
                    select(Course.title).where(Course.instructor_id == instructor.id)
                )
            )
            .scalars()
            .all()
        )
        now = datetime.now(UTC)
        # The catalogue lists newest first, so the first course gets the latest stamp.
        for position, spec in enumerate(DEMO_COURSES):
            title = str(spec["title"])
            if title in owned:
                continue
            session.add(
                Course(
                    id=uuid.uuid4(),
                    title=title,
                    description=str(spec["description"]),
                    instructor_id=instructor.id,
                    workload_hours=int(spec["workload_hours"]),  # type: ignore[call-overload]
                    access_types=[AccessType.OPEN.value],
                    lessons=spec["lessons"],
                    status=CourseStatus.PUBLISHED,
                    published_at=now - timedelta(seconds=position),
                )
            )
            created.append(title)
    return created


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m iconomy.ops.courses")
    sub = parser.add_subparsers(dest="command", required=True)
    seed_cmd = sub.add_parser("seed-demo", help="publica os cursos de demonstração com aulas")
    seed_cmd.add_argument("--instructor-email", required=True)
    return parser


async def _run(args: argparse.Namespace) -> int:
    database = Database(str(get_settings().database_url))
    try:
        if args.command == "seed-demo":
            created = await seed_demo(database, args.instructor_email)
            for title in created:
                print(f"Publicado: {title}")
            if not created:
                print("Os cursos de demonstração já existem. Nada a fazer.")
            return 0
        raise SystemExit(f"Comando desconhecido: {args.command}")
    finally:
        await database.dispose()


def main() -> None:
    sys.exit(asyncio.run(_run(_parser().parse_args())))


if __name__ == "__main__":
    main()
