"""Tests for config loading/saving/validation and 0600 secrets + redaction."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from foundryctl.config import dump_toml, get_config_value, load_config, save_config, set_config_value, validate_config
from foundryctl.errors import ConfigError, SecretError
from foundryctl.models import AppConfig
from foundryctl.paths import FoundryPaths, atomic_write_json, atomic_write_text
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

    # Phase 1: strict image, hostname, and resource-limit validation
    valid_digest = "a" * 64
    set_config_value("server.image", f"ghcr.io/org/foundryvtt:12.331@sha256:{valid_digest}", isolated_xdg)
    assert load_config(isolated_xdg).server.image.endswith(f"@sha256:{valid_digest}")
    for bad_img in (
        "-privileged",
        "docker.io/felddy/foundryvtt:bad tag",
        "docker.io/felddy/foundryvtt:tag;rm -rf /",
        "docker.io/felddy/foundryvtt:🎲-release",
        "docker.io/felddy/foundryvtt@sha256:short",
    ):
        with pytest.raises(ConfigError):
            set_config_value("server.image", bad_img, isolated_xdg)
        with pytest.raises(ConfigError):
            set_config_value("tunnel.image", bad_img, isolated_xdg)

    for bad_host in ("-bad.example.com", "bad host.com", "vtt.example.com/path", "vtt;id.example.com", "localhost"):
        with pytest.raises(ConfigError):
            set_config_value("tunnel.hostname", bad_host, isolated_xdg)

    with pytest.raises(ConfigError):
        set_config_value("server.memory_limit", "-512m", isolated_xdg)
    with pytest.raises(ConfigError):
        set_config_value("server.log_max_size", "0m", isolated_xdg)
    with pytest.raises(ConfigError):
        set_config_value("backup.compression", "lz4", isolated_xdg)

    set_config_value("backup.compression", "zstd", isolated_xdg)
    set_config_value("backup.protected_labels", "pre-upgrade, milestone-1", isolated_xdg)
    reloaded_bk = load_config(isolated_xdg)
    assert reloaded_bk.backup.compression == "zstd"
    assert reloaded_bk.backup.protected_labels == ["pre-upgrade", "milestone-1"]

    # m6: non-BMP Unicode round-trips cleanly in TOML (no invalid \uD8xx UTF-16 surrogates)
    import tomllib

    unicode_toml = dump_toml({"meta": {"note": "campaign-🎲-barovia"}})
    assert "\\ud8" not in unicode_toml.lower()
    assert tomllib.loads(unicode_toml)["meta"]["note"] == "campaign-🎲-barovia"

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

    # FOUNDRY_LICENSE_KEY is allowed and redacted
    set_secret("FOUNDRY_LICENSE_KEY", "LIC-1234-ABCD", isolated_xdg)
    assert load_secrets(isolated_xdg)["FOUNDRY_LICENSE_KEY"] == "LIC-1234-ABCD"
    assert redact("key=LIC-1234-ABCD", load_secrets(isolated_xdg)) == "key=[REDACTED]"


def test_xdg_dirs_0700_and_atomic_write_0600_default(isolated_xdg: FoundryPaths, tmp_path: Path) -> None:
    isolated_xdg.ensure_dirs()
    for private_dir in (
        isolated_xdg.config_dir,
        isolated_xdg.data_root,
        isolated_xdg.state_dir,
        isolated_xdg.backups_dir,
        isolated_xdg.runtime_dir,
    ):
        assert stat.S_IMODE(os.stat(private_dir).st_mode) == 0o700

    txt_file = tmp_path / "default_mode.txt"
    json_file = tmp_path / "default_mode.json"
    pub_file = tmp_path / "explicit_644.txt"
    atomic_write_text(txt_file, "hello\n")
    atomic_write_json(json_file, {"ok": True})
    atomic_write_text(pub_file, "public\n", mode=0o644)

    assert stat.S_IMODE(os.stat(txt_file).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(json_file).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(pub_file).st_mode) == 0o644
