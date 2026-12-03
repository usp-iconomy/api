from enum import StrEnum
from typing import Protocol


class TxOutcome(StrEnum):
    """What a transaction receipt says, for the reconciler (D5)."""

    # No receipt yet: not mined, or the RPC we asked has not caught up.
    PENDING = "pending"
    SUCCESS = "success"
    # Mined and reverted. The side effects the API recorded optimistically
    # (a provisional enrolment, a pending grant) have to be undone.
    REVERTED = "reverted"


class PeaceCoinAdapter(Protocol):
    """What the API uses to reach the UAIFAI ledger.

    Addresses are 0x-prefixed EIP-55 checksummed strings. Amounts are integer
    wei-like units (18 decimals), never floats. Mutating calls return the
    submitted transaction hash — the indexer is what tells the API the tx
    actually landed.
    """

    async def create_wallet(self) -> str:
        """Provision a new wallet and return its address."""
        ...

    async def get_balance(self, address: str) -> int:
        """Return the UAIFAI balance of `address` in wei-like units."""
        ...

    async def health(self) -> bool:
        """True when the adapter can reach its backing store (chain or memory)."""
        ...

    async def send_with_message(
        self,
        from_address: str,
        to_address: str,
        amount: int,
        message: str,
        sentiment: int,
    ) -> str:
        """Submit `sendWithMessage(to, amount, message, sentiment)` on behalf
        of `from_address`. The adapter owns the sender's key in custodial mode.
        Returns the transaction hash.
        """
        ...

    async def apply_decay_batch(self, wallets: list[str]) -> str:
        """Submit `applyDecayBatch(wallets)`. Returns the tx hash."""
        ...

    async def create_distribution_code(
        self,
        code_hash: str,
        tokens_per_redeem: int,
        max_redeems: int,
        valid_from: int,
        valid_until: int,
        course_id: str,
    ) -> str:
        """Submit `createDistributionCode(...)`. Owner-only on-chain, so this
        needs the contract owner key, not the relayer. Returns the tx hash.
        """
        ...

    async def redeem_distribution_code(
        self,
        code_id: int,
        plain_code: str,
        redeemer_address: str,
    ) -> str:
        """Submit `redeemDistributionCode(codeId, plainCode)` **as the
        redeemer**: the contract mints to `msg.sender`, so a relayer signing
        this would credit itself. Returns the tx hash.
        """
        ...

    async def issue_sbt(
        self,
        to_address: str,
        course_id: str,
        metadata: str,
        has_gps: bool,
    ) -> str:
        """Submit `issueSBT(...)` on the SBT registry. Owner-only on-chain.
        Returns the tx hash.
        """
        ...

    async def has_sbt_for_course(self, holder_address: str, course_id: str) -> bool:
        """Read `hasSBTForCourse` — a view call, so no gas and no signature."""
        ...

    async def admin_mint(self, to_address: str, amount_wei: int) -> str:
        """Submit `adminMint(to, amount)` on the token. Owner-only on-chain.

        This is how a member who has never received anything gets their first
        tokens: without it they cannot circulate, and circulation is what the
        platform grants access by. Returns the tx hash.
        """
        ...

    async def transaction_status(self, tx_hash: str) -> "TxOutcome":
        """Read a submitted transaction's receipt (D5 reconciliation).

        PENDING until it is mined and visible to the RPC. The reconciler uses
        this to confirm intents the indexer never will — `adminMint` emits only
        a plain Transfer, with no event the indexer consumes — and to fail the
        ones that reverted.
        """
        ...
