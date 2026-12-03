from functools import lru_cache
from typing import Annotated, Literal

from pydantic import HttpUrl, PostgresDsn, RedisDsn, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

Environment = Literal["local", "ci", "staging", "production"]
PeaceCoinAdapter = Literal["fake", "http", "chain"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: Environment = "local"
    debug: bool = False
    log_level: str = "INFO"

    database_url: PostgresDsn
    database_echo: bool = False

    redis_url: RedisDsn

    peacecoin_adapter: PeaceCoinAdapter = "fake"
    peacecoin_base_url: HttpUrl | None = None
    peacecoin_api_key: SecretStr | None = None
    # Chain adapter settings (adapter="chain", pilot on Sepolia).
    peacecoin_rpc_url: HttpUrl | None = None
    peacecoin_chain_id: int | None = None
    peacecoin_token_address: str | None = None
    peacecoin_sbt_registry_address: str | None = None
    peacecoin_relayer_private_key: SecretStr | None = None
    # Fernet key (urlsafe base64, 32 bytes) that encrypts member signing keys
    # at rest. Without it the API falls back to an in-memory store, which loses
    # every member wallet on restart — fine for tests, never for a pilot.
    peacecoin_key_encryption_key: SecretStr | None = None
    # Contract owner key. Separate from the relayer on purpose: the relayer
    # only pays gas, while this key can mint supply and issue Token Alma.
    peacecoin_owner_private_key: SecretStr | None = None

    # Fase C — courses
    # Welcome grant (pilot). Someone who registers starts with nothing, and
    # nothing is what they can do: access is earned by circulating, and you
    # cannot circulate zero. Set to 0 to switch the whole thing off.
    welcome_grant_tokens: int = 0
    # Who gets it. Empty means everyone who registers. The list exists because
    # self-registration is open and each new member costs the relayer gas, so
    # a pilot invites rather than admits.
    # NoDecode: without it pydantic-settings tries to read the env value as
    # JSON before any validator runs, and a plain comma-separated list fails.
    welcome_grant_email_allowlist: Annotated[list[str], NoDecode] = []

    # Below this the relayer can no longer drip gas to new members, so every
    # first transaction stalls. In ETH.
    relayer_min_eth: float = 0.02
    # Where operational alarms go (gas low, intent stuck). Empty: log only.
    alert_webhook_url: SecretStr | None = None

    completion_check_interval_minutes: int = 5
    distribution_code_validity_days: int = 90
    distribution_code_tokens: int = 100
    distribution_code_max_redeems: int = 50

    oidc_issuer: HttpUrl
    oidc_audience: str = "iconomy-api"
    oidc_jwks_uri: HttpUrl | None = None
    oidc_algorithms: list[str] = ["RS256"]
    oidc_jwks_cache_seconds: int = 300
    oidc_leeway_seconds: int = 10

    institutional_email_domain: str = "usp.br"

    @field_validator(
        "peacecoin_base_url",
        "peacecoin_api_key",
        "peacecoin_rpc_url",
        "peacecoin_token_address",
        "peacecoin_sbt_registry_address",
        "peacecoin_relayer_private_key",
        "peacecoin_key_encryption_key",
        "peacecoin_owner_private_key",
        "alert_webhook_url",
        "oidc_jwks_uri",
        mode="before",
    )
    @classmethod
    def _empty_string_is_none(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("welcome_grant_email_allowlist", mode="before")
    @classmethod
    def _split_emails(cls, value: object) -> object:
        """Accept `a@x.org,b@y.org` as well as a JSON list.

        Whoever edits the server's .env should not have to write JSON, and a
        stray space must not quietly exclude someone from the pilot.
        """
        if isinstance(value, str):
            return [item.strip().lower() for item in value.split(",") if item.strip()]
        return value

    @property
    def is_local(self) -> bool:
        return self.env in ("local", "ci")

    @property
    def jwks_uri(self) -> str:
        if self.oidc_jwks_uri is not None:
            return str(self.oidc_jwks_uri)
        return f"{str(self.oidc_issuer).rstrip('/')}/protocol/openid-connect/certs"

    @property
    def issuer(self) -> str:
        return str(self.oidc_issuer).rstrip("/")


@lru_cache
def get_settings() -> Settings:
    return Settings()
