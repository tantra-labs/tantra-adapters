"""Credential redaction: SecretStr fields, scrubbed reprs/errors, env/file loading."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic import SecretStr

from tantra_adapters.common.auth import SessionState, _require
from tantra_adapters.common.config import AdapterConfig, BrokerCredentials
from tantra_adapters.common.errors import BrokerApiError

TOTP = "TOTPSEED123XYZ"
PW = "pw-hunter2"
TOK = "tok-abc-999"
SEC = "sec-xyz-777"


def _creds() -> BrokerCredentials:
    return BrokerCredentials(
        api_key="k",
        access_token=SecretStr(TOK),
        api_secret=SecretStr(SEC),
        totp_seed=SecretStr(TOTP),
        password=SecretStr(PW),
    )


def test_secrets_not_in_any_rendering() -> None:
    creds = _creds()
    for text in (repr(creds), str(creds), str(creds.model_dump()), creds.model_dump_json()):
        for secret in (TOTP, PW, TOK, SEC):
            assert secret not in text


def test_validate_assignment_coerces_to_secretstr() -> None:
    creds = _creds()
    creds.access_token = "tok-new"  # type: ignore[assignment]
    assert isinstance(creds.access_token, SecretStr)
    assert creds.access_token.get_secret_value() == "tok-new"


def test_session_state_repr_redacted() -> None:
    text = repr(SessionState(access_token=TOK, feed_token="feed-1"))
    assert TOK not in text
    assert "feed-1" not in text


def test_broker_api_error_scrubs_message_keeps_detail() -> None:
    detail = {"message": "bad", "data": {"jwtToken": TOK}}
    err = BrokerApiError(401, detail)
    assert TOK not in str(err)
    assert "bad" in str(err)
    assert err.detail == detail


def test_require_does_not_echo_values() -> None:
    with pytest.raises(ValueError) as exc:
        _require({"data": {"refreshToken": TOK}}, "jwtToken")
    assert TOK not in str(exc.value)


def test_from_env_and_file_precedence(tmp_path: Path) -> None:
    env = {
        "TANTRA_ZERODHA_API_KEY": "kk",
        "TANTRA_ZERODHA_ACCESS_TOKEN": "from-env",
        "TANTRA_ZERODHA_API_SECRET": SEC,
    }
    creds = BrokerCredentials.from_env("zerodha", env)
    assert creds is not None
    assert creds.api_key == "kk"
    assert creds.access_token.get_secret_value() == "from-env"
    assert creds.api_secret.get_secret_value() == SEC

    secret_file = tmp_path / "tok"
    secret_file.write_text("from-file\n")
    env["TANTRA_ZERODHA_ACCESS_TOKEN_FILE"] = str(secret_file)
    creds = BrokerCredentials.from_env("zerodha", env)
    assert creds is not None
    assert creds.access_token.get_secret_value() == "from-file"


def test_from_env_none_when_unset() -> None:
    assert BrokerCredentials.from_env("zerodha", {}) is None


def _write_toml(path: Path, mode: int) -> Path:
    path.write_text(f'broker = "dhan"\n[credentials]\naccess_token = "{TOK}"\n')
    path.chmod(mode)
    return path


def test_load_env_over_file_and_file_fallback(tmp_path: Path) -> None:
    f = _write_toml(tmp_path / "c.toml", 0o600)
    cfg = AdapterConfig.load("dhan", f, {"TANTRA_DHAN_ACCESS_TOKEN": "env-tok"})
    assert cfg.credentials.access_token.get_secret_value() == "env-tok"
    cfg = AdapterConfig.load("dhan", f, {})
    assert cfg.credentials.access_token.get_secret_value() == TOK
    with pytest.raises(ValueError, match="dhan"):
        AdapterConfig.load("dhan", None, {})


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions only")
def test_from_toml_permission_check(tmp_path: Path) -> None:
    with pytest.raises(PermissionError):
        AdapterConfig.from_toml(_write_toml(tmp_path / "a.toml", 0o644))
    cfg = AdapterConfig.from_toml(_write_toml(tmp_path / "b.toml", 0o600))
    assert cfg.credentials.access_token.get_secret_value() == TOK


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions only")
def test_from_toml_paper_config_skips_permission_check(tmp_path: Path) -> None:
    path = tmp_path / "paper.toml"
    path.write_text('broker = "paper"\npaper = true\n[credentials]\naccess_token = "paper-sim"\n')
    path.chmod(0o644)
    cfg = AdapterConfig.from_toml(path)
    assert cfg.paper is True
