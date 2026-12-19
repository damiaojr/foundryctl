"""Pluggable deduplicated/offsite restic backup backend for foundryctl."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from foundryctl.backups import (
    EXCLUDED_TOP_LEVEL,
    WORLD_ONLY_REL_PATHS,
    _detect_foundry_version,
    _sanitize_label,
    atomic_swap_restored_data,
    create_backup,
)
from foundryctl.errors import BackupError
from foundryctl.models import AppConfig, BackupMeta, BackupsSummary
from foundryctl.paths import FoundryPaths, atomic_write_json, get_paths, stack_lock, utc_now_iso
from foundryctl.podman import get_image_digests, get_server_status, start_stack, stop_stack
from foundryctl.secrets import redact

SAFE_RESTIC_SNAPSHOT_ID_RE = re.compile(r"^[0-9a-fA-F]{6,64}$")
REMOTE_REPO_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
CONFLICTING_RESTIC_ENV_VARS: tuple[str, ...] = (
    "RESTIC_PASSWORD_FILE",
    "RESTIC_PASSWORD_COMMAND",
    "RESTIC_REPOSITORY_FILE",
    "RESTIC_FROM_PASSWORD_FILE",
    "RESTIC_FROM_PASSWORD_COMMAND",
    "RESTIC_FROM_REPOSITORY_FILE",
)
_EPOCH_MIN = datetime.min.replace(tzinfo=timezone.utc)


def _require_restic() -> str:
    """Return path to the `restic` binary or raise BackupError with installation hint."""
    restic_bin = shutil.which("restic")
    if not restic_bin:
        raise BackupError(
            "`restic` is not installed or not in PATH. Install restic (e.g. `sudo pacman -S restic`)."
        )
    return restic_bin


def _validate_snapshot_id(snapshot_id: str) -> str:
    cleaned = snapshot_id.strip().lower()
    if not cleaned or not SAFE_RESTIC_SNAPSHOT_ID_RE.match(cleaned):
        raise BackupError(
            f"Invalid restic snapshot ID {snapshot_id!r}. Expected 6-64 hexadecimal characters."
        )
    return cleaned


def _validate_repository_uri(repository: str | None) -> str:
    if repository is None:
        raise BackupError(
            "Restic repository is not configured. Run `foundryctl backup restic-init --repo <uri>` "
            "or `foundryctl config set backup.restic_repository <uri>`."
        )
    if any(ord(c) < 32 or ord(c) == 127 for c in repository):
        raise BackupError("Restic repository URI must not contain newlines or control characters.")
    cleaned = repository.strip()
    if not cleaned:
        raise BackupError(
            "Restic repository is not configured. Run `foundryctl backup restic-init --repo <uri>` "
            "or `foundryctl config set backup.restic_repository <uri>`."
        )
    if cleaned.startswith("-"):
        raise BackupError(f"Restic repository URI must not start with '-': {repository!r}")
    return cleaned


def _local_repo_path(repository: str) -> Path | None:
    """Return local filesystem Path if *repository* points to a local directory, else None for remote URIs."""
    if repository.startswith("local:"):
        raw = repository[len("local:") :].strip()
        return Path(raw).expanduser() if raw else None
    if REMOTE_REPO_SCHEME_RE.match(repository):
        return None
    return Path(repository).expanduser()


def _restic_env(
    cfg: AppConfig,
    secrets: dict[str, str] | None,
    *,
    repository: str | None = None,
) -> dict[str, str]:
    """Build subprocess environment passing RESTIC_REPOSITORY and RESTIC_PASSWORD strictly via env."""
    repo = _validate_repository_uri(repository if repository is not None else cfg.backup.restic_repository)
    password = (secrets or {}).get("RESTIC_PASSWORD", "")
    if not password:
        raise BackupError(
            "RESTIC_PASSWORD secret is not configured. Run `foundryctl secrets set RESTIC_PASSWORD`."
        )
    if "\n" in password or "\r" in password or "\x00" in password:
        raise BackupError("RESTIC_PASSWORD must not contain newlines or NUL bytes.")

    env = os.environ.copy()
    for conflict_var in CONFLICTING_RESTIC_ENV_VARS:
        env.pop(conflict_var, None)
    env["RESTIC_REPOSITORY"] = repo
    env["RESTIC_PASSWORD"] = password
    if cfg.backup.low_priority and "GOMAXPROCS" not in os.environ:
        env["GOMAXPROCS"] = "2"
    return env


def _scrub_output(text: str, secrets: dict[str, str] | None) -> str:
    return redact(text, secrets or {})


def _parse_rfc3339_utc(raw: str) -> tuple[datetime | None, str]:
    """Parse RFC3339/ISO-8601 timestamp into UTC datetime and normalized UTC ISO-8601 string."""
    cleaned = raw.strip()
    if not cleaned:
        return None, ""
    iso_str = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    try:
        dt = datetime.fromisoformat(iso_str)
    except ValueError:
        return None, cleaned
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt_utc = dt.astimezone(timezone.utc)
    normalized = dt_utc.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return dt_utc, normalized


def _parse_leading_json(text: str) -> Any:
    """Decode the first JSON value from *text*, ignoring trailing plain-text progress output."""
    stripped = text.lstrip()
    if not stripped:
        return None
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(stripped):
        if ch in "[{":
            try:
                obj, _ = decoder.raw_decode(stripped, idx)
                return obj
            except json.JSONDecodeError:
                continue
    return None


def write_restic_summary_cache(
    cfg: AppConfig,
    paths: FoundryPaths | None,
    snapshots: list[BackupMeta],
    *,
    count: int | None = None,
) -> BackupsSummary:
    """Atomically write 0600 restic backup summary cache for 0ms status reads."""
    p = paths or get_paths()
    effective_count = len(snapshots) if count is None else max(0, int(count))
    latest = snapshots[0] if snapshots and effective_count > 0 else None
    summary = BackupsSummary(
        count=effective_count,
        last_backup_at=latest.created_at if latest else None,
        last_backup_id=latest.id if latest else None,
    )
    payload: dict[str, Any] = {
        "repository": cfg.backup.restic_repository,
        "count": summary.count,
        "last_backup_at": summary.last_backup_at,
        "last_backup_id": summary.last_backup_id,
        "updated_at": utc_now_iso(),
    }
    p.ensure_dirs()
    atomic_write_json(p.restic_summary_cache_file, payload, mode=0o600)
    return summary


def read_restic_summary_cache(
    cfg: AppConfig,
    paths: FoundryPaths | None = None,
) -> BackupsSummary | None:
    """Read cached restic backup summary in 0ms; return None if missing, malformed, or repo changed."""
    repo = cfg.backup.restic_repository
    if not repo:
        return None
    p = paths or get_paths()
    cache_file = p.restic_summary_cache_file
    if not cache_file.exists():
        return None
    try:
        raw = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    if raw.get("repository") != repo:
        return None
    count = raw.get("count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return None
    last_backup_at = raw.get("last_backup_at")
    last_backup_id = raw.get("last_backup_id")
    if last_backup_at is not None and not isinstance(last_backup_at, str):
        return None
    if last_backup_id is not None and not isinstance(last_backup_id, str):
        return None
    return BackupsSummary(
        count=count,
        last_backup_at=last_backup_at,
        last_backup_id=last_backup_id,
    )


def _parse_snapshot_items(items: list[Any]) -> list[BackupMeta]:
    """Parse raw restic snapshot dicts into BackupMeta entries normalized to UTC, sorted newest-first."""
    sortable: list[tuple[datetime, str, BackupMeta]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id") or item.get("short_id")
        if not isinstance(raw_id, str):
            continue
        try:
            snap_id = _validate_snapshot_id(raw_id)
        except BackupError:
            continue

        tags = [str(t) for t in (item.get("tags") or []) if isinstance(t, str)]
        scope: Literal["full", "world-only"] = "world-only" if "scope:world-only" in tags else "full"
        pinned = "pinned" in tags
        label: str | None = None
        for tag in tags:
            if tag.startswith("label:") and len(tag) > len("label:"):
                label = tag[len("label:") :]
                break

        dt_utc, created_at = _parse_rfc3339_utc(str(item.get("time") or ""))
        summary_block = item.get("summary")
        if isinstance(summary_block, dict):
            size_bytes = int(
                summary_block.get("total_bytes_processed")
                or summary_block.get("data_added")
                or 0
            )
        else:
            size_bytes = int(item.get("size_bytes") or 0)

        meta = BackupMeta(
            id=snap_id,
            created_at=created_at,
            label=label,
            filename=f"restic:{snap_id}",
            size_bytes=size_bytes,
            sha256="",
            foundry_version=None,
            pinned=pinned,
            compression="auto",
            scope=scope,
            backend="restic",
        )
        sortable.append((dt_utc or _EPOCH_MIN, snap_id, meta))

    sortable.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    return [entry[2] for entry in sortable]


def _match_snapshots(snapshots: list[BackupMeta], clean_id: str) -> list[BackupMeta]:
    """Match a lowercase snapshot ID or prefix against *snapshots*."""
    target = clean_id.lower()
    exact = [snap for snap in snapshots if snap.id.lower() == target]
    if exact:
        return exact
    return [snap for snap in snapshots if snap.id.lower().startswith(target)]


def _low_priority_prefix(enabled: bool) -> list[str]:
    if not enabled:
        return []
    prefix: list[str] = []
    ionice_bin = shutil.which("ionice")
    if ionice_bin:
        prefix.extend([ionice_bin, "-c", "3", "-t"])
    nice_bin = shutil.which("nice")
    if nice_bin:
        prefix.extend([nice_bin, "-n", "15"])
    return prefix


def _run_restic(
    args: list[str],
    cfg: AppConfig,
    secrets: dict[str, str] | None,
    *,
    repository: str | None = None,
    cwd: Path | None = None,
    check: bool = True,
    low_priority: bool = False,
) -> subprocess.CompletedProcess[str]:
    restic_bin = _require_restic()
    env = _restic_env(cfg, secrets, repository=repository)
    prefix = _low_priority_prefix(low_priority and cfg.backup.low_priority)
    cmd = [*prefix, restic_bin, *args]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise BackupError(
            f"Failed executing restic {args[0] if args else ''}: {_scrub_output(str(exc), secrets)}"
        ) from exc

    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        redacted = _scrub_output(detail, secrets)
        subcmd = args[0] if args else "command"
        raise BackupError(f"restic {subcmd} failed (exit {proc.returncode}): {redacted}")
    return proc


def restic_init(
    cfg: AppConfig,
    paths: FoundryPaths | None = None,
    secrets: dict[str, str] | None = None,
    repository: str | None = None,
) -> dict[str, Any]:
    """Initialize a restic repository (creating local directories with 0700). Handles already-initialized cleanly."""
    repo = _validate_repository_uri(repository if repository is not None else cfg.backup.restic_repository)
    _require_restic()
    _restic_env(cfg, secrets, repository=repo)

    local_dir = _local_repo_path(repo)
    if local_dir is not None:
        local_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(local_dir, 0o700)
        except OSError:
            pass

    proc = _run_restic(["init"], cfg, secrets, repository=repo, check=False)
    if proc.returncode == 0:
        return {
            "ok": True,
            "repository": repo,
            "initialized": True,
            "already_initialized": False,
        }

    combined = (proc.stderr or proc.stdout or "").strip()
    lower_err = combined.lower()
    if "config file already exists" in lower_err or "already initialized" in lower_err:
        return {
            "ok": True,
            "repository": repo,
            "initialized": False,
            "already_initialized": True,
        }

    raise BackupError(f"restic init failed (exit {proc.returncode}): {_scrub_output(combined, secrets)}")


def _parse_backup_summary(stdout: str) -> dict[str, Any]:
    """Parse NDJSON or JSON summary output from `restic backup --json`."""
    summary: dict[str, Any] | None = None
    fallback: dict[str, Any] | None = None
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("message_type") == "summary":
            summary = obj
        elif "snapshot_id" in obj:
            fallback = obj

    chosen = summary or fallback
    if chosen is None:
        raise BackupError("Failed to parse summary JSON from `restic backup --json` output.")
    return chosen


def restic_backup(
    cfg: AppConfig,
    paths: FoundryPaths | None = None,
    secrets: dict[str, str] | None = None,
    label: str | None = None,
    pin: bool = False,
    world_only: bool = False,
    quiesce: bool = False,
    _lock_held: bool = False,
    *,
    foundry_version: str | None = None,
    warnings: list[str] | None = None,
) -> BackupMeta:
    """Create a deduplicated restic snapshot of FoundryVTT data, respecting stack_lock and --quiesce."""
    p = paths or get_paths()
    p.ensure_dirs()

    # Fail fast before acquiring lock or stopping server
    _require_restic()
    _restic_env(cfg, secrets)

    scope: Literal["full", "world-only"] = "world-only" if world_only else "full"
    sanitized_label = _sanitize_label(label)
    lock_cm = nullcontext() if _lock_held else stack_lock(p)
    backup_warnings: list[str] = []

    with lock_cm:
        server_was_running = False
        if cfg is not None:
            srv_state = get_server_status(cfg, probe_health=False).state
            server_was_running = srv_state in {"running", "starting"}

        if server_was_running and not quiesce:
            backup_warnings.append(
                "Taking a hot backup while FoundryVTT is running; LevelDB databases may be inconsistent. "
                "Pass --quiesce for a consistent stop-snapshot-restart backup."
            )

        quiesced = False
        paused_watchdog = False
        if server_was_running and quiesce:
            from foundryctl.watchdog import load_watchdog_state, set_desired_state

            if load_watchdog_state(p).desired_state == "running":
                set_desired_state("stopped", p)
                paused_watchdog = True
            try:
                stop_stack(cfg, p)
                quiesced = True
            except BaseException:
                if paused_watchdog:
                    set_desired_state("running", p)
                raise

        args: list[str] = [
            "backup",
            "--json",
            "--compression",
            "auto",
            "--tag",
            "foundryctl",
            "--tag",
            f"scope:{scope}",
        ]
        if sanitized_label:
            args.extend(["--tag", f"label:{sanitized_label}"])
        if pin:
            args.extend(["--tag", "pinned"])

        targets: list[str] = []
        if world_only:
            config_dir = p.data_dir / "Config"
            if config_dir.exists() and not config_dir.is_symlink():
                targets.append("Config")
            data_sub = p.data_dir / "Data"
            if data_sub.exists() and not data_sub.is_symlink():
                worlds_dir = data_sub / "worlds"
                if worlds_dir.exists() and not worlds_dir.is_symlink():
                    targets.append("Data/worlds")
            if not targets:
                if quiesced:
                    try:
                        start_stack(cfg, p, wait=False, allow_unprotected=True)
                    except Exception:
                        pass
                if paused_watchdog:
                    try:
                        from foundryctl.watchdog import set_desired_state

                        set_desired_state("running", p)
                    except Exception:
                        pass
                raise BackupError(
                    "Nothing to back up for --world-only (neither Config/ nor Data/worlds/ exists)."
                )
        else:
            if p.data_dir.exists():
                for entry in sorted(p.data_dir.iterdir()):
                    if entry.name in EXCLUDED_TOP_LEVEL or entry.name.startswith(".") or entry.is_symlink():
                        continue
                    targets.append(entry.name)
            if not targets:
                # Only emit rooted excludes when falling back to ".", avoiding exclusion of nested Logs/ dirs
                for excluded in sorted(EXCLUDED_TOP_LEVEL):
                    args.extend(["--exclude", f"/{excluded}"])
                targets = ["."]

        args.extend(["--", *targets])

        primary_exc: BaseException | None = None
        try:
            proc = _run_restic(args, cfg, secrets, cwd=p.data_dir, low_priority=True)
            summary = _parse_backup_summary(proc.stdout)
            raw_snap_id = summary.get("snapshot_id")
            if not isinstance(raw_snap_id, str) or not raw_snap_id.strip():
                raise BackupError("Restic backup summary did not include a valid snapshot_id.")
            snapshot_id = _validate_snapshot_id(raw_snap_id)
            size_bytes = int(summary.get("total_bytes_processed") or summary.get("data_added") or 0)
        except BaseException as exc:
            primary_exc = exc
            raise
        finally:
            if quiesced:
                try:
                    start_stack(cfg, p, wait=False, allow_unprotected=True)
                except Exception as restart_exc:
                    from foundryctl.watchdog import _append_log

                    _append_log(p, f"Post-quiesce server restart failed: {restart_exc}")
                    backup_warnings.append(f"Failed restarting server after quiesced backup: {restart_exc}")
                    if primary_exc is not None:
                        pass
            if paused_watchdog:
                try:
                    from foundryctl.watchdog import set_desired_state

                    set_desired_state("running", p)
                except Exception as wd_exc:
                    from foundryctl.watchdog import _append_log

                    _append_log(p, f"Failed restoring watchdog desired_state after quiesce: {wd_exc}")

        if warnings is not None:
            warnings.extend(backup_warnings)

        meta = BackupMeta(
            id=snapshot_id,
            created_at=utc_now_iso(),
            label=sanitized_label,
            filename=f"restic:{snapshot_id}",
            size_bytes=size_bytes,
            sha256="",
            foundry_version=foundry_version or _detect_foundry_version(p.data_dir),
            pinned=pin,
            compression="auto",
            image_digests=get_image_digests(cfg) if cfg is not None else {},
            warnings=list(backup_warnings),
            scope=scope,
            backend="restic",
        )
        existing_cache = read_restic_summary_cache(cfg, p)
        if existing_cache is not None:
            new_count = (
                existing_cache.count
                if existing_cache.last_backup_id == meta.id
                else existing_cache.count + 1
            )
        else:
            new_count = 1
        write_restic_summary_cache(cfg, p, [meta], count=new_count)
        return meta


def restic_snapshots(
    cfg: AppConfig,
    paths: FoundryPaths | None = None,
    secrets: dict[str, str] | None = None,
) -> list[BackupMeta]:
    """List foundryctl-tagged restic snapshots normalized to UTC and sorted newest-first."""
    p = paths or get_paths()
    proc = _run_restic(["snapshots", "--json", "--tag", "foundryctl"], cfg, secrets)
    raw_text = proc.stdout.strip()
    if not raw_text or raw_text == "null":
        write_restic_summary_cache(cfg, p, [])
        return []
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise BackupError(f"Failed parsing JSON from `restic snapshots --json`: {exc}") from exc

    if not isinstance(parsed, list):
        write_restic_summary_cache(cfg, p, [])
        return []

    result = _parse_snapshot_items(parsed)
    write_restic_summary_cache(cfg, p, result)
    return result


def _count_staged_entries(staging_dir: Path) -> int:
    count = 0
    for _, dirs, files in os.walk(staging_dir):
        count += len(dirs) + len(files)
    return count


def restic_restore(
    cfg: AppConfig,
    paths: FoundryPaths | None = None,
    secrets: dict[str, str] | None = None,
    snapshot_id: str = "",
    *,
    no_pre_backup: bool = False,
    scope: Literal["full", "world-only"] | None = None,
) -> dict[str, Any]:
    """Verify unique snapshot match, create optional pre-restore backup, and atomically swap restored data."""
    clean_id = _validate_snapshot_id(snapshot_id)
    p = paths or get_paths()
    p.ensure_dirs()

    _require_restic()
    _restic_env(cfg, secrets)

    with stack_lock(p):
        snapshots = restic_snapshots(cfg, p, secrets)
        matches = _match_snapshots(snapshots, clean_id)
        if not matches:
            raise BackupError(f"Restic snapshot {clean_id!r} not found in repository.")
        if len(matches) > 1:
            matched_preview = ", ".join(m.id[:12] for m in matches)
            raise BackupError(
                f"Restic snapshot prefix {clean_id!r} is ambiguous (matches: {matched_preview}). "
                "Provide a longer snapshot ID."
            )
        matched_snap = matches[0]
        resolved_id = matched_snap.id
        resolved_scope: Literal["full", "world-only"] = scope if scope is not None else matched_snap.scope

        pre_backup_id: str | None = None
        if resolved_scope == "world-only":
            has_existing_data = any(
                (p.data_dir / rel).exists() or (p.data_dir / rel).is_symlink()
                for rel in WORLD_ONLY_REL_PATHS
            )
        else:
            has_existing_data = any(
                entry.name not in EXCLUDED_TOP_LEVEL and not entry.name.startswith(".")
                for entry in p.data_dir.iterdir()
            )
        if not no_pre_backup and has_existing_data:
            pre_meta, _ = create_backup(
                cfg=None,
                paths=p,
                label="pre-restore",
                prune=False,
                world_only=(resolved_scope == "world-only"),
                _lock_held=True,
            )
            pre_backup_id = pre_meta.id

        staging_dir = Path(tempfile.mkdtemp(prefix=".restore-stage-", dir=str(p.data_dir.parent)))
        try:
            _run_restic(["restore", resolved_id, "--target", str(staging_dir)], cfg, secrets)
            entries_extracted = _count_staged_entries(staging_dir)
            atomic_swap_restored_data(staging_dir, p.data_dir, scope=resolved_scope, backup_id=resolved_id)
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

        return {
            "restored_id": resolved_id,
            "backend": "restic",
            "scope": resolved_scope,
            "verified": True,
            "entries_extracted": entries_extracted,
            "pre_restore_backup_id": pre_backup_id,
        }


def restic_prune(
    cfg: AppConfig,
    paths: FoundryPaths | None = None,
    secrets: dict[str, str] | None = None,
) -> list[str]:
    """Prune old restic snapshots across a shared global pool while preserving pinned and protected labels."""
    args: list[str] = [
        "forget",
        "--prune",
        "--json",
        "--group-by",
        "",
        "--tag",
        "foundryctl",
        "--keep-last",
        str(cfg.backup.retain),
        "--keep-tag",
        "pinned",
    ]
    seen_labels: set[str] = set()
    for lbl in cfg.backup.protected_labels:
        sanitized = _sanitize_label(lbl)
        if sanitized and sanitized not in seen_labels:
            seen_labels.add(sanitized)
            args.extend(["--keep-tag", f"label:{sanitized}"])

    proc = _run_restic(args, cfg, secrets, low_priority=True)
    parsed = _parse_leading_json(proc.stdout)
    p = paths or get_paths()

    removed: list[str] = []
    has_keep_field = False
    kept_raw: list[Any] = []
    if isinstance(parsed, list):
        for group in parsed:
            if not isinstance(group, dict):
                continue
            if "keep" in group:
                has_keep_field = True
                if isinstance(group.get("keep"), list):
                    kept_raw.extend(group["keep"])
            for item in group.get("remove") or []:
                if isinstance(item, dict):
                    snap_id = item.get("id") or item.get("short_id")
                    if isinstance(snap_id, str) and snap_id:
                        removed.append(snap_id.lower())

    if has_keep_field:
        kept_metas = _parse_snapshot_items(kept_raw)
        write_restic_summary_cache(cfg, p, kept_metas)
    elif parsed == [] or proc.stdout.strip() in {"", "null"}:
        write_restic_summary_cache(cfg, p, [])
    elif removed:
        existing_cache = read_restic_summary_cache(cfg, p)
        if existing_cache is not None:
            remaining = max(0, existing_cache.count - len(removed))
            last_id = (existing_cache.last_backup_id or "").lower()
            latest_was_removed = bool(
                last_id and any(last_id.startswith(r) or r.startswith(last_id) for r in removed)
            )
            still_has_latest = bool(remaining > 0 and last_id and not latest_was_removed)
            cached_metas = (
                [
                    BackupMeta(
                        id=existing_cache.last_backup_id or "",
                        created_at=existing_cache.last_backup_at or "",
                        filename=f"restic:{existing_cache.last_backup_id}",
                        size_bytes=0,
                        sha256="",
                        backend="restic",
                    )
                ]
                if still_has_latest
                else []
            )
            write_restic_summary_cache(cfg, p, cached_metas, count=remaining)

    return removed


def restic_check(
    cfg: AppConfig,
    paths: FoundryPaths | None = None,
    secrets: dict[str, str] | None = None,
    snapshot_id: str | None = None,
) -> dict[str, Any]:
    """Run `restic check` to verify repository integrity and optionally confirm a snapshot uniquely exists."""
    clean_id: str | None = None
    if snapshot_id is not None:
        clean_id = _validate_snapshot_id(snapshot_id)

    _require_restic()
    _restic_env(cfg, secrets)

    errors: list[str] = []
    repo_ok = False
    proc = _run_restic(["check"], cfg, secrets, check=False, low_priority=True)
    if proc.returncode == 0:
        repo_ok = True
    else:
        detail = (proc.stderr or proc.stdout or "").strip()
        errors.append(f"restic check failed (exit {proc.returncode}): {_scrub_output(detail, secrets)}")

    snapshot_found: bool | None = None
    if clean_id is not None:
        try:
            snapshots = restic_snapshots(cfg, paths, secrets)
            matches = _match_snapshots(snapshots, clean_id)
            if len(matches) == 1:
                snapshot_found = True
            elif len(matches) > 1:
                snapshot_found = False
                matched_preview = ", ".join(m.id[:12] for m in matches)
                errors.append(
                    f"Snapshot prefix {clean_id!r} is ambiguous (matches: {matched_preview})."
                )
            else:
                snapshot_found = False
                errors.append(f"Snapshot {clean_id!r} not found in restic repository.")
        except BackupError as exc:
            snapshot_found = False
            errors.append(str(exc))

    return {
        "ok": len(errors) == 0,
        "backend": "restic",
        "backup_id": clean_id,
        "repo_ok": repo_ok,
        "snapshot_found": snapshot_found,
        "errors": errors,
    }
