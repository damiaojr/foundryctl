"""Timestamped tar.gz / tar.zst backup creation, retention pruning, and atomic validated restore."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tarfile
import tempfile
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from foundryctl.errors import BackupError
from foundryctl.models import AppConfig, BackupMeta, BackupRecord, BackupsSummary
from foundryctl.paths import FoundryPaths, atomic_write_json, get_paths, stack_lock, utc_now_iso
from foundryctl.podman import get_image_digests, get_server_status, start_stack, stop_stack

EXCLUDED_TOP_LEVEL = frozenset({"container_cache", "Logs"})
WORLD_ONLY_REL_PATHS: tuple[Path, ...] = (Path("Config"), Path("Data") / "worlds")
SAFE_LABEL_RE = re.compile(r"[^a-zA-Z0-9_-]+")
SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
SAFE_ARCHIVE_FILENAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*\.tar\.(?:gz|zst)$")
FREE_SPACE_MARGIN_BYTES = 128 * 1024 * 1024  # 128 MiB
MAX_TAR_UNCOMPRESSED_BYTES = 20 * 1024 * 1024 * 1024  # 20 GiB
MAX_TAR_MEMBER_COUNT = 200_000


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sanitize_label(label: str | None) -> str | None:
    if not label:
        return None
    cleaned = SAFE_LABEL_RE.sub("-", label.strip()).strip("-").lower()
    return cleaned[:40].strip("-") or None


def _tar_write_mode(compression: str) -> tuple[str, str]:
    normalized = compression.strip().lower()
    if normalized == "gzip":
        return "w:gz", ".tar.gz"
    if normalized == "zstd":
        return "w:zst", ".tar.zst"
    raise BackupError(f"Unsupported backup compression {compression!r}. Use 'gzip' or 'zstd'.")


def _tar_read_mode(archive_path: Path) -> str:
    if archive_path.name.endswith(".tar.zst"):
        return "r:zst"
    if archive_path.name.endswith(".tar.gz"):
        return "r:gz"
    raise BackupError(f"Unsupported backup archive extension: {archive_path.name!r}")


def _validate_meta_filename(filename: str, backups_dir: Path) -> Path:
    """Strictly validate backup archive filename stays inside backups_dir with no traversal."""
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise BackupError(f"Unsafe backup filename in metadata: {filename!r}")
    posix = PurePosixPath(filename)
    if posix.parts != (filename,) or not SAFE_ARCHIVE_FILENAME_RE.match(filename):
        raise BackupError(f"Invalid backup archive filename in metadata: {filename!r}")
    resolved_root = backups_dir.resolve()
    candidate = (resolved_root / filename).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise BackupError(f"Backup filename escapes backups directory: {filename!r}") from exc
    return candidate


def _detect_foundry_version(data_dir: Path) -> str | None:
    options_path = data_dir / "Config" / "options.json"
    if options_path.exists():
        try:
            data = json.loads(options_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("version"):
                return str(data["version"])
        except (OSError, json.JSONDecodeError):
            pass
    return None


def _walk_regular_size(target: Path) -> int:
    """Return total regular-file bytes under *target*, skipping symlinks."""
    if not target.exists() or target.is_symlink():
        return 0
    if target.is_file():
        try:
            return target.lstat().st_size
        except OSError:
            return 0
    total = 0
    if target.is_dir():
        for root, dirs, files in os.walk(target, followlinks=False):
            # Do not walk into symlinked subdirectories
            dirs[:] = [d for d in dirs if not Path(root, d).is_symlink()]
            for fname in files:
                fpath = Path(root, fname)
                if fpath.is_symlink():
                    continue
                try:
                    total += fpath.lstat().st_size
                except OSError:
                    pass
    return total


def _estimate_data_size(data_dir: Path, *, world_only: bool = False) -> int:
    """Estimate total regular-file bytes under data_dir (full or world-only), excluding cache/Logs/symlinks."""
    if not data_dir.exists():
        return 0
    total = 0
    if world_only:
        config_dir = data_dir / "Config"
        total += _walk_regular_size(config_dir)
        data_sub = data_dir / "Data"
        if data_sub.exists() and not data_sub.is_symlink():
            total += _walk_regular_size(data_sub / "worlds")
        return total
    for entry in data_dir.iterdir():
        if entry.name in EXCLUDED_TOP_LEVEL or entry.name.startswith(".") or entry.is_symlink():
            continue
        total += _walk_regular_size(entry)
    return total


def _generate_backup_id(backups_dir: Path, label: str | None) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    slug = _sanitize_label(label)
    base_id = f"{stamp}-{slug}" if slug else stamp
    candidate = base_id
    counter = 1
    while (
        (backups_dir / f"{candidate}.tar.gz").exists()
        or (backups_dir / f"{candidate}.tar.zst").exists()
        or (backups_dir / f"{candidate}.json").exists()
    ):
        candidate = f"{base_id}-{counter}"
        counter += 1
    return candidate


def list_backups(paths: FoundryPaths | None = None) -> list[BackupMeta]:
    """List all valid backups sorted newest-first."""
    p = paths or get_paths()
    if not p.backups_dir.exists():
        return []
    metas: list[BackupMeta] = []
    for meta_file in p.backups_dir.glob("*.json"):
        try:
            raw = json.loads(meta_file.read_text(encoding="utf-8"))
            meta = BackupRecord.model_validate(raw)
            archive_path = _validate_meta_filename(meta.filename, p.backups_dir)
        except Exception:
            continue
        if archive_path.is_file():
            metas.append(meta)
    metas.sort(key=lambda m: (m.created_at, m.id), reverse=True)
    return metas


def get_backups_summary(
    paths: FoundryPaths | None = None,
    config: AppConfig | None = None,
) -> BackupsSummary:
    """Return compact backup summary for canonical status payload (0ms cache for restic)."""
    if config is not None and config.backup.backend == "restic":
        from foundryctl.restic_backend import read_restic_summary_cache

        return read_restic_summary_cache(config, paths) or BackupsSummary(count=0)
    backups = list_backups(paths)
    if not backups:
        return BackupsSummary(count=0, last_backup_at=None, last_backup_id=None)
    latest = backups[0]
    return BackupsSummary(
        count=len(backups),
        last_backup_at=latest.created_at,
        last_backup_id=latest.id,
    )


def _is_backup_protected(meta: BackupMeta, protected_labels: set[str]) -> bool:
    if meta.pinned:
        return True
    if not meta.label or not protected_labels:
        return False
    if meta.label in protected_labels:
        return True
    sanitized = _sanitize_label(meta.label)
    return bool(sanitized and sanitized in protected_labels)


def prune_backups(
    retain: int,
    paths: FoundryPaths | None = None,
    *,
    protected_labels: list[str] | set[str] | None = None,
) -> list[str]:
    """Delete unprotected backups beyond *retain* newest unprotected entries. Returns removed backup IDs."""
    p = paths or get_paths()
    if retain < 1:
        return []

    protected_set: set[str] = set()
    for lbl in protected_labels or ():
        if lbl:
            protected_set.add(lbl.strip())
            sanitized = _sanitize_label(lbl)
            if sanitized:
                protected_set.add(sanitized)

    backups = list_backups(p)
    unprotected = [meta for meta in backups if not _is_backup_protected(meta, protected_set)]
    to_remove = unprotected[retain:]
    removed_ids: list[str] = []
    for meta in to_remove:
        try:
            archive = _validate_meta_filename(meta.filename, p.backups_dir)
        except BackupError:
            continue
        if not SAFE_ID_RE.match(meta.id) or ".." in meta.id:
            continue
        meta_path = (p.backups_dir / f"{meta.id}.json").resolve()
        try:
            meta_path.relative_to(p.backups_dir.resolve())
        except ValueError:
            continue
        archive.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
        removed_ids.append(meta.id)
    return removed_ids


def create_backup(
    cfg: AppConfig | None = None,
    paths: FoundryPaths | None = None,
    *,
    label: str | None = None,
    foundry_version: str | None = None,
    prune: bool = True,
    quiesce: bool = False,
    pin: bool = False,
    compression: Literal["gzip", "zstd"] | None = None,
    world_only: bool = False,
    warnings: list[str] | None = None,
    _lock_held: bool = False,
) -> tuple[BackupMeta, list[str]]:
    """Create a timestamped tar.gz or tar.zst backup of FoundryVTT data and optionally prune old backups."""
    p = paths or get_paths()
    p.ensure_dirs()

    chosen_compression = compression or (cfg.backup.compression if cfg is not None else "gzip")
    write_mode, archive_ext = _tar_write_mode(chosen_compression)
    scope: Literal["full", "world-only"] = "world-only" if world_only else "full"

    lock_cm = nullcontext() if _lock_held else stack_lock(p)
    backup_warnings: list[str] = []

    with lock_cm:
        # Preflight free-space check before stopping anything or allocating temp archives
        estimated_bytes = _estimate_data_size(p.data_dir, world_only=world_only)
        required_bytes = estimated_bytes + FREE_SPACE_MARGIN_BYTES
        free_bytes = shutil.disk_usage(p.backups_dir).free
        if free_bytes < required_bytes:
            raise BackupError(
                f"Insufficient free disk space in {p.backups_dir}: "
                f"{free_bytes} bytes free, need at least {required_bytes} bytes "
                f"(estimated data {estimated_bytes} bytes + 128 MiB safety margin)."
            )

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
        if server_was_running and quiesce and cfg is not None:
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

        skipped_symlinks = 0
        primary_exc: BaseException | None = None
        try:
            backup_id = _generate_backup_id(p.backups_dir, label)
            filename = f"{backup_id}{archive_ext}"
            archive_path = p.backups_dir / filename
            meta_path = p.backups_dir / f"{backup_id}.json"

            fd, tmp_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=str(p.backups_dir))
            os.close(fd)
            tmp_path = Path(tmp_name)

            def _filter_member(tarinfo: tarfile.TarInfo) -> tarfile.TarInfo | None:
                nonlocal skipped_symlinks
                if tarinfo.issym() or tarinfo.islnk():
                    skipped_symlinks += 1
                    return None
                return tarinfo

            try:
                with tarfile.open(tmp_path, mode=write_mode) as tar:
                    if p.data_dir.exists():
                        if world_only:
                            config_dir = p.data_dir / "Config"
                            if config_dir.is_symlink():
                                skipped_symlinks += 1
                            elif config_dir.exists():
                                tar.add(config_dir, arcname="Config", recursive=True, filter=_filter_member)

                            data_sub = p.data_dir / "Data"
                            if data_sub.is_symlink():
                                skipped_symlinks += 1
                            elif data_sub.exists():
                                worlds_dir = data_sub / "worlds"
                                if worlds_dir.is_symlink():
                                    skipped_symlinks += 1
                                elif worlds_dir.exists():
                                    tar.add(worlds_dir, arcname="Data/worlds", recursive=True, filter=_filter_member)
                        else:
                            for entry in sorted(p.data_dir.iterdir()):
                                if entry.name in EXCLUDED_TOP_LEVEL or entry.name.startswith("."):
                                    continue
                                if entry.is_symlink():
                                    skipped_symlinks += 1
                                    continue
                                tar.add(entry, arcname=entry.name, recursive=True, filter=_filter_member)
                os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, archive_path)
            except tarfile.CompressionError as exc:
                tmp_path.unlink(missing_ok=True)
                hint = " (zstd requires Python 3.14+ or use --compression gzip)" if chosen_compression == "zstd" else ""
                raise BackupError(f"Compression error creating {chosen_compression} backup archive{hint}: {exc}") from exc
            except (tarfile.TarError, OSError) as exc:
                tmp_path.unlink(missing_ok=True)
                raise BackupError(f"Failed creating {chosen_compression} backup archive: {exc}") from exc
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                raise
        except BaseException as exc:
            primary_exc = exc
            raise
        finally:
            if quiesced and cfg is not None:
                try:
                    # Server was already running before quiesce; preserve running state cleanly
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

        if skipped_symlinks > 0:
            backup_warnings.append(
                f"Skipped {skipped_symlinks} symlink(s)/hardlink(s) while creating backup archive."
            )

        if warnings is not None:
            warnings.extend(backup_warnings)

        size_bytes = archive_path.stat().st_size
        sha256 = _sha256_file(archive_path)
        version = foundry_version or _detect_foundry_version(p.data_dir)
        image_digests = get_image_digests(cfg) if cfg is not None else {}

        meta = BackupMeta(
            id=backup_id,
            created_at=utc_now_iso(),
            label=_sanitize_label(label),
            filename=filename,
            size_bytes=size_bytes,
            sha256=sha256,
            foundry_version=version,
            pinned=pin,
            compression=chosen_compression,
            image_digests=image_digests,
            warnings=list(backup_warnings),
            scope=scope,
            backend="tar",
        )
        atomic_write_json(meta_path, meta.model_dump(), mode=0o600)

        pruned: list[str] = []
        if prune and cfg is not None:
            pruned = prune_backups(
                cfg.backup.retain,
                p,
                protected_labels=cfg.backup.protected_labels,
            )
        return meta, pruned


def validate_tar_members(
    tar: tarfile.TarFile,
    target_dir: Path,
    *,
    max_uncompressed_bytes: int = MAX_TAR_UNCOMPRESSED_BYTES,
    max_member_count: int = MAX_TAR_MEMBER_COUNT,
) -> list[tarfile.TarInfo]:
    """Lazily validate every tar member against traversal, symlinks/hardlinks, special files, and tar-bombs."""
    resolved_root = target_dir.resolve()
    members: list[tarfile.TarInfo] = []
    member_count = 0
    total_uncompressed = 0

    for member in tar:
        member_count += 1
        if member_count > max_member_count:
            raise BackupError(
                f"Backup archive exceeds maximum allowed member count (>{max_member_count})."
            )

        raw_name = member.name
        if not raw_name or "\x00" in raw_name:
            raise BackupError(f"Invalid archive entry name: {raw_name!r}")

        posix_path = PurePosixPath(raw_name)
        if posix_path.is_absolute() or raw_name.startswith("/"):
            raise BackupError(f"Unsafe absolute path in backup archive: {raw_name!r}")
        if ".." in posix_path.parts:
            raise BackupError(f"Unsafe path traversal entry in backup archive: {raw_name!r}")

        dest_path = (resolved_root / Path(*posix_path.parts)).resolve()
        try:
            dest_path.relative_to(resolved_root)
        except ValueError as exc:
            raise BackupError(f"Archive entry escapes target directory: {raw_name!r}") from exc

        if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
            raise BackupError(f"Unsupported special/device file in backup archive: {raw_name!r}")

        if member.issym():
            raise BackupError(f"Symlink entry not permitted in backup archive: {raw_name!r} -> {member.linkname!r}")

        if member.islnk():
            raise BackupError(f"Hardlink entry not permitted in backup archive: {raw_name!r} -> {member.linkname!r}")

        if not (member.isfile() or member.isdir()):
            raise BackupError(f"Unsupported tar member type in backup archive: {raw_name!r}")

        if member.size < 0:
            raise BackupError(f"Invalid negative member size in backup archive: {raw_name!r}")
        total_uncompressed += member.size
        if total_uncompressed > max_uncompressed_bytes:
            raise BackupError(
                f"Backup archive cumulative uncompressed size exceeds maximum allowed limit "
                f"({total_uncompressed} > {max_uncompressed_bytes} bytes)."
            )
        members.append(member)

    return members


def _resolve_backup(backup_id: str, paths: FoundryPaths) -> tuple[str, Path, BackupMeta | None]:
    clean_id = backup_id.strip()
    if not clean_id or "/" in clean_id or "\\" in clean_id or ".." in clean_id or not SAFE_ID_RE.match(clean_id):
        raise BackupError(f"Invalid backup identifier: {backup_id!r}")

    explicit_ext: str | None = None
    if clean_id.endswith(".tar.gz"):
        clean_id = clean_id[: -len(".tar.gz")]
        explicit_ext = ".tar.gz"
    elif clean_id.endswith(".tar.zst"):
        clean_id = clean_id[: -len(".tar.zst")]
        explicit_ext = ".tar.zst"

    if not clean_id or not SAFE_ID_RE.match(clean_id):
        raise BackupError(f"Invalid backup identifier: {backup_id!r}")

    meta_path = (paths.backups_dir / f"{clean_id}.json").resolve()
    try:
        meta_path.relative_to(paths.backups_dir.resolve())
    except ValueError as exc:
        raise BackupError(f"Invalid backup metadata path for {backup_id!r}") from exc

    meta: BackupMeta | None = None
    archive_path: Path | None = None

    if meta_path.exists():
        try:
            meta = BackupRecord.model_validate(json.loads(meta_path.read_text(encoding="utf-8")))
        except Exception as exc:
            raise BackupError(f"Corrupt backup metadata for {clean_id}: {exc}") from exc
        archive_path = _validate_meta_filename(meta.filename, paths.backups_dir)
    else:
        candidates = (
            [f"{clean_id}{explicit_ext}"]
            if explicit_ext is not None
            else [f"{clean_id}.tar.gz", f"{clean_id}.tar.zst"]
        )
        for cand_name in candidates:
            cand_path = _validate_meta_filename(cand_name, paths.backups_dir)
            if cand_path.is_file():
                archive_path = cand_path
                break
        if archive_path is None:
            archive_path = _validate_meta_filename(candidates[0], paths.backups_dir)

    if not archive_path.is_file():
        raise BackupError(f"Backup {clean_id!r} not found in {paths.backups_dir}")
    return clean_id, archive_path, meta


def get_backup_meta(backup_id: str, paths: FoundryPaths | None = None) -> BackupMeta:
    """Load and validate metadata for a specific backup ID."""
    p = paths or get_paths()
    clean_id, _, meta = _resolve_backup(backup_id, p)
    if meta is None:
        raise BackupError(f"Backup {clean_id!r} is missing its .json metadata sidecar.")
    return meta


def atomic_swap_restored_data(
    staging_dir: Path,
    data_dir: Path,
    *,
    scope: Literal["full", "world-only"] = "full",
    backup_id: str = "",
) -> None:
    """Atomically swap staged restored data into data_dir with rollback preservation on failure.

    When scope == "world-only", only Config/ and Data/worlds/ are swapped, leaving
    Data/modules, Data/systems, Data/ddb-images, Data/assets, container_cache, and Logs untouched.
    """
    rollback_dir = Path(tempfile.mkdtemp(prefix=".restore-rollback-", dir=str(data_dir.parent)))
    preserve_rollback = False
    try:
        if scope == "world-only":
            staged_rels = [rel for rel in WORLD_ONLY_REL_PATHS if (staging_dir / rel).exists()]
            if not staged_rels:
                raise BackupError(
                    f"Backup archive {backup_id!r} contains no restorable world-only entries (Config or Data/worlds)."
                )
            existing_rels = [
                rel
                for rel in staged_rels
                if (data_dir / rel).exists() or (data_dir / rel).is_symlink()
            ]
        else:
            staged_rels = [
                Path(entry.name)
                for entry in sorted(staging_dir.iterdir())
                if entry.name not in EXCLUDED_TOP_LEVEL and not entry.name.startswith(".")
            ]
            if not staged_rels:
                raise BackupError(
                    f"Backup archive {backup_id!r} contains no restorable top-level entries."
                )
            existing_rels = [
                Path(entry.name)
                for entry in sorted(data_dir.iterdir())
                if entry.name not in EXCLUDED_TOP_LEVEL and not entry.name.startswith(".")
            ]

        moved_to_rollback: list[Path] = []
        moved_in: list[Path] = []
        try:
            for rel in existing_rels:
                dest = data_dir / rel
                if dest.exists() or dest.is_symlink():
                    rb_target = rollback_dir / rel
                    rb_target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(dest, rb_target)
                    moved_to_rollback.append(rel)

            for rel in staged_rels:
                target = data_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staging_dir / rel, target)
                moved_in.append(rel)
        except BaseException as exc:
            # Roll back any partially swapped entries and attempt to restore EVERY original entry
            rollback_errors: list[str] = []
            for rel in reversed(moved_in):
                cur = data_dir / rel
                if cur.exists() or cur.is_symlink():
                    try:
                        stage_target = staging_dir / rel
                        stage_target.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(cur, stage_target)
                    except OSError as rm_exc:
                        try:
                            if cur.is_dir() and not cur.is_symlink():
                                shutil.rmtree(cur)
                            else:
                                cur.unlink(missing_ok=True)
                        except OSError as rm2_exc:
                            rollback_errors.append(f"cleanup {rel}: {rm_exc} / {rm2_exc}")
            for rel in reversed(moved_to_rollback):
                orig = rollback_dir / rel
                if orig.exists() or orig.is_symlink():
                    try:
                        restore_target = data_dir / rel
                        restore_target.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(orig, restore_target)
                    except OSError as rb_exc:
                        rollback_errors.append(f"restore {rel}: {rb_exc}")

            if rollback_errors:
                preserve_rollback = True
                raise BackupError(
                    f"Failed atomically swapping restored backup {backup_id!r} ({exc}); "
                    f"rollback encountered errors ({'; '.join(rollback_errors)}). "
                    f"Original data preserved at {rollback_dir}."
                ) from exc
            if isinstance(exc, OSError):
                raise BackupError(f"Failed atomically swapping restored backup {backup_id!r}: {exc}") from exc
            raise
    finally:
        if not preserve_rollback:
            shutil.rmtree(rollback_dir, ignore_errors=True)


def verify_backup(
    backup_id: str,
    cfg: AppConfig | None = None,
    paths: FoundryPaths | None = None,
    secrets: dict[str, str] | None = None,
    *,
    backend: Literal["tar", "restic"] | None = None,
) -> dict[str, Any]:
    """Verify archive/sidecar existence, SHA-256 integrity, tar safety, and Foundry contents."""
    p = paths or get_paths()
    chosen_backend = backend or (cfg.backup.backend if cfg is not None else "tar")
    if chosen_backend == "restic":
        from foundryctl.restic_backend import restic_check

        return restic_check(cfg or AppConfig(), p, secrets, snapshot_id=backup_id)

    errors: list[str] = []
    worlds_set: set[str] = set()
    has_config = False
    members_count = 0
    size_bytes = 0
    sha256_ok = False
    actual_sha256: str | None = None

    try:
        clean_id, archive_path, meta = _resolve_backup(backup_id, p)
    except BackupError as exc:
        return {
            "ok": False,
            "backup_id": backup_id,
            "backend": "tar",
            "scope": "full",
            "archive": None,
            "size_bytes": 0,
            "sha256": None,
            "sha256_ok": False,
            "members_count": 0,
            "has_config": False,
            "worlds_found": [],
            "errors": [str(exc)],
        }

    scope: Literal["full", "world-only"] = meta.scope if meta is not None else "full"

    if meta is None:
        errors.append(f"Backup {clean_id!r} is missing its .json SHA-256 verification sidecar.")
    elif not meta.sha256:
        errors.append(f"Backup {clean_id!r} metadata sidecar is missing a sha256 digest.")

    try:
        size_bytes = archive_path.stat().st_size
        actual_sha256 = _sha256_file(archive_path)
    except OSError as exc:
        errors.append(f"Failed reading archive {archive_path.name}: {exc}")

    if meta is not None and meta.sha256 and actual_sha256 is not None:
        if actual_sha256 == meta.sha256:
            sha256_ok = True
        else:
            errors.append(
                f"SHA-256 mismatch for backup {clean_id!r}: expected {meta.sha256}, got {actual_sha256}"
            )

    members: list[tarfile.TarInfo] = []
    try:
        read_mode = _tar_read_mode(archive_path)
        with tarfile.open(archive_path, mode=read_mode) as tar:
            members = validate_tar_members(tar, p.data_dir)
    except (tarfile.TarError, BackupError, OSError) as exc:
        errors.append(f"Invalid or corrupted backup archive {archive_path.name}: {exc}")

    members_count = len(members)
    if not any("Invalid or corrupted backup archive" in e for e in errors):
        if members_count == 0:
            errors.append(f"Backup archive {clean_id!r} is empty (0 members).")
        else:
            has_restorable = False
            for member in members:
                parts = PurePosixPath(member.name).parts
                if not parts:
                    continue
                if parts[0] not in EXCLUDED_TOP_LEVEL and not parts[0].startswith("."):
                    has_restorable = True
                if parts[0] == "Config":
                    has_config = True
                if (
                    len(parts) == 4
                    and parts[0] == "Data"
                    and parts[1] == "worlds"
                    and parts[3] == "world.json"
                    and member.isfile()
                ):
                    worlds_set.add(parts[2])
            if not has_restorable:
                errors.append(f"Backup archive {clean_id!r} contains no restorable entries.")

    return {
        "ok": len(errors) == 0,
        "backup_id": meta.id if meta else clean_id,
        "backend": "tar",
        "scope": scope,
        "archive": str(archive_path),
        "size_bytes": size_bytes,
        "sha256": actual_sha256,
        "sha256_ok": sha256_ok,
        "members_count": members_count,
        "has_config": has_config,
        "worlds_found": sorted(worlds_set),
        "errors": errors,
    }


def _infer_scope_from_members(members: list[tarfile.TarInfo]) -> Literal["full", "world-only"]:
    """Infer backup scope from validated tar members when metadata sidecar is absent (--allow-unverified)."""
    top_levels: set[str] = set()
    data_children: set[str] = set()
    for member in members:
        parts = PurePosixPath(member.name).parts
        if not parts:
            continue
        top = parts[0]
        if top in EXCLUDED_TOP_LEVEL or top.startswith("."):
            continue
        top_levels.add(top)
        if top == "Data" and len(parts) >= 2:
            data_children.add(parts[1])
    if not top_levels or not top_levels.issubset({"Config", "Data"}):
        return "full"
    if "Data" in top_levels:
        return "world-only" if data_children == {"worlds"} else "full"
    return "world-only"


def restore_backup(
    backup_id: str,
    cfg: AppConfig | None = None,
    paths: FoundryPaths | None = None,
    *,
    no_pre_backup: bool = False,
    allow_unverified: bool = False,
) -> dict[str, Any]:
    """Verify SHA-256 and archive safety, create optional pre-restore backup, and atomically swap restored data."""
    p = paths or get_paths()
    p.ensure_dirs()

    with stack_lock(p):
        clean_id, archive_path, meta = _resolve_backup(backup_id, p)

        has_expected_sha256 = bool(meta is not None and meta.sha256)
        if not has_expected_sha256 and not allow_unverified:
            raise BackupError(
                f"Backup {clean_id!r} is missing its .json SHA-256 verification sidecar. "
                "Pass --allow-unverified to restore without integrity verification."
            )

        # Verify SHA-256 integrity
        actual_sha256 = _sha256_file(archive_path)
        if has_expected_sha256 and meta is not None and actual_sha256 != meta.sha256:
            raise BackupError(
                f"SHA-256 mismatch for backup {clean_id!r}: expected {meta.sha256}, got {actual_sha256}"
            )
        verified = bool(has_expected_sha256 and meta is not None and actual_sha256 == meta.sha256)

        read_mode = _tar_read_mode(archive_path)

        # Validate every archive member (including tar-bomb byte/count caps) BEFORE modifying data_dir
        try:
            with tarfile.open(archive_path, mode=read_mode) as tar:
                members = validate_tar_members(tar, p.data_dir)
        except tarfile.TarError as exc:
            raise BackupError(f"Invalid backup archive {archive_path.name}: {exc}") from exc

        scope: Literal["full", "world-only"] = (
            meta.scope if meta is not None else _infer_scope_from_members(members)
        )

        # Create pre-restore safety backup if data_dir has existing data in scope
        pre_backup_id: str | None = None
        if scope == "world-only":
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
                world_only=(scope == "world-only"),
                _lock_held=True,
            )
            pre_backup_id = pre_meta.id

        # Extract into a sibling staging dir inside data_dir.parent (same filesystem for atomic os.replace)
        staging_dir = Path(tempfile.mkdtemp(prefix=".restore-stage-", dir=str(p.data_dir.parent)))
        try:
            try:
                with tarfile.open(archive_path, mode=read_mode) as tar:
                    validated = validate_tar_members(tar, staging_dir)
                    for member in validated:
                        tar.extract(member, path=staging_dir, filter="data")
            except (tarfile.TarError, OSError) as exc:
                raise BackupError(f"Failed extracting backup {clean_id!r}: {exc}") from exc

            atomic_swap_restored_data(staging_dir, p.data_dir, scope=scope, backup_id=clean_id)
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

        return {
            "restored_id": meta.id if meta else clean_id,
            "archive": str(archive_path),
            "sha256": actual_sha256,
            "verified": verified,
            "scope": scope,
            "backend": "tar",
            "entries_extracted": len(members),
            "pre_restore_backup_id": pre_backup_id,
        }
