"""On-chain PeaceCoin adapter — reads UAIFAIToken via web3 and mints
member accounts through the SignerService (pilot: custodial).
"""

from __future__ import annotations

import asyncio
from typing import Any

from eth_typing import ChecksumAddress, HexStr
from hexbytes import HexBytes
from web3 import AsyncHTTPProvider, AsyncWeb3
from web3.contract import AsyncContract
from web3.exceptions import TransactionNotFound
from web3.types import TxParams, Wei

from iconomy.core.hexutil import to_hex_string
from iconomy.core.logging import get_logger
from iconomy.peacecoin.adapter import TxOutcome
from iconomy.peacecoin.signer import SignerService

logger = get_logger(__name__)

# Gas drip (D2 custodial): the relayer funds member wallets on demand so they
# can sign their own `sendWithMessage`. Below the threshold we top up to the
# drip amount — generous enough for a handful of transfers on Sepolia, where
# gas is fractions of a gwei.
GAS_DRIP_THRESHOLD_WEI = 5 * 10**14  # 0.0005 ETH
GAS_DRIP_AMOUNT_WEI = 2 * 10**15  # 0.002 ETH
GAS_DRIP_TIMEOUT_SECONDS = 180

# How much room to leave above the current base fee. Two means the base fee
# can double before the transaction becomes unmineable — several blocks of
# headroom, and the unused part is refunded, so overshooting costs nothing.
BASE_FEE_HEADROOM = 2
# A tip of zero risks being dropped by nodes that filter on it.
MIN_PRIORITY_FEE_WEI = 10**6  # 0.001 gwei
# Load-balanced RPCs can answer the next call from a node a block behind, so we
# confirm the drip is visible before relying on it.
GAS_VISIBILITY_ATTEMPTS = 10
GAS_VISIBILITY_DELAY_SECONDS = 2.0
# Padding over `estimate_gas`, in basis points.
GAS_BUFFER_BPS = 2_000

# Minimal UAIFAIToken ABI — only what the API actually calls.
# Full ABI lives next to the contract (uaifai-core); we embed the subset we
# use so this module does not depend on an artifact file.
TOKEN_ABI: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "balanceOf",
        "stateMutability": "view",
        "inputs": [{"name": "account", "type": "address"}],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "type": "function",
        "name": "version",
        "stateMutability": "pure",
        "inputs": [],
        "outputs": [{"name": "", "type": "string"}],
    },
    {
        "type": "function",
        "name": "adminMint",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "to", "type": "address"},
            {"name": "amount", "type": "uint256"},
        ],
        "outputs": [],
    },
    {
        "type": "function",
        "name": "sendWithMessage",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "to", "type": "address"},
            {"name": "amount", "type": "uint256"},
            {"name": "message", "type": "string"},
            {"name": "sentiment", "type": "uint8"},
        ],
        "outputs": [],
    },
    {
        "type": "function",
        "name": "applyDecayBatch",
        "stateMutability": "nonpayable",
        "inputs": [{"name": "wallets", "type": "address[]"}],
        "outputs": [],
    },
    {
        "type": "event",
        "name": "TokensSentWithMessage",
        "anonymous": False,
        "inputs": [
            {"indexed": True, "name": "from", "type": "address"},
            {"indexed": True, "name": "to", "type": "address"},
            {"indexed": False, "name": "amount", "type": "uint256"},
            {"indexed": False, "name": "bonus", "type": "uint256"},
            {"indexed": False, "name": "message", "type": "string"},
            {"indexed": False, "name": "sentiment", "type": "uint8"},
        ],
    },
    {
        "type": "function",
        "name": "createDistributionCode",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "codeHash", "type": "bytes32"},
            {"name": "tokensPerRedeem", "type": "uint256"},
            {"name": "maxRedeems", "type": "uint256"},
            {"name": "validFrom", "type": "uint256"},
            {"name": "validUntil", "type": "uint256"},
            {"name": "courseId", "type": "string"},
        ],
        "outputs": [{"name": "codeId", "type": "uint256"}],
    },
    {
        "type": "function",
        "name": "redeemDistributionCode",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "codeId", "type": "uint256"},
            {"name": "plainCode", "type": "string"},
        ],
        "outputs": [],
    },
    {
        "type": "event",
        "name": "DistributionCodeCreated",
        "anonymous": False,
        "inputs": [
            {"indexed": True, "name": "codeId", "type": "uint256"},
            {"indexed": False, "name": "tokensPerRedeem", "type": "uint256"},
            {"indexed": False, "name": "validUntil", "type": "uint256"},
        ],
    },
    {
        "type": "event",
        "name": "DistributionCodeRedeemed",
        "anonymous": False,
        "inputs": [
            {"indexed": True, "name": "codeId", "type": "uint256"},
            {"indexed": True, "name": "redeemer", "type": "address"},
            {"indexed": False, "name": "tokens", "type": "uint256"},
        ],
    },
    {
        "type": "event",
        "name": "DecayApplied",
        "anonymous": False,
        "inputs": [
            {"indexed": True, "name": "wallet", "type": "address"},
            {"indexed": False, "name": "before", "type": "uint256"},
            {"indexed": False, "name": "after_", "type": "uint256"},
        ],
    },
]


