"""Inspect and manage FoundryVTT worlds, modules, systems, and Config/options.json."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import stat
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from foundryctl.errors import DataError
from foundryctl.models import ModuleInfo, SystemInfo, WorldInfo
from foundryctl.paths import FoundryPaths, atomic_write_json, atomic_write_text, get_paths

SAFE_PKG_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")
MAX_MANIFEST_BYTES = 1 * 1024 * 1024  # 1 MiB
MAX_ZIP_BYTES = 256 * 1024 * 1024  # 256 MiB
MAX_UNCOMPRESSED_BYTES = 512 * 1024 * 1024  # 512 MiB
ZIP_CHUNK_BYTES = 65536
HTTP_TIMEOUT_SECONDS = 30


def _validate_package_id(pkg_id: str, kind: str) -> str:
    cleaned = pkg_id.strip()
    if not cleaned or not SAFE_PKG_ID_RE.match(cleaned) or ".." in cleaned:
        raise DataError(f"Invalid {kind} ID: {pkg_id!r}")
    return cleaned


def _validate_safe_hostname(hostname: str, label: str = "URL") -> None:
    host = hostname.strip().rstrip(".").lower()
    if not host:
        raise DataError(f"{label} is missing a hostname.")
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local") or host.endswith(".internal"):
        raise DataError(f"{label} points to a disallowed local/private hostname: {hostname!r}")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return
    if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        raise DataError(f"{label} points to a disallowed non-public IP address: {hostname!r}")


def _validate_https_url(url: str, label: str = "URL") -> str:
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme.lower() != "https" or not parsed.netloc or not parsed.hostname:
        raise DataError(f"{label} must be a valid https:// URL, got {url!r}")
    _validate_safe_hostname(parsed.hostname, label=label)
    return url.strip()


class _SafeHTTPSRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every HTTP redirect target stays on https:// and avoids loopback/private/link-local hosts."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        _validate_https_url(resolved, label="Redirect URL")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _options_path(paths: FoundryPaths) -> Path:
    return paths.data_dir / "Config" / "options.json"


def read_options(paths: FoundryPaths | None = None) -> dict[str, Any]:
    p = paths or get_paths()
    opt_file = _options_path(p)
    if not opt_file.exists():
        return {}
    try:
        data = json.loads(opt_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as exc:
        raise DataError(f"Failed to read {opt_file}: {exc}") from exc


def list_worlds(paths: FoundryPaths | None = None) -> list[WorldInfo]:
    """List installed FoundryVTT worlds from Data/worlds/*/world.json."""
    p = paths or get_paths()
    worlds_root = p.data_dir / "Data" / "worlds"
    if not worlds_root.exists():
        return []
    default_world = read_options(p).get("world")
    results: list[WorldInfo] = []
    for entry in sorted(worlds_root.iterdir()):
        if not entry.is_dir():
            continue
        manifest_path = entry / "world.json"
        if not manifest_path.exists():
            continue
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(raw, dict):
            continue
        world_id = str(raw.get("id") or raw.get("name") or entry.name)
        compat = raw.get("compatibility") if isinstance(raw.get("compatibility"), dict) else {}
        core_ver = compat.get("verified") or compat.get("minimum") or raw.get("coreVersion")
        results.append(
            WorldInfo(
                id=world_id,
                title=str(raw.get("title") or world_id),
                system=str(raw["system"]) if raw.get("system") else None,
                version=str(raw["version"]) if raw.get("version") else None,
                core_version=str(core_ver) if core_ver else None,
                is_default=(world_id == default_world or entry.name == default_world),
                path=str(entry),
            )
        )
    return results


def set_default_world(world_id: str, paths: FoundryPaths | None = None) -> dict[str, Any]:
    """Set Config/options.json `world` key atomically after verifying world exists."""
    p = paths or get_paths()
    clean_id = _validate_package_id(world_id, "world")
    worlds = list_worlds(p)
    matched = next((w for w in worlds if w.id == clean_id or Path(w.path).name == clean_id), None)
    if matched is None:
        available = ", ".join(w.id for w in worlds) or "(none)"
        raise DataError(f"World {clean_id!r} not found. Installed worlds: {available}")

    options = read_options(p)
    options["world"] = matched.id
    opt_file = _options_path(p)
    atomic_write_json(opt_file, options, mode=0o644)
    return {"world": matched.id, "title": matched.title, "options_file": str(opt_file)}


def _read_world_module_states(world_dir: Path) -> dict[str, bool]:
    """Best-effort read of enabled modules for a world (NeDB JSON lines or override file)."""
    nedb_file = world_dir / "data" / "settings.db"
    if nedb_file.is_file():
        try:
            for line in nedb_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if isinstance(obj, dict) and obj.get("key") == "core.moduleConfiguration":
                    val = obj.get("value")
                    if isinstance(val, str):
                        parsed = json.loads(val)
                        if isinstance(parsed, dict):
                            return {str(k): bool(v) for k, v in parsed.items()}
                    elif isinstance(val, dict):
                        return {str(k): bool(v) for k, v in val.items()}
        except (OSError, json.JSONDecodeError):
            pass

    override_file = world_dir / "foundryctl-modules.json"
    if override_file.is_file():
        try:
            data = json.loads(override_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): bool(v) for k, v in data.items()}
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def list_modules(world_id: str | None = None, paths: FoundryPaths | None = None) -> list[ModuleInfo]:
    """List installed FoundryVTT modules from Data/modules/*/module.json."""
    p = paths or get_paths()
    validated_world: str | None = _validate_package_id(world_id, "world") if world_id is not None else None
    modules_root = p.data_dir / "Data" / "modules"
    if not modules_root.exists():
        return []

    target_world = validated_world or read_options(p).get("world")
    enabled_map: dict[str, bool] = {}
    if validated_world is not None:
        world_dir = p.data_dir / "Data" / "worlds" / validated_world
        if world_dir.is_dir():
            enabled_map = _read_world_module_states(world_dir)
    elif isinstance(target_world, str) and target_world:
        try:
            clean_world = _validate_package_id(target_world, "world")
        except DataError:
            clean_world = ""
        if clean_world:
            world_dir = p.data_dir / "Data" / "worlds" / clean_world
            if world_dir.is_dir():
                enabled_map = _read_world_module_states(world_dir)

    results: list[ModuleInfo] = []
    for entry in sorted(modules_root.iterdir()):
        if not entry.is_dir():
            continue
        manifest_path = entry / "module.json"
        if not manifest_path.exists():
            continue
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(raw, dict):
            continue
        mod_id = str(raw.get("id") or raw.get("name") or entry.name)
        results.append(
            ModuleInfo(
                id=mod_id,
                title=str(raw.get("title") or mod_id),
                version=str(raw["version"]) if raw.get("version") else None,
                manifest=str(raw["manifest"]) if raw.get("manifest") else None,
                enabled=enabled_map.get(mod_id),
                path=str(entry),
            )
        )
    return results


def set_module_enabled(
    module_id: str,
    enabled: bool,
    *,
    world_id: str | None = None,
    paths: FoundryPaths | None = None,
) -> dict[str, Any]:
    """Enable or disable a module for a world without corrupting Foundry v11+ LevelDB."""
    p = paths or get_paths()
    clean_mod = _validate_package_id(module_id, "module")
    installed = {m.id: m for m in list_modules(paths=p)}
    if clean_mod not in installed:
        raise DataError(f"Module {clean_mod!r} is not installed under {p.data_dir / 'Data' / 'modules'}.")

    target_world = world_id or read_options(p).get("world")
    if not target_world or not isinstance(target_world, str):
        raise DataError("No world specified and no default world is set in Config/options.json. Pass --world <id>.")

    clean_world = _validate_package_id(target_world, "world")
    world_dir = p.data_dir / "Data" / "worlds" / clean_world
    if not (world_dir / "world.json").exists():
        raise DataError(f"World {clean_world!r} not found.")

    # Foundry v11+ uses LevelDB in Data/worlds/<world>/data/settings/
    leveldb_dir = world_dir / "data" / "settings"
    if leveldb_dir.is_dir() and any(leveldb_dir.iterdir()):
        return {
            "module_id": clean_mod,
            "world_id": clean_world,
            "enabled": enabled,
            "applied": False,
            "storage": "leveldb",
            "requires_foundry_ui": True,
            "message": (
                f"World {clean_world!r} uses Foundry v11+ LevelDB storage ({leveldb_dir}). "
                "To avoid database corruption, toggle this module inside FoundryVTT's "
                "Game Settings -> Manage Modules UI."
            ),
        }

    # Foundry v10 NeDB JSON-lines file
    nedb_file = world_dir / "data" / "settings.db"
    if nedb_file.is_file():
        lines = nedb_file.read_text(encoding="utf-8").splitlines()
        updated_lines: list[str] = []
        found = False
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            obj = json.loads(stripped)
            if isinstance(obj, dict) and obj.get("key") == "core.moduleConfiguration":
                found = True
                raw_val = obj.get("value")
                cfg_map = json.loads(raw_val) if isinstance(raw_val, str) else (raw_val if isinstance(raw_val, dict) else {})
                cfg_map[clean_mod] = enabled
                obj["value"] = json.dumps(cfg_map)
            updated_lines.append(json.dumps(obj))
        if not found:
            updated_lines.append(
                json.dumps({"key": "core.moduleConfiguration", "value": json.dumps({clean_mod: enabled})})
            )
        atomic_write_text(nedb_file, "\n".join(updated_lines) + "\n", mode=0o644)
        return {
            "module_id": clean_mod,
            "world_id": clean_world,
            "enabled": enabled,
            "applied": True,
            "storage": "nedb",
            "requires_foundry_ui": False,
            "message": f"Updated {nedb_file} for module {clean_mod!r}.",
        }

    # Uninitialized / clean world override JSON
    override_file = world_dir / "foundryctl-modules.json"
    state = _read_world_module_states(world_dir)
    state[clean_mod] = enabled
    atomic_write_json(override_file, state, mode=0o644)
    return {
        "module_id": clean_mod,
        "world_id": clean_world,
        "enabled": enabled,
        "applied": True,
        "storage": "override_file",
        "requires_foundry_ui": False,
        "message": f"Recorded module state in {override_file}.",
    }


def list_systems(paths: FoundryPaths | None = None) -> list[SystemInfo]:
    """List installed FoundryVTT game systems from Data/systems/*/system.json."""
    p = paths or get_paths()
    systems_root = p.data_dir / "Data" / "systems"
    if not systems_root.exists():
        return []
    results: list[SystemInfo] = []
    for entry in sorted(systems_root.iterdir()):
        if not entry.is_dir():
            continue
        manifest_path = entry / "system.json"
        if not manifest_path.exists():
            continue
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(raw, dict):
            continue
        sys_id = str(raw.get("id") or raw.get("name") or entry.name)
        results.append(
            SystemInfo(
                id=sys_id,
                title=str(raw.get("title") or sys_id),
                version=str(raw["version"]) if raw.get("version") else None,
                manifest=str(raw["manifest"]) if raw.get("manifest") else None,
                path=str(entry),
            )
        )
    return results


def _open_url(req: urllib.request.Request, *, timeout: int = HTTP_TIMEOUT_SECONDS) -> Any:
    opener = urllib.request.build_opener(_SafeHTTPSRedirectHandler())
    return opener.open(req, timeout=timeout)


def _download_bytes(url: str, *, max_bytes: int, label: str) -> bytes:
    validated_url = _validate_https_url(url, label=label)
    req = urllib.request.Request(validated_url, headers={"User-Agent": "foundryctl/0.1"})
    try:
        with _open_url(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            final_url = getattr(resp, "geturl", lambda: validated_url)()
            if isinstance(final_url, str) and final_url:
                _validate_https_url(final_url, label=f"{label} final URL")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise DataError(f"{label} exceeds maximum allowed size of {max_bytes} bytes.")
                chunks.append(chunk)
            return b"".join(chunks)
    except urllib.error.URLError as exc:
        raise DataError(f"Failed downloading {label} from {validated_url}: {exc}") from exc


def validate_and_extract_zip(
    zip_path: Path,
    dest_dir: Path,
    *,
    manifest_filename: str,
    max_uncompressed_bytes: int = MAX_UNCOMPRESSED_BYTES,
) -> int:
    """Safely validate and extract a Foundry package zip with zip-slip, symlink, and streamed zip-bomb checks."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    resolved_dest = dest_dir.resolve()

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if not infos:
            raise DataError("Downloaded package zip archive is empty.")

        declared_uncompressed = 0
        normalized_names: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []

        for info in infos:
            raw_name = info.filename
            if not raw_name or "\x00" in raw_name:
                raise DataError(f"Invalid zip entry name: {raw_name!r}")

            # Reject symlinks encoded in Unix external_attr
            unix_mode = (info.external_attr >> 16) & 0o170000
            if unix_mode == stat.S_IFLNK:
                raise DataError(f"Symlink entry not permitted in package zip: {raw_name!r}")

            posix = PurePosixPath(raw_name.replace("\\", "/"))
            if posix.is_absolute() or raw_name.startswith("/") or raw_name.startswith("\\"):
                raise DataError(f"Unsafe absolute path in package zip: {raw_name!r}")
            if ".." in posix.parts:
                raise DataError(f"Unsafe path traversal (zip-slip) entry in package zip: {raw_name!r}")
            if any(part.endswith(":") for part in posix.parts):
                raise DataError(f"Unsafe drive path in package zip: {raw_name!r}")

            declared_uncompressed += info.file_size
            if declared_uncompressed > max_uncompressed_bytes:
                raise DataError(f"Package zip uncompressed size exceeds {max_uncompressed_bytes} bytes.")

            normalized_names.append((info, posix))

        # Detect single top-level wrapper directory (common in GitHub release zips)
        top_levels = {p.parts[0] for _, p in normalized_names if p.parts}
        strip_prefix = False
        if len(top_levels) == 1:
            prefix = next(iter(top_levels))
            if any(p == PurePosixPath(prefix, manifest_filename) for _, p in normalized_names):
                strip_prefix = True

        extracted_count = 0
        actual_uncompressed = 0
        for info, posix in normalized_names:
            rel_parts = posix.parts[1:] if strip_prefix else posix.parts
            if not rel_parts:
                continue
            target = (resolved_dest / Path(*rel_parts)).resolve()
            try:
                target.relative_to(resolved_dest)
            except ValueError as exc:
                raise DataError(f"Zip entry escapes destination directory: {info.filename!r}") from exc

            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue

            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                while True:
                    chunk = src.read(ZIP_CHUNK_BYTES)
                    if not chunk:
                        break
                    actual_uncompressed += len(chunk)
                    if actual_uncompressed > max_uncompressed_bytes:
                        raise DataError(
                            f"Package zip actual decompressed size exceeds {max_uncompressed_bytes} bytes."
                        )
                    dst.write(chunk)
            extracted_count += 1

    return extracted_count


def install_package(
    manifest_url: str,
    kind: Literal["module", "system"],
    paths: FoundryPaths | None = None,
) -> dict[str, Any]:
    """Download and safely install a FoundryVTT module or system from its HTTPS manifest URL."""
    p = paths or get_paths()
    p.ensure_dirs()
    manifest_filename = "module.json" if kind == "module" else "system.json"
    parent_dir = p.data_dir / "Data" / (f"{kind}s")
    parent_dir.mkdir(parents=True, exist_ok=True)

    manifest_bytes = _download_bytes(manifest_url, max_bytes=MAX_MANIFEST_BYTES, label=f"{kind} manifest")
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DataError(f"Invalid JSON in {kind} manifest: {exc}") from exc
    if not isinstance(manifest, dict):
        raise DataError(f"{kind} manifest must be a JSON object.")

    pkg_id = _validate_package_id(str(manifest.get("id") or manifest.get("name") or ""), kind)
    download_url = manifest.get("download")
    if not isinstance(download_url, str) or not download_url.strip():
        raise DataError(f"{kind} manifest for {pkg_id!r} does not specify a `download` URL.")

    zip_bytes = _download_bytes(download_url, max_bytes=MAX_ZIP_BYTES, label=f"{kind} archive")

    with tempfile.TemporaryDirectory(prefix=f".install-{pkg_id}-", dir=str(parent_dir)) as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        zip_path = tmp_dir / "package.zip"
        zip_path.write_bytes(zip_bytes)
        staging_dir = tmp_dir / "extracted"
        try:
            extracted_count = validate_and_extract_zip(zip_path, staging_dir, manifest_filename=manifest_filename)
        except zipfile.BadZipFile as exc:
            raise DataError(f"Downloaded {kind} archive is not a valid zip file: {exc}") from exc

        if not (staging_dir / manifest_filename).exists():
            # Ensure manifest is present even if zip omitted it
            atomic_write_json(staging_dir / manifest_filename, manifest, mode=0o644)

        final_dir = parent_dir / pkg_id
        backup_old: Path | None = None
        if final_dir.exists():
            backup_old = parent_dir / f".old-{pkg_id}-{os.getpid()}"
            if backup_old.exists():
                shutil.rmtree(backup_old)
            os.replace(final_dir, backup_old)
        try:
            os.replace(staging_dir, final_dir)
        except BaseException:
            if backup_old and backup_old.exists() and not final_dir.exists():
                os.replace(backup_old, final_dir)
            raise
        finally:
            if backup_old and backup_old.exists():
                shutil.rmtree(backup_old, ignore_errors=True)

    return {
        "kind": kind,
        "id": pkg_id,
        "title": str(manifest.get("title") or pkg_id),
        "version": str(manifest.get("version")) if manifest.get("version") else None,
        "path": str(final_dir),
        "files_extracted": extracted_count,
    }


def remove_package(
    pkg_id: str,
    kind: Literal["module", "system"],
    paths: FoundryPaths | None = None,
) -> dict[str, Any]:
    """Remove an installed FoundryVTT module or system directory safely."""
    p = paths or get_paths()
    clean_id = _validate_package_id(pkg_id, kind)
    parent_dir = (p.data_dir / "Data" / f"{kind}s").resolve()
    target = (parent_dir / clean_id).resolve()
    try:
        target.relative_to(parent_dir)
    except ValueError as exc:
        raise DataError(f"Invalid {kind} path for {pkg_id!r}") from exc
    if not target.exists():
        raise DataError(f"{kind.capitalize()} {clean_id!r} is not installed.")
    shutil.rmtree(target)
    return {"kind": kind, "id": clean_id, "removed": True}
