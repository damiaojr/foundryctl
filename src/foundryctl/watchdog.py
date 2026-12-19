"""Lightweight local watchdog daemon supervising FoundryVTT and Cloudflare Tunnel."""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from foundryctl.agent import diagnose as agent_diagnose
from foundryctl.agent import is_pid_alive, load_agent_state
from foundryctl.config import load_config
from foundryctl.errors import AgentError, FoundryError, WatchdogError
from foundryctl.models import AppConfig, WatchdogState, WatchdogStatus
from foundryctl.paths import (
    FoundryPaths,
    atomic_write_json,
    atomic_write_text,
    file_lock,
    get_paths,
    utc_now_iso,
    watchdog_state_lock,
)
from foundryctl.podman import (
    get_container_logs,
    get_server_status,
    get_tunnel_status,
    restart_stack,
    restart_tunnel,
    stop_stack,
)
from foundryctl.secrets import load_secrets, redact

SYSTEMD_UNIT_NAME = "foundryctl-watchdog.service"
WATCHDOG_CMDLINE_HINTS = ("foundryctl",)
CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]+")
WATCHDOG_LOG_MAX_BYTES = 1_048_576  # 1 MiB
WAKE_JUMP_THRESHOLD_SECONDS = 15.0
DEFAULT_POWER_SYSFS_ROOT = Path("/sys/class/power_supply")


def read_power_status(sysfs_root: Path = Path("/sys/class/power_supply")) -> dict[str, Any]:
    """Read Linux sysfs battery and AC power supply status; gracefully returns None/False on desktops."""
    effective_root = (
        DEFAULT_POWER_SYSFS_ROOT if sysfs_root == Path("/sys/class/power_supply") else sysfs_root
    )
    result: dict[str, Any] = {
        "on_ac": None,
        "battery_percent": None,
        "battery_status": None,
        "discharging": False,
    }
    try:
        if not effective_root.exists() or not effective_root.is_dir():
            return result
        entries = sorted(effective_root.iterdir(), key=lambda entry: entry.name)
    except OSError:
        return result

    ac_readings: list[bool] = []
    bat_capacities: list[int] = []
    bat_statuses: list[str] = []

    for entry in entries:
        upper = entry.name.upper()
        supply_type = ""
        try:
            type_file = entry / "type"
            if type_file.is_file():
                supply_type = type_file.read_text(encoding="utf-8", errors="replace").strip().lower()
        except (OSError, ValueError):
            pass

        is_bat = upper.startswith("BAT") or supply_type == "battery"
        is_ac = (upper.startswith(("ADP", "AC")) or supply_type == "mains") and not is_bat

        if is_ac:
            try:
                online_file = entry / "online"
                if online_file.is_file():
                    raw_online = online_file.read_text(encoding="utf-8", errors="replace").strip()
                    if raw_online in {"0", "1"}:
                        ac_readings.append(raw_online == "1")
            except (OSError, ValueError):
                pass
        elif is_bat:
            # Skip peripheral batteries (e.g., Surface Pen, Bluetooth mouse/keyboard)
            try:
                scope_file = entry / "scope"
                if scope_file.is_file():
                    scope_val = scope_file.read_text(encoding="utf-8", errors="replace").strip().lower()
                    if scope_val == "device":
                        continue
            except (OSError, ValueError):
                pass
            try:
                cap_file = entry / "capacity"
                if cap_file.is_file():
                    cap_val = int(cap_file.read_text(encoding="utf-8", errors="replace").strip())
                    bat_capacities.append(max(0, min(100, cap_val)))
            except (OSError, ValueError):
                pass
            try:
                status_file = entry / "status"
                if status_file.is_file():
                    st_val = status_file.read_text(encoding="utf-8", errors="replace").strip()
                    if st_val:
                        bat_statuses.append(st_val)
            except (OSError, ValueError):
                pass

    if ac_readings:
        result["on_ac"] = any(ac_readings)
    if bat_capacities:
        result["battery_percent"] = round(sum(bat_capacities) / len(bat_capacities))
    if bat_statuses:
        discharging_statuses = [s for s in bat_statuses if s.lower() == "discharging"]
        result["battery_status"] = discharging_statuses[0] if discharging_statuses else bat_statuses[0]
        result["discharging"] = bool(discharging_statuses)
    elif result["on_ac"] is False and result["battery_percent"] is not None:
        result["discharging"] = True

    if result["on_ac"] is True:
        result["discharging"] = False

    return result


def sanitize_notification_text(text: str) -> str:
    """Neutralize control chars and Pango/HTML markup (<, >, &) before desktop notifications."""
    cleaned = CONTROL_CHAR_RE.sub(" ", text).strip()
    return html.escape(cleaned, quote=False)


