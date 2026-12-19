"""Offline tests for 0ms restic backup summary cache and Cloudflare R2 asset offload."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from foundryctl.assets import R2_CORS_POLICY, sync_assets_to_r2
from foundryctl.backups import create_backup, get_backups_summary
from foundryctl.cli import app
from foundryctl.config import load_config, save_config, set_config_value
from foundryctl.errors import BackupError, ConfigError, FoundryError, PodmanError, SecretError
from foundryctl.models import AppConfig, AssetsConfig, BackupMeta, BackupsSummary, ServerStatus
from foundryctl.paths import FoundryPaths
from foundryctl.podman import (
    AWS_CONFIG_SECRET_NAME,
    remove_podman_secrets,
    start_stack,
    stop_stack,
    sync_podman_secrets,
)
from foundryctl.rclone_sync import rclone_lock
from foundryctl.restic_backend import (
    read_restic_summary_cache,
    restic_backup,
    restic_check,
    restic_prune,
    restic_snapshots,
    write_restic_summary_cache,
)
from foundryctl.secrets import (
    ALLOWED_SECRET_KEYS,
    REDACTED_SECRET_KEYS,
    load_secrets,
    redact,
    redact_data,
    set_secret,
)
from foundryctl.status import read_cached_status, refresh_status, run_doctor

runner = CliRunner()


def _completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["cmd"], returncode=returncode, stdout=stdout, stderr=stderr)


def _seed_asset_dir(paths: FoundryPaths, subdir: str = "ddb-images") -> Path:
    target = paths.data_dir / "Data" / subdir
    target.mkdir(parents=True, exist_ok=True)
    (target / "castle-ravenloft.webp").write_bytes(b"fake-webp-data")
    return target


# --- Feature 1: 0ms Restic Backup Summary Cache ---


def test_restic_summary_cache_write_read_permissions_and_invalidation(
    isolated_xdg: FoundryPaths,
    tmp_path: Path,
) -> None:
    assert isolated_xdg.restic_summary_cache_file == isolated_xdg.state_dir / "restic-backups-summary.json"

    cfg = AppConfig()
    cfg.backup.backend = "restic"
    cfg.backup.restic_repository = str(tmp_path / "repo-a")

    # Missing cache returns None
    assert read_restic_summary_cache(cfg, isolated_xdg) is None
    assert get_backups_summary(isolated_xdg, cfg) == BackupsSummary(count=0)

    snap_new = BackupMeta(
        id="abcdef123456",
        created_at="2026-12-19T10:00:00Z",
        filename="restic:abcdef123456",
        size_bytes=4096,
        sha256="",
        backend="restic",
    )
    snap_old = BackupMeta(
        id="112233445566",
        created_at="2026-12-18T10:00:00Z",
        filename="restic:112233445566",
        size_bytes=2048,
        sha256="",
        backend="restic",
    )

    written = write_restic_summary_cache(cfg, isolated_xdg, [snap_new, snap_old])
    assert written == BackupsSummary(
        count=2,
        last_backup_at="2026-12-19T10:00:00Z",
        last_backup_id="abcdef123456",
    )

    cache_file = isolated_xdg.restic_summary_cache_file
    assert cache_file.is_file()
    assert stat.S_IMODE(os.stat(cache_file).st_mode) == 0o600
    raw = json.loads(cache_file.read_text(encoding="utf-8"))
    assert raw["repository"] == str(tmp_path / "repo-a")
    assert raw["count"] == 2
    assert raw["last_backup_at"] == "2026-12-19T10:00:00Z"
    assert raw["last_backup_id"] == "abcdef123456"
    assert isinstance(raw["updated_at"], str) and raw["updated_at"].endswith("Z")

    # 0ms read returns exact summary
    assert read_restic_summary_cache(cfg, isolated_xdg) == written
    assert get_backups_summary(isolated_xdg, cfg) == written

    # Repository mismatch invalidates cache cleanly
    cfg_other = AppConfig()
    cfg_other.backup.backend = "restic"
    cfg_other.backup.restic_repository = str(tmp_path / "repo-b")
    assert read_restic_summary_cache(cfg_other, isolated_xdg) is None
    assert get_backups_summary(isolated_xdg, cfg_other) == BackupsSummary(count=0)

    # Malformed JSON or bool count returns None
    cache_file.write_text("{not-valid-json", encoding="utf-8")
    assert read_restic_summary_cache(cfg, isolated_xdg) is None

    cache_file.write_text(json.dumps({"repository": str(tmp_path / "repo-a"), "count": True}), encoding="utf-8")
    assert read_restic_summary_cache(cfg, isolated_xdg) is None

    # Tar backend ignores restic cache and scans tar backups dir
    cfg_tar = AppConfig()
    cfg_tar.backup.backend = "tar"
    (isolated_xdg.data_dir / "Config").mkdir(parents=True, exist_ok=True)
    (isolated_xdg.data_dir / "Config" / "options.json").write_text("{}", encoding="utf-8")
    tar_meta, _ = create_backup(cfg_tar, isolated_xdg, label="tar-check", prune=False)
    tar_summary = get_backups_summary(isolated_xdg, cfg_tar)
    assert tar_summary.count == 1
    assert tar_summary.last_backup_id == tar_meta.id


def test_restic_operations_refresh_summary_cache_and_status_is_zero_ms(
    isolated_xdg: FoundryPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (isolated_xdg.data_dir / "Config").mkdir(parents=True, exist_ok=True)
    (isolated_xdg.data_dir / "Config" / "options.json").write_text("{}", encoding="utf-8")

    cfg = AppConfig()
    cfg.backup.backend = "restic"
    cfg.backup.restic_repository = str(tmp_path / "restic-repo")
    save_config(cfg, isolated_xdg)
    secrets = {"RESTIC_PASSWORD": "ResticCacheSecret!99"}
    set_secret("RESTIC_PASSWORD", secrets["RESTIC_PASSWORD"], isolated_xdg)

    monkeypatch.setattr("foundryctl.restic_backend.shutil.which", lambda name: "/usr/bin/restic" if name == "restic" else None)
    monkeypatch.setattr("foundryctl.restic_backend.get_server_status", lambda *a, **kw: ServerStatus(state="stopped"))
    monkeypatch.setattr("foundryctl.restic_backend.get_image_digests", lambda c: {})

    # 1. restic_backup populates cache when empty (count=1)
    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda cmd, **kw: _completed(
            0,
            stdout=json.dumps({"message_type": "summary", "snapshot_id": "aaaa1111aaaa1111", "total_bytes_processed": 100}),
        ),
    )
    meta1 = restic_backup(cfg, isolated_xdg, secrets, label="first")
    cached1 = read_restic_summary_cache(cfg, isolated_xdg)
    assert cached1 is not None
    assert cached1.count == 1
    assert cached1.last_backup_id == meta1.id

    # 2. Second restic_backup increments count -> 2
    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda cmd, **kw: _completed(
            0,
            stdout=json.dumps({"message_type": "summary", "snapshot_id": "bbbb2222bbbb2222", "total_bytes_processed": 200}),
        ),
    )
    meta2 = restic_backup(cfg, isolated_xdg, secrets, label="second")
    cached2 = read_restic_summary_cache(cfg, isolated_xdg)
    assert cached2 is not None
    assert cached2.count == 2
    assert cached2.last_backup_id == meta2.id

    # 3. restic_snapshots writes authoritative count & latest snapshot
    snap_list = [
        {"id": "cccc3333cccc3333", "time": "2026-12-19T12:00:00Z", "tags": ["foundryctl", "scope:full"]},
        {"id": "bbbb2222bbbb2222", "time": "2026-12-19T11:00:00Z", "tags": ["foundryctl", "scope:full"]},
        {"id": "aaaa1111aaaa1111", "time": "2026-12-19T10:00:00Z", "tags": ["foundryctl", "scope:full"]},
    ]
    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda cmd, **kw: _completed(0, stdout=json.dumps(snap_list)),
    )
    snaps = restic_snapshots(cfg, isolated_xdg, secrets)
    assert len(snaps) == 3
    cached3 = read_restic_summary_cache(cfg, isolated_xdg)
    assert cached3 == BackupsSummary(count=3, last_backup_at="2026-12-19T12:00:00Z", last_backup_id="cccc3333cccc3333")

    # 4. restic_prune with authoritative "keep" list updates cache to exact remaining snapshots
    forget_payload = [
        {
            "keep": [
                {"id": "cccc3333cccc3333", "time": "2026-12-19T12:00:00Z", "tags": ["foundryctl"]},
                {"id": "bbbb2222bbbb2222", "time": "2026-12-19T11:00:00Z", "tags": ["foundryctl"]},
            ],
            "remove": [{"id": "aaaa1111aaaa1111"}],
        }
    ]
    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda cmd, **kw: _completed(0, stdout=json.dumps(forget_payload)),
    )
    removed = restic_prune(cfg, isolated_xdg, secrets)
    assert removed == ["aaaa1111aaaa1111"]
    assert read_restic_summary_cache(cfg, isolated_xdg) == BackupsSummary(
        count=2,
        last_backup_at="2026-12-19T12:00:00Z",
        last_backup_id="cccc3333cccc3333",
    )

    # 4b. restic_prune remove-only fallback matches 8-char short_id prefix against 64-char cached ID
    full_64 = "cccc3333" + "0" * 56
    write_restic_summary_cache(
        cfg,
        isolated_xdg,
        [
            BackupMeta(
                id=full_64,
                created_at="2026-12-19T12:00:00Z",
                filename=f"restic:{full_64}",
                size_bytes=10,
                sha256="",
                backend="restic",
            )
        ],
        count=3,
    )
    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda cmd, **kw: _completed(0, stdout=json.dumps([{"remove": [{"short_id": "cccc3333"}]}])),
    )
    assert restic_prune(cfg, isolated_xdg, secrets) == ["cccc3333"]
    assert read_restic_summary_cache(cfg, isolated_xdg) == BackupsSummary(
        count=2,
        last_backup_at=None,
        last_backup_id=None,
    )

    # 4c. restic_prune with empty [] or empty stdout clears stale cache to count=0
    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda cmd, **kw: _completed(0, stdout="[]"),
    )
    assert restic_prune(cfg, isolated_xdg, secrets) == []
    assert read_restic_summary_cache(cfg, isolated_xdg) == BackupsSummary(count=0)

    write_restic_summary_cache(
        cfg,
        isolated_xdg,
        [
            BackupMeta(
                id=full_64,
                created_at="2026-12-19T12:00:00Z",
                filename=f"restic:{full_64}",
                size_bytes=10,
                sha256="",
                backend="restic",
            )
        ],
    )
    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda cmd, **kw: _completed(0, stdout="null"),
    )
    assert restic_prune(cfg, isolated_xdg, secrets) == []
    assert read_restic_summary_cache(cfg, isolated_xdg) == BackupsSummary(count=0)

    # 5. restic_check(snapshot_id=...) refreshes cache via restic_snapshots()
    fresh_ts = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    check_snaps = [{"id": "dddd4444dddd4444", "time": fresh_ts, "tags": ["foundryctl"]}]
    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda cmd, **kw: _completed(0, stdout="ok") if "check" in cmd else _completed(0, stdout=json.dumps(check_snaps)),
    )
    chk = restic_check(cfg, isolated_xdg, secrets, snapshot_id="dddd4444")
    assert chk["ok"] is True
    assert read_restic_summary_cache(cfg, isolated_xdg) == BackupsSummary(
        count=1,
        last_backup_at=fresh_ts,
        last_backup_id="dddd4444dddd4444",
    )

    # 6. refresh_status() & read_cached_status() read restic summary in 0ms without invoking restic subprocess!
    def _forbid_restic(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("refresh_status must NOT shell out to restic!")

    monkeypatch.setattr("foundryctl.restic_backend.subprocess.run", _forbid_restic)
    monkeypatch.setattr("foundryctl.status.get_server_status", lambda c, probe_health=False: ServerStatus(state="stopped"))
    status_payload = refresh_status(cfg, isolated_xdg, probe_health=False, write_state=True)
    assert status_payload.backups == BackupsSummary(
        count=1,
        last_backup_at=fresh_ts,
        last_backup_id="dddd4444dddd4444",
    )
    isolated_xdg.state_file.unlink()
    fallback_status = read_cached_status(cfg, isolated_xdg)
    assert fallback_status.backups == status_payload.backups

    # 7. run_doctor() queries restic_snapshots() and refreshes cache automatically
    isolated_xdg.restic_summary_cache_file.unlink()
    monkeypatch.setattr("foundryctl.status.get_podman_version", lambda: "podman version 5.3.0")
    monkeypatch.setattr("foundryctl.status.check_podman_unshare", lambda: (True, "OK"))
    monkeypatch.setattr("foundryctl.status._port_is_listening", lambda h, p: False)
    monkeypatch.setattr("foundryctl.status.shutil.which", lambda name: "/usr/bin/restic" if name == "restic" else None)
    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda cmd, **kw: _completed(0, stdout=json.dumps(check_snaps)),
    )
    report = run_doctor(cfg, isolated_xdg)
    fresh_chk = next(c for c in report.checks if c.name == "backup_freshness")
    assert fresh_chk.status == "ok"
    assert read_restic_summary_cache(cfg, isolated_xdg) == BackupsSummary(
        count=1,
        last_backup_at=fresh_ts,
        last_backup_id="dddd4444dddd4444",
    )


# --- Feature 2: Cloudflare R2 AssetsConfig, Secrets, 0400 Podman Secret ---


def test_r2_secrets_and_assets_config_validation(isolated_xdg: FoundryPaths) -> None:
    assert "R2_ACCESS_KEY_ID" in ALLOWED_SECRET_KEYS
    assert "R2_SECRET_ACCESS_KEY" in ALLOWED_SECRET_KEYS
    assert "R2_ACCESS_KEY_ID" in REDACTED_SECRET_KEYS
    assert "R2_SECRET_ACCESS_KEY" in REDACTED_SECRET_KEYS

    set_secret("R2_ACCESS_KEY_ID", "r2_ak_1234567890", isolated_xdg)
    set_secret("R2_SECRET_ACCESS_KEY", "r2_sk_SuperSecretValue!42", isolated_xdg)
    loaded = load_secrets(isolated_xdg)
    assert redact("leak r2_ak_1234567890 and r2_sk_SuperSecretValue!42", loaded) == "leak [REDACTED] and [REDACTED]"
    assert redact_data({"err": "r2_sk_SuperSecretValue!42"}, loaded) == {"err": "[REDACTED]"}

    # Valid AssetsConfig values
    valid_assets = AssetsConfig(
        r2_account_id="0123456789abcdef0123456789abcdef",
        r2_bucket="foundry-assets.vtt-1",
        r2_prefix="campaign/media/",
    )
    assert valid_assets.r2_account_id == "0123456789abcdef0123456789abcdef"
    assert valid_assets.r2_bucket == "foundry-assets.vtt-1"
    assert valid_assets.r2_prefix == "campaign/media"

    # Also accepts valid 8-63 char RFC 1123 DNS label account ID
    assert AssetsConfig(r2_account_id="Acct-ID-1234").r2_account_id == "Acct-ID-1234"
    assert AssetsConfig(r2_account_id="a" * 63).r2_account_id == "a" * 63

    # Config set round-trip via config.toml
    set_config_value("assets.r2_account_id", "abcdef0123456789abcdef0123456789", isolated_xdg)
    set_config_value("assets.r2_bucket", "my-foundry-r2", isolated_xdg)
    set_config_value("assets.r2_prefix", "vtt-assets", isolated_xdg)
    cfg = load_config(isolated_xdg)
    assert cfg.assets.r2_account_id == "abcdef0123456789abcdef0123456789"
    assert cfg.assets.r2_bucket == "my-foundry-r2"
    assert cfg.assets.r2_prefix == "vtt-assets"

    # Clearing prefix works smoothly
    set_config_value("assets.r2_prefix", "", isolated_xdg)
    assert load_config(isolated_xdg).assets.r2_prefix == ""

    # Reject invalid account IDs (bool, leading/trailing '-', '_', >63 chars, too short, newlines, control chars, spaces)
    for bad_acct in (
        True,
        False,
        "-badaccount",
        "badaccount-",
        "Acct_ID-1234",
        "a" * 64,
        "short",
        "abc\ndef12345678",
        "acct\x0012345",
        "has space 1234",
    ):
        with pytest.raises(ValidationError):
            AssetsConfig(r2_account_id=bad_acct)  # type: ignore[arg-type]

    # Reject invalid buckets (uppercase, '..', leading '-', too short, bool, control chars)
    for bad_bucket in (True, "MyBucket", "bad..bucket", "-leading", "ab", "bad\nbucket", "bad_bucket"):
        with pytest.raises(ValidationError):
            AssetsConfig(r2_bucket=bad_bucket)  # type: ignore[arg-type]

    # Reject invalid prefixes ('.', './foo', 'a/./b', 'a//b', 'foo//', '..', leading '/', leading '-', backslash, control chars, bool)
    for bad_prefix in (
        True,
        "/",
        "/abs/path",
        ".",
        "./foo",
        "a/./b",
        "a//b",
        "foo//",
        "../escape",
        "a/../b",
        "-flag",
        "win\\path",
        "bad\nprefix",
    ):
        with pytest.raises(ValidationError):
            AssetsConfig(r2_prefix=bad_prefix)  # type: ignore[arg-type]


def test_podman_r2_aws_secret_mount_and_cleanup(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AppConfig()
    cfg.tunnel.mode = "none"
    cfg.assets.r2_account_id = "0123456789abcdef0123456789abcdef"
    cfg.assets.r2_bucket = "foundry-r2-assets"
    save_config(cfg, isolated_xdg)

    set_secret("FOUNDRY_USERNAME", "dmuser", isolated_xdg)
    set_secret("FOUNDRY_PASSWORD", "dm-pass-secret", isolated_xdg)
    set_secret("R2_ACCESS_KEY_ID", "r2-access-key-id-val", isolated_xdg)
    set_secret("R2_SECRET_ACCESS_KEY", "r2-secret-access-key-val", isolated_xdg)

    created_secrets: dict[str, str] = {}
    removed_secrets: list[str] = []
    run_cmds: list[list[str]] = []

    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)

    def _fake_podman(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["pod", "exists"] or cmd[1:3] == ["container", "exists"]:
            return _completed(1)
        if cmd[1:3] == ["secret", "create"]:
            created_secrets[cmd[4]] = kw.get("input", "")
            return _completed(0)
        if cmd[1:3] == ["secret", "rm"]:
            removed_secrets.append(cmd[-1])
            return _completed(0)
        if cmd[1] == "run":
            run_cmds.append(list(cmd))
            return _completed(0, stdout="cid123")
        return _completed(0)

    monkeypatch.setattr("foundryctl.podman.subprocess.run", _fake_podman)
    monkeypatch.setattr("foundryctl.podman.get_server_status", lambda c, probe_health=True: ServerStatus(state="running", healthy=True))
    monkeypatch.setattr("foundryctl.podman.start_sleep_inhibitor", lambda p: {"active": False})
    monkeypatch.setattr("foundryctl.podman.stop_sleep_inhibitor", lambda p: {"stopped": False})

    start_stack(cfg, isolated_xdg, wait=False)

    # Verify exact Foundry v13/v14 aws.json payload streamed via stdin
    assert AWS_CONFIG_SECRET_NAME in created_secrets
    aws_json = json.loads(created_secrets[AWS_CONFIG_SECRET_NAME])
    assert aws_json == {
        "region": "auto",
        "endpoint": "https://0123456789abcdef0123456789abcdef.r2.cloudflarestorage.com",
        "forcePathStyle": True,
        "credentials": {
            "accessKeyId": "r2-access-key-id-val",
            "secretAccessKey": "r2-secret-access-key-val",
        },
        "buckets": ["foundry-r2-assets"],
    }

    # Verify 0400 mount and FOUNDRY_AWS_CONFIG env, with zero credential leak in CLI argv
    assert len(run_cmds) == 1
    srv_cmd = run_cmds[0]
    joined = " ".join(srv_cmd)
    assert "r2-access-key-id-val" not in joined
    assert "r2-secret-access-key-val" not in joined
    assert "FOUNDRY_AWS_CONFIG=/run/secrets/aws.json" in srv_cmd
    expected_mount = (
        f"{AWS_CONFIG_SECRET_NAME},type=mount,target=/run/secrets/aws.json,"
        f"mode=0400,uid={os.getuid()},gid={os.getgid()}"
    )
    assert expected_mount in srv_cmd

    # stop_stack cleans up foundryctl-aws-config
    removed_secrets.clear()
    stop_stack(cfg, isolated_xdg)
    assert AWS_CONFIG_SECRET_NAME in removed_secrets

    # Start failure also cleans up foundryctl-aws-config
    removed_secrets.clear()

    def _fail_on_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "run":
            return _completed(1, stderr="simulated container run error")
        return _fake_podman(cmd, **kw)

    monkeypatch.setattr("foundryctl.podman.subprocess.run", _fail_on_run)
    with pytest.raises(PodmanError):
        start_stack(cfg, isolated_xdg, wait=False)
    assert AWS_CONFIG_SECRET_NAME in removed_secrets

    # Partial secret creation failure during sync_podman_secrets cleans up already-created secrets
    removed_secrets.clear()

    def _fail_on_aws_secret(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["secret", "create"] and cmd[4] == AWS_CONFIG_SECRET_NAME:
            return _completed(1, stderr="simulated secret create failure")
        return _fake_podman(cmd, **kw)

    monkeypatch.setattr("foundryctl.podman.subprocess.run", _fail_on_aws_secret)
    with pytest.raises(PodmanError):
        start_stack(cfg, isolated_xdg, wait=False)
    assert "foundryctl-foundry-secrets" in removed_secrets
    assert AWS_CONFIG_SECRET_NAME in removed_secrets

    # Incomplete R2 config removes/skips aws secret
    created_secrets.clear()
    removed_secrets.clear()
    monkeypatch.setattr("foundryctl.podman.subprocess.run", _fake_podman)
    synced = sync_podman_secrets(AppConfig(), {"R2_ACCESS_KEY_ID": "only-id"})
    assert synced["aws"] is False
    assert AWS_CONFIG_SECRET_NAME not in created_secrets
    assert AWS_CONFIG_SECRET_NAME in removed_secrets

    # Direct remove_podman_secrets removes AWS_CONFIG_SECRET_NAME
    removed_secrets.clear()
    remove_podman_secrets()
    assert AWS_CONFIG_SECRET_NAME in removed_secrets


# --- Feature 2: assets setup-r2 CLI ---


def test_assets_setup_r2_noninteractive_cors_and_rollback(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("foundryctl.cli.assets.is_interactive_tty", lambda: False)

    # 1. Missing required flags in non-interactive mode fails cleanly
    res_missing = runner.invoke(app, ["assets", "setup-r2", "--account-id", "0123456789abcdef", "--json"])
    assert res_missing.exit_code != 0
    assert json.loads(res_missing.stdout)["ok"] is False

    # 2. Pre-validation rejects bad bucket, blank account/bucket, and trailing newline BEFORE mutating secrets.env
    for acct_arg, bucket_arg in (
        ("0123456789abcdef", "INVALID_BUCKET!"),
        ("   ", "foundry-assets"),
        ("0123456789abcdef", "   "),
        ("0123456789abcdef\n", "foundry-assets"),
        ("0123456789abcdef", "foundry-assets\r"),
    ):
        res_bad = runner.invoke(
            app,
            [
                "assets",
                "setup-r2",
                "--account-id",
                acct_arg,
                "--bucket",
                bucket_arg,
                "--access-key-id",
                "ak123456",
                "--secret-key-stdin",
                "--json",
            ],
            input="sk-should-not-be-saved\n",
        )
        assert res_bad.exit_code != 0
        assert "R2_ACCESS_KEY_ID" not in load_secrets(isolated_xdg)
        assert "R2_SECRET_ACCESS_KEY" not in load_secrets(isolated_xdg)

    # 3. Rollback on save_config failure restores prior secrets (absent -> removed)
    def _boom_save(cfg: AppConfig, paths: Any = None) -> Path:
        raise OSError("disk full")

    monkeypatch.setattr("foundryctl.cli.assets.save_config", _boom_save)
    res_rb = runner.invoke(
        app,
        [
            "assets",
            "setup-r2",
            "--account-id",
            "0123456789abcdef0123456789abcdef",
            "--bucket",
            "foundry-assets",
            "--access-key-id",
            "ak-temp",
            "--secret-key-stdin",
            "--json",
        ],
        input="sk-temp-secret\n",
    )
    assert res_rb.exit_code != 0
    assert "R2_ACCESS_KEY_ID" not in load_secrets(isolated_xdg)
    assert "R2_SECRET_ACCESS_KEY" not in load_secrets(isolated_xdg)

    # 4. Successful non-interactive JSON run persists config + 0600 secrets and emits CORS policy
    monkeypatch.setattr("foundryctl.cli.assets.save_config", save_config)
    res_ok = runner.invoke(
        app,
        [
            "assets",
            "setup-r2",
            "--account-id",
            "0123456789abcdef0123456789abcdef",
            "--bucket",
            "foundry-assets",
            "--access-key-id",
            "r2-key-id-999",
            "--secret-key-stdin",
            "--json",
        ],
        input="r2-secret-key-999\n",
    )
    assert res_ok.exit_code == 0, res_ok.stdout
    out = json.loads(res_ok.stdout)
    assert out["ok"] is True
    assert out["account_id"] == "0123456789abcdef0123456789abcdef"
    assert out["bucket"] == "foundry-assets"
    assert out["endpoint"] == "https://0123456789abcdef0123456789abcdef.r2.cloudflarestorage.com"
    assert out["secrets_stored"] is True
    assert out["cors_policy"] == R2_CORS_POLICY
    assert out["cors_policy"][0]["AllowedMethods"] == ["GET", "PUT", "POST", "HEAD", "DELETE"]
    assert out["cors_policy"][0]["ExposeHeaders"] == ["ETag"]
    assert out["cors_policy"][0]["MaxAgeSeconds"] == 3000
    assert any("sync-r2" in step for step in out["next_steps"])
    assert any("restart" in step for step in out["next_steps"])

    cfg = load_config(isolated_xdg)
    assert cfg.assets.r2_account_id == "0123456789abcdef0123456789abcdef"
    assert cfg.assets.r2_bucket == "foundry-assets"
    sec = load_secrets(isolated_xdg)
    assert sec["R2_ACCESS_KEY_ID"] == "r2-key-id-999"
    assert sec["R2_SECRET_ACCESS_KEY"] == "r2-secret-key-999"
    assert stat.S_IMODE(os.stat(isolated_xdg.secrets_file).st_mode) == 0o600

    # 5. Rollback when prior R2 secrets existed restores exact previous secret values
    monkeypatch.setattr("foundryctl.cli.assets.save_config", _boom_save)
    res_rb2 = runner.invoke(
        app,
        [
            "assets",
            "setup-r2",
            "--account-id",
            "fedcba9876543210fedcba9876543210",
            "--bucket",
            "new-bucket",
            "--access-key-id",
            "r2-key-id-new",
            "--secret-key-stdin",
            "--json",
        ],
        input="r2-secret-key-new\n",
    )
    assert res_rb2.exit_code != 0
    sec_after = load_secrets(isolated_xdg)
    assert sec_after["R2_ACCESS_KEY_ID"] == "r2-key-id-999"
    assert sec_after["R2_SECRET_ACCESS_KEY"] == "r2-secret-key-999"

    # 6. Human-readable output prints borderless, copy-pasteable CORS policy JSON and copies to clipboard best-effort
    monkeypatch.setattr("foundryctl.cli.assets.save_config", save_config)
    copied_payloads: list[tuple[str, bool]] = []

    def _fake_copy_ok(text: str, *, best_effort: bool = False) -> tuple[bool, str | None]:
        copied_payloads.append((text, best_effort))
        return True, None

    monkeypatch.setattr("foundryctl.cli.assets.copy_to_clipboard", _fake_copy_ok)
    res_human = runner.invoke(
        app,
        [
            "assets",
            "setup-r2",
            "--account-id",
            "0123456789abcdef0123456789abcdef",
            "--bucket",
            "foundry-assets",
            "--access-key-id",
            "r2-key-id-999",
            "--secret-key-stdin",
        ],
        input="r2-secret-key-999\n",
    )
    assert res_human.exit_code == 0, res_human.stdout
    expected_cors = json.dumps(R2_CORS_POLICY, indent=2)
    assert expected_cors in res_human.stdout
    assert "(Copied CORS JSON to clipboard)" in res_human.stdout
    assert copied_payloads == [(expected_cors, True)]
    assert "r2-secret-key-999" not in res_human.stdout

    # When clipboard copy is unavailable, command still succeeds without the copied note
    monkeypatch.setattr(
        "foundryctl.cli.assets.copy_to_clipboard",
        lambda text, *, best_effort=False: (False, "no clipboard"),
    )
    res_human_noclip = runner.invoke(
        app,
        [
            "assets",
            "setup-r2",
            "--account-id",
            "0123456789abcdef0123456789abcdef",
            "--bucket",
            "foundry-assets",
            "--access-key-id",
            "r2-key-id-999",
            "--secret-key-stdin",
        ],
        input="r2-secret-key-999\n",
    )
    assert res_human_noclip.exit_code == 0, res_human_noclip.stdout
    assert expected_cors in res_human_noclip.stdout
    assert "(Copied CORS JSON to clipboard)" not in res_human_noclip.stdout


# --- Feature 2: assets sync-r2 ---


def test_sync_assets_to_r2_env_low_priority_safety_and_redaction(
    isolated_xdg: FoundryPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_dir = _seed_asset_dir(isolated_xdg, "ddb-images")

    cfg = AppConfig()
    cfg.assets.r2_account_id = "0123456789abcdef0123456789abcdef"
    cfg.assets.r2_bucket = "my-vtt-assets"
    cfg.assets.r2_prefix = "foundry"
    cfg.backup.low_priority = True
    save_config(cfg, isolated_xdg)

    secrets = {
        "R2_ACCESS_KEY_ID": "R2AccessKeySecretID",
        "R2_SECRET_ACCESS_KEY": "R2UltraSecretAccessKey!88",
    }
    set_secret("R2_ACCESS_KEY_ID", secrets["R2_ACCESS_KEY_ID"], isolated_xdg)
    set_secret("R2_SECRET_ACCESS_KEY", secrets["R2_SECRET_ACCESS_KEY"], isolated_xdg)

    which_map = {
        "rclone": "/usr/bin/rclone",
        "ionice": "/usr/bin/ionice",
        "nice": "/usr/bin/nice",
    }
    monkeypatch.setattr("foundryctl.assets.shutil.which", lambda name: which_map.get(name))

    recorded: list[tuple[list[str], dict[str, str]]] = []

    def _fake_rclone(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        recorded.append((list(cmd), dict(kw.get("env") or {})))
        return _completed(0, stderr="Transferred: 1 / 1, 100%")

    monkeypatch.setattr("foundryctl.assets.subprocess.run", _fake_rclone)

    # 1. low_priority=True uses ionice -c 3 -t nice -n 15 + rclone copy + --transfers 2 + isolated on-the-fly env
    monkeypatch.setenv("RCLONE_CONFIG_FOUNDRYR2_EXTRA_OPT", "should-be-stripped")
    monkeypatch.setenv("rclone_config_foundryr2_session_token", "should-also-be-stripped")
    res = sync_assets_to_r2(cfg, isolated_xdg, secrets, subdir="ddb-images", dry_run=True, bwlimit="5M")
    assert res["ok"] is True
    assert res["dry_run"] is True
    assert res["destination"] == "foundryr2:my-vtt-assets/foundry/ddb-images"
    assert len(recorded) == 1
    cmd, env = recorded[0]
    assert cmd[:7] == ["/usr/bin/ionice", "-c", "3", "-t", "/usr/bin/nice", "-n", "15"]
    assert cmd[7:9] == ["/usr/bin/rclone", "copy"]
    assert "sync" not in cmd
    assert "--transfers" in cmd and cmd[cmd.index("--transfers") + 1] == "2"
    assert "--bwlimit" in cmd and cmd[cmd.index("--bwlimit") + 1] == "5M"
    assert "--dry-run" in cmd
    assert cmd[-3:] == ["--", str(source_dir), "foundryr2:my-vtt-assets/foundry/ddb-images"]
    assert env["RCLONE_CONFIG"] == os.devnull
    assert "RCLONE_CONFIG_FOUNDRYR2_EXTRA_OPT" not in env
    assert "rclone_config_foundryr2_session_token" not in env
    assert env["RCLONE_CONFIG_FOUNDRYR2_TYPE"] == "s3"
    assert env["RCLONE_CONFIG_FOUNDRYR2_PROVIDER"] == "Cloudflare"
    assert env["RCLONE_CONFIG_FOUNDRYR2_ACCESS_KEY_ID"] == "R2AccessKeySecretID"
    assert env["RCLONE_CONFIG_FOUNDRYR2_SECRET_ACCESS_KEY"] == "R2UltraSecretAccessKey!88"
    assert env["RCLONE_CONFIG_FOUNDRYR2_ENDPOINT"] == "https://0123456789abcdef0123456789abcdef.r2.cloudflarestorage.com"
    assert env["RCLONE_CONFIG_FOUNDRYR2_ACL"] == "private"
    assert env["RCLONE_CONFIG_FOUNDRYR2_NO_CHECK_BUCKET"] == "true"

    # 2. low_priority=False skips ionice/nice and --transfers 2; empty prefix omits prefix segment
    recorded.clear()
    cfg.backup.low_priority = False
    cfg.assets.r2_prefix = ""
    res_fast = sync_assets_to_r2(cfg, isolated_xdg, secrets, subdir="ddb-images")
    assert res_fast["destination"] == "foundryr2:my-vtt-assets/ddb-images"
    fast_cmd = recorded[0][0]
    assert fast_cmd[:2] == ["/usr/bin/rclone", "copy"]
    assert "--transfers" not in fast_cmd
    assert "--dry-run" not in fast_cmd

    # 3. Path traversal, absolute path, leading '-', symlink, missing, and empty subdir rejected
    for bad_sub in ("../Config", "a/../../etc", "/etc", "-evil", "a\\b", "."):
        with pytest.raises(FoundryError):
            sync_assets_to_r2(cfg, isolated_xdg, secrets, subdir=bad_sub)

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.png").write_bytes(b"nope")
    symlink_dir = isolated_xdg.data_dir / "Data" / "sym-images"
    symlink_dir.symlink_to(outside)
    with pytest.raises(FoundryError, match="symlink"):
        sync_assets_to_r2(cfg, isolated_xdg, secrets, subdir="sym-images")

    empty_dir = isolated_xdg.data_dir / "Data" / "empty-dir"
    empty_dir.mkdir(parents=True, exist_ok=True)
    with pytest.raises(FoundryError, match="empty"):
        sync_assets_to_r2(cfg, isolated_xdg, secrets, subdir="empty-dir")

    with pytest.raises(FoundryError, match="does not exist"):
        sync_assets_to_r2(cfg, isolated_xdg, secrets, subdir="missing-dir")

    # 4. Stderr secret redaction on rclone failure
    monkeypatch.setattr(
        "foundryctl.assets.subprocess.run",
        lambda c, **kw: _completed(1, stderr="S3 auth failed for R2AccessKeySecretID / R2UltraSecretAccessKey!88"),
    )
    with pytest.raises(FoundryError) as exc_info:
        sync_assets_to_r2(cfg, isolated_xdg, secrets, subdir="ddb-images")
    err_str = str(exc_info.value)
    assert "R2AccessKeySecretID" not in err_str
    assert "R2UltraSecretAccessKey!88" not in err_str
    assert "[REDACTED]" in err_str

    # 5. Lock contention rejected via rclone_lock(blocking=False)
    monkeypatch.setattr("foundryctl.assets.subprocess.run", _fake_rclone)
    with rclone_lock(isolated_xdg, blocking=False):
        with pytest.raises(BackupError, match="already in progress"):
            sync_assets_to_r2(cfg, isolated_xdg, secrets, subdir="ddb-images")

    # 6. Missing config / secrets / rclone binary raise clear errors
    with pytest.raises(ConfigError):
        sync_assets_to_r2(AppConfig(), isolated_xdg, secrets, subdir="ddb-images")
    with pytest.raises(SecretError):
        sync_assets_to_r2(cfg, isolated_xdg, {}, subdir="ddb-images")
    monkeypatch.setattr("foundryctl.assets.shutil.which", lambda name: None)
    with pytest.raises(FoundryError, match="rclone"):
        sync_assets_to_r2(cfg, isolated_xdg, secrets, subdir="ddb-images")

    # 7. CLI `foundryctl assets sync-r2 --json`
    monkeypatch.setattr("foundryctl.assets.shutil.which", lambda name: which_map.get(name))
    cli_res = runner.invoke(app, ["assets", "sync-r2", "--subdir", "ddb-images", "--dry-run", "--bwlimit", "8M", "--json"])
    assert cli_res.exit_code == 0, cli_res.stdout
    cli_data = json.loads(cli_res.stdout)
    assert cli_data["ok"] is True
    assert cli_data["subdir"] == "ddb-images"
    assert cli_data["dry_run"] is True
    assert cli_data["bwlimit"] == "8M"


# --- Feature 2: Doctor assets_r2 check ---


def test_doctor_assets_r2_check(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("foundryctl.status.get_podman_version", lambda: "podman version 5.3.0")
    monkeypatch.setattr("foundryctl.status.check_podman_unshare", lambda: (True, "OK"))
    monkeypatch.setattr("foundryctl.status.get_server_status", lambda c, probe_health=False: ServerStatus(state="stopped"))
    monkeypatch.setattr("foundryctl.status._port_is_listening", lambda h, p: False)

    # 1. Unconfigured -> assets_r2 check omitted
    cfg = AppConfig()
    report_none = run_doctor(cfg, isolated_xdg)
    assert not any(c.name == "assets_r2" for c in report_none.checks)

    # 2. Partially configured (account_id set, bucket & secrets missing) -> warn
    cfg.assets.r2_account_id = "0123456789abcdef0123456789abcdef"
    save_config(cfg, isolated_xdg)
    report_partial = run_doctor(cfg, isolated_xdg)
    chk_partial = next(c for c in report_partial.checks if c.name == "assets_r2")
    assert chk_partial.status == "warn"
    assert "assets.r2_bucket" in chk_partial.message
    assert "R2_ACCESS_KEY_ID" in chk_partial.message
    assert "R2_SECRET_ACCESS_KEY" in chk_partial.message

    # 3. Bucket added but secrets still missing -> warn
    cfg.assets.r2_bucket = "foundry-assets"
    save_config(cfg, isolated_xdg)
    report_no_sec = run_doctor(cfg, isolated_xdg)
    chk_no_sec = next(c for c in report_no_sec.checks if c.name == "assets_r2")
    assert chk_no_sec.status == "warn"
    assert "R2_ACCESS_KEY_ID" in chk_no_sec.message
    assert "R2_SECRET_ACCESS_KEY" in chk_no_sec.message

    # 4. Fully configured (both config fields + both secrets) -> ok
    set_secret("R2_ACCESS_KEY_ID", "ak-doctor-1", isolated_xdg)
    set_secret("R2_SECRET_ACCESS_KEY", "sk-doctor-1", isolated_xdg)
    report_ok = run_doctor(cfg, isolated_xdg)
    chk_ok = next(c for c in report_ok.checks if c.name == "assets_r2")
    assert chk_ok.status == "ok"
    assert "foundry-assets" in chk_ok.message
