"""FoundryVTT Data/ media asset bandwidth audit and Cloudflare R2 offload sync."""

from __future__ import annotations

import math
import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

from foundryctl.errors import ConfigError, FoundryError, SecretError
from foundryctl.models import AppConfig, _validate_rclone_bwlimit_str
from foundryctl.paths import FoundryPaths, get_paths, utc_now_iso
from foundryctl.rclone_sync import rclone_lock
from foundryctl.secrets import load_secrets, redact

IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".tiff", ".gif", ".webp"})
AUDIO_EXTENSIONS = frozenset({".wav", ".mp3", ".flac", ".ogg", ".m4a"})
VIDEO_EXTENSIONS = frozenset({".mp4", ".webm", ".mov"})

R2_CORS_POLICY: list[dict[str, Any]] = [
    {
        "AllowedOrigins": ["*"],
        "AllowedMethods": ["GET", "PUT", "POST", "HEAD", "DELETE"],
        "AllowedHeaders": ["*"],
        "ExposeHeaders": ["ETag"],
        "MaxAgeSeconds": 3000,
    }
]


def _classify_extension(ext: str) -> str | None:
    lower = ext.lower()
    if lower in IMAGE_EXTENSIONS:
        return "images"
    if lower in AUDIO_EXTENSIONS:
        return "audio"
    if lower in VIDEO_EXTENSIONS:
        return "video"
    return None


def _build_optimization_tips() -> list[str]:
    return [
        "Convert oversized PNG/JPG/BMP/TIFF maps to WebP (typically 60-85% smaller): "
        "ffmpeg -i map.png -c:v libwebp -quality 82 map.webp",
        "Convert heavy WAV/FLAC/MP3 audio tracks to Opus/Ogg: "
        "ffmpeg -i track.wav -c:a libopus -b:a 96k track.ogg",
        "Re-encode large MP4/MOV animated scenes to WebM: "
        "ffmpeg -i scene.mp4 -c:v libvpx-vp9 -crf 32 -b:v 0 -an scene.webm",
        "Offload large media packs to FoundryVTT S3 / Cloudflare R2 asset storage (awsConfig) "
        "so players download scenes from a CDN instead of your laptop's upload link.",
    ]


def audit_assets(
    paths: FoundryPaths | None = None,
    min_mb: float = 2.0,
    top: int = 20,
    upload_mbps: float = 10.0,
) -> dict[str, Any]:
    """Walk `paths.data_dir / 'Data'` safely without following symlinks and report oversized media assets."""
    if not math.isfinite(min_mb) or min_mb < 0:
        raise FoundryError("--min-mb must be a finite number >= 0.", code="invalid_argument")
    if top < 1:
        raise FoundryError("--top must be >= 1.", code="invalid_argument")
    if not math.isfinite(upload_mbps) or upload_mbps <= 0:
        raise FoundryError("--upload-mbps must be a finite number > 0.", code="invalid_argument")

    p = paths or get_paths()
    data_root = p.data_dir / "Data"
    threshold_bytes = int(min_mb * 1024 * 1024)
    bits_per_second = upload_mbps * 1_000_000.0

    by_category: dict[str, dict[str, int]] = {
        "images": {"count": 0, "bytes": 0},
        "audio": {"count": 0, "bytes": 0},
        "video": {"count": 0, "bytes": 0},
    }

    try:
        root_st = data_root.lstat()
    except OSError:
        root_st = None

    if root_st is None or stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        return {
            "data_dir": str(data_root),
            "exists": False,
            "min_mb": float(min_mb),
            "top": int(top),
            "upload_mbps": float(upload_mbps),
            "total_files": 0,
            "total_bytes": 0,
            "media_files": 0,
            "media_bytes": 0,
            "skipped_symlinks": 0,
            "by_category": by_category,
            "oversized_count": 0,
            "oversized_bytes": 0,
            "oversized_files": [],
            "tips": _build_optimization_tips(),
        }

    total_files = 0
    total_bytes = 0
    media_files = 0
    media_bytes = 0
    skipped_symlinks = 0
    oversized_all: list[dict[str, Any]] = []

    for root, dirs, files in os.walk(data_root, followlinks=False, onerror=lambda _err: None):
        root_path = Path(root)
        kept_dirs: list[str] = []
        for dirname in dirs:
            dpath = root_path / dirname
            try:
                dst = dpath.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(dst.st_mode):
                skipped_symlinks += 1
                continue
            kept_dirs.append(dirname)
        dirs[:] = kept_dirs

        for fname in files:
            fpath = root_path / fname
            try:
                st = fpath.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                skipped_symlinks += 1
                continue
            if not stat.S_ISREG(st.st_mode):
                continue

            size_bytes = int(st.st_size)
            total_files += 1
            total_bytes += size_bytes

            ext = fpath.suffix.lower()
            category = _classify_extension(ext)
            if category is None:
                continue

            media_files += 1
            media_bytes += size_bytes
            by_category[category]["count"] += 1
            by_category[category]["bytes"] += size_bytes

            if size_bytes >= threshold_bytes:
                rel_path = fpath.relative_to(data_root).as_posix()
                est_seconds = round((size_bytes * 8.0) / bits_per_second, 2)
                oversized_all.append(
                    {
                        "path": rel_path,
                        "category": category,
                        "extension": ext,
                        "size_bytes": size_bytes,
                        "size_mb": round(size_bytes / (1024.0 * 1024.0), 2),
                        "estimated_transfer_seconds": est_seconds,
                    }
                )

    oversized_all.sort(key=lambda item: (-item["size_bytes"], item["path"]))
    oversized_bytes = sum(item["size_bytes"] for item in oversized_all)

    return {
        "data_dir": str(data_root),
        "exists": True,
        "min_mb": float(min_mb),
        "top": int(top),
        "upload_mbps": float(upload_mbps),
        "total_files": total_files,
        "total_bytes": total_bytes,
        "media_files": media_files,
        "media_bytes": media_bytes,
        "skipped_symlinks": skipped_symlinks,
        "by_category": by_category,
        "oversized_count": len(oversized_all),
        "oversized_bytes": oversized_bytes,
        "oversized_files": oversized_all[:top],
        "tips": _build_optimization_tips(),
    }