def _load_watchdog_state_unlocked(paths: FoundryPaths) -> WatchdogState:
    if not paths.watchdog_state_file.exists():
        return WatchdogState()
    try:
        raw = json.loads(paths.watchdog_state_file.read_text(encoding="utf-8"))
        return WatchdogState.model_validate(raw)
    except Exception:
        return WatchdogState()


def _save_watchdog_state_unlocked(state: WatchdogState, paths: FoundryPaths) -> None:
    paths.ensure_dirs()
    atomic_write_json(paths.watchdog_state_file, state.model_dump(), mode=0o600)


def load_watchdog_state(paths: FoundryPaths | None = None) -> WatchdogState:
    p = paths or get_paths()
    with watchdog_state_lock(p):
        return _load_watchdog_state_unlocked(p)


def save_watchdog_state(state: WatchdogState, paths: FoundryPaths | None = None) -> None:
    p = paths or get_paths()
    with watchdog_state_lock(p):
        _save_watchdog_state_unlocked(state, p)


def _update_watchdog_state(
    paths: FoundryPaths,
    mutator: Callable[[WatchdogState], None],
) -> WatchdogState:
    """Atomically load, mutate, and save watchdog.json under watchdog_state_lock."""
    with watchdog_state_lock(paths):
        state = _load_watchdog_state_unlocked(paths)
        mutator(state)
        _save_watchdog_state_unlocked(state, paths)
        return state


def set_desired_state(desired: str, paths: FoundryPaths | None = None) -> WatchdogState:
    """Record whether the user intends the FoundryVTT stack to be running or stopped."""
    p = paths or get_paths()

    def _mutate(state: WatchdogState) -> None:
        state.desired_state = "running" if desired == "running" else "stopped"
        state.idle_since = None
        if state.desired_state == "running":
            state.restart_count = 0
            state.healthy_streak = 0
            state.metadata["escalated"] = False
        else:
            state.active_incident = None
            state.healthy_streak = 0

    return _update_watchdog_state(p, _mutate)


