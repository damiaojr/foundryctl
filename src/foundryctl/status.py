"""Canonical status aggregation, atomic state.json writer, and system doctor checks."""

from __future__ import annotations

import json
import os
import shutil
import socket
from typing import Literal

from foundryctl.agent import get_agent_status
from foundryctl.backups import get_backups_summary
from foundryctl.config import load_config, validate_config
from foundryctl.models import (
    AppConfig,
    DoctorCheck,
    DoctorReport,
    ServerStatus,
    StatusPayload,
    TunnelStatus,
)
from foundryctl.paths import FoundryPaths, atomic_write_json, get_paths, utc_now_iso
from foundryctl.podman import get_podman_version, get_server_status, get_tunnel_status
from foundryctl.secrets import get_secrets_status, load_secrets
from foundryctl.watchdog import get_watchdog_status


def compute_overall_state(
    server: ServerStatus,
    tunnel: TunnelStatus,
) -> Literal["stopped", "starting", "running", "degraded", "error"]:
    """Derive canonical overall state from server + tunnel states."""
    if server.state == "error":
        return "error"
    if server.state in {"stopped", "exited"}:
        if tunnel.enabled and tunnel.state == "error":
            return "error"
        return "stopped"
    if server.state == "starting":
        return "starting"
    # Server is running
    if not server.healthy:
        return "degraded"
    if tunnel.enabled:
        if tunnel.state == "error":
            return "degraded"
        if tunnel.state == "starting":
            return "starting"
        if tunnel.state == "stopped":
            return "degraded"
    return "running"


def refresh_status(
    cfg: AppConfig | None = None,
    paths: FoundryPaths | None = None,
    *,
    probe_health: bool = True,
    write_state: bool = True,
) -> StatusPayload:
    """Probe live Podman, tunnel, watchdog, agent, backups, and secrets, and atomically update state.json."""
    p = paths or get_paths()
    config = cfg or load_config(p)
    secrets = load_secrets(p)
    secret_info = get_secrets_status(p)

    server = get_server_status(config, probe_health=probe_health)
    tunnel = get_tunnel_status(config, secrets=secrets)
    watchdog = get_watchdog_status(config, p)
    agent = get_agent_status(config, p)
    backups = get_backups_summary(p)
    overall = compute_overall_state(server, tunnel)

    payload = StatusPayload(
        schema_version=1,
        updated_at=utc_now_iso(),
        overall=overall,
        server=server,
        tunnel=tunnel,
        watchdog=watchdog,
        agent=agent,
        backups=backups,
        credentials_configured=bool(secret_info["configured"]),
    )
    if write_state:
        p.ensure_dirs()
        atomic_write_json(p.state_file, payload.model_dump(), mode=0o644)
    return payload


def read_cached_status(
    cfg: AppConfig | None = None,
    paths: FoundryPaths | None = None,
) -> StatusPayload:
    """Fast read of state.json without shelling out to Podman; returns clean default if missing."""
    p = paths or get_paths()
    if p.state_file.exists():
        try:
            raw = json.loads(p.state_file.read_text(encoding="utf-8"))
            return StatusPayload.model_validate(raw)
        except Exception:
            pass
    config = cfg or load_config(p)
    secret_info = get_secrets_status(p)
    return StatusPayload(
        schema_version=1,
        updated_at=utc_now_iso(),
        overall="stopped",
        server=ServerStatus(
            container_name=config.server.container_name,
            image=config.server.image,
            port=config.server.port,
            local_url=f"http://{config.server.host}:{config.server.port}",
        ),
        tunnel=TunnelStatus(
            enabled=config.tunnel.mode != "none",
            mode=config.tunnel.mode,
            state="stopped",
        ),
        watchdog=get_watchdog_status(config, p),
        agent=get_agent_status(config, p),
        backups=get_backups_summary(p),
        credentials_configured=bool(secret_info["configured"]),
    )


