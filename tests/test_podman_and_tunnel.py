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

from foundryctl.errors import PodmanError, TunnelError
from foundryctl.models import AppConfig
from foundryctl.paths import FoundryPaths
from foundryctl.podman import (
    get_server_status,
    get_tunnel_status,
    parse_quick_tunnel_url,
    probe_http_health,
    start_stack,
)
from foundryctl.secrets import set_secret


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


def test_start_stack_passes_secrets_exclusively_via_0600_env_file(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_secret("FOUNDRY_USERNAME", "dm_alice", isolated_xdg)
    set_secret("FOUNDRY_PASSWORD", "ultra_secret_pw_999", isolated_xdg)
    set_secret("CLOUDFLARE_TUNNEL_TOKEN", "cf_secret_token_888", isolated_xdg)

    cfg = AppConfig()
    cfg.tunnel.mode = "named"
    cfg.tunnel.hostname = "vtt.example.org"

    recorded_cmds: list[list[str]] = []
    observed_env_files: dict[str, tuple[int, str]] = {}

    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(cmd)
        # Verify NO secret value ever appears in CLI argv!
        joined = " ".join(cmd)
        assert "ultra_secret_pw_999" not in joined
        assert "cf_secret_token_888" not in joined
        assert "dm_alice" not in joined

        if "--env-file" in cmd:
            env_path = Path(cmd[cmd.index("--env-file") + 1])
            mode = stat.S_IMODE(os.stat(env_path).st_mode)
            observed_env_files[env_path.name] = (mode, env_path.read_text(encoding="utf-8"))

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
            {"healthy": True, "world": "curse-of-strahd", "version": "12.331"},
        )(),
    )

    srv, tun = start_stack(cfg, isolated_xdg, wait=False)
    assert srv.state == "running"
    assert srv.healthy is True
    assert srv.active_world == "curse-of-strahd"
    assert tun.state == "connected"
    assert tun.public_url == "https://vtt.example.org"

    # Verify B1 (--userns=keep-id) on pod create and m6 (--) before container/pod names
    pod_create_cmds = [c for c in recorded_cmds if c[1:3] == ["pod", "create"]]
    assert len(pod_create_cmds) == 1
    assert "--userns=keep-id" in pod_create_cmds[0]

    # Verify M9 unique ephemeral env files were 0600, least-privileged, and cleaned up after start_stack!
    srv_env_keys = [k for k in observed_env_files if k.startswith("foundryctl-env-server-") and k.endswith(".env")]
    tun_env_keys = [k for k in observed_env_files if k.startswith("foundryctl-env-tunnel-") and k.endswith(".env")]
    assert len(srv_env_keys) == 1
    assert len(tun_env_keys) == 1

    srv_mode, srv_env = observed_env_files[srv_env_keys[0]]
    assert srv_mode == 0o600
    assert "FOUNDRY_PASSWORD=ultra_secret_pw_999" in srv_env
    assert "TUNNEL_TOKEN" not in srv_env

    tun_mode, tun_env = observed_env_files[tun_env_keys[0]]
    assert tun_mode == 0o600
    assert "TUNNEL_TOKEN=cf_secret_token_888" in tun_env
    assert "FOUNDRY_PASSWORD" not in tun_env

    # Ephemeral runtime secret env files are removed after container creation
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

    # Server status uses probe
    srv = get_server_status(cfg, probe_health=True)
    assert srv.healthy is True
    assert srv.foundry_version == "12.331"
    assert srv.active_world == "faerun"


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
