"""Tests for Podman pod/container orchestration, secret env-file isolation, and Cloudflare Tunnel."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

from foundryctl.errors import ConfigError, PodmanError, TunnelError
from foundryctl.models import AppConfig
from foundryctl.paths import FoundryPaths, file_lock
from foundryctl.podman import (
    FOUNDRY_PODMAN_SECRET_NAME,
    TUNNEL_PODMAN_SECRET_NAME,
    TunnelMetricsProbe,
    get_image_digests,
    get_server_status,
    get_tunnel_status,
    parse_quick_tunnel_url,
    probe_http_health,
    probe_tunnel_metrics,
    restart_stack,
    restart_tunnel,
    start_sleep_inhibitor,
    start_stack,
    stop_sleep_inhibitor,
    stop_stack,
    wait_for_stack_ready,
)
from foundryctl.secrets import set_secret
from foundryctl.status import refresh_status, run_doctor


def _fake_completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["podman"], returncode=returncode, stdout=stdout, stderr=stderr)


def test_parse_quick_tunnel_url() -> None:
    sample_logs = """
    2026-12-13T21:00:00Z INF Requesting new quick Tunnel on trycloudflare.com...
    2026-12-13T21:00:00Z INF Connected to https://api.trycloudflare.com/tunnel
    2026-12-13T21:00:00Z INF +--------------------------------------------------------------------+
    2026-12-13T21:00:00Z INF |  Your quick Tunnel has been created! Visit it at:                  |
    2026-12-13T21:00:00Z INF |  https://amber-dragon-42.trycloudflare.com                         |
    2026-12-13T21:00:00Z INF +--------------------------------------------------------------------+
    """
    assert parse_quick_tunnel_url(sample_logs) == "https://amber-dragon-42.trycloudflare.com"
    # M2: reserved subdomains and non-multi-word slugs must never match
    assert parse_quick_tunnel_url("https://api.trycloudflare.com") is None
    assert parse_quick_tunnel_url("https://www.trycloudflare.com") is None
    assert parse_quick_tunnel_url("https://dash.trycloudflare.com") is None
    assert parse_quick_tunnel_url("https://singleword.trycloudflare.com") is None
    assert parse_quick_tunnel_url("no url here") is None


def test_start_stack_uses_podman_secrets_and_hardening_flags(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_secret("FOUNDRY_USERNAME", "dm_alice", isolated_xdg)
    set_secret("FOUNDRY_PASSWORD", "ultra_secret_pw_999", isolated_xdg)
    set_secret("FOUNDRY_ADMIN_KEY", "admin_secret_key_777", isolated_xdg)
    set_secret("FOUNDRY_LICENSE_KEY", "LIC-SECRET-1234", isolated_xdg)
    set_secret("CLOUDFLARE_TUNNEL_TOKEN", "cf_secret_token_888", isolated_xdg)

    cfg = AppConfig()
    cfg.tunnel.mode = "named"
    cfg.tunnel.hostname = "vtt.example.org"
    cfg.tunnel.protocol = "http2"
    cfg.tunnel.metrics_port = 2042

    recorded_cmds: list[list[str]] = []
    created_secrets: dict[str, str] = {}

    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(cmd)
        # Verify NO secret value ever appears in CLI argv!
        joined = " ".join(cmd)
        assert "ultra_secret_pw_999" not in joined
        assert "admin_secret_key_777" not in joined
        assert "LIC-SECRET-1234" not in joined
        assert "cf_secret_token_888" not in joined
        assert "dm_alice" not in joined
        assert "--env-file" not in cmd

        if cmd[1:4] == ["secret", "create", "--replace"]:
            secret_name = cmd[4]
            assert cmd[5] == "-"
            created_secrets[secret_name] = kwargs.get("input", "")
            return _fake_completed(stdout="secret-id")

        if cmd[1:3] == ["pod", "exists"]:
            return _fake_completed(returncode=1)
        if cmd[1:3] == ["container", "exists"]:
            return _fake_completed(returncode=1)
        if cmd[1] == "inspect":
            container = cmd[-1]
            return _fake_completed(
                stdout=json.dumps([
                    {
                        "State": {"Status": "running", "Running": True, "StartedAt": "2026-12-13T21:00:00Z"},
                        "Config": {"Image": cfg.server.image if container == cfg.server.container_name else cfg.tunnel.image},
                    }
                ])
            )
        return _fake_completed(stdout="ok")

    monkeypatch.setattr("foundryctl.podman.subprocess.run", fake_run)
    monkeypatch.setattr(
        "foundryctl.podman.probe_http_health",
        lambda host, port, timeout=2.5: type(
            "Probe",
            (),
            {"healthy": True, "world": "curse-of-strahd", "version": "12.331", "users": 3},
        )(),
    )
    monkeypatch.setattr(
        "foundryctl.podman.probe_tunnel_metrics",
        lambda metrics_port, timeout=2.0, fetch_quicktunnel=True: TunnelMetricsProbe(
            reachable=True,
            ready=True,
            ready_status=200,
        ),
    )

    srv, tun = start_stack(cfg, isolated_xdg, wait=False)
    assert srv.state == "running"
    assert srv.healthy is True
    assert srv.active_world == "curse-of-strahd"
    assert srv.active_users == 3
    assert tun.state == "connected"
    assert tun.public_url == "https://vtt.example.org"

    # Verify Podman secrets were created via stdin with expected JSON/token payloads
    assert FOUNDRY_PODMAN_SECRET_NAME in created_secrets
    foundry_secret_json = json.loads(created_secrets[FOUNDRY_PODMAN_SECRET_NAME])
    assert foundry_secret_json["foundry_password"] == "ultra_secret_pw_999"
    assert foundry_secret_json["foundry_admin_key"] == "admin_secret_key_777"
    assert foundry_secret_json["foundry_license_key"] == "LIC-SECRET-1234"
    assert foundry_secret_json["foundry_username"] == "dm_alice"
    assert "CLOUDFLARE_TUNNEL_TOKEN" not in foundry_secret_json
    assert created_secrets[TUNNEL_PODMAN_SECRET_NAME] == "cf_secret_token_888"

    # Verify B1 (--userns=keep-id) and loopback metrics port publish on pod create
    pod_create_cmds = [c for c in recorded_cmds if c[1:3] == ["pod", "create"]]
    assert len(pod_create_cmds) == 1
    assert "--userns=keep-id" in pod_create_cmds[0]
    assert "127.0.0.1:2042:2042" in pod_create_cmds[0]

    # Verify hardening flags & secret mounts on server container
    server_run = [c for c in recorded_cmds if c[1] == "run" and cfg.server.container_name in c][0]
    assert "--cap-drop=ALL" in server_run
    assert "--security-opt=no-new-privileges:true" in server_run
    assert f"--pids-limit={cfg.server.pids_limit}" in server_run
    assert f"--memory={cfg.server.memory_limit}" in server_run
    assert f"--log-opt=max-size={cfg.server.log_max_size}" in server_run
    assert "--health-cmd" in server_run
    assert (
        f"{FOUNDRY_PODMAN_SECRET_NAME},type=mount,target=/run/secrets/config.json,"
        f"mode=0400,uid={os.getuid()},gid={os.getgid()}"
    ) in server_run
    assert not any(arg.startswith("CONTAINER_SECRETS=") for arg in server_run)
    assert server_run[server_run.index("--") + 1] == cfg.server.image

    # Verify hardening flags & env secret on tunnel container
    tunnel_run = [c for c in recorded_cmds if c[1] == "run" and cfg.server.tunnel_container_name in c][0]
    assert "--cap-drop=ALL" in tunnel_run
    assert "--security-opt=no-new-privileges:true" in tunnel_run
    assert "--read-only" in tunnel_run
    assert f"--pids-limit={cfg.tunnel.pids_limit}" in tunnel_run
    assert f"--memory={cfg.tunnel.memory_limit}" in tunnel_run
    assert f"--log-opt=max-size={cfg.server.log_max_size}" in tunnel_run
    assert f"{TUNNEL_PODMAN_SECRET_NAME},type=env,target=TUNNEL_TOKEN" in tunnel_run
    assert tunnel_run[tunnel_run.index("--") + 1] == cfg.tunnel.image
    assert "--metrics" in tunnel_run
    assert "0.0.0.0:2042" in tunnel_run
    assert "--protocol" in tunnel_run
    assert "http2" in tunnel_run

    # No ephemeral runtime secret env files left behind
    assert list(isolated_xdg.runtime_dir.glob("foundryctl-env-*.env")) == []


def test_named_tunnel_requires_hostname_and_token(isolated_xdg: FoundryPaths) -> None:
    set_secret("FOUNDRY_USERNAME", "dm", isolated_xdg)
    set_secret("FOUNDRY_PASSWORD", "pw", isolated_xdg)

    cfg = AppConfig()
    cfg.tunnel.mode = "named"
    cfg.tunnel.hostname = None
    with pytest.raises(TunnelError, match="tunnel.hostname"):
        start_stack(cfg, isolated_xdg, wait=False)

    cfg.tunnel.hostname = "vtt.example.org"
    with pytest.raises(TunnelError, match="CLOUDFLARE_TUNNEL_TOKEN"):
        start_stack(cfg, isolated_xdg, wait=False)


def test_start_stack_requires_credentials_when_no_existing_data(isolated_xdg: FoundryPaths) -> None:
    cfg = AppConfig()
    cfg.tunnel.mode = "none"
    with pytest.raises(PodmanError, match="credentials"):
        start_stack(cfg, isolated_xdg, wait=False)


def test_quick_tunnel_status_parses_logs_and_probe_http_health(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AppConfig()
    cfg.tunnel.mode = "quick"
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "inspect":
            return _fake_completed(
                stdout=json.dumps([{"State": {"Status": "running", "Running": True, "ExitCode": 0}}])
            )
        if cmd[1:3] == ["container", "exists"]:
            return _fake_completed(returncode=0)
        if cmd[1] == "logs":
            return _fake_completed(stderr="INF | https://silver-mimic-7.trycloudflare.com |")
        return _fake_completed()

    monkeypatch.setattr("foundryctl.podman.subprocess.run", fake_run)
    # 1. /quicktunnel preferred when /ready == 200
    monkeypatch.setattr(
        "foundryctl.podman.probe_tunnel_metrics",
        lambda metrics_port, timeout=2.0, fetch_quicktunnel=True: TunnelMetricsProbe(
            reachable=True,
            ready=True,
            ready_status=200,
            quick_url="https://bright-owl-9.trycloudflare.com",
        ),
    )
    tun_qt = get_tunnel_status(cfg)
    assert tun_qt.state == "connected"
    assert tun_qt.public_url == "https://bright-owl-9.trycloudflare.com"

    # 2. Fallback to log regex when /quicktunnel unavailable while /ready == 200
    monkeypatch.setattr(
        "foundryctl.podman.probe_tunnel_metrics",
        lambda metrics_port, timeout=2.0, fetch_quicktunnel=True: TunnelMetricsProbe(
            reachable=True,
            ready=True,
            ready_status=200,
            quick_url=None,
        ),
    )
    tun = get_tunnel_status(cfg)
    assert tun.state == "connected"
    assert tun.public_url == "https://silver-mimic-7.trycloudflare.com"

    # Test HTTP health probe parsing Foundry /api/status JSON
    class FakeResp:
        status = 200

        def __enter__(self) -> "FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def read(self, _n: int = -1) -> bytes:
            return json.dumps({"active": True, "version": "12.331", "world": "faerun", "users": 4}).encode()

    monkeypatch.setattr("foundryctl.podman.urllib.request.urlopen", lambda req, timeout=2.5: FakeResp())
    probe = probe_http_health("127.0.0.1", 30000)
    assert probe.healthy is True
    assert probe.version == "12.331"
    assert probe.world == "faerun"
    assert probe.users == 4

    # Server status uses probe and exposes active_users
    srv = get_server_status(cfg, probe_health=True)
    assert srv.healthy is True
    assert srv.foundry_version == "12.331"
    assert srv.active_world == "faerun"
    assert srv.active_users == 4


def test_quick_tunnel_error_detection_and_bounded_starting_timeout(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AppConfig()
    cfg.tunnel.mode = "quick"
    cfg.tunnel.url_timeout_seconds = 30
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)

    # M2: ERR ... quick Tunnel in logs transitions to state="error" immediately
    def fake_run_err(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "inspect":
            return _fake_completed(
                stdout=json.dumps([{"State": {"Status": "running", "Running": True, "StartedAt": "2099-01-01T00:00:00Z"}}])
            )
        if cmd[1:3] == ["container", "exists"]:
            return _fake_completed(returncode=0)
        if cmd[1] == "logs":
            return _fake_completed(stderr="2026-12-13T21:00:00Z ERR failed to request quick Tunnel: 429 Too Many Requests")
        return _fake_completed()

    monkeypatch.setattr("foundryctl.podman.subprocess.run", fake_run_err)
    tun_err = get_tunnel_status(cfg)
    assert tun_err.state == "error"
    assert tun_err.error and "quick Tunnel" in tun_err.error

    # M3: Container running past url_timeout_seconds with no URL transitions from starting -> error
    def fake_run_timeout(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "inspect":
            return _fake_completed(
                stdout=json.dumps([{"State": {"Status": "running", "Running": True, "StartedAt": "2020-01-01T00:00:00Z"}}])
            )
        if cmd[1:3] == ["container", "exists"]:
            return _fake_completed(returncode=0)
        if cmd[1] == "logs":
            return _fake_completed(stdout="INF still waiting...")
        return _fake_completed()

    monkeypatch.setattr("foundryctl.podman.subprocess.run", fake_run_timeout)
    tun_timeout = get_tunnel_status(cfg)
    assert tun_timeout.state == "error"
    assert tun_timeout.error and "30s" in tun_timeout.error


def test_tunnel_none_sets_proxy_ssl_false_and_server_propagates_probe_error(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_secret("FOUNDRY_USERNAME", "dm", isolated_xdg)
    set_secret("FOUNDRY_PASSWORD", "pw", isolated_xdg)
    cfg = AppConfig()
    cfg.tunnel.mode = "none"

    recorded: list[list[str]] = []
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append(cmd)
        if cmd[1:3] in (["pod", "exists"], ["container", "exists"]):
            return _fake_completed(returncode=1)
        if cmd[1] == "inspect":
            return _fake_completed(
                stdout=json.dumps([{"State": {"Status": "running", "Running": True, "StartedAt": "2020-01-01T00:00:00Z"}}])
            )
        return _fake_completed(stdout="ok")

    monkeypatch.setattr("foundryctl.podman.subprocess.run", fake_run)
    monkeypatch.setattr(
        "foundryctl.podman.probe_http_health",
        lambda host, port, timeout=2.5: type(
            "Probe",
            (),
            {"healthy": False, "world": None, "version": None, "error": "connection refused"},
        )(),
    )

    srv, _ = start_stack(cfg, isolated_xdg, wait=False)
    server_run = [c for c in recorded if c[1] == "run" and cfg.server.container_name in c][0]
    assert "FOUNDRY_PROXY_SSL=false" in server_run
    # m4: probe error is surfaced in ServerStatus.error
    assert srv.healthy is False
    assert srv.error == "connection refused"


def test_public_tunnel_admin_key_gate_and_doctor_warnings(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_secret("FOUNDRY_USERNAME", "dm", isolated_xdg)
    set_secret("FOUNDRY_PASSWORD", "pw", isolated_xdg)
    cfg = AppConfig()
    cfg.tunnel.mode = "quick"

    # Without FOUNDRY_ADMIN_KEY or Config/admin.txt, public tunnel is blocked
    with pytest.raises(ConfigError, match="admin access key"):
        start_stack(cfg, isolated_xdg, wait=False)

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
        lambda host, port, timeout=2.5: type("Probe", (), {"healthy": True, "world": None, "version": "13.342"})(),
    )

    # allow_unprotected=True overrides the gate
    srv, _ = start_stack(cfg, isolated_xdg, wait=False, allow_unprotected=True)
    assert srv.healthy is True

    # Config/admin.txt satisfies the gate without needing allow_unprotected
    admin_txt = isolated_xdg.data_dir / "Config" / "admin.txt"
    admin_txt.parent.mkdir(parents=True, exist_ok=True)
    admin_txt.write_text("hashed-admin-password\n", encoding="utf-8")
    srv2, _ = start_stack(cfg, isolated_xdg, wait=False, allow_unprotected=False)
    assert srv2.healthy is True

    # Doctor checks: warn when admin key missing + tunnel enabled, and warn on non-loopback host
    admin_txt.unlink()
    cfg.server.host = "0.0.0.0"
    monkeypatch.setattr("foundryctl.status.get_podman_version", lambda: "podman version 6.2.1")
    monkeypatch.setattr("foundryctl.status.get_server_status", lambda c, probe_health=False: type("S", (), {"state": "stopped"})())
    report = run_doctor(cfg, isolated_xdg)
    checks_by_name = {c.name: c for c in report.checks}
    assert checks_by_name["admin_key"].status == "warn"
    assert checks_by_name["server_host"].status == "warn"


def test_restart_stack_releases_lock_before_wait_and_get_image_digests(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_secret("FOUNDRY_USERNAME", "dm", isolated_xdg)
    set_secret("FOUNDRY_PASSWORD", "pw", isolated_xdg)
    cfg = AppConfig()
    cfg.tunnel.mode = "none"
    cfg.server.startup_timeout_seconds = 10

    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] in (["pod", "exists"], ["container", "exists"]):
            return _fake_completed(returncode=1)
        if cmd[1:3] == ["image", "inspect"]:
            img = cmd[-1]
            return _fake_completed(
                stdout=json.dumps([{"RepoDigests": [f"{img}@sha256:{'b' * 64}"]}])
            )
        if cmd[1] == "inspect":
            return _fake_completed(
                stdout=json.dumps([{"State": {"Status": "running", "Running": True, "StartedAt": "2099-01-01T00:00:00Z"}}])
            )
        return _fake_completed(stdout="ok")

    monkeypatch.setattr("foundryctl.podman.subprocess.run", fake_run)

    # Verify get_image_digests extracts RepoDigests cleanly
    digests = get_image_digests(cfg)
    assert digests["server"].endswith(f"@sha256:{'b' * 64}")

    # Verify stack_lock is NOT held during wait loop in restart_stack, and slow startup returns "starting" cleanly
    lock_held_during_wait: list[bool] = []

    def probe_check_lock(host: str, port: int, timeout: float = 2.5) -> Any:
        try:
            with file_lock(isolated_xdg.stack_lock_file, blocking=False, reentrant=False):
                lock_held_during_wait.append(False)
        except BlockingIOError:
            lock_held_during_wait.append(True)
        return type("Probe", (), {"healthy": False, "world": None, "version": None, "error": "still downloading"})()

    monkeypatch.setattr("foundryctl.podman.probe_http_health", probe_check_lock)
    monkeypatch.setattr("foundryctl.podman.time.sleep", lambda _s: None)

    srv, _ = restart_stack(cfg, isolated_xdg, wait=True, wait_timeout=0)
    assert srv.state == "starting"
    assert lock_held_during_wait and all(held is False for held in lock_held_during_wait)


def test_start_stack_cleans_up_pod_and_secrets_on_failure_and_wait_breaks_early(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_secret("FOUNDRY_USERNAME", "dm", isolated_xdg)
    set_secret("FOUNDRY_PASSWORD", "pw", isolated_xdg)
    cfg = AppConfig()
    cfg.tunnel.mode = "none"

    recorded: list[list[str]] = []
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)

    def failing_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append(cmd)
        if cmd[1:3] in (["pod", "exists"], ["container", "exists"]):
            return _fake_completed(returncode=1)
        if cmd[1] == "run":
            return _fake_completed(returncode=125, stderr="image pull failed")
        return _fake_completed(stdout="ok")

    monkeypatch.setattr("foundryctl.podman.subprocess.run", failing_run)
    with pytest.raises(PodmanError, match="image pull failed"):
        start_stack(cfg, isolated_xdg, wait=False)

    # Partial pod and created Podman secrets must be cleaned up on failure
    assert any(c[1:4] == ["pod", "rm", "-f"] for c in recorded)
    assert any(c[1:4] == ["secret", "rm", "--ignore"] and FOUNDRY_PODMAN_SECRET_NAME in c for c in recorded)
    assert any(c[1:4] == ["secret", "rm", "--ignore"] and TUNNEL_PODMAN_SECRET_NAME in c for c in recorded)

    # wait_for_stack_ready breaks immediately when server state is stopped/exited/error without sleeping
    slept: list[float] = []
    monkeypatch.setattr("foundryctl.podman.time.sleep", slept.append)
    for terminal_state in ("stopped", "exited", "error"):
        slept.clear()
        monkeypatch.setattr(
            "foundryctl.podman.get_server_status",
            lambda _c, probe_health=True, _st=terminal_state: type("S", (), {"state": _st, "healthy": False})(),
        )
        monkeypatch.setattr(
            "foundryctl.podman.get_tunnel_status",
            lambda _c, secrets=None: type("T", (), {"state": "stopped"})(),
        )
        srv_res, _ = wait_for_stack_ready(cfg, isolated_xdg, wait_timeout=30)
        assert srv_res.state == terminal_state
        assert slept == []


def test_probe_tunnel_metrics_ready_quicktunnel_and_degraded_states(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import urllib.error

    class FakeResp:
        def __init__(self, status: int, body: bytes) -> None:
            self.status = status
            self._body = body

        def __enter__(self) -> "FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def read(self, _n: int = -1) -> bytes:
            return self._body

    # 1. /ready 200 + /quicktunnel JSON hostname (mixed-case normalized to lowercase)
    def fake_urlopen_ok(req: Any, timeout: float = 2.0) -> FakeResp:
        if req.full_url.endswith("/ready"):
            return FakeResp(200, b'{"status":200,"readyConnections":4}')
        if req.full_url.endswith("/quicktunnel"):
            return FakeResp(200, b'{"hostname":"EMERALD-WYVERN-12.TRYCLOUDFLARE.COM"}')
        raise AssertionError(f"Unexpected URL {req.full_url}")

    monkeypatch.setattr("foundryctl.podman.urllib.request.urlopen", fake_urlopen_ok)
    res_ok = probe_tunnel_metrics(2000)
    assert res_ok.reachable is True
    assert res_ok.ready is True
    assert res_ok.ready_status == 200
    assert res_ok.quick_url == "https://emerald-wyvern-12.trycloudflare.com"

    # 1b. /quicktunnel rejects non-trycloudflare and reserved subdomains via QUICK_TUNNEL_URL_RE.fullmatch
    for bad_host in ("api.trycloudflare.com", "evil.example.com", "singleword.trycloudflare.com"):
        def fake_urlopen_bad(req: Any, timeout: float = 2.0, _h: str = bad_host) -> FakeResp:
            if req.full_url.endswith("/ready"):
                return FakeResp(200, b"{}")
            return FakeResp(200, json.dumps({"hostname": _h}).encode())

        monkeypatch.setattr("foundryctl.podman.urllib.request.urlopen", fake_urlopen_bad)
        res_bad = probe_tunnel_metrics(2000)
        assert res_bad.ready is True
        assert res_bad.quick_url is None

    # 2. /ready returns HTTP 503
    def fake_urlopen_503(req: Any, timeout: float = 2.0) -> FakeResp:
        if req.full_url.endswith("/ready"):
            raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", hdrs=None, fp=None)  # type: ignore[arg-type]
        return FakeResp(200, b'{"hostname":"emerald-wyvern-12.trycloudflare.com"}')

    monkeypatch.setattr("foundryctl.podman.urllib.request.urlopen", fake_urlopen_503)
    res_503 = probe_tunnel_metrics(2000)
    assert res_503.reachable is True
    assert res_503.ready is False
    assert res_503.ready_status == 503
    assert res_503.quick_url == "https://emerald-wyvern-12.trycloudflare.com"

    # 3. Named and quick tunnel transition to starting (fresh) vs degraded (stale) when /ready != 200
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)

    for mode, hostname in (("named", "vtt.example.org"), ("quick", None)):
        cfg = AppConfig()
        cfg.tunnel.mode = mode  # type: ignore[assignment]
        cfg.tunnel.hostname = hostname
        cfg.tunnel.url_timeout_seconds = 30

        # Fresh container -> starting
        monkeypatch.setattr(
            "foundryctl.podman.inspect_container",
            lambda _name: {"State": {"Status": "running", "Running": True, "StartedAt": "2099-01-01T00:00:00Z"}},
        )
        tun_fresh = get_tunnel_status(cfg)
        assert tun_fresh.state == "starting"

        # Stale container -> degraded
        monkeypatch.setattr(
            "foundryctl.podman.inspect_container",
            lambda _name: {"State": {"Status": "running", "Running": True, "StartedAt": "2020-01-01T00:00:00Z"}},
        )
        tun_stale = get_tunnel_status(cfg)
        assert tun_stale.state == "degraded"
        assert tun_stale.error is not None


def test_restart_tunnel_preserves_pod_and_metrics_port_conflict(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_secret("FOUNDRY_USERNAME", "dm", isolated_xdg)
    set_secret("FOUNDRY_PASSWORD", "pw", isolated_xdg)
    set_secret("FOUNDRY_ADMIN_KEY", "adm", isolated_xdg)
    set_secret("CLOUDFLARE_TUNNEL_TOKEN", "cf_tok_123", isolated_xdg)

    # metrics_port == server.port rejected
    cfg_bad = AppConfig()
    cfg_bad.server.port = 2000
    cfg_bad.tunnel.metrics_port = 2000
    with pytest.raises(ConfigError, match="metrics_port"):
        start_stack(cfg_bad, isolated_xdg, wait=False)

    cfg = AppConfig()
    cfg.tunnel.mode = "named"
    cfg.tunnel.hostname = "vtt.example.org"
    cfg.tunnel.protocol = "quic"
    cfg.tunnel.metrics_port = 2055

    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)

    # Fails cleanly if pod isn't running
    monkeypatch.setattr("foundryctl.podman.pod_exists", lambda _name: False)
    with pytest.raises(TunnelError, match="not running"):
        restart_tunnel(cfg, isolated_xdg, wait=False)

    # When pod + server are running, removes ONLY tunnel container and starts fresh one in same pod
    recorded_cmds: list[list[str]] = []
    monkeypatch.setattr("foundryctl.podman.pod_exists", lambda _name: True)

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(cmd)
        if cmd[1] == "inspect":
            return _fake_completed(
                stdout=json.dumps([{"State": {"Status": "running", "Running": True, "StartedAt": "2099-01-01T00:00:00Z"}}])
            )
        if cmd[1:3] == ["container", "exists"]:
            return _fake_completed(returncode=0)
        return _fake_completed(stdout="ok")

    lock_free_during_wait: list[bool] = []

    def fake_metrics(metrics_port: int, timeout: float = 2.0, fetch_quicktunnel: bool = True) -> TunnelMetricsProbe:
        assert metrics_port == 2055
        try:
            with file_lock(isolated_xdg.stack_lock_file, blocking=False, reentrant=False):
                lock_free_during_wait.append(True)
        except BlockingIOError:
            lock_free_during_wait.append(False)
        return TunnelMetricsProbe(reachable=True, ready=True, ready_status=200)

    monkeypatch.setattr("foundryctl.podman.subprocess.run", fake_run)
    monkeypatch.setattr("foundryctl.podman.probe_tunnel_metrics", fake_metrics)
    monkeypatch.setattr("foundryctl.podman.time.sleep", lambda _s: None)

    tun = restart_tunnel(cfg, isolated_xdg, wait=True, wait_timeout=5.0)
    assert tun.state == "connected"
    assert tun.public_url == "https://vtt.example.org"
    assert lock_free_during_wait and all(lock_free_during_wait)

    # Pod and server container must NEVER be stopped/removed; only tunnel container removed & restarted
    assert not any(c[1:3] in (["pod", "stop"], ["pod", "rm"]) for c in recorded_cmds)
    rm_cmds = [c for c in recorded_cmds if c[1:3] == ["rm", "-f"]]
    assert len(rm_cmds) == 1
    assert cfg.server.tunnel_container_name in rm_cmds[0]
    assert cfg.server.container_name not in rm_cmds[0]

    # Tunnel secret refreshed AFTER removing old tunnel container (Podman refuses replacing in-use secrets)
    rm_idx = next(i for i, c in enumerate(recorded_cmds) if c[1:3] == ["rm", "-f"])
    sec_idx = next(
        i for i, c in enumerate(recorded_cmds) if c[1:5] == ["secret", "create", "--replace", TUNNEL_PODMAN_SECRET_NAME]
    )
    run_idx = next(i for i, c in enumerate(recorded_cmds) if c[1] == "run")
    assert rm_idx < sec_idx < run_idx

    run_cmds = [c for c in recorded_cmds if c[1] == "run"]
    assert len(run_cmds) == 1
    assert "--pod" in run_cmds[0] and cfg.server.pod_name in run_cmds[0]
    assert "--metrics" in run_cmds[0] and "0.0.0.0:2055" in run_cmds[0]
    assert "--protocol" in run_cmds[0] and "quic" in run_cmds[0]


def test_sleep_inhibitor_start_stop_safety_and_stack_hooks(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Graceful no-op when systemd-inhibit binary is missing
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda _name: None)
    noop = start_sleep_inhibitor(isolated_xdg)
    assert noop["active"] is False
    assert not isolated_xdg.inhibit_state_file.exists()

    # 2. Start writes 0600 inhibit.json with pid + starttime
    spawned: list[list[str]] = []

    class FakePopen:
        pid = 43210

        def __init__(self, cmd: list[str], **_kwargs: Any) -> None:
            spawned.append(cmd)

    monkeypatch.setattr(
        "foundryctl.podman.shutil.which",
        lambda name: "/usr/bin/systemd-inhibit" if name == "systemd-inhibit" else None,
    )
    monkeypatch.setattr("foundryctl.podman.subprocess.Popen", FakePopen)
    monkeypatch.setattr("foundryctl.podman._read_proc_starttime", lambda pid: 98765 if pid == 43210 else None)

    started = start_sleep_inhibitor(isolated_xdg)
    assert started["active"] is True
    assert started["pid"] == 43210
    assert started["starttime"] == 98765
    assert isolated_xdg.inhibit_state_file.exists()
    assert stat.S_IMODE(os.stat(isolated_xdg.inhibit_state_file).st_mode) == 0o600
    assert spawned[0][:6] == [
        "/usr/bin/systemd-inhibit",
        "--what=idle:sleep",
        "--who=foundryctl",
        "--why=FoundryVTT server running",
        "--mode=block",
        "sleep",
    ]

    # 3. Stop refuses to kill if starttime mismatches (recycled PID)
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr("foundryctl.podman.os.kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr("foundryctl.podman._read_proc_starttime", lambda _pid: 11111)
    monkeypatch.setattr(
        "foundryctl.podman._read_proc_cmdline",
        lambda _pid: "systemd-inhibit --who=foundryctl sleep infinity",
    )
    res_mismatch = stop_sleep_inhibitor(isolated_xdg)
    assert res_mismatch["stopped"] is False
    assert [k for k in killed if k[1] != 0] == []
    assert not isolated_xdg.inhibit_state_file.exists()

    # 4. Stop refuses to kill if cmdline does not contain BOTH systemd-inhibit and foundryctl
    isolated_xdg.inhibit_state_file.write_text(json.dumps({"pid": 43210, "starttime": 98765}), encoding="utf-8")
    killed.clear()
    monkeypatch.setattr("foundryctl.podman._read_proc_starttime", lambda _pid: 98765)
    monkeypatch.setattr("foundryctl.podman._read_proc_cmdline", lambda _pid: "systemd-inhibit --who=other-app sleep 10")
    res_cmd_mismatch = stop_sleep_inhibitor(isolated_xdg)
    assert res_cmd_mismatch["stopped"] is False
    assert [k for k in killed if k[1] != 0] == []

    # 5. Stop terminates matching process via killpg when session leader (getpgid == pid), and reaps with waitpid
    isolated_xdg.inhibit_state_file.write_text(json.dumps({"pid": 43210, "starttime": 98765}), encoding="utf-8")
    killed.clear()
    killed_pg: list[tuple[int, int]] = []
    reaped: list[tuple[int, int]] = []
    alive = {"flag": True}

    def fake_kill(pid: int, sig: int) -> None:
        killed.append((pid, sig))
        if sig == 0 and not alive["flag"]:
            raise ProcessLookupError()
        if sig != 0:
            alive["flag"] = False

    def fake_killpg(pgid: int, sig: int) -> None:
        killed_pg.append((pgid, sig))
        alive["flag"] = False

    def fake_waitpid(pid: int, opts: int) -> tuple[int, int]:
        reaped.append((pid, opts))
        raise ChildProcessError()

    monkeypatch.setattr("foundryctl.podman.os.kill", fake_kill)
    monkeypatch.setattr("foundryctl.podman.os.killpg", fake_killpg)
    monkeypatch.setattr("foundryctl.podman.os.getpgid", lambda pid: pid)
    monkeypatch.setattr("foundryctl.podman.os.waitpid", fake_waitpid)
    monkeypatch.setattr("foundryctl.podman._read_proc_starttime", lambda _pid: 98765)
    monkeypatch.setattr(
        "foundryctl.podman._read_proc_cmdline",
        lambda _pid: "/usr/bin/systemd-inhibit --what=idle:sleep --who=foundryctl sleep infinity",
    )
    res_ok = stop_sleep_inhibitor(isolated_xdg)
    assert res_ok["stopped"] is True
    assert killed_pg == [(43210, 15)]
    assert reaped and reaped[0] == (43210, os.WNOHANG)
    assert not isolated_xdg.inhibit_state_file.exists()

    # 5b. Stop falls back to os.kill when pid is NOT process group leader (getpgid != pid)
    isolated_xdg.inhibit_state_file.write_text(json.dumps({"pid": 43210, "starttime": 98765}), encoding="utf-8")
    killed.clear()
    killed_pg.clear()
    alive["flag"] = True
    monkeypatch.setattr("foundryctl.podman.os.getpgid", lambda _pid: 12345)
    res_fallback = stop_sleep_inhibitor(isolated_xdg)
    assert res_fallback["stopped"] is True
    assert killed_pg == []
    assert any(sig == 15 for _, sig in killed)

    # 5c. start_sleep_inhibitor cleans up & returns active=False on immediate exit, missing starttime, or write error
    terminated: list[int] = []

    class CleanupPopen:
        pid = 54321

        def __init__(self, cmd: list[str], **_kwargs: Any) -> None:
            self._rc: int | None = None

        def poll(self) -> int | None:
            return self._rc

        def wait(self, timeout: float = 1.0) -> int:
            terminated.append(self.pid)
            return 0

    monkeypatch.setattr("foundryctl.podman.subprocess.Popen", CleanupPopen)
    monkeypatch.setattr("foundryctl.podman._read_proc_starttime", lambda _pid: None)
    monkeypatch.setattr("foundryctl.podman.os.getpgid", lambda pid: pid)
    res_no_start = start_sleep_inhibitor(isolated_xdg)
    assert res_no_start["active"] is False
    assert terminated == [54321]

    # Write failure during atomic_write_json terminates/reaps process and returns active=False
    terminated.clear()
    monkeypatch.setattr("foundryctl.podman._read_proc_starttime", lambda _pid: 77777)
    monkeypatch.setattr(
        "foundryctl.podman.atomic_write_json",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")),
    )
    res_write_err = start_sleep_inhibitor(isolated_xdg)
    assert res_write_err["active"] is False
    assert "disk full" in res_write_err.get("error", "")
    assert terminated == [54321]

    # 6. stop_stack invokes stop_sleep_inhibitor
    stop_calls: list[int] = []
    monkeypatch.setattr("foundryctl.podman.stop_sleep_inhibitor", lambda p: (stop_calls.append(1), {"stopped": True})[1])
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda _name: None)
    stop_stack(AppConfig(), isolated_xdg)
    assert stop_calls == [1]


def test_state_json_write_skipping_and_expanded_doctor_checks(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from foundryctl.models import ServerStatus, TunnelStatus, WatchdogStatus

    cfg = AppConfig()
    stopped_srv = ServerStatus(state="stopped", healthy=False, uptime_seconds=0)
    stopped_tun = TunnelStatus(enabled=True, mode="quick", state="stopped")
    wd_st = WatchdogStatus(running=False)

    monkeypatch.setattr("foundryctl.status.get_server_status", lambda c, probe_health=True: stopped_srv)
    monkeypatch.setattr("foundryctl.status.get_tunnel_status", lambda c, secrets=None: stopped_tun)
    monkeypatch.setattr("foundryctl.status.get_watchdog_status", lambda c, p: wd_st)
    monkeypatch.setattr("foundryctl.agent.shutil.which", lambda _name: None)

    writes: list[dict[str, Any]] = []
    orig_write = __import__("foundryctl.status", fromlist=["atomic_write_json"]).atomic_write_json

    def spy_write(path: Path, data: Any, *, mode: int | None = 0o600) -> None:
        writes.append(data)
        orig_write(path, data, mode=mode)

    monkeypatch.setattr("foundryctl.status.atomic_write_json", spy_write)

    # 1. Stopped state writes once, then skips subsequent identical refreshes even as updated_at advances
    times = iter(["2026-12-18T00:00:00Z", "2026-12-18T00:05:00Z", "2026-12-18T00:06:00Z"])
    monkeypatch.setattr("foundryctl.status.utc_now_iso", lambda: next(times))
    refresh_status(cfg, isolated_xdg, probe_health=False)
    refresh_status(cfg, isolated_xdg, probe_health=False)
    assert len(writes) == 1

    # 1b. Malformed/missing updated_at in existing state.json is NEVER skipped (heals state.json)
    corrupt_ts_state = json.loads(isolated_xdg.state_file.read_text(encoding="utf-8"))
    corrupt_ts_state["updated_at"] = "not-a-timestamp"
    isolated_xdg.state_file.write_text(json.dumps(corrupt_ts_state), encoding="utf-8")
    refresh_status(cfg, isolated_xdg, probe_health=False)
    assert len(writes) == 2
    assert json.loads(isolated_xdg.state_file.read_text(encoding="utf-8"))["updated_at"] == "2026-12-18T00:06:00Z"

    # 2. Running state skips writes if < 15s elapsed and only uptime_seconds changed,
    #    writes when active_users changes or >= 15s elapsed
    run_srv_1 = ServerStatus(state="running", healthy=True, uptime_seconds=100, active_users=2)
    run_srv_2 = ServerStatus(state="running", healthy=True, uptime_seconds=105, active_users=2)
    run_srv_3 = ServerStatus(state="running", healthy=True, uptime_seconds=108, active_users=3)
    run_srv_4 = ServerStatus(state="running", healthy=True, uptime_seconds=125, active_users=3)
    conn_tun = TunnelStatus(enabled=True, mode="quick", state="connected", public_url="https://foo-bar-1.trycloudflare.com")

    srv_seq = iter([run_srv_1, run_srv_2, run_srv_3, run_srv_4])
    ts_seq = iter([
        "2026-12-18T00:10:00Z",
        "2026-12-18T00:10:05Z",  # +5s, only uptime changed -> skip
        "2026-12-18T00:10:08Z",  # +8s, active_users changed -> write!
        "2026-12-18T00:10:25Z",  # +17s >= 15s -> write!
    ])
    monkeypatch.setattr("foundryctl.status.get_server_status", lambda c, probe_health=True: next(srv_seq))
    monkeypatch.setattr("foundryctl.status.get_tunnel_status", lambda c, secrets=None: conn_tun)
    monkeypatch.setattr("foundryctl.status.utc_now_iso", lambda: next(ts_seq))

    refresh_status(cfg, isolated_xdg, probe_health=True)
    assert len(writes) == 3
    refresh_status(cfg, isolated_xdg, probe_health=True)
    assert len(writes) == 3  # skipped!
    refresh_status(cfg, isolated_xdg, probe_health=True)
    assert len(writes) == 4  # active_users changed!
    assert writes[-1]["server"]["active_users"] == 3
    refresh_status(cfg, isolated_xdg, probe_health=True)
    assert len(writes) == 5  # >= 15s elapsed!

    # 3. Expanded run_doctor checks: disk_space (ok/warn/error), podman_unshare (ok/error), tunnel_mode (quick hint)
    monkeypatch.setattr("foundryctl.status.utc_now_iso", lambda: "2026-12-18T00:20:00Z")
    monkeypatch.setattr("foundryctl.status.get_podman_version", lambda: "podman version 5.3.0")
    monkeypatch.setattr("foundryctl.status.get_server_status", lambda c, probe_health=False: stopped_srv)
    monkeypatch.setattr("foundryctl.status.check_podman_unshare", lambda: (True, "OK"))
    monkeypatch.setattr(
        "foundryctl.status.shutil.disk_usage",
        lambda _p: type("U", (), {"total": 10**11, "used": 10**10, "free": 1024**3})(),  # 1 GiB -> warn
    )
    report_warn = run_doctor(cfg, isolated_xdg)
    by_name = {c.name: c for c in report_warn.checks}
    assert by_name["podman_unshare"].status == "ok"
    assert by_name["disk_space"].status == "warn"
    assert by_name["tunnel_mode"].status == "ok"
    assert "named" in by_name["tunnel_mode"].message.lower()

    # Critically low disk (< 512 MiB) & failing podman_unshare -> error
    monkeypatch.setattr("foundryctl.status.check_podman_unshare", lambda: (False, "subuid missing"))
    monkeypatch.setattr(
        "foundryctl.status.shutil.disk_usage",
        lambda _p: type("U", (), {"total": 10**11, "used": 10**11, "free": 200 * 1024 * 1024})(),  # 200 MiB -> error
    )
    report_err = run_doctor(cfg, isolated_xdg)
    err_by_name = {c.name: c for c in report_err.checks}
    assert report_err.ok is False
    assert err_by_name["disk_space"].status == "error"
    assert err_by_name["podman_unshare"].status == "error"
