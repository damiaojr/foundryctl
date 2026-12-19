"""Rootless Podman pod, FoundryVTT container, and Cloudflare Tunnel manager."""

from __future__ import annotations

import json
import math
import os
import platform
import re
import shutil
import signal
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from foundryctl.agent import _read_proc_cmdline, _read_proc_starttime
from foundryctl.errors import ConfigError, PodmanError, TunnelError
from foundryctl.models import AppConfig, ServerStatus, TunnelStatus, parse_memory_limit_mb
from foundryctl.paths import FoundryPaths, atomic_write_json, get_paths, stack_lock, utc_now_iso
from foundryctl.secrets import detect_auth_mode, has_admin_key_configured, load_secrets, redact

QUICK_TUNNEL_URL_RE = re.compile(
    r"https://(?!(?:api|www|dash|developers|support)\.)[a-z0-9-]+(?:-[a-z0-9-]+)+\.trycloudflare\.com(?=$|[\s|\"'\]>])"
)
QUICK_TUNNEL_ERR_RE = re.compile(r"ERR\s+.*quick Tunnel[^\r\n]*", re.IGNORECASE)
FOUNDRY_SECRET_KEYS = (
    "FOUNDRY_USERNAME",
    "FOUNDRY_PASSWORD",
    "FOUNDRY_RELEASE_URL",
    "FOUNDRY_ADMIN_KEY",
    "FOUNDRY_LICENSE_KEY",
)
FOUNDRY_PODMAN_SECRET_NAME = "foundryctl-foundry-secrets"
TUNNEL_PODMAN_SECRET_NAME = "foundryctl-tunnel-token"
AWS_CONFIG_SECRET_NAME = "foundryctl-aws-config"
FOUNDRY_SECRET_JSON_MAP: tuple[tuple[str, str], ...] = (
    ("FOUNDRY_USERNAME", "foundry_username"),
    ("FOUNDRY_PASSWORD", "foundry_password"),
    ("FOUNDRY_ADMIN_KEY", "foundry_admin_key"),
    ("FOUNDRY_LICENSE_KEY", "foundry_license_key"),
    ("FOUNDRY_RELEASE_URL", "foundry_release_url"),
)
FOUNDRY_HEALTH_CMD = (
    'node -e \'fetch("http://127.0.0.1:30000/api/status")'
    ".then(r=>process.exit(r.ok||r.status===401||r.status===403?0:1))"
    ".catch(()=>process.exit(1))'"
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


@dataclass
class TunnelMetricsProbe:
    reachable: bool
    ready: bool
    ready_status: int | None = None
    quick_url: str | None = None
    error: str | None = None


def _run_podman(
    args: list[str],
    *,
    check: bool = True,
    timeout: int | float = 120,
    secrets: dict[str, str] | None = None,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    podman_bin = shutil.which("podman")
    if not podman_bin:
        raise PodmanError("`podman` executable not found in PATH. Install podman first.")
    cmd = [podman_bin, *args]
    run_kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "check": False,
    }
    if input_text is not None:
        run_kwargs["input"] = input_text
    try:
        proc = subprocess.run(cmd, **run_kwargs)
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


def check_podman_unshare() -> tuple[bool, str]:
    """Verify rootless Podman user namespace mapping via `podman unshare true`."""
    if not shutil.which("podman"):
        return False, "`podman` executable not found in PATH."
    try:
        proc = _run_podman(["unshare", "true"], check=False, timeout=10)
    except PodmanError as exc:
        return False, str(exc)
    if proc.returncode == 0:
        return True, "Rootless Podman user namespace (`podman unshare true`) OK."
    err_detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
    return False, f"`podman unshare true` failed: {err_detail}"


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


def _inspect_local_image_digests(image: str) -> list[str]:
    """Return all recorded RepoDigests / Digest values for a local Podman image."""
    if not shutil.which("podman"):
        return []
    try:
        proc = _run_podman(["image", "inspect", "--format", "json", "--", image], check=False, timeout=10)
    except PodmanError:
        return []
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []
    info: dict[str, Any] | None = None
    if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
        info = parsed[0]
    elif isinstance(parsed, dict):
        info = parsed
    if not info:
        return []

    found: list[str] = []
    repo_digests = info.get("RepoDigests")
    if isinstance(repo_digests, list):
        for d in repo_digests:
            if isinstance(d, str) and d.strip() and d.strip() not in found:
                found.append(d.strip())
    for key in ("Digest", "Id"):
        val = info.get(key)
        if isinstance(val, str) and val.strip() and val.strip() not in found:
            found.append(val.strip())
    return found


def get_image_digests(cfg: AppConfig) -> dict[str, str]:
    """Best-effort lookup of local Podman image RepoDigests for server (and tunnel if enabled)."""
    if not shutil.which("podman"):
        return {}
    targets: list[tuple[str, str]] = [("server", cfg.server.image)]
    if cfg.tunnel.mode != "none":
        targets.append(("tunnel", cfg.tunnel.image))

    digests: dict[str, str] = {}
    for role, image in targets:
        candidates = _inspect_local_image_digests(image)
        if candidates:
            digests[role] = candidates[0]
    return digests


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
                    raw_users = data.get("users")
                    parsed_users = (
                        int(raw_users)
                        if isinstance(raw_users, int) and not isinstance(raw_users, bool)
                        else None
                    )
                    return HealthProbeResult(
                        healthy=True,
                        http_status=status_code,
                        active=data.get("active") if isinstance(data.get("active"), bool) else None,
                        version=str(data["version"]) if data.get("version") is not None else None,
                        world=str(data["world"]) if data.get("world") else None,
                        system=str(data["system"]) if data.get("system") else None,
                        users=parsed_users,
                    )
                return HealthProbeResult(healthy=True, http_status=status_code)
            return HealthProbeResult(healthy=False, http_status=status_code, error=f"HTTP {status_code}")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return HealthProbeResult(healthy=True, http_status=exc.code)
        return HealthProbeResult(healthy=False, http_status=exc.code, error=f"HTTP {exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return HealthProbeResult(healthy=False, error=str(exc))


def probe_tunnel_metrics(
    metrics_port: int,
    timeout: float = 2.0,
    *,
    fetch_quicktunnel: bool = True,
) -> TunnelMetricsProbe:
    """Probe cloudflared's loopback metrics server (/ready and optional /quicktunnel)."""
    ready_url = f"http://127.0.0.1:{metrics_port}/ready"
    ready_req = urllib.request.Request(ready_url, headers={"Accept": "application/json, text/plain, */*"})
    reachable = False
    ready = False
    ready_status: int | None = None
    err_msg: str | None = None

    try:
        with urllib.request.urlopen(ready_req, timeout=timeout) as resp:
            status_code = int(getattr(resp, "status", 200))
            resp.read(8192)
            reachable = True
            ready_status = status_code
            if status_code == 200:
                ready = True
            else:
                err_msg = f"Tunnel readiness probe returned HTTP {status_code}"
    except urllib.error.HTTPError as exc:
        reachable = True
        ready = False
        ready_status = int(exc.code)
        err_msg = f"Tunnel readiness probe returned HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return TunnelMetricsProbe(reachable=False, ready=False, error=str(exc))

    quick_url: str | None = None
    if fetch_quicktunnel and reachable:
        qt_url = f"http://127.0.0.1:{metrics_port}/quicktunnel"
        qt_req = urllib.request.Request(qt_url, headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(qt_req, timeout=timeout) as resp:
                status_code = int(getattr(resp, "status", 200))
                if 200 <= status_code < 300:
                    body = resp.read(16384).decode("utf-8", errors="replace")
                    parsed = json.loads(body)
                    if isinstance(parsed, dict) and isinstance(parsed.get("hostname"), str):
                        raw_host = (
                            parsed["hostname"]
                            .strip()
                            .removeprefix("https://")
                            .removeprefix("http://")
                            .rstrip("/")
                            .lower()
                        )
                        candidate_url = f"https://{raw_host}"
                        if raw_host and QUICK_TUNNEL_URL_RE.fullmatch(candidate_url):
                            quick_url = candidate_url
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
            pass

    return TunnelMetricsProbe(
        reachable=reachable,
        ready=ready,
        ready_status=ready_status,
        quick_url=quick_url,
        error=err_msg,
    )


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


def stream_container_logs(
    container_name: str,
    *,
    tail: int = 100,
    secrets: dict[str, str] | None = None,
    write_fn: Callable[[str], None] | None = None,
) -> int:
    """Stream redacted container logs live via `podman logs -f --tail <tail>`."""
    podman_bin = shutil.which("podman")
    if not podman_bin:
        raise PodmanError("`podman` executable not found in PATH. Install podman first.")
    if not container_exists(container_name):
        raise PodmanError(f"Container {container_name!r} does not exist.")

    emit = write_fn or (lambda line: print(line, end="", flush=True))
    cmd = [podman_bin, "logs", "-f", "--tail", str(tail), "--", container_name]
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except OSError as exc:
        raise PodmanError(f"Failed to stream podman logs: {exc}") from exc

    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            emit(redact(line, secrets))
        return proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
        return 0
    finally:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()


_SIZE_UNIT_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([a-zA-Z]+)?\s*$")
_BYTE_MULTIPLIERS: dict[str, float] = {
    "": 1.0,
    "b": 1.0,
    "kib": 1024.0,
    "mib": 1024.0**2,
    "gib": 1024.0**3,
    "tib": 1024.0**4,
    "kb": 1000.0,
    "mb": 1000.0**2,
    "gb": 1000.0**3,
    "tb": 1000.0**4,
}


def _parse_size_to_mb(raw: Any) -> float | None:
    """Parse a Podman size string (e.g. '412MiB', '1.5GiB', '500MB', '1048576B') into MiB."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val) or val < 0:
            return None
        return round(val / (1024.0 * 1024.0), 2)
    text = str(raw).strip()
    if not text or text in {"--", "-", "N/A", "n/a"}:
        return None
    match = _SIZE_UNIT_RE.match(text)
    if not match:
        return None
    num = float(match.group(1))
    if not math.isfinite(num) or num < 0:
        return None
    unit = (match.group(2) or "b").lower()
    mult = _BYTE_MULTIPLIERS.get(unit)
    if mult is None:
        return None
    result = (num * mult) / (1024.0 * 1024.0)
    return round(result, 2) if math.isfinite(result) else None


def _parse_percent(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return round(val, 2) if math.isfinite(val) and val >= 0.0 else None
    text = str(raw).strip()
    if not text or text in {"--", "-", "N/A", "n/a"}:
        return None
    text = text.rstrip("%").strip()
    try:
        val = float(text)
    except ValueError:
        return None
    if not math.isfinite(val) or val < 0.0:
        return None
    return round(val, 2)


def _get_ci_field(record: dict[str, Any], *candidates: str) -> Any:
    lowered = {str(k).lower(): v for k, v in record.items()}
    for key in candidates:
        if key in record:
            return record[key]
        lk = key.lower()
        if lk in lowered:
            return lowered[lk]
    return None


def get_container_stats(container_name: str, timeout: float = 3.0) -> dict[str, float | None]:
    """Fetch single-shot container memory and CPU telemetry via `podman stats --no-stream --format json`."""
    empty: dict[str, float | None] = {
        "memory_mb": None,
        "memory_limit_mb": None,
        "cpu_percent": None,
    }
    if not shutil.which("podman"):
        return empty
    try:
        proc = _run_podman(
            ["stats", "--no-stream", "--format", "json", "--", container_name],
            check=False,
            timeout=timeout,
        )
    except PodmanError:
        return empty
    if proc.returncode != 0 or not proc.stdout.strip():
        return empty
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return empty

    record: dict[str, Any] | None = None
    if isinstance(parsed, list):
        if parsed and isinstance(parsed[0], dict):
            record = parsed[0]
    elif isinstance(parsed, dict):
        record = parsed
    if record is None:
        return empty

    mem_mb: float | None = None
    mem_limit_mb: float | None = None
    raw_mem = _get_ci_field(record, "mem_usage", "MemUsage", "mem")
    if isinstance(raw_mem, str) and "/" in raw_mem:
        used_part, limit_part = raw_mem.split("/", 1)
        mem_mb = _parse_size_to_mb(used_part)
        mem_limit_mb = _parse_size_to_mb(limit_part)
    elif raw_mem is not None:
        mem_mb = _parse_size_to_mb(raw_mem)
        raw_limit = _get_ci_field(record, "mem_limit", "MemLimit")
        if raw_limit is not None:
            mem_limit_mb = _parse_size_to_mb(raw_limit)

    raw_cpu = _get_ci_field(record, "cpu_percent", "CPU", "CPUPerc", "cpu")
    cpu_pct = _parse_percent(raw_cpu)

    return {
        "memory_mb": mem_mb,
        "memory_limit_mb": mem_limit_mb,
        "cpu_percent": cpu_pct,
    }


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
        stats = (
            get_container_stats(cfg.server.container_name)
            if probe_health
            else {"memory_mb": None, "memory_limit_mb": None, "cpu_percent": None}
        )
        server_state = (
            "running"
            if probe.healthy
            else ("starting" if uptime < cfg.server.startup_timeout_seconds else "running")
        )
        effective_err = err_msg
        if probe_health and not probe.healthy and not effective_err:
            effective_err = getattr(probe, "error", None)
        raw_users = getattr(probe, "users", None)
        active_users = (
            raw_users
            if probe.healthy and isinstance(raw_users, int) and not isinstance(raw_users, bool)
            else None
        )
        return ServerStatus(
            state=server_state,
            healthy=probe.healthy,
            container_name=cfg.server.container_name,
            image=image,
            port=cfg.server.port,
            local_url=local_url,
            uptime_seconds=uptime,
            active_world=probe.world,
            active_users=active_users,
            foundry_version=probe.version,
            memory_mb=stats["memory_mb"],
            memory_limit_mb=stats["memory_limit_mb"],
            cpu_percent=stats["cpu_percent"],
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

    uptime = _parse_iso_uptime(state_obj.get("StartedAt"))

    if mode == "named":
        if not cfg.tunnel.hostname:
            return TunnelStatus(
                enabled=True,
                mode="named",
                state="error",
                public_url=None,
                error="Named tunnel running but tunnel.hostname is not configured.",
            )
        public_url = f"https://{cfg.tunnel.hostname}"
        metrics = probe_tunnel_metrics(cfg.tunnel.metrics_port, fetch_quicktunnel=False)
        if metrics.ready:
            return TunnelStatus(
                enabled=True,
                mode="named",
                state="connected",
                public_url=public_url,
                error=None,
            )
        if uptime < cfg.tunnel.url_timeout_seconds:
            return TunnelStatus(
                enabled=True,
                mode="named",
                state="starting",
                public_url=public_url,
                error=metrics.error,
            )
        return TunnelStatus(
            enabled=True,
            mode="named",
            state="degraded",
            public_url=public_url,
            error=metrics.error
            or f"Named tunnel edge readiness check failed for >={cfg.tunnel.url_timeout_seconds}s.",
        )

    # Quick tunnel: prefer /quicktunnel + /ready metrics probe; fall back to container log regex for URL
    metrics = probe_tunnel_metrics(cfg.tunnel.metrics_port, fetch_quicktunnel=True)
    url = metrics.quick_url
    logs: str | None = None
    if not url:
        logs = get_container_logs(cfg.server.tunnel_container_name, tail=200, secrets=secrets)
        url = parse_quick_tunnel_url(logs)

    if url:
        if metrics.ready:
            return TunnelStatus(enabled=True, mode="quick", state="connected", public_url=url, error=None)
        if uptime < cfg.tunnel.url_timeout_seconds:
            return TunnelStatus(enabled=True, mode="quick", state="starting", public_url=url, error=metrics.error)
        return TunnelStatus(
            enabled=True,
            mode="quick",
            state="degraded",
            public_url=url,
            error=metrics.error
            or f"Quick Tunnel edge readiness check failed for >={cfg.tunnel.url_timeout_seconds}s.",
        )

    if logs is None:
        logs = get_container_logs(cfg.server.tunnel_container_name, tail=200, secrets=secrets)
    log_err = parse_quick_tunnel_error(logs)
    if log_err:
        return TunnelStatus(enabled=True, mode="quick", state="error", public_url=None, error=log_err)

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


def _remove_container_if_exists(name: str, secrets: dict[str, str] | None = None) -> None:
    if container_exists(name):
        _run_podman(["rm", "-f", "--", name], check=False, timeout=30, secrets=secrets)


def remove_podman_secrets(secrets: dict[str, str] | None = None) -> None:
    """Remove managed foundryctl Podman secrets if present."""
    if not shutil.which("podman"):
        return
    for secret_name in (FOUNDRY_PODMAN_SECRET_NAME, TUNNEL_PODMAN_SECRET_NAME, AWS_CONFIG_SECRET_NAME):
        _run_podman(["secret", "rm", "--ignore", secret_name], check=False, timeout=15, secrets=secrets)


def _is_inhibit_process_alive(pid: int | None, expected_starttime: int | None) -> bool:
    """Verify PID is alive, matches recorded /proc/<pid>/stat starttime, and is our systemd-inhibit process."""
    if pid is None or pid <= 0 or expected_starttime is None:
        return False
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    actual_starttime = _read_proc_starttime(pid)
    if actual_starttime is None or actual_starttime != expected_starttime:
        return False
    cmdline = _read_proc_cmdline(pid)
    if not cmdline:
        return False
    lower = cmdline.lower()
    return "systemd-inhibit" in lower and "foundryctl" in lower


def _signal_inhibit_pid(pid: int, sig: int) -> None:
    """Signal the inhibitor's process group only if it is the verified session/group leader, else signal pid."""
    pgid: int | None = None
    try:
        pgid = os.getpgid(pid)
    except OSError:
        pgid = None
    if pgid == pid:
        os.killpg(pid, sig)
    else:
        os.kill(pid, sig)


def _reap_pid_nonblocking(pid: int) -> None:
    try:
        os.waitpid(pid, os.WNOHANG)
    except (ChildProcessError, OSError):
        pass


def _terminate_and_reap_proc(proc: Any) -> None:
    pid = getattr(proc, "pid", None)
    try:
        if isinstance(pid, int) and pid > 0:
            _signal_inhibit_pid(pid, signal.SIGTERM)
        elif hasattr(proc, "terminate"):
            proc.terminate()
    except OSError:
        pass
    try:
        if hasattr(proc, "wait"):
            proc.wait(timeout=1.0)
            return
    except subprocess.TimeoutExpired:
        try:
            if isinstance(pid, int) and pid > 0:
                _signal_inhibit_pid(pid, signal.SIGKILL)
            elif hasattr(proc, "kill"):
                proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=1.0)
        except (subprocess.TimeoutExpired, OSError):
            pass
    except OSError:
        pass
    if isinstance(pid, int) and pid > 0:
        _reap_pid_nonblocking(pid)


def start_sleep_inhibitor(paths: FoundryPaths | None = None) -> dict[str, Any]:
    """Start a detached systemd-inhibit process blocking idle/sleep while FoundryVTT runs."""
    p = paths or get_paths()
    p.ensure_dirs()
    state_file = p.inhibit_state_file

    if state_file.exists():
        try:
            existing = json.loads(state_file.read_text(encoding="utf-8"))
            ex_pid = existing.get("pid")
            ex_start = existing.get("starttime")
            if isinstance(ex_pid, int) and isinstance(ex_start, int) and _is_inhibit_process_alive(ex_pid, ex_start):
                return {"active": True, "pid": ex_pid, "starttime": ex_start, "already_running": True}
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            pass
        state_file.unlink(missing_ok=True)

    inhibit_bin = shutil.which("systemd-inhibit")
    if not inhibit_bin:
        return {"active": False, "pid": None, "reason": "systemd-inhibit not found"}

    cmd = [
        inhibit_bin,
        "--what=idle:sleep",
        "--who=foundryctl",
        "--why=FoundryVTT server running",
        "--mode=block",
        "sleep",
        "infinity",
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        return {"active": False, "pid": None, "error": str(exc)}

    if hasattr(proc, "poll") and proc.poll() is not None:
        _terminate_and_reap_proc(proc)
        return {"active": False, "pid": None, "reason": "process_exited_immediately"}

    starttime = _read_proc_starttime(proc.pid)
    if starttime is None or (hasattr(proc, "poll") and proc.poll() is not None):
        _terminate_and_reap_proc(proc)
        return {"active": False, "pid": None, "reason": "unable_to_read_starttime"}

    try:
        atomic_write_json(
            state_file,
            {
                "pid": proc.pid,
                "starttime": starttime,
                "started_at": utc_now_iso(),
            },
            mode=0o600,
        )
    except OSError as exc:
        _terminate_and_reap_proc(proc)
        return {"active": False, "pid": None, "error": str(exc)}
    except BaseException:
        _terminate_and_reap_proc(proc)
        raise

    return {"active": True, "pid": proc.pid, "starttime": starttime, "already_running": False}


def stop_sleep_inhibitor(paths: FoundryPaths | None = None) -> dict[str, Any]:
    """Safely terminate the tracked systemd-inhibit process after verifying starttime and cmdline."""
    p = paths or get_paths()
    state_file = p.inhibit_state_file
    if not state_file.exists():
        return {"stopped": False, "pid": None}

    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        state_file.unlink(missing_ok=True)
        return {"stopped": False, "pid": None, "reason": "invalid_state_file"}

    pid = raw.get("pid") if isinstance(raw, dict) else None
    expected_starttime = raw.get("starttime") if isinstance(raw, dict) else None

    if not isinstance(pid, int) or pid <= 0 or not isinstance(expected_starttime, int):
        state_file.unlink(missing_ok=True)
        return {"stopped": False, "pid": pid if isinstance(pid, int) else None, "reason": "missing_metadata"}

    if not _is_inhibit_process_alive(pid, expected_starttime):
        state_file.unlink(missing_ok=True)
        return {"stopped": False, "pid": pid, "reason": "process_mismatch_or_exited"}

    try:
        _signal_inhibit_pid(pid, signal.SIGTERM)
    except OSError:
        state_file.unlink(missing_ok=True)
        return {"stopped": False, "pid": pid, "reason": "signal_failed"}

    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        _reap_pid_nonblocking(pid)
        if not _is_inhibit_process_alive(pid, expected_starttime):
            break
        time.sleep(0.05)

    if _is_inhibit_process_alive(pid, expected_starttime):
        try:
            _signal_inhibit_pid(pid, signal.SIGKILL)
        except OSError:
            pass
        _reap_pid_nonblocking(pid)

    state_file.unlink(missing_ok=True)
    return {"stopped": True, "pid": pid}


def _sync_tunnel_podman_secret(cfg: AppConfig, secrets: dict[str, str]) -> bool:
    """Create/replace only the tunnel token Podman secret when in named mode."""
    tunnel_token = secrets.get("CLOUDFLARE_TUNNEL_TOKEN") if cfg.tunnel.mode == "named" else None
    if tunnel_token:
        _run_podman(
            ["secret", "create", "--replace", TUNNEL_PODMAN_SECRET_NAME, "-"],
            check=True,
            timeout=15,
            secrets=secrets,
            input_text=tunnel_token,
        )
        return True
    _run_podman(["secret", "rm", "--ignore", TUNNEL_PODMAN_SECRET_NAME], check=False, timeout=15, secrets=secrets)
    return False


_parse_memory_limit_mb = parse_memory_limit_mb


def _build_tunnel_run_cmd(cfg: AppConfig) -> list[str]:
    """Build hardened `podman run` command for the cloudflared sidecar container."""
    common_args = [
        "run",
        "-d",
        "--name",
        cfg.server.tunnel_container_name,
        "--pod",
        cfg.server.pod_name,
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--read-only",
        f"--pids-limit={cfg.tunnel.pids_limit}",
        f"--memory={cfg.tunnel.memory_limit}",
        f"--log-opt=max-size={cfg.server.log_max_size}",
    ]
    if cfg.tunnel.cpu_limit is not None:
        common_args.append(f"--cpus={cfg.tunnel.cpu_limit}")
    if cfg.tunnel.gomaxprocs is not None:
        common_args.extend(["-e", f"GOMAXPROCS={cfg.tunnel.gomaxprocs}"])
    cloudflared_args = [
        "tunnel",
        "--no-autoupdate",
        "--metrics",
        f"0.0.0.0:{cfg.tunnel.metrics_port}",
    ]
    if cfg.tunnel.protocol != "auto":
        cloudflared_args.extend(["--protocol", cfg.tunnel.protocol])

    if cfg.tunnel.mode == "quick":
        return [
            *common_args,
            "--",
            cfg.tunnel.image,
            *cloudflared_args,
            "--url",
            "http://127.0.0.1:30000",
        ]
    if cfg.tunnel.mode == "named":
        return [
            *common_args,
            "--secret",
            f"{TUNNEL_PODMAN_SECRET_NAME},type=env,target=TUNNEL_TOKEN",
            "--",
            cfg.tunnel.image,
            *cloudflared_args,
            "run",
        ]
    raise TunnelError(f"Cannot build tunnel container command for mode={cfg.tunnel.mode!r}.")


def _build_r2_aws_config(cfg: AppConfig, secrets: dict[str, str]) -> dict[str, Any] | None:
    """Build FoundryVTT v13/v14 S3/R2 aws.json payload when R2 config and secrets are complete."""
    account_id = cfg.assets.r2_account_id
    bucket = cfg.assets.r2_bucket
    access_key = secrets.get("R2_ACCESS_KEY_ID")
    secret_key = secrets.get("R2_SECRET_ACCESS_KEY")
    if not (account_id and bucket and access_key and secret_key):
        return None
    return {
        "region": "auto",
        "endpoint": f"https://{account_id}.r2.cloudflarestorage.com",
        "forcePathStyle": True,
        "credentials": {
            "accessKeyId": access_key,
            "secretAccessKey": secret_key,
        },
        "buckets": [bucket],
    }


def sync_podman_secrets(cfg: AppConfig, secrets: dict[str, str]) -> dict[str, bool]:
    """Atomically create/replace Podman secrets via stdin so secret values never hit CLI argv or env files."""
    synced = {"foundry": False, "tunnel": False, "aws": False}

    foundry_payload: dict[str, str] = {}
    for env_key, json_key in FOUNDRY_SECRET_JSON_MAP:
        val = secrets.get(env_key)
        if val:
            foundry_payload[json_key] = val

    if foundry_payload:
        _run_podman(
            ["secret", "create", "--replace", FOUNDRY_PODMAN_SECRET_NAME, "-"],
            check=True,
            timeout=15,
            secrets=secrets,
            input_text=json.dumps(foundry_payload),
        )
        synced["foundry"] = True
    else:
        _run_podman(["secret", "rm", "--ignore", FOUNDRY_PODMAN_SECRET_NAME], check=False, timeout=15, secrets=secrets)

    synced["tunnel"] = _sync_tunnel_podman_secret(cfg, secrets)

    aws_payload = _build_r2_aws_config(cfg, secrets)
    if aws_payload is not None:
        _run_podman(
            ["secret", "create", "--replace", AWS_CONFIG_SECRET_NAME, "-"],
            check=True,
            timeout=15,
            secrets=secrets,
            input_text=json.dumps(aws_payload),
        )
        synced["aws"] = True
    else:
        _run_podman(["secret", "rm", "--ignore", AWS_CONFIG_SECRET_NAME], check=False, timeout=15, secrets=secrets)

    return synced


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
        remove_podman_secrets(secrets)
        stop_sleep_inhibitor(p)
        return {"stopped": True, "pod_removed": stopped_pod}


def wait_for_stack_ready(
    cfg: AppConfig,
    paths: FoundryPaths | None = None,
    *,
    secrets: dict[str, str] | None = None,
    wait_timeout: int | None = None,
) -> tuple[ServerStatus, TunnelStatus]:
    """Poll server health and tunnel readiness outside stack_lock up to startup_timeout_seconds."""
    p = paths or get_paths()
    loaded_secrets = secrets if secrets is not None else load_secrets(p)
    timeout = cfg.server.startup_timeout_seconds if wait_timeout is None else max(0, int(wait_timeout))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        srv = get_server_status(cfg, probe_health=True)
        tun = get_tunnel_status(cfg, secrets=loaded_secrets)
        tunnel_ready = cfg.tunnel.mode == "none" or tun.state == "connected" or tun.state == "error"
        if srv.healthy and tunnel_ready:
            return srv, tun
        if srv.state in {"stopped", "exited", "error"}:
            return srv, tun
        time.sleep(1.0)
    return get_server_status(cfg, probe_health=True), get_tunnel_status(cfg, secrets=loaded_secrets)


def _start_stack_locked(
    cfg: AppConfig,
    p: FoundryPaths,
    *,
    allow_unprotected: bool = False,
) -> dict[str, str]:
    """Validate prerequisites, sync Podman secrets, and create/start containers under stack_lock."""
    secrets = load_secrets(p)

    # Validate tunnel prerequisites before starting anything
    if cfg.tunnel.mode != "none" and cfg.tunnel.metrics_port == cfg.server.port:
        raise ConfigError(
            f"tunnel.metrics_port ({cfg.tunnel.metrics_port}) must not equal server.port ({cfg.server.port})."
        )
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

    # Gate public tunnel exposure unless an admin access key is configured or explicitly overridden
    if cfg.tunnel.mode != "none" and not allow_unprotected and not has_admin_key_configured(secrets, p):
        raise ConfigError(
            "Refusing to expose FoundryVTT via a public Cloudflare Tunnel without an admin access key. "
            "Set `FOUNDRY_ADMIN_KEY` via `foundryctl secrets set FOUNDRY_ADMIN_KEY`, configure an admin "
            "key in FoundryVTT (Config/admin.txt), or pass `--allow-unprotected` to override."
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

    pod_created = False
    try:
        synced_secrets = sync_podman_secrets(cfg, secrets)
        publish_spec = f"{cfg.server.host}:{cfg.server.port}:30000"
        pod_create_cmd = [
            "pod",
            "create",
            "--userns=keep-id",
            "--name",
            cfg.server.pod_name,
            "-p",
            publish_spec,
        ]
        if cfg.tunnel.mode != "none":
            pod_create_cmd.extend(["-p", f"127.0.0.1:{cfg.tunnel.metrics_port}:{cfg.tunnel.metrics_port}"])
        _run_podman(
            pod_create_cmd,
            check=True,
            timeout=30,
            secrets=secrets,
        )
        pod_created = True

        mem_mb = _parse_memory_limit_mb(cfg.server.memory_limit)
        max_old_space = cfg.server.node_max_old_space_mb
        if max_old_space is None and mem_mb is not None:
            max_old_space = max(256, int(mem_mb * 0.70))
        if max_old_space is not None and mem_mb is not None and max_old_space >= mem_mb:
            if mem_mb > 1:
                max_old_space = max(1, min(mem_mb - 1, max(int(mem_mb * 0.70), mem_mb - 64)))
            else:
                max_old_space = None

        server_cmd = [
            "run",
            "-d",
            "--name",
            cfg.server.container_name,
            "--pod",
            cfg.server.pod_name,
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            f"--pids-limit={cfg.server.pids_limit}",
            f"--memory={cfg.server.memory_limit}",
            f"--log-opt=max-size={cfg.server.log_max_size}",
        ]
        if cfg.server.cpu_limit is not None:
            server_cmd.append(f"--cpus={cfg.server.cpu_limit}")
        server_cmd.extend(
            [
                "--health-cmd",
                FOUNDRY_HEALTH_CMD,
                "--health-interval=30s",
                "--health-timeout=5s",
                "--health-retries=3",
                "--health-start-period=60s",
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
        )
        if max_old_space is not None:
            server_cmd.extend(["-e", f"NODE_OPTIONS=--max-old-space-size={max_old_space}"])
        if cfg.tunnel.mode != "none":
            server_cmd.extend(["-e", "FOUNDRY_PROXY_SSL=true", "-e", "FOUNDRY_PROXY_PORT=443"])
            if cfg.tunnel.mode == "named" and cfg.tunnel.hostname:
                server_cmd.extend(["-e", f"FOUNDRY_HOSTNAME={cfg.tunnel.hostname}"])
        else:
            server_cmd.extend(["-e", "FOUNDRY_PROXY_SSL=false"])
        if synced_secrets["foundry"]:
            server_cmd.extend(
                [
                    "--secret",
                    (
                        f"{FOUNDRY_PODMAN_SECRET_NAME},type=mount,target=/run/secrets/config.json,"
                        f"mode=0400,uid={os.getuid()},gid={os.getgid()}"
                    ),
                ]
            )
        if synced_secrets.get("aws"):
            server_cmd.extend(
                [
                    "-e",
                    "FOUNDRY_AWS_CONFIG=/run/secrets/aws.json",
                    "--secret",
                    (
                        f"{AWS_CONFIG_SECRET_NAME},type=mount,target=/run/secrets/aws.json,"
                        f"mode=0400,uid={os.getuid()},gid={os.getgid()}"
                    ),
                ]
            )
        server_cmd.extend(["--", cfg.server.image])

        _run_podman(server_cmd, check=True, timeout=180, secrets=secrets)

        if cfg.tunnel.mode in {"quick", "named"}:
            tunnel_cmd = _build_tunnel_run_cmd(cfg)
            _run_podman(tunnel_cmd, check=True, timeout=120, secrets=secrets)

        if cfg.server.inhibit_sleep:
            start_sleep_inhibitor(p)
        else:
            stop_sleep_inhibitor(p)
    except BaseException:
        if pod_created:
            _run_podman(["pod", "rm", "-f", "--", cfg.server.pod_name], check=False, timeout=30, secrets=secrets)
        else:
            _remove_container_if_exists(cfg.server.tunnel_container_name, secrets)
            _remove_container_if_exists(cfg.server.container_name, secrets)
        remove_podman_secrets(secrets)
        stop_sleep_inhibitor(p)
        raise

    return secrets


def start_stack(
    cfg: AppConfig,
    paths: FoundryPaths | None = None,
    *,
    wait: bool = True,
    allow_unprotected: bool = False,
    wait_timeout: int | None = None,
) -> tuple[ServerStatus, TunnelStatus]:
    """Create and start the rootless Podman pod, FoundryVTT container, and optional Cloudflare Tunnel."""
    p = paths or get_paths()
    p.ensure_dirs()
    with stack_lock(p):
        secrets = _start_stack_locked(cfg, p, allow_unprotected=allow_unprotected)

    # Wait outside stack_lock so concurrent status probes / stop commands are never blocked
    if wait:
        return wait_for_stack_ready(cfg, p, secrets=secrets, wait_timeout=wait_timeout)

    return get_server_status(cfg, probe_health=True), get_tunnel_status(cfg, secrets=secrets)


def restart_stack(
    cfg: AppConfig,
    paths: FoundryPaths | None = None,
    *,
    wait: bool = True,
    allow_unprotected: bool = False,
    wait_timeout: int | None = None,
) -> tuple[ServerStatus, TunnelStatus]:
    """Stop and start the FoundryVTT pod cleanly under stack_lock, waiting/probing outside the lock."""
    p = paths or get_paths()
    p.ensure_dirs()
    with stack_lock(p):
        stop_stack(cfg, p)
        secrets = _start_stack_locked(cfg, p, allow_unprotected=allow_unprotected)
    if wait:
        return wait_for_stack_ready(cfg, p, secrets=secrets, wait_timeout=wait_timeout)
    return get_server_status(cfg, probe_health=True), get_tunnel_status(cfg, secrets=secrets)


def restart_tunnel(
    cfg: AppConfig,
    paths: FoundryPaths | None = None,
    secrets: dict[str, str] | None = None,
    wait: bool = True,
    wait_timeout: float = 20.0,
) -> TunnelStatus:
    """Restart ONLY the cloudflared sidecar container in the existing pod without disturbing FoundryVTT."""
    if cfg.tunnel.mode == "none":
        raise TunnelError("Tunnel is disabled (`tunnel.mode = \"none\"`); nothing to restart.")

    p = paths or get_paths()
    p.ensure_dirs()
    with stack_lock(p):
        loaded_secrets = secrets if secrets is not None else load_secrets(p)
        if not pod_exists(cfg.server.pod_name):
            raise TunnelError(
                f"Pod {cfg.server.pod_name!r} is not running; start the stack with `foundryctl start` first."
            )
        srv_info = inspect_container(cfg.server.container_name)
        srv_state = (srv_info.get("State") or {}) if srv_info else {}
        srv_running = bool(srv_state.get("Running")) or str(srv_state.get("Status") or "").lower() == "running"
        if not srv_running:
            raise TunnelError(
                f"Server container {cfg.server.container_name!r} is not running; start the stack with `foundryctl start` first."
            )

        if cfg.tunnel.mode == "named":
            if not cfg.tunnel.hostname:
                raise TunnelError(
                    "Named tunnel mode requires `tunnel.hostname`. "
                    "Set it with: foundryctl config set tunnel.hostname vtt.example.com"
                )
            if not loaded_secrets.get("CLOUDFLARE_TUNNEL_TOKEN"):
                raise TunnelError(
                    "Named tunnel mode requires `CLOUDFLARE_TUNNEL_TOKEN`. "
                    "Set it with: foundryctl secrets set CLOUDFLARE_TUNNEL_TOKEN"
                )

        # Remove old tunnel container BEFORE replacing Podman secret (Podman refuses replacing in-use secrets)
        _remove_container_if_exists(cfg.server.tunnel_container_name, loaded_secrets)
        if cfg.tunnel.mode == "named":
            _sync_tunnel_podman_secret(cfg, loaded_secrets)
        tunnel_cmd = _build_tunnel_run_cmd(cfg)
        _run_podman(tunnel_cmd, check=True, timeout=120, secrets=loaded_secrets)

    # Wait outside stack_lock so concurrent status probes / stop commands are never blocked
    if wait:
        deadline = time.monotonic() + max(0.0, float(wait_timeout))
        while time.monotonic() < deadline:
            tun = get_tunnel_status(cfg, secrets=loaded_secrets)
            if tun.state in {"connected", "error", "stopped"}:
                return tun
            time.sleep(1.0)
    return get_tunnel_status(cfg, secrets=loaded_secrets)


_OCI_ARCH_MAP: dict[str, str] = {
    "x86_64": "amd64",
    "amd64": "amd64",
    "aarch64": "arm64",
    "arm64": "arm64",
    "armv7l": "arm",
    "armv6l": "arm",
    "ppc64le": "ppc64le",
    "s390x": "s390x",
    "riscv64": "riscv64",
}


def _host_oci_arch() -> str:
    machine = platform.machine().strip().lower()
    return _OCI_ARCH_MAP.get(machine, machine or "amd64")


def _extract_sha256_digest(ref: str | None) -> str | None:
    if not ref:
        return None
    match = re.search(r"sha256:[0-9a-f]{64}", ref.strip().lower())
    return match.group(0) if match else None


def get_remote_image_digests(image: str) -> list[str]:
    """Best-effort lookup of remote OCI image digests (index + host-arch manifest) without pulling layers."""
    digests: list[str] = []

    def _add(cand: str | None) -> None:
        if cand and cand not in digests:
            digests.append(cand)

    skopeo_bin = shutil.which("skopeo")
    if skopeo_bin:
        try:
            proc = subprocess.run(
                [skopeo_bin, "inspect", "--format", "{{.Digest}}", f"docker://{image}"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0:
                _add(_extract_sha256_digest(proc.stdout))
        except (OSError, subprocess.TimeoutExpired):
            pass

    if shutil.which("podman"):
        try:
            proc = _run_podman(["manifest", "inspect", "--", image], check=False, timeout=30)
        except PodmanError:
            proc = None
        if proc is not None and proc.returncode == 0 and proc.stdout.strip():
            try:
                parsed = json.loads(proc.stdout)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                for key in ("digest", "Digest"):
                    _add(_extract_sha256_digest(str(parsed.get(key) or "")))
                manifests = parsed.get("manifests")
                if isinstance(manifests, list):
                    target_arch = _host_oci_arch()
                    matched_arch = False
                    for item in manifests:
                        if not isinstance(item, dict):
                            continue
                        plat = item.get("platform") if isinstance(item.get("platform"), dict) else {}
                        if plat.get("os") == "linux" and str(plat.get("architecture") or "").lower() == target_arch:
                            _add(_extract_sha256_digest(str(item.get("digest") or "")))
                            matched_arch = True
                    if not matched_arch and not digests:
                        for item in manifests:
                            if isinstance(item, dict):
                                _add(_extract_sha256_digest(str(item.get("digest") or "")))
                                if digests:
                                    break
                cfg_obj = parsed.get("config")
                if isinstance(cfg_obj, dict) and not digests:
                    _add(_extract_sha256_digest(str(cfg_obj.get("digest") or "")))
    return digests


def get_remote_image_digest(image: str) -> str | None:
    """Return the primary remote OCI image digest without pulling layers, or None if unavailable."""
    found = get_remote_image_digests(image)
    return found[0] if found else None


def check_image_updates(cfg: AppConfig, *, include_tunnel: bool = True) -> dict[str, Any]:
    """Compare all local RepoDigests against remote OCI image digests without pulling layers."""
    targets: list[tuple[str, str]] = [("server", cfg.server.image)]
    if include_tunnel and cfg.tunnel.mode != "none":
        targets.append(("tunnel", cfg.tunnel.image))

    images: dict[str, dict[str, Any]] = {}
    any_update: bool | None = False
    for role, image in targets:
        local_refs = _inspect_local_image_digests(image)
        local_ref = local_refs[0] if local_refs else None
        local_shas = {sha for ref in local_refs if (sha := _extract_sha256_digest(ref))}
        local_sha = _extract_sha256_digest(local_ref)

        remote_shas = get_remote_image_digests(image)
        remote_sha = remote_shas[0] if remote_shas else None

        if remote_shas and local_shas:
            update_avail: bool | None = not bool(local_shas.intersection(remote_shas))
        elif remote_shas and not local_refs:
            update_avail = True
        else:
            update_avail = None

        if update_avail is True:
            any_update = True
        elif update_avail is None and any_update is False:
            any_update = None

        images[role] = {
            "image": image,
            "local_digest": local_ref,
            "local_sha256": local_sha,
            "remote_digest": remote_sha,
            "update_available": update_avail,
        }

    return {"images": images, "update_available": any_update}


def pull_images(cfg: AppConfig, *, include_tunnel: bool = True) -> dict[str, Any]:
    """Pull configured container images via podman."""
    pulled: list[str] = []
    _run_podman(["pull", "--", cfg.server.image], check=True, timeout=300)
    pulled.append(cfg.server.image)
    if include_tunnel and cfg.tunnel.mode != "none":
        _run_podman(["pull", "--", cfg.tunnel.image], check=True, timeout=300)
        pulled.append(cfg.tunnel.image)
    return {"pulled": pulled}
