"""Targeted coverage tests for podman lifecycle, backup restore edge cases, and CLI subcommands."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from foundryctl.backups import create_backup, restore_backup
from foundryctl.cli import app
from foundryctl.errors import AgentError, BackupError
from foundryctl.models import (
    AgentStatus,
    AppConfig,
    DoctorCheck,
    DoctorReport,
    ServerStatus,
    StatusPayload,
    TunnelStatus,
    WatchdogStatus,
)
from foundryctl.paths import FoundryPaths, file_lock
from foundryctl.podman import (
    FOUNDRY_PODMAN_SECRET_NAME,
    TUNNEL_PODMAN_SECRET_NAME,
    HealthProbeResult,
    TunnelMetricsProbe,
    pull_images,
    restart_stack,
    start_stack,
    stop_stack,
)
from foundryctl.secrets import set_secret

runner = CliRunner()


def _fake_completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["podman"], returncode=returncode, stdout=stdout, stderr=stderr)


def _seed_credentials(paths: FoundryPaths) -> None:
    set_secret("FOUNDRY_USERNAME", "dm_tester", paths)
    set_secret("FOUNDRY_PASSWORD", "test_password_123", paths)
    set_secret("FOUNDRY_ADMIN_KEY", "test_admin_key_456", paths)


def _seed_foundry_data(paths: FoundryPaths, world_title: str = "Barovia") -> None:
    world_dir = paths.data_dir / "Data" / "worlds" / "alpha"
    world_dir.mkdir(parents=True, exist_ok=True)
    (world_dir / "world.json").write_text(
        json.dumps({"id": "alpha", "title": world_title}),
        encoding="utf-8",
    )
    cfg_dir = paths.data_dir / "Config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "options.json").write_text(
        json.dumps({"world": "alpha", "version": "13.342"}),
        encoding="utf-8",
    )
    cache_dir = paths.data_dir / "container_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "FoundryVTT-13.zip").write_bytes(b"cached-release")
    logs_dir = paths.data_dir / "Logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "server.log").write_text("initial log\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. podman.py lifecycle coverage
# ---------------------------------------------------------------------------


def test_start_stack_wait_happy_path(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_credentials(isolated_xdg)
    cfg = AppConfig()
    cfg.tunnel.mode = "quick"
    cfg.server.inhibit_sleep = False

    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] in (["pod", "exists"], ["container", "exists"]):
            return _fake_completed(returncode=1)
        if cmd[1] == "inspect":
            return _fake_completed(
                stdout=json.dumps([{"State": {"Status": "running", "Running": True, "StartedAt": "2099-01-01T00:00:00Z"}}])
            )
        return _fake_completed(stdout="ok")

    monkeypatch.setattr("foundryctl.podman.subprocess.run", fake_run)

    probe_calls = {"n": 0}
    lock_free_during_wait: list[bool] = []

    def fake_http_health(host: str, port: int, *, timeout: float = 2.5) -> HealthProbeResult:
        try:
            with file_lock(isolated_xdg.stack_lock_file, blocking=False, reentrant=False):
                lock_free_during_wait.append(True)
        except BlockingIOError:
            lock_free_during_wait.append(False)
        probe_calls["n"] += 1
        if probe_calls["n"] == 1:
            return HealthProbeResult(healthy=False, error="starting up")
        return HealthProbeResult(healthy=True, http_status=200, version="13.342", world="alpha", users=2)

    tunnel_calls = {"n": 0}

    def fake_tunnel_metrics(metrics_port: int, timeout: float = 2.0, *, fetch_quicktunnel: bool = True) -> TunnelMetricsProbe:
        tunnel_calls["n"] += 1
        if tunnel_calls["n"] == 1:
            return TunnelMetricsProbe(reachable=True, ready=False, ready_status=503)
        return TunnelMetricsProbe(
            reachable=True,
            ready=True,
            ready_status=200,
            quick_url="https://cobalt-wyrm-8.trycloudflare.com",
        )

    slept: list[float] = []
    monkeypatch.setattr("foundryctl.podman.probe_http_health", fake_http_health)
    monkeypatch.setattr("foundryctl.podman.probe_tunnel_metrics", fake_tunnel_metrics)
    monkeypatch.setattr("foundryctl.podman.time.sleep", slept.append)

    srv, tun = start_stack(cfg, isolated_xdg, wait=True, wait_timeout=10)
    assert srv.state == "running"
    assert srv.healthy is True
    assert srv.active_world == "alpha"
    assert srv.active_users == 2
    assert tun.state == "connected"
    assert tun.public_url == "https://cobalt-wyrm-8.trycloudflare.com"
    assert probe_calls["n"] == 2
    assert slept == [1.0]
    assert lock_free_during_wait == [True, True]


def test_start_stack_wait_timeout_returns_starting(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_credentials(isolated_xdg)
    cfg = AppConfig()
    cfg.tunnel.mode = "none"
    cfg.server.inhibit_sleep = False
    cfg.server.startup_timeout_seconds = 60

    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] in (["pod", "exists"], ["container", "exists"]):
            return _fake_completed(returncode=1)
        if cmd[1] == "inspect":
            return _fake_completed(
                stdout=json.dumps([{"State": {"Status": "running", "Running": True, "StartedAt": "2099-01-01T00:00:00Z"}}])
            )
        return _fake_completed(stdout="ok")

    monkeypatch.setattr("foundryctl.podman.subprocess.run", fake_run)
    monkeypatch.setattr(
        "foundryctl.podman.probe_http_health",
        lambda host, port, timeout=2.5: HealthProbeResult(healthy=False, error="connection refused"),
    )

    clock = iter([100.0, 100.5, 102.0, 106.0])
    monkeypatch.setattr("foundryctl.podman.time.monotonic", lambda: next(clock, 200.0))
    slept: list[float] = []
    monkeypatch.setattr("foundryctl.podman.time.sleep", slept.append)

    srv, tun = start_stack(cfg, isolated_xdg, wait=True, wait_timeout=5)
    assert srv.state == "starting"
    assert srv.healthy is False
    assert srv.error == "connection refused"
    assert tun.enabled is False
    assert len(slept) == 2


@pytest.mark.parametrize("terminal_state", ["stopped", "error"])
def test_start_stack_wait_breaks_early_on_terminal_server_state(
    terminal_state: str,
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_credentials(isolated_xdg)
    cfg = AppConfig()
    cfg.tunnel.mode = "none"
    cfg.server.inhibit_sleep = False

    monkeypatch.setattr("foundryctl.podman._start_stack_locked", lambda c, p, allow_unprotected=False: {})
    monkeypatch.setattr(
        "foundryctl.podman.get_server_status",
        lambda c, probe_health=True: ServerStatus(state=terminal_state, healthy=False, error="crash" if terminal_state == "error" else None),
    )
    monkeypatch.setattr(
        "foundryctl.podman.get_tunnel_status",
        lambda c, secrets=None: TunnelStatus(enabled=False, mode="none", state="stopped"),
    )

    slept: list[float] = []
    monkeypatch.setattr("foundryctl.podman.time.sleep", slept.append)

    srv, _ = start_stack(cfg, isolated_xdg, wait=True, wait_timeout=30)
    assert srv.state == terminal_state
    assert slept == []


def test_stop_stack_removes_pod_secrets_and_stops_sleep_inhibitor(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AppConfig()
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)

    # Case 1: pod exists -> pod stop + pod rm -f + secret rm + stop_sleep_inhibitor
    recorded: list[list[str]] = []
    inhibit_stopped: list[FoundryPaths] = []

    def fake_run_pod_exists(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append(cmd)
        if cmd[1:3] == ["pod", "exists"]:
            return _fake_completed(returncode=0)
        return _fake_completed(stdout="ok")

    monkeypatch.setattr("foundryctl.podman.subprocess.run", fake_run_pod_exists)
    monkeypatch.setattr(
        "foundryctl.podman.stop_sleep_inhibitor",
        lambda p=None: (inhibit_stopped.append(p), {"stopped": True, "pid": 1234})[1],
    )

    res_pod = stop_stack(cfg, isolated_xdg)
    assert res_pod == {"stopped": True, "pod_removed": True}
    assert any(c[1:4] == ["pod", "stop", "-t"] and cfg.server.pod_name in c for c in recorded)
    assert any(c[1:4] == ["pod", "rm", "-f"] and cfg.server.pod_name in c for c in recorded)
    assert any(c[1:4] == ["secret", "rm", "--ignore"] and FOUNDRY_PODMAN_SECRET_NAME in c for c in recorded)
    assert any(c[1:4] == ["secret", "rm", "--ignore"] and TUNNEL_PODMAN_SECRET_NAME in c for c in recorded)
    assert inhibit_stopped == [isolated_xdg]

    # Case 2: pod missing, stray containers exist -> container rm -f + secret rm + stop_sleep_inhibitor
    recorded.clear()
    inhibit_stopped.clear()

    def fake_run_no_pod(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append(cmd)
        if cmd[1:3] == ["pod", "exists"]:
            return _fake_completed(returncode=1)
        if cmd[1:3] == ["container", "exists"]:
            return _fake_completed(returncode=0)
        return _fake_completed(stdout="ok")

    monkeypatch.setattr("foundryctl.podman.subprocess.run", fake_run_no_pod)
    res_fallback = stop_stack(cfg, isolated_xdg)
    assert res_fallback == {"stopped": True, "pod_removed": False}
    rm_cmds = [c for c in recorded if c[1:3] == ["rm", "-f"]]
    assert any(cfg.server.tunnel_container_name in c for c in rm_cmds)
    assert any(cfg.server.container_name in c for c in rm_cmds)
    assert any(c[1:4] == ["secret", "rm", "--ignore"] and FOUNDRY_PODMAN_SECRET_NAME in c for c in recorded)
    assert inhibit_stopped == [isolated_xdg]


def test_restart_stack_releases_lock_before_wait(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AppConfig()
    cfg.tunnel.mode = "none"

    events: list[tuple[str, bool]] = []

    def _is_lock_held() -> bool:
        try:
            with file_lock(isolated_xdg.stack_lock_file, blocking=False, reentrant=False):
                return False
        except BlockingIOError:
            return True

    def fake_stop(c: AppConfig, p: FoundryPaths | None = None) -> dict[str, Any]:
        events.append(("stop", _is_lock_held()))
        return {"stopped": True, "pod_removed": True}

    def fake_start_locked(c: AppConfig, p: FoundryPaths, *, allow_unprotected: bool = False) -> dict[str, str]:
        events.append(("start_locked", _is_lock_held()))
        return {}

    def fake_wait(
        c: AppConfig,
        p: FoundryPaths | None = None,
        *,
        secrets: dict[str, str] | None = None,
        wait_timeout: int | None = None,
    ) -> tuple[ServerStatus, TunnelStatus]:
        events.append(("wait", _is_lock_held()))
        return (
            ServerStatus(state="running", healthy=True),
            TunnelStatus(enabled=False, mode="none", state="stopped"),
        )

    monkeypatch.setattr("foundryctl.podman.stop_stack", fake_stop)
    monkeypatch.setattr("foundryctl.podman._start_stack_locked", fake_start_locked)
    monkeypatch.setattr("foundryctl.podman.wait_for_stack_ready", fake_wait)

    srv, tun = restart_stack(cfg, isolated_xdg, wait=True, wait_timeout=15)
    assert srv.state == "running"
    assert srv.healthy is True
    assert tun.enabled is False
    assert events == [("stop", True), ("start_locked", True), ("wait", False)]

    # Also verify wait=False skips wait_for_stack_ready and probes outside lock
    events.clear()
    monkeypatch.setattr(
        "foundryctl.podman.get_server_status",
        lambda c, probe_health=True: (events.append(("probe_server", _is_lock_held())), ServerStatus(state="starting"))[1],
    )
    monkeypatch.setattr(
        "foundryctl.podman.get_tunnel_status",
        lambda c, secrets=None: TunnelStatus(enabled=False, mode="none", state="stopped"),
    )
    srv_nw, _ = restart_stack(cfg, isolated_xdg, wait=False)
    assert srv_nw.state == "starting"
    assert events == [("stop", True), ("start_locked", True), ("probe_server", False)]


def test_pull_images_server_and_tunnel_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    pulled_cmds: list[list[str]] = []
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        pulled_cmds.append(cmd)
        return _fake_completed(stdout="pulled")

    monkeypatch.setattr("foundryctl.podman.subprocess.run", fake_run)

    # 1. Tunnel enabled (quick) -> pulls server + tunnel
    cfg_quick = AppConfig()
    cfg_quick.tunnel.mode = "quick"
    res_quick = pull_images(cfg_quick)
    assert res_quick == {"pulled": [cfg_quick.server.image, cfg_quick.tunnel.image]}
    assert pulled_cmds == [
        ["/usr/bin/podman", "pull", "--", cfg_quick.server.image],
        ["/usr/bin/podman", "pull", "--", cfg_quick.tunnel.image],
    ]

    # 2. Tunnel enabled (named) -> pulls server + tunnel
    pulled_cmds.clear()
    cfg_named = AppConfig()
    cfg_named.tunnel.mode = "named"
    cfg_named.tunnel.hostname = "vtt.example.org"
    res_named = pull_images(cfg_named)
    assert res_named == {"pulled": [cfg_named.server.image, cfg_named.tunnel.image]}

    # 3. Tunnel disabled (none) -> pulls server only
    pulled_cmds.clear()
    cfg_none = AppConfig()
    cfg_none.tunnel.mode = "none"
    res_none = pull_images(cfg_none)
    assert res_none == {"pulled": [cfg_none.server.image]}
    assert pulled_cmds == [["/usr/bin/podman", "pull", "--", cfg_none.server.image]]

    # 4. include_tunnel=False -> pulls server only even when tunnel enabled
    pulled_cmds.clear()
    res_no_tun = pull_images(cfg_quick, include_tunnel=False)
    assert res_no_tun == {"pulled": [cfg_quick.server.image]}


# ---------------------------------------------------------------------------
# 2. backups.py restore edge cases
# ---------------------------------------------------------------------------


def test_dirty_restore_clears_stale_data_and_config_preserves_cache_and_logs(
    isolated_xdg: FoundryPaths,
) -> None:
    _seed_foundry_data(isolated_xdg, world_title="Clean Snapshot")
    cfg = AppConfig()
    meta, _ = create_backup(cfg, isolated_xdg, label="clean", prune=False)

    # Dirty Data/, Config/, and add an extra top-level directory
    stale_ldb = isolated_xdg.data_dir / "Data" / "worlds" / "alpha" / "stale.ldb"
    stale_ldb.write_bytes(b"stale-leveldb")
    stale_world = isolated_xdg.data_dir / "Data" / "worlds" / "rogue" / "world.json"
    stale_world.parent.mkdir(parents=True, exist_ok=True)
    stale_world.write_text("{}", encoding="utf-8")

    stale_cfg = isolated_xdg.data_dir / "Config" / "stale-override.json"
    stale_cfg.write_text('{"bad": true}', encoding="utf-8")
    (isolated_xdg.data_dir / "Config" / "options.json").write_text('{"world": "rogue"}', encoding="utf-8")

    orphan_dir = isolated_xdg.data_dir / "OrphanTopLevel"
    orphan_dir.mkdir(parents=True, exist_ok=True)
    (orphan_dir / "leftover.txt").write_text("bye", encoding="utf-8")

    # Update excluded container_cache & Logs so we verify they are preserved intact
    (isolated_xdg.data_dir / "container_cache" / "FoundryVTT-13.zip").write_bytes(b"keep-cache-bytes")
    (isolated_xdg.data_dir / "Logs" / "recent.log").write_text("keep-recent-log\n", encoding="utf-8")

    res = restore_backup(meta.id, cfg, isolated_xdg, no_pre_backup=True)
    assert res["restored_id"] == meta.id

    # Stale files in Data/, Config/, and extra top-level entries are removed
    assert not stale_ldb.exists()
    assert not stale_world.exists()
    assert not stale_cfg.exists()
    assert not orphan_dir.exists()

    # Original snapshot contents restored
    restored_world = json.loads((isolated_xdg.data_dir / "Data" / "worlds" / "alpha" / "world.json").read_text("utf-8"))
    restored_opts = json.loads((isolated_xdg.data_dir / "Config" / "options.json").read_text("utf-8"))
    assert restored_world["title"] == "Clean Snapshot"
    assert restored_opts["world"] == "alpha"

    # container_cache and Logs preserved
    assert (isolated_xdg.data_dir / "container_cache" / "FoundryVTT-13.zip").read_bytes() == b"keep-cache-bytes"
    assert (isolated_xdg.data_dir / "Logs" / "server.log").read_text("utf-8") == "initial log\n"
    assert (isolated_xdg.data_dir / "Logs" / "recent.log").read_text("utf-8") == "keep-recent-log\n"


def test_restore_mid_extract_failure_preserves_live_data_and_cleans_temps(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_foundry_data(isolated_xdg, world_title="Archived World")
    cfg = AppConfig()
    meta, _ = create_backup(cfg, isolated_xdg, label="extract-fail", prune=False)

    world_json = isolated_xdg.data_dir / "Data" / "worlds" / "alpha" / "world.json"
    world_json.write_text(json.dumps({"id": "alpha", "title": "Current Live World"}), encoding="utf-8")

    def boom_extract(self: Any, member: Any, path: Any = ".", **kwargs: Any) -> None:
        raise OSError("simulated disk read failure mid-extract")

    monkeypatch.setattr(tarfile.TarFile, "extract", boom_extract)

    with pytest.raises(BackupError, match="Failed extracting backup"):
        restore_backup(meta.id, cfg, isolated_xdg, no_pre_backup=True)

    assert json.loads(world_json.read_text("utf-8"))["title"] == "Current Live World"
    assert list(isolated_xdg.data_dir.parent.glob(".restore-stage-*")) == []
    assert list(isolated_xdg.data_dir.parent.glob(".restore-rollback-*")) == []


def test_restore_mid_swap_rollback_failure_preserves_rollback_dir_and_reports_path(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_foundry_data(isolated_xdg, world_title="Backup Snapshot")
    cfg = AppConfig()
    meta, _ = create_backup(cfg, isolated_xdg, label="swap-rb-fail", prune=False)

    world_json = isolated_xdg.data_dir / "Data" / "worlds" / "alpha" / "world.json"
    world_json.write_text(json.dumps({"id": "alpha", "title": "Original Before Swap"}), encoding="utf-8")

    real_replace = os.replace

    def fail_swap_and_rollback(src: Any, dst: Any) -> None:
        src_s, dst_s = str(src), str(dst)
        # Fail while swapping staged Data in
        if ".restore-stage-" in src_s and dst_s.endswith("/Data"):
            raise OSError("ENOSPC during swap")
        # Also fail while rolling original Data back from rollback_dir
        if ".restore-rollback-" in src_s and dst_s.endswith("/Data"):
            raise OSError("EIO during rollback")
        real_replace(src, dst)

    monkeypatch.setattr("foundryctl.backups.os.replace", fail_swap_and_rollback)

    with pytest.raises(BackupError, match="Original data preserved at") as exc_info:
        restore_backup(meta.id, cfg, isolated_xdg, no_pre_backup=True)

    rollback_dirs = list(isolated_xdg.data_dir.parent.glob(".restore-rollback-*"))
    assert len(rollback_dirs) == 1
    rollback_dir = rollback_dirs[0]
    assert str(rollback_dir) in str(exc_info.value)
    assert "rollback encountered errors" in str(exc_info.value)

    # Staging dir was still cleaned up, rollback_dir kept with original Data intact
    assert list(isolated_xdg.data_dir.parent.glob(".restore-stage-*")) == []
    preserved_world = json.loads((rollback_dir / "Data" / "worlds" / "alpha" / "world.json").read_text("utf-8"))
    assert preserved_world["title"] == "Original Before Swap"
    # Config was successfully rolled back into data_dir
    assert (isolated_xdg.data_dir / "Config" / "options.json").exists()

    shutil.rmtree(rollback_dir, ignore_errors=True)


def test_restore_rejects_empty_and_excluded_only_archives(isolated_xdg: FoundryPaths) -> None:
    _seed_foundry_data(isolated_xdg, world_title="Untouched World")
    cfg = AppConfig()

    def _create_signed_archive(backup_id: str, entries: list[tuple[str, bytes]]) -> None:
        archive = isolated_xdg.backups_dir / f"{backup_id}.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            for name, payload in entries:
                info = tarfile.TarInfo(name=name)
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
        sha = hashlib.sha256(archive.read_bytes()).hexdigest()
        meta_doc = {
            "id": backup_id,
            "created_at": "2026-12-18T00:00:00Z",
            "label": backup_id,
            "filename": f"{backup_id}.tar.gz",
            "size_bytes": archive.stat().st_size,
            "sha256": sha,
            "foundry_version": None,
        }
        (isolated_xdg.backups_dir / f"{backup_id}.json").write_text(json.dumps(meta_doc), encoding="utf-8")

    # 1. Completely empty archive
    _create_signed_archive("truly-empty", [])
    with pytest.raises(BackupError, match="no restorable top-level entries"):
        restore_backup("truly-empty", cfg, isolated_xdg, no_pre_backup=True)

    # 2. Archive containing only excluded/hidden top-level entries
    _create_signed_archive(
        "excluded-only",
        [
            ("container_cache/foo.zip", b"x"),
            ("Logs/old.log", b"y"),
            (".hidden", b"z"),
        ],
    )
    with pytest.raises(BackupError, match="no restorable top-level entries"):
        restore_backup("excluded-only", cfg, isolated_xdg, no_pre_backup=True)

    # Original live data remained completely untouched
    world = json.loads((isolated_xdg.data_dir / "Data" / "worlds" / "alpha" / "world.json").read_text("utf-8"))
    assert world["title"] == "Untouched World"


# ---------------------------------------------------------------------------
# 3. CLI subcommands via CliRunner (mocked podman/agent/watchdog)
# ---------------------------------------------------------------------------


def _sample_status_payload(
    *,
    overall: str = "running",
    server_state: str = "running",
    healthy: bool = True,
    world: str | None = "barovia",
    users: int | None = 3,
    public_url: str | None = "https://amber-owl-4.trycloudflare.com",
) -> StatusPayload:
    return StatusPayload(
        schema_version=1,
        updated_at="2026-12-18T00:00:00Z",
        overall=overall,  # type: ignore[arg-type]
        server=ServerStatus(
            state=server_state,  # type: ignore[arg-type]
            healthy=healthy,
            active_world=world,
            active_users=users,
            foundry_version="13.342",
        ),
        tunnel=TunnelStatus(
            enabled=True,
            mode="quick",
            state="connected" if public_url else "stopped",
            public_url=public_url,
        ),
    )


def test_cli_start_stop_restart_subcommands(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actions: list[tuple[str, Any]] = []

    monkeypatch.setattr(
        "foundryctl.cli.server.set_desired_state",
        lambda state, paths: actions.append(("desired", state)),
    )
    monkeypatch.setattr(
        "foundryctl.cli.server.start_stack",
        lambda cfg, paths, wait=True, allow_unprotected=False: (
            actions.append(("start_stack", (wait, allow_unprotected))),
            (ServerStatus(state="starting"), TunnelStatus(state="starting")),
        )[1],
    )
    monkeypatch.setattr(
        "foundryctl.cli.server.stop_stack",
        lambda cfg, paths: (actions.append(("stop_stack", True)), {"stopped": True, "pod_removed": True})[1],
    )
    monkeypatch.setattr(
        "foundryctl.cli.server.restart_stack",
        lambda cfg, paths, wait=True, allow_unprotected=False: (
            actions.append(("restart_stack", (wait, allow_unprotected))),
            (ServerStatus(state="starting"), TunnelStatus(state="starting")),
        )[1],
    )
    monkeypatch.setattr(
        "foundryctl.cli.server.wait_for_stack_ready",
        lambda cfg, paths: (
            actions.append(("wait_ready", True)),
            (ServerStatus(state="running", healthy=True), TunnelStatus(state="connected")),
        )[1],
    )
    monkeypatch.setattr(
        "foundryctl.cli.server.check_active_users_guard",
        lambda cfg, yes=False, json_mode=False, action="stop": (actions.append(("guard", (action, yes))), 0)[1],
    )
    monkeypatch.setattr(
        "foundryctl.cli.server.refresh_status",
        lambda cfg, paths, probe_health=True, write_state=True: _sample_status_payload(
            overall="running" if probe_health else "stopped",
            server_state="running" if probe_health else "stopped",
            healthy=probe_health,
            public_url="https://amber-owl-4.trycloudflare.com" if probe_health else None,
        ),
    )

    # start --json (waits by default)
    r_start = runner.invoke(app, ["start", "--json"])
    assert r_start.exit_code == 0, r_start.output
    assert StatusPayload.model_validate(json.loads(r_start.output)).overall == "running"
    assert ("wait_ready", True) in actions

    # start --no-wait (human output, skips wait)
    actions.clear()
    r_start_nw = runner.invoke(app, ["start", "--no-wait"])
    assert r_start_nw.exit_code == 0, r_start_nw.output
    assert "FoundryVTT Status" in r_start_nw.output
    assert ("wait_ready", True) not in actions

    # stop --yes --json & human
    actions.clear()
    r_stop = runner.invoke(app, ["stop", "--yes", "--json"])
    assert r_stop.exit_code == 0, r_stop.output
    assert json.loads(r_stop.output)["overall"] == "stopped"
    assert ("guard", ("stop", True)) in actions
    assert ("desired", "stopped") in actions
    assert ("stop_stack", True) in actions

    r_stop_h = runner.invoke(app, ["stop", "--yes"])
    assert r_stop_h.exit_code == 0, r_stop_h.output

    # restart --yes --json & restart --yes --no-wait (human)
    actions.clear()
    r_restart = runner.invoke(app, ["restart", "--yes", "--json"])
    assert r_restart.exit_code == 0, r_restart.output
    assert json.loads(r_restart.output)["overall"] == "running"
    assert ("guard", ("restart", True)) in actions
    assert ("restart_stack", (False, False)) in actions
    assert ("wait_ready", True) in actions

    actions.clear()
    r_restart_nw = runner.invoke(app, ["restart", "--yes", "--no-wait"])
    assert r_restart_nw.exit_code == 0, r_restart_nw.output
    assert ("wait_ready", True) not in actions


def test_cli_health_healthy_and_unhealthy(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "foundryctl.cli.server.probe_http_health",
        lambda host, port: HealthProbeResult(
            healthy=True,
            http_status=200,
            active=True,
            version="13.342",
            world="barovia",
            system="dnd5e",
            users=2,
        ),
    )

    r_ok_json = runner.invoke(app, ["health", "--json"])
    assert r_ok_json.exit_code == 0, r_ok_json.output
    ok_data = json.loads(r_ok_json.output)
    assert ok_data["healthy"] is True
    assert ok_data["world"] == "barovia"
    assert ok_data["users"] == 2

    r_ok_human = runner.invoke(app, ["health"])
    assert r_ok_human.exit_code == 0, r_ok_human.output
    assert "HEALTHY" in r_ok_human.output

    monkeypatch.setattr(
        "foundryctl.cli.server.probe_http_health",
        lambda host, port: HealthProbeResult(healthy=False, http_status=503, error="HTTP 503"),
    )

    r_bad_json = runner.invoke(app, ["health", "--json"])
    assert r_bad_json.exit_code == 1
    bad_data = json.loads(r_bad_json.output)
    assert bad_data["healthy"] is False
    assert bad_data["error"] == "HTTP 503"

    r_bad_human = runner.invoke(app, ["health"])
    assert r_bad_human.exit_code == 1
    assert "UNHEALTHY" in r_bad_human.output


def test_cli_modules_install_remove_enable_disable_and_systems_remove(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, ...]] = []

    monkeypatch.setattr(
        "foundryctl.cli.packages.install_package",
        lambda url, kind, paths: (
            calls.append(("install", kind, url)),
            {"id": "dice-so-nice", "title": "Dice So Nice", "version": "5.1.0", "kind": kind},
        )[1],
    )
    monkeypatch.setattr(
        "foundryctl.cli.packages.remove_package",
        lambda pkg_id, kind, paths: (
            calls.append(("remove", kind, pkg_id)),
            {"id": pkg_id, "kind": kind, "removed": True},
        )[1],
    )
    monkeypatch.setattr(
        "foundryctl.cli.packages.set_module_enabled",
        lambda mod_id, enabled, world_id=None, paths=None: (
            calls.append(("toggle", mod_id, enabled, world_id)),
            {
                "module": mod_id,
                "enabled": enabled,
                "world": world_id or "barovia",
                "message": f"Module {mod_id} {'enabled' if enabled else 'disabled'}.",
            },
        )[1],
    )

    # modules install
    r_inst_j = runner.invoke(app, ["modules", "install", "https://example.org/dsn/module.json", "--json"])
    assert r_inst_j.exit_code == 0, r_inst_j.output
    assert json.loads(r_inst_j.output)["ok"] is True
    assert json.loads(r_inst_j.output)["id"] == "dice-so-nice"

    r_inst_h = runner.invoke(app, ["modules", "install", "https://example.org/dsn/module.json"])
    assert r_inst_h.exit_code == 0, r_inst_h.output
    assert "Installed module" in r_inst_h.output

    # modules enable & disable
    r_en = runner.invoke(app, ["modules", "enable", "dice-so-nice", "--world", "barovia", "--json"])
    assert r_en.exit_code == 0, r_en.output
    assert json.loads(r_en.output)["enabled"] is True

    r_dis = runner.invoke(app, ["modules", "disable", "dice-so-nice", "--world", "barovia", "--json"])
    assert r_dis.exit_code == 0, r_dis.output
    assert json.loads(r_dis.output)["enabled"] is False

    r_en_h = runner.invoke(app, ["modules", "enable", "dice-so-nice"])
    assert r_en_h.exit_code == 0
    r_dis_h = runner.invoke(app, ["modules", "disable", "dice-so-nice"])
    assert r_dis_h.exit_code == 0

    # modules remove requires --yes non-interactively
    r_rm_no_yes = runner.invoke(app, ["modules", "remove", "dice-so-nice", "--json"])
    assert r_rm_no_yes.exit_code != 0
    assert json.loads(r_rm_no_yes.output)["code"] == "confirmation_required"

    r_rm_mod = runner.invoke(app, ["modules", "remove", "dice-so-nice", "--yes", "--json"])
    assert r_rm_mod.exit_code == 0, r_rm_mod.output
    assert json.loads(r_rm_mod.output)["removed"] is True

    r_rm_mod_h = runner.invoke(app, ["modules", "remove", "dice-so-nice", "--yes"])
    assert r_rm_mod_h.exit_code == 0
    assert "Removed module" in r_rm_mod_h.output

    # systems remove requires --yes non-interactively
    r_srm_no_yes = runner.invoke(app, ["systems", "remove", "dnd5e", "--json"])
    assert r_srm_no_yes.exit_code != 0
    assert json.loads(r_srm_no_yes.output)["code"] == "confirmation_required"

    r_srm = runner.invoke(app, ["systems", "remove", "dnd5e", "--yes", "--json"])
    assert r_srm.exit_code == 0, r_srm.output
    assert json.loads(r_srm.output)["id"] == "dnd5e"

    r_srm_h = runner.invoke(app, ["systems", "remove", "dnd5e", "--yes"])
    assert r_srm_h.exit_code == 0
    assert "Removed system" in r_srm_h.output

    assert ("install", "module", "https://example.org/dsn/module.json") in calls
    assert ("toggle", "dice-so-nice", True, "barovia") in calls
    assert ("toggle", "dice-so-nice", False, "barovia") in calls
    assert ("remove", "module", "dice-so-nice") in calls
    assert ("remove", "system", "dnd5e") in calls


def test_cli_watchdog_start_stop_status(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prefer_systemd_flags: list[bool] = []

    monkeypatch.setattr(
        "foundryctl.cli.watchdog.start_watchdog",
        lambda cfg, paths, prefer_systemd=True: (
            prefer_systemd_flags.append(prefer_systemd),
            WatchdogStatus(
                running=True,
                pid=9001,
                managed_by="systemd-user" if prefer_systemd else "pid",
                restart_count=0,
            ),
        )[1],
    )
    monkeypatch.setattr(
        "foundryctl.cli.watchdog.stop_watchdog",
        lambda cfg, paths: {"stopped": True, "pid": 9001},
    )
    monkeypatch.setattr(
        "foundryctl.cli.watchdog.get_watchdog_status",
        lambda cfg, paths: WatchdogStatus(running=True, pid=9001, managed_by="pid", restart_count=2),
    )
    monkeypatch.setattr(
        "foundryctl.cli.watchdog.refresh_status",
        lambda cfg, paths, probe_health=False: _sample_status_payload(),
    )

    r_start = runner.invoke(app, ["watchdog", "start", "--json"])
    assert r_start.exit_code == 0, r_start.output
    assert json.loads(r_start.output)["running"] is True
    assert json.loads(r_start.output)["managed_by"] == "systemd-user"

    r_start_nosys = runner.invoke(app, ["watchdog", "start", "--no-systemd"])
    assert r_start_nosys.exit_code == 0, r_start_nosys.output
    assert "Watchdog started" in r_start_nosys.output
    assert prefer_systemd_flags == [True, False]

    r_st_j = runner.invoke(app, ["watchdog", "status", "--json"])
    assert r_st_j.exit_code == 0, r_st_j.output
    assert json.loads(r_st_j.output)["restart_count"] == 2

    r_st_h = runner.invoke(app, ["watchdog", "status"])
    assert r_st_h.exit_code == 0, r_st_h.output
    assert "running" in r_st_h.output

    r_stop_j = runner.invoke(app, ["watchdog", "stop", "--json"])
    assert r_stop_j.exit_code == 0, r_stop_j.output
    assert json.loads(r_stop_j.output)["stopped"] is True

    r_stop_h = runner.invoke(app, ["watchdog", "stop"])
    assert r_stop_h.exit_code == 0, r_stop_h.output
    assert "Watchdog stopped" in r_stop_h.output


def test_cli_agent_open_stop_status_diagnose(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    open_args: list[tuple[str | None, str | None]] = []
    notifications: list[tuple[str, str, str]] = []
    diag_contexts: list[dict[str, Any]] = []

    monkeypatch.setattr(
        "foundryctl.cli.agent.open_agent",
        lambda cfg, paths, model=None, effort=None: (
            open_args.append((model, effort)),
            {"action": "focused", "pid": 4242, "window_address": "0xabc123"},
        )[1],
    )
    monkeypatch.setattr(
        "foundryctl.cli.agent.stop_agent",
        lambda cfg, paths: {"stopped": True, "pid": 4242},
    )
    monkeypatch.setattr(
        "foundryctl.cli.agent.get_agent_status",
        lambda cfg, paths: AgentStatus(
            active=True,
            pid=4242,
            window_address="0xabc123",
            escalation_enabled=True,
            last_diagnosis_at="2026-12-18T00:00:00Z",
            last_diagnosis_summary="Podman memory limit was exceeded.",
        ),
    )
    monkeypatch.setattr(
        "foundryctl.cli.agent.refresh_status",
        lambda cfg, paths, probe_health=False: _sample_status_payload(),
    )
    monkeypatch.setattr(
        "foundryctl.cli.agent.run_doctor",
        lambda cfg, paths: DoctorReport(
            ok=True,
            checked_at="2026-12-18T00:00:00Z",
            checks=[DoctorCheck(name="podman", status="ok", message="ok")],
        ),
    )
    monkeypatch.setattr(
        "foundryctl.cli.agent.collect_diagnostic_inventory",
        lambda paths: {"worlds": ["barovia"], "modules": [], "systems": ["dnd5e"]},
    )
    monkeypatch.setattr(
        "foundryctl.cli.agent.get_container_logs",
        lambda name, tail=60, secrets=None: f"logs-for-{name}",
    )
    monkeypatch.setattr(
        "foundryctl.cli.agent.agent_diagnose",
        lambda cfg, paths, reason=None, context=None: (
            diag_contexts.append({"reason": reason, "context": context}),
            {
                "ok": True,
                "reason": reason,
                "diagnosed_at": "2026-12-18T00:05:00Z",
                "summary": "All systems nominal.",
            },
        )[1],
    )
    monkeypatch.setattr(
        "foundryctl.cli.agent.send_desktop_notification",
        lambda headline, desc, urgency="normal": (notifications.append((headline, desc, urgency)), True)[1],
    )

    # agent open (--json & human)
    r_open_j = runner.invoke(app, ["agent", "open", "--model", "gemini-2.5-pro", "--effort", "high", "--json"])
    assert r_open_j.exit_code == 0, r_open_j.output
    assert json.loads(r_open_j.output)["window_address"] == "0xabc123"
    assert open_args == [("gemini-2.5-pro", "high")]

    r_open_h = runner.invoke(app, ["agent", "open"])
    assert r_open_h.exit_code == 0, r_open_h.output
    assert "focused" in r_open_h.output

    # agent status (--json & human with diagnosis panel)
    r_st_j = runner.invoke(app, ["agent", "status", "--json"])
    assert r_st_j.exit_code == 0, r_st_j.output
    assert json.loads(r_st_j.output)["active"] is True

    r_st_h = runner.invoke(app, ["agent", "status"])
    assert r_st_h.exit_code == 0, r_st_h.output
    assert "Podman memory limit" in r_st_h.output

    # agent diagnose (--json & human)
    r_diag_j = runner.invoke(app, ["agent", "diagnose", "--reason", "health timeout", "--json"])
    assert r_diag_j.exit_code == 0, r_diag_j.output
    assert json.loads(r_diag_j.output)["summary"] == "All systems nominal."
    assert diag_contexts[0]["reason"] == "health timeout"
    assert set(diag_contexts[0]["context"].keys()) == {"status", "doctor", "inventory", "server_logs", "tunnel_logs"}

    r_diag_h = runner.invoke(app, ["agent", "diagnose"])
    assert r_diag_h.exit_code == 0, r_diag_h.output
    assert "All systems nominal." in r_diag_h.output

    # agent stop (--json & human)
    r_stop_j = runner.invoke(app, ["agent", "stop", "--json"])
    assert r_stop_j.exit_code == 0, r_stop_j.output
    assert json.loads(r_stop_j.output)["stopped"] is True

    r_stop_h = runner.invoke(app, ["agent", "stop"])
    assert r_stop_h.exit_code == 0, r_stop_h.output
    assert "Operator agent stopped" in r_stop_h.output

    # agent open --notify-on-error sends critical desktop notification on failure
    def fail_open(cfg: Any, paths: Any, model: Any = None, effort: Any = None) -> Any:
        raise AgentError("agy binary not found")

    monkeypatch.setattr("foundryctl.cli.agent.open_agent", fail_open)
    r_open_err = runner.invoke(app, ["agent", "open", "--notify-on-error", "--json"])
    assert r_open_err.exit_code != 0
    assert json.loads(r_open_err.output)["code"] == "agent_error"
    assert len(notifications) == 1
    assert notifications[0][0] == "FoundryVTT Operator Error"
    assert "agy binary not found" in notifications[0][1]
    assert notifications[0][2] == "critical"


def test_cli_tunnel_restart_and_status_notify(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wait_flags: list[bool] = []
    notifications: list[tuple[str, str, str]] = []

    monkeypatch.setattr(
        "foundryctl.cli.server.restart_tunnel",
        lambda cfg, paths, secrets, wait=True: (
            wait_flags.append(wait),
            TunnelStatus(
                enabled=True,
                mode="quick",
                state="connected" if wait else "starting",
                public_url="https://jade-phoenix-9.trycloudflare.com" if wait else None,
            ),
        )[1],
    )
    monkeypatch.setattr(
        "foundryctl.cli.server.refresh_status",
        lambda cfg, paths, probe_health=True, write_state=True: _sample_status_payload(
            overall="running",
            world="barovia",
            users=3,
            public_url="https://jade-phoenix-9.trycloudflare.com",
        ),
    )
    monkeypatch.setattr(
        "foundryctl.cli.server.read_cached_status",
        lambda cfg, paths: _sample_status_payload(
            overall="error",
            server_state="error",
            healthy=False,
            world=None,
            users=None,
            public_url=None,
        ),
    )
    monkeypatch.setattr(
        "foundryctl.cli.server.send_desktop_notification",
        lambda headline, desc, urgency="normal": (notifications.append((headline, desc, urgency)), True)[1],
    )

    # tunnel restart --json (wait=True) & --no-wait (human, wait=False)
    r_tr_j = runner.invoke(app, ["tunnel", "restart", "--json"])
    assert r_tr_j.exit_code == 0, r_tr_j.output
    tr_data = json.loads(r_tr_j.output)
    assert tr_data["ok"] is True
    assert tr_data["tunnel"]["public_url"] == "https://jade-phoenix-9.trycloudflare.com"

    r_tr_nw = runner.invoke(app, ["tunnel", "restart", "--no-wait"])
    assert r_tr_nw.exit_code == 0, r_tr_nw.output
    assert "Tunnel restarted" in r_tr_nw.output
    assert wait_flags == [True, False]

    # status --notify --json (normal urgency with world, users, and public URL)
    r_st_norm = runner.invoke(app, ["status", "--notify", "--json"])
    assert r_st_norm.exit_code == 0, r_st_norm.output
    assert json.loads(r_st_norm.output)["overall"] == "running"
    assert len(notifications) == 1
    assert notifications[0][0] == "FoundryVTT: RUNNING"
    assert "World: barovia" in notifications[0][1]
    assert "Users: 3" in notifications[0][1]
    assert "https://jade-phoenix-9.trycloudflare.com" in notifications[0][1]
    assert notifications[0][2] == "normal"

    # status --notify --state-only on overall="error" -> critical urgency
    r_st_err = runner.invoke(app, ["status", "--state-only", "--notify"])
    assert r_st_err.exit_code == 0, r_st_err.output
    assert len(notifications) == 2
    assert notifications[1][0] == "FoundryVTT: ERROR"
    assert notifications[1][2] == "critical"
