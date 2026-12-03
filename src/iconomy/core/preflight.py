"""Startup guards (Bloco 4.2).

Some misconfigurations are survivable in development and catastrophic in
production. The worst is losing the custodial member wallets: fall back to the
in-memory key store, or lose the encryption key, and every member's wallet is
gone on the next restart. The fake adapter in a real environment is just as
bad — balances that exist nowhere.

So in `staging` and `production` the app refuses to start rather than come up
subtly broken. In `local`/`ci` these are warnings, because tests and the fake
adapter run there by design.
"""

from __future__ import annotations

from iconomy.config import Settings
from iconomy.core.logging import get_logger

logger = get_logger(__name__)


class StartupConfigError(RuntimeError):
    """A configuration that must not reach a real environment."""


def check_startup_config(settings: Settings) -> None:
    """Raise in staging/production on a dangerous configuration; warn otherwise.

    Called by both the API and the worker at startup — whichever comes up on a
    broken config should be the one to stop.
    """
    problems: list[str] = []

    if settings.peacecoin_adapter == "fake":
        problems.append(
            "peacecoin_adapter is 'fake' — balances would exist only in memory. Set it to 'chain'."
        )
    if settings.peacecoin_key_encryption_key is None:
        problems.append(
            "peacecoin_key_encryption_key is unset — the key store falls back to "
            "memory and every member wallet is lost on restart."
        )
    if settings.peacecoin_relayer_private_key is None:
        problems.append("peacecoin_relayer_private_key is unset — no gas can be dripped.")
    if settings.peacecoin_owner_private_key is None:
        problems.append(
            "peacecoin_owner_private_key is unset — grants and SBT issuance cannot be signed."
        )
    if not settings.peacecoin_token_address:
        problems.append("peacecoin_token_address is empty.")
    if not settings.peacecoin_sbt_registry_address:
        problems.append("peacecoin_sbt_registry_address is empty.")

    if not problems:
        return

    if settings.env in ("staging", "production"):
        joined = "\n  - ".join(problems)
        raise StartupConfigError(f"Refusing to start in {settings.env} with:\n  - {joined}")
    for problem in problems:
        logger.warning("startup_config_warning", detail=problem)
