from iconomy.accounts.grant_service import list_grants
from iconomy.accounts.grants import TokenGrantStatus
from iconomy.accounts.service import AccountService
from iconomy.achievements.repository import SoulTokenRepository
from iconomy.circulation.repository import CirculationRepository
from iconomy.core.db import Database
from iconomy.core.errors import AppError
from iconomy.core.security.tokens import Identity
from iconomy.core.units import to_tokens
from iconomy.peacecoin.adapter import PeaceCoinAdapter
from iconomy.wallet.schemas import ReputationStars, WalletSummary


class WalletUnavailableError(AppError):
    status = "503 Service Unavailable"
    code = "wallet_unavailable"
    title = "Wallet is not yet provisioned"


class WalletService:
    """Thin orchestrator — no table of its own in Fase A/B."""

    def __init__(
        self,
        database: Database,
        accounts: AccountService,
        peacecoin: PeaceCoinAdapter,
    ) -> None:
        self._database = database
        self._accounts = accounts
        self._peacecoin = peacecoin

    async def summary_for(self, identity: Identity) -> WalletSummary:
        user = await self._accounts.resolve(identity)
        if not user.wallet_address:
            raise WalletUnavailableError("Your wallet is being provisioned. Try again in a moment.")

        balance_wei = await self._peacecoin.get_balance(user.wallet_address)
        tokens_whole = to_tokens(balance_wei)

        # 30-day sliding circulation (RN-03) from the read-model the indexer
        # materialises. Values are wei-like; convert to whole UAIFAI for the
        # UI, same unit as `token_balance`.
        async with self._database.session() as session:
            circulated_wei = await CirculationRepository(session).circulation_30d(
                user.wallet_address
            )
            soul_tokens = await SoulTokenRepository(session).list_for_user(user.id)
            pending_wei = sum(
                int(grant.amount)
                for grant in await list_grants(session, user.id)
                if grant.status == TokenGrantStatus.PENDING
            )
        circulated_tokens = to_tokens(circulated_wei)

        stars, label = _reputation_stub(tokens_whole)
        return WalletSummary(
            token_balance=tokens_whole,
            circulation_count=circulated_tokens,
            soul_token_count=len(soul_tokens),
            reputation_stars=stars,
            reputation_label=label,
            pending_grant_tokens=to_tokens(pending_wei),
        )


def _reputation_stub(tokens: int) -> tuple[ReputationStars, str]:
    """Provisional (Fase A/B). Replaced in Fase D once the indexer serves RF-15."""
    if tokens >= 10_000:
        return 5, "Semeadora"
    if tokens >= 1_000:
        return 4, "Tecelã"
    if tokens >= 100:
        return 3, "Caminhante"
    if tokens >= 10:
        return 2, "Aprendiz"
    return 1, "Recém-chegada"
