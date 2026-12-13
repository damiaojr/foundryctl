"""Tests for config loading/saving/validation and 0600 secrets + redaction."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from foundryctl.config import get_config_value, load_config, save_config, set_config_value, validate_config
from foundryctl.errors import ConfigError, SecretError
from foundryctl.models import AppConfig
from foundryctl.paths import FoundryPaths
from foundryctl.secrets import (
    get_secrets_status,
    load_secrets,
    redact,
    redact_data,
    set_secret,
    unset_secret,
)


def test_config_round_trip_and_dotted_keys(isolated_xdg: FoundryPaths) -> None:
    cfg = load_config(isolated_xdg)
    assert cfg.server.port == 30000
    assert cfg.tunnel.mode == "quick"

    updated, val = set_config_value("server.port", "31234", isolated_xdg)
    assert val == 31234
    assert updated.server.port == 31234
    assert get_config_value(load_config(isolated_xdg), "server.port") == 31234

    updated, mode = set_config_value("tunnel.mode", "named", isolated_xdg)
    assert mode == "named"
    valid, issues, _ = validate_config(isolated_xdg)
    assert not valid
    assert any("tunnel.hostname" in item for item in issues)

    set_config_value("tunnel.hostname", "https://vtt.example.com/", isolated_xdg)
    reloaded = load_config(isolated_xdg)
    assert reloaded.tunnel.hostname == "vtt.example.com"
    valid, issues, _ = validate_config(isolated_xdg)
    assert valid
    assert issues == []


def test_config_rejects_invalid_keys_and_values(isolated_xdg: FoundryPaths) -> None:
    with pytest.raises(ConfigError):
        set_config_value("badkey", "123", isolated_xdg)
    with pytest.raises(ConfigError):
        set_config_value("server.unknown_field", "123", isolated_xdg)
    with pytest.raises(ConfigError):
        set_config_value("server.port", "99999", isolated_xdg)
    with pytest.raises(ConfigError):
        set_config_value("tunnel.mode", "invalid_mode", isolated_xdg)
    with pytest.raises(ConfigError):
        set_config_value("server.minify_static_files", "maybe", isolated_xdg)
    # m6: reject leading '-' and unsafe identifier names
    with pytest.raises(ConfigError):
        set_config_value("server.pod_name", "--evil-flag", isolated_xdg)
    with pytest.raises(ConfigError):
        set_config_value("server.container_name", "bad/name", isolated_xdg)
    with pytest.raises(ConfigError):
        set_config_value("agent.window_title", "-title", isolated_xdg)
    with pytest.raises(ConfigError):
        set_config_value("agent.model", "--dangerously-skip-permissions", isolated_xdg)

    # m6: non-BMP Unicode round-trips cleanly in TOML (no invalid \uD8xx UTF-16 surrogates)
    set_config_value("server.image", "docker.io/felddy/foundryvtt:🎲-release", isolated_xdg)
    raw_toml = isolated_xdg.config_file.read_text(encoding="utf-8")
    assert "\\ud8" not in raw_toml.lower()
    assert load_config(isolated_xdg).server.image == "docker.io/felddy/foundryvtt:🎲-release"

    # Corrupt TOML fails cleanly
    save_config(AppConfig(), isolated_xdg)
    isolated_xdg.config_file.write_text("[server\nport = ", encoding="utf-8")
    valid, issues, cfg = validate_config(isolated_xdg)
    assert not valid
    assert cfg is None
    assert issues


def test_secrets_0600_atomic_and_auth_modes(isolated_xdg: FoundryPaths) -> None:
    # Initially unconfigured
    st0 = get_secrets_status(isolated_xdg)
    assert st0["configured"] is False
    assert st0["auth_mode"] == "none"

    # Local cache fallback detection
    cache_zip = isolated_xdg.cache_dir / "FoundryVTT-12.331.zip"
    cache_zip.write_bytes(b"PK\x03\x04fake")
    st_cache = get_secrets_status(isolated_xdg)
    assert st_cache["configured"] is True
    assert st_cache["auth_mode"] == "local_cache"
    cache_zip.unlink()

    # Release URL mode
    set_secret("FOUNDRY_RELEASE_URL", "https://foundryvtt.com/releases/download?token=abc=123", isolated_xdg)
    mode = stat.S_IMODE(os.stat(isolated_xdg.secrets_file).st_mode)
    assert mode == 0o600
    st_url = get_secrets_status(isolated_xdg)
    assert st_url["auth_mode"] == "release_url"
    assert st_url["permissions_ok"] is True

    # Credentials mode takes precedence
    set_secret("FOUNDRY_USERNAME", "dm_hero", isolated_xdg)
    set_secret("FOUNDRY_PASSWORD", "s3cr3t!pass=word", isolated_xdg)
    st_creds = get_secrets_status(isolated_xdg)
    assert st_creds["auth_mode"] == "credentials"
    assert st_creds["keys"]["FOUNDRY_USERNAME"] is True
    assert st_creds["keys"]["FOUNDRY_PASSWORD"] is True
    # Ensure secrets status never exposes values
    assert "s3cr3t!pass=word" not in str(st_creds)
    assert "dm_hero" not in str(st_creds)

    loaded = load_secrets(isolated_xdg)
    assert loaded["FOUNDRY_PASSWORD"] == "s3cr3t!pass=word"
    assert loaded["FOUNDRY_RELEASE_URL"] == "https://foundryvtt.com/releases/download?token=abc=123"

    # Unset removes key and keeps 0600
    assert unset_secret("FOUNDRY_PASSWORD", isolated_xdg) is True
    assert unset_secret("FOUNDRY_PASSWORD", isolated_xdg) is False
    assert stat.S_IMODE(os.stat(isolated_xdg.secrets_file).st_mode) == 0o600


def test_secrets_validation_and_redaction(isolated_xdg: FoundryPaths) -> None:
    with pytest.raises(SecretError):
        set_secret("RANDOM_KEY", "abc", isolated_xdg)
    with pytest.raises(SecretError):
        set_secret("FOUNDRY_PASSWORD", "line1\nline2", isolated_xdg)
    with pytest.raises(SecretError):
        set_secret("FOUNDRY_PASSWORD", "", isolated_xdg)

    secrets = {
        "FOUNDRY_USERNAME": "dm",
        "FOUNDRY_PASSWORD": 'my/super+"secret"\\pw',
        "CLOUDFLARE_TUNNEL_TOKEN": "eyJ_long_token_xyz",
    }
    raw = (
        'dm admin auth failed for my/super+"secret"\\pw '
        'json=my/super+\\"secret\\"\\\\pw and token eyJ_long_token_xyz'
    )
    scrubbed = redact(raw, secrets)
    # M9: FOUNDRY_USERNAME ("dm") must NOT be globally redacted from logs!
    assert scrubbed.startswith("dm admin auth failed")
    assert 'my/super+"secret"\\pw' not in scrubbed
    assert 'my/super+\\"secret\\"\\\\pw' not in scrubbed
    assert "eyJ_long_token_xyz" not in scrubbed
    assert scrubbed.count("[REDACTED]") == 3

    nested = {"logs": ['pw=my/super+"secret"\\pw', "user=dm"], "token": "eyJ_long_token_xyz"}
    scrubbed_nested = redact_data(nested, secrets)
    assert scrubbed_nested["logs"] == ["pw=[REDACTED]", "user=dm"]
    assert scrubbed_nested["token"] == "[REDACTED]"
