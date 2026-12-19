"""Tests for old-laptop / low-spec hardware optimizations."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from foundryctl.cli import app
from foundryctl.config import (
    apply_config_profile,
    load_config,
    save_config,
    set_config_value,
)
from foundryctl.errors import ConfigError
from foundryctl.models import (
    AppConfig,
    BackupConfig,
    ServerConfig,
    ServerStatus,
    StatusPayload,
    TunnelConfig,
    TunnelStatus,
    WatchdogState,
    WatchdogStatus,
)
from foundryctl.paths import FoundryPaths
from foundryctl.podman import (
    _build_tunnel_run_cmd,
    _parse_memory_limit_mb,
    _start_stack_locked,
    restart_tunnel,
)
from foundryctl.rclone_sync import sync_backups_offsite
from foundryctl.restic_backend import (
    _restic_env,
    restic_backup,
    restic_check,
    restic_prune,
    restic_snapshots,
)
from foundryctl.secrets import set_secret
from foundryctl.status import _should_skip_state_write, check_wifi_power_save, run_doctor
from foundryctl.watchdog import (
    load_watchdog_state,
    run_watchdog_loop,
    save_watchdog_state,
    set_desired_state,
    watchdog_tick,
)

runner = CliRunner()


def _completed(rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["cmd"], returncode=rc, stdout=stdout, stderr=stderr)


# ---------------------------------------------------------------------------
# 1. Idle Watchdog CPU/SSD Churn & stop --keep-watchdog
# ---------------------------------------------------------------------------


def test_should_skip_state_write_ignores_watchdog_last_check_at_when_stopped() -> None:
    base = StatusPayload(
        updated_at="2026-12-18T20:00:00Z",
        overall="stopped",
        server=ServerStatus(state="stopped", healthy=False),
        tunnel=TunnelStatus(enabled=True, mode="quick", state="stopped"),
        watchdog=WatchdogStatus(running=True, pid=1234, managed_by="pid", last_check_at="2026-12-18T20:00:00Z"),
    ).model_dump()

    later_tick = StatusPayload(
        updated_at="2026-12-18T20:05:00Z",
        overall="stopped",
        server=ServerStatus(state="stopped", healthy=False),
        tunnel=TunnelStatus(enabled=True, mode="quick", state="stopped"),
        watchdog=WatchdogStatus(running=True, pid=1234, managed_by="pid", last_check_at="2026-12-18T20:05:00Z"),
    ).model_dump()

    assert _should_skip_state_write(base, later_tick) is True

    # Semantic change (watchdog stopped) must trigger write
    watchdog_stopped = StatusPayload(
        updated_at="2026-12-18T20:05:15Z",
        overall="stopped",
        server=ServerStatus(state="stopped", healthy=False),
        tunnel=TunnelStatus(enabled=True, mode="quick", state="stopped"),
        watchdog=WatchdogStatus(running=False, pid=None, managed_by="none", last_check_at="2026-12-18T20:05:00Z"),
    ).model_dump()
    assert _should_skip_state_write(base, watchdog_stopped) is False


def test_watchdog_tick_idle_stopped_zero_forks_and_zero_writes(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AppConfig()
    set_desired_state("stopped", isolated_xdg)

    def _forbid_podman(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("get_server_status / get_tunnel_status must not be called when stopped")

    monkeypatch.setattr("foundryctl.watchdog.get_server_status", _forbid_podman)
    monkeypatch.setattr("foundryctl.watchdog.get_tunnel_status", _forbid_podman)
    monkeypatch.setattr("foundryctl.status.get_server_status", _forbid_podman)
    monkeypatch.setattr("foundryctl.status.get_tunnel_status", _forbid_podman)

    writes: list[Path] = []
    orig_write = __import__("foundryctl.watchdog", fromlist=["atomic_write_json"]).atomic_write_json

    def _spy_write(path: Path, data: Any, mode: int = 0o600) -> None:
        writes.append(path)
        orig_write(path, data, mode=mode)

    monkeypatch.setattr("foundryctl.watchdog.atomic_write_json", _spy_write)

    # Already clean stopped state -> zero writes, zero podman forks, action="idle_stopped"
    res1 = watchdog_tick(cfg, isolated_xdg)
    assert res1 == {
        "action": "idle_stopped",
        "incident": None,
        "restart_count": 0,
        "overall": "stopped",
    }
    assert writes == []

    # Transitioning with stale active_incident / idle_since clears ONCE, then stops writing
    save_watchdog_state(
        WatchdogState(
            desired_state="stopped",
            active_incident="stale crash",
            idle_since="2026-12-18T19:00:00Z",
            healthy_streak=2,
        ),
        isolated_xdg,
    )
    writes.clear()

    res2 = watchdog_tick(cfg, isolated_xdg)
    assert res2["action"] == "idle_stopped"
    assert len(writes) == 1
    st = load_watchdog_state(isolated_xdg)
    assert st.active_incident is None
    assert st.idle_since is None
    assert st.healthy_streak == 0

    # Subsequent tick performs zero writes
    writes.clear()
    res3 = watchdog_tick(cfg, isolated_xdg)
    assert res3["action"] == "idle_stopped"
    assert writes == []


def test_run_watchdog_loop_backs_off_to_60s_when_idle_stopped(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AppConfig()
    cfg.watchdog.interval_seconds = 15
    save_config(cfg, isolated_xdg)
    set_desired_state("stopped", isolated_xdg)

    monkeypatch.setattr(
        "foundryctl.watchdog.get_server_status",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("no podman probe when stopped")),
    )

    sleeps: list[float] = []
    run_watchdog_loop(cfg, isolated_xdg, max_iterations=2, sleep_fn=sleeps.append)
    # 1 sleep cycle between iteration 1 and iteration 2 -> 60.0s in <=1.0s chunks
    assert sum(sleeps) == pytest.approx(60.0)
    assert all(0 < s <= 1.0 for s in sleeps)

    # When configured interval > 60s, honor the larger interval
    cfg.watchdog.interval_seconds = 90
    save_config(cfg, isolated_xdg)
    sleeps.clear()
    run_watchdog_loop(cfg, isolated_xdg, max_iterations=2, sleep_fn=sleeps.append)
    assert sum(sleeps) == pytest.approx(90.0)

    # When tick returns healthy, use normal interval_seconds
    cfg.watchdog.interval_seconds = 10
    save_config(cfg, isolated_xdg)
    monkeypatch.setattr(
        "foundryctl.watchdog.watchdog_tick",
        lambda *a, **kw: {"action": "healthy", "incident": None, "restart_count": 0, "overall": "running"},
    )
    sleeps.clear()
    run_watchdog_loop(cfg, isolated_xdg, max_iterations=2, sleep_fn=sleeps.append)
    assert sum(sleeps) == pytest.approx(10.0)


def test_stop_cmd_stops_watchdog_by_default_and_respects_keep_watchdog(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    stopped_payload = StatusPayload(
        updated_at="2026-12-18T22:00:00Z",
        overall="stopped",
        server=ServerStatus(state="stopped", healthy=False),
        tunnel=TunnelStatus(enabled=True, mode="quick", state="stopped"),
    )

    monkeypatch.setattr("foundryctl.cli.server.check_active_users_guard", lambda *a, **kw: None)
    monkeypatch.setattr("foundryctl.cli.server.stop_stack", lambda c, p: (events.append("stop_stack"), {})[1])
    monkeypatch.setattr(
        "foundryctl.cli.server.stop_watchdog",
        lambda c, p: (events.append("stop_watchdog"), {"stopped": True, "running": False})[1],
    )
    monkeypatch.setattr("foundryctl.cli.server.refresh_status", lambda c, p, probe_health=False: stopped_payload)

    # Default stop stops watchdog too
    r1 = runner.invoke(app, ["stop", "--yes", "--json"])
    assert r1.exit_code == 0, r1.output
    assert events == ["stop_stack", "stop_watchdog"]

    # --keep-watchdog skips stopping watchdog
    events.clear()
    r2 = runner.invoke(app, ["stop", "--yes", "--keep-watchdog", "--json"])
    assert r2.exit_code == 0, r2.output
    assert events == ["stop_stack"]

    # Best-effort: failure in stop_watchdog does not fail `stop`
    def _boom_watchdog(c: Any, p: Any) -> None:
        events.append("stop_watchdog_boom")
        raise RuntimeError("watchdog stop transient error")

    events.clear()
    monkeypatch.setattr("foundryctl.cli.server.stop_watchdog", _boom_watchdog)
    r3 = runner.invoke(app, ["stop", "--yes", "--json"])
    assert r3.exit_code == 0, r3.output
    assert events == ["stop_stack", "stop_watchdog_boom"]


# ---------------------------------------------------------------------------
# 2. V8 Heap Cap (NODE_OPTIONS), CPU Quotas & GOMAXPROCS
# ---------------------------------------------------------------------------


def test_resource_limit_models_and_config_coercion(isolated_xdg: FoundryPaths) -> None:
    cfg = AppConfig()
    assert cfg.server.cpu_limit is None
    assert cfg.server.node_max_old_space_mb is None
    assert cfg.tunnel.cpu_limit is None
    assert cfg.tunnel.gomaxprocs is None
    assert cfg.backup.low_priority is True

    # Validation bounds, finiteness & strict boolean rejection (mode="before")
    for bad_cpu in (0.0, -1.0, 64.5, float("nan"), float("inf"), float("-inf"), True, False):
        with pytest.raises(ValidationError):
            ServerConfig(cpu_limit=bad_cpu)  # type: ignore[arg-type]

    for bad_heap in (128, 32769, True, False):
        with pytest.raises(ValidationError):
            ServerConfig(node_max_old_space_mb=bad_heap)  # type: ignore[arg-type]

    # node_max_old_space_mb must be strictly less than memory_limit
    with pytest.raises(ValidationError, match="strictly less than"):
        ServerConfig(memory_limit="512m", node_max_old_space_mb=512)
    with pytest.raises(ValidationError, match="strictly less than"):
        ServerConfig(memory_limit="512m", node_max_old_space_mb=768)
    assert ServerConfig(memory_limit="512m", node_max_old_space_mb=384).node_max_old_space_mb == 384

    for bad_tcpu in (0.0, -0.5, 16.5, float("nan"), float("inf"), True, False):
        with pytest.raises(ValidationError):
            TunnelConfig(cpu_limit=bad_tcpu)  # type: ignore[arg-type]

    for bad_gm in (0, 33, True, False):
        with pytest.raises(ValidationError):
            TunnelConfig(gomaxprocs=bad_gm)  # type: ignore[arg-type]

    # TOML boolean rejection via load_config
    isolated_xdg.config_file.write_text("[server]\ncpu_limit = true\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(isolated_xdg)
    isolated_xdg.config_file.write_text("[tunnel]\ngomaxprocs = true\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(isolated_xdg)
    isolated_xdg.config_file.unlink()

    # set_config_value coercion for float | None and int | None + clearing with "none"/""
    _, val = set_config_value("server.cpu_limit", "1.5", isolated_xdg)
    assert val == 1.5 and isinstance(val, float)
    assert load_config(isolated_xdg).server.cpu_limit == 1.5

    _, val = set_config_value("server.cpu_limit", "none", isolated_xdg)
    assert val is None
    assert load_config(isolated_xdg).server.cpu_limit is None

    _, val = set_config_value("server.node_max_old_space_mb", "896", isolated_xdg)
    assert val == 896 and isinstance(val, int)
    _, val = set_config_value("server.node_max_old_space_mb", "", isolated_xdg)
    assert val is None

    _, val = set_config_value("tunnel.cpu_limit", "0.5", isolated_xdg)
    assert val == 0.5
    _, val = set_config_value("tunnel.gomaxprocs", "1", isolated_xdg)
    assert val == 1
    _, val = set_config_value("tunnel.gomaxprocs", "none", isolated_xdg)
    assert val is None

    for bad_raw in ("nan", "inf", "not-a-float"):
        with pytest.raises(ConfigError):
            set_config_value("server.cpu_limit", bad_raw, isolated_xdg)


def test_parse_memory_limit_mb_and_podman_resource_flags(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _parse_memory_limit_mb("1536m") == 1536
    assert _parse_memory_limit_mb("1280M") == 1280
    assert _parse_memory_limit_mb("512mb") == 512
    assert _parse_memory_limit_mb("2g") == 2048
    assert _parse_memory_limit_mb("1.5GB") == 1536
    assert _parse_memory_limit_mb("1048576k") == 1024
    assert _parse_memory_limit_mb("524288kb") == 512
    assert _parse_memory_limit_mb("512k") is None
    assert _parse_memory_limit_mb("") is None
    assert _parse_memory_limit_mb("invalid") is None
    assert _parse_memory_limit_mb("-128m") is None

    # Prepare local Foundry config dir and admin key so _start_stack_locked passes prerequisites
    (isolated_xdg.data_dir / "Config").mkdir(parents=True, exist_ok=True)
    set_secret("FOUNDRY_ADMIN_KEY", "admin-test-key", isolated_xdg)

    recorded: list[list[str]] = []

    def _fake_run_podman(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append(list(args))
        return _completed(0, stdout="ok")

    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)
    monkeypatch.setattr("foundryctl.podman.pod_exists", lambda name: False)
    monkeypatch.setattr("foundryctl.podman.container_exists", lambda name: False)
    monkeypatch.setattr("foundryctl.podman._run_podman", _fake_run_podman)
    monkeypatch.setattr("foundryctl.podman.start_sleep_inhibitor", lambda p: {"active": False})
    monkeypatch.setattr("foundryctl.podman.stop_sleep_inhibitor", lambda p: {"stopped": False})

    # 1. Default config: auto-computes 70% of 1536m = 1075, no --cpus, no GOMAXPROCS
    cfg_default = AppConfig()
    _start_stack_locked(cfg_default, isolated_xdg)
    srv_run = next(c for c in recorded if c[:2] == ["run", "-d"] and cfg_default.server.container_name in c)
    tun_run = next(c for c in recorded if c[:2] == ["run", "-d"] and cfg_default.server.tunnel_container_name in c)
    assert "NODE_OPTIONS=--max-old-space-size=1075" in srv_run
    assert not any(arg.startswith("--cpus=") for arg in srv_run)
    assert not any(arg.startswith("--cpus=") for arg in tun_run)
    assert not any(arg.startswith("GOMAXPROCS=") for arg in tun_run)

    # 2. Low-spec explicit limits: explicit heap, server/tunnel --cpus, tunnel GOMAXPROCS
    recorded.clear()
    cfg_low = AppConfig(
        server=ServerConfig(memory_limit="1280m", cpu_limit=1.5, node_max_old_space_mb=896),
        tunnel=TunnelConfig(memory_limit="160m", cpu_limit=0.5, gomaxprocs=1, protocol="http2"),
    )
    _start_stack_locked(cfg_low, isolated_xdg)
    srv_run_low = next(c for c in recorded if c[:2] == ["run", "-d"] and cfg_low.server.container_name in c)
    tun_run_low = next(c for c in recorded if c[:2] == ["run", "-d"] and cfg_low.server.tunnel_container_name in c)
    assert "--cpus=1.5" in srv_run_low
    assert "NODE_OPTIONS=--max-old-space-size=896" in srv_run_low
    assert "--cpus=0.5" in tun_run_low
    assert "GOMAXPROCS=1" in tun_run_low
    assert "--protocol" in tun_run_low and "http2" in tun_run_low

    # 3. Defense-in-depth heap cap strictly below memory_limit:
    #    - Small memory_limit (256m -> 256 floor would reach 100%, so capped strictly < 256 at 192)
    #    - Mutated/unvalidated explicit heap >= memory_limit (1024m with 2000 -> capped strictly < 1024 at 960)
    recorded.clear()
    cfg_small = AppConfig(server=ServerConfig(memory_limit="256m"))
    _start_stack_locked(cfg_small, isolated_xdg)
    srv_run_small = next(c for c in recorded if c[:2] == ["run", "-d"] and cfg_small.server.container_name in c)
    assert "NODE_OPTIONS=--max-old-space-size=192" in srv_run_small

    recorded.clear()
    cfg_bypass = AppConfig(server=ServerConfig(memory_limit="1024m"))
    cfg_bypass.server.node_max_old_space_mb = 2000
    _start_stack_locked(cfg_bypass, isolated_xdg)
    srv_run_bypass = next(c for c in recorded if c[:2] == ["run", "-d"] and cfg_bypass.server.container_name in c)
    assert "NODE_OPTIONS=--max-old-space-size=960" in srv_run_bypass

    # 4. restart_tunnel also applies tunnel --cpus and GOMAXPROCS (named & quick)
    named_cmd = _build_tunnel_run_cmd(
        AppConfig(tunnel=TunnelConfig(mode="named", hostname="vtt.example.com", cpu_limit=0.5, gomaxprocs=2))
    )
    assert "--cpus=0.5" in named_cmd
    assert "GOMAXPROCS=2" in named_cmd

    recorded.clear()
    monkeypatch.setattr("foundryctl.podman.pod_exists", lambda name: True)
    monkeypatch.setattr(
        "foundryctl.podman.inspect_container",
        lambda name: {"State": {"Running": True, "Status": "running"}},
    )
    monkeypatch.setattr(
        "foundryctl.podman.get_tunnel_status",
        lambda c, secrets=None: TunnelStatus(enabled=True, mode="quick", state="connected"),
    )
    restart_tunnel(cfg_low, isolated_xdg, secrets={}, wait=False)
    rt_cmd = next(c for c in recorded if c[:2] == ["run", "-d"])
    assert "--cpus=0.5" in rt_cmd
    assert "GOMAXPROCS=1" in rt_cmd


# ---------------------------------------------------------------------------
# 3. Low-Priority Background Jobs (restic & rclone)
# ---------------------------------------------------------------------------


def test_restic_low_priority_wrappers_and_gomaxprocs(
    isolated_xdg: FoundryPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (isolated_xdg.data_dir / "Config").mkdir(parents=True, exist_ok=True)
    ((isolated_xdg.data_dir / "Config") / "options.json").write_text("{}", encoding="utf-8")
    repo = tmp_path / "restic-repo"
    secrets = {"RESTIC_PASSWORD": "test-restic-secret"}

    cfg_low = AppConfig(backup=BackupConfig(backend="restic", restic_repository=str(repo), low_priority=True))
    cfg_high = AppConfig(backup=BackupConfig(backend="restic", restic_repository=str(repo), low_priority=False))

    # _restic_env GOMAXPROCS behavior
    monkeypatch.delenv("GOMAXPROCS", raising=False)
    assert _restic_env(cfg_low, secrets)["GOMAXPROCS"] == "2"
    assert "GOMAXPROCS" not in _restic_env(cfg_high, secrets)

    monkeypatch.setenv("GOMAXPROCS", "4")
    assert _restic_env(cfg_low, secrets)["GOMAXPROCS"] == "4"
    monkeypatch.delenv("GOMAXPROCS", raising=False)

    # Subprocess command prefixing for backup / prune / check (and NOT snapshots)
    which_map = {
        "restic": "/usr/bin/restic",
        "ionice": "/usr/bin/ionice",
        "nice": "/usr/bin/nice",
    }
    monkeypatch.setattr("foundryctl.restic_backend.shutil.which", lambda name: which_map.get(name))
    monkeypatch.setattr("foundryctl.restic_backend.get_server_status", lambda *a, **kw: ServerStatus(state="stopped"))
    monkeypatch.setattr("foundryctl.restic_backend.get_image_digests", lambda c: {})

    calls: list[tuple[list[str], dict[str, str]]] = []

    def _fake_restic_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append((list(cmd), dict(kw.get("env") or {})))
        if "backup" in cmd:
            return _completed(0, stdout=json.dumps({"message_type": "summary", "snapshot_id": "abcdef123456"}))
        if "forget" in cmd:
            return _completed(0, stdout="[]")
        if "snapshots" in cmd:
            return _completed(0, stdout="[]")
        return _completed(0, stdout="ok")

    monkeypatch.setattr("foundryctl.restic_backend.subprocess.run", _fake_restic_run)

    # low_priority=True -> backup, prune, check all prefixed with ionice + nice; snapshots not prefixed
    restic_backup(cfg_low, isolated_xdg, secrets)
    restic_prune(cfg_low, isolated_xdg, secrets)
    restic_check(cfg_low, isolated_xdg, secrets)
    restic_snapshots(cfg_low, isolated_xdg, secrets)

    assert calls[0][0][:7] == ["/usr/bin/ionice", "-c", "3", "-t", "/usr/bin/nice", "-n", "15"]
    assert calls[0][0][7:9] == ["/usr/bin/restic", "backup"]
    assert calls[0][1]["GOMAXPROCS"] == "2"

    assert calls[1][0][:7] == ["/usr/bin/ionice", "-c", "3", "-t", "/usr/bin/nice", "-n", "15"]
    assert calls[1][0][7:9] == ["/usr/bin/restic", "forget"]

    assert calls[2][0][:7] == ["/usr/bin/ionice", "-c", "3", "-t", "/usr/bin/nice", "-n", "15"]
    assert calls[2][0][7:9] == ["/usr/bin/restic", "check"]

    assert calls[3][0][:2] == ["/usr/bin/restic", "snapshots"]

    # low_priority=False -> no ionice/nice prefix and no GOMAXPROCS override
    calls.clear()
    restic_backup(cfg_high, isolated_xdg, secrets)
    restic_prune(cfg_high, isolated_xdg, secrets)
    restic_check(cfg_high, isolated_xdg, secrets)
    for cmd, env in calls:
        assert cmd[0] == "/usr/bin/restic"
        assert "GOMAXPROCS" not in env


def test_rclone_low_priority_wrappers_and_transfers_cap(
    isolated_xdg: FoundryPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "rclone-restic"
    repo.mkdir(mode=0o700)
    (repo / "config").write_text("{}", encoding="utf-8")

    which_map = {
        "rclone": "/usr/bin/rclone",
        "ionice": "/usr/bin/ionice",
        "nice": "/usr/bin/nice",
    }
    monkeypatch.setattr("foundryctl.rclone_sync.shutil.which", lambda name: which_map.get(name))

    cmds: list[list[str]] = []
    monkeypatch.setattr(
        "foundryctl.rclone_sync.subprocess.run",
        lambda cmd, **kw: (cmds.append(list(cmd)), _completed(0, stderr="Transferred: 1/1"))[1],
    )

    cfg_low = AppConfig(
        backup=BackupConfig(
            backend="restic",
            restic_repository=str(repo),
            rclone_remote="gdrive:foundry-backups",
            low_priority=True,
        )
    )
    sync_backups_offsite(cfg_low, isolated_xdg, secrets={})
    assert cmds[-1][:9] == [
        "/usr/bin/ionice",
        "-c",
        "3",
        "-t",
        "/usr/bin/nice",
        "-n",
        "15",
        "/usr/bin/rclone",
        "sync",
    ]
    assert "--transfers" in cmds[-1]
    assert cmds[-1][cmds[-1].index("--transfers") + 1] == "2"

    # Pull with low_priority=True also gets wrappers + --transfers 2
    pull_dest = tmp_path / "pull-dest"
    cfg_pull = AppConfig(
        backup=BackupConfig(
            backend="restic",
            restic_repository=str(pull_dest),
            rclone_remote="gdrive:foundry-backups",
            low_priority=True,
        )
    )
    sync_backups_offsite(cfg_pull, isolated_xdg, secrets={}, pull=True)
    assert cmds[-1][:9] == [
        "/usr/bin/ionice",
        "-c",
        "3",
        "-t",
        "/usr/bin/nice",
        "-n",
        "15",
        "/usr/bin/rclone",
        "copy",
    ]
    assert "--transfers" in cmds[-1]

    # low_priority=False omits ionice/nice AND --transfers 2
    cfg_high = AppConfig(
        backup=BackupConfig(
            backend="restic",
            restic_repository=str(repo),
            rclone_remote="gdrive:foundry-backups",
            low_priority=False,
        )
    )
    sync_backups_offsite(cfg_high, isolated_xdg, secrets={})
    assert cmds[-1][0] == "/usr/bin/rclone"
    assert "--transfers" not in cmds[-1]


# ---------------------------------------------------------------------------
# 4. Wi-Fi Power-Save Check in run_doctor()
# ---------------------------------------------------------------------------


def test_wifi_power_save_doctor_check_scenarios(
    isolated_xdg: FoundryPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. No wireless interface (ethernet-only)
    net_eth = tmp_path / "net_eth"
    (net_eth / "eth0").mkdir(parents=True)
    chk_eth = check_wifi_power_save(net_eth)
    assert chk_eth.name == "wifi_power_save"
    assert chk_eth.status == "ok"
    assert "No wireless interface" in chk_eth.message

    # 2. Wireless interface present, `iw` missing -> graceful ok
    net_wifi = tmp_path / "net_wifi"
    (net_wifi / "wlan0" / "wireless").mkdir(parents=True)
    monkeypatch.setattr("foundryctl.status.shutil.which", lambda name: None)
    chk_no_iw = check_wifi_power_save(net_wifi)
    assert chk_no_iw.status == "ok"
    assert "iw" in chk_no_iw.message

    # 3. Wireless interface with Power save: off -> ok
    monkeypatch.setattr("foundryctl.status.shutil.which", lambda name: "/usr/bin/iw" if name == "iw" else None)
    monkeypatch.setattr(
        "foundryctl.status.subprocess.run",
        lambda cmd, **kw: _completed(0, stdout="Power save: off\n"),
    )
    chk_off = check_wifi_power_save(net_wifi)
    assert chk_off.status == "ok"
    assert "OFF" in chk_off.message

    # 4. Generic Wi-Fi driver with Power save: on -> warn with remediation (no mwifiex mention)
    drv_iwl = tmp_path / "drivers" / "iwlwifi"
    drv_iwl.mkdir(parents=True)
    (net_wifi / "wlan0" / "device").mkdir(parents=True)
    os.symlink(drv_iwl, net_wifi / "wlan0" / "device" / "driver")
    monkeypatch.setattr(
        "foundryctl.status.subprocess.run",
        lambda cmd, **kw: _completed(0, stdout="Power save: on\n"),
    )
    chk_iwl_on = check_wifi_power_save(net_wifi)
    assert chk_iwl_on.status == "warn"
    assert chk_iwl_on.remediation is not None
    assert "sudo iw dev wlan0 set power_save off" in chk_iwl_on.remediation
    assert "wifi.powersave = 2" in chk_iwl_on.remediation
    assert "mwifiex" not in chk_iwl_on.remediation

    # 5. Marvell mwifiex driver with Power save: on -> warn explicitly noting mwifiex + http2
    net_mw = tmp_path / "net_mwifiex"
    (net_mw / "wlp1s0" / "wireless").mkdir(parents=True)
    (net_mw / "wlp1s0" / "device").mkdir(parents=True)
    drv_mw = tmp_path / "drivers" / "mwifiex_pcie"
    drv_mw.mkdir(parents=True)
    os.symlink(drv_mw, net_mw / "wlp1s0" / "device" / "driver")
    chk_mw = check_wifi_power_save(net_mw)
    assert chk_mw.status == "warn"
    assert "mwifiex_pcie" in chk_mw.message
    assert chk_mw.remediation is not None
    assert "mwifiex" in chk_mw.remediation
    assert "http2" in chk_mw.remediation
    assert "sudo iw dev wlp1s0 set power_save off" in chk_mw.remediation

    # 6. Unsafe interface names are skipped before invoking `iw`; non-zero returncode and stderr are ignored
    net_bad = tmp_path / "net_bad"
    for bad_name in ("-evil", "wlan0;rm", "a" * 17):
        (net_bad / bad_name / "wireless").mkdir(parents=True)
    iw_calls: list[list[str]] = []
    monkeypatch.setattr(
        "foundryctl.status.subprocess.run",
        lambda cmd, **kw: (iw_calls.append(list(cmd)), _completed(0, stdout="Power save: on\n"))[1],
    )
    chk_bad_names = check_wifi_power_save(net_bad)
    assert chk_bad_names.status == "ok"
    assert iw_calls == []

    # Non-zero exit code with misleading stdout/stderr is ignored (not treated as warn)
    monkeypatch.setattr(
        "foundryctl.status.subprocess.run",
        lambda cmd, **kw: _completed(1, stdout="Power save: on\n", stderr="Power save: on\n"),
    )
    chk_rc1 = check_wifi_power_save(net_wifi)
    assert chk_rc1.status == "ok"

    # Zero exit code but Power save: on only in stderr (not stdout) is ignored
    monkeypatch.setattr(
        "foundryctl.status.subprocess.run",
        lambda cmd, **kw: _completed(0, stdout="", stderr="Power save: on\n"),
    )
    chk_stderr_only = check_wifi_power_save(net_wifi)
    assert chk_stderr_only.status == "ok"

    # 7. run_doctor() includes wifi_power_save check
    monkeypatch.setattr(
        "foundryctl.status.subprocess.run",
        lambda cmd, **kw: _completed(0, stdout="Power save: on\n"),
    )
    monkeypatch.setattr("foundryctl.status.DEFAULT_NET_SYSFS_ROOT", net_mw)
    monkeypatch.setattr("foundryctl.status.get_podman_version", lambda: "podman version 5.0")
    monkeypatch.setattr("foundryctl.status.check_podman_unshare", lambda: (True, "ok"))
    monkeypatch.setattr("foundryctl.status.get_server_status", lambda *a, **kw: ServerStatus(state="stopped"))
    report = run_doctor(AppConfig(), isolated_xdg)
    wifi_checks = [c for c in report.checks if c.name == "wifi_power_save"]
    assert len(wifi_checks) == 1
    assert wifi_checks[0].status == "warn"


# ---------------------------------------------------------------------------
# 5. Hardware Profile Preset Command (foundryctl config profile)
# ---------------------------------------------------------------------------


def test_config_profile_cli_and_presets(isolated_xdg: FoundryPaths) -> None:
    # Seed unrelated custom settings to verify profiles preserve them
    set_config_value("server.port", "30123", isolated_xdg)
    set_config_value("tunnel.hostname", "vtt.example.com", isolated_xdg)

    # 1. low-spec via CLI --json
    r_low = runner.invoke(app, ["config", "profile", "low-spec", "--json"])
    assert r_low.exit_code == 0, r_low.output
    data_low = json.loads(r_low.output)
    assert data_low["ok"] is True
    assert data_low["profile"] == "low-spec"

    cfg_low = load_config(isolated_xdg)
    assert cfg_low.server.memory_limit == "1280m"
    assert cfg_low.server.cpu_limit == 1.5
    assert cfg_low.server.node_max_old_space_mb == 896
    assert cfg_low.tunnel.memory_limit == "160m"
    assert cfg_low.tunnel.cpu_limit == 0.5
    assert cfg_low.tunnel.gomaxprocs == 1
    assert cfg_low.tunnel.protocol == "http2"
    assert cfg_low.watchdog.interval_seconds == 30
    assert cfg_low.watchdog.idle_stop_minutes == 120
    assert cfg_low.watchdog.low_battery_percent == 15
    assert cfg_low.backup.low_priority is True
    # Preserved unrelated settings
    assert cfg_low.server.port == 30123
    assert cfg_low.tunnel.hostname == "vtt.example.com"

    # 2. balanced resets optional limits to None cleanly
    r_bal = runner.invoke(app, ["config", "profile", "balanced", "--json"])
    assert r_bal.exit_code == 0, r_bal.output
    cfg_bal = load_config(isolated_xdg)
    assert cfg_bal.server.memory_limit == "1536m"
    assert cfg_bal.server.cpu_limit is None
    assert cfg_bal.server.node_max_old_space_mb is None
    assert cfg_bal.tunnel.memory_limit == "256m"
    assert cfg_bal.tunnel.cpu_limit is None
    assert cfg_bal.tunnel.gomaxprocs is None
    assert cfg_bal.tunnel.protocol == "auto"
    assert cfg_bal.watchdog.interval_seconds == 15
    assert cfg_bal.watchdog.idle_stop_minutes == 0
    assert cfg_bal.watchdog.low_battery_percent == 15
    assert cfg_bal.backup.low_priority is True

    # 3. server profile (human output)
    r_srv = runner.invoke(app, ["config", "profile", "server"])
    assert r_srv.exit_code == 0, r_srv.output
    assert "Applied hardware profile: server" in r_srv.output
    cfg_srv = load_config(isolated_xdg)
    assert cfg_srv.server.memory_limit == "3072m"
    assert cfg_srv.server.cpu_limit is None
    assert cfg_srv.server.node_max_old_space_mb is None
    assert cfg_srv.server.inhibit_sleep is False
    assert cfg_srv.tunnel.memory_limit == "256m"
    assert cfg_srv.tunnel.cpu_limit is None
    assert cfg_srv.tunnel.gomaxprocs is None
    assert cfg_srv.tunnel.protocol == "auto"
    assert cfg_srv.watchdog.interval_seconds == 15
    assert cfg_srv.watchdog.idle_stop_minutes == 0
    assert cfg_srv.watchdog.low_battery_percent == 0
    assert cfg_srv.backup.low_priority is False

    # 3b. Switching from `server` back to `balanced` or `low-spec` restores inhibit_sleep=True cleanly
    r_back_bal = runner.invoke(app, ["config", "profile", "balanced", "--json"])
    assert r_back_bal.exit_code == 0, r_back_bal.output
    assert load_config(isolated_xdg).server.inhibit_sleep is True

    runner.invoke(app, ["config", "profile", "server", "--json"])
    assert load_config(isolated_xdg).server.inhibit_sleep is False
    r_back_low = runner.invoke(app, ["config", "profile", "low-spec", "--json"])
    assert r_back_low.exit_code == 0, r_back_low.output
    assert load_config(isolated_xdg).server.inhibit_sleep is True

    # 4. Unknown profile fails cleanly with ConfigError / JSON error
    r_bad = runner.invoke(app, ["config", "profile", "toaster", "--json"])
    assert r_bad.exit_code != 0
    err_data = json.loads(r_bad.output)
    assert err_data["ok"] is False
    assert err_data["code"] == "config_error"
    with pytest.raises(ConfigError):
        apply_config_profile("nonexistent", isolated_xdg)
