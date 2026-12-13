"""Hermetic XDG and HOME fixtures for foundryctl tests."""

from __future__ import annotations

from pathlib import Path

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
    paths = get_paths()
    paths.ensure_dirs()
    return paths