def _port_is_listening(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def run_doctor(cfg: AppConfig | None = None, paths: FoundryPaths | None = None) -> DoctorReport:
    """Run comprehensive non-destructive system & configuration diagnostics."""
    p = paths or get_paths()
    checks: list[DoctorCheck] = []

    # 1. Config validation
    cfg_valid, cfg_issues, loaded_cfg = validate_config(p)
    config = cfg or loaded_cfg or AppConfig()
    if cfg_valid:
        checks.append(DoctorCheck(name="config", status="ok", message=f"Configuration valid ({p.config_file})."))
    else:
        checks.append(
            DoctorCheck(
                name="config",
                status="error",
                message="; ".join(cfg_issues),
                remediation="Run `foundryctl config validate` and fix reported fields.",
            )
        )

    # 2. Podman availability
    podman_ver = get_podman_version()
    if podman_ver:
        checks.append(DoctorCheck(name="podman", status="ok", message=podman_ver))
    else:
        checks.append(
            DoctorCheck(
                name="podman",
                status="error",
                message="`podman` is not installed or not in PATH.",
                remediation="Install rootless podman (e.g. `sudo pacman -S podman`).",
            )
        )

    # 3. Secrets & permissions
    sec_status = get_secrets_status(p)
    if not sec_status["permissions_ok"]:
        checks.append(
            DoctorCheck(
                name="secrets_permissions",
                status="error",
                message=f"{p.secrets_file} has overly permissive file mode.",
                remediation=f"Run `chmod 600 {p.secrets_file}`.",
            )
        )
    else:
        checks.append(DoctorCheck(name="secrets_permissions", status="ok", message="secrets.env permissions OK (0600)."))

    if sec_status["configured"]:
        checks.append(
            DoctorCheck(
                name="foundry_auth",
                status="ok",
                message=f"FoundryVTT source configured via `{sec_status['auth_mode']}`.",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                name="foundry_auth",
                status="warn",
                message="No FoundryVTT credentials, release URL, or cached zip found.",
                remediation=(
                    "Run `foundryctl secrets set FOUNDRY_USERNAME` and `FOUNDRY_PASSWORD`, "
                    "or set `FOUNDRY_RELEASE_URL`, or place `FoundryVTT-*.zip` in "
                    f"{p.cache_dir}."
                ),
            )
        )

    # 4. Tunnel prerequisites
    if config.tunnel.mode == "named":
        missing: list[str] = []
        if not config.tunnel.hostname:
            missing.append("tunnel.hostname")
        if not sec_status["keys"].get("CLOUDFLARE_TUNNEL_TOKEN"):
            missing.append("CLOUDFLARE_TUNNEL_TOKEN")
        if missing:
            checks.append(
                DoctorCheck(
                    name="tunnel",
                    status="error",
                    message=f"Named tunnel missing: {', '.join(missing)}.",
                    remediation="Configure `tunnel.hostname` and set `CLOUDFLARE_TUNNEL_TOKEN`.",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    name="tunnel",
                    status="ok",
                    message=f"Named tunnel configured for https://{config.tunnel.hostname}.",
                )
            )
    else:
        checks.append(DoctorCheck(name="tunnel", status="ok", message=f"Tunnel mode: {config.tunnel.mode}."))

    # 5. Data directory writability
    try:
        p.ensure_dirs()
        writable = os.access(p.data_dir, os.W_OK)
        if writable:
            checks.append(DoctorCheck(name="data_dir", status="ok", message=f"Writable: {p.data_dir}"))
        else:
            checks.append(
                DoctorCheck(
                    name="data_dir",
                    status="error",
                    message=f"Data directory not writable: {p.data_dir}",
                    remediation=f"Check ownership/permissions on {p.data_dir}.",
                )
            )
    except OSError as exc:
        checks.append(DoctorCheck(name="data_dir", status="error", message=str(exc)))

    # 6. Port availability (warn only if port is busy while server is stopped)
    srv = get_server_status(config, probe_health=False) if podman_ver else ServerStatus()
    if srv.state in {"stopped", "exited"} and _port_is_listening(config.server.host, config.server.port):
        checks.append(
            DoctorCheck(
                name="port",
                status="warn",
                message=f"Port {config.server.host}:{config.server.port} is already in use while FoundryVTT is stopped.",
                remediation="Stop the conflicting service or run `foundryctl config set server.port <port>`.",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                name="port",
                status="ok",
                message=f"Configured bind {config.server.host}:{config.server.port}.",
            )
        )

    # 7. Antigravity CLI (`agy`) & Skill installation
    agy_bin = shutil.which("agy")
    if agy_bin:
        checks.append(DoctorCheck(name="agent_cli", status="ok", message=f"`agy` found at {agy_bin}."))
    else:
        checks.append(
            DoctorCheck(
                name="agent_cli",
                status="warn",
                message="`agy` CLI not found in PATH (AI operator features unavailable).",
                remediation="Install Antigravity CLI (`agy`) to enable operator sessions and diagnosis.",
            )
        )

    if p.skill_install_file.exists():
        checks.append(DoctorCheck(name="skill", status="ok", message=f"Skill installed at {p.skill_install_file}."))
    else:
        checks.append(
            DoctorCheck(
                name="skill",
                status="warn",
                message="Bundled `foundryctl` Antigravity skill is not installed yet.",
                remediation="Run `foundryctl skill install`.",
            )
        )

    overall_ok = all(check.status != "error" for check in checks)
    return DoctorReport(ok=overall_ok, checked_at=utc_now_iso(), checks=checks)