def read_watchdog_pid(paths: FoundryPaths | None = None) -> int | None:
    """Return live watchdog PID or None (cleaning up stale or recycled PID files automatically)."""
    p = paths or get_paths()
    if not p.watchdog_pid_file.exists():
        return None
    try:
        pid = int(p.watchdog_pid_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        p.watchdog_pid_file.unlink(missing_ok=True)
        return None
    if is_pid_alive(pid, expected_cmdline_substrings=WATCHDOG_CMDLINE_HINTS):
        return pid
    p.watchdog_pid_file.unlink(missing_ok=True)
    return None


def _is_instance_lock_held(paths: FoundryPaths) -> bool:
    """Check whether another watchdog process holds watchdog.lock."""
    try:
        with file_lock(paths.watchdog_instance_lock_file, blocking=False, reentrant=False):
            return False
    except BlockingIOError:
        return True


def _systemd_unit_active() -> tuple[bool, int | None]:
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return False, None
    try:
        proc = subprocess.run(
            [systemctl, "--user", "show", SYSTEMD_UNIT_NAME, "-p", "ActiveState", "-p", "MainPID"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, None
    if proc.returncode != 0:
        return False, None
    props: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()
    active = props.get("ActiveState") in {"active", "activating"}
    try:
        pid = int(props.get("MainPID", "0"))
    except ValueError:
        pid = 0
    return active, (pid if pid > 0 else None)


def get_watchdog_status(cfg: AppConfig, paths: FoundryPaths | None = None) -> WatchdogStatus:
    """Return live WatchdogStatus combining PID/systemd/lock liveness and persisted watchdog.json."""
    p = paths or get_paths()
    wstate = load_watchdog_state(p)
    astate = load_agent_state(p)
    escalation = bool(astate.escalation_enabled or cfg.agent.escalation_enabled)

    pid = read_watchdog_pid(p)
    if pid is not None:
        managed_by = wstate.managed_by if wstate.managed_by in {"systemd-user", "systemd", "pid"} else "pid"
        return WatchdogStatus(
            running=True,
            pid=pid,
            managed_by=managed_by,
            restart_count=wstate.restart_count,
            last_check_at=wstate.last_check_at,
            escalation_enabled=escalation,
            active_incident=wstate.active_incident,
            last_incident=wstate.last_incident,
            last_incident_at=wstate.last_incident_at,
            last_incident_resolved_at=wstate.last_incident_resolved_at,
        )

    if wstate.managed_by in {"systemd-user", "systemd"}:
        sd_active, sd_pid = _systemd_unit_active()
        if sd_active:
            return WatchdogStatus(
                running=True,
                pid=sd_pid,
                managed_by=wstate.managed_by,
                restart_count=wstate.restart_count,
                last_check_at=wstate.last_check_at,
                escalation_enabled=escalation,
                active_incident=wstate.active_incident,
                last_incident=wstate.last_incident,
                last_incident_at=wstate.last_incident_at,
                last_incident_resolved_at=wstate.last_incident_resolved_at,
            )

    return WatchdogStatus(
        running=False,
        pid=None,
        managed_by="none",
        restart_count=wstate.restart_count,
        last_check_at=wstate.last_check_at,
        escalation_enabled=escalation,
        active_incident=wstate.active_incident,
        last_incident=wstate.last_incident,
        last_incident_at=wstate.last_incident_at,
        last_incident_resolved_at=wstate.last_incident_resolved_at,
    )


def send_notification(
    headline: str,
    description: str,
    *,
    urgency: str = "normal",
    open_agent: bool = False,
) -> bool:
    """Send a sanitized Omarchy desktop notification if omarchy-notification-send is available."""
    notifier = shutil.which("omarchy-notification-send")
    if not notifier:
        return False
    safe_headline = sanitize_notification_text(headline)
    safe_description = sanitize_notification_text(description)
    cmd = [
        notifier,
        "--app-name",
        "foundryctl",
        "-u",
        urgency,
        safe_headline,
        safe_description,
    ]
    if open_agent:
        cmd.extend(["--exec", "foundryctl", "agent", "open"])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _append_log(paths: FoundryPaths, message: str) -> None:
    paths.ensure_dirs()
    try:
        loaded_secrets = load_secrets(paths)
    except Exception:
        loaded_secrets = {}
    safe_message = redact(message, loaded_secrets)
    line = f"[{utc_now_iso()}] {safe_message}\n"
    try:
        log_file = paths.watchdog_log_file
        if log_file.exists():
            try:
                if log_file.stat().st_size > WATCHDOG_LOG_MAX_BYTES:
                    rotated = log_file.with_name(f"{log_file.name}.1")
                    os.replace(log_file, rotated)
                    try:
                        os.chmod(rotated, 0o600)
                    except OSError:
                        pass
            except OSError:
                pass
        fd = os.open(
            str(log_file),
            os.O_WRONLY | os.O_CREAT | os.O_APPEND,
            0o600,
        )
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        pass


def _read_boot_id() -> str | None:
    try:
        raw = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        return raw or None
    except OSError:
        return None


def _epoch_to_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _iso_to_epoch(raw: str | None) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _sleep_interruptible_backoff(
    seconds: float,
    paths: FoundryPaths,
    *,
    sleep_fn: Callable[[float], None],
    stop_check: Callable[[], bool] | None = None,
) -> bool:
    """Sleep in short slices, returning False immediately if stop requested or desired_state != running."""
    remaining = float(seconds)
    while remaining > 0:
        if stop_check is not None and stop_check():
            return False
        if load_watchdog_state(paths).desired_state != "running":
            return False
        step = min(0.5, remaining)
        sleep_fn(step)
        remaining -= step
    if stop_check is not None and stop_check():
        return False
    return load_watchdog_state(paths).desired_state == "running"


def watchdog_tick(
    cfg: AppConfig,
    paths: FoundryPaths | None = None,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    stop_check: Callable[[], bool] | None = None,
    wall_clock_fn: Callable[[], float] = time.time,
    mono_clock_fn: Callable[[], float] = time.monotonic,
    power_sysfs_root: Path | None = None,
) -> dict[str, Any]:
    """Execute one deterministic, lock-safe watchdog health check + recovery/escalation tick."""
    from foundryctl.status import refresh_status, run_doctor

    p = paths or get_paths()
    p.ensure_dirs()

    # Fast zero-fork / zero-write path when server is intentionally stopped
    initial_state = load_watchdog_state(p)
    if initial_state.desired_state == "stopped":
        wstate = initial_state
        if wstate.active_incident is not None or wstate.idle_since is not None or wstate.healthy_streak != 0:
            def _clear_stopped_once(st: WatchdogState) -> None:
                if st.desired_state == "stopped":
                    st.active_incident = None
                    st.healthy_streak = 0
                    st.idle_since = None

            wstate = _update_watchdog_state(p, _clear_stopped_once)
        if wstate.desired_state == "stopped":
            return {
                "action": "idle_stopped",
                "incident": None,
                "restart_count": wstate.restart_count,
                "overall": "stopped",
            }

    secrets = load_secrets(p)
    cur_wall = float(wall_clock_fn())
    cur_mono = float(mono_clock_fn())
    cur_boot_id = _read_boot_id()
    now = _epoch_to_iso(cur_wall)
    resume_detected = False

    def _touch_check(st: WatchdogState) -> None:
        nonlocal resume_detected
        st.last_check_at = now
        prev_boot_id = st.metadata.get("boot_id")
        if prev_boot_id is not None and cur_boot_id is not None and prev_boot_id != cur_boot_id:
            # Reboot invalidated all persisted monotonic timestamps
            st.metadata.pop("wake_grace_until_mono", None)
            st.metadata.pop("last_tick_mono", None)
            st.metadata.pop("last_tick_wall", None)

        prev_wall = st.metadata.get("last_tick_wall")
        prev_mono = st.metadata.get("last_tick_mono")
        if isinstance(prev_wall, (int, float)) and isinstance(prev_mono, (int, float)):
            wall_delta = cur_wall - float(prev_wall)
            mono_delta = cur_mono - float(prev_mono)
            if mono_delta >= 0.0 and (wall_delta - mono_delta) > WAKE_JUMP_THRESHOLD_SECONDS:
                resume_detected = True
                if cfg.watchdog.wake_grace_seconds > 0:
                    st.wake_grace_until = _epoch_to_iso(cur_wall + cfg.watchdog.wake_grace_seconds)
                    st.metadata["wake_grace_until_mono"] = cur_mono + cfg.watchdog.wake_grace_seconds
        st.metadata["last_tick_wall"] = cur_wall
        st.metadata["last_tick_mono"] = cur_mono
        if cur_boot_id is not None:
            st.metadata["boot_id"] = cur_boot_id

    wstate = _update_watchdog_state(p, _touch_check)
    if resume_detected and cfg.watchdog.wake_grace_seconds > 0:
        _append_log(p, f"System resume detected; granting {cfg.watchdog.wake_grace_seconds}s wake grace period")

    in_wake_grace = False
    grace_mono = wstate.metadata.get("wake_grace_until_mono")
    same_boot = cur_boot_id is None or wstate.metadata.get("boot_id") in (None, cur_boot_id)
    use_wall_fallback = False
    if same_boot and isinstance(grace_mono, (int, float)):
        remaining_mono = float(grace_mono) - cur_mono
        if 0.0 < remaining_mono <= float(cfg.watchdog.wake_grace_seconds):
            in_wake_grace = True
        elif remaining_mono > float(cfg.watchdog.wake_grace_seconds):
            # Monotonic clock is stale (e.g., across a reboot without boot_id) — fall back to wall clock
            use_wall_fallback = True
    else:
        use_wall_fallback = True

    if use_wall_fallback and wstate.wake_grace_until:
        grace_epoch = _iso_to_epoch(wstate.wake_grace_until)
        if grace_epoch is not None and cur_wall < grace_epoch:
            in_wake_grace = True

    if not in_wake_grace and (wstate.wake_grace_until is not None or "wake_grace_until_mono" in wstate.metadata):
        def _clear_expired_grace(st: WatchdogState) -> None:
            st.wake_grace_until = None
            st.metadata.pop("wake_grace_until_mono", None)

        wstate = _update_watchdog_state(p, _clear_expired_grace)

    srv = get_server_status(cfg, probe_health=True)
    tun = get_tunnel_status(cfg, secrets=secrets)

    action = "noop"
    incident: str | None = None

    if wstate.desired_state == "running":
        # Low-battery protection: cleanly stop (and never restart) on a dying battery
        if cfg.watchdog.low_battery_percent > 0:
            power = read_power_status(power_sysfs_root) if power_sysfs_root is not None else read_power_status()
            batt_pct = power.get("battery_percent")
            if power.get("discharging") and batt_pct is not None and batt_pct <= cfg.watchdog.low_battery_percent:
                low_batt_msg = f"Low battery ({batt_pct}%) — stopping FoundryVTT cleanly"
                _append_log(p, low_batt_msg)
                send_notification("FoundryVTT Low Battery", low_batt_msg, urgency="critical")

                def _mark_low_battery_stop(st: WatchdogState) -> None:
                    st.desired_state = "stopped"
                    st.active_incident = None
                    st.idle_since = None
                    st.healthy_streak = 0
                    st.last_check_at = now

                wstate = _update_watchdog_state(p, _mark_low_battery_stop)
                try:
                    stop_stack(cfg, p)
                except FoundryError as exc:
                    _append_log(p, f"Low-battery stop warning: {exc}")
                status_payload = refresh_status(cfg, p, probe_health=False)
                return {
                    "action": "low_battery_stop",
                    "incident": None,
                    "restart_count": wstate.restart_count,
                    "overall": status_payload.overall,
                }

        fully_healthy = bool(srv.healthy and ((not tun.enabled) or tun.state == "connected"))
        server_ok = srv.state in {"running", "starting"} and (srv.healthy or srv.state == "starting")
        tunnel_ok = (not tun.enabled) or (tun.state in {"connected", "starting"})
        in_startup_grace = (
            cfg.watchdog.startup_grace_seconds > 0
            and srv.state in {"running", "starting"}
            and srv.uptime_seconds is not None
            and 0 <= srv.uptime_seconds < cfg.watchdog.startup_grace_seconds
            and ((not srv.healthy) or (tun.enabled and tun.state in {"starting", "degraded"}))
        )

        if fully_healthy:
            if wstate.restart_count > 0 or wstate.metadata.get("escalated"):
                _append_log(p, "Stack recovered; resetting restart counter.")

            resolved_now = False

            def _reset_healthy(st: WatchdogState) -> None:
                nonlocal resolved_now
                st.restart_count = 0
                st.metadata["escalated"] = False
                st.wake_grace_until = None
                st.metadata.pop("wake_grace_until_mono", None)
                st.healthy_streak += 1
                if st.healthy_streak >= 2 and st.active_incident is not None:
                    st.active_incident = None
                    st.last_incident_resolved_at = now
                    resolved_now = True
                if tun.enabled and tun.state == "connected" and tun.public_url:
                    st.metadata["last_public_url"] = tun.public_url
                if cfg.watchdog.idle_stop_minutes > 0 and srv.active_users == 0:
                    if st.idle_since is None or _iso_to_epoch(st.idle_since) is None:
                        st.idle_since = now
                else:
                    st.idle_since = None
                st.last_check_at = now

            wstate = _update_watchdog_state(p, _reset_healthy)
            if resolved_now:
                _append_log(p, "Active incident resolved after 2 consecutive healthy checks.")

            if cfg.watchdog.idle_stop_minutes > 0 and srv.active_users == 0 and wstate.idle_since:
                idle_start_epoch = _iso_to_epoch(wstate.idle_since)
                if idle_start_epoch is None:
                    wstate = _update_watchdog_state(p, lambda st: setattr(st, "idle_since", now))
                    idle_elapsed = 0.0
                else:
                    idle_elapsed = cur_wall - idle_start_epoch
                if idle_elapsed >= cfg.watchdog.idle_stop_minutes * 60:
                    idle_msg = (
                        f"FoundryVTT idle with 0 active players for {cfg.watchdog.idle_stop_minutes}m — "
                        "stopping cleanly"
                    )
                    _append_log(p, idle_msg)
                    send_notification("FoundryVTT Idle Auto-Stop", idle_msg, urgency="normal")

                    def _mark_idle_stop(st: WatchdogState) -> None:
                        st.desired_state = "stopped"
                        st.active_incident = None
                        st.idle_since = None
                        st.healthy_streak = 0
                        st.last_check_at = now

                    wstate = _update_watchdog_state(p, _mark_idle_stop)
                    try:
                        stop_stack(cfg, p)
                    except FoundryError as exc:
                        _append_log(p, f"Idle auto-stop stack stop warning: {exc}")
                    if cfg.watchdog.idle_stop_backup:
                        if cfg.backup.backend == "restic":
                            from foundryctl.restic_backend import restic_backup, restic_prune

                            try:
                                restic_backup(
                                    cfg,
                                    p,
                                    secrets,
                                    label="idle-autostop",
                                    world_only=True,
                                    quiesce=False,
                                )
                                restic_prune(cfg, p, secrets)
                            except Exception as exc:
                                _append_log(p, f"Warning: idle auto-stop restic backup failed: {exc}")
                        else:
                            from foundryctl.backups import create_backup

                            try:
                                create_backup(
                                    cfg,
                                    p,
                                    label="idle-autostop",
                                    world_only=True,
                                    quiesce=False,
                                    prune=True,
                                )
                            except Exception as exc:
                                _append_log(p, f"Warning: idle auto-stop backup failed: {exc}")
                    status_payload = refresh_status(cfg, p, probe_health=False)
                    return {
                        "action": "idle_auto_stop",
                        "incident": None,
                        "restart_count": wstate.restart_count,
                        "overall": status_payload.overall,
                    }

            action = "healthy"
        else:
            if wstate.idle_since is not None:
                wstate = _update_watchdog_state(p, lambda st: setattr(st, "idle_since", None))
            if in_wake_grace:
                action = "wake_grace"
            elif in_startup_grace:
                action = "startup_grace"
            elif server_ok and tunnel_ok:
                action = "starting"
            else:
                reasons: list[str] = []
                if not server_ok:
                    reasons.append(f"server={srv.state}" + (f" ({srv.error})" if srv.error else ""))
                if not tunnel_ok:
                    reasons.append(f"tunnel={tun.state}" + (f" ({tun.error})" if tun.error else ""))
                incident = redact("Unexpected failure: " + ", ".join(reasons), secrets)
                tunnel_only = bool(srv.healthy and not tunnel_ok)
                previous_public_url = tun.public_url or (
                    wstate.metadata.get("last_public_url")
                    if isinstance(wstate.metadata.get("last_public_url"), str)
                    else None
                )

                if wstate.restart_count < cfg.watchdog.max_restarts:
                    backoff = min(120, cfg.watchdog.backoff_base_seconds * (2**wstate.restart_count))
                    attempt_num = wstate.restart_count + 1
                    target_label = "tunnel restart" if tunnel_only else "restart"
                    _append_log(
                        p,
                        f"{incident} — {target_label} attempt {attempt_num}/{cfg.watchdog.max_restarts} "
                        f"after {backoff}s backoff.",
                    )
                    proceed = _sleep_interruptible_backoff(
                        backoff,
                        p,
                        sleep_fn=sleep_fn,
                        stop_check=stop_check,
                    )
                    # Re-check desired_state atomically under lock right before restarting
                    should_restart = False

                    def _prepare_restart(st: WatchdogState) -> None:
                        nonlocal should_restart
                        if st.desired_state != "running":
                            should_restart = False
                            return
                        if st.restart_count >= cfg.watchdog.max_restarts:
                            should_restart = False
                            return
                        st.restart_count += 1
                        st.last_restart_at = now
                        st.active_incident = incident
                        st.last_incident = incident
                        st.last_incident_at = now
                        st.last_incident_resolved_at = None
                        st.healthy_streak = 0
                        st.last_check_at = now
                        should_restart = True

                    if proceed:
                        wstate = _update_watchdog_state(p, _prepare_restart)
                    else:
                        wstate = load_watchdog_state(p)

                    if not proceed or not should_restart:
                        _append_log(p, "Aborted watchdog restart because desired_state changed or stop requested.")
                        action = "aborted"
                    else:
                        try:
                            if tunnel_only:
                                new_tun = restart_tunnel(cfg, p, secrets, wait=True)
                                action = "restarted_tunnel"
                            else:
                                _, new_tun = restart_stack(cfg, p, wait=True)
                                action = "restarted"

                            if cfg.tunnel.mode == "quick" and new_tun.state == "connected" and new_tun.public_url:
                                new_url = new_tun.public_url
                                _update_watchdog_state(
                                    p,
                                    lambda st: st.metadata.__setitem__("last_public_url", new_url),
                                )
                                if new_url != previous_public_url and (tunnel_only or previous_public_url is not None):
                                    _append_log(p, f"Quick Tunnel recovered with new invite URL: {new_url}")
                                    safe_body = redact(
                                        f"Tunnel reconnected. New Quick Tunnel URL: {new_url}",
                                        secrets,
                                    )
                                    send_notification(
                                        redact("FoundryVTT New Invite URL", secrets),
                                        safe_body,
                                        urgency="normal",
                                    )
                        except FoundryError as exc:
                            err_msg = redact(f"{incident}; restart failed: {exc}", secrets)

                            def _mark_restart_failed(st: WatchdogState) -> None:
                                st.active_incident = err_msg
                                st.last_incident = err_msg
                                st.last_incident_at = now
                                st.last_incident_resolved_at = None
                                st.healthy_streak = 0

                            _update_watchdog_state(p, _mark_restart_failed)
                            _append_log(p, f"Restart failed: {exc}")
                            action = "restart_failed"
                else:
                    exhausted_msg = redact(f"{incident} (max restarts {cfg.watchdog.max_restarts} exhausted)", secrets)
                    should_escalate_now = False

                    def _mark_exhausted(st: WatchdogState) -> None:
                        nonlocal should_escalate_now
                        if st.desired_state != "running":
                            should_escalate_now = False
                            return
                        if st.active_incident != exhausted_msg or st.last_incident_at is None:
                            st.last_incident_at = now
                        st.active_incident = exhausted_msg
                        st.last_incident = exhausted_msg
                        st.last_incident_resolved_at = None
                        st.healthy_streak = 0
                        st.last_check_at = now
                        if not st.metadata.get("escalated"):
                            st.metadata["escalated"] = True
                            should_escalate_now = True

                    wstate = _update_watchdog_state(p, _mark_exhausted)
                    if should_escalate_now:
                        _append_log(p, exhausted_msg)
                        send_notification(
                            "FoundryVTT Watchdog Alert",
                            exhausted_msg,
                            urgency="critical",
                            open_agent=True,
                        )
                        astate = load_agent_state(p)
                        escalation_on = bool(astate.escalation_enabled or cfg.agent.escalation_enabled)
                        if escalation_on and load_watchdog_state(p).desired_state == "running":
                            action = "escalated"
                            try:
                                doctor = run_doctor(cfg, p).model_dump()
                                diag_ctx = {
                                    "incident": exhausted_msg,
                                    "server": srv.model_dump(),
                                    "tunnel": tun.model_dump(),
                                    "doctor": doctor,
                                    "server_logs": get_container_logs(cfg.server.container_name, tail=60, secrets=secrets),
                                    "tunnel_logs": (
                                        get_container_logs(cfg.server.tunnel_container_name, tail=40, secrets=secrets)
                                        if cfg.tunnel.mode != "none"
                                        else ""
                                    ),
                                }
                                diag = agent_diagnose(cfg, p, reason=exhausted_msg, context=diag_ctx)
                                summary = redact(str(diag.get("summary") or "Diagnosis saved."), secrets)
                                _append_log(p, f"Agent diagnosis completed: {summary[:200]}")
                                send_notification(
                                    "FoundryVTT Gemini Diagnosis",
                                    summary[:240],
                                    urgency="normal",
                                    open_agent=True,
                                )
                            except AgentError as exc:
                                _append_log(p, f"Agent escalation failed: {exc}")
                        else:
                            action = "exhausted"
                    else:
                        action = "exhausted" if wstate.desired_state == "running" else "aborted"
    else:
        action = "idle_stopped"
        if wstate.active_incident is not None or wstate.healthy_streak != 0 or wstate.idle_since is not None:
            def _clear_stopped(st: WatchdogState) -> None:
                if st.desired_state == "stopped":
                    st.active_incident = None
                    st.healthy_streak = 0
                    st.idle_since = None

            wstate = _update_watchdog_state(p, _clear_stopped)

    status_payload = refresh_status(cfg, p, probe_health=True)
    return {
        "action": action,
        "incident": incident,
        "restart_count": wstate.restart_count,
        "overall": status_payload.overall,
    }


def run_watchdog_loop(
    cfg: AppConfig | None = None,
    paths: FoundryPaths | None = None,
    *,
    max_iterations: int | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    wall_clock_fn: Callable[[], float] = time.time,
    mono_clock_fn: Callable[[], float] = time.monotonic,
) -> None:
    """Run the watchdog supervision loop in the current process with single-instance lock & signal handling."""
    p = paths or get_paths()
    p.ensure_dirs()
    config = cfg or load_config(p)

    try:
        lock_ctx = file_lock(p.watchdog_instance_lock_file, blocking=False, reentrant=False)
        lock_ctx.__enter__()
    except BlockingIOError as exc:
        raise WatchdogError("Another foundryctl watchdog instance is already running.") from exc

    stop_requested = False

    def _handle_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    prev_term = signal.signal(signal.SIGTERM, _handle_signal)
    prev_int = signal.signal(signal.SIGINT, _handle_signal)

    atomic_write_text(p.watchdog_pid_file, f"{os.getpid()}\n", mode=0o600)
    init_wall = float(wall_clock_fn())
    init_mono = float(mono_clock_fn())
    init_boot_id = _read_boot_id()

    def _seed_clocks(st: WatchdogState) -> None:
        st.metadata["last_tick_wall"] = init_wall
        st.metadata["last_tick_mono"] = init_mono
        st.metadata.pop("wake_grace_until_mono", None)
        if init_boot_id is not None:
            st.metadata["boot_id"] = init_boot_id

    _update_watchdog_state(p, _seed_clocks)
    _append_log(p, f"Watchdog started (pid={os.getpid()}, interval={config.watchdog.interval_seconds}s).")

    iterations = 0
    try:
        while not stop_requested:
            config = load_config(p)
            tick_result: dict[str, Any] | None = None
            try:
                tick_result = watchdog_tick(
                    config,
                    p,
                    sleep_fn=sleep_fn,
                    stop_check=lambda: stop_requested,
                    wall_clock_fn=wall_clock_fn,
                    mono_clock_fn=mono_clock_fn,
                )
            except Exception as exc:
                _append_log(p, f"Watchdog tick error: {exc}")
            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                break
            sleep_interval = (
                max(config.watchdog.interval_seconds, 60)
                if isinstance(tick_result, dict) and tick_result.get("action") == "idle_stopped"
                else config.watchdog.interval_seconds
            )
            remaining = float(sleep_interval)
            while remaining > 0 and not stop_requested:
                step = min(1.0, remaining)
                sleep_fn(step)
                remaining -= step
    finally:
        _append_log(p, f"Watchdog stopping (pid={os.getpid()}).")
        try:
            if p.watchdog_pid_file.exists():
                recorded = p.watchdog_pid_file.read_text(encoding="utf-8").strip()
                if recorded == str(os.getpid()):
                    p.watchdog_pid_file.unlink(missing_ok=True)
        except OSError:
            pass
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)
        lock_ctx.__exit__(None, None, None)


def _systemd_escape(value: str) -> str:
    if "\n" in value or "\r" in value:
        raise WatchdogError("Control characters (CR/LF) are not allowed in systemd unit values.")
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")


def _resolve_watchdog_exec_start() -> str:
    foundryctl_bin = shutil.which("foundryctl")
    if not foundryctl_bin:
        candidate = Path(sys.executable).with_name("foundryctl")
        if candidate.exists():
            foundryctl_bin = str(candidate)
    if foundryctl_bin:
        abs_bin = os.path.abspath(foundryctl_bin)
        return f'"{_systemd_escape(abs_bin)}" watchdog run'
    abs_py = os.path.abspath(sys.executable)
    return f'"{_systemd_escape(abs_py)}" -m foundryctl.watchdog'


def _render_systemd_unit_content() -> str:
    exec_start = _resolve_watchdog_exec_start()
    env_lines: list[str] = []
    for var in ("PATH", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
        val = os.environ.get(var)
        if val:
            env_lines.append(f'Environment="{var}={_systemd_escape(val)}"')
    lines = [
        "[Unit]",
        "Description=foundryctl FoundryVTT Watchdog",
        "After=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"ExecStart={exec_start}",
        "Restart=on-failure",
        "RestartSec=5",
        *env_lines,
        "StandardOutput=journal",
        "StandardError=journal",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def start_watchdog(
    cfg: AppConfig,
    paths: FoundryPaths | None = None,
    *,
    prefer_systemd: bool = True,
) -> WatchdogStatus:
    """Start the background watchdog daemon via a persistent systemd --user unit or detached subprocess."""
    p = paths or get_paths()
    p.ensure_dirs()
    current = get_watchdog_status(cfg, p)
    if current.running or _is_instance_lock_held(p):
        return current

    run_cmd = [sys.executable, "-m", "foundryctl.watchdog"]

    systemctl = shutil.which("systemctl") if prefer_systemd else None
    if systemctl:
        unit_file = p.systemd_user_unit_file
        try:
            atomic_write_text(unit_file, _render_systemd_unit_content(), mode=0o644)
            reload_proc = subprocess.run(
                [systemctl, "--user", "daemon-reload"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if reload_proc.returncode == 0:
                start_proc = subprocess.run(
                    [systemctl, "--user", "start", SYSTEMD_UNIT_NAME],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                if start_proc.returncode == 0:
                    _update_watchdog_state(p, lambda st: setattr(st, "managed_by", "systemd-user"))
                    for _ in range(15):
                        st = get_watchdog_status(cfg, p)
                        if st.running:
                            return st
                        time.sleep(0.1)
                    raise WatchdogError(
                        f"systemd unit {SYSTEMD_UNIT_NAME} was started but did not report running."
                    )
        except (OSError, subprocess.TimeoutExpired):
            pass

    # Clean detached subprocess fallback
    try:
        log_fd = os.open(
            str(p.watchdog_log_file),
            os.O_WRONLY | os.O_CREAT | os.O_APPEND,
            0o600,
        )
        try:
            os.fchmod(log_fd, 0o600)
        except OSError:
            pass
        log_handle = os.fdopen(log_fd, "a", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                run_cmd,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=log_handle,
            )
        finally:
            log_handle.close()
    except OSError as exc:
        raise WatchdogError(f"Failed to start watchdog process: {exc}") from exc

    atomic_write_text(p.watchdog_pid_file, f"{proc.pid}\n", mode=0o600)
    _update_watchdog_state(p, lambda st: setattr(st, "managed_by", "pid"))

    # Verify process didn't exit immediately on startup
    for _ in range(10):
        rc = proc.poll() if hasattr(proc, "poll") else None
        if rc is not None:
            p.watchdog_pid_file.unlink(missing_ok=True)
            _update_watchdog_state(p, lambda st: setattr(st, "managed_by", "none"))
            raise WatchdogError(f"Watchdog process exited immediately with code {rc}.")
        st = get_watchdog_status(cfg, p)
        if st.running:
            return st
        time.sleep(0.05)

    final_st = get_watchdog_status(cfg, p)
    if not final_st.running:
        raise WatchdogError("Watchdog failed to reach running state after launch.")
    return final_st


def stop_watchdog(cfg: AppConfig, paths: FoundryPaths | None = None) -> dict[str, Any]:
    """Stop the running watchdog daemon cleanly."""
    p = paths or get_paths()
    wstate = load_watchdog_state(p)
    stopped = False

    if wstate.managed_by in {"systemd-user", "systemd"}:
        systemctl = shutil.which("systemctl")
        if systemctl:
            proc = subprocess.run(
                [systemctl, "--user", "stop", SYSTEMD_UNIT_NAME],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0:
                stopped = True

    pid = read_watchdog_pid(p)
    if pid is not None:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and is_pid_alive(pid, expected_cmdline_substrings=WATCHDOG_CMDLINE_HINTS):
            time.sleep(0.1)
        if is_pid_alive(pid, expected_cmdline_substrings=WATCHDOG_CMDLINE_HINTS):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        stopped = True

    p.watchdog_pid_file.unlink(missing_ok=True)
    _update_watchdog_state(p, lambda st: setattr(st, "managed_by", "none"))
    return {"stopped": stopped, "running": False}


if __name__ == "__main__":
    run_watchdog_loop()