def _validate_asset_subdir(subdir: str, data_dir: Path) -> tuple[str, Path]:
    """Validate that *subdir* is a safe, non-symlink, non-empty relative directory under Data/."""
    if not isinstance(subdir, str):
        raise FoundryError("--subdir must be a string.", code="invalid_argument")
    if any(ord(c) < 32 or ord(c) == 127 for c in subdir):
        raise FoundryError("--subdir must not contain newlines or control characters.", code="invalid_argument")
    cleaned = subdir.strip()
    if not cleaned or cleaned.startswith("/") or cleaned.startswith("-") or "\\" in cleaned:
        raise FoundryError(
            f"Invalid asset subdirectory {subdir!r}: must be a relative path under Data/ (e.g. 'ddb-images').",
            code="invalid_argument",
        )
    raw_parts = [part for part in cleaned.split("/") if part != ""]
    if not raw_parts or any(part in {".", ".."} for part in raw_parts):
        raise FoundryError(
            f"Invalid asset subdirectory {subdir!r}: path traversal ('..' or '.') is not permitted.",
            code="invalid_argument",
        )
    normalized = "/".join(raw_parts)

    data_root = data_dir / "Data"
    try:
        root_st = data_root.lstat()
    except OSError as exc:
        raise FoundryError(f"Foundry Data directory does not exist: {data_root}", code="asset_sync_error") from exc
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        raise FoundryError(
            f"Foundry Data directory is missing or is a symlink: {data_root}",
            code="asset_sync_error",
        )

    current = data_root
    for part in raw_parts:
        current = current / part
        try:
            st = current.lstat()
        except OSError as exc:
            raise FoundryError(
                f"Asset subdirectory does not exist: {current}",
                code="asset_sync_error",
            ) from exc
        if stat.S_ISLNK(st.st_mode):
            raise FoundryError(
                f"Refusing to sync symlinked asset path: {current}",
                code="asset_sync_error",
            )
        if not stat.S_ISDIR(st.st_mode):
            raise FoundryError(
                f"Asset path is not a directory: {current}",
                code="asset_sync_error",
            )

    resolved_root = data_root.resolve()
    resolved_target = current.resolve()
    try:
        resolved_target.relative_to(resolved_root)
    except ValueError as exc:
        raise FoundryError(f"Asset subdirectory escapes Data/: {subdir!r}", code="invalid_argument") from exc

    has_regular_file = False
    for walk_root, dirs, files in os.walk(current, followlinks=False):
        walk_path = Path(walk_root)
        dirs[:] = [d for d in dirs if not (walk_path / d).is_symlink()]
        for fname in files:
            fpath = walk_path / fname
            try:
                fst = fpath.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(fst.st_mode):
                continue
            if stat.S_ISREG(fst.st_mode):
                has_regular_file = True
                break
        if has_regular_file:
            break

    if not has_regular_file:
        raise FoundryError(
            f"Asset subdirectory {current} is empty (no regular files to upload).",
            code="asset_sync_error",
        )

    return normalized, current