# UAIFAISBTRegistry — the subset the API calls.
SBT_REGISTRY_ABI: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "issueSBT",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "to", "type": "address"},
            {"name": "courseId", "type": "string"},
            {"name": "metadata", "type": "string"},
            {"name": "hasGPS", "type": "bool"},
        ],
        "outputs": [{"name": "sbtId", "type": "uint256"}],
    },
    {
        "type": "function",
        "name": "hasSBTForCourse",
        "stateMutability": "view",
        "inputs": [
            {"name": "holder", "type": "address"},
            {"name": "courseId", "type": "string"},
        ],
        "outputs": [{"name": "", "type": "bool"}],
    },
    {
        "type": "event",
        "name": "SBTIssued",
        "anonymous": False,
        "inputs": [
            {"indexed": True, "name": "to", "type": "address"},
            {"indexed": False, "name": "sbtId", "type": "uint256"},
            {"indexed": False, "name": "courseId", "type": "string"},
            {"indexed": False, "name": "hasGPS", "type": "bool"},
        ],
    },
]


class ChainPeaceCoin:
    """UAIFAIToken on Sepolia (D4: reads go to the chain for Fase A; later
    phases will route reads through the indexer's read-models)."""

    def __init__(
        self,
        *,
        rpc_url: str,
        token_address: str,
        signer: SignerService,
        sbt_registry_address: str | None = None,
        request_timeout: float = 10.0,
    ) -> None:
        self._w3 = AsyncWeb3(
            AsyncHTTPProvider(rpc_url, request_kwargs={"timeout": request_timeout})
        )
        self._token_address = AsyncWeb3.to_checksum_address(token_address)
        self._sbt_registry_address = (
            AsyncWeb3.to_checksum_address(sbt_registry_address) if sbt_registry_address else None
        )
        self._signer = signer
        self._contract: AsyncContract | None = None
        self._sbt_contract: AsyncContract | None = None

    def _token(self) -> AsyncContract:
        if self._contract is None:
            self._contract = self._w3.eth.contract(address=self._token_address, abi=TOKEN_ABI)
        return self._contract

    def _sbt_registry(self) -> AsyncContract:
        if self._sbt_registry_address is None:
            raise RuntimeError(
                "SBT operations need peacecoin_sbt_registry_address to be configured."
            )
        if self._sbt_contract is None:
            self._sbt_contract = self._w3.eth.contract(
                address=self._sbt_registry_address, abi=SBT_REGISTRY_ABI
            )
        return self._sbt_contract

    async def create_wallet(self) -> str:
        return await self._signer.mint_member_account()

    async def get_balance(self, address: str) -> int:
        checksum = AsyncWeb3.to_checksum_address(address)
        return int(await self._token().functions.balanceOf(checksum).call())

    async def health(self) -> bool:
        try:
            await self._w3.eth.chain_id
            return True
        except Exception as exc:
            logger.warning("peacecoin_chain_unreachable", error=str(exc))
            return False

    async def send_with_message(
        self,
        from_address: str,
        to_address: str,
        amount: int,
        message: str,
        sentiment: int,
    ) -> str:
        """Signed by the sender's own key — the contract credits the ARIGATO
        bonus to `msg.sender`, so a relayer cannot stand in without a
        meta-transaction. Gas comes from the relayer via `_ensure_gas`.
        """
        sender = await self._signer.account_for(from_address)
        if sender is None:
            raise RuntimeError(f"no local key for sender {from_address}")

        await self._ensure_gas(sender.address)

        fn = self._token().functions.sendWithMessage(
            AsyncWeb3.to_checksum_address(to_address),
            amount,
            message,
            sentiment,
        )
        return await self._build_sign_send(sender, fn)

    async def _ensure_gas(self, address: str) -> None:
        """Top the member's EOA up so it can pay for its own transaction.

        Custodial pilot (D2): members never hold ETH, so the relayer drips a
        small amount on demand. Waits for inclusion, because the member's
        transaction is submitted straight after and would otherwise revert
        with "insufficient funds for gas".
        """
        checksum = AsyncWeb3.to_checksum_address(address)
        balance = await self._w3.eth.get_balance(checksum)
        if balance >= GAS_DRIP_THRESHOLD_WEI:
            return

        if not self._signer.has_relayer:
            raise RuntimeError(
                f"{checksum} has no gas and no relayer is configured to fund it "
                "(set peacecoin_relayer_private_key)"
            )
        relayer = self._signer.relayer_account

        # Never hardcode the limit, not even for a plain transfer: Sepolia has
        # answered `estimate_gas` with ~205k for a value-only send to a fresh
        # address, and a tight 21000 burns the whole allowance and reverts.
        estimate: TxParams = {
            "from": relayer.address,
            "to": checksum,
            "value": Wei(GAS_DRIP_AMOUNT_WEI),
        }
        gas = _with_buffer(await self._w3.eth.estimate_gas(estimate))

        max_fee, priority_fee = await self._fee_caps()
        signed = relayer.sign_transaction(
            {
                "to": checksum,
                "value": GAS_DRIP_AMOUNT_WEI,
                "nonce": await self._w3.eth.get_transaction_count(relayer.address, "pending"),
                "chainId": await self._w3.eth.chain_id,
                "maxFeePerGas": max_fee,
                "maxPriorityFeePerGas": priority_fee,
                "gas": gas,
            }
        )
        tx_hash = await self._w3.eth.send_raw_transaction(signed.raw_transaction)
        await self._w3.eth.wait_for_transaction_receipt(tx_hash, timeout=GAS_DRIP_TIMEOUT_SECONDS)
        logger.info(
            "gas_dripped",
            to=checksum,
            amount_wei=GAS_DRIP_AMOUNT_WEI,
            tx_hash=to_hex_string(tx_hash),
        )
        await self._await_gas_visibility(checksum)

    async def _fee_caps(self) -> tuple[Wei, Wei]:
        """EIP-1559 caps with room for the base fee to climb.

        `eth_gasPrice` is the trap this replaces: it prices the *current*
        block, so a transaction signed at that price becomes unmineable the
        moment the base fee ticks up — and then sits in the mempool blocking
        the sender's nonce, which on the relayer stalls every drip and the
        decay keeper behind it. Observed on Sepolia with a base fee in the
        thousands of wei, where a single fuller block moves it by more than
        the margin `eth_gasPrice` leaves.

        Contract calls get this for free from `build_transaction`; a plain
        value transfer has to ask for it.
        """
        block = await self._w3.eth.get_block("latest")
        base_fee = block.get("baseFeePerGas")
        try:
            priority_fee = int(await self._w3.eth.max_priority_fee)
        except Exception:
            # Not every node answers eth_maxPriorityFeePerGas.
            priority_fee = MIN_PRIORITY_FEE_WEI
        priority_fee = max(priority_fee, MIN_PRIORITY_FEE_WEI)

        if base_fee is None:
            # Pre-London chain: there is no base fee to outrun, but the same
            # headroom argument applies to the legacy price.
            legacy = int(await self._w3.eth.gas_price) * BASE_FEE_HEADROOM
            return Wei(legacy), Wei(priority_fee)
        return Wei(int(base_fee) * BASE_FEE_HEADROOM + priority_fee), Wei(priority_fee)

    async def _await_gas_visibility(self, checksum: ChecksumAddress) -> None:
        """Block until the dripped funds are visible to the RPC we will query next.

        Public endpoints load-balance across nodes, so the receipt can come from
        one node while the following `estimate_gas` lands on another that is a
        block behind and still reports a zero balance — which fails with
        "gas required exceeds allowance (0)".
        """
        for _ in range(GAS_VISIBILITY_ATTEMPTS):
            if await self._w3.eth.get_balance(checksum) > 0:
                return
            await asyncio.sleep(GAS_VISIBILITY_DELAY_SECONDS)
        logger.warning(
            "gas_drip_not_visible",
            address=checksum,
            waited_seconds=GAS_VISIBILITY_ATTEMPTS * GAS_VISIBILITY_DELAY_SECONDS,
        )

    async def apply_decay_batch(self, wallets: list[str]) -> str:
        """`UAIFAIToken.applyDecayBatch` is permissionless by design — the
        contract documents it as callable by any off-chain keeper — so the
        relayer signs it without needing to own the contract.
        """
        checksummed = [AsyncWeb3.to_checksum_address(w) for w in wallets]
        fn = self._token().functions.applyDecayBatch(checksummed)
        return await self._build_sign_send(self._signer.relayer_account, fn)

    async def create_distribution_code(
        self,
        code_hash: str,
        tokens_per_redeem: int,
        max_redeems: int,
        valid_from: int,
        valid_until: int,
        course_id: str,
    ) -> str:
        """`createDistributionCode` is onlyOwner, so the owner key signs it."""
        fn = self._token().functions.createDistributionCode(
            HexBytes(code_hash),
            tokens_per_redeem,
            max_redeems,
            valid_from,
            valid_until,
            course_id,
        )
        return await self._build_sign_send(self._signer.owner_account, fn)

    async def redeem_distribution_code(
        self,
        code_id: int,
        plain_code: str,
        redeemer_address: str,
    ) -> str:
        """Signed by the redeemer, because the contract mints to `msg.sender`.

        A relayer signing this would credit itself, which is the hazard the
        phase plan flagged. We hold the member's key (custodial, D2), so the
        member can sign their own redemption — the relayer only funds the gas.
        """
        redeemer = await self._signer.account_for(redeemer_address)
        if redeemer is None:
            raise RuntimeError(f"no local key for redeemer {redeemer_address}")
        await self._ensure_gas(redeemer.address)

        fn = self._token().functions.redeemDistributionCode(code_id, plain_code)
        return await self._build_sign_send(redeemer, fn)

    async def issue_sbt(
        self,
        to_address: str,
        course_id: str,
        metadata: str,
        has_gps: bool,
    ) -> str:
        """`issueSBT` is onlyOwner on the registry, so the owner key signs."""
        fn = self._sbt_registry().functions.issueSBT(
            AsyncWeb3.to_checksum_address(to_address),
            course_id,
            metadata,
            has_gps,
        )
        return await self._build_sign_send(self._signer.owner_account, fn)

    async def admin_mint(self, to_address: str, amount_wei: int) -> str:
        """`adminMint` is onlyOwner on the token, so the owner key signs.

        No gas drip for the recipient: minting is paid by the owner, and the
        member's own wallet is only funded when they first transact.
        """
        fn = self._token().functions.adminMint(
            AsyncWeb3.to_checksum_address(to_address), amount_wei
        )
        return await self._build_sign_send(self._signer.owner_account, fn)

    async def transaction_status(self, tx_hash: str) -> TxOutcome:
        try:
            receipt = await self._w3.eth.get_transaction_receipt(HexStr(tx_hash))
        except TransactionNotFound:
            # Not mined, or the load-balanced RPC answered from a node a block
            # behind. Either way, nothing to decide yet.
            return TxOutcome.PENDING
        status = receipt.get("status")
        return TxOutcome.SUCCESS if status == 1 else TxOutcome.REVERTED

    async def has_sbt_for_course(self, holder_address: str, course_id: str) -> bool:
        checksum = AsyncWeb3.to_checksum_address(holder_address)
        held: bool = (
            await self._sbt_registry().functions.hasSBTForCourse(checksum, course_id).call()
        )
        return held

    async def _build_sign_send(
        self, account: Any, fn: Any, *, gas_buffer_bps: int = GAS_BUFFER_BPS
    ) -> str:
        """Build an EIP-1559 tx, sign, submit, return 0x-prefixed hash.

        Over-estimates gas by `gas_buffer_bps` (20 % default) to absorb state
        drift between estimate and inclusion. Unspent gas is refunded.
        """
        nonce = await self._w3.eth.get_transaction_count(account.address, "pending")
        chain_id = await self._w3.eth.chain_id

        tx = await fn.build_transaction(
            {
                "from": account.address,
                "nonce": nonce,
                "chainId": chain_id,
            }
        )
        estimated = await self._w3.eth.estimate_gas(tx)
        tx["gas"] = _with_buffer(estimated, gas_buffer_bps)

        signed = account.sign_transaction(tx)
        tx_hash = await self._w3.eth.send_raw_transaction(signed.raw_transaction)
        return to_hex_string(tx_hash)


def _with_buffer(estimated_gas: int, buffer_bps: int = GAS_BUFFER_BPS) -> int:
    """Pad an estimate so state drift between estimate and inclusion does not
    revert the transaction. Unspent gas is refunded, so padding is cheap."""
    return int(estimated_gas * (10_000 + buffer_bps) / 10_000)
