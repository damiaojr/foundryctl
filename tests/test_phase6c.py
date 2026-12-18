"""Tests for Phase 6C: power safety, idle auto-stop, container telemetry, session check, named tunnel setup, and asset audit."""

from __future__ import annotations

import json
import os
import ssl
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from foundryctl.assets import audit_assets
from foundryctl.cli import app
from foundryctl.cli.common import render_status_human
from foundryctl.cli.session import probe_public_url
from foundryctl.config import load_config
from foundryctl.models import (
    AppConfig,
    DoctorCheck,
    DoctorReport,
    ServerStatus,
    StatusPayload,
    TunnelStatus,
    WatchdogConfig,
)
from foundryctl.paths import FoundryPaths
from foundryctl.podman import HealthProbeResult, get_container_stats, get_server_status
from foundryctl.secrets import load_secrets
from foundryctl.status import _should_skip_state_write, refresh_status
from foundryctl.watchdog import load_watchdog_state, read_power_status, set_desired_state, watchdog_tick

runner = CliRunner()


def _fake_completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["podman"], returncode=returncode, stdout=stdout, stderr=stderr)


# --- 1. Power Status, Low-Battery Protection & Idle Auto-Stop ---


def test_watchdog_config_phase6c_validation() -> None:
    cfg = WatchdogConfig(idle_stop_minutes=45, idle_stop_backup=False, low_battery_percent=20)
    assert cfg.idle_stop_minutes == 45
    assert cfg.idle_stop_backup is False
    assert cfg.low_battery_percent == 20

    with pytest.raises(ValidationError):
        WatchdogConfig(idle_stop_minutes=2000)
    with pytest.raises(ValidationError):
        WatchdogConfig(low_battery_percent=95)


def test_read_power_status_sysfs_scenarios(tmp_path: Path) -> None:
    # Desktop / missing directory
    empty = read_power_status(tmp_path / "does_not_exist")
    assert empty == {"on_ac": None, "battery_percent": None, "battery_status": None, "discharging": False}

    # Discharging laptop battery
    sysfs = tmp_path / "power_discharging"
    (sysfs / "BAT0").mkdir(parents=True)
    (sysfs / "ADP1").mkdir(parents=True)
    (sysfs / "BAT0" / "capacity").write_text("12\n", encoding="utf-8")
    (sysfs / "BAT0" / "status").write_text("Discharging\n", encoding="utf-8")
    (sysfs / "ADP1" / "online").write_text("0\n", encoding="utf-8")

    st = read_power_status(sysfs)
    assert st == {"on_ac": False, "battery_percent": 12, "battery_status": "Discharging", "discharging": True}

    # Charging on AC (using AC0 naming)
    sysfs_ac = tmp_path / "power_ac"
    (sysfs_ac / "BAT0").mkdir(parents=True)
    (sysfs_ac / "AC0").mkdir(parents=True)
    (sysfs_ac / "BAT0" / "capacity").write_text("12\n", encoding="utf-8")
    (sysfs_ac / "BAT0" / "status").write_text("Charging\n", encoding="utf-8")
    (sysfs_ac / "AC0" / "online").write_text("1\n", encoding="utf-8")

    st_ac = read_power_status(sysfs_ac)
    assert st_ac == {"on_ac": True, "battery_percent": 12, "battery_status": "Charging", "discharging": False}


