"""Pydantic configuration models for broker connections (paper and live)."""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, SecretStr

#: Secret-bearing credential fields (held as ``SecretStr``).
_SECRET_FIELDS = ("access_token", "api_secret", "totp_seed", "password")
#: All env-loadable credential fields.
_ENV_FIELDS = ("api_key", "access_token", "client_id", "api_secret", "totp_seed", "password")


class BrokerCredentials(BaseModel):
    """Credentials/keys required to authenticate with a broker.

    Secret fields are ``SecretStr`` so ``repr``/``str``/dumps never reveal them;
    read them explicitly with ``.get_secret_value()``.
    """

    model_config = ConfigDict(validate_assignment=True)

    api_key: str = Field(default="", description="Broker API key / app key")
    access_token: SecretStr = Field(
        default=SecretStr(""), description="OAuth access token (Zerodha/Upstox/others)"
    )
    client_id: str = Field(default="", description="Broker client / user id")
    api_secret: SecretStr = Field(
        default=SecretStr(""), description="API secret (Angel One / IIFL / Kotak)"
    )
    totp_seed: SecretStr = Field(
        default=SecretStr(""),
        description="Base32 RFC 6238 TOTP seed for headless 2FA logins",
    )
    password: SecretStr = Field(
        default=SecretStr(""),
        description="Broker login password (Angel One SmartAPI loginByPassword)",
    )

    @classmethod
    def from_env(
        cls, broker: str, environ: Mapping[str, str] | None = None
    ) -> BrokerCredentials | None:
        """Load credentials from ``TANTRA_<BROKER>_<FIELD>`` environment variables.

        ``TANTRA_<BROKER>_<FIELD>_FILE`` takes precedence (file contents, trailing
        whitespace stripped). Returns ``None`` when neither an API key nor an
        access token is provided.
        """
        env = os.environ if environ is None else environ
        prefix = f"TANTRA_{broker.upper()}_"
        values: dict[str, str] = {}
        for name in _ENV_FIELDS:
            key = prefix + name.upper()
            file_path = env.get(key + "_FILE")
            if file_path:
                values[name] = Path(file_path).read_text(encoding="utf-8").rstrip()
            elif key in env:
                values[name] = env[key]
        if not values.get("api_key") and not values.get("access_token"):
            return None
        return cls.model_validate(values)


def _has_real_secret(raw_credentials: Mapping[str, object]) -> bool:
    for name in _SECRET_FIELDS:
        value = raw_credentials.get(name)
        if isinstance(value, str) and value and not value.startswith("YOUR_"):
            return True
    return False


class AdapterConfig(BaseModel):
    """Connection configuration template for a broker adapter."""

    broker: str
    base_url: str | None = Field(default=None, description="Override the production base URL")
    paper: bool = Field(default=False, description="Route through the paper broker when true")
    credentials: BrokerCredentials = Field(default_factory=BrokerCredentials)

    @classmethod
    def from_toml(cls, path: str | Path) -> AdapterConfig:
        """Load an ``AdapterConfig`` from a TOML template file (stdlib ``tomllib``).

        Templates live in ``configs/*.toml`` and share the shape: a ``broker``
        key, optional ``base_url``/``paper`` flags, and a ``[credentials]``
        table. Parsing is strict — an unknown broker or missing file surfaces
        as a clear error rather than a silent default. On POSIX a file holding
        real (non-placeholder) secrets must not be group/world-accessible.
        """
        file_path = Path(path)
        raw = tomllib.loads(file_path.read_text(encoding="utf-8"))
        raw_credentials = raw.pop("credentials", {})
        # Paper connections carry no broker secrets; templates hold only YOUR_* placeholders.
        if (
            os.name == "posix"
            and raw.get("paper") is not True
            and file_path.stat().st_mode & 0o077
            and _has_real_secret(raw_credentials)
        ):
            raise PermissionError(
                f"credential file {path} must not be group/world-accessible (chmod 600)"
            )
        credentials = BrokerCredentials(**raw_credentials)
        return cls(**raw, credentials=credentials)

    @classmethod
    def load(
        cls,
        broker: str,
        path: str | Path | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> AdapterConfig:
        """Load config from the environment first, then a TOML file fallback."""
        credentials = BrokerCredentials.from_env(broker, environ)
        if credentials is not None:
            return cls(broker=broker, credentials=credentials)
        if path is not None:
            return cls.from_toml(path)
        raise ValueError(f"no credentials found for broker {broker!r} (env or file)")
