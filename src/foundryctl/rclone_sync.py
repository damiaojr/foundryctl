"""Native local-first rclone offsite backup synchronization for foundryctl."""

from __future__ import annotations

import os
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from foundryctl.errors import BackupError, SecretError
from foundryctl.models import AppConfig, _validate_rclone_bwlimit_str, _validate_rclone_remote_str
from foundryctl.paths import FoundryPaths, atomic_write_json, file_lock, get_paths, utc_now_iso
from foundryctl.restic_backend import _local_repo_path
from foundryctl.secrets import load_secrets, redact


def _require_rclone() -> str:
    """Return path to the `rclone` binary or raise BackupError with installation instructions."""
    rclone_bin = shutil.which("rclone")
    if not rclone_bin:
        raise BackupError(
            "`rclone` is not installed or not in PATH. "
            "Install rclone (`sudo pacman -S rclone`) and configure a remote via `rclone config`."
        )
    return rclone_bin


def validate_rclone_remote(remote: str) -> str:
    """Strictly validate an rclone remote target as '<remote_name>:<non_empty_subdir>'."""
    try:
        return _validate_rclone_remote_str(remote)
    except ValueError as exc:
        raise BackupError(str(exc)) from exc


def validate_rclone_bwlimit(bwlimit: str) -> str:
    """Strictly validate an rclone bandwidth limit such as '10M', '500k', or '2.5G'."""
    try:
        return _validate_rclone_bwlimit_str(bwlimit)
    except ValueError as exc:
        raise BackupError(str(exc)) from exc


@contextmanager
def rclone_lock(paths: FoundryPaths | None = None, *, blocking: bool = False) -> Iterator[None]:
    """Acquire a dedicated fcntl lock for rclone transfers without blocking stack_lock."""
    p = paths or get_paths()
    p.ensure_dirs()
    try:
        with file_lock(p.rclone_lock_file, blocking=blocking, reentrant=False):
            yield
    except BlockingIOError as exc:
        raise BackupError("Another rclone backup sync is already in progress.") from exc


def _resolve_local_restic_repo(cfg: AppConfig, *, purpose: str) -> Path:
    repo = cfg.backup.restic_repository
    if not repo:
        raise BackupError(
            f"backup.restic_repository is not configured; cannot {purpose} restic repository with rclone."
        )
    local_path = _local_repo_path(repo)
    if local_path is None:
        raise BackupError(
            f"backup.restic_repository ({repo!r}) is already a direct remote URI and does not need "
            "rclone mirroring. Configure a local filesystem path for local-first rclone sync."
        )
    return local_path


def resolve_sync_source(cfg: AppConfig, paths: FoundryPaths | None = None) -> Path:
    """Resolve and guard the local backup directory before pushing via `rclone sync`."""
    p = paths or get_paths()
    if cfg.backup.backend == "restic":
        repo_path = _resolve_local_restic_repo(cfg, purpose="sync")
        if not (repo_path / "config").is_file():
            raise BackupError(
                f"Local restic repository at {repo_path} is not initialized (missing 'config' file). "
                "Refusing to run `rclone sync` on an empty or uninitialized directory to prevent wiping remote backups."
            )
        return repo_path

    backups_dir = p.backups_dir
    has_archives = backups_dir.is_dir() and any(
        entry.is_file() and (entry.name.endswith(".tar.gz") or entry.name.endswith(".tar.zst"))
        for entry in backups_dir.iterdir()
    )
    if not has_archives:
        raise BackupError(
            f"No .tar.gz or .tar.zst backup archives found in {backups_dir}. "
            "Refusing to run `rclone sync` on an empty directory to prevent wiping remote backups."
        )
    return backups_dir


def _resolve_pull_destination(cfg: AppConfig, paths: FoundryPaths) -> Path:
    if cfg.backup.backend == "restic":
        return _resolve_local_restic_repo(cfg, purpose="pull")
    return paths.backups_dir


def _write_sync_state(
    paths: FoundryPaths,
    *,
    direction: str,
    remote: str,
    ok: bool,
    error: str | None,
    synced_at: str | None = None,
) -> dict[str, Any]:
    state_payload: dict[str, Any] = {
        "last_sync_at": synced_at or utc_now_iso(),
        "direction": direction,
        "remote": remote,
        "ok": ok,
        "error": error,
    }
    atomic_write_json(paths.rclone_sync_state_file, state_payload, mode=0o600)
    return state_payload


