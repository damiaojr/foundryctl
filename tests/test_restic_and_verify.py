"""Tests for backup verification, restic backend, stale-backup doctor checks, and CLI integration."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import subprocess
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from foundryctl.backups import create_backup, verify_backup
from foundryctl.cli import app
from foundryctl.config import load_config, save_config, set_config_value, validate_config
from foundryctl.errors import BackupError, ConfigError
from foundryctl.models import AppConfig, BackupMeta, ServerStatus
from foundryctl.paths import FoundryPaths
from foundryctl.restic_backend import (
    _require_restic,
    _restic_env,
    restic_backup,
    restic_check,
    restic_init,
    restic_prune,
    restic_restore,
    restic_snapshots,
)
from foundryctl.secrets import (
    ALLOWED_SECRET_KEYS,
    REDACTED_SECRET_KEYS,
    load_secrets,
    redact,
    set_secret,
)
from foundryctl.status import run_doctor

runner = CliRunner()


def _seed_foundry(paths: FoundryPaths, world_title: str = "Barovia") -> None:
    world_dir = paths.data_dir / "Data" / "worlds" / "barovia"
    world_dir.mkdir(parents=True, exist_ok=True)
    (world_dir / "world.json").write_text(json.dumps({"id": "barovia", "title": world_title}), encoding="utf-8")

    cfg_dir = paths.data_dir / "Config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "options.json").write_text(json.dumps({"world": "barovia", "version": "13.342"}), encoding="utf-8")

    mod_dir = paths.data_dir / "Data" / "modules" / "midi-qol"
    mod_dir.mkdir(parents=True, exist_ok=True)
    (mod_dir / "module.json").write_text(json.dumps({"id": "midi-qol"}), encoding="utf-8")

    ddb_dir = paths.data_dir / "Data" / "ddb-images"
    ddb_dir.mkdir(parents=True, exist_ok=True)
    (ddb_dir / "hero.webp").write_bytes(b"img-data")


def _completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["restic"], returncode=returncode, stdout=stdout, stderr=stderr)


# --- 1. Models, Secrets & Config ---


def test_models_secrets_and_config_phase6b(isolated_xdg: FoundryPaths) -> None:
    assert "RESTIC_PASSWORD" in ALLOWED_SECRET_KEYS
    assert "RESTIC_PASSWORD" in REDACTED_SECRET_KEYS

    set_secret("RESTIC_PASSWORD", "ultra-secret-restic-pw!", isolated_xdg)
    loaded_sec = load_secrets(isolated_xdg)
    assert loaded_sec["RESTIC_PASSWORD"] == "ultra-secret-restic-pw!"
    assert redact("error with ultra-secret-restic-pw! inside", loaded_sec) == "error with [REDACTED] inside"

    # BackupConfig defaults & valid values
    cfg = load_config(isolated_xdg)
    assert cfg.backup.backend == "tar"
    assert cfg.backup.restic_repository is None
    assert cfg.backup.stale_warning_days == 7

    set_config_value("backup.backend", "restic", isolated_xdg)
    valid, issues, _ = validate_config(isolated_xdg)
    assert not valid
    assert any("backup.restic_repository" in i for i in issues)

    for good_repo in ("/tmp/my-restic-repo", "s3:s3.amazonaws.com/bucket/foundry", "b2:bucket:path", "rclone:gdrive:f"):
        set_config_value("backup.restic_repository", good_repo, isolated_xdg)
        assert load_config(isolated_xdg).backup.restic_repository == good_repo

    set_config_value("backup.stale_warning_days", "14", isolated_xdg)
    assert load_config(isolated_xdg).backup.stale_warning_days == 14
    valid, issues, _ = validate_config(isolated_xdg)
    assert valid and issues == []

    # Invalid restic_repository values (leading '-', newlines, control chars)
    for bad_repo in ("--evil-flag", "-r /tmp/x", "/tmp/bad\nrepo", "/tmp/bad\rrepo", "/tmp/bad\x00repo", "/tmp/bad\x1brepo"):
        with pytest.raises(ConfigError):
            set_config_value("backup.restic_repository", bad_repo, isolated_xdg)

    with pytest.raises(ConfigError):
        set_config_value("backup.backend", "borg", isolated_xdg)
    with pytest.raises(ConfigError):
        set_config_value("backup.stale_warning_days", "999", isolated_xdg)

    # Legacy BackupMeta backwards compatibility
    legacy = BackupMeta.model_validate(
        {
            "id": "20261213T210000Z",
            "created_at": "2026-12-13T21:00:00Z",
            "filename": "20261213T210000Z.tar.gz",
            "size_bytes": 42,
            "sha256": "a" * 64,
        }
    )
    assert legacy.scope == "full"
    assert legacy.backend == "tar"


# --- 2. Tar verify_backup ---


def test_verify_backup_valid_tampered_corrupt_empty_and_missing_sidecar(isolated_xdg: FoundryPaths) -> None:
    _seed_foundry(isolated_xdg)
    cfg = AppConfig()

    # 1. Valid backup
    meta, _ = create_backup(cfg, isolated_xdg, label="verify-ok", prune=False)
    res = verify_backup(meta.id, cfg, isolated_xdg)
    assert res["ok"] is True
    assert res["sha256_ok"] is True
    assert res["has_config"] is True
    assert res["worlds_found"] == ["barovia"]
    assert res["members_count"] > 0
    assert res["size_bytes"] == meta.size_bytes
    assert res["errors"] == []

    # 2. Valid world-only backup
    meta_wo, _ = create_backup(cfg, isolated_xdg, label="verify-wo", prune=False, world_only=True)
    res_wo = verify_backup(meta_wo.id, cfg, isolated_xdg)
    assert res_wo["ok"] is True
    assert res_wo["scope"] == "world-only"
    assert res_wo["has_config"] is True
    assert res_wo["worlds_found"] == ["barovia"]

    # 3. SHA-256 mismatch
    archive_path = isolated_xdg.backups_dir / meta.filename
    orig_bytes = archive_path.read_bytes()
    archive_path.write_bytes(orig_bytes + b"tamper")
    res_mismatch = verify_backup(meta.id, cfg, isolated_xdg)
    assert res_mismatch["ok"] is False
    assert res_mismatch["sha256_ok"] is False
    assert any("SHA-256 mismatch" in e for e in res_mismatch["errors"])

    # 4. Corrupted tar archive bytes (with matching SHA-256 so tar parsing itself fails)
    corrupt_bytes = b"not-a-valid-gzip-tar-stream"
    archive_path.write_bytes(corrupt_bytes)
    sidecar = isolated_xdg.backups_dir / f"{meta.id}.json"
    sidecar_data = json.loads(sidecar.read_text(encoding="utf-8"))
    sidecar_data["sha256"] = hashlib.sha256(corrupt_bytes).hexdigest()
    sidecar.write_text(json.dumps(sidecar_data), encoding="utf-8")
    res_corrupt = verify_backup(meta.id, cfg, isolated_xdg)
    assert res_corrupt["ok"] is False
    assert res_corrupt["sha256_ok"] is True
    assert any("Invalid or corrupted" in e for e in res_corrupt["errors"])

    # 5. Empty tar archive (valid gzip tar with 0 members)
    empty_id = "20261218T000000Z-empty"
    empty_archive = isolated_xdg.backups_dir / f"{empty_id}.tar.gz"
    with tarfile.open(empty_archive, "w:gz"):
        pass
    empty_sha = hashlib.sha256(empty_archive.read_bytes()).hexdigest()
    (isolated_xdg.backups_dir / f"{empty_id}.json").write_text(
        json.dumps(
            {
                "id": empty_id,
                "created_at": "2026-12-18T00:00:00Z",
                "filename": f"{empty_id}.tar.gz",
                "size_bytes": empty_archive.stat().st_size,
                "sha256": empty_sha,
            }
        ),
        encoding="utf-8",
    )
    res_empty = verify_backup(empty_id, cfg, isolated_xdg)
    assert res_empty["ok"] is False
    assert res_empty["members_count"] == 0
    assert any("empty" in e.lower() for e in res_empty["errors"])

    # 6. Missing sidecar fails verification
    (isolated_xdg.backups_dir / f"{meta_wo.id}.json").unlink()
    res_nosidecar = verify_backup(meta_wo.id, cfg, isolated_xdg)
    assert res_nosidecar["ok"] is False
    assert res_nosidecar["sha256_ok"] is False
    assert any("missing its .json" in e for e in res_nosidecar["errors"])


# --- 3. Restic Backend ---


def test_restic_require_env_secret_redaction_and_init(
    isolated_xdg: FoundryPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Missing restic binary gives exact install hint
    monkeypatch.setattr("foundryctl.restic_backend.shutil.which", lambda name: None)
    with pytest.raises(BackupError, match=r"Install restic \(e\.g\. `sudo pacman -S restic`\)"):
        _require_restic()

    monkeypatch.setattr("foundryctl.restic_backend.shutil.which", lambda name: "/usr/bin/restic" if name == "restic" else None)

    cfg = AppConfig()
    secrets = {"RESTIC_PASSWORD": "TopSecretResticPassword!99"}

    # Missing repo raises
    with pytest.raises(BackupError, match="repository is not configured"):
        _restic_env(cfg, secrets)

    # Missing password raises
    cfg.backup.restic_repository = str(tmp_path / "restic-repo")
    with pytest.raises(BackupError, match="RESTIC_PASSWORD"):
        _restic_env(cfg, {})

    # Env contains RESTIC_REPOSITORY and RESTIC_PASSWORD and strips conflicting ambient RESTIC_* vars
    for conflict_var in (
        "RESTIC_PASSWORD_FILE",
        "RESTIC_PASSWORD_COMMAND",
        "RESTIC_REPOSITORY_FILE",
        "RESTIC_FROM_PASSWORD_FILE",
        "RESTIC_FROM_PASSWORD_COMMAND",
        "RESTIC_FROM_REPOSITORY_FILE",
    ):
        monkeypatch.setenv(conflict_var, "/tmp/should-be-stripped")

    env = _restic_env(cfg, secrets)
    assert env["RESTIC_REPOSITORY"] == str(tmp_path / "restic-repo")
    assert env["RESTIC_PASSWORD"] == "TopSecretResticPassword!99"
    for conflict_var in (
        "RESTIC_PASSWORD_FILE",
        "RESTIC_PASSWORD_COMMAND",
        "RESTIC_REPOSITORY_FILE",
        "RESTIC_FROM_PASSWORD_FILE",
        "RESTIC_FROM_PASSWORD_COMMAND",
        "RESTIC_FROM_REPOSITORY_FILE",
    ):
        assert conflict_var not in env

    # restic_init creates local repo dir with 0700 and passes creds strictly via env (not argv)
    calls: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"cmd": cmd, "env": kwargs.get("env", {}), "cwd": kwargs.get("cwd")})
        return _completed(0, stdout='{"id": "repo123"}')

    monkeypatch.setattr("foundryctl.restic_backend.subprocess.run", fake_run)
    local_repo = tmp_path / "new-local-repo"
    res = restic_init(cfg, isolated_xdg, secrets, repository=str(local_repo))
    assert res["ok"] is True
    assert res["initialized"] is True
    assert res["already_initialized"] is False
    assert local_repo.is_dir()
    assert stat.S_IMODE(os.stat(local_repo).st_mode) == 0o700
    assert calls[0]["cmd"] == ["/usr/bin/restic", "init"]
    assert "TopSecretResticPassword!99" not in " ".join(calls[0]["cmd"])
    assert calls[0]["env"]["RESTIC_PASSWORD"] == "TopSecretResticPassword!99"
    assert calls[0]["env"]["RESTIC_REPOSITORY"] == str(local_repo)

    # Already-initialized handled cleanly
    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda cmd, **kw: _completed(1, stderr="Fatal: create repository failed: config file already exists"),
    )
    res_existing = restic_init(cfg, isolated_xdg, secrets, repository=str(local_repo))
    assert res_existing["ok"] is True
    assert res_existing["initialized"] is False
    assert res_existing["already_initialized"] is True

    # Remote URI does not attempt local mkdir
    remote_calls: list[list[str]] = []
    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda cmd, **kw: (remote_calls.append(cmd), _completed(0))[1],
    )
    res_remote = restic_init(cfg, isolated_xdg, secrets, repository="rclone:gdrive:foundry-backups")
    assert res_remote["ok"] is True
    assert not (Path.cwd() / "rclone:gdrive:foundry-backups").exists()

    # Error stderr redacts RESTIC_PASSWORD
    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda cmd, **kw: _completed(1, stderr="Fatal auth failed for TopSecretResticPassword!99 on repo"),
    )
    with pytest.raises(BackupError) as exc_info:
        restic_init(cfg, isolated_xdg, secrets, repository=str(local_repo))
    assert "TopSecretResticPassword!99" not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


def test_restic_backup_snapshots_restore_rollback_prune_and_check(
    isolated_xdg: FoundryPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_foundry(isolated_xdg, world_title="Restic Barovia")
    monkeypatch.setattr("foundryctl.restic_backend.shutil.which", lambda name: "/usr/bin/restic" if name == "restic" else None)
    monkeypatch.setattr("foundryctl.restic_backend.get_image_digests", lambda c: {})

    cfg = AppConfig()
    cfg.backup.backend = "restic"
    cfg.backup.restic_repository = str(tmp_path / "repo")
    cfg.backup.retain = 5
    cfg.backup.protected_labels = ["pre-upgrade", "Season Finale"]
    secrets = {"RESTIC_PASSWORD": "SecretResticPass!42"}

    # 1. restic_backup (world-only + pinned + quiesce + watchdog pause/restore)
    from foundryctl.watchdog import load_watchdog_state, set_desired_state

    set_desired_state("running", isolated_xdg)
    lifecycle: list[str] = []
    monkeypatch.setattr("foundryctl.restic_backend.get_server_status", lambda c, probe_health=False: ServerStatus(state="running"))
    monkeypatch.setattr(
        "foundryctl.restic_backend.stop_stack",
        lambda c, p: lifecycle.append(f"stop:{load_watchdog_state(p).desired_state}"),
    )
    monkeypatch.setattr(
        "foundryctl.restic_backend.start_stack",
        lambda c, p, wait=False, allow_unprotected=False: lifecycle.append("start"),
    )

    recorded_cmds: list[dict[str, Any]] = []
    snap_id_wo = "a1b2c3d4e5f60123456789abcdef0123456789abcdef0123456789abcdef0123"

    def fake_backup_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append({"cmd": cmd, "env": kw.get("env", {}), "cwd": kw.get("cwd")})
        ndjson = (
            '{"message_type":"status","percent_done":0.5}\n'
            + json.dumps(
                {
                    "message_type": "summary",
                    "snapshot_id": snap_id_wo,
                    "total_bytes_processed": 4096,
                    "data_added": 1024,
                }
            )
            + "\n"
        )
        return _completed(0, stdout=ndjson)

    monkeypatch.setattr("foundryctl.restic_backend.subprocess.run", fake_backup_run)
    meta = restic_backup(cfg, isolated_xdg, secrets, label="Pre Session", pin=True, world_only=True, quiesce=True)
    assert meta.id == snap_id_wo
    assert meta.backend == "restic"
    assert meta.scope == "world-only"
    assert meta.pinned is True
    assert meta.label == "pre-session"
    assert meta.size_bytes == 4096
    assert lifecycle == ["stop:stopped", "start"]
    assert load_watchdog_state(isolated_xdg).desired_state == "running"

    cmd = recorded_cmds[0]["cmd"]
    assert cmd[:5] == ["/usr/bin/restic", "backup", "--json", "--compression", "auto"]
    assert "--tag" in cmd and "foundryctl" in cmd
    assert "scope:world-only" in cmd
    assert "label:pre-session" in cmd
    assert "pinned" in cmd
    assert cmd[-3:] == ["--", "Config", "Data/worlds"]
    assert "SecretResticPass!42" not in " ".join(cmd)
    assert recorded_cmds[0]["env"]["RESTIC_PASSWORD"] == "SecretResticPass!42"

    # Full restic_backup with explicit targets does NOT emit bare --exclude Logs (preserving nested module Logs/)
    full_cmds: list[list[str]] = []

    def fake_full_backup_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        full_cmds.append(cmd)
        return _completed(
            0,
            stdout=json.dumps({"message_type": "summary", "snapshot_id": snap_id_wo, "total_bytes_processed": 8192}),
        )

    monkeypatch.setattr("foundryctl.restic_backend.subprocess.run", fake_full_backup_run)
    restic_backup(cfg, isolated_xdg, secrets, label="full-check", world_only=False, quiesce=False)
    assert "--exclude" not in full_cmds[0]
    assert full_cmds[0][-3:] == ["--", "Config", "Data"]

    # Full restic_backup on empty data_dir falls back to "." with rooted excludes (/Logs, /container_cache)
    empty_paths = FoundryPaths(
        config_dir=isolated_xdg.config_dir,
        data_root=tmp_path / "empty_root",
        state_dir=isolated_xdg.state_dir,
        home_dir=isolated_xdg.home_dir,
    )
    empty_paths.ensure_dirs()
    restic_backup(cfg, empty_paths, secrets, label="empty-root", world_only=False, quiesce=False)
    empty_cmd = full_cmds[1]
    assert empty_cmd[-2:] == ["--", "."]
    excludes = [empty_cmd[i + 1] for i, tok in enumerate(empty_cmd) if tok == "--exclude"]
    assert excludes == ["/Logs", "/container_cache"]

    # Invalid snapshot ID from restic output is rejected
    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda c, **kw: _completed(0, stdout=json.dumps({"message_type": "summary", "snapshot_id": "../bad-id"})),
    )
    with pytest.raises(BackupError, match="Invalid restic snapshot ID"):
        restic_backup(cfg, isolated_xdg, secrets, world_only=True, quiesce=False)

    # 2. restic_snapshots parses JSON, normalizes RFC3339 offsets to UTC, and sorts by UTC datetime (not lexicographically)
    snap_id_full = "deadbeef1234567890abcdef1234567890abcdef1234567890abcdef12345678"
    snapshots_json = json.dumps(
        [
            {
                "id": snap_id_full,
                "short_id": snap_id_full[:8],
                # 14:00:00Z — lexicographically GREATER than "12:00:00-03:00", but 1 hour OLDER in UTC!
                "time": "2026-12-18T14:00:00+00:00",
                "tags": ["foundryctl", "scope:full", "label:baseline"],
                "summary": {"total_bytes_processed": 99999},
            },
            {
                "id": snap_id_wo,
                "short_id": snap_id_wo[:8],
                # 12:00:00-03:00 == 15:00:00Z (1 hour NEWER than 14:00:00+00:00)
                "time": "2026-12-18T12:00:00.123456789-03:00",
                "tags": ["foundryctl", "scope:world-only", "label:pre-session", "pinned"],
                "summary": {"total_bytes_processed": 4096},
            },
        ]
    )
    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda c, **kw: _completed(0, stdout=snapshots_json),
    )
    snaps = restic_snapshots(cfg, isolated_xdg, secrets)
    assert len(snaps) == 2
    assert snaps[0].id == snap_id_wo
    assert snaps[0].created_at == "2026-12-18T15:00:00Z"
    assert snaps[0].scope == "world-only"
    assert snaps[0].pinned is True
    assert snaps[0].label == "pre-session"
    assert snaps[1].id == snap_id_full
    assert snaps[1].created_at == "2026-12-18T14:00:00Z"
    assert snaps[1].scope == "full"

    # 3. restic_restore validates snapshot ID regex AND checks unique snapshot match BEFORE pre-restore backup
    for bad_snap in ("--flag", "abc", "../etc", "zzzzzzzz", "12345;rm -rf /"):
        with pytest.raises(BackupError, match="Invalid restic snapshot ID"):
            restic_restore(cfg, isolated_xdg, secrets, bad_snap, no_pre_backup=True)

    # Non-existent snapshot fails BEFORE creating any pre-restore backup
    assert list(isolated_xdg.backups_dir.glob("*.tar.*")) == []
    with pytest.raises(BackupError, match="not found"):
        restic_restore(cfg, isolated_xdg, secrets, "99999999", no_pre_backup=False)
    assert list(isolated_xdg.backups_dir.glob("*.tar.*")) == []

    # Ambiguous short prefix fails BEFORE creating any pre-restore backup
    ambig_json = json.dumps(
        [
            {"id": "aabbcc1111111111", "time": "2026-12-18T10:00:00Z", "tags": ["foundryctl", "scope:full"]},
            {"id": "aabbcc2222222222", "time": "2026-12-18T11:00:00Z", "tags": ["foundryctl", "scope:full"]},
        ]
    )
    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda c, **kw: _completed(0, stdout=ambig_json),
    )
    with pytest.raises(BackupError, match="ambiguous"):
        restic_restore(cfg, isolated_xdg, secrets, "AABBCC", no_pre_backup=False)
    assert list(isolated_xdg.backups_dir.glob("*.tar.*")) == []

    # 4. restic_restore world-only accepts uppercase hex prefix, swaps ONLY Config + Data/worlds, preserving static dirs
    world_json = isolated_xdg.data_dir / "Data" / "worlds" / "barovia" / "world.json"
    world_json.write_text(json.dumps({"id": "barovia", "title": "Corrupted Live"}), encoding="utf-8")
    mod_file = isolated_xdg.data_dir / "Data" / "modules" / "midi-qol" / "module.json"
    ddb_file = isolated_xdg.data_dir / "Data" / "ddb-images" / "hero.webp"

    def fake_restore_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "snapshots":
            return _completed(0, stdout=snapshots_json)
        if cmd[1] == "restore":
            target_idx = cmd.index("--target") + 1
            stage = Path(cmd[target_idx])
            (stage / "Config").mkdir(parents=True, exist_ok=True)
            (stage / "Config" / "options.json").write_text(json.dumps({"world": "barovia", "restored": True}), encoding="utf-8")
            (stage / "Data" / "worlds" / "barovia").mkdir(parents=True, exist_ok=True)
            (stage / "Data" / "worlds" / "barovia" / "world.json").write_text(
                json.dumps({"id": "barovia", "title": "Restored From Restic"}), encoding="utf-8"
            )
            return _completed(0, stdout="restored")
        raise AssertionError(f"Unexpected restic cmd: {cmd}")

    monkeypatch.setattr("foundryctl.restic_backend.subprocess.run", fake_restore_run)
    res_restore = restic_restore(cfg, isolated_xdg, secrets, snap_id_wo[:8].upper(), no_pre_backup=True)
    assert res_restore["restored_id"] == snap_id_wo
    assert res_restore["backend"] == "restic"
    assert res_restore["scope"] == "world-only"
    assert json.loads(world_json.read_text(encoding="utf-8"))["title"] == "Restored From Restic"
    assert mod_file.exists()
    assert ddb_file.read_bytes() == b"img-data"

    # 5. restic_restore atomic rollback on mid-swap os.replace failure restores original data cleanly
    world_json.write_text(json.dumps({"id": "barovia", "title": "Intact Before Swap Failure"}), encoding="utf-8")
    real_replace = os.replace

    def fail_restic_swap(src: Any, dst: Any) -> None:
        if str(dst).endswith("/Data/worlds") and ".restore-stage-" in str(src):
            raise OSError("simulated disk error during restic swap")
        real_replace(src, dst)

    monkeypatch.setattr("foundryctl.backups.os.replace", fail_restic_swap)
    with pytest.raises(BackupError, match="Failed atomically swapping"):
        restic_restore(cfg, isolated_xdg, secrets, snap_id_wo, no_pre_backup=True)
    assert json.loads(world_json.read_text(encoding="utf-8"))["title"] == "Intact Before Swap Failure"
    assert mod_file.exists()
    monkeypatch.setattr("foundryctl.backups.os.replace", real_replace)

    # 6. restic_prune passes --group-by "" and parses leading JSON followed by plain-text prune progress
    prune_cmds: list[list[str]] = []

    def fake_prune_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        prune_cmds.append(cmd)
        trailing_prune_stdout = (
            json.dumps([{"remove": [{"id": "11111111"}, {"id": "22222222"}]}])
            + "\nApplying Policy: keep 5 latest snapshots\n"
            + "loading indexes...\n"
            + "done\n"
        )
        return _completed(0, stdout=trailing_prune_stdout)

    monkeypatch.setattr("foundryctl.restic_backend.subprocess.run", fake_prune_run)
    pruned = restic_prune(cfg, isolated_xdg, secrets)
    assert pruned == ["11111111", "22222222"]
    pcmd = prune_cmds[0]
    assert pcmd[:8] == ["/usr/bin/restic", "forget", "--prune", "--json", "--group-by", "", "--tag", "foundryctl"]
    assert "--keep-last" in pcmd and pcmd[pcmd.index("--keep-last") + 1] == "5"
    # Verify keep-tags
    keep_tags = [pcmd[i + 1] for i, tok in enumerate(pcmd) if tok == "--keep-tag"]
    assert keep_tags == ["pinned", "label:pre-upgrade", "label:season-finale"]

    # 7. restic_check (uppercase hex match, ambiguous prefix, missing snapshot, and repo error redaction)
    def fake_check_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "check":
            return _completed(0, stdout="no errors were found")
        if cmd[1] == "snapshots":
            return _completed(0, stdout=snapshots_json)
        raise AssertionError(cmd)

    monkeypatch.setattr("foundryctl.restic_backend.subprocess.run", fake_check_run)
    chk_ok = restic_check(cfg, isolated_xdg, secrets, snapshot_id=snap_id_wo[:8].upper())
    assert chk_ok["ok"] is True
    assert chk_ok["backup_id"] == snap_id_wo[:8].lower()
    assert chk_ok["repo_ok"] is True
    assert chk_ok["snapshot_found"] is True
    assert chk_ok["errors"] == []

    chk_missing = restic_check(cfg, isolated_xdg, secrets, snapshot_id="ffffffff")
    assert chk_missing["ok"] is False
    assert chk_missing["repo_ok"] is True
    assert chk_missing["snapshot_found"] is False
    assert any("not found" in e for e in chk_missing["errors"])

    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda c, **kw: _completed(0, stdout="ok") if c[1] == "check" else _completed(0, stdout=ambig_json),
    )
    chk_ambig = restic_check(cfg, isolated_xdg, secrets, snapshot_id="AABBCC")
    assert chk_ambig["ok"] is False
    assert chk_ambig["snapshot_found"] is False
    assert any("ambiguous" in e for e in chk_ambig["errors"])

    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda c, **kw: _completed(1, stderr="corrupt pack with SecretResticPass!42") if c[1] == "check" else _completed(0, stdout="[]"),
    )
    chk_fail = restic_check(cfg, isolated_xdg, secrets)
    assert chk_fail["ok"] is False
    assert chk_fail["repo_ok"] is False
    assert "SecretResticPass!42" not in " ".join(chk_fail["errors"])
    assert "[REDACTED]" in " ".join(chk_fail["errors"])


# --- 4. Doctor backup_freshness & restic checks ---


def test_doctor_backup_freshness_and_restic_checks(
    isolated_xdg: FoundryPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("foundryctl.status.get_podman_version", lambda: "podman version 5.3.0")
    monkeypatch.setattr("foundryctl.status.check_podman_unshare", lambda: (True, "OK"))
    monkeypatch.setattr("foundryctl.status.get_server_status", lambda c, probe_health=False: ServerStatus(state="stopped"))
    monkeypatch.setattr("foundryctl.status._port_is_listening", lambda h, p: False)

    # 1. Zero backups -> backup_freshness warn
    cfg = AppConfig()
    report_zero = run_doctor(cfg, isolated_xdg)
    fresh_zero = next(c for c in report_zero.checks if c.name == "backup_freshness")
    assert fresh_zero.status == "warn"
    assert "No backups" in fresh_zero.message
    assert not any(c.name.startswith("restic_") for c in report_zero.checks)

    # 2. Fresh backup -> backup_freshness ok
    _seed_foundry(isolated_xdg)
    meta, _ = create_backup(cfg, isolated_xdg, label="fresh", prune=False)
    report_fresh = run_doctor(cfg, isolated_xdg)
    fresh_ok = next(c for c in report_fresh.checks if c.name == "backup_freshness")
    assert fresh_ok.status == "ok"

    # 3. Stale backup (> 7 days old) -> backup_freshness warn
    sidecar = isolated_xdg.backups_dir / f"{meta.id}.json"
    old_ts = (datetime.now(timezone.utc) - timedelta(days=12)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    data["created_at"] = old_ts
    sidecar.write_text(json.dumps(data), encoding="utf-8")

    report_stale = run_doctor(cfg, isolated_xdg)
    fresh_stale = next(c for c in report_stale.checks if c.name == "backup_freshness")
    assert fresh_stale.status == "warn"
    assert "days old" in fresh_stale.message

    # 4. stale_warning_days = 0 disables warning
    cfg.backup.stale_warning_days = 0
    report_disabled = run_doctor(cfg, isolated_xdg)
    fresh_dis = next(c for c in report_disabled.checks if c.name == "backup_freshness")
    assert fresh_dis.status == "ok"
    assert "disabled" in fresh_dis.message.lower()

    # 5. Restic backend missing binary, repo, and password -> all 3 error + backup_freshness warn
    cfg_restic = AppConfig()
    cfg_restic.backup.backend = "restic"
    cfg_restic.backup.restic_repository = None
    save_config(cfg_restic, isolated_xdg)
    monkeypatch.setattr("foundryctl.status.shutil.which", lambda name: None)

    report_r_err = run_doctor(cfg_restic, isolated_xdg)
    assert report_r_err.ok is False
    checks_by_name = {c.name: c for c in report_r_err.checks}
    assert checks_by_name["restic_binary"].status == "error"
    assert checks_by_name["restic_repository"].status == "error"
    assert checks_by_name["restic_password"].status == "error"
    assert checks_by_name["backup_freshness"].status == "warn"

    # 6. Restic backend fully configured -> queries restic_snapshots() for backup_freshness!
    cfg_restic.backup.restic_repository = str(tmp_path / "repo")
    save_config(cfg_restic, isolated_xdg)
    set_secret("RESTIC_PASSWORD", "valid-restic-pass", isolated_xdg)
    monkeypatch.setattr("foundryctl.status.shutil.which", lambda name: "/usr/bin/restic" if name == "restic" else None)
    monkeypatch.setattr("foundryctl.restic_backend.shutil.which", lambda name: "/usr/bin/restic" if name == "restic" else None)

    # Fresh restic snapshot -> backup_freshness OK (even though local tar archive is stale!)
    fresh_ts = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda cmd, **kw: _completed(
            0,
            stdout=json.dumps([{"id": "abcdef123456", "time": fresh_ts, "tags": ["foundryctl", "scope:full"]}]),
        ),
    )
    report_r_ok = run_doctor(cfg_restic, isolated_xdg)
    checks_ok = {c.name: c for c in report_r_ok.checks}
    assert checks_ok["restic_binary"].status == "ok"
    assert checks_ok["restic_repository"].status == "ok"
    assert checks_ok["restic_password"].status == "ok"
    assert checks_ok["backup_freshness"].status == "ok"
    assert "abcdef123456" in checks_ok["backup_freshness"].message

    # Stale restic snapshot -> backup_freshness warn
    stale_restic_ts = (datetime.now(timezone.utc) - timedelta(days=10)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda cmd, **kw: _completed(
            0,
            stdout=json.dumps([{"id": "fedcba654321", "time": stale_restic_ts, "tags": ["foundryctl", "scope:full"]}]),
        ),
    )
    report_r_stale = run_doctor(cfg_restic, isolated_xdg)
    fresh_r_stale = next(c for c in report_r_stale.checks if c.name == "backup_freshness")
    assert fresh_r_stale.status == "warn"
    assert "fedcba654321" in fresh_r_stale.message

    # Restic snapshot query error -> backup_freshness warn with secret redacted (does not crash doctor)
    monkeypatch.setattr(
        "foundryctl.restic_backend.subprocess.run",
        lambda cmd, **kw: _completed(1, stderr="network error with valid-restic-pass"),
    )
    report_r_query_err = run_doctor(cfg_restic, isolated_xdg)
    fresh_r_err = next(c for c in report_r_query_err.checks if c.name == "backup_freshness")
    assert fresh_r_err.status == "warn"
    assert "valid-restic-pass" not in fresh_r_err.message
    assert "[REDACTED]" in fresh_r_err.message


# --- 5. CLI Integration ---


def test_cli_backup_world_only_verify_and_restic_init(
    isolated_xdg: FoundryPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: None)
    monkeypatch.setattr("foundryctl.agent.shutil.which", lambda name: None)
    _seed_foundry(isolated_xdg, world_title="CLI World")

    # 1. backup create --world-only --json
    r_wo = runner.invoke(app, ["backup", "create", "--world-only", "--label", "quick-save", "--json"])
    assert r_wo.exit_code == 0, r_wo.output
    wo_data = json.loads(r_wo.output)
    assert wo_data["ok"] is True
    assert wo_data["backup"]["scope"] == "world-only"
    assert wo_data["backup"]["backend"] == "tar"
    bk_id = wo_data["backup"]["id"]

    # 2. backup verify <id> --json (valid -> exit 0)
    r_ver_ok = runner.invoke(app, ["backup", "verify", bk_id, "--json"])
    assert r_ver_ok.exit_code == 0, r_ver_ok.output
    ver_data = json.loads(r_ver_ok.output)
    assert ver_data["ok"] is True
    assert ver_data["sha256_ok"] is True
    assert ver_data["has_config"] is True
    assert ver_data["worlds_found"] == ["barovia"]

    # Tamper archive -> backup verify exits 5 with ok=False
    arch = isolated_xdg.backups_dir / wo_data["backup"]["filename"]
    arch.write_bytes(arch.read_bytes() + b"corrupted")
    r_ver_fail = runner.invoke(app, ["backup", "verify", bk_id, "--json"])
    assert r_ver_fail.exit_code == 5
    ver_fail_data = json.loads(r_ver_fail.output)
    assert ver_fail_data["ok"] is False
    assert ver_fail_data["sha256_ok"] is False

    # 3. backup restic-init --repo <path> --json saves backup.restic_repository
    set_secret("RESTIC_PASSWORD", "cli-restic-secret", isolated_xdg)
    monkeypatch.setattr("foundryctl.restic_backend.shutil.which", lambda name: "/usr/bin/restic" if name == "restic" else None)

    snap_id = "abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890"
    snaps_payload = json.dumps(
        [
            {
                "id": snap_id,
                "short_id": snap_id[:8],
                "time": "2026-12-18T19:00:00Z",
                "tags": ["foundryctl", "scope:world-only", "label:cli-snap"],
                "summary": {"total_bytes_processed": 2048},
            }
        ]
    )

    def fake_cli_restic(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        sub = cmd[1]
        if sub == "init":
            return _completed(0, stdout="created restic repository")
        if sub == "backup":
            return _completed(
                0,
                stdout=json.dumps({"message_type": "summary", "snapshot_id": snap_id, "total_bytes_processed": 2048}),
            )
        if sub == "forget":
            return _completed(0, stdout="[]")
        if sub == "snapshots":
            return _completed(0, stdout=snaps_payload)
        if sub == "check":
            return _completed(0, stdout="no errors were found")
        raise AssertionError(f"Unexpected restic subcmd: {cmd}")

    monkeypatch.setattr("foundryctl.restic_backend.subprocess.run", fake_cli_restic)

    repo_dir = tmp_path / "cli-restic-repo"
    r_init = runner.invoke(app, ["backup", "restic-init", "--repo", str(repo_dir), "--json"])
    assert r_init.exit_code == 0, r_init.output
    init_data = json.loads(r_init.output)
    assert init_data["ok"] is True
    assert init_data["initialized"] is True
    assert init_data["config_saved"] is True
    assert load_config(isolated_xdg).backup.restic_repository == str(repo_dir)

    # 4. backup create / list / verify with --backend restic
    r_rcreate = runner.invoke(
        app,
        ["backup", "create", "--backend", "restic", "--world-only", "--label", "cli-snap", "--json"],
    )
    assert r_rcreate.exit_code == 0, r_rcreate.output
    rc_data = json.loads(r_rcreate.output)
    assert rc_data["ok"] is True
    assert rc_data["backup"]["backend"] == "restic"
    assert rc_data["backup"]["scope"] == "world-only"
    assert rc_data["backup"]["id"] == snap_id

    r_rlist = runner.invoke(app, ["backup", "list", "--backend", "restic", "--json"])
    assert r_rlist.exit_code == 0, r_rlist.output
    rl_data = json.loads(r_rlist.output)
    assert rl_data["backend"] == "restic"
    assert rl_data["count"] == 1
    assert rl_data["backups"][0]["id"] == snap_id

    r_rverify = runner.invoke(app, ["backup", "verify", snap_id[:8], "--backend", "restic", "--json"])
    assert r_rverify.exit_code == 0, r_rverify.output
    rv_data = json.loads(r_rverify.output)
    assert rv_data["ok"] is True
    assert rv_data["backend"] == "restic"
    assert rv_data["snapshot_found"] is True
