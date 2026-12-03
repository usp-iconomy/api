"""`python -m iconomy.ops.member <comando>` — operator commands on one member.

    show    --email X                     id, papel, carteira, saldo on-chain
    grant   --email X --amount N          enfileira pontos para a pessoa
    promote --email X --role admin        define o papel
    codes   --course <id>                 códigos de distribuição em texto

`grant` never calls the chain directly: it writes an `ADMIN_MINT` intent to
the outbox and lets the worker submit it (D5). Running the same grant twice
is a no-op, because the idempotency key is derived from the reason.

`promote` writes straight to the database on purpose: the HTTP route refuses
to change a role once chosen, and `admin` is never self-assignable. This is
how the first administrator of an environment comes to exist.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy import select

from iconomy.accounts.grant_service import queue_grant
from iconomy.accounts.grants import TokenGrant
from iconomy.accounts.models import User, UserRole
from iconomy.config import Settings, get_settings
from iconomy.core.db import Database
from iconomy.core.units import to_tokens
from iconomy.distribution_codes.models import DistributionCode
from iconomy.peacecoin.factory import build_adapter, build_signer


async def _find(database: Database, email: str) -> User:
    async with database.session() as session:
        user = (
            await session.execute(select(User).where(User.email == email.strip().lower()))
        ).scalar_one_or_none()
        if user is None:
            raise SystemExit(f"Nenhum membro com o e-mail {email!r}.")
        session.expunge(user)
        return user


async def show(settings: Settings, database: Database, email: str) -> int:
    user = await _find(database, email)
    print(f"  e-mail .......... {user.email}")
    print(f"  id .............. {user.id}")
    print(f"  nome ............ {user.name}")
    print(f"  papel ........... {user.role.value if user.role else '(ainda não escolhido)'}")
    print(f"  institucional ... {'sim' if user.is_institutional else 'não'}")
    print(f"  carteira ........ {user.wallet_address or '(não provisionada)'}")

    if user.wallet_address:
        adapter = build_adapter(settings, build_signer(settings, database))
        balance = await adapter.get_balance(user.wallet_address)
        print(f"  saldo ........... {to_tokens(balance)} UAIFAI")

    async with database.session() as session:
        grants = (
            (
                await session.execute(
                    select(TokenGrant)
                    .where(TokenGrant.user_id == user.id)
                    .order_by(TokenGrant.occurred_at.desc())
                )
            )
            .scalars()
            .all()
        )
    if grants:
        print("\n  Concessões:")
        for grant in grants:
            print(
                f"    {grant.occurred_at:%Y-%m-%d %H:%M}  "
                f"{to_tokens(grant.amount):>6} UAIFAI  "
                f"{grant.status!s:<10} {grant.reason}"
            )
    return 0


async def grant(
    settings: Settings,
    database: Database,
    email: str,
    amount: int,
    reason: str,
) -> int:
    user = await _find(database, email)
    # The reason is part of the key so two different grants to the same person
    # both go through, while re-running the same one does not double-credit.
    key = f"grant:{user.email}:{reason}"
    async with database.session() as session:
        attached = await session.get(User, user.id)
        assert attached is not None
        try:
            row = await queue_grant(
                session,
                attached,
                amount_tokens=amount,
                reason=reason,
                idempotency_key=key,
            )
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc

    if row is None:
        print(f"Já existe uma concessão com esta razão para {email}. Nada a fazer.")
        return 0
    print(f"Enfileirados {amount} UAIFAI para {email} ({reason}).")
    print("O worker submete em até ~20s; acompanhe com 'member show'.")
    return 0


async def promote(database: Database, email: str, role: str) -> int:
    try:
        target = UserRole(role)
    except ValueError:
        allowed = ", ".join(r.value for r in UserRole)
        raise SystemExit(f"Papel inválido. Use um de: {allowed}") from None

    async with database.session() as session:
        user = (
            await session.execute(select(User).where(User.email == email.strip().lower()))
        ).scalar_one_or_none()
        if user is None:
            raise SystemExit(f"Nenhum membro com o e-mail {email!r}.")
        previous = user.role.value if user.role else "(nenhum)"
        user.role = target
    print(f"{email}: {previous} -> {target.value}")
    return 0


async def codes(database: Database, course_id: str) -> int:
    async with database.session() as session:
        rows = (
            (
                await session.execute(
                    select(DistributionCode)
                    .where(DistributionCode.course_id == course_id)
                    .order_by(DistributionCode.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
    if not rows:
        print(f"Nenhum código de distribuição para o curso {course_id}.")
        return 0
    for code in rows:
        used = f"{code.redemptions_used}/{code.max_redeems}"
        print(
            f"  {code.plain_code:<20} {code.status!s:<10} resgates {used:<8} "
            f"vale até {code.valid_until:%Y-%m-%d}"
        )
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m iconomy.ops.member")
    sub = parser.add_subparsers(dest="command", required=True)

    show_cmd = sub.add_parser("show", help="dados e saldo de um membro")
    show_cmd.add_argument("--email", required=True)

    grant_cmd = sub.add_parser("grant", help="enfileira pontos para um membro")
    grant_cmd.add_argument("--email", required=True)
    grant_cmd.add_argument("--amount", required=True, type=int)
    grant_cmd.add_argument("--reason", required=True)

    promote_cmd = sub.add_parser("promote", help="define o papel de um membro")
    promote_cmd.add_argument("--email", required=True)
    promote_cmd.add_argument("--role", required=True)

    codes_cmd = sub.add_parser("codes", help="códigos de distribuição de um curso")
    codes_cmd.add_argument("--course", required=True)

    return parser


async def _run(args: argparse.Namespace) -> int:
    settings = get_settings()
    database = Database(str(settings.database_url))
    try:
        if args.command == "show":
            return await show(settings, database, args.email)
        if args.command == "grant":
            return await grant(settings, database, args.email, args.amount, args.reason)
        if args.command == "promote":
            return await promote(database, args.email, args.role)
        if args.command == "codes":
            return await codes(database, args.course)
        raise SystemExit(f"Comando desconhecido: {args.command}")
    finally:
        await database.dispose()


def main() -> None:
    sys.exit(asyncio.run(_run(_parser().parse_args())))


if __name__ == "__main__":
    main()
