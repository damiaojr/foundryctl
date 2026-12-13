"""Timestamped tar.gz backup creation, retention pruning, and validated restore."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from foundryctl.errors import BackupError
from foundryctl.models import AppConfig, BackupMeta, BackupsSummary
from foundryctl.paths import FoundryPaths, atomic_write_json, get_paths, utc_now_iso

EXCLUDED_TOP_LEVEL = frozenset({"container_cache", "Logs"})
SAFE_LABEL_RE = re.compile(r"[^a-zA-Z0-9_-]+")
SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
SAFE_ARCHIVE_FILENAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*\.tar\.gz$")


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
    return cleaned[:40] or None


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


def _generate_backup_id(backups_dir: Path, label: str | None) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    slug = _sanitize_label(label)
    base_id = f"{stamp}-{slug}" if slug else stamp
    candidate = base_id
    counter = 1
    while (backups_dir / f"{candidate}.tar.gz").exists() or (backups_dir / f"{candidate}.json").exists():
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
            meta = BackupMeta.model_validate(raw)
            archive_path = _validate_meta_filename(meta.filename, p.backups_dir)
        except Exception:
            continue
        if archive_path.is_file():
            metas.append(meta)
    metas.sort(key=lambda m: (m.created_at, m.id), reverse=True)
    return metas


def get_backups_summary(paths: FoundryPaths | None = None) -> BackupsSummary:
    """Return compact backup summary for canonical status payload."""
    backups = list_backups(paths)
    if not backups:
        return BackupsSummary(count=0, last_backup_at=None, last_backup_id=None)
    latest = backups[0]
    return BackupsSummary(
        count=len(backups),
        last_backup_at=latest.created_at,
        last_backup_id=latest.id,
    )


def prune_backups(retain: int, paths: FoundryPaths | None = None) -> list[str]:
    """Delete backups beyond *retain* newest entries. Returns removed backup IDs."""
    p = paths or get_paths()
    if retain < 1:
        return []
    backups = list_backups(p)
    to_remove = backups[retain:]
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
) -> tuple[BackupMeta, list[str]]:
    """Create a timestamped tar.gz backup of FoundryVTT data and optionally prune old backups."""
    p = paths or get_paths()
    p.ensure_dirs()
    backup_id = _generate_backup_id(p.backups_dir, label)
    filename = f"{backup_id}.tar.gz"
    archive_path = p.backups_dir / filename
    meta_path = p.backups_dir / f"{backup_id}.json"

    fd, tmp_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=str(p.backups_dir))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with tarfile.open(tmp_path, mode="w:gz") as tar:
            if p.data_dir.exists():
                for entry in sorted(p.data_dir.iterdir()):
                    if entry.name in EXCLUDED_TOP_LEVEL or entry.name.startswith("."):
                        continue
                    tar.add(entry, arcname=entry.name, recursive=True)
        os.replace(tmp_path, archive_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    size_bytes = archive_path.stat().st_size
    sha256 = _sha256_file(archive_path)
    version = foundry_version or _detect_foundry_version(p.data_dir)
    meta = BackupMeta(
        id=backup_id,
        created_at=utc_now_iso(),
        label=_sanitize_label(label),
        filename=filename,
        size_bytes=size_bytes,
        sha256=sha256,
        foundry_version=version,
    )
    atomic_write_json(meta_path, meta.model_dump(), mode=0o644)

    pruned: list[str] = []
    if prune and cfg is not None:
        pruned = prune_backups(cfg.backup.retain, p)
    return meta, pruned


def validate_tar_members(tar: tarfile.TarFile, target_dir: Path) -> list[tarfile.TarInfo]:
    """Strictly validate every tar member against traversal, symlinks/hardlinks, and special files."""
    resolved_root = target_dir.resolve()
    members = tar.getmembers()
    for member in members:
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

    return members


def _resolve_backup(backup_id: str, paths: FoundryPaths) -> tuple[str, Path, BackupMeta | None]:
    clean_id = backup_id.strip()
    if not clean_id or "/" in clean_id or "\\" in clean_id or ".." in clean_id or not SAFE_ID_RE.match(clean_id):
        raise BackupError(f"Invalid backup identifier: {backup_id!r}")

    if clean_id.endswith(".tar.gz"):
        clean_id = clean_id[: -len(".tar.gz")]
    if not clean_id or not SAFE_ID_RE.match(clean_id):
        raise BackupError(f"Invalid backup identifier: {backup_id!r}")

    meta_path = (paths.backups_dir / f"{clean_id}.json").resolve()
    try:
        meta_path.relative_to(paths.backups_dir.resolve())
    except ValueError as exc:
        raise BackupError(f"Invalid backup metadata path for {backup_id!r}") from exc

    archive_path = _validate_meta_filename(f"{clean_id}.tar.gz", paths.backups_dir)
    meta: BackupMeta | None = None

    if meta_path.exists():
        try:
            meta = BackupMeta.model_validate(json.loads(meta_path.read_text(encoding="utf-8")))
        except Exception as exc:
            raise BackupError(f"Corrupt backup metadata for {clean_id}: {exc}") from exc
        archive_path = _validate_meta_filename(meta.filename, paths.backups_dir)

    if not archive_path.is_file():
        raise BackupError(f"Backup {clean_id!r} not found in {paths.backups_dir}")
    return clean_id, archive_path, meta


def restore_backup(
    backup_id: str,
    cfg: AppConfig | None = None,
    paths: FoundryPaths | None = None,
    *,
    no_pre_backup: bool = False,
    allow_unverified: bool = False,
) -> dict[str, Any]:
    """Verify SHA-256 and archive safety, create optional pre-restore backup, and extract to data_dir."""
    p = paths or get_paths()
    p.ensure_dirs()
    clean_id, archive_path, meta = _resolve_backup(backup_id, p)

    if meta is None or not meta.sha256:
        if not allow_unverified:
            raise BackupError(
                f"Backup {clean_id!r} is missing its .json SHA-256 verification sidecar. "
                "Pass --allow-unverified to restore without integrity verification."
            )

    # Verify SHA-256 integrity
    actual_sha256 = _sha256_file(archive_path)
    if meta is not None and actual_sha256 != meta.sha256:
        raise BackupError(
            f"SHA-256 mismatch for backup {clean_id!r}: expected {meta.sha256}, got {actual_sha256}"
        )

    # Validate every archive member BEFORE modifying data_dir
    try:
        with tarfile.open(archive_path, mode="r:gz") as tar:
            members = validate_tar_members(tar, p.data_dir)
    except tarfile.TarError as exc:
        raise BackupError(f"Invalid tar.gz archive {archive_path.name}: {exc}") from exc

    # Create pre-restore safety backup if data_dir is non-empty
    pre_backup_id: str | None = None
    has_existing_data = any(
        entry.name not in EXCLUDED_TOP_LEVEL and not entry.name.startswith(".")
        for entry in p.data_dir.iterdir()
    )
    if not no_pre_backup and has_existing_data:
        pre_meta, _ = create_backup(cfg=None, paths=p, label="pre-restore", prune=False)
        pre_backup_id = pre_meta.id

    # Extract validated archive safely using Python 3.12+ data filter (strips setuid/setgid & special files)
    try:
        with tarfile.open(archive_path, mode="r:gz") as tar:
            validated = validate_tar_members(tar, p.data_dir)
            for member in validated:
                tar.extract(member, path=p.data_dir, filter="data")
    except (tarfile.TarError, OSError) as exc:
        raise BackupError(f"Failed extracting backup {clean_id!r}: {exc}") from exc

    return {
        "restored_id": meta.id if meta else clean_id,
        "archive": str(archive_path),
        "sha256": actual_sha256,
        "verified": meta is not None,
        "entries_extracted": len(members),
        "pre_restore_backup_id": pre_backup_id,
    }
