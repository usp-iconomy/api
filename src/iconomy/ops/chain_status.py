"""`python -m iconomy.ops.chain_status` — read-only health of the chain side.

Run this before a deploy, before inviting testers, and whenever something
on-chain looks wrong. It answers the four questions that explain most
failures: is the RPC reachable, can we still sign as owner, is there gas
left, and is the decay interval what we think it is.

Prints addresses, never keys.
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any

from pydantic import SecretStr
from web3 import AsyncHTTPProvider, AsyncWeb3

from iconomy.config import Settings, get_settings
from iconomy.peacecoin.chain import SBT_REGISTRY_ABI, TOKEN_ABI
from iconomy.peacecoin.signer import InMemoryKeyStore, SignerService

OK = "OK"
FAIL = "FALHA"

# Below this the relayer can no longer fund new members (see check_signer_balances).
RELAYER_MIN_ETH = 0.02

_OWNABLE_ABI: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "owner",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "address"}],
    }
]

_SUPPLY_ABI: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "totalSupply",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "type": "function",
        "name": "decayInterval",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "type": "function",
        "name": "decayRateBps",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "type": "function",
        "name": "quilombolaDecayRateBps",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint256"}],
    },
]


class _Report:
    """Collects lines and whether anything failed, so the exit code is useful
    in a deploy script."""

    def __init__(self) -> None:
        self.failed = False

    def line(self, label: str, value: object) -> None:
        print(f"  {label:.<42} {value}")

    def check(self, label: str, passed: bool, value: object) -> None:
        if not passed:
            self.failed = True
        print(f"  {label:.<42} {value}  [{OK if passed else FAIL}]")

    def section(self, title: str) -> None:
        print(f"\n{title}")


async def _read_or_none(call: Any) -> Any:
    """Contract reads that the deployed version may not expose should not
    bring the whole report down."""
    try:
        return await call
    except Exception:
        return None


async def run(settings: Settings) -> int:
    report = _Report()

    if settings.peacecoin_adapter != "chain":
        print(f"adaptador = {settings.peacecoin_adapter!r}; nada a verificar on-chain.")
        return 0
    if settings.peacecoin_rpc_url is None:
        print("peacecoin_rpc_url não configurada.")
        return 1

    w3 = AsyncWeb3(AsyncHTTPProvider(str(settings.peacecoin_rpc_url)))

    report.section("Rede")
    try:
        chain_id = await w3.eth.chain_id
        block = await w3.eth.block_number
    except Exception as exc:
        print(f"  RPC inacessível: {exc}")
        return 1
    report.check("chain id", chain_id == settings.peacecoin_chain_id, chain_id)
    report.line("bloco atual", block)

    # An empty store on purpose: this report reads only the relayer and owner
    # addresses, so going through the real key store would warn about
    # persistence that is irrelevant here.
    signer = SignerService(
        InMemoryKeyStore(),
        relayer_private_key=_key(settings.peacecoin_relayer_private_key),
        owner_private_key=_key(settings.peacecoin_owner_private_key),
    )

    report.section("Chaves e saldo de gas")
    relayer_eth = 0.0
    if signer.has_relayer:
        address = signer.relayer_address
        assert address is not None
        wei = await w3.eth.get_balance(AsyncWeb3.to_checksum_address(address))
        relayer_eth = float(AsyncWeb3.from_wei(wei, "ether"))
        report.line("relayer", address)
        report.check(
            f"saldo do relayer (mín. {RELAYER_MIN_ETH})",
            relayer_eth >= RELAYER_MIN_ETH,
            f"{relayer_eth:.6f} ETH",
        )
    else:
        report.check("relayer configurado", False, "ausente")

    owner_address = signer.owner_address
    if owner_address is not None:
        wei = await w3.eth.get_balance(AsyncWeb3.to_checksum_address(owner_address))
        report.line("owner", owner_address)
        report.line("saldo do owner", f"{float(AsyncWeb3.from_wei(wei, 'ether')):.6f} ETH")
    else:
        report.check("owner configurado", False, "ausente")

    report.section("Contratos")
    for label, address, abi in (
        ("UAIFAIToken", settings.peacecoin_token_address, TOKEN_ABI),
        ("SBTRegistry", settings.peacecoin_sbt_registry_address, SBT_REGISTRY_ABI),
    ):
        if not address:
            report.check(f"{label} endereço", False, "ausente")
            continue
        checksum = AsyncWeb3.to_checksum_address(address)
        report.line(f"{label} endereço", checksum)
        contract = w3.eth.contract(address=checksum, abi=[*abi, *_OWNABLE_ABI])
        on_chain_owner = await _read_or_none(contract.functions.owner().call())
        if on_chain_owner is None:
            report.check(f"{label} owner()", False, "não foi possível ler")
            continue
        matches = owner_address is not None and on_chain_owner.lower() == owner_address.lower()
        report.check(
            f"{label} owner() bate com a chave",
            matches,
            on_chain_owner if not matches else "sim",
        )

    if settings.peacecoin_token_address:
        token = w3.eth.contract(
            address=AsyncWeb3.to_checksum_address(settings.peacecoin_token_address),
            abi=[*TOKEN_ABI, *_SUPPLY_ABI],
        )
        report.section("Parâmetros do token")
        supply = await _read_or_none(token.functions.totalSupply().call())
        if supply is not None:
            report.line("fornecimento total", f"{supply / 10**18:,.0f} UAIFAI")
        interval = await _read_or_none(token.functions.decayInterval().call())
        if interval is not None:
            days = interval / 86_400
            # 60s is the value the smoke test sets temporarily; leaving it there
            # would decay every tester's balance to nothing.
            report.check(
                "decayInterval",
                interval >= 86_400,
                f"{interval}s ({days:.2f} dias)",
            )
        for label, fn in (
            ("taxa padrão", "decayRateBps"),
            ("taxa quilombola", "quilombolaDecayRateBps"),
        ):
            value = await _read_or_none(getattr(token.functions, fn)().call())
            if value is not None:
                report.line(label, f"{value} bps ({value / 100:.2f}%)")

    print()
    if report.failed:
        print("Há verificações em FALHA — resolva antes de seguir.")
        return 1
    print("Tudo OK.")
    return 0


def _key(secret: SecretStr | None) -> bytes | None:
    if secret is None:
        return None
    value = secret.get_secret_value().strip()
    return bytes.fromhex(value.removeprefix("0x")) if value else None


def main() -> None:
    sys.exit(asyncio.run(run(get_settings())))


if __name__ == "__main__":
    main()
