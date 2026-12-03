"""Alerter (Bloco 4.1/4.3) and the relayer gas alarm (Bloco 4.3)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr

from iconomy.config import Settings
from iconomy.ops.alerts import Alerter
from iconomy.ops.gas_watch import SignerBalanceWatch

# A throwaway key; its address is deterministic, nothing is signed with it.
_RELAYER_KEY = "0x" + "1" * 64


async def test_an_alerter_without_a_webhook_is_a_noop() -> None:
    # Must not raise and must not try to POST anywhere.
    await Alerter(None).send("qualquer coisa")
    assert Alerter(None).enabled is False


async def test_a_failed_post_is_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Boom:
        async def __aenter__(self) -> _Boom:
            return self

        async def __aexit__(self, *a: object) -> None:
            return None

        async def post(self, *a: object, **k: object) -> object:
            raise RuntimeError("canal fora do ar")

    monkeypatch.setattr("iconomy.ops.alerts.httpx.AsyncClient", lambda **k: _Boom())
    # The alert channel being down must not raise into the caller.
    await Alerter("https://hook.example/x").send("aviso")


def _gas_settings(settings: Settings, **overrides: object) -> Settings:
    base: dict[str, Any] = {
        "peacecoin_adapter": "chain",
        "peacecoin_rpc_url": "http://unused",
        "peacecoin_relayer_private_key": SecretStr(_RELAYER_KEY),
        "peacecoin_owner_private_key": None,
        "relayer_min_eth": 0.02,
    }
    base.update(overrides)
    return settings.model_copy(update=base)


class _CapturingAlerter(Alerter):
    def __init__(self) -> None:
        super().__init__("https://hook.example/x")
        self.messages: list[str] = []

    async def send(self, message: str) -> None:
        self.messages.append(message)


class _Web3Shim:
    """Stands in for AsyncWeb3: callable as the constructor, and carries the
    static `to_checksum_address` the watch uses."""

    def __init__(self, eth: object) -> None:
        self._eth = eth

    def __call__(self, *_a: object, **_k: object) -> _Web3Shim:
        return self

    @property
    def eth(self) -> object:
        return self._eth

    @staticmethod
    def to_checksum_address(address: str) -> str:
        return address


async def test_a_healthy_relayer_raises_no_alarm(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Eth:
        async def get_balance(self, _address: object) -> int:
            return 10**18  # 1 ETH

    monkeypatch.setattr("iconomy.ops.gas_watch.AsyncWeb3", _Web3Shim(_Eth()))

    alerter = _CapturingAlerter()
    watch = SignerBalanceWatch(_gas_settings(settings), alerter)

    assert await watch.tick() == 0
    assert alerter.messages == []


async def test_a_low_relayer_alerts_once_per_hour(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Eth:
        async def get_balance(self, _address: object) -> int:
            return 10**15  # 0.001 ETH, below 0.02

    monkeypatch.setattr("iconomy.ops.gas_watch.AsyncWeb3", _Web3Shim(_Eth()))

    alerter = _CapturingAlerter()
    watch = SignerBalanceWatch(_gas_settings(settings), alerter)

    assert await watch.tick() == 1
    # A second tick right away must not alert again — the channel would flood.
    assert await watch.tick() == 1
    assert len(alerter.messages) == 1
    assert "gas" in alerter.messages[0].lower()
