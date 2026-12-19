"""Canonical status aggregation, atomic state.json writer, and system doctor checks."""

from __future__ import annotations

import copy
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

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
from foundryctl.podman import check_podman_unshare, get_podman_version, get_server_status, get_tunnel_status
from foundryctl.secrets import get_secrets_status, has_admin_key_configured, load_secrets, redact, redact_data
from foundryctl.watchdog import get_watchdog_status

STATE_UPTIME_SKIP_WINDOW_SECONDS = 15.0
DISK_WARN_FREE_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
DISK_ERROR_FREE_BYTES = 512 * 1024 * 1024  # 512 MiB
DEFAULT_NET_SYSFS_ROOT = Path("/sys/class/net")
SAFE_IFACE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:@-]{0,15}$")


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
        if tunnel.state in {"error", "degraded"}:
            return "degraded"
        if tunnel.state == "starting":
            return "starting"
        if tunnel.state == "stopped":
            return "degraded"
    return "running"


def _parse_iso_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _should_skip_state_write(existing: dict[str, Any], candidate: dict[str, Any]) -> bool:
    """Return True when state.json has no semantic changes worth rewriting to disk."""
    ex_norm = copy.deepcopy(existing)
    cand_norm = copy.deepcopy(candidate)
    ex_ts = _parse_iso_timestamp(ex_norm.pop("updated_at", None))
    cand_ts = _parse_iso_timestamp(cand_norm.pop("updated_at", None))
    if ex_ts is None or cand_ts is None:
        return False

    if cand_norm.get("overall") == "stopped":
        if isinstance(ex_norm.get("watchdog"), dict):
            ex_norm["watchdog"].pop("last_check_at", None)
        if isinstance(cand_norm.get("watchdog"), dict):
            cand_norm["watchdog"].pop("last_check_at", None)
        return ex_norm == cand_norm

    elapsed = (cand_ts - ex_ts).total_seconds()
    if 0.0 <= elapsed < STATE_UPTIME_SKIP_WINDOW_SECONDS:
        for volatile_key in ("uptime_seconds", "memory_mb", "memory_limit_mb", "cpu_percent"):
            if isinstance(ex_norm.get("server"), dict):
                ex_norm["server"].pop(volatile_key, None)
            if isinstance(cand_norm.get("server"), dict):
                cand_norm["server"].pop(volatile_key, None)
        return ex_norm == cand_norm

    return ex_norm == cand_norm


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
    backups = get_backups_summary(p, config)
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
    redacted_payload = redact_data(payload.model_dump(), secrets)
    payload = StatusPayload.model_validate(redacted_payload)
    if write_state:
        should_write = True
        if p.state_file.exists():
            try:
                existing_raw = json.loads(p.state_file.read_text(encoding="utf-8"))
                if isinstance(existing_raw, dict) and _should_skip_state_write(existing_raw, redacted_payload):
                    should_write = False
            except (OSError, json.JSONDecodeError):
                should_write = True
        if should_write:
            p.ensure_dirs()
            atomic_write_json(p.state_file, redacted_payload, mode=0o600)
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
        backups=get_backups_summary(p, config),
        credentials_configured=bool(secret_info["configured"]),
    )


