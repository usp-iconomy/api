from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from iconomy.accounts.grant_service import queue_grant
from iconomy.accounts.models import User, UserRole
from iconomy.accounts.repository import UserRepository
from iconomy.core.db import Database
from iconomy.core.errors import ConflictError, ForbiddenError, NotFoundError
from iconomy.core.logging import get_logger
from iconomy.core.security.tokens import Identity
from iconomy.peacecoin.adapter import PeaceCoinAdapter

logger = get_logger(__name__)

# Shown to the member in their statement, so it is written for them.
WELCOME_GRANT_REASON = "pontos de boas-vindas"


class _ProvisioningRace(Exception):
    """Another request inserted the same member between our read and our insert."""


class AccountService:
    def __init__(
        self,
        database: Database,
        *,
        institutional_domain: str,
        peacecoin: PeaceCoinAdapter,
        welcome_grant_tokens: int = 0,
        welcome_grant_email_allowlist: list[str] | None = None,
    ) -> None:
        self._database = database
        self._institutional_domain = institutional_domain.strip().lower()
        self._peacecoin = peacecoin
        self._welcome_tokens = welcome_grant_tokens
        self._welcome_allowlist = {
            email.strip().lower() for email in (welcome_grant_email_allowlist or [])
        }

    def _is_institutional(self, email: str) -> bool:
        domain = email.rpartition("@")[2]
        return domain == self._institutional_domain or domain.endswith(
            f".{self._institutional_domain}"
        )

    async def resolve(self, identity: Identity) -> User:
        """Return the local member, creating it on first sight.

        Provisioning happens here rather than at sign-up so that members who
        arrive through a federated provider — the USP single sign-on, one day —
        need no separate registration step.
        """
        try:
            return await self._resolve(identity)
        except _ProvisioningRace:
            # The front fires several requests on the first sign-in. Postgres
            # only reports the clash once the winner has committed, so a fresh
            # session sees its row; a different subject still gets the conflict.
            logger.info("member_provisioning_raced", subject=identity.subject)
            return await self._resolve(identity)

    async def _resolve(self, identity: Identity) -> User:
        async with self._database.session() as session:
            users = UserRepository(session)

            user = await users.get_by_subject(identity.subject)
            if user is None:
                user = await self._provision(users, identity)
            else:
                self._refresh_from_identity(user, identity)

            if not user.is_active:
                raise ForbiddenError("This account has been disabled.")

            # Back-fill the wallet when a prior sign-in happened before the
            # chain adapter was reachable. Idempotent: no-op once set.
            await self._ensure_wallet(user)
            # After the wallet, never before: a grant needs somewhere to go.
            # Placed here rather than in `_provision` so a member whose wallet
            # only arrived on the back-fill is not left without their points.
            await self._ensure_welcome_grant(session, user)

            # The session does not autoflush, so pending edits must reach the
            # database before `refresh` reads the row back.
            await session.flush()
            await session.refresh(user)
            return user

    async def find_by_email(self, email: str) -> User | None:
        async with self._database.session() as session:
            return await UserRepository(session).get_by_email(email.strip())

    async def _provision(self, users: UserRepository, identity: Identity) -> User:
        clash = await users.get_by_email(identity.email)
        if clash is not None and clash.external_subject == identity.subject:
            # Committed by a parallel request after our read by subject.
            raise _ProvisioningRace
        if clash is not None:
            logger.warning(
                "email_belongs_to_another_subject",
                email=identity.email,
                subject=identity.subject,
            )
            raise ConflictError("This e-mail already belongs to another account.")

        try:
            user = await users.add(
                User(
                    external_subject=identity.subject,
                    email=identity.email,
                    name=identity.name,
                    is_institutional=self._is_institutional(identity.email),
                )
            )
        except IntegrityError as exc:
            raise _ProvisioningRace from exc
        await self._ensure_wallet(user)
        logger.info(
            "member_provisioned",
            subject=identity.subject,
            institutional=user.is_institutional,
            has_wallet=user.wallet_address is not None,
        )
        return user

    async def _ensure_wallet(self, user: User) -> None:
        if user.wallet_address:
            return
        try:
            user.wallet_address = await self._peacecoin.create_wallet()
        except Exception as exc:
            logger.warning(
                "wallet_provisioning_deferred",
                subject=user.external_subject,
                error=str(exc),
            )

    async def _ensure_welcome_grant(self, session: AsyncSession, user: User) -> None:
        """Queue the member's first points, once.

        Idempotent through the intent's `welcome:<user_id>` key, so signing in
        again never credits twice. A failure here must not cost the member
        their session: they can sign in, they just have nothing to send yet,
        and an operator can repair it with `member grant`.
        """
        if self._welcome_tokens <= 0 or user.wallet_address is None:
            return
        if self._welcome_allowlist and user.email.lower() not in self._welcome_allowlist:
            logger.info("welcome_grant_skipped_not_invited", user_id=str(user.id))
            return
        try:
            await queue_grant(
                session,
                user,
                amount_tokens=self._welcome_tokens,
                reason=WELCOME_GRANT_REASON,
                idempotency_key=f"welcome:{user.id}",
            )
        except Exception as exc:
            logger.warning("welcome_grant_failed", user_id=str(user.id), error=str(exc))

    def _refresh_from_identity(self, user: User, identity: Identity) -> None:
        if user.email != identity.email:
            user.email = identity.email
            user.is_institutional = self._is_institutional(identity.email)
        if user.name != identity.name:
            user.name = identity.name

    async def choose_role(self, subject: str, role: UserRole) -> User:
        async with self._database.session() as session:
            users = UserRepository(session)

            user = await users.get_by_subject(subject)
            if user is None:
                raise NotFoundError("No member matches this identity.")
            if not user.is_active:
                raise ForbiddenError("This account has been disabled.")
            if user.role is not None:
                raise ConflictError(
                    "A role has already been chosen for this account.",
                    role=user.role.value,
                )

            user.role = role
            await session.flush()
            await session.refresh(user)
            logger.info("role_chosen", subject=subject, role=role.value)
            return user
