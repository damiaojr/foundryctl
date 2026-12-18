"""Inspect and manage FoundryVTT worlds, modules, systems, and Config/options.json."""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import stat
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from packaging.version import InvalidVersion, Version

from foundryctl.backups import create_backup
from foundryctl.errors import DataError
from foundryctl.models import AppConfig, ModuleInfo, SystemInfo, WorldInfo
from foundryctl.paths import FoundryPaths, atomic_write_json, atomic_write_text, get_paths, stack_lock

SAFE_PKG_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")
SAFE_WORLD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,127}$")
SAFE_CORE_VERSION_RE = re.compile(r"^\d+(?:\.\d+){0,2}$")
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


def _check_public_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    hostname: str,
    label: str,
) -> None:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            _check_public_ip(ip.ipv4_mapped, hostname, label)
        if ip.sixtofour is not None:
            _check_public_ip(ip.sixtofour, hostname, label)
        if ip.teredo is not None:
            server_ip, client_ip = ip.teredo
            _check_public_ip(server_ip, hostname, label)
            _check_public_ip(client_ip, hostname, label)
    if (
        not ip.is_global
        or ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        raise DataError(f"{label} points to a disallowed non-public IP address: {hostname!r} ({ip})")


def _validate_safe_hostname(hostname: str, label: str = "URL") -> str:
    """Validate hostname/IP is globally routable and return a pinned validated IP string."""
    host = hostname.strip().rstrip(".").lower()
    if not host:
        raise DataError(f"{label} is missing a hostname.")
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local") or host.endswith(".internal"):
        raise DataError(f"{label} points to a disallowed local/private hostname: {hostname!r}")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        _check_public_ip(ip, hostname, label)
        return str(ip)

    try:
        addr_infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise DataError(f"{label} hostname could not be resolved: {hostname!r} ({exc})") from exc
    if not addr_infos:
        raise DataError(f"{label} hostname resolved to no addresses: {hostname!r}")

    validated_ips: list[str] = []
    for info in addr_infos:
        sockaddr = info[4]
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise DataError(f"{label} resolved to an invalid IP address: {raw_ip!r}") from exc
        _check_public_ip(resolved_ip, hostname, label)
        validated_ips.append(str(resolved_ip))
    return validated_ips[0]


def _resolve_and_validate_https_url(url: str, label: str = "URL") -> tuple[str, str]:
    clean_url = url.strip()
    parsed = urllib.parse.urlparse(clean_url)
    if parsed.scheme.lower() != "https" or not parsed.netloc or not parsed.hostname:
        raise DataError(f"{label} must be a valid https:// URL, got {url!r}")
    pinned_ip = _validate_safe_hostname(parsed.hostname, label=label)
    return clean_url, pinned_ip


def _validate_https_url(url: str, label: str = "URL") -> str:
    clean_url, _ = _resolve_and_validate_https_url(url, label=label)
    return clean_url


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection pinned to a pre-validated IP to prevent DNS-rebinding TOCTOU while keeping TLS SNI."""

    def __init__(self, host: str, *args: Any, pinned_ip: str, **kwargs: Any) -> None:
        super().__init__(host, *args, **kwargs)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        raw_sock = socket.create_connection(
            (self._pinned_ip, self.port),
            self.timeout,
            self.source_address,
        )
        if self._tunnel_host:
            self.sock = raw_sock
            self._tunnel()
            server_hostname = self._tunnel_host
        else:
            server_hostname = self.host
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=server_hostname)


class _RejectHTTPHandler(urllib.request.HTTPHandler):
    """Reject any plaintext http:// request."""

    def http_open(self, req: urllib.request.Request) -> Any:
        raise DataError(f"Plaintext http:// URLs are not permitted: {req.full_url!r}")


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    """Open HTTPS connections pinned to a validated public IP without a second DNS resolution."""

    def __init__(self, *, pinned_ips: dict[str, str] | None = None) -> None:
        super().__init__(context=ssl.create_default_context())
        self._pinned_ips = pinned_ips if pinned_ips is not None else {}

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        pinned_ip = self._pinned_ips.pop(req.full_url, None)
        if pinned_ip is None:
            _, pinned_ip = _resolve_and_validate_https_url(req.full_url, label="HTTPS request")

        def _conn_factory(host: str, **kwargs: Any) -> _PinnedHTTPSConnection:
            return _PinnedHTTPSConnection(host, pinned_ip=pinned_ip, **kwargs)

        return self.do_open(_conn_factory, req, context=self._context)


class _SafeHTTPSRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every HTTP redirect target stays on https:// and pin its resolved public IP."""

    def __init__(self, *, pinned_ips: dict[str, str] | None = None) -> None:
        super().__init__()
        self._pinned_ips = pinned_ips if pinned_ips is not None else {}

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
        clean_url, pinned_ip = _resolve_and_validate_https_url(resolved, label="Redirect URL")
        self._pinned_ips[clean_url] = pinned_ip
        return super().redirect_request(req, fp, code, msg, headers, clean_url)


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
        if not entry.is_dir() or entry.name.startswith("."):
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


def _detect_default_core_version(paths: FoundryPaths) -> str:
    """Resolve running FoundryVTT version from cached state.json or Config/options.json, defaulting to '14'."""
    if paths.state_file.exists():
        try:
            state = json.loads(paths.state_file.read_text(encoding="utf-8"))
            if isinstance(state, dict):
                server = state.get("server")
                if isinstance(server, dict) and server.get("foundry_version"):
                    return str(server["foundry_version"]).strip()
        except (OSError, json.JSONDecodeError):
            pass
    try:
        options = read_options(paths)
        if options.get("version"):
            return str(options["version"]).strip()
    except DataError:
        pass
    return "14"


def create_world(
    world_id: str,
    *,
    title: str,
    system: str = "dnd5e",
    description: str = "",
    core_version: str | None = None,
    set_default: bool = False,
    allow_missing_system: bool = False,
    paths: FoundryPaths | None = None,
) -> dict[str, Any]:
    """Create a new FoundryVTT world directory and atomic world.json (without creating fake LevelDB files)."""
    p = paths or get_paths()
    p.ensure_dirs()

    clean_id = _validate_package_id(world_id, "world")
    if not SAFE_WORLD_ID_RE.match(clean_id):
        raise DataError(
            f"Invalid world ID {world_id!r}: must be a lowercase slug containing only [a-z0-9_-] "
            "starting with an alphanumeric character."
        )

    clean_title = title.strip()
    if not clean_title:
        raise DataError("World --title must be a non-empty string.")

    clean_system = _validate_package_id(system, "system")
    system_manifest_path = p.data_dir / "Data" / "systems" / clean_system / "system.json"
    system_version = ""
    if system_manifest_path.is_file():
        try:
            sys_raw = json.loads(system_manifest_path.read_text(encoding="utf-8"))
            if isinstance(sys_raw, dict) and sys_raw.get("version") is not None:
                system_version = str(sys_raw["version"]).strip()
        except (OSError, json.JSONDecodeError):
            system_version = ""
    elif not allow_missing_system:
        raise DataError(
            f"System {clean_system!r} is not installed under {p.data_dir / 'Data' / 'systems'}. "
            "Install it first or pass --allow-missing-system."
        )

    resolved_core = (core_version.strip() if core_version else "") or _detect_default_core_version(p)
    if not SAFE_CORE_VERSION_RE.match(resolved_core):
        raise DataError(
            f"Invalid --core-version {resolved_core!r}: expected numeric version like '14' or '14.350'."
        )
    major = resolved_core.split(".", 1)[0].strip()

    with stack_lock(p):
        if set_default:
            # Pre-validate Config/options.json is readable/parseable before creating world_dir
            read_options(p)

        worlds_root = (p.data_dir / "Data" / "worlds").resolve()
        worlds_root.mkdir(parents=True, exist_ok=True)
        world_dir = (worlds_root / clean_id).resolve()
        try:
            world_dir.relative_to(worlds_root)
        except ValueError as exc:
            raise DataError(f"Invalid world path for {world_id!r}") from exc

        if world_dir.exists():
            raise DataError(f"World {clean_id!r} already exists at {world_dir}.")

        manifest: dict[str, Any] = {
            "id": clean_id,
            "title": clean_title,
            "description": description,
            "system": clean_system,
            "systemVersion": system_version,
            "coreVersion": resolved_core,
            "compatibility": {
                "minimum": major,
                "verified": resolved_core,
            },
            "version": "1.0.0",
        }

        try:
            world_dir.mkdir(mode=0o755, exist_ok=False)
            os.chmod(world_dir, 0o755)
        except FileExistsError as exc:
            raise DataError(f"World {clean_id!r} already exists at {world_dir}.") from exc

        default_set = False
        try:
            atomic_write_json(world_dir / "world.json", manifest, mode=0o644)
            if set_default:
                set_default_world(clean_id, p)
                default_set = True
        except BaseException:
            shutil.rmtree(world_dir, ignore_errors=True)
            raise

    world_info = WorldInfo(
        id=clean_id,
        title=clean_title,
        system=clean_system,
        version="1.0.0",
        core_version=resolved_core,
        is_default=default_set,
        path=str(world_dir),
    )
    return {
        "ok": True,
        "world": world_info.model_dump(),
        "default_set": default_set,
    }


def set_default_world(world_id: str, paths: FoundryPaths | None = None) -> dict[str, Any]:
    """Set Config/options.json `world` key atomically after verifying world exists."""
    p = paths or get_paths()
    clean_id = _validate_package_id(world_id, "world")
    with stack_lock(p):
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
        if not entry.is_dir() or entry.name.startswith("."):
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
        if not entry.is_dir() or entry.name.startswith("."):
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
    pinned_ips: dict[str, str] = {}
    initial_pinned = getattr(req, "_foundryctl_pinned_ip", None)
    if isinstance(initial_pinned, str) and initial_pinned:
        pinned_ips[req.full_url] = initial_pinned
    opener = urllib.request.build_opener(
        _RejectHTTPHandler(),
        _PinnedHTTPSHandler(pinned_ips=pinned_ips),
        _SafeHTTPSRedirectHandler(pinned_ips=pinned_ips),
    )
    return opener.open(req, timeout=timeout)


def _download_to_file(url: str, dest_path: Path, *, max_bytes: int, label: str) -> int:
    """Stream an HTTPS download directly to *dest_path* on disk while enforcing *max_bytes*."""
    validated_url, pinned_ip = _resolve_and_validate_https_url(url, label=label)
    req = urllib.request.Request(validated_url, headers={"User-Agent": "foundryctl/0.1"})
    setattr(req, "_foundryctl_pinned_ip", pinned_ip)
    try:
        with _open_url(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            final_url = getattr(resp, "geturl", lambda: validated_url)()
            if isinstance(final_url, str) and final_url and final_url != validated_url:
                _validate_https_url(final_url, label=f"{label} final URL")
            total = 0
            with dest_path.open("wb") as out:
                while True:
                    chunk = resp.read(ZIP_CHUNK_BYTES)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise DataError(f"{label} exceeds maximum allowed size of {max_bytes} bytes.")
                    out.write(chunk)
            return total
    except DataError:
        dest_path.unlink(missing_ok=True)
        raise
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        dest_path.unlink(missing_ok=True)
        raise DataError(f"Failed downloading {label} from {validated_url}: {exc}") from exc


def _download_bytes(url: str, *, max_bytes: int, label: str) -> bytes:
    """Stream an HTTPS download via SpooledTemporaryFile enforcing *max_bytes* without unbounded RAM buffering."""
    validated_url, pinned_ip = _resolve_and_validate_https_url(url, label=label)
    req = urllib.request.Request(validated_url, headers={"User-Agent": "foundryctl/0.1"})
    setattr(req, "_foundryctl_pinned_ip", pinned_ip)
    try:
        with _open_url(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            final_url = getattr(resp, "geturl", lambda: validated_url)()
            if isinstance(final_url, str) and final_url and final_url != validated_url:
                _validate_https_url(final_url, label=f"{label} final URL")
            spool_cap = min(max_bytes, 1024 * 1024)
            with tempfile.SpooledTemporaryFile(max_size=spool_cap) as spooled:
                total = 0
                while True:
                    chunk = resp.read(ZIP_CHUNK_BYTES)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise DataError(f"{label} exceeds maximum allowed size of {max_bytes} bytes.")
                    spooled.write(chunk)
                spooled.seek(0)
                return spooled.read()
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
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


def _fetch_remote_manifest(manifest_url: str, kind: Literal["module", "system"]) -> tuple[dict[str, Any], str]:
    """Download and validate a remote module/system manifest over safe HTTPS."""
    manifest_bytes = _download_bytes(manifest_url, max_bytes=MAX_MANIFEST_BYTES, label=f"{kind} manifest")
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DataError(f"Invalid JSON in {kind} manifest: {exc}") from exc
    if not isinstance(manifest, dict):
        raise DataError(f"{kind} manifest must be a JSON object.")
    pkg_id = _validate_package_id(str(manifest.get("id") or manifest.get("name") or ""), kind)
    return manifest, pkg_id


def _parse_version_parts(version_str: str | None) -> tuple[int, ...] | None:
    """Parse a Foundry-style dotted numeric version (e.g. '13', '13.342', 'v4.2.1') into int parts."""
    if not version_str:
        return None
    cleaned = version_str.strip().lstrip("vV")
    if not cleaned:
        return None
    # Strip pre-release/build suffix for major/minor compatibility comparison
    base = re.split(r"[-+]", cleaned, maxsplit=1)[0]
    raw_parts = base.split(".")
    parts: list[int] = []
    for part in raw_parts:
        if not (part.isascii() and part.isdigit()):
            return None
        parts.append(int(part))
    return tuple(parts) if parts else None


def _compare_version_min(current: tuple[int, ...], minimum: tuple[int, ...]) -> bool:
    """Return True if *current* >= *minimum* (zero-padded)."""
    width = max(len(current), len(minimum))
    cur_pad = current + (0,) * (width - len(current))
    min_pad = minimum + (0,) * (width - len(minimum))
    return cur_pad >= min_pad


def _compare_version_max(current: tuple[int, ...], maximum: tuple[int, ...]) -> bool:
    """Return True if *current* <= *maximum* at *maximum*'s precision (e.g. '13.342' <= '13')."""
    if len(current) < len(maximum):
        cur_pad = current + (0,) * (len(maximum) - len(current))
    else:
        cur_pad = current[: len(maximum)]
    return cur_pad <= maximum


def extract_manifest_compatibility(manifest: dict[str, Any]) -> dict[str, str | None]:
    """Extract normalized Foundry compatibility bounds (minimum, verified, maximum) from a manifest."""
    compat = manifest.get("compatibility") if isinstance(manifest.get("compatibility"), dict) else {}
    raw_min = compat.get("minimum") if compat.get("minimum") is not None else manifest.get("minimumCoreVersion")
    raw_ver = compat.get("verified") if compat.get("verified") is not None else manifest.get("compatibleCoreVersion")
    raw_max = compat.get("maximum")
    return {
        "minimum": str(raw_min).strip() if raw_min is not None and str(raw_min).strip() else None,
        "verified": str(raw_ver).strip() if raw_ver is not None and str(raw_ver).strip() else None,
        "maximum": str(raw_max).strip() if raw_max is not None and str(raw_max).strip() else None,
    }


def extract_manifest_relationships(manifest: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Extract normalized Foundry relationships (systems, requires) from a manifest."""
    rel = manifest.get("relationships") if isinstance(manifest.get("relationships"), dict) else {}

    def _normalize_entries(raw: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not isinstance(raw, list):
            return out
        for item in raw:
            if isinstance(item, str) and item.strip():
                out.append({"id": item.strip(), "type": None, "compatibility": None})
            elif isinstance(item, dict):
                entry_id = str(item.get("id") or item.get("name") or "").strip()
                if not entry_id:
                    continue
                entry_compat = (
                    extract_manifest_compatibility({"compatibility": item.get("compatibility")})
                    if isinstance(item.get("compatibility"), dict)
                    else None
                )
                entry_type = str(item["type"]).strip() if item.get("type") else None
                out.append({"id": entry_id, "type": entry_type, "compatibility": entry_compat})
        return out

    systems = _normalize_entries(rel.get("systems"))
    if not systems and manifest.get("system"):
        legacy_sys = manifest.get("system")
        if isinstance(legacy_sys, str) and legacy_sys.strip():
            systems = [{"id": legacy_sys.strip(), "type": "system", "compatibility": None}]
        elif isinstance(legacy_sys, list):
            systems = _normalize_entries(legacy_sys)

    requires = _normalize_entries(rel.get("requires"))
    return {"systems": systems, "requires": requires}


def _normalize_installed_systems(
    installed_systems: dict[str, str | None] | list[SystemInfo] | set[str] | list[str] | None,
) -> dict[str, str | None] | None:
    if installed_systems is None:
        return None
    if isinstance(installed_systems, dict):
        return {str(k): (str(v).strip() if v else None) for k, v in installed_systems.items()}
    out: dict[str, str | None] = {}
    for item in installed_systems:
        if isinstance(item, SystemInfo):
            out[item.id] = item.version.strip() if item.version else None
        elif isinstance(item, str) and item.strip():
            out[item.strip()] = None
    return out


def check_manifest_compatibility(
    manifest: dict[str, Any],
    core_version: str | None = None,
    installed_systems: dict[str, str | None] | list[SystemInfo] | set[str] | list[str] | None = None,
) -> tuple[bool, str | None]:
    """Check whether *manifest* is compatible with *core_version* and *installed_systems*."""
    compat = extract_manifest_compatibility(manifest)
    core_parts = _parse_version_parts(core_version)
    if core_parts is not None:
        min_str = compat["minimum"]
        min_parts = _parse_version_parts(min_str)
        if min_parts is not None and not _compare_version_min(core_parts, min_parts):
            return False, f"Requires FoundryVTT >= {min_str} (current: {core_version})"

        max_str = compat["maximum"]
        max_parts = _parse_version_parts(max_str)
        if max_parts is not None and not _compare_version_max(core_parts, max_parts):
            return False, f"Supports FoundryVTT <= {max_str} (current: {core_version})"

    sys_map = _normalize_installed_systems(installed_systems)
    if sys_map is not None:
        relationships = extract_manifest_relationships(manifest)
        rel_systems = relationships["systems"]
        if rel_systems:
            matching = [entry for entry in rel_systems if entry["id"] in sys_map]
            if not matching:
                needed = ", ".join(entry["id"] for entry in rel_systems)
                return False, f"Requires game system {needed} (not installed)"
            # Verify version constraints on matching installed system(s)
            sys_reasons: list[str] = []
            any_sys_ok = False
            for entry in matching:
                sys_id = entry["id"]
                inst_ver = sys_map.get(sys_id)
                inst_parts = _parse_version_parts(inst_ver)
                entry_compat = entry.get("compatibility")
                if inst_parts is None or not isinstance(entry_compat, dict):
                    any_sys_ok = True
                    break
                s_min = entry_compat.get("minimum")
                s_min_parts = _parse_version_parts(s_min)
                if s_min_parts is not None and not _compare_version_min(inst_parts, s_min_parts):
                    sys_reasons.append(f"Requires system {sys_id} >= {s_min} (installed: {inst_ver})")
                    continue
                s_max = entry_compat.get("maximum")
                s_max_parts = _parse_version_parts(s_max)
                if s_max_parts is not None and not _compare_version_max(inst_parts, s_max_parts):
                    sys_reasons.append(f"Supports system {sys_id} <= {s_max} (installed: {inst_ver})")
                    continue
                any_sys_ok = True
                break
            if not any_sys_ok and sys_reasons:
                return False, "; ".join(sys_reasons)

        for req in relationships["requires"]:
            if req.get("type") == "system":
                req_id = req["id"]
                if req_id not in sys_map:
                    return False, f"Requires game system {req_id} (not installed)"
                inst_ver = sys_map.get(req_id)
                inst_parts = _parse_version_parts(inst_ver)
                req_compat = req.get("compatibility")
                if inst_parts is not None and isinstance(req_compat, dict):
                    r_min = req_compat.get("minimum")
                    r_min_parts = _parse_version_parts(r_min)
                    if r_min_parts is not None and not _compare_version_min(inst_parts, r_min_parts):
                        return False, f"Requires system {req_id} >= {r_min} (installed: {inst_ver})"
                    r_max = req_compat.get("maximum")
                    r_max_parts = _parse_version_parts(r_max)
                    if r_max_parts is not None and not _compare_version_max(inst_parts, r_max_parts):
                        return False, f"Supports system {req_id} <= {r_max} (installed: {inst_ver})"

    return True, None


def _is_newer_version(current_version: str | None, latest_version: str | None) -> bool:
    """Return True iff *latest_version* is strictly newer than *current_version* (no silent downgrades)."""
    if latest_version is None:
        return False
    if current_version is None:
        return True
    norm_cur = current_version.strip().lstrip("vV")
    norm_lat = latest_version.strip().lstrip("vV")
    try:
        return Version(norm_lat) > Version(norm_cur)
    except InvalidVersion:
        return latest_version.strip() != current_version.strip()


def _validate_extracted_manifest(
    manifest_path: Path,
    kind: Literal["module", "system"],
    expected_pkg_id: str,
) -> None:
    """Verify an extracted module.json / system.json is valid JSON with matching package ID."""
    try:
        extracted = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DataError(f"Extracted {kind} archive contains invalid {manifest_path.name}: {exc}") from exc
    if not isinstance(extracted, dict):
        raise DataError(f"Extracted {kind} {manifest_path.name} must be a JSON object.")
    extracted_id = _validate_package_id(str(extracted.get("id") or extracted.get("name") or ""), kind)
    if extracted_id != expected_pkg_id:
        raise DataError(
            f"Extracted {kind} archive manifest ID {extracted_id!r} does not match expected ID {expected_pkg_id!r}."
        )


def install_package(
    manifest_url: str,
    kind: Literal["module", "system"],
    paths: FoundryPaths | None = None,
    *,
    expected_id: str | None = None,
    prefetched_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Download and safely install a FoundryVTT module or system from its HTTPS manifest URL."""
    p = paths or get_paths()
    p.ensure_dirs()
    manifest_filename = "module.json" if kind == "module" else "system.json"
    parent_dir = p.data_dir / "Data" / (f"{kind}s")
    parent_dir.mkdir(parents=True, exist_ok=True)

    if prefetched_manifest is not None:
        manifest = prefetched_manifest
        pkg_id = _validate_package_id(str(manifest.get("id") or manifest.get("name") or ""), kind)
    else:
        manifest, pkg_id = _fetch_remote_manifest(manifest_url, kind)

    if expected_id is not None and pkg_id != expected_id:
        raise DataError(
            f"Remote {kind} manifest ID {pkg_id!r} does not match expected installed ID {expected_id!r}."
        )

    download_url = manifest.get("download")
    if not isinstance(download_url, str) or not download_url.strip():
        raise DataError(f"{kind} manifest for {pkg_id!r} does not specify a `download` URL.")

    fd, dl_tmp_name = tempfile.mkstemp(prefix=f".download-{pkg_id}-", suffix=".zip", dir=str(parent_dir))
    os.close(fd)
    dl_zip_path = Path(dl_tmp_name)
    try:
        _download_to_file(download_url, dl_zip_path, max_bytes=MAX_ZIP_BYTES, label=f"{kind} archive")

        with stack_lock(p):
            with tempfile.TemporaryDirectory(prefix=f".install-{pkg_id}-", dir=str(parent_dir)) as tmp_dir_str:
                tmp_dir = Path(tmp_dir_str)
                staging_dir = tmp_dir / "extracted"
                try:
                    extracted_count = validate_and_extract_zip(
                        dl_zip_path, staging_dir, manifest_filename=manifest_filename
                    )
                except zipfile.BadZipFile as exc:
                    raise DataError(f"Downloaded {kind} archive is not a valid zip file: {exc}") from exc

                extracted_manifest_path = staging_dir / manifest_filename
                if extracted_manifest_path.exists():
                    _validate_extracted_manifest(extracted_manifest_path, kind, pkg_id)
                else:
                    # Ensure manifest is present even if zip omitted it
                    atomic_write_json(extracted_manifest_path, manifest, mode=0o644)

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
    finally:
        dl_zip_path.unlink(missing_ok=True)

    return {
        "kind": kind,
        "id": pkg_id,
        "title": str(manifest.get("title") or pkg_id),
        "version": str(manifest.get("version")) if manifest.get("version") else None,
        "path": str(final_dir),
        "files_extracted": extracted_count,
    }


def update_packages(
    kind: Literal["module", "system"],
    *,
    package_id: str | None = None,
    update_all: bool = False,
    check_only: bool = False,
    no_backup: bool = False,
    force: bool = False,
    core_version: str | None = None,
    installed_systems: dict[str, str | None] | list[SystemInfo] | set[str] | list[str] | None = None,
    server_running: bool = False,
    cfg: AppConfig | None = None,
    paths: FoundryPaths | None = None,
) -> dict[str, Any]:
    """Check for or apply updates to installed FoundryVTT modules or systems."""
    p = paths or get_paths()
    p.ensure_dirs()

    if package_id is not None and update_all:
        raise DataError("Specify either a package ID or --all, not both.")
    if package_id is None and not update_all:
        raise DataError("Specify a package ID or pass --all.")

    installed_list: list[ModuleInfo | SystemInfo] = (
        list_modules(paths=p) if kind == "module" else list_systems(paths=p)
    )
    installed_by_id = {pkg.id: pkg for pkg in installed_list}

    single_mode = package_id is not None
    if single_mode:
        assert package_id is not None
        clean_id = _validate_package_id(package_id, kind)
        pkg = installed_by_id.get(clean_id)
        if pkg is None:
            raise DataError(f"{kind.capitalize()} {clean_id!r} is not installed.")
        if not pkg.manifest:
            raise DataError(
                f"{kind.capitalize()} {clean_id!r} has no manifest URL in {kind}.json and cannot be updated."
            )
        targets = [pkg]
    else:
        targets = installed_list

    warnings: list[str] = []
    if server_running:
        warnings.append(
            "FoundryVTT server is currently running; restart the server after updating packages for changes to take effect."
        )

    results: list[dict[str, Any]] = []
    pending_updates: list[tuple[dict[str, Any], str, dict[str, Any]]] = []
    available_count = 0
    updated_count = 0

    for pkg in targets:
        if not pkg.manifest:
            results.append(
                {
                    "id": pkg.id,
                    "status": "skipped",
                    "current_version": pkg.version,
                    "latest_version": None,
                    "manifest": None,
                    "compatibility": None,
                    "compatible": True,
                    "error": "no_manifest_url",
                }
            )
            continue

        try:
            remote_manifest, remote_id = _fetch_remote_manifest(pkg.manifest, kind)
            if remote_id != pkg.id:
                raise DataError(
                    f"Remote {kind} manifest ID {remote_id!r} does not match installed ID {pkg.id!r}."
                )
        except DataError as exc:
            if single_mode:
                raise
            results.append(
                {
                    "id": pkg.id,
                    "status": "error",
                    "current_version": pkg.version,
                    "latest_version": None,
                    "manifest": pkg.manifest,
                    "compatibility": None,
                    "compatible": None,
                    "error": str(exc),
                }
            )
            continue

        raw_latest = remote_manifest.get("version")
        latest_version = str(raw_latest).strip() if raw_latest is not None and str(raw_latest).strip() else None
        current_version = pkg.version.strip() if pkg.version else None
        has_newer = _is_newer_version(current_version, latest_version)

        compat_info = extract_manifest_compatibility(remote_manifest)
        relationships = extract_manifest_relationships(remote_manifest)
        is_compatible, compat_reason = check_manifest_compatibility(
            remote_manifest,
            core_version=core_version,
            installed_systems=installed_systems if kind == "module" else None,
        )

        if not is_compatible and not force:
            entry: dict[str, Any] = {
                "id": pkg.id,
                "status": "incompatible",
                "current_version": current_version,
                "latest_version": latest_version,
                "manifest": pkg.manifest,
                "compatibility": compat_info,
                "relationships": relationships,
                "compatible": False,
                "error": compat_reason,
            }
            results.append(entry)
            continue

        if not is_compatible and force:
            warnings.append(f"Forcing update of incompatible {kind} {pkg.id!r}: {compat_reason}")

        if has_newer:
            available_count += 1

        needs_apply = has_newer or force
        entry = {
            "id": pkg.id,
            "status": "update_available" if has_newer else "up_to_date",
            "current_version": current_version,
            "latest_version": latest_version,
            "manifest": pkg.manifest,
            "compatibility": compat_info,
            "relationships": relationships,
            "compatible": is_compatible,
            "error": compat_reason if not is_compatible else None,
        }
        results.append(entry)

        if not check_only and needs_apply:
            pending_updates.append((entry, pkg.manifest, remote_manifest))

    backup_id: str | None = None
    if not check_only and pending_updates:
        with stack_lock(p):
            if not no_backup:
                meta, _ = create_backup(cfg=cfg, paths=p, label="pre-update", prune=cfg is not None)
                backup_id = meta.id
            for entry, manifest_url, remote_manifest in pending_updates:
                try:
                    install_package(
                        manifest_url,
                        kind,
                        p,
                        expected_id=entry["id"],
                        prefetched_manifest=remote_manifest,
                    )
                    entry["status"] = "updated"
                    updated_count += 1
                except DataError as exc:
                    if single_mode:
                        raise
                    entry["status"] = "error"
                    entry["error"] = str(exc)

    error_count = sum(1 for item in results if item["status"] == "error")
    incompatible_count = sum(1 for item in results if item["status"] == "incompatible")
    return {
        "ok": error_count == 0,
        "kind": kind,
        "check_only": check_only,
        "backup_id": backup_id,
        "results": results,
        "updated_count": updated_count,
        "available_count": available_count,
        "incompatible_count": incompatible_count,
        "error_count": error_count,
        "warnings": warnings,
    }


def remove_package(
    pkg_id: str,
    kind: Literal["module", "system"],
    paths: FoundryPaths | None = None,
) -> dict[str, Any]:
    """Remove an installed FoundryVTT module or system directory safely."""
    p = paths or get_paths()
    clean_id = _validate_package_id(pkg_id, kind)
    with stack_lock(p):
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
