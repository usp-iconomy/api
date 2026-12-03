import pytest

from iconomy.peacecoin.fake import FakePeaceCoin
from iconomy.peacecoin.signer import InMemoryKeyStore, SignerService

pytestmark = pytest.mark.asyncio


async def test_fake_health_is_true() -> None:
    adapter = FakePeaceCoin()
    assert await adapter.health() is True


async def test_fake_create_wallet_without_signer_returns_hex_address() -> None:
    adapter = FakePeaceCoin()
    address = await adapter.create_wallet()
    assert address.startswith("0x")
    assert len(address) == 42


async def test_fake_create_wallet_with_signer_persists_in_keystore() -> None:
    store = InMemoryKeyStore()
    signer = SignerService(store, relayer_private_key=None)
    adapter = FakePeaceCoin(signer=signer)

    address = await adapter.create_wallet()

    assert await signer.has_member(address)


async def test_fake_balance_defaults_to_zero_and_credits_add_up() -> None:
    adapter = FakePeaceCoin()
    address = await adapter.create_wallet()

    assert await adapter.get_balance(address) == 0

    adapter.credit(address, 500)
    adapter.credit(address, 250)
    assert await adapter.get_balance(address) == 750


async def test_signer_without_relayer_key_has_no_relayer() -> None:
    signer = SignerService(InMemoryKeyStore(), relayer_private_key=None)
    assert signer.has_relayer is False
    assert signer.relayer_address is None


async def test_signer_with_relayer_key_exposes_address() -> None:
    # Determined by eth_account; the test only checks the shape.
    relayer_key = bytes.fromhex("4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318")
    signer = SignerService(InMemoryKeyStore(), relayer_private_key=relayer_key)

    assert signer.has_relayer is True
    assert signer.relayer_address is not None
    assert signer.relayer_address.startswith("0x")


async def test_signer_account_for_rebuilds_from_store() -> None:
    signer = SignerService(InMemoryKeyStore(), relayer_private_key=None)
    address = await signer.mint_member_account()

    account = await signer.account_for(address)

    assert account is not None
    assert account.address == address


async def test_signer_account_for_unknown_address_is_none() -> None:
    signer = SignerService(InMemoryKeyStore(), relayer_private_key=None)
    assert await signer.account_for("0x0000000000000000000000000000000000000001") is None


async def test_signer_relayer_account_without_key_raises() -> None:
    signer = SignerService(InMemoryKeyStore(), relayer_private_key=None)
    with pytest.raises(RuntimeError, match="Relayer key"):
        _ = signer.relayer_account


async def test_fake_send_with_message_applies_arigato_bonus() -> None:
    adapter = FakePeaceCoin()
    sender = await adapter.create_wallet()
    recipient = await adapter.create_wallet()
    adapter.credit(sender, 1_000)

    tx_hash = await adapter.send_with_message(
        sender, recipient, 100, "mensagem longa o bastante", 0
    )

    # ARIGATO: bonus = amount^2 / balance = 100*100/1000 = 10
    # sender ends with 1000 - 100 + 10 = 910, recipient receives 100.
    assert await adapter.get_balance(sender) == 910
    assert await adapter.get_balance(recipient) == 100
    assert tx_hash.startswith("0x") and len(tx_hash) == 66


async def test_fake_send_with_message_rejects_short_message() -> None:
    adapter = FakePeaceCoin()
    s = await adapter.create_wallet()
    r = await adapter.create_wallet()
    with pytest.raises(ValueError, match="at least 10"):
        await adapter.send_with_message(s, r, 1, "curta", 0)


async def test_fake_send_with_message_rejects_self_transfer() -> None:
    adapter = FakePeaceCoin()
    s = await adapter.create_wallet()
    adapter.credit(s, 100)
    with pytest.raises(ValueError, match="self-transfer"):
        await adapter.send_with_message(s, s, 1, "mensagem longa o bastante", 0)


async def test_fake_send_with_message_rejects_insufficient_balance() -> None:
    adapter = FakePeaceCoin()
    s = await adapter.create_wallet()
    r = await adapter.create_wallet()
    with pytest.raises(ValueError, match="insufficient"):
        await adapter.send_with_message(s, r, 100, "mensagem longa o bastante", 0)


async def test_fake_apply_decay_batch_reduces_balances_by_ten_percent() -> None:
    adapter = FakePeaceCoin()
    a = await adapter.create_wallet()
    b = await adapter.create_wallet()
    adapter.credit(a, 1_000)
    adapter.credit(b, 500)

    await adapter.apply_decay_batch([a, b])

    assert await adapter.get_balance(a) == 900
    assert await adapter.get_balance(b) == 450


async def test_fake_apply_decay_floors_at_zero() -> None:
    adapter = FakePeaceCoin()
    a = await adapter.create_wallet()
    # balance stays at zero after decay; no underflow.
    await adapter.apply_decay_batch([a])
    assert await adapter.get_balance(a) == 0


# --- Gas drip (D2 custodial) ------------------------------------------------


