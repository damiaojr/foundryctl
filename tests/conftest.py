"""Hermetic XDG, HOME, and offline RFC 2606 DNS fixtures for foundryctl tests."""

from __future__ import annotations

import socket
from pathlib import Path
from typing import Any

import pytest

from foundryctl.paths import FoundryPaths, get_paths


@pytest.fixture(autouse=True)
def isolated_xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FoundryPaths:
    """Redirect HOME and all XDG directories to tmp_path so tests never touch host state."""
    home = tmp_path / "home"
    cfg = tmp_path / "xdg_config"
    data = tmp_path / "xdg_data"
    state = tmp_path / "xdg_state"
    for d in (home, cfg, data, state):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    # Isolate sysfs power supply & network defaults from host laptop hardware state
    monkeypatch.setattr("foundryctl.watchdog.DEFAULT_POWER_SYSFS_ROOT", tmp_path / "sysfs_power_empty")
    monkeypatch.setattr("foundryctl.status.DEFAULT_NET_SYSFS_ROOT", tmp_path / "sysfs_net_empty")
    paths = get_paths()
    paths.ensure_dirs()
    return paths


@pytest.fixture(autouse=True)
def offline_example_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve RFC 2606 example.org/example.com deterministically offline in foundry_data SSRF checks."""
    real_getaddrinfo = socket.getaddrinfo

    def _fake_getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        host_str = str(host or "").strip().lower().rstrip(".")
        if host_str in {"example.org", "example.com"} or host_str.endswith((".example.org", ".example.com")):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr("foundryctl.foundry_data.socket.getaddrinfo", _fake_getaddrinfo)
