"""Relayer gas alarm (Bloco 4.3).

The relayer pays the gas that lets every new member make their first
transaction. When it runs dry, nothing fails loudly — members just silently
cannot transact. This watches its ETH balance and alerts before that happens.

The alert fires at most once an hour per address, so a balance that sits below
the threshold does not flood the channel every 15 minutes.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from web3 import AsyncHTTPProvider, AsyncWeb3

if TYPE_CHECKING:
    from eth_typing import ChecksumAddress

from iconomy.config import Settings
from iconomy.core.logging import get_logger
from iconomy.ops.alerts import Alerter

logger = get_logger(__name__)

_ALERT_INTERVAL_SECONDS = 3600.0


class SignerBalanceWatch:
    def __init__(self, settings: Settings, alerter: Alerter) -> None:
        self._settings = settings
        self._alerter = alerter
        self._last_alert_at: dict[str, float] = {}

    async def tick(self) -> int:
        """Check the relayer (and owner, for context). Returns how many
        addresses were below their threshold."""
        if self._settings.peacecoin_rpc_url is None:
            return 0
        w3 = AsyncWeb3(AsyncHTTPProvider(str(self._settings.peacecoin_rpc_url)))

        low = 0
        checks = [
            (
                "relayer",
                self._settings.peacecoin_relayer_private_key,
                self._settings.relayer_min_eth,
            ),
            # The owner signs grants and SBTs; warn well before it empties too.
            ("owner", self._settings.peacecoin_owner_private_key, self._settings.relayer_min_eth),
        ]
        for name, key, min_eth in checks:
            if key is None:
                continue
            # eth_account already returns an EIP-55 checksummed address.
            address = _address_of(key.get_secret_value())
            wei = await w3.eth.get_balance(_cast_address(address))
            eth = wei / 10**18
            if eth < min_eth:
                low += 1
                logger.error(
                    "signer_balance_low", signer=name, address=address, eth=eth, min_eth=min_eth
                )
                await self._maybe_alert(name, address, eth, min_eth)
        return low

    async def _maybe_alert(self, name: str, address: str, eth: float, min_eth: float) -> None:
        now = time.monotonic()
        last = self._last_alert_at.get(address)
        if last is not None and now - last < _ALERT_INTERVAL_SECONDS:
            return
        self._last_alert_at[address] = now
        await self._alerter.send(
            f"Saldo de gas baixo: {name} ({address[:10]}…) com {eth:.4f} ETH, "
            f"mínimo {min_eth}. Recarregue antes que pare de funcionar."
        )


def _cast_address(address: str) -> ChecksumAddress:
    # eth_account already returns an EIP-55 checksummed string; re-running the
    # checksum keeps the type exact without touching the network.
    return AsyncWeb3.to_checksum_address(address)


def _address_of(private_key: str) -> str:
    from eth_account import Account

    account = Account.from_key(private_key if private_key.startswith("0x") else "0x" + private_key)
    address: str = account.address
    return address
