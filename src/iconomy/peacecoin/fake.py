"""In-memory PeaceCoin adapter for tests and `env=local` without a chain."""

import secrets
from collections import defaultdict
from dataclasses import dataclass, field

from iconomy.peacecoin.adapter import TxOutcome
from iconomy.peacecoin.signer import SignerService

# Default decay rate for Fake runs (10%, matches contract default).
DEFAULT_DECAY_BPS = 1000
BPS_DENOMINATOR = 10_000


@dataclass
class _FakeCode:
    """Mirrors UAIFAIToken's DistributionCode struct."""

    code_hash: str
    tokens_per_redeem: int
    max_redeems: int
    valid_from: int
    valid_until: int
    course_id: str
    redeem_count: int = 0
    redeemed_by: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class _FakeSbt:
    sbt_id: int
    holder: str
    course_id: str
    metadata: str
    has_gps: bool


class FakePeaceCoin:
    """Satisfies PeaceCoinAdapter without touching the network.

    Addresses are random hex, not EIP-55 checksummed — tests should not care.
    Balances start at zero; `credit` lets tests seed them.
    """

    def __init__(self, signer: SignerService | None = None) -> None:
        self._balances: dict[str, int] = defaultdict(int)
        self._signer = signer
        self._codes: dict[int, _FakeCode] = {}
        self._next_code_id = 0
        self._sbts: list[_FakeSbt] = []
        self._next_sbt_id = 0
        self._tx_outcomes: dict[str, TxOutcome] = {}

    async def create_wallet(self) -> str:
        if self._signer is not None:
            return await self._signer.mint_member_account()
        return "0x" + secrets.token_hex(20)

    async def get_balance(self, address: str) -> int:
        return self._balances[address.lower()]

    async def health(self) -> bool:
        return True

    async def send_with_message(
        self,
        from_address: str,
        to_address: str,
        amount: int,
        message: str,
        sentiment: int,
    ) -> str:
        """Mirror the ARIGATO logic of `UAIFAIToken.sendWithMessage`.

        The on-chain formula is: bonus = (amount * amount) / senderBalance.
        The sender ends with `balance - amount + bonus`; recipient += amount.
        """
        if len(message) < 10:
            raise ValueError("message must have at least 10 characters")
        if from_address.lower() == to_address.lower():
            raise ValueError("self-transfer")
        sender_key = from_address.lower()
        recipient_key = to_address.lower()
        sender_balance = self._balances[sender_key]
        if sender_balance < amount:
            raise ValueError("insufficient balance")
        bonus = (amount * amount) // sender_balance if sender_balance > 0 else 0
        self._balances[sender_key] = sender_balance - amount + bonus
        self._balances[recipient_key] += amount
        return "0x" + secrets.token_hex(32)

    async def apply_decay_batch(self, wallets: list[str]) -> str:
        """Simulate the on-chain decay with a flat 10% reduction. Floors at 0."""
        for addr in wallets:
            key = addr.lower()
            before = self._balances[key]
            after = max(0, before - (before * DEFAULT_DECAY_BPS) // BPS_DENOMINATOR)
            self._balances[key] = after
        return "0x" + secrets.token_hex(32)

    async def create_distribution_code(
        self,
        code_hash: str,
        tokens_per_redeem: int,
        max_redeems: int,
        valid_from: int,
        valid_until: int,
        course_id: str,
    ) -> str:
        self._next_code_id += 1
        self._codes[self._next_code_id] = _FakeCode(
            code_hash=code_hash,
            tokens_per_redeem=tokens_per_redeem,
            max_redeems=max_redeems,
            valid_from=valid_from,
            valid_until=valid_until,
            course_id=course_id,
        )
        return "0x" + secrets.token_hex(32)

    async def redeem_distribution_code(
        self,
        code_id: int,
        plain_code: str,
        redeemer_address: str,
    ) -> str:
        """Mirrors the contract's checks, including the one-redeem-per-address
        rule that `hasRedeemed[codeId][msg.sender]` enforces on-chain."""
        code = self._codes.get(code_id)
        if code is None:
            raise ValueError("invalid code")
        if code.max_redeems > 0 and code.redeem_count >= code.max_redeems:
            raise ValueError("code exhausted")
        redeemer = redeemer_address.lower()
        if redeemer in code.redeemed_by:
            raise ValueError("code exhausted")

        code.redeem_count += 1
        code.redeemed_by.add(redeemer)
        self._balances[redeemer] += code.tokens_per_redeem
        return "0x" + secrets.token_hex(32)

    async def issue_sbt(
        self,
        to_address: str,
        course_id: str,
        metadata: str,
        has_gps: bool,
    ) -> str:
        self._next_sbt_id += 1
        self._sbts.append(
            _FakeSbt(
                sbt_id=self._next_sbt_id,
                holder=to_address.lower(),
                course_id=course_id,
                metadata=metadata,
                has_gps=has_gps,
            )
        )
        return "0x" + secrets.token_hex(32)

    async def has_sbt_for_course(self, holder_address: str, course_id: str) -> bool:
        holder = holder_address.lower()
        return any(s.holder == holder and s.course_id == course_id for s in self._sbts)

    async def admin_mint(self, to_address: str, amount_wei: int) -> str:
        self._balances[to_address.lower()] += amount_wei
        return "0x" + secrets.token_hex(32)

    async def transaction_status(self, tx_hash: str) -> TxOutcome:
        # A fake submission has already taken effect, so it succeeds — unless a
        # test asked otherwise through `set_tx_outcome`.
        return self._tx_outcomes.get(tx_hash.lower(), TxOutcome.SUCCESS)

    # Test helper, not part of the Protocol.
    def set_tx_outcome(self, tx_hash: str, outcome: TxOutcome) -> None:
        """Force what `transaction_status` reports for a hash — so a test can
        exercise the reconciler's reverted and still-pending branches."""
        self._tx_outcomes[tx_hash.lower()] = outcome

    # Test helper, not part of the Protocol.
    def credit(self, address: str, amount: int) -> None:
        self._balances[address.lower()] += amount

    # Test helpers, not part of the Protocol.
    def code_id_for_course(self, course_id: str) -> int | None:
        for code_id, code in self._codes.items():
            if code.course_id == course_id:
                return code_id
        return None

    def sbt_count(self) -> int:
        return len(self._sbts)
