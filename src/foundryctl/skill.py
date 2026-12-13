"""Bundled Antigravity skill reader and atomic installer."""

from __future__ import annotations

from importlib import resources
from pathlib import Path
from typing import Any

from foundryctl.errors import FoundryError
from foundryctl.paths import FoundryPaths, atomic_write_text, get_paths


def read_bundled_skill() -> str:
    """Read the bundled SKILL.md shipped inside the foundryctl package."""
    try:
        skill_ref = resources.files("foundryctl").joinpath("data", "SKILL.md")
        return skill_ref.read_text(encoding="utf-8")
    except Exception as exc:
        raise FoundryError(f"Bundled SKILL.md could not be loaded: {exc}") from exc


def get_skill_install_path(paths: FoundryPaths | None = None) -> Path:
    p = paths or get_paths()
    return p.skill_install_file


def install_skill(paths: FoundryPaths | None = None) -> dict[str, Any]:
    """Atomically install the bundled SKILL.md to ~/.gemini/config/skills/foundryctl/SKILL.md."""
    p = paths or get_paths()
    content = read_bundled_skill()
    target = p.skill_install_file
    atomic_write_text(target, content, mode=0o644)
    return {
        "installed": True,
        "path": str(target),
        "bytes": len(content.encode("utf-8")),
    }
