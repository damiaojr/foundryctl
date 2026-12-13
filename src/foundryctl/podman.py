"""Rootless Podman pod, FoundryVTT container, and Cloudflare Tunnel manager."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from foundryctl.errors import PodmanError, TunnelError
from foundryctl.models import AppConfig, ServerStatus, TunnelStatus
from foundryctl.paths import FoundryPaths, get_paths, stack_lock
from foundryctl.secrets import detect_auth_mode, load_secrets, redact

QUICK_TUNNEL_URL_RE = re.compile(
    r"https://(?!(?:api|www|dash|developers|support)\.)[a-z0-9-]+(?:-[a-z0-9-]+)+\.trycloudflare\.com(?=$|[\s|\"'\]>])"
)
QUICK_TUNNEL_ERR_RE = re.compile(r"ERR\s+.*quick Tunnel[^\r\n]*", re.IGNORECASE)
FOUNDRY_SECRET_KEYS = (
    "FOUNDRY_USERNAME",
    "FOUNDRY_PASSWORD",
    "FOUNDRY_RELEASE_URL",
    "FOUNDRY_ADMIN_KEY",
)


@dataclass
class HealthProbeResult:
    healthy: bool
    http_status: int | None = None
    active: bool | None = None
    version: str | None = None
    world: str | None = None
    system: str | None = None
    users: int | None = None
    error: str | None = None


def _run_podman(
    args: list[str],
    *,
    check: bool = True,
    timeout: int = 120,
    secrets: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    podman_bin = shutil.which("podman")
    if not podman_bin:
        raise PodmanError("`podman` executable not found in PATH. Install podman first.")
    cmd = [podman_bin, *args]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise PodmanError(f"podman command timed out after {timeout}s: {' '.join(args[:3])}") from exc
    except OSError as exc:
        raise PodmanError(f"Failed to execute podman: {exc}") from exc

    if check and proc.returncode != 0:
        err_text = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        err_text = redact(err_text, secrets)
        raise PodmanError(f"podman {' '.join(args[:3])} failed: {err_text}")
    return proc


def get_podman_version() -> str | None:
    """Return installed podman version string, or None if unavailable."""
    if not shutil.which("podman"):
        return None
    proc = _run_podman(["--version"], check=False, timeout=10)
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def pod_exists(pod_name: str) -> bool:
    if not shutil.which("podman"):
        return False
    proc = _run_podman(["pod", "exists", "--", pod_name], check=False, timeout=15)
    return proc.returncode == 0


def container_exists(container_name: str) -> bool:
    if not shutil.which("podman"):
        return False
    proc = _run_podman(["container", "exists", "--", container_name], check=False, timeout=15)
    return proc.returncode == 0


def inspect_container(container_name: str) -> dict[str, Any] | None:
    """Return parsed `podman inspect` dict for a container, or None if missing."""
    if not shutil.which("podman"):
        return None
    proc = _run_podman(["inspect", "--format", "json", "--", container_name], check=False, timeout=15)
    if proc.returncode != 0:
        return None
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    if isinstance(parsed, list) and parsed:
        return parsed[0] if isinstance(parsed[0], dict) else None
    if isinstance(parsed, dict):
        return parsed
    return None


def _parse_iso_uptime(started_at: str | None) -> int:
    if not started_at or started_at.startswith("0001-01-01"):
        return 0
    try:
        cleaned = started_at.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        cleaned = re.sub(r"(\.\d{6})\d+", r"\1", cleaned)
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = datetime.now(timezone.utc) - dt
        return max(0, int(delta.total_seconds()))
    except ValueError:
        return 0


def probe_http_health(host: str, port: int, *, timeout: float = 2.5) -> HealthProbeResult:
    """Probe FoundryVTT's /api/status endpoint over loopback HTTP."""
    url = f"http://{host}:{port}/api/status"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status_code = getattr(resp, "status", 200)
            body = resp.read(65536).decode("utf-8", errors="replace")
            if 200 <= status_code < 400:
                try:
                    data = json.loads(body)
                except json.JSONDecodeError:
                    return HealthProbeResult(healthy=True, http_status=status_code)
                if isinstance(data, dict):
                    return HealthProbeResult(
                        healthy=True,
                        http_status=status_code,
                        active=data.get("active") if isinstance(data.get("active"), bool) else None,
                        version=str(data["version"]) if data.get("version") is not None else None,
                        world=str(data["world"]) if data.get("world") else None,
                        system=str(data["system"]) if data.get("system") else None,
                        users=int(data["users"]) if isinstance(data.get("users"), int) else None,
                    )
                return HealthProbeResult(healthy=True, http_status=status_code)
            return HealthProbeResult(healthy=False, http_status=status_code, error=f"HTTP {status_code}")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return HealthProbeResult(healthy=True, http_status=exc.code)
        return HealthProbeResult(healthy=False, http_status=exc.code, error=f"HTTP {exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return HealthProbeResult(healthy=False, error=str(exc))


def parse_quick_tunnel_url(log_text: str) -> str | None:
    """Extract the most recent valid trycloudflare.com quick tunnel URL from cloudflared logs."""
    matches = QUICK_TUNNEL_URL_RE.findall(log_text)
    if not matches:
        return None
    return matches[-1]


def parse_quick_tunnel_error(log_text: str) -> str | None:
    """Extract a quick tunnel error message from cloudflared logs, if present."""
    matches = QUICK_TUNNEL_ERR_RE.findall(log_text)
    if not matches:
        return None
    return matches[-1].strip()


def get_container_logs(
    container_name: str,
    *,
    tail: int = 100,
    secrets: dict[str, str] | None = None,
) -> str:
    """Fetch recent container logs with secrets redacted."""
    if not container_exists(container_name):
        return ""
    proc = _run_podman(
        ["logs", "--tail", str(tail), "--", container_name],
        check=False,
        timeout=20,
        secrets=secrets,
    )
    combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    return redact(combined.strip(), secrets)


def get_server_status(cfg: AppConfig, *, probe_health: bool = True) -> ServerStatus:
    """Inspect FoundryVTT container state and optionally probe HTTP health."""
    local_url = f"http://{cfg.server.host}:{cfg.server.port}"
    info = inspect_container(cfg.server.container_name)
    if info is None:
        return ServerStatus(
            state="stopped",
            healthy=False,
            container_name=cfg.server.container_name,
            image=cfg.server.image,
            port=cfg.server.port,
            local_url=local_url,
            uptime_seconds=0,
        )

    state_obj = info.get("State") or {}
    raw_status = str(state_obj.get("Status") or "").lower()
    running = bool(state_obj.get("Running")) or raw_status == "running"
    exit_code = state_obj.get("ExitCode", 0)
    err_msg = str(state_obj.get("Error") or "").strip() or None
    image = str((info.get("Config") or {}).get("Image") or cfg.server.image)
    uptime = _parse_iso_uptime(state_obj.get("StartedAt")) if running else 0

    if running:
        probe = probe_http_health(cfg.server.host, cfg.server.port) if probe_health else HealthProbeResult(healthy=False)
        server_state = (
            "running"
            if probe.healthy
            else ("starting" if uptime < cfg.server.startup_timeout_seconds else "running")
        )
        effective_err = err_msg
        if probe_health and not probe.healthy and not effective_err:
            effective_err = getattr(probe, "error", None)
        return ServerStatus(
            state=server_state,
            healthy=probe.healthy,
            container_name=cfg.server.container_name,
            image=image,
            port=cfg.server.port,
            local_url=local_url,
            uptime_seconds=uptime,
            active_world=probe.world,
            foundry_version=probe.version,
            error=effective_err,
        )

    if raw_status in {"created", "restarting"}:
        mapped_state = "starting"
    elif raw_status == "exited" and exit_code != 0:
        mapped_state = "error"
        if not err_msg:
            err_msg = f"Container exited with code {exit_code}"
    elif raw_status == "exited":
        mapped_state = "exited"
    else:
        mapped_state = "stopped"

    return ServerStatus(
        state=mapped_state,
        healthy=False,
        container_name=cfg.server.container_name,
        image=image,
        port=cfg.server.port,
        local_url=local_url,
        uptime_seconds=0,
        error=err_msg,
    )


def get_tunnel_status(cfg: AppConfig, secrets: dict[str, str] | None = None) -> TunnelStatus:
    """Inspect Cloudflare Tunnel container state and discover public URL."""
    mode = cfg.tunnel.mode
    if mode == "none":
        return TunnelStatus(enabled=False, mode="none", state="stopped", public_url=None)

    info = inspect_container(cfg.server.tunnel_container_name)
    if info is None:
        return TunnelStatus(enabled=True, mode=mode, state="stopped", public_url=None)

    state_obj = info.get("State") or {}
    raw_status = str(state_obj.get("Status") or "").lower()
    running = bool(state_obj.get("Running")) or raw_status == "running"
    err_msg = str(state_obj.get("Error") or "").strip() or None

    if not running:
        exit_code = state_obj.get("ExitCode", 0)
        if raw_status in {"created", "restarting"}:
            return TunnelStatus(enabled=True, mode=mode, state="starting", public_url=None, error=err_msg)
        if exit_code not in (0, None):
            return TunnelStatus(
                enabled=True,
                mode=mode,
                state="error",
                public_url=None,
                error=err_msg or f"Tunnel container exited with code {exit_code}",
            )
        return TunnelStatus(enabled=True, mode=mode, state="stopped", public_url=None, error=err_msg)

    if mode == "named":
        if cfg.tunnel.hostname:
            return TunnelStatus(
                enabled=True,
                mode="named",
                state="connected",
                public_url=f"https://{cfg.tunnel.hostname}",
                error=None,
            )
        return TunnelStatus(
            enabled=True,
            mode="named",
            state="error",
            public_url=None,
            error="Named tunnel running but tunnel.hostname is not configured.",
        )

    # Quick tunnel: parse trycloudflare.com URL from container logs with bounded startup timeout
    logs = get_container_logs(cfg.server.tunnel_container_name, tail=200, secrets=secrets)
    url = parse_quick_tunnel_url(logs)
    if url:
        return TunnelStatus(enabled=True, mode="quick", state="connected", public_url=url, error=None)

    log_err = parse_quick_tunnel_error(logs)
    if log_err:
        return TunnelStatus(enabled=True, mode="quick", state="error", public_url=None, error=log_err)

    uptime = _parse_iso_uptime(state_obj.get("StartedAt"))
    if uptime >= cfg.tunnel.url_timeout_seconds:
        return TunnelStatus(
            enabled=True,
            mode="quick",
            state="error",
            public_url=None,
            error=(
                f"Quick Tunnel did not publish a trycloudflare.com URL within "
                f"{cfg.tunnel.url_timeout_seconds}s. Check `foundryctl logs --service tunnel`."
            ),
        )
    return TunnelStatus(enabled=True, mode="quick", state="starting", public_url=None, error=None)


def _write_runtime_env_file(paths: FoundryPaths, label: str, env_map: dict[str, str]) -> Path:
    """Create a unique 0600 temporary runtime env file in paths.runtime_dir for podman --env-file."""
    paths.ensure_dirs()
    lines = [f"{k}={v}" for k, v in env_map.items() if v != ""]
    content = "\n".join(lines) + ("\n" if lines else "")
    fd, tmp_name = tempfile.mkstemp(prefix=f"foundryctl-env-{label}-", suffix=".env", dir=str(paths.runtime_dir))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return tmp_path


def _cleanup_runtime_env_file(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _remove_container_if_exists(name: str, secrets: dict[str, str] | None = None) -> None:
    if container_exists(name):
        _run_podman(["rm", "-f", "--", name], check=False, timeout=30, secrets=secrets)


def stop_stack(cfg: AppConfig, paths: FoundryPaths | None = None) -> dict[str, Any]:
    """Stop and remove the FoundryVTT pod and its containers cleanly under stack_lock."""
    p = paths or get_paths()
    with stack_lock(p):
        secrets = load_secrets(p)
        stopped_pod = False
        if pod_exists(cfg.server.pod_name):
            _run_podman(["pod", "stop", "-t", "15", "--", cfg.server.pod_name], check=False, timeout=30, secrets=secrets)
            _run_podman(["pod", "rm", "-f", "--", cfg.server.pod_name], check=False, timeout=30, secrets=secrets)
            stopped_pod = True
        else:
            _remove_container_if_exists(cfg.server.tunnel_container_name, secrets)
            _remove_container_if_exists(cfg.server.container_name, secrets)
        return {"stopped": True, "pod_removed": stopped_pod}


def start_stack(
    cfg: AppConfig,
    paths: FoundryPaths | None = None,
    *,
    wait: bool = True,
) -> tuple[ServerStatus, TunnelStatus]:
    """Create and start the rootless Podman pod, FoundryVTT container, and optional Cloudflare Tunnel."""
    p = paths or get_paths()
    p.ensure_dirs()
    with stack_lock(p):
        secrets = load_secrets(p)

        # Validate tunnel prerequisites before starting anything
        if cfg.tunnel.mode == "named":
            if not cfg.tunnel.hostname:
                raise TunnelError(
                    "Named tunnel mode requires `tunnel.hostname`. "
                    "Set it with: foundryctl config set tunnel.hostname vtt.example.com"
                )
            if not secrets.get("CLOUDFLARE_TUNNEL_TOKEN"):
                raise TunnelError(
                    "Named tunnel mode requires `CLOUDFLARE_TUNNEL_TOKEN`. "
                    "Set it with: foundryctl secrets set CLOUDFLARE_TUNNEL_TOKEN"
                )

        # Validate Foundry download/auth readiness if data dir doesn't already have an installed release
        auth_mode = detect_auth_mode(secrets, p)
        existing_install = (p.data_dir / "Config").exists() or (p.data_dir / "Data").exists()
        if auth_mode == "none" and not existing_install:
            raise PodmanError(
                "FoundryVTT credentials or release source not configured. "
                "Run `foundryctl secrets set FOUNDRY_USERNAME` + `FOUNDRY_PASSWORD`, "
                "set `FOUNDRY_RELEASE_URL`, or place a FoundryVTT-*.zip archive in "
                f"{p.cache_dir}."
            )

        # Ensure clean pod recreation so config changes (port, image, tunnel mode) always apply
        if pod_exists(cfg.server.pod_name):
            stop_stack(cfg, p)
        else:
            _remove_container_if_exists(cfg.server.tunnel_container_name, secrets)
            _remove_container_if_exists(cfg.server.container_name, secrets)

        publish_spec = f"{cfg.server.host}:{cfg.server.port}:30000"
        _run_podman(
            ["pod", "create", "--userns=keep-id", "--name", cfg.server.pod_name, "-p", publish_spec],
            check=True,
            timeout=30,
            secrets=secrets,
        )

        server_env_file: Path | None = None
        tunnel_env_file: Path | None = None
        try:
            server_secret_map = {k: secrets[k] for k in FOUNDRY_SECRET_KEYS if secrets.get(k)}
            server_cmd = [
                "run",
                "-d",
                "--name",
                cfg.server.container_name,
                "--pod",
                cfg.server.pod_name,
                "-v",
                f"{p.data_dir}:/data:Z",
                "-v",
                f"{p.cache_dir}:/data/container_cache:Z",
                "-e",
                f"CONTAINER_PRESERVE_CONFIG={'true' if cfg.server.preserve_config else 'false'}",
                "-e",
                f"FOUNDRY_MINIFY_STATIC_FILES={'true' if cfg.server.minify_static_files else 'false'}",
                "-e",
                "FOUNDRY_LOCAL_HOSTNAME=127.0.0.1",
            ]
            if cfg.tunnel.mode != "none":
                server_cmd.extend(["-e", "FOUNDRY_PROXY_SSL=true", "-e", "FOUNDRY_PROXY_PORT=443"])
                if cfg.tunnel.mode == "named" and cfg.tunnel.hostname:
                    server_cmd.extend(["-e", f"FOUNDRY_HOSTNAME={cfg.tunnel.hostname}"])
            else:
                server_cmd.extend(["-e", "FOUNDRY_PROXY_SSL=false"])
            if server_secret_map:
                server_env_file = _write_runtime_env_file(p, "server", server_secret_map)
                server_cmd.extend(["--env-file", str(server_env_file)])
            server_cmd.append(cfg.server.image)

            _run_podman(server_cmd, check=True, timeout=180, secrets=secrets)

            if cfg.tunnel.mode == "quick":
                tunnel_cmd = [
                    "run",
                    "-d",
                    "--name",
                    cfg.server.tunnel_container_name,
                    "--pod",
                    cfg.server.pod_name,
                    cfg.tunnel.image,
                    "tunnel",
                    "--no-autoupdate",
                    "--url",
                    "http://127.0.0.1:30000",
                ]
                _run_podman(tunnel_cmd, check=True, timeout=120, secrets=secrets)
            elif cfg.tunnel.mode == "named":
                tunnel_env_file = _write_runtime_env_file(
                    p,
                    "tunnel",
                    {"TUNNEL_TOKEN": secrets["CLOUDFLARE_TUNNEL_TOKEN"]},
                )
                tunnel_cmd = [
                    "run",
                    "-d",
                    "--name",
                    cfg.server.tunnel_container_name,
                    "--pod",
                    cfg.server.pod_name,
                    "--env-file",
                    str(tunnel_env_file),
                    cfg.tunnel.image,
                    "tunnel",
                    "--no-autoupdate",
                    "run",
                ]
                _run_podman(tunnel_cmd, check=True, timeout=120, secrets=secrets)
        finally:
            _cleanup_runtime_env_file(server_env_file)
            _cleanup_runtime_env_file(tunnel_env_file)

    # Optionally wait briefly for Quick Tunnel URL and HTTP readiness (outside lock so status probes remain responsive)
    if wait:
        deadline = time.monotonic() + min(cfg.tunnel.url_timeout_seconds, 30)
        while time.monotonic() < deadline:
            srv = get_server_status(cfg, probe_health=True)
            tun = get_tunnel_status(cfg, secrets=secrets)
            tunnel_ready = cfg.tunnel.mode == "none" or tun.state == "connected" or tun.state == "error"
            if srv.healthy and tunnel_ready:
                return srv, tun
            if srv.state == "error":
                return srv, tun
            time.sleep(1.0)

    return get_server_status(cfg, probe_health=True), get_tunnel_status(cfg, secrets=secrets)


def restart_stack(
    cfg: AppConfig,
    paths: FoundryPaths | None = None,
    *,
    wait: bool = True,
) -> tuple[ServerStatus, TunnelStatus]:
    """Stop and start the FoundryVTT pod cleanly under stack_lock."""
    p = paths or get_paths()
    with stack_lock(p):
        stop_stack(cfg, p)
        return start_stack(cfg, p, wait=wait)


def pull_images(cfg: AppConfig, *, include_tunnel: bool = True) -> dict[str, Any]:
    """Pull configured container images via podman."""
    pulled: list[str] = []
    _run_podman(["pull", "--", cfg.server.image], check=True, timeout=300)
    pulled.append(cfg.server.image)
    if include_tunnel and cfg.tunnel.mode != "none":
        _run_podman(["pull", "--", cfg.tunnel.image], check=True, timeout=300)
        pulled.append(cfg.tunnel.image)
    return {"pulled": pulled}
