"""FoundryVTT Data/ media asset bandwidth audit (strictly no-symlink walk)."""

from __future__ import annotations

import math
import os
import stat
from pathlib import Path
from typing import Any

from foundryctl.errors import FoundryError
from foundryctl.paths import FoundryPaths, get_paths

IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".tiff", ".gif", ".webp"})
AUDIO_EXTENSIONS = frozenset({".wav", ".mp3", ".flac", ".ogg", ".m4a"})
VIDEO_EXTENSIONS = frozenset({".mp4", ".webm", ".mov"})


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