def sync_assets_to_r2(
    cfg: AppConfig,
    paths: FoundryPaths | None = None,
    secrets: dict[str, str] | None = None,
    *,
    subdir: str = "ddb-images",
    dry_run: bool = False,
    bwlimit: str | None = None,
    timeout: int = 900,
) -> dict[str, Any]:
    """Copy a local FoundryVTT Data/<subdir> tree to Cloudflare R2 using on-the-fly rclone env config."""
    p = paths or get_paths()
    p.ensure_dirs()

    normalized_subdir, source_dir = _validate_asset_subdir(subdir, p.data_dir)

    account_id = cfg.assets.r2_account_id
    bucket = cfg.assets.r2_bucket
    if not account_id or not bucket:
        raise ConfigError(
            "Cloudflare R2 is not configured (`assets.r2_account_id` and `assets.r2_bucket` required). "
            "Run `foundryctl assets setup-r2` first."
        )

    active_secrets = secrets if secrets is not None else load_secrets(p)
    access_key_id = active_secrets.get("R2_ACCESS_KEY_ID", "")
    secret_access_key = active_secrets.get("R2_SECRET_ACCESS_KEY", "")
    if not access_key_id or not secret_access_key:
        raise SecretError(
            "Cloudflare R2 credentials (`R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY`) are not configured. "
            "Run `foundryctl assets setup-r2` first."
        )

    rclone_bin = shutil.which("rclone")
    if not rclone_bin:
        raise FoundryError(
            "`rclone` is not installed or not in PATH. Install rclone (`sudo pacman -S rclone`).",
            code="asset_sync_error",
        )

    raw_bwlimit = bwlimit if bwlimit is not None else cfg.backup.rclone_bwlimit
    clean_bwlimit: str | None = None
    if raw_bwlimit is not None:
        try:
            clean_bwlimit = _validate_rclone_bwlimit_str(raw_bwlimit)
        except ValueError as exc:
            raise FoundryError(str(exc), code="invalid_argument") from exc

    endpoint = f"https://{account_id}.r2.cloudflarestorage.com"
    r2_prefix = cfg.assets.r2_prefix.strip("/")
    remote_rel = f"{r2_prefix}/{normalized_subdir}" if r2_prefix else normalized_subdir
    remote_dest = f"foundryr2:{bucket}/{remote_rel}"

    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("RCLONE_CONFIG_FOUNDRYR2_")}
    env["RCLONE_CONFIG"] = os.devnull
    env["RCLONE_CONFIG_FOUNDRYR2_TYPE"] = "s3"
    env["RCLONE_CONFIG_FOUNDRYR2_PROVIDER"] = "Cloudflare"
    env["RCLONE_CONFIG_FOUNDRYR2_ACCESS_KEY_ID"] = access_key_id
    env["RCLONE_CONFIG_FOUNDRYR2_SECRET_ACCESS_KEY"] = secret_access_key
    env["RCLONE_CONFIG_FOUNDRYR2_ENDPOINT"] = endpoint
    env["RCLONE_CONFIG_FOUNDRYR2_ACL"] = "private"
    env["RCLONE_CONFIG_FOUNDRYR2_NO_CHECK_BUCKET"] = "true"

    prefix: list[str] = []
    if cfg.backup.low_priority:
        ionice_bin = shutil.which("ionice")
        if ionice_bin:
            prefix.extend([ionice_bin, "-c", "3", "-t"])
        nice_bin = shutil.which("nice")
        if nice_bin:
            prefix.extend([nice_bin, "-n", "15"])

    cmd: list[str] = [*prefix, rclone_bin, "copy", "--fast-list", "--stats-one-line"]
    if cfg.backup.low_priority:
        cmd.extend(["--transfers", "2"])
    if clean_bwlimit:
        cmd.extend(["--bwlimit", clean_bwlimit])
    if dry_run:
        cmd.append("--dry-run")
    cmd.extend(["--", str(source_dir), remote_dest])

    with rclone_lock(p, blocking=False):
        try:
            proc = subprocess.run(
                cmd,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise FoundryError(
                redact(f"rclone copy to Cloudflare R2 timed out after {timeout}s.", active_secrets),
                code="asset_sync_error",
            ) from exc
        except OSError as exc:
            raise FoundryError(
                redact(f"Failed executing rclone copy to Cloudflare R2: {exc}", active_secrets),
                code="asset_sync_error",
            ) from exc

    raw_output = (proc.stderr or "").strip() or (proc.stdout or "").strip()
    redacted_output = redact(raw_output, active_secrets)

    if proc.returncode != 0:
        detail = (
            f"rclone copy to Cloudflare R2 failed (exit {proc.returncode}): {redacted_output}"
            if redacted_output
            else f"rclone copy to Cloudflare R2 failed (exit {proc.returncode})."
        )
        raise FoundryError(detail, code="asset_sync_error")

    return {
        "ok": True,
        "subdir": normalized_subdir,
        "source": str(source_dir),
        "destination": remote_dest,
        "bucket": bucket,
        "endpoint": endpoint,
        "dry_run": dry_run,
        "bwlimit": clean_bwlimit,
        "synced_at": utc_now_iso(),
        "output": redacted_output,
    }
