"""Startup guards (Bloco 4.2). A broken config must stop staging/production
before it surfaces as lost member wallets."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from iconomy.app import create_app
from iconomy.config import Settings
from iconomy.core.preflight import StartupConfigError, check_startup_config


def _chain_settings(settings: Settings, **overrides: object) -> Settings:
    base = {
        "peacecoin_adapter": "chain",
        "peacecoin_key_encryption_key": SecretStr("k" * 32),
        "peacecoin_relayer_private_key": SecretStr("0x" + "1" * 64),
        "peacecoin_owner_private_key": SecretStr("0x" + "2" * 64),
        "peacecoin_token_address": "0x" + "a" * 40,
        "peacecoin_sbt_registry_address": "0x" + "b" * 40,
    }
    base.update(overrides)
    return settings.model_copy(update=base)


def test_a_complete_chain_config_passes(settings: Settings) -> None:
    check_startup_config(_chain_settings(settings, env="production"))  # does not raise


@pytest.mark.parametrize(
    "overrides",
    [
        {"peacecoin_adapter": "fake"},
        {"peacecoin_key_encryption_key": None},
        {"peacecoin_relayer_private_key": None},
        {"peacecoin_owner_private_key": None},
        {"peacecoin_token_address": ""},
        {"peacecoin_sbt_registry_address": ""},
    ],
)
def test_staging_refuses_to_start_on_a_dangerous_config(
    settings: Settings, overrides: dict[str, object]
) -> None:
    broken = _chain_settings(settings, env="staging", **overrides)
    with pytest.raises(StartupConfigError):
        check_startup_config(broken)


def test_the_message_names_every_problem_at_once(settings: Settings) -> None:
    broken = _chain_settings(
        settings, env="production", peacecoin_adapter="fake", peacecoin_owner_private_key=None
    )
    with pytest.raises(StartupConfigError) as exc:
        check_startup_config(broken)
    assert "adapter" in str(exc.value)
    assert "owner" in str(exc.value)


def test_local_only_warns(settings: Settings, caplog: pytest.LogCaptureFixture) -> None:
    # The fake adapter in local is normal — a warning, never a refusal.
    check_startup_config(settings.model_copy(update={"env": "local", "peacecoin_adapter": "fake"}))


def test_api_refuses_unsafe_staging_config_before_startup(settings: Settings) -> None:
    with pytest.raises(StartupConfigError):
        create_app(settings.model_copy(update={"env": "staging", "peacecoin_adapter": "fake"}))