def sync_backups_offsite(
    cfg: AppConfig,
    paths: FoundryPaths | None = None,
    secrets: dict[str, str] | None = None,
    *,
    remote: str | None = None,
    dry_run: bool = False,
    pull: bool = False,
    bwlimit: str | None = None,
    timeout: int = 600,
) -> dict[str, Any]:
    """Push (`rclone sync`) or pull (`rclone copy`) local FoundryVTT backups with an rclone remote."""
    p = paths or get_paths()
    p.ensure_dirs()

    raw_remote = remote if remote is not None else cfg.backup.rclone_remote
    if not raw_remote:
        raise BackupError(
            "No rclone remote configured. Set `backup.rclone_remote` (e.g. `foundryctl config set "
            "backup.rclone_remote gdrive:foundry-backups`) or pass `--remote <remote:subdir>`."
        )
    target_remote = validate_rclone_remote(raw_remote)

    raw_bwlimit = bwlimit if bwlimit is not None else cfg.backup.rclone_bwlimit
    clean_bwlimit = validate_rclone_bwlimit(raw_bwlimit) if raw_bwlimit is not None else None

    rclone_bin = _require_rclone()

    if secrets is not None:
        active_secrets = secrets
    else:
        try:
            active_secrets = load_secrets(p)
        except SecretError:
            active_secrets = {}

    direction = "pull" if pull else "push"
    subcommand = "copy" if pull else "sync"

    prefix: list[str] = []
    if cfg.backup.low_priority:
        ionice_bin = shutil.which("ionice")
        if ionice_bin:
            prefix.extend([ionice_bin, "-c", "3", "-t"])
        nice_bin = shutil.which("nice")
        if nice_bin:
            prefix.extend([nice_bin, "-n", "15"])

    with rclone_lock(p):
        if pull:
            local_path = _resolve_pull_destination(cfg, p)
            if not dry_run:
                local_path.mkdir(parents=True, exist_ok=True)
                try:
                    os.chmod(local_path, 0o700)
                except OSError:
                    pass
            cmd: list[str] = [*prefix, rclone_bin, "copy", "--fast-list", "--stats-one-line"]
            if cfg.backup.low_priority:
                cmd.extend(["--transfers", "2"])
            if clean_bwlimit:
                cmd.extend(["--bwlimit", clean_bwlimit])
            if dry_run:
                cmd.append("--dry-run")
            cmd.extend(["--", target_remote, str(local_path)])
            source_str = target_remote
            dest_str = str(local_path)
        else:
            local_path = resolve_sync_source(cfg, p)
            cmd = [*prefix, rclone_bin, "sync", "--fast-list", "--stats-one-line"]
            if cfg.backup.low_priority:
                cmd.extend(["--transfers", "2"])
            if clean_bwlimit:
                cmd.extend(["--bwlimit", clean_bwlimit])
            if dry_run:
                cmd.append("--dry-run")
            cmd.extend(["--", str(local_path), target_remote])
            source_str = str(local_path)
            dest_str = target_remote

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            err_msg = redact(f"rclone {subcommand} timed out after {timeout}s.", active_secrets)
            if not dry_run:
                _write_sync_state(p, direction=direction, remote=target_remote, ok=False, error=err_msg)
            raise BackupError(err_msg) from exc
        except OSError as exc:
            err_msg = redact(f"Failed executing rclone {subcommand}: {exc}", active_secrets)
            if not dry_run:
                _write_sync_state(p, direction=direction, remote=target_remote, ok=False, error=err_msg)
            raise BackupError(err_msg) from exc

        raw_output = (proc.stderr or "").strip() or (proc.stdout or "").strip()
        redacted_output = redact(raw_output, active_secrets)

        if proc.returncode != 0:
            err_msg = (
                f"rclone {subcommand} failed (exit {proc.returncode}): {redacted_output}"
                if redacted_output
                else f"rclone {subcommand} failed (exit {proc.returncode})."
            )
            if not dry_run:
                _write_sync_state(p, direction=direction, remote=target_remote, ok=False, error=err_msg)
            raise BackupError(err_msg)

        synced_at = utc_now_iso()
        if not dry_run:
            _write_sync_state(
                p,
                direction=direction,
                remote=target_remote,
                ok=True,
                error=None,
                synced_at=synced_at,
            )

        return {
            "ok": True,
            "direction": direction,
            "backend": cfg.backup.backend,
            "source": source_str,
            "destination": dest_str,
            "remote": target_remote,
            "local_path": str(local_path),
            "dry_run": dry_run,
            "bwlimit": clean_bwlimit,
            "synced_at": synced_at,
            "output": redacted_output,
        }


def list_rclone_remotes(timeout: int = 10) -> list[str]:
    """Return configured rclone remote names (without trailing ':') via `rclone listremotes`."""
    rclone_bin = _require_rclone()
    try:
        proc = subprocess.run(
            [rclone_bin, "listremotes"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise BackupError(f"rclone listremotes timed out after {timeout}s.") from exc
    except OSError as exc:
        raise BackupError(f"Failed executing `rclone listremotes`: {exc}") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or "").strip() or (proc.stdout or "").strip()
        raise BackupError(
            f"rclone listremotes failed (exit {proc.returncode}): {detail}"
            if detail
            else f"rclone listremotes failed (exit {proc.returncode})."
        )

    remotes: list[str] = []
    for raw_line in proc.stdout.splitlines():
        name = raw_line.strip().rstrip(":")
        if name:
            remotes.append(name)
    return remotes
