"""Hermetic offline unit and CLI tests for native local-first rclone offsite backup sync."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from foundryctl.cli import app
from foundryctl.config import load_config, save_config, set_config_value, validate_config
from foundryctl.errors import BackupError, ConfigError, SecretError
from foundryctl.models import AppConfig, BackupConfig, BackupMeta, DoctorReport, ServerStatus, StatusPayload, TunnelStatus
from foundryctl.paths import FoundryPaths, file_lock
from foundryctl.rclone_sync import (
    _require_rclone,
    list_rclone_remotes,
    rclone_lock,
    resolve_sync_source,
    sync_backups_offsite,
    validate_rclone_bwlimit,
    validate_rclone_remote,
)
from foundryctl.secrets import set_secret
from foundryctl.status import run_doctor

runner = CliRunner()


def _seed_foundry(paths: FoundryPaths) -> None:
    world_dir = paths.data_dir / "Data" / "worlds" / "barovia"
    world_dir.mkdir(parents=True, exist_ok=True)
    (world_dir / "world.json").write_text(json.dumps({"id": "barovia", "title": "Barovia"}), encoding="utf-8")
    cfg_dir = paths.data_dir / "Config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "options.json").write_text(json.dumps({"world": "barovia", "version": "13.342"}), encoding="utf-8")


def _completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["rclone"], returncode=returncode, stdout=stdout, stderr=stderr)


# --- 1. Config, Paths & Strict Validation ---


def test_rclone_remote_and_bwlimit_validation_and_paths(isolated_xdg: FoundryPaths) -> None:
    assert isolated_xdg.rclone_sync_state_file == isolated_xdg.state_dir / "rclone-sync.json"
    assert isolated_xdg.rclone_lock_file == isolated_xdg.runtime_dir / "rclone.lock"

    valid_remotes = [
        "gdrive:foundry-restic",
        "gdrive:foundry/backups",
        "gdrive:/foundry/restic",
        "b2_prod-1:nested/path",
        "1remote:Foundry Backups/v1..v2",
    ]
    for good in valid_remotes:
        assert validate_rclone_remote(good) == good
        set_config_value("backup.rclone_remote", good, isolated_xdg)
        assert load_config(isolated_xdg).backup.rclone_remote == good

    invalid_remotes = [
        "",
        "   ",
        "gdrive:",
        "gdrive:/",
        "gdrive://",
        "gdrive:///",
        "gdrive:   ",
        "gdrive: / ",
        "gdrive:.",
        "gdrive:./",
        "gdrive:..",
        "gdrive:../escape",
        "gdrive:foo/../bar",
        "gdrive:foo/..",
        "gdrive:foo\\..\\bar",
        "-gdrive:foundry",
        "--config:foundry",
        "gdrive:foundry\nbar",
        "gdrive:foundry\rbar",
        "gdrive:foundry\x00bar",
        "gdrive:foundry\x1bbar",
        "local_no_colon",
        ":only_subdir",
        "_bad_remote:foundry",
    ]
    for bad in invalid_remotes:
        with pytest.raises(BackupError):
            validate_rclone_remote(bad)
        with pytest.raises(ValidationError):
            BackupConfig(rclone_remote=bad)
        if bad.strip():
            with pytest.raises(ConfigError):
                set_config_value("backup.rclone_remote", bad, isolated_xdg)

    # Clearing via 'none' still works cleanly
    set_config_value("backup.rclone_remote", "none", isolated_xdg)
    assert load_config(isolated_xdg).backup.rclone_remote is None

    # bwlimit validation
    for good_bw in ("10M", "500k", "2.5G", "100", "1.5m", "0"):
        assert validate_rclone_bwlimit(good_bw) == good_bw
        set_config_value("backup.rclone_bwlimit", good_bw, isolated_xdg)
        assert load_config(isolated_xdg).backup.rclone_bwlimit == good_bw

    for bad_bw in ("-10M", "10MB", "10M --flag", "abc", "10M\n", "  "):
        with pytest.raises(BackupError):
            validate_rclone_bwlimit(bad_bw)
        with pytest.raises(ValidationError):
            BackupConfig(rclone_bwlimit=bad_bw)

    # validate_config flags rclone_auto_sync=True without rclone_remote
    set_config_value("backup.rclone_auto_sync", "true", isolated_xdg)
    valid, issues, _ = validate_config(isolated_xdg)
    assert not valid
    assert any("rclone_remote" in i for i in issues)

    set_config_value("backup.rclone_remote", "gdrive:foundry-restic", isolated_xdg)
    valid, issues, _ = validate_config(isolated_xdg)
    assert valid and issues == []


# --- 2. Empty-Source Wipe Guard, Remote Repo Rejection & Lock Isolation ---


def test_resolve_sync_source_guards_against_empty_and_remote_repos(
    isolated_xdg: FoundryPaths,
    tmp_path: Path,
) -> None:
    # Tar backend: refuses empty dir (even if stray non-archive files exist)
    cfg_tar = AppConfig(backup=BackupConfig(backend="tar"))
    (isolated_xdg.backups_dir / "notes.txt").write_text("not an archive", encoding="utf-8")
    with pytest.raises(BackupError, match="Refusing to run `rclone sync`"):
        resolve_sync_source(cfg_tar, isolated_xdg)

    # Tar backend: accepts .tar.gz or .tar.zst
    gz_file = isolated_xdg.backups_dir / "20261218T120000Z.tar.gz"
    gz_file.write_bytes(b"fake-gz")
    assert resolve_sync_source(cfg_tar, isolated_xdg) == isolated_xdg.backups_dir
    gz_file.unlink()

    zst_file = isolated_xdg.backups_dir / "20261218T120001Z.tar.zst"
    zst_file.write_bytes(b"fake-zst")
    assert resolve_sync_source(cfg_tar, isolated_xdg) == isolated_xdg.backups_dir

    # Restic backend: rejects missing restic_repository
    cfg_restic_none = AppConfig(backup=BackupConfig(backend="restic", restic_repository=None))
    with pytest.raises(BackupError, match="not configured"):
        resolve_sync_source(cfg_restic_none, isolated_xdg)

    # Restic backend: rejects direct remote URIs
    for remote_uri in (
        "rclone:gdrive:foundry",
        "s3:s3.amazonaws.com/bucket/foundry",
        "b2:bucket:foundry",
        "sftp:user@host:/srv/repo",
        "rest:https://restic.example.com/",
    ):
        cfg_remote = AppConfig(backup=BackupConfig(backend="restic", restic_repository=remote_uri))
        with pytest.raises(BackupError, match="direct remote URI"):
            resolve_sync_source(cfg_remote, isolated_xdg)

    # Restic backend: rejects uninitialized local dir (missing config file)
    repo_dir = tmp_path / "restic-repo"
    repo_dir.mkdir()
    cfg_local = AppConfig(backup=BackupConfig(backend="restic", restic_repository=str(repo_dir)))
    with pytest.raises(BackupError, match="missing 'config' file"):
        resolve_sync_source(cfg_local, isolated_xdg)

    # Restic backend: accepts initialized local dir (with config file) and local: prefix
    (repo_dir / "config").write_text("{}", encoding="utf-8")
    assert resolve_sync_source(cfg_local, isolated_xdg) == repo_dir

    cfg_local_scheme = AppConfig(backup=BackupConfig(backend="restic", restic_repository=f"local:{repo_dir}"))
    assert resolve_sync_source(cfg_local_scheme, isolated_xdg) == repo_dir


def test_require_rclone_and_lock_isolation_from_stack_lock(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("foundryctl.rclone_sync.shutil.which", lambda _: None)
    with pytest.raises(BackupError) as exc_info:
        _require_rclone()
    assert "Install rclone (`sudo pacman -S rclone`) and configure a remote via `rclone config`." in str(exc_info.value)

    # Holding rclone_lock must NEVER block stack_lock
    with rclone_lock(isolated_xdg):
        assert isolated_xdg.rclone_lock_file.exists()
        with file_lock(isolated_xdg.stack_lock_file, blocking=False, reentrant=False):
            pass


# --- 3. Push, Pull, Dry-Run, Bwlimit, State File 0600 & Redaction ---


def test_sync_push_pull_dry_run_bwlimit_state_and_redaction(
    isolated_xdg: FoundryPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / "local-restic"
    repo_dir.mkdir(mode=0o700)
    (repo_dir / "config").write_text("{}", encoding="utf-8")

    set_secret("RESTIC_PASSWORD", "super-secret-restic-pass!", isolated_xdg)
    cfg = AppConfig(
        backup=BackupConfig(
            backend="restic",
            restic_repository=str(repo_dir),
            rclone_remote="gdrive:foundry-restic",
            rclone_bwlimit="5M",
        )
    )

    recorded_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        return _completed(0, stderr="Transferred: 12 MiB / 12 MiB, 100%")

    monkeypatch.setattr("foundryctl.rclone_sync.shutil.which", lambda name: "/usr/bin/rclone" if name == "rclone" else None)
    monkeypatch.setattr("foundryctl.rclone_sync.subprocess.run", _fake_run)

    # 1. Push (uses `rclone sync` and config bwlimit)
    res_push = sync_backups_offsite(cfg, isolated_xdg)
    assert res_push["ok"] is True
    assert res_push["direction"] == "push"
    assert res_push["dry_run"] is False
    assert res_push["bwlimit"] == "5M"
    assert recorded_cmds[-1] == [
        "/usr/bin/rclone",
        "sync",
        "--fast-list",
        "--stats-one-line",
        "--transfers",
        "2",
        "--bwlimit",
        "5M",
        "--",
        str(repo_dir),
        "gdrive:foundry-restic",
    ]
    assert isolated_xdg.rclone_sync_state_file.exists()
    mode = stat.S_IMODE(os.stat(isolated_xdg.rclone_sync_state_file).st_mode)
    assert mode == 0o600
    state_data = json.loads(isolated_xdg.rclone_sync_state_file.read_text(encoding="utf-8"))
    assert state_data["ok"] is True
    assert state_data["direction"] == "push"
    assert state_data["remote"] == "gdrive:foundry-restic"
    assert state_data["error"] is None
    assert state_data["last_sync_at"]

    # 2. Dry-run push with bwlimit override does NOT overwrite rclone-sync.json
    prev_state_text = isolated_xdg.rclone_sync_state_file.read_text(encoding="utf-8")
    res_dry = sync_backups_offsite(cfg, isolated_xdg, dry_run=True, bwlimit="2.5M")
    assert res_dry["dry_run"] is True
    assert res_dry["bwlimit"] == "2.5M"
    assert recorded_cmds[-1] == [
        "/usr/bin/rclone",
        "sync",
        "--fast-list",
        "--stats-one-line",
        "--transfers",
        "2",
        "--bwlimit",
        "2.5M",
        "--dry-run",
        "--",
        str(repo_dir),
        "gdrive:foundry-restic",
    ]
    assert isolated_xdg.rclone_sync_state_file.read_text(encoding="utf-8") == prev_state_text

    # 3. Pull into a fresh missing directory: uses `rclone copy` (NEVER `sync`) and creates dir with 0700
    fresh_pull_dir = tmp_path / "fresh-restic-restore"
    assert not fresh_pull_dir.exists()
    cfg_pull = AppConfig(
        backup=BackupConfig(
            backend="restic",
            restic_repository=str(fresh_pull_dir),
            rclone_remote="gdrive:foundry-restic",
        )
    )
    res_pull = sync_backups_offsite(cfg_pull, isolated_xdg, pull=True)
    assert res_pull["ok"] is True
    assert res_pull["direction"] == "pull"
    assert fresh_pull_dir.is_dir()
    assert stat.S_IMODE(os.stat(fresh_pull_dir).st_mode) == 0o700
    assert recorded_cmds[-1] == [
        "/usr/bin/rclone",
        "copy",
        "--fast-list",
        "--stats-one-line",
        "--transfers",
        "2",
        "--",
        "gdrive:foundry-restic",
        str(fresh_pull_dir),
    ]
    pull_state = json.loads(isolated_xdg.rclone_sync_state_file.read_text(encoding="utf-8"))
    assert pull_state["direction"] == "pull"
    assert pull_state["ok"] is True

    # 4. Failure redacts secrets in both BackupError and rclone-sync.json (0600)
    def _fail_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _completed(1, stderr="auth error leaking super-secret-restic-pass! on remote")

    monkeypatch.setattr("foundryctl.rclone_sync.subprocess.run", _fail_run)
    with pytest.raises(BackupError) as err_info:
        sync_backups_offsite(cfg, isolated_xdg)
    err_text = str(err_info.value)
    assert "super-secret-restic-pass!" not in err_text
    assert "[REDACTED]" in err_text

    fail_state = json.loads(isolated_xdg.rclone_sync_state_file.read_text(encoding="utf-8"))
    assert fail_state["ok"] is False
    assert "super-secret-restic-pass!" not in (fail_state["error"] or "")
    assert "[REDACTED]" in (fail_state["error"] or "")
    assert stat.S_IMODE(os.stat(isolated_xdg.rclone_sync_state_file).st_mode) == 0o600


# --- 4. CLI `foundryctl backup sync` ---


def test_cli_backup_sync_push_pull_confirmation_and_dry_run(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (isolated_xdg.backups_dir / "20261218T120000Z.tar.gz").write_bytes(b"tar-bytes")
    set_config_value("backup.rclone_remote", "gdrive:foundry-tar", isolated_xdg)

    seen_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(list(cmd))
        return _completed(0, stderr="Transferred: 1 / 1")

    monkeypatch.setattr("foundryctl.rclone_sync.shutil.which", lambda name: "/usr/bin/rclone" if name == "rclone" else None)
    monkeypatch.setattr("foundryctl.rclone_sync.subprocess.run", _fake_run)

    # Push via CLI --json
    r_push = runner.invoke(app, ["backup", "sync", "--bwlimit", "8M", "--json"])
    assert r_push.exit_code == 0, r_push.output
    push_json = json.loads(r_push.output)
    assert push_json["ok"] is True
    assert push_json["direction"] == "push"
    assert push_json["bwlimit"] == "8M"
    assert seen_cmds[-1][1] == "sync"

    # Pull without --yes fails non-interactively with confirmation_required
    r_pull_blocked = runner.invoke(app, ["backup", "sync", "--pull", "--json"])
    assert r_pull_blocked.exit_code == 1
    blocked_json = json.loads(r_pull_blocked.output)
    assert blocked_json["ok"] is False
    assert blocked_json["code"] == "confirmation_required"

    # Pull with --dry-run does NOT require --yes
    r_pull_dry = runner.invoke(app, ["backup", "sync", "--pull", "--dry-run", "--json"])
    assert r_pull_dry.exit_code == 0, r_pull_dry.output
    dry_json = json.loads(r_pull_dry.output)
    assert dry_json["ok"] is True
    assert dry_json["direction"] == "pull"
    assert dry_json["dry_run"] is True
    assert seen_cmds[-1][1] == "copy"
    assert "--dry-run" in seen_cmds[-1]

    # Pull with --yes succeeds
    r_pull_yes = runner.invoke(app, ["backup", "sync", "--pull", "--yes", "--json"])
    assert r_pull_yes.exit_code == 0, r_pull_yes.output
    pull_json = json.loads(r_pull_yes.output)
    assert pull_json["ok"] is True
    assert pull_json["direction"] == "pull"
    assert seen_cmds[-1][1] == "copy"


# --- 5. Best-Effort Auto-Sync on `backup create` and `session end` ---


def test_backup_create_auto_sync_no_sync_and_offline_resilience(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_foundry(isolated_xdg)
    set_secret("RESTIC_PASSWORD", "hidden-token-xyz", isolated_xdg)
    set_config_value("backup.rclone_remote", "gdrive:foundry-tar", isolated_xdg)
    set_config_value("backup.rclone_auto_sync", "true", isolated_xdg)

    monkeypatch.setattr("foundryctl.backups.get_server_status", lambda cfg, probe_health=False: ServerStatus(state="stopped"))
    monkeypatch.setattr("foundryctl.backups.get_image_digests", lambda cfg: {})
    monkeypatch.setattr("foundryctl.cli.backups.refresh_status", lambda cfg, paths, probe_health=False: None)
    monkeypatch.setattr("foundryctl.rclone_sync.shutil.which", lambda name: "/usr/bin/rclone" if name == "rclone" else None)

    sync_calls: list[list[str]] = []

    def _ok_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        sync_calls.append(list(cmd))
        return _completed(0, stderr="Transferred: 1 / 1")

    monkeypatch.setattr("foundryctl.rclone_sync.subprocess.run", _ok_run)

    # 1. Auto-sync runs on `backup create`
    r_ok = runner.invoke(app, ["backup", "create", "--label", "auto-ok", "--json"])
    assert r_ok.exit_code == 0, r_ok.output
    data_ok = json.loads(r_ok.output)
    assert data_ok["ok"] is True
    assert data_ok["sync"]["ok"] is True
    assert data_ok["sync"]["remote"] == "gdrive:foundry-tar"
    assert len(sync_calls) == 1

    # 2. `--no-sync` skips auto-sync
    r_skip = runner.invoke(app, ["backup", "create", "--label", "skip-sync", "--no-sync", "--json"])
    assert r_skip.exit_code == 0, r_skip.output
    data_skip = json.loads(r_skip.output)
    assert data_skip["ok"] is True
    assert data_skip.get("sync") is None
    assert len(sync_calls) == 1

    # 3. Offline/failed sync warns clearly and returns sync.ok=False WITHOUT failing local backup
    def _offline_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _completed(1, stderr="network unreachable (hidden-token-xyz)")

    monkeypatch.setattr("foundryctl.rclone_sync.subprocess.run", _offline_run)
    r_fail = runner.invoke(app, ["backup", "create", "--label", "offline-ok", "--json"])
    assert r_fail.exit_code == 0, r_fail.output
    data_fail = json.loads(r_fail.output)
    assert data_fail["ok"] is True
    assert data_fail["backup"]["label"] == "offline-ok"
    assert data_fail["sync"]["ok"] is False
    assert "network unreachable" in data_fail["sync"]["error"]
    assert "hidden-token-xyz" not in data_fail["sync"]["error"]
    assert any("Offsite rclone sync failed" in w for w in data_fail["warnings"])


def test_session_end_auto_sync_no_sync_and_offline_resilience(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_foundry(isolated_xdg)
    set_config_value("backup.rclone_remote", "gdrive:foundry-tar", isolated_xdg)
    set_config_value("backup.rclone_auto_sync", "true", isolated_xdg)

    monkeypatch.setattr("foundryctl.cli.session.check_active_users_guard", lambda cfg, **kw: None)
    monkeypatch.setattr("foundryctl.cli.session.stop_watchdog", lambda cfg, paths: {"stopped": True})
    monkeypatch.setattr("foundryctl.cli.session.stop_stack", lambda cfg, paths: None)
    monkeypatch.setattr("foundryctl.cli.session.set_desired_state", lambda state, paths: None)
    monkeypatch.setattr("foundryctl.backups.get_server_status", lambda cfg, probe_health=False: ServerStatus(state="stopped"))
    monkeypatch.setattr("foundryctl.backups.get_image_digests", lambda cfg: {})
    monkeypatch.setattr("foundryctl.podman.get_server_status", lambda cfg, probe_health=False: ServerStatus(state="stopped"))
    monkeypatch.setattr("foundryctl.status.get_server_status", lambda cfg, probe_health=False: ServerStatus(state="stopped"))
    monkeypatch.setattr("foundryctl.rclone_sync.shutil.which", lambda name: "/usr/bin/rclone" if name == "rclone" else None)

    sync_calls: list[list[str]] = []

    def _ok_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        sync_calls.append(list(cmd))
        return _completed(0, stderr="Transferred: 1 / 1")

    monkeypatch.setattr("foundryctl.rclone_sync.subprocess.run", _ok_run)

    # 1. session end triggers auto-sync
    r_end = runner.invoke(app, ["session", "end", "--json"])
    assert r_end.exit_code == 0, r_end.output
    end_data = json.loads(r_end.output)
    assert end_data["ok"] is True
    assert end_data["backup_id"]
    assert end_data["sync"]["ok"] is True
    assert len(sync_calls) == 1

    # 2. session end --no-sync skips auto-sync
    r_nosync = runner.invoke(app, ["session", "end", "--no-sync", "--json"])
    assert r_nosync.exit_code == 0, r_nosync.output
    nosync_data = json.loads(r_nosync.output)
    assert nosync_data["ok"] is True
    assert nosync_data.get("sync") is None
    assert len(sync_calls) == 1

    # 3. session end with offline rclone failure succeeds locally and reports sync.ok=False + warning
    monkeypatch.setattr(
        "foundryctl.rclone_sync.subprocess.run",
        lambda cmd, **kw: _completed(1, stderr="dial tcp: no route to host"),
    )
    r_offline = runner.invoke(app, ["session", "end", "--json"])
    assert r_offline.exit_code == 0, r_offline.output
    off_data = json.loads(r_offline.output)
    assert off_data["ok"] is True
    assert off_data["backup_id"]
    assert off_data["sync"]["ok"] is False
    assert "no route to host" in off_data["sync"]["error"]
    assert any("Offsite rclone sync failed" in w for w in off_data["warnings"])


# --- 6. Doctor `rclone_sync` Check & `list_rclone_remotes` ---


def test_list_rclone_remotes_and_doctor_rclone_sync_check(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Stub podman/unshare so run_doctor stays fast and hermetic
    monkeypatch.setattr("foundryctl.status.get_podman_version", lambda: "podman version 5.0.0")
    monkeypatch.setattr("foundryctl.status.check_podman_unshare", lambda: (True, "unshare ok"))
    monkeypatch.setattr("foundryctl.status.get_server_status", lambda cfg, probe_health=False: ServerStatus(state="stopped"))
    monkeypatch.setattr("foundryctl.status._port_is_listening", lambda host, port: False)

    # 1. Not configured -> no rclone_sync check
    report_none = run_doctor(AppConfig(), isolated_xdg)
    assert all(c.name != "rclone_sync" for c in report_none.checks)

    cfg = AppConfig(backup=BackupConfig(rclone_remote="gdrive:foundry-backups", rclone_auto_sync=True))
    save_config(cfg, isolated_xdg)

    # 2. rclone binary missing -> warn with install remediation
    monkeypatch.setattr("foundryctl.status.shutil.which", lambda name: None if name == "rclone" else "/usr/bin/" + name)
    report_missing = run_doctor(cfg, isolated_xdg)
    chk_missing = next(c for c in report_missing.checks if c.name == "rclone_sync")
    assert chk_missing.status == "warn"
    assert "sudo pacman -S rclone" in (chk_missing.remediation or "")

    # 3. rclone binary present and remote configured -> ok
    monkeypatch.setattr("foundryctl.status.shutil.which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr("foundryctl.rclone_sync.shutil.which", lambda name: "/usr/bin/rclone" if name == "rclone" else None)
    monkeypatch.setattr(
        "foundryctl.rclone_sync.subprocess.run",
        lambda cmd, **kw: _completed(0, stdout="b2:\ngdrive:\n"),
    )
    assert list_rclone_remotes() == ["b2", "gdrive"]

    report_ok = run_doctor(cfg, isolated_xdg)
    chk_ok = next(c for c in report_ok.checks if c.name == "rclone_sync")
    assert chk_ok.status == "ok"
    assert "gdrive:" in chk_ok.message

    # 4. rclone binary present but configured remote missing -> warn with `rclone config` remediation
    monkeypatch.setattr(
        "foundryctl.rclone_sync.subprocess.run",
        lambda cmd, **kw: _completed(0, stdout="s3backup:\n"),
    )
    report_absent = run_doctor(cfg, isolated_xdg)
    chk_absent = next(c for c in report_absent.checks if c.name == "rclone_sync")
    assert chk_absent.status == "warn"
    assert "rclone config" in (chk_absent.remediation or "")


# --- 7. Review Fixes: Timeout, Lock Contention, Backend Override Skip, SecretError & Session Restic ---


def test_timeout_whitespace_stderr_fallback_and_nonblocking_lock_contention(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_foundry(isolated_xdg)
    (isolated_xdg.backups_dir / "20261218T120000Z.tar.gz").write_bytes(b"tar-data")
    cfg = AppConfig(
        backup=BackupConfig(
            backend="tar",
            rclone_remote="gdrive:foundry-tar",
            rclone_auto_sync=True,
        )
    )
    save_config(cfg, isolated_xdg)
    monkeypatch.setattr("foundryctl.rclone_sync.shutil.which", lambda name: "/usr/bin/rclone" if name == "rclone" else None)

    # 1. TimeoutExpired writes rclone-sync.json (0600) on non-dry-run and raises BackupError
    def _raise_timeout(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 1))

    monkeypatch.setattr("foundryctl.rclone_sync.subprocess.run", _raise_timeout)
    with pytest.raises(BackupError, match="timed out after 7s"):
        sync_backups_offsite(cfg, isolated_xdg, timeout=7)
    assert isolated_xdg.rclone_sync_state_file.exists()
    assert stat.S_IMODE(os.stat(isolated_xdg.rclone_sync_state_file).st_mode) == 0o600
    t_state = json.loads(isolated_xdg.rclone_sync_state_file.read_text(encoding="utf-8"))
    assert t_state["ok"] is False
    assert "timed out after 7s" in (t_state["error"] or "")

    # Dry-run timeout leaves state file untouched
    prev_state = isolated_xdg.rclone_sync_state_file.read_text(encoding="utf-8")
    with pytest.raises(BackupError, match="timed out after 5s"):
        sync_backups_offsite(cfg, isolated_xdg, dry_run=True, timeout=5)
    assert isolated_xdg.rclone_sync_state_file.read_text(encoding="utf-8") == prev_state

    # 2. Whitespace-only stderr falls back to stdout for diagnostics
    monkeypatch.setattr(
        "foundryctl.rclone_sync.subprocess.run",
        lambda cmd, **kw: _completed(1, stdout="useful stdout diagnostic", stderr="   \n\t  "),
    )
    with pytest.raises(BackupError, match="useful stdout diagnostic"):
        sync_backups_offsite(cfg, isolated_xdg)

    # 3. Non-blocking rclone_lock contention fails fast and degrades cleanly on auto-sync
    monkeypatch.setattr("foundryctl.backups.get_server_status", lambda c, probe_health=False: ServerStatus(state="stopped"))
    monkeypatch.setattr("foundryctl.backups.get_image_digests", lambda c: {})
    monkeypatch.setattr("foundryctl.cli.backups.refresh_status", lambda c, p, probe_health=False: None)

    with rclone_lock(isolated_xdg):
        with pytest.raises(BackupError, match="Another rclone backup sync is already in progress."):
            with rclone_lock(isolated_xdg):
                pass
        with pytest.raises(BackupError, match="Another rclone backup sync is already in progress."):
            sync_backups_offsite(cfg, isolated_xdg)

        r_contended = runner.invoke(app, ["backup", "create", "--label", "contended", "--json"])
        assert r_contended.exit_code == 0, r_contended.output
        c_data = json.loads(r_contended.output)
        assert c_data["ok"] is True
        assert c_data["sync"]["ok"] is False
        assert "already in progress" in c_data["sync"]["error"]
        assert any("Offsite rclone sync failed" in w for w in c_data["warnings"])


def test_backup_create_backend_override_skips_auto_sync_and_secret_error_resilience(
    isolated_xdg: FoundryPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_foundry(isolated_xdg)
    repo_dir = tmp_path / "restic-repo"
    repo_dir.mkdir(mode=0o700)
    (repo_dir / "config").write_text("{}", encoding="utf-8")

    cfg = AppConfig(
        backup=BackupConfig(
            backend="restic",
            restic_repository=str(repo_dir),
            rclone_remote="gdrive:foundry-restic",
            rclone_auto_sync=True,
        )
    )
    save_config(cfg, isolated_xdg)

    monkeypatch.setattr("foundryctl.backups.get_server_status", lambda c, probe_health=False: ServerStatus(state="stopped"))
    monkeypatch.setattr("foundryctl.backups.get_image_digests", lambda c: {})
    monkeypatch.setattr("foundryctl.cli.backups.refresh_status", lambda c, p, probe_health=False: None)

    sync_called = False

    def _forbid_sync(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal sync_called
        sync_called = True
        raise AssertionError("sync_backups_offsite must NOT be called on --backend override!")

    monkeypatch.setattr("foundryctl.cli.backups.sync_backups_offsite", _forbid_sync)

    # Configured backend=restic, override --backend tar -> must skip auto-sync with clear warning
    r_ov = runner.invoke(app, ["backup", "create", "--backend", "tar", "--label", "override-tar", "--json"])
    assert r_ov.exit_code == 0, r_ov.output
    ov_data = json.loads(r_ov.output)
    assert ov_data["ok"] is True
    assert ov_data["backup"]["backend"] == "tar"
    assert ov_data.get("sync") is None
    assert not sync_called
    assert any(
        "Skipping auto-sync: --backend override differs from configured backup.backend." in w
        for w in ov_data["warnings"]
    )

    # Unreadable secrets.env during auto-sync must NOT fail an already-succeeded local tar backup
    cfg_tar = AppConfig(
        backup=BackupConfig(
            backend="tar",
            rclone_remote="gdrive:foundry-tar",
            rclone_auto_sync=True,
        )
    )
    save_config(cfg_tar, isolated_xdg)
    monkeypatch.setattr("foundryctl.rclone_sync.shutil.which", lambda name: "/usr/bin/rclone" if name == "rclone" else None)
    monkeypatch.setattr("foundryctl.rclone_sync.subprocess.run", lambda cmd, **kw: _completed(0, stderr="Transferred: 1/1"))
    monkeypatch.setattr(
        "foundryctl.cli.backups.sync_backups_offsite",
        sync_backups_offsite,
    )
    monkeypatch.setattr(
        "foundryctl.cli.backups.load_secrets",
        lambda paths: (_ for _ in ()).throw(SecretError("unreadable secrets.env")),
    )
    r_sec = runner.invoke(app, ["backup", "create", "--label", "bad-secrets", "--json"])
    assert r_sec.exit_code == 0, r_sec.output
    sec_data = json.loads(r_sec.output)
    assert sec_data["ok"] is True
    assert sec_data["sync"]["ok"] is True


def test_session_start_and_end_honor_restic_backend_and_auto_sync(
    isolated_xdg: FoundryPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_foundry(isolated_xdg)
    repo_dir = tmp_path / "session-restic-repo"
    repo_dir.mkdir(mode=0o700)
    (repo_dir / "config").write_text("{}", encoding="utf-8")

    set_secret("RESTIC_PASSWORD", "session-restic-secret", isolated_xdg)
    cfg = AppConfig(
        backup=BackupConfig(
            backend="restic",
            restic_repository=str(repo_dir),
            rclone_remote="gdrive:foundry-restic",
            rclone_auto_sync=True,
        )
    )
    save_config(cfg, isolated_xdg)

    restic_calls: list[tuple[str, str | None]] = []
    prune_calls: int = 0
    rclone_cmds: list[list[str]] = []

    def _fake_restic_backup(
        c: AppConfig,
        p: FoundryPaths,
        secrets: dict[str, str] | None,
        *,
        label: str | None = None,
        quiesce: bool = False,
        **kwargs: Any,
    ) -> BackupMeta:
        restic_calls.append(("backup", label))
        return BackupMeta(
            id="abcdef123456",
            created_at="2026-12-18T21:00:00Z",
            label=label,
            filename="restic:abcdef123456",
            size_bytes=2048,
            sha256="",
            compression="auto",
            scope="full",
            backend="restic",
        )

    def _fake_restic_prune(c: AppConfig, p: FoundryPaths, secrets: dict[str, str] | None) -> list[str]:
        nonlocal prune_calls
        prune_calls += 1
        return []

    def _forbid_tar(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("tar create_backup must NOT be called when backup.backend == 'restic'")

    monkeypatch.setattr("foundryctl.cli.session.restic_backup", _fake_restic_backup)
    monkeypatch.setattr("foundryctl.cli.session.restic_prune", _fake_restic_prune)
    monkeypatch.setattr("foundryctl.cli.session.create_backup", _forbid_tar)
    monkeypatch.setattr("foundryctl.rclone_sync.shutil.which", lambda name: "/usr/bin/rclone" if name == "rclone" else None)
    monkeypatch.setattr(
        "foundryctl.rclone_sync.subprocess.run",
        lambda cmd, **kw: (rclone_cmds.append(list(cmd)), _completed(0, stderr="Transferred: 1/1"))[1],
    )

    # 1. session start with backend=restic
    healthy_payload = StatusPayload(
        updated_at="2026-12-18T21:00:00Z",
        overall="running",
        server=ServerStatus(state="running", healthy=True, active_world="barovia"),
        tunnel=TunnelStatus(enabled=True, mode="quick", state="connected", public_url="https://example.trycloudflare.com"),
    )
    monkeypatch.setattr("foundryctl.cli.session.run_doctor", lambda c, p: DoctorReport(ok=True, checked_at="2026-12-18T21:00:00Z"))
    monkeypatch.setattr("foundryctl.cli.session.start_stack", lambda c, p, **kw: None)
    monkeypatch.setattr("foundryctl.cli.session.wait_for_stack_ready", lambda c, p: None)
    monkeypatch.setattr("foundryctl.cli.session.set_desired_state", lambda state, p: None)
    monkeypatch.setattr("foundryctl.cli.session.refresh_status", lambda c, p, probe_health=False: healthy_payload)

    r_start = runner.invoke(app, ["session", "start", "--no-watchdog", "--no-copy", "--json"])
    assert r_start.exit_code == 0, r_start.output
    start_data = json.loads(r_start.output)
    assert start_data["ok"] is True
    assert start_data["backup_id"] == "abcdef123456"
    assert restic_calls == [("backup", "pre-session")]
    assert prune_calls == 1

    # 2. session end with backend=restic triggers restic_backup + restic_prune AND syncs repo_dir offsite
    stopped_payload = StatusPayload(
        updated_at="2026-12-18T22:00:00Z",
        overall="stopped",
        server=ServerStatus(state="stopped", healthy=False),
        tunnel=TunnelStatus(enabled=True, mode="quick", state="stopped"),
    )
    monkeypatch.setattr("foundryctl.cli.session.check_active_users_guard", lambda c, **kw: None)
    monkeypatch.setattr("foundryctl.cli.session.stop_watchdog", lambda c, p: {"stopped": True})
    monkeypatch.setattr("foundryctl.cli.session.stop_stack", lambda c, p: None)
    monkeypatch.setattr("foundryctl.cli.session.refresh_status", lambda c, p, probe_health=False: stopped_payload)

    r_end = runner.invoke(app, ["session", "end", "--json"])
    assert r_end.exit_code == 0, r_end.output
    end_data = json.loads(r_end.output)
    assert end_data["ok"] is True
    assert end_data["backup_id"] == "abcdef123456"
    assert restic_calls == [("backup", "pre-session"), ("backup", "post-session")]
    assert prune_calls == 2
    assert end_data["sync"]["ok"] is True
    assert end_data["sync"]["backend"] == "restic"
    assert rclone_cmds[-1] == [
        "/usr/bin/rclone",
        "sync",
        "--fast-list",
        "--stats-one-line",
        "--transfers",
        "2",
        "--",
        str(repo_dir),
        "gdrive:foundry-restic",
    ]

