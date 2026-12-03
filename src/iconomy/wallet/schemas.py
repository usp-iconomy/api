from typing import Literal

from iconomy.core.schemas import Schema

ReputationStars = Literal[1, 2, 3, 4, 5]


class WalletSummary(Schema):
    """Shape expected by the web client (see `front/src/types/domain.ts`).

    Fase A fills `token_balance` from the chain; counts and reputation remain
    provisional until the indexer lands in Fase B/D.
    """

    token_balance: int
    circulation_count: int
    soul_token_count: int
    reputation_stars: ReputationStars
    reputation_label: str
    # Points queued but not yet on-chain. Without this a member who has just
    # registered sees a bare zero and concludes the platform is broken, when
    # their first points are a minute away.
    pending_grant_tokens: int = 0