def _port_is_listening(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _is_loopback_host(host: str) -> bool:
    cleaned = host.strip().lower()
    if cleaned in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def check_wifi_power_save(net_sysfs: Path = Path("/sys/class/net")) -> DoctorCheck:
    """Check whether any Linux wireless interface has Wi-Fi power-save enabled."""
    effective_root = DEFAULT_NET_SYSFS_ROOT if net_sysfs == Path("/sys/class/net") else net_sysfs
    wifi_ifaces: list[tuple[str, str | None]] = []
    try:
        if effective_root.exists() and effective_root.is_dir():
            for entry in sorted(effective_root.iterdir(), key=lambda p: p.name):
                if not SAFE_IFACE_NAME_RE.match(entry.name):
                    continue
                try:
                    if not (entry / "wireless").exists():
                        continue
                except OSError:
                    continue
                driver_name: str | None = None
                try:
                    driver_link = entry / "device" / "driver"
                    if driver_link.exists() or driver_link.is_symlink():
                        driver_name = driver_link.resolve().name
                except OSError:
                    driver_name = None
                wifi_ifaces.append((entry.name, driver_name))
    except OSError:
        return DoctorCheck(
            name="wifi_power_save",
            status="ok",
            message="No wireless interface detected.",
        )

    if not wifi_ifaces:
        return DoctorCheck(
            name="wifi_power_save",
            status="ok",
            message="No wireless interface detected.",
        )

    iw_bin = shutil.which("iw")
    if not iw_bin:
        iface_names = ", ".join(name for name, _ in wifi_ifaces)
        return DoctorCheck(
            name="wifi_power_save",
            status="ok",
            message=f"Wireless interface detected ({iface_names}); `iw` not installed (skipped power-save probe).",
        )

    warn_ifaces: list[tuple[str, str | None]] = []
    ok_ifaces: list[str] = []
    for iface, driver in wifi_ifaces:
        try:
            proc = subprocess.run(
                [iw_bin, "dev", iface, "get", "power_save"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode != 0:
            continue
        stdout_text = proc.stdout or ""
        if re.search(r"Power\s+save\s*:\s*on\b", stdout_text, re.IGNORECASE):
            warn_ifaces.append((iface, driver))
        elif re.search(r"Power\s+save\s*:\s*off\b", stdout_text, re.IGNORECASE):
            ok_ifaces.append(iface)

    if warn_ifaces:
        labels = [f"{iface} ({drv})" if drv else iface for iface, drv in warn_ifaces]
        first_iface = warn_ifaces[0][0]
        has_mwifiex = any((drv or "").lower().startswith("mwifiex") for _, drv in warn_ifaces)
        remediation = (
            f"Disable Wi-Fi power-save with `sudo iw dev {first_iface} set power_save off` "
            "or set `[connection] wifi.powersave = 2` in NetworkManager."
        )
        if has_mwifiex:
            remediation += (
                " Marvell `mwifiex` drivers suffer from UDP/WebSocket jitter under power-save; "
                "also consider `foundryctl config set tunnel.protocol http2` (or `foundryctl config profile low-spec`)."
            )
        return DoctorCheck(
            name="wifi_power_save",
            status="warn",
            message=f"Wi-Fi power-save is ON for {', '.join(labels)}; may cause WebSocket lag or tunnel drops.",
            remediation=remediation,
        )

    if ok_ifaces:
        return DoctorCheck(
            name="wifi_power_save",
            status="ok",
            message=f"Wi-Fi power-save is OFF ({', '.join(ok_ifaces)}).",
        )

    iface_names = ", ".join(name for name, _ in wifi_ifaces)
    return DoctorCheck(
        name="wifi_power_save",
        status="ok",
        message=f"Wi-Fi power-save state could not be determined for {iface_names} (skipped).",
    )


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

    # 2. Podman availability & rootless user namespace check
    podman_ver = get_podman_version()
    if podman_ver:
        checks.append(DoctorCheck(name="podman", status="ok", message=podman_ver))
        unshare_ok, unshare_msg = check_podman_unshare()
        if unshare_ok:
            checks.append(DoctorCheck(name="podman_unshare", status="ok", message=unshare_msg))
        else:
            checks.append(
                DoctorCheck(
                    name="podman_unshare",
                    status="error",
                    message=unshare_msg,
                    remediation="Verify /etc/subuid, /etc/subgid, and rootless Podman setup (`podman system migrate`).",
                )
            )
    else:
        checks.append(
            DoctorCheck(
                name="podman",
                status="error",
                message="`podman` is not installed or not in PATH.",
                remediation="Install rootless podman (e.g. `sudo pacman -S podman`).",
            )
        )
        checks.append(
            DoctorCheck(
                name="podman_unshare",
                status="error",
                message="Skipped `podman unshare true` because `podman` is not available.",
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

    # 4a. Informational tunnel mode hint
    if config.tunnel.mode == "quick":
        checks.append(
            DoctorCheck(
                name="tunnel_mode",
                status="ok",
                message=(
                    "Quick Tunnel mode: trycloudflare.com URLs change on every start/restart. "
                    "Use `named` mode for a permanent URL."
                ),
            )
        )
    elif config.tunnel.mode == "named":
        checks.append(
            DoctorCheck(
                name="tunnel_mode",
                status="ok",
                message=(
                    f"Named Tunnel mode: permanent URL https://{config.tunnel.hostname}."
                    if config.tunnel.hostname
                    else "Named Tunnel mode configured."
                ),
            )
        )
    else:
        checks.append(
            DoctorCheck(
                name="tunnel_mode",
                status="ok",
                message="Local-only mode (`tunnel.mode = \"none\"`); no public tunnel configured.",
            )
        )

    # 4b. Admin key check when tunnel is enabled
    loaded_secrets = load_secrets(p)
    if config.tunnel.mode != "none":
        if has_admin_key_configured(loaded_secrets, p):
            checks.append(
                DoctorCheck(
                    name="admin_key",
                    status="ok",
                    message="FoundryVTT admin access key is configured for public tunnel exposure.",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    name="admin_key",
                    status="warn",
                    message=(
                        f"Tunnel mode is `{config.tunnel.mode}` but neither FOUNDRY_ADMIN_KEY nor "
                        "Config/admin.txt is configured."
                    ),
                    remediation="Run `foundryctl secrets set FOUNDRY_ADMIN_KEY` before starting with a public tunnel.",
                )
            )
    else:
        checks.append(DoctorCheck(name="admin_key", status="ok", message="Local-only mode (public tunnel disabled)."))

    # 4c. Non-loopback bind host check
    if _is_loopback_host(config.server.host):
        checks.append(
            DoctorCheck(
                name="server_host",
                status="ok",
                message=f"Server bound to loopback address ({config.server.host}).",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                name="server_host",
                status="warn",
                message=(
                    f"server.host is set to non-loopback address {config.server.host!r}; "
                    "FoundryVTT HTTP port will be exposed beyond localhost."
                ),
                remediation="Run `foundryctl config set server.host 127.0.0.1` unless LAN exposure is intentional.",
            )
        )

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

    # 5b. Disk space on backups filesystem
    try:
        usage = shutil.disk_usage(p.backups_dir)
        free_bytes = int(usage.free)
        free_mib = free_bytes / (1024 * 1024)
        free_gib = free_bytes / (1024 * 1024 * 1024)
        if free_bytes < DISK_ERROR_FREE_BYTES:
            checks.append(
                DoctorCheck(
                    name="disk_space",
                    status="error",
                    message=f"Critically low disk space at {p.backups_dir}: {free_mib:.0f} MiB free (< 512 MiB).",
                    remediation="Free disk space or prune old backups immediately.",
                )
            )
        elif free_bytes < DISK_WARN_FREE_BYTES:
            checks.append(
                DoctorCheck(
                    name="disk_space",
                    status="warn",
                    message=f"Low disk space at {p.backups_dir}: {free_gib:.2f} GiB free (< 2 GiB).",
                    remediation="Free disk space or reduce `backup.retain`.",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    name="disk_space",
                    status="ok",
                    message=f"Disk space OK at {p.backups_dir}: {free_gib:.2f} GiB free.",
                )
            )
    except OSError as exc:
        checks.append(DoctorCheck(name="disk_space", status="error", message=f"Failed checking disk space: {exc}"))

    # 5c. Backup freshness check
    if config.backup.stale_warning_days > 0:
        latest_bk_id: str | None = None
        latest_bk_at: str | None = None
        freshness_check: DoctorCheck | None = None

        if config.backup.backend == "restic":
            restic_ready = bool(
                shutil.which("restic")
                and config.backup.restic_repository
                and sec_status["keys"].get("RESTIC_PASSWORD")
            )
            if not restic_ready:
                freshness_check = DoctorCheck(
                    name="backup_freshness",
                    status="warn",
                    message=(
                        "Cannot check restic backup freshness until `restic`, "
                        "`backup.restic_repository`, and `RESTIC_PASSWORD` are configured."
                    ),
                    remediation="Run `foundryctl backup restic-init --repo <uri>` and `foundryctl secrets set RESTIC_PASSWORD`.",
                )
            else:
                from foundryctl.restic_backend import restic_snapshots

                try:
                    snaps = restic_snapshots(config, p, loaded_secrets)
                except Exception as exc:
                    freshness_check = DoctorCheck(
                        name="backup_freshness",
                        status="warn",
                        message=f"Could not query restic snapshots for backup freshness: {redact(str(exc), loaded_secrets)}",
                        remediation="Verify repository connectivity with `foundryctl backup list --backend restic`.",
                    )
                else:
                    if snaps:
                        latest_bk_id = snaps[0].id
                        latest_bk_at = snaps[0].created_at
        else:
            bk_summary = get_backups_summary(p)
            if bk_summary.count > 0:
                latest_bk_id = bk_summary.last_backup_id
                latest_bk_at = bk_summary.last_backup_at

        if freshness_check is not None:
            checks.append(freshness_check)
        elif not latest_bk_id or not latest_bk_at:
            checks.append(
                DoctorCheck(
                    name="backup_freshness",
                    status="warn",
                    message=(
                        "No restic backups found yet."
                        if config.backup.backend == "restic"
                        else "No backups found yet."
                    ),
                    remediation="Run `foundryctl backup create --label baseline` to create a backup.",
                )
            )
        else:
            last_bk_dt = _parse_iso_timestamp(latest_bk_at)
            if last_bk_dt is None:
                checks.append(
                    DoctorCheck(
                        name="backup_freshness",
                        status="warn",
                        message=f"Could not parse timestamp for latest backup ({latest_bk_id}).",
                        remediation="Run `foundryctl backup create` to take a fresh snapshot.",
                    )
                )
            else:
                age_days = (datetime.now(timezone.utc) - last_bk_dt).total_seconds() / 86400.0
                if age_days > config.backup.stale_warning_days:
                    checks.append(
                        DoctorCheck(
                            name="backup_freshness",
                            status="warn",
                            message=(
                                f"Latest backup ({latest_bk_id}) is {age_days:.1f} days old "
                                f"(exceeds {config.backup.stale_warning_days}-day threshold)."
                            ),
                            remediation="Run `foundryctl backup create` to take a fresh backup.",
                        )
                    )
                else:
                    checks.append(
                        DoctorCheck(
                            name="backup_freshness",
                            status="ok",
                            message=(
                                f"Latest backup ({latest_bk_id}) is {max(0.0, age_days):.1f} days old "
                                f"(within {config.backup.stale_warning_days}-day threshold)."
                            ),
                        )
                    )
    else:
        checks.append(
            DoctorCheck(
                name="backup_freshness",
                status="ok",
                message="Backup freshness check disabled (`backup.stale_warning_days = 0`).",
            )
        )

    # 5d. Restic backend prerequisites (only when backup.backend == "restic")
    if config.backup.backend == "restic":
        restic_bin = shutil.which("restic")
        if restic_bin:
            checks.append(DoctorCheck(name="restic_binary", status="ok", message=f"`restic` found at {restic_bin}."))
        else:
            checks.append(
                DoctorCheck(
                    name="restic_binary",
                    status="error",
                    message="`restic` is not installed or not in PATH.",
                    remediation="Install restic (e.g. `sudo pacman -S restic`).",
                )
            )

        if config.backup.restic_repository:
            safe_repo = redact(config.backup.restic_repository, loaded_secrets)
            checks.append(
                DoctorCheck(
                    name="restic_repository",
                    status="ok",
                    message=f"Restic repository configured ({safe_repo}).",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    name="restic_repository",
                    status="error",
                    message="backup.backend is 'restic' but backup.restic_repository is not configured.",
                    remediation="Run `foundryctl backup restic-init --repo <uri>` or `foundryctl config set backup.restic_repository <uri>`.",
                )
            )

        if sec_status["keys"].get("RESTIC_PASSWORD"):
            checks.append(
                DoctorCheck(
                    name="restic_password",
                    status="ok",
                    message="RESTIC_PASSWORD is configured in secrets.env.",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    name="restic_password",
                    status="error",
                    message="RESTIC_PASSWORD is not configured in secrets.env.",
                    remediation="Run `foundryctl secrets set RESTIC_PASSWORD`.",
                )
            )

    # 5e. rclone offsite sync prerequisites (only when backup.rclone_remote is configured)
    if config.backup.rclone_remote:
        rclone_bin = shutil.which("rclone")
        if not rclone_bin:
            checks.append(
                DoctorCheck(
                    name="rclone_sync",
                    status="warn",
                    message=(
                        f"backup.rclone_remote is configured ({config.backup.rclone_remote}) "
                        "but `rclone` is not installed or not in PATH."
                    ),
                    remediation="Install rclone (`sudo pacman -S rclone`) and configure a remote via `rclone config`.",
                )
            )
        else:
            from foundryctl.rclone_sync import list_rclone_remotes

            remote_name = config.backup.rclone_remote.split(":", 1)[0]
            try:
                remotes = list_rclone_remotes()
            except Exception as exc:
                checks.append(
                    DoctorCheck(
                        name="rclone_sync",
                        status="warn",
                        message=(
                            f"Could not inspect rclone remotes via `rclone listremotes`: "
                            f"{redact(str(exc), loaded_secrets)}"
                        ),
                        remediation="Run `rclone listremotes` or `rclone config` to verify rclone configuration.",
                    )
                )
            else:
                if remote_name in remotes:
                    auto_note = " (auto-sync enabled)" if config.backup.rclone_auto_sync else ""
                    checks.append(
                        DoctorCheck(
                            name="rclone_sync",
                            status="ok",
                            message=(
                                f"rclone remote `{remote_name}:` ready for "
                                f"{config.backup.rclone_remote}{auto_note}."
                            ),
                        )
                    )
                else:
                    checks.append(
                        DoctorCheck(
                            name="rclone_sync",
                            status="warn",
                            message=(
                                f"rclone remote `{remote_name}:` (from backup.rclone_remote="
                                f"{config.backup.rclone_remote}) is not configured in `rclone listremotes`."
                            ),
                            remediation=(
                                f"Run `rclone config` to configure remote `{remote_name}` "
                                "or update `backup.rclone_remote`."
                            ),
                        )
                    )

    # 5f. Cloudflare R2 asset offload prerequisites (only when r2_account_id or r2_bucket is configured)
    if config.assets.r2_account_id or config.assets.r2_bucket:
        missing_r2: list[str] = []
        if not config.assets.r2_account_id:
            missing_r2.append("assets.r2_account_id")
        if not config.assets.r2_bucket:
            missing_r2.append("assets.r2_bucket")
        if not sec_status["keys"].get("R2_ACCESS_KEY_ID"):
            missing_r2.append("R2_ACCESS_KEY_ID")
        if not sec_status["keys"].get("R2_SECRET_ACCESS_KEY"):
            missing_r2.append("R2_SECRET_ACCESS_KEY")
        if missing_r2:
            checks.append(
                DoctorCheck(
                    name="assets_r2",
                    status="warn",
                    message=f"Cloudflare R2 asset offload is incomplete; missing: {', '.join(missing_r2)}.",
                    remediation="Run `foundryctl assets setup-r2` to finish configuring Cloudflare R2 credentials and bucket.",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    name="assets_r2",
                    status="ok",
                    message=f"Cloudflare R2 asset offload configured for bucket `{config.assets.r2_bucket}`.",
                )
            )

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

    # 8. Wi-Fi power-save check (gracefully skipped/ok on non-wireless hosts or when `iw` is missing)
    checks.append(check_wifi_power_save())

    overall_ok = all(check.status != "error" for check in checks)
    return DoctorReport(ok=overall_ok, checked_at=utc_now_iso(), checks=checks)