def test_watchdog_low_battery_stop(
    isolated_xdg: FoundryPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AppConfig()
    cfg.tunnel.mode = "none"
    cfg.watchdog.low_battery_percent = 15
    set_desired_state("running", isolated_xdg)

    sysfs = tmp_path / "power_low"
    (sysfs / "BAT0").mkdir(parents=True)
    (sysfs / "ADP1").mkdir(parents=True)
    (sysfs / "BAT0" / "capacity").write_text("12\n", encoding="utf-8")
    (sysfs / "BAT0" / "status").write_text("Discharging\n", encoding="utf-8")
    (sysfs / "ADP1" / "online").write_text("0\n", encoding="utf-8")

    stop_calls: list[str] = []
    notifications: list[tuple[str, str, str]] = []

    running_srv = ServerStatus(state="running", healthy=True, active_world="faerun", active_users=2, uptime_seconds=120)
    stopped_srv = ServerStatus(state="stopped", healthy=False)
    disabled_tun = TunnelStatus(enabled=False, mode="none", state="stopped")

    monkeypatch.setattr("foundryctl.watchdog.get_server_status", lambda c, probe_health=True: running_srv)
    monkeypatch.setattr("foundryctl.watchdog.get_tunnel_status", lambda c, secrets=None: disabled_tun)
    monkeypatch.setattr("foundryctl.watchdog.stop_stack", lambda c, p: stop_calls.append("stopped") or {"stopped": True})
    monkeypatch.setattr(
        "foundryctl.watchdog.send_notification",
        lambda h, d, urgency="normal", open_agent=False: notifications.append((h, d, urgency)) or True,
    )
    monkeypatch.setattr("foundryctl.status.get_server_status", lambda c, probe_health=False: stopped_srv)
    monkeypatch.setattr("foundryctl.status.get_tunnel_status", lambda c, secrets=None: disabled_tun)

    res = watchdog_tick(
        cfg,
        isolated_xdg,
        wall_clock_fn=lambda: 1_700_000_000.0,
        mono_clock_fn=lambda: 100.0,
        power_sysfs_root=sysfs,
    )

    assert res["action"] == "low_battery_stop"
    assert stop_calls == ["stopped"]
    assert any("Low battery (12%) — stopping FoundryVTT cleanly" in desc for _, desc, _ in notifications)
    wstate = load_watchdog_state(isolated_xdg)
    assert wstate.desired_state == "stopped"
    assert wstate.active_incident is None
    assert wstate.idle_since is None
    log_text = isolated_xdg.watchdog_log_file.read_text(encoding="utf-8")
    assert "Low battery (12%) — stopping FoundryVTT cleanly" in log_text


def test_watchdog_low_battery_ignored_when_charging(
    isolated_xdg: FoundryPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AppConfig()
    cfg.tunnel.mode = "none"
    cfg.watchdog.low_battery_percent = 15
    set_desired_state("running", isolated_xdg)

    sysfs = tmp_path / "power_charging"
    (sysfs / "BAT0").mkdir(parents=True)
    (sysfs / "BAT0" / "capacity").write_text("10\n", encoding="utf-8")
    (sysfs / "BAT0" / "status").write_text("Charging\n", encoding="utf-8")

    running_srv = ServerStatus(state="running", healthy=True, active_users=1, uptime_seconds=120)
    disabled_tun = TunnelStatus(enabled=False, mode="none", state="stopped")
    monkeypatch.setattr("foundryctl.watchdog.get_server_status", lambda c, probe_health=True: running_srv)
    monkeypatch.setattr("foundryctl.watchdog.get_tunnel_status", lambda c, secrets=None: disabled_tun)
    monkeypatch.setattr("foundryctl.status.get_server_status", lambda c, probe_health=True: running_srv)
    monkeypatch.setattr("foundryctl.status.get_tunnel_status", lambda c, secrets=None: disabled_tun)

    res = watchdog_tick(cfg, isolated_xdg, wall_clock_fn=lambda: 1_700_000_000.0, mono_clock_fn=lambda: 10.0, power_sysfs_root=sysfs)
    assert res["action"] == "healthy"
    assert load_watchdog_state(isolated_xdg).desired_state == "running"


def test_watchdog_idle_auto_stop_and_world_only_backup(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AppConfig()
    cfg.tunnel.mode = "none"
    cfg.watchdog.idle_stop_minutes = 30
    cfg.watchdog.idle_stop_backup = True
    set_desired_state("running", isolated_xdg)

    current_users: dict[str, int | None] = {"val": 0}
    stop_calls: list[str] = []
    backup_calls: list[dict[str, Any]] = []
    notifications: list[tuple[str, str]] = []
    disabled_tun = TunnelStatus(enabled=False, mode="none", state="stopped")

    def fake_srv(c: AppConfig, probe_health: bool = True) -> ServerStatus:
        if stop_calls:
            return ServerStatus(state="stopped", healthy=False)
        return ServerStatus(
            state="running",
            healthy=True,
            active_world="faerun",
            active_users=current_users["val"],
            uptime_seconds=600,
        )

    monkeypatch.setattr("foundryctl.watchdog.get_server_status", fake_srv)
    monkeypatch.setattr("foundryctl.watchdog.get_tunnel_status", lambda c, secrets=None: disabled_tun)
    monkeypatch.setattr("foundryctl.status.get_server_status", fake_srv)
    monkeypatch.setattr("foundryctl.status.get_tunnel_status", lambda c, secrets=None: disabled_tun)
    monkeypatch.setattr("foundryctl.watchdog.stop_stack", lambda c, p: stop_calls.append("stopped") or {"stopped": True})
    monkeypatch.setattr(
        "foundryctl.watchdog.send_notification",
        lambda h, d, urgency="normal", open_agent=False: notifications.append((h, d)) or True,
    )
    monkeypatch.setattr(
        "foundryctl.backups.create_backup",
        lambda c, p, **kw: backup_calls.append(kw) or (None, []),
    )

    # Tick 1: starts idle timer
    t0 = 1_700_000_000.0
    r1 = watchdog_tick(cfg, isolated_xdg, wall_clock_fn=lambda: t0, mono_clock_fn=lambda: 100.0)
    assert r1["action"] == "healthy"
    assert load_watchdog_state(isolated_xdg).idle_since is not None

    # Tick 2: player connects -> clears idle_since
    current_users["val"] = 2
    r2 = watchdog_tick(cfg, isolated_xdg, wall_clock_fn=lambda: t0 + 600, mono_clock_fn=lambda: 700.0)
    assert r2["action"] == "healthy"
    assert load_watchdog_state(isolated_xdg).idle_since is None

    # Tick 3: 0 players again -> starts fresh idle_since at t0 + 1000
    current_users["val"] = 0
    r3 = watchdog_tick(cfg, isolated_xdg, wall_clock_fn=lambda: t0 + 1000, mono_clock_fn=lambda: 1100.0)
    assert r3["action"] == "healthy"
    assert load_watchdog_state(isolated_xdg).idle_since is not None

    # Tick 4: 30 minutes elapsed -> triggers idle_auto_stop + world-only backup
    r4 = watchdog_tick(cfg, isolated_xdg, wall_clock_fn=lambda: t0 + 1000 + 1800, mono_clock_fn=lambda: 2900.0)
    assert r4["action"] == "idle_auto_stop"
    assert stop_calls == ["stopped"]
    assert len(backup_calls) == 1
    assert backup_calls[0]["label"] == "idle-autostop"
    assert backup_calls[0]["world_only"] is True
    assert notifications
    final_state = load_watchdog_state(isolated_xdg)
    assert final_state.desired_state == "stopped"
    assert final_state.idle_since is None


def test_watchdog_idle_auto_stop_backup_failure_is_best_effort(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AppConfig()
    cfg.tunnel.mode = "none"
    cfg.watchdog.idle_stop_minutes = 1
    cfg.watchdog.idle_stop_backup = True
    set_desired_state("running", isolated_xdg)

    disabled_tun = TunnelStatus(enabled=False, mode="none", state="stopped")
    running_srv = ServerStatus(state="running", healthy=True, active_users=0, uptime_seconds=300)
    stopped_srv = ServerStatus(state="stopped", healthy=False)
    stop_calls: list[str] = []

    monkeypatch.setattr("foundryctl.watchdog.get_server_status", lambda c, probe_health=True: running_srv)
    monkeypatch.setattr("foundryctl.watchdog.get_tunnel_status", lambda c, secrets=None: disabled_tun)
    monkeypatch.setattr(
        "foundryctl.status.get_server_status",
        lambda c, probe_health=True: stopped_srv if stop_calls else running_srv,
    )
    monkeypatch.setattr("foundryctl.status.get_tunnel_status", lambda c, secrets=None: disabled_tun)
    monkeypatch.setattr("foundryctl.watchdog.stop_stack", lambda c, p: stop_calls.append("stopped") or {"stopped": True})
    monkeypatch.setattr("foundryctl.watchdog.send_notification", lambda *a, **kw: True)
    monkeypatch.setattr(
        "foundryctl.backups.create_backup",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("simulated backup disk full")),
    )

    t0 = 1_700_000_000.0
    watchdog_tick(cfg, isolated_xdg, wall_clock_fn=lambda: t0, mono_clock_fn=lambda: 10.0)
    res = watchdog_tick(cfg, isolated_xdg, wall_clock_fn=lambda: t0 + 65, mono_clock_fn=lambda: 75.0)
    assert res["action"] == "idle_auto_stop"
    assert stop_calls == ["stopped"]
    assert "simulated backup disk full" in isolated_xdg.watchdog_log_file.read_text(encoding="utf-8")


# --- 2. Container Resource Telemetry ---


def test_get_container_stats_parsing_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)

    # Lowercase Podman JSON format (MiB / GiB)
    monkeypatch.setattr(
        "foundryctl.podman._run_podman",
        lambda args, **kw: _fake_completed(
            stdout=json.dumps([{"mem_usage": "412MiB / 1.5GiB", "cpu_percent": "3.45%"}])
        ),
    )
    st = get_container_stats("foundryctl-server")
    assert st["memory_mb"] == 412.0
    assert st["memory_limit_mb"] == 1536.0
    assert st["cpu_percent"] == 3.45

    # Uppercase keys + SI/IEC mixed units (KiB / GB)
    monkeypatch.setattr(
        "foundryctl.podman._run_podman",
        lambda args, **kw: _fake_completed(
            stdout=json.dumps({"MemUsage": "512KiB / 2GB", "CPU": "12.50%"})
        ),
    )
    st2 = get_container_stats("foundryctl-server")
    assert st2["memory_mb"] == 0.5
    assert st2["memory_limit_mb"] == round(2_000_000_000 / (1024 * 1024), 2)
    assert st2["cpu_percent"] == 12.5

    # Error / malformed JSON gracefully returns None values
    monkeypatch.setattr("foundryctl.podman._run_podman", lambda args, **kw: _fake_completed(stdout="{bad", returncode=0))
    st3 = get_container_stats("foundryctl-server")
    assert st3 == {"memory_mb": None, "memory_limit_mb": None, "cpu_percent": None}


def test_get_server_status_telemetry_only_on_probe_health(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = AppConfig()
    stats_calls: list[str] = []
    monkeypatch.setattr(
        "foundryctl.podman.inspect_container",
        lambda name: {"State": {"Status": "running", "Running": True, "StartedAt": "2026-01-01T00:00:00Z"}},
    )
    monkeypatch.setattr(
        "foundryctl.podman.probe_http_health",
        lambda host, port: HealthProbeResult(healthy=True, world="faerun", users=1, version="12.331"),
    )
    monkeypatch.setattr(
        "foundryctl.podman.get_container_stats",
        lambda name: stats_calls.append(name) or {"memory_mb": 512.0, "memory_limit_mb": 1536.0, "cpu_percent": 2.1},
    )

    srv_no_probe = get_server_status(cfg, probe_health=False)
    assert stats_calls == []
    assert srv_no_probe.memory_mb is None

    srv_probed = get_server_status(cfg, probe_health=True)
    assert stats_calls == [cfg.server.container_name]
    assert srv_probed.memory_mb == 512.0
    assert srv_probed.memory_limit_mb == 1536.0
    assert srv_probed.cpu_percent == 2.1


def test_state_json_jitter_suppression_for_telemetry(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_payload = StatusPayload(
        updated_at="2026-12-18T20:00:00Z",
        overall="running",
        server=ServerStatus(
            state="running",
            healthy=True,
            uptime_seconds=100,
            memory_mb=410.0,
            memory_limit_mb=1536.0,
            cpu_percent=1.2,
        ),
        tunnel=TunnelStatus(enabled=False, mode="none", state="stopped"),
    ).model_dump()

    jittered_payload = StatusPayload(
        updated_at="2026-12-18T20:00:08Z",
        overall="running",
        server=ServerStatus(
            state="running",
            healthy=True,
            uptime_seconds=108,
            memory_mb=425.5,
            memory_limit_mb=1536.0,
            cpu_percent=6.8,
        ),
        tunnel=TunnelStatus(enabled=False, mode="none", state="stopped"),
    ).model_dump()

    # Within 15s window: telemetry jitter should NOT trigger a disk write
    assert _should_skip_state_write(base_payload, jittered_payload) is True

    # Beyond 15s window: write IS triggered
    later_payload = {**jittered_payload, "updated_at": "2026-12-18T20:00:20Z"}
    assert _should_skip_state_write(base_payload, later_payload) is False

    # End-to-end refresh_status check
    cfg = AppConfig()
    cfg.tunnel.mode = "none"
    seq = iter(
        [
            ServerStatus(state="running", healthy=True, uptime_seconds=100, memory_mb=400.0, memory_limit_mb=1536.0, cpu_percent=1.0),
            ServerStatus(state="running", healthy=True, uptime_seconds=104, memory_mb=430.0, memory_limit_mb=1536.0, cpu_percent=4.5),
        ]
    )
    times = iter(["2026-12-18T20:00:00Z", "2026-12-18T20:00:04Z"])
    monkeypatch.setattr("foundryctl.status.get_server_status", lambda c, probe_health=True: next(seq))
    monkeypatch.setattr("foundryctl.status.get_tunnel_status", lambda c, secrets=None: TunnelStatus(enabled=False, mode="none", state="stopped"))
    monkeypatch.setattr("foundryctl.status.utc_now_iso", lambda: next(times))

    refresh_status(cfg, isolated_xdg, probe_health=True, write_state=True)
    first_raw = isolated_xdg.state_file.read_text(encoding="utf-8")
    refresh_status(cfg, isolated_xdg, probe_health=True, write_state=True)
    second_raw = isolated_xdg.state_file.read_text(encoding="utf-8")
    assert first_raw == second_raw


def test_render_status_human_highlights_high_memory(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    from rich.console import Console

    capture_console = Console(record=True, width=160)
    monkeypatch.setattr("foundryctl.cli.common.console", capture_console)

    payload = StatusPayload(
        updated_at="2026-12-18T20:00:00Z",
        overall="running",
        server=ServerStatus(
            state="running",
            healthy=True,
            memory_mb=1400.0,
            memory_limit_mb=1536.0,
            cpu_percent=7.4,
        ),
        tunnel=TunnelStatus(enabled=False, mode="none", state="stopped"),
    )
    render_status_human(payload)
    out = capture_console.export_text()
    assert "1400/1536 MiB" in out
    assert "HIGH" in out
    assert "cpu=7.4%" in out


# --- 3. External Pre-Game Smoke Test (`foundryctl session check`) ---


def test_probe_public_url_https_and_ws(monkeypatch: pytest.MonkeyPatch) -> None:
    # Rejects non-https URL
    bad_scheme = probe_public_url("http://vtt.example.com")
    assert bad_scheme["ok"] is False
    assert "https://" in (bad_scheme["error"] or "")

    # Mock HTTPSConnection for GET /api/status (200) + WS Upgrade (101)
    requests_seen: list[tuple[str, str, dict[str, str]]] = []

    class FakeResp:
        def __init__(self, status: int) -> None:
            self.status = status

        def read(self, _n: int = -1) -> bytes:
            return b'{"active": true}'

    class FakeHTTPSConnection:
        def __init__(self, host: str, port: int = 443, timeout: float = 8.0, context: Any = None) -> None:
            self.host = host
            self.port = port
            self.timeout = timeout
            self._last_path = ""

        def request(self, method: str, url: str, headers: dict[str, str] | None = None) -> None:
            self._last_path = url
            requests_seen.append((method, url, headers or {}))

        def getresponse(self) -> FakeResp:
            if self._last_path == "/api/status":
                return FakeResp(200)
            return FakeResp(101)

        def close(self) -> None:
            pass

    monkeypatch.setattr("foundryctl.cli.session.http.client.HTTPSConnection", FakeHTTPSConnection)
    ok_res = probe_public_url("https://vtt.example.com", timeout=8.0)
    assert ok_res == {"ok": True, "http_status": 200, "ws_status": 101, "ws_reachable": True, "error": None}
    assert requests_seen[0][1] == "/api/status"
    assert requests_seen[1][1].startswith("/socket.io/")
    assert requests_seen[1][2]["Upgrade"] == "websocket"

    # TLS error fails cleanly
    class FailingHTTPSConnection(FakeHTTPSConnection):
        def request(self, method: str, url: str, headers: dict[str, str] | None = None) -> None:
            raise ssl.SSLError("certificate verify failed")

    monkeypatch.setattr("foundryctl.cli.session.http.client.HTTPSConnection", FailingHTTPSConnection)
    fail_res = probe_public_url("https://vtt.example.com", timeout=8.0)
    assert fail_res["ok"] is False
    assert "certificate verify failed" in (fail_res["error"] or "")


def test_session_check_cli_ready_and_setup_screen_warning(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. All checks ready
    monkeypatch.setattr(
        "foundryctl.cli.session.get_server_status",
        lambda cfg, probe_health=True: ServerStatus(
            state="running",
            healthy=True,
            active_world="curse-of-strahd",
            active_users=0,
            foundry_version="12.331",
            memory_mb=420.0,
            memory_limit_mb=1536.0,
            cpu_percent=1.8,
        ),
    )
    monkeypatch.setattr(
        "foundryctl.cli.session.get_tunnel_status",
        lambda cfg, secrets=None: TunnelStatus(
            enabled=True,
            mode="quick",
            state="connected",
            public_url="https://cool-table.trycloudflare.com",
        ),
    )
    monkeypatch.setattr(
        "foundryctl.cli.session.probe_public_url",
        lambda url, timeout=8.0: {"ok": True, "http_status": 200, "ws_status": 101, "ws_reachable": True, "error": None},
    )
    monkeypatch.setattr(
        "foundryctl.cli.session.read_power_status",
        lambda: {"on_ac": True, "battery_percent": 95, "battery_status": "Charging", "discharging": False},
    )

    res = runner.invoke(app, ["session", "check", "--json"])
    assert res.exit_code == 0, res.stdout
    data = json.loads(res.stdout)
    assert data["ok"] is True
    assert data["ready_for_players"] is True
    assert data["active_world"] == "curse-of-strahd"
    assert data["invite_url"] == "https://cool-table.trycloudflare.com"
    assert {c["name"]: c["status"] for c in data["checks"]} == {
        "server_health": "ok",
        "active_world": "ok",
        "public_url": "ok",
        "power": "ok",
        "resources": "ok",
    }

    # 2. Setup screen warning (active_world=None) + high memory warning
    monkeypatch.setattr(
        "foundryctl.cli.session.get_server_status",
        lambda cfg, probe_health=True: ServerStatus(
            state="running",
            healthy=True,
            active_world=None,
            memory_mb=1400.0,
            memory_limit_mb=1536.0,
        ),
    )
    res_warn = runner.invoke(app, ["session", "check", "--json"])
    assert res_warn.exit_code == 0, res_warn.stdout
    data_warn = json.loads(res_warn.stdout)
    assert data_warn["ok"] is True
    assert data_warn["ready_for_players"] is False
    checks_map = {c["name"]: c for c in data_warn["checks"]}
    assert checks_map["active_world"]["status"] == "warn"
    assert "Setup screen" in checks_map["active_world"]["message"]
    assert checks_map["resources"]["status"] == "warn"


# --- 4. Guided Named Tunnel Setup (`foundryctl tunnel setup-named`) ---


def test_tunnel_setup_named_non_interactive_and_validation(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("foundryctl.cli.server.is_interactive_tty", lambda: False)
    monkeypatch.setattr(
        "foundryctl.cli.server.run_doctor",
        lambda cfg, paths: DoctorReport(
            ok=True,
            checked_at="2026-12-18T20:00:00Z",
            checks=[DoctorCheck(name="tunnel", status="ok", message="Named tunnel OK.")],
        ),
    )

    # Rejects non-TTY without both --hostname and --token-stdin
    res_missing = runner.invoke(app, ["tunnel", "setup-named", "--json"])
    assert res_missing.exit_code != 0
    assert json.loads(res_missing.stdout)["ok"] is False

    # Rejects invalid hostname
    res_bad_host = runner.invoke(
        app,
        ["tunnel", "setup-named", "--hostname", "-bad host!", "--token-stdin", "--json"],
        input="valid-token-value\n",
    )
    assert res_bad_host.exit_code != 0
    assert json.loads(res_bad_host.stdout)["ok"] is False

    # Rejects empty token
    res_empty_tok = runner.invoke(
        app,
        ["tunnel", "setup-named", "--hostname", "vtt.example.com", "--token-stdin", "--json"],
        input="   \n",
    )
    assert res_empty_tok.exit_code != 0

    # Succeeds cleanly with valid FQDN + stdin token
    secret_token = "eyJhIjoiMTIzNDU2Nzg5MCIsInQiOiJhYmNkZWYiLCJzIjoic2VjcmV0In0="
    res_ok = runner.invoke(
        app,
        ["tunnel", "setup-named", "--hostname", "https://vtt.example.com/", "--token-stdin", "--json"],
        input=secret_token + "\n",
    )
    assert res_ok.exit_code == 0, res_ok.stdout
    assert secret_token not in res_ok.stdout
    payload = json.loads(res_ok.stdout)
    assert payload["ok"] is True
    assert payload["mode"] == "named"
    assert payload["hostname"] == "vtt.example.com"
    assert payload["public_url"] == "https://vtt.example.com"
    assert payload["token_stored"] is True
    assert payload["doctor"]["ok"] is True
    assert payload["next_steps"]

    # Verify config.toml & secrets.env permissions (0600)
    saved_cfg = load_config(isolated_xdg)
    assert saved_cfg.tunnel.mode == "named"
    assert saved_cfg.tunnel.hostname == "vtt.example.com"
    loaded_sec = load_secrets(isolated_xdg)
    assert loaded_sec["CLOUDFLARE_TUNNEL_TOKEN"] == secret_token
    mode = stat.S_IMODE(os.stat(isolated_xdg.secrets_file).st_mode)
    assert (mode & 0o077) == 0


# --- 5. Asset Bandwidth Audit (`audit_assets` & `foundryctl assets audit`) ---


def test_assets_audit_symlink_safety_and_sorting(
    isolated_xdg: FoundryPaths,
    tmp_path: Path,
) -> None:
    data_root = isolated_xdg.data_dir / "Data"
    (data_root / "maps").mkdir(parents=True)
    (data_root / "audio").mkdir(parents=True)
    (data_root / "video").mkdir(parents=True)

    # Create media files of known sizes
    (data_root / "maps" / "castle.png").write_bytes(b"a" * (5 * 1024 * 1024))       # 5 MiB (image)
    (data_root / "audio" / "boss-theme.wav").write_bytes(b"b" * (3 * 1024 * 1024)) # 3 MiB (audio)
    (data_root / "video" / "portal.mp4").write_bytes(b"c" * (8 * 1024 * 1024))     # 8 MiB (video)
    (data_root / "maps" / "token.webp").write_bytes(b"d" * (200 * 1024))           # 200 KiB (under min_mb)
    (data_root / "world.json").write_bytes(b"{}" * 500)                            # non-media

    # External huge files pointed to via file symlink and directory symlink (MUST be ignored!)
    external_dir = tmp_path / "external_media"
    external_dir.mkdir()
    huge_external = external_dir / "secret_huge.png"
    huge_external.write_bytes(b"x" * (12 * 1024 * 1024))
    os.symlink(huge_external, data_root / "maps" / "linked_huge.png")
    os.symlink(external_dir, data_root / "linked_dir")

    report = audit_assets(isolated_xdg, min_mb=2.0, top=2, upload_mbps=10.0)
    assert report["exists"] is True
    assert report["skipped_symlinks"] == 2
    assert report["oversized_count"] == 3
    assert len(report["oversized_files"]) == 2

    # Sorted largest-first: video/portal.mp4 (8 MiB), maps/castle.png (5 MiB)
    first, second = report["oversized_files"]
    assert first["path"] == "video/portal.mp4"
    assert first["category"] == "video"
    assert first["size_bytes"] == 8 * 1024 * 1024
    assert first["estimated_transfer_seconds"] == round((8 * 1024 * 1024 * 8.0) / 10_000_000.0, 2)
    assert second["path"] == "maps/castle.png"
    assert second["category"] == "images"

    # Symlinked external files never appear
    all_paths = [item["path"] for item in report["oversized_files"]]
    assert not any("linked" in p or "secret_huge" in p for p in all_paths)

    # Actionable tips include ffmpeg WebP, Opus, and S3 / R2 note
    tips_joined = "\n".join(report["tips"]).lower()
    assert "libwebp" in tips_joined
    assert "libopus" in tips_joined
    assert "cloudflare r2" in tips_joined

    # CLI JSON & human modes
    cli_json = runner.invoke(app, ["assets", "audit", "--min-mb", "2", "--top", "2", "--upload-mbps", "10", "--json"])
    assert cli_json.exit_code == 0, cli_json.stdout
    parsed = json.loads(cli_json.stdout)
    assert parsed["ok"] is True
    assert parsed["oversized_count"] == 3
    assert len(parsed["oversized_files"]) == 2

    cli_human = runner.invoke(app, ["assets", "audit", "--min-mb", "2", "--top", "5"])
    assert cli_human.exit_code == 0, cli_human.stdout
    assert "portal.mp4" in cli_human.stdout
    assert "Optimization Tips" in cli_human.stdout


# --- Phase 6C Review Fixes ---


def test_review_fix1_idle_auto_stop_dispatches_to_restic(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AppConfig()
    cfg.tunnel.mode = "none"
    cfg.backup.backend = "restic"
    cfg.backup.restic_repository = "/tmp/fake-restic-repo"
    cfg.watchdog.idle_stop_minutes = 5
    cfg.watchdog.idle_stop_backup = True
    set_desired_state("running", isolated_xdg)

    stop_calls: list[str] = []
    restic_backup_calls: list[dict[str, Any]] = []
    restic_prune_calls: list[str] = []
    disabled_tun = TunnelStatus(enabled=False, mode="none", state="stopped")
    running_srv = ServerStatus(state="running", healthy=True, active_users=0, uptime_seconds=600)
    stopped_srv = ServerStatus(state="stopped", healthy=False)

    monkeypatch.setattr("foundryctl.watchdog.get_server_status", lambda c, probe_health=True: running_srv)
    monkeypatch.setattr("foundryctl.watchdog.get_tunnel_status", lambda c, secrets=None: disabled_tun)
    monkeypatch.setattr(
        "foundryctl.status.get_server_status",
        lambda c, probe_health=True: stopped_srv if stop_calls else running_srv,
    )
    monkeypatch.setattr("foundryctl.status.get_tunnel_status", lambda c, secrets=None: disabled_tun)
    monkeypatch.setattr("foundryctl.watchdog.stop_stack", lambda c, p: stop_calls.append("stopped") or {"stopped": True})
    monkeypatch.setattr("foundryctl.watchdog.send_notification", lambda *a, **kw: True)
    monkeypatch.setattr(
        "foundryctl.restic_backend.restic_backup",
        lambda c, p, s, **kw: restic_backup_calls.append(kw),
    )
    monkeypatch.setattr(
        "foundryctl.restic_backend.restic_prune",
        lambda c, p, s: restic_prune_calls.append("pruned") or [],
    )

    t0 = 1_700_000_000.0
    watchdog_tick(cfg, isolated_xdg, wall_clock_fn=lambda: t0, mono_clock_fn=lambda: 10.0)
    res = watchdog_tick(cfg, isolated_xdg, wall_clock_fn=lambda: t0 + 305, mono_clock_fn=lambda: 315.0)
    assert res["action"] == "idle_auto_stop"
    assert stop_calls == ["stopped"]
    assert len(restic_backup_calls) == 1
    assert restic_backup_calls[0] == {"label": "idle-autostop", "world_only": True, "quiesce": False}
    assert restic_prune_calls == ["pruned"]


def test_review_fix2_power_status_ac_override_peripheral_scope_and_invalid_utf8(tmp_path: Path) -> None:
    # AC online=1 forces discharging=False even if BAT0 status lags as Discharging;
    # Peripheral device battery (scope=Device) is ignored completely.
    sysfs = tmp_path / "sysfs_mixed"
    (sysfs / "ADP1").mkdir(parents=True)
    (sysfs / "BAT0").mkdir(parents=True)
    (sysfs / "BAT_PEN").mkdir(parents=True)
    (sysfs / "ADP1" / "online").write_text("1\n", encoding="utf-8")
    (sysfs / "BAT0" / "scope").write_text("System\n", encoding="utf-8")
    (sysfs / "BAT0" / "capacity").write_text("80\n", encoding="utf-8")
    (sysfs / "BAT0" / "status").write_text("Discharging\n", encoding="utf-8")
    # Peripheral battery at 5% Discharging must be skipped
    (sysfs / "BAT_PEN" / "scope").write_text("Device\n", encoding="utf-8")
    (sysfs / "BAT_PEN" / "capacity").write_text("5\n", encoding="utf-8")
    (sysfs / "BAT_PEN" / "status").write_text("Discharging\n", encoding="utf-8")

    st = read_power_status(sysfs)
    assert st["on_ac"] is True
    assert st["battery_percent"] == 80
    assert st["discharging"] is False

    # Unplugged laptop with ONLY peripheral battery discharging at 5% and system battery at 60% Full
    sysfs2 = tmp_path / "sysfs_pen_only"
    (sysfs2 / "BAT0").mkdir(parents=True)
    (sysfs2 / "hidpp_battery_0").mkdir(parents=True)
    (sysfs2 / "BAT0" / "capacity").write_text("60\n", encoding="utf-8")
    (sysfs2 / "BAT0" / "status").write_text("Full\n", encoding="utf-8")
    (sysfs2 / "hidpp_battery_0" / "type").write_text("Battery\n", encoding="utf-8")
    (sysfs2 / "hidpp_battery_0" / "scope").write_text("device\n", encoding="utf-8")
    (sysfs2 / "hidpp_battery_0" / "capacity").write_text("5\n", encoding="utf-8")
    (sysfs2 / "hidpp_battery_0" / "status").write_text("Discharging\n", encoding="utf-8")

    st2 = read_power_status(sysfs2)
    assert st2["battery_percent"] == 60
    assert st2["discharging"] is False

    # Invalid UTF-8 bytes in sysfs files must not crash
    sysfs3 = tmp_path / "sysfs_bad_bytes"
    (sysfs3 / "BAT0").mkdir(parents=True)
    (sysfs3 / "BAT0" / "capacity").write_bytes(b"\xff\xfe\n")
    (sysfs3 / "BAT0" / "status").write_bytes(b"\xffDischarging\n")
    st3 = read_power_status(sysfs3)
    assert st3["battery_percent"] is None


def test_review_fix3_low_battery_prevents_restart_and_corrupt_idle_since_heals(
    isolated_xdg: FoundryPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AppConfig()
    cfg.tunnel.mode = "none"
    cfg.watchdog.low_battery_percent = 15
    cfg.watchdog.idle_stop_minutes = 10
    set_desired_state("running", isolated_xdg)

    sysfs = tmp_path / "low_batt_exited"
    (sysfs / "BAT0").mkdir(parents=True)
    (sysfs / "BAT0" / "capacity").write_text("8\n", encoding="utf-8")
    (sysfs / "BAT0" / "status").write_text("Discharging\n", encoding="utf-8")

    stop_calls: list[str] = []
    restart_calls: list[str] = []
    exited_srv = ServerStatus(state="exited", healthy=False)
    disabled_tun = TunnelStatus(enabled=False, mode="none", state="stopped")

    monkeypatch.setattr("foundryctl.watchdog.get_server_status", lambda c, probe_health=True: exited_srv)
    monkeypatch.setattr("foundryctl.watchdog.get_tunnel_status", lambda c, secrets=None: disabled_tun)
    monkeypatch.setattr("foundryctl.status.get_server_status", lambda c, probe_health=True: exited_srv)
    monkeypatch.setattr("foundryctl.status.get_tunnel_status", lambda c, secrets=None: disabled_tun)
    monkeypatch.setattr("foundryctl.watchdog.stop_stack", lambda c, p: stop_calls.append("stopped") or {"stopped": True})
    monkeypatch.setattr("foundryctl.watchdog.restart_stack", lambda *a, **kw: restart_calls.append("restarted"))
    monkeypatch.setattr("foundryctl.watchdog.send_notification", lambda *a, **kw: True)

    res = watchdog_tick(cfg, isolated_xdg, wall_clock_fn=lambda: 1_700_000_000.0, mono_clock_fn=lambda: 10.0, power_sysfs_root=sysfs)
    assert res["action"] == "low_battery_stop"
    assert stop_calls == ["stopped"]
    assert restart_calls == []
    assert load_watchdog_state(isolated_xdg).desired_state == "stopped"

    # Corrupt idle_since self-heals on healthy tick
    from foundryctl.watchdog import save_watchdog_state

    set_desired_state("running", isolated_xdg)
    corrupt_st = load_watchdog_state(isolated_xdg)
    corrupt_st.idle_since = "CORRUPT-NOT-ISO"
    save_watchdog_state(corrupt_st, isolated_xdg)

    healthy_srv = ServerStatus(state="running", healthy=True, active_users=0, uptime_seconds=120)
    monkeypatch.setattr("foundryctl.watchdog.get_server_status", lambda c, probe_health=True: healthy_srv)
    monkeypatch.setattr("foundryctl.status.get_server_status", lambda c, probe_health=True: healthy_srv)

    t0 = 1_700_000_000.0
    r_heal = watchdog_tick(cfg, isolated_xdg, wall_clock_fn=lambda: t0, mono_clock_fn=lambda: 20.0)
    assert r_heal["action"] == "healthy"
    healed = load_watchdog_state(isolated_xdg)
    assert healed.idle_since is not None and healed.idle_since != "CORRUPT-NOT-ISO"


def test_review_fix4_container_stats_rejects_nan_inf_and_negative(monkeypatch: pytest.MonkeyPatch) -> None:
    from foundryctl.podman import _parse_percent, _parse_size_to_mb

    assert _parse_percent("NaN%") is None
    assert _parse_percent("+Inf%") is None
    assert _parse_percent("-Inf%") is None
    assert _parse_percent("-2.5%") is None
    assert _parse_percent(float("nan")) is None
    assert _parse_percent(float("inf")) is None
    assert _parse_size_to_mb(float("nan")) is None
    assert _parse_size_to_mb(float("inf")) is None
    assert _parse_size_to_mb(-100) is None

    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)
    monkeypatch.setattr(
        "foundryctl.podman._run_podman",
        lambda args, **kw: _fake_completed(stdout=json.dumps([{"mem_usage": "412MiB / 1.5GiB", "cpu_percent": "NaN%"}])),
    )
    st = get_container_stats("foundryctl-server")
    assert st["memory_mb"] == 412.0
    assert st["cpu_percent"] is None
    # Must serialize strictly as valid RFC 8259 JSON (allow_nan=False)
    json.dumps(st, allow_nan=False)


def test_review_fix5_public_url_ssrf_and_ws_status_hardening(monkeypatch: pytest.MonkeyPatch) -> None:
    # Rejects IP literals, localhost, .local, .localhost, .internal
    for rejected_url in (
        "https://127.0.0.1",
        "https://169.254.169.254",
        "https://[::1]",
        "https://localhost",
        "https://mybox.local",
        "https://sub.localhost",
        "https://meta.internal",
        "https://bad_host",
    ):
        r = probe_public_url(rejected_url)
        assert r["ok"] is False, f"Expected rejection for {rejected_url}"

    # Mock HTTPSConnection returning HTTP 200 on WS upgrade -> MUST fail
    ws_scenario = {"status": 200, "body": b"<html>Landing Page</html>"}

    class FakeResp:
        def __init__(self, status: int, body: bytes) -> None:
            self.status = status
            self._body = body

        def read(self, _n: int = -1) -> bytes:
            return self._body

    class FakeHTTPS:
        def __init__(self, host: str, port: int = 443, timeout: float = 8.0, context: Any = None) -> None:
            self._path = ""

        def request(self, method: str, url: str, headers: dict[str, str] | None = None) -> None:
            self._path = url

        def getresponse(self) -> FakeResp:
            if self._path == "/api/status":
                return FakeResp(200, b'{"active": true}')
            return FakeResp(ws_scenario["status"], ws_scenario["body"])

        def close(self) -> None:
            pass

    monkeypatch.setattr("foundryctl.cli.session.http.client.HTTPSConnection", FakeHTTPS)

    # HTTP 200 on WS endpoint is NOT reachable WS
    r_200 = probe_public_url("https://vtt.example.com")
    assert r_200["ok"] is False
    assert r_200["ws_reachable"] is False

    # HTTP 400 with plain HTML (non-Socket.IO) is NOT reachable WS
    ws_scenario["status"] = 400
    ws_scenario["body"] = b"<html>400 Bad Request</html>"
    r_400_html = probe_public_url("https://vtt.example.com")
    assert r_400_html["ok"] is False
    assert r_400_html["ws_reachable"] is False

    # HTTP 400 with Socket.IO Engine.IO JSON body IS reachable
    ws_scenario["status"] = 400
    ws_scenario["body"] = json.dumps({"code": 0, "message": "Transport unknown"}).encode("utf-8")
    r_400_sio = probe_public_url("https://vtt.example.com")
    assert r_400_sio["ok"] is True
    assert r_400_sio["ws_reachable"] is True


def test_review_fix6_tunnel_setup_named_prevalidates_and_rolls_back_secret(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from foundryctl.config import save_config
    from foundryctl.secrets import set_secret

    monkeypatch.setattr("foundryctl.cli.server.is_interactive_tty", lambda: False)

    # Case A: cross-field validation error (tunnel.metrics_port == server.port when mode changes from "none" to "named")
    cfg = AppConfig()
    cfg.tunnel.mode = "none"
    cfg.server.port = 2000
    cfg.tunnel.metrics_port = 2000
    save_config(cfg, isolated_xdg)

    res_cross = runner.invoke(
        app,
        ["tunnel", "setup-named", "--hostname", "vtt.example.com", "--token-stdin", "--json"],
        input="new-secret-token\n",
    )
    assert res_cross.exit_code != 0
    # secrets.env MUST NOT have been mutated!
    assert "CLOUDFLARE_TUNNEL_TOKEN" not in load_secrets(isolated_xdg)

    # Case B: save_config failure rolls back CLOUDFLARE_TUNNEL_TOKEN to previous value
    cfg.server.port = 30000
    save_config(cfg, isolated_xdg)
    set_secret("CLOUDFLARE_TUNNEL_TOKEN", "old-token-value", isolated_xdg)

    monkeypatch.setattr(
        "foundryctl.cli.server.save_config",
        lambda c, p: (_ for _ in ()).throw(OSError("simulated disk write failure")),
    )
    res_fail = runner.invoke(
        app,
        ["tunnel", "setup-named", "--hostname", "vtt.example.com", "--token-stdin", "--json"],
        input="brand-new-token\n",
    )
    assert res_fail.exit_code != 0
    assert load_secrets(isolated_xdg)["CLOUDFLARE_TUNNEL_TOKEN"] == "old-token-value"


def test_review_fix7_assets_audit_finite_validation_and_permission_error_resilience(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from foundryctl.errors import FoundryError

    with pytest.raises(FoundryError):
        audit_assets(isolated_xdg, min_mb=float("nan"))
    with pytest.raises(FoundryError):
        audit_assets(isolated_xdg, min_mb=float("inf"))
    with pytest.raises(FoundryError):
        audit_assets(isolated_xdg, upload_mbps=float("nan"))
    with pytest.raises(FoundryError):
        audit_assets(isolated_xdg, upload_mbps=float("inf"))

    data_root = isolated_xdg.data_dir / "Data"
    (data_root / "maps").mkdir(parents=True)
    ok_file = data_root / "maps" / "ok.png"
    blocked_file = data_root / "maps" / "blocked.png"
    ok_file.write_bytes(b"a" * (3 * 1024 * 1024))
    blocked_file.write_bytes(b"b" * (4 * 1024 * 1024))

    real_lstat = Path.lstat

    def flaky_lstat(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.name == "blocked.png":
            raise PermissionError("EACCES simulated")
        return real_lstat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", flaky_lstat)
    report = audit_assets(isolated_xdg, min_mb=2.0)
    assert report["exists"] is True
    assert report["oversized_count"] == 1
    assert report["oversized_files"][0]["path"] == "maps/ok.png"