def _chain_adapter_with_balance(balance_wei: int, *, relayer: bytes | None):
    """ChainPeaceCoin whose RPC reports a fixed ETH balance for any address."""
    from unittest.mock import MagicMock

    from iconomy.peacecoin.chain import ChainPeaceCoin

    signer = SignerService(InMemoryKeyStore(), relayer_private_key=relayer)
    adapter = ChainPeaceCoin(
        rpc_url="http://unused",
        token_address="0xeCc07c56B92eb6FcF1Fe276d306D236285721F5B",
        signer=signer,
    )

    sent: list[object] = []

    class _Eth:
        async def get_balance(self, address: str) -> int:
            return balance_wei

        async def send_raw_transaction(self, raw: object) -> object:
            sent.append(raw)
            raise AssertionError("drip should not reach the network in this test")

    fake = MagicMock()
    fake.eth = _Eth()
    adapter._w3 = fake  # type: ignore[assignment]
    return adapter, signer, sent


async def test_ensure_gas_is_a_noop_when_balance_is_sufficient() -> None:
    from iconomy.peacecoin.chain import GAS_DRIP_THRESHOLD_WEI

    adapter, _signer, sent = _chain_adapter_with_balance(GAS_DRIP_THRESHOLD_WEI, relayer=None)
    # No relayer configured, but the balance is fine so no drip is attempted.
    await adapter._ensure_gas("0x" + "1" * 40)
    assert sent == []


async def test_ensure_gas_raises_a_clear_error_without_a_relayer() -> None:
    adapter, _signer, _sent = _chain_adapter_with_balance(0, relayer=None)
    with pytest.raises(RuntimeError, match="no relayer is configured"):
        await adapter._ensure_gas("0x" + "1" * 40)


# --- EIP-1559 fee caps on the gas drip --------------------------------------
#
# A drip priced at `eth_gasPrice` becomes unmineable as soon as the base fee
# ticks up, and then blocks the relayer's nonce — stalling every later drip
# and the decay keeper. Observed on Sepolia; these pin the fix.


def _adapter_with_fees(*, base_fee: int | None, priority_fee: int | object):
    from unittest.mock import MagicMock

    from iconomy.peacecoin.chain import ChainPeaceCoin

    adapter = ChainPeaceCoin(
        rpc_url="http://unused",
        token_address="0xeCc07c56B92eb6FcF1Fe276d306D236285721F5B",
        signer=SignerService(InMemoryKeyStore(), relayer_private_key=None),
    )

    class _Eth:
        async def get_block(self, _which: str) -> dict[str, int | None]:
            return {"baseFeePerGas": base_fee}

        @property
        async def max_priority_fee(self) -> int:
            if isinstance(priority_fee, Exception):
                raise priority_fee
            return int(priority_fee)  # type: ignore[arg-type]

        @property
        async def gas_price(self) -> int:
            return 7_000

    fake = MagicMock()
    fake.eth = _Eth()
    adapter._w3 = fake  # type: ignore[assignment]
    return adapter


async def test_fee_caps_leave_room_for_the_base_fee_to_climb() -> None:
    from iconomy.peacecoin.chain import BASE_FEE_HEADROOM

    adapter = _adapter_with_fees(base_fee=3_000, priority_fee=2_000_000)
    max_fee, priority = await adapter._fee_caps()

    assert priority == 2_000_000
    assert max_fee == 3_000 * BASE_FEE_HEADROOM + 2_000_000
    # The whole point: still mineable after the base fee doubles.
    assert max_fee > 3_000 * 2


async def test_fee_caps_floor_a_zero_tip() -> None:
    from iconomy.peacecoin.chain import MIN_PRIORITY_FEE_WEI

    adapter = _adapter_with_fees(base_fee=3_000, priority_fee=0)
    _max_fee, priority = await adapter._fee_caps()

    assert priority == MIN_PRIORITY_FEE_WEI


async def test_fee_caps_survive_a_node_without_priority_fee_support() -> None:
    from iconomy.peacecoin.chain import MIN_PRIORITY_FEE_WEI

    adapter = _adapter_with_fees(base_fee=3_000, priority_fee=ValueError("unsupported"))
    _max_fee, priority = await adapter._fee_caps()

    assert priority == MIN_PRIORITY_FEE_WEI


async def test_fee_caps_fall_back_to_a_buffered_legacy_price_before_london() -> None:
    from iconomy.peacecoin.chain import BASE_FEE_HEADROOM

    adapter = _adapter_with_fees(base_fee=None, priority_fee=1)
    max_fee, _priority = await adapter._fee_caps()

    assert max_fee == 7_000 * BASE_FEE_HEADROOM


async def test_the_stranded_sepolia_price_would_now_be_outbid() -> None:
    """The exact numbers from the smoke run: a drip signed at 3033 wei while
    the base fee was 3352 could never be included."""
    adapter = _adapter_with_fees(base_fee=3_352, priority_fee=0)
    max_fee, _priority = await adapter._fee_caps()

    assert 3_033 < 3_352  # what went wrong
    assert max_fee > 3_352  # what the fix guarantees
