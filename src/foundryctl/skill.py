"""Bundled Antigravity skill and XDG desktop launcher reader and atomic installer."""

from __future__ import annotations

import re
import shutil
import sys
from importlib import resources
from pathlib import Path
from typing import Any

from foundryctl.errors import FoundryError
from foundryctl.paths import FoundryPaths, atomic_write_text, get_paths

_EXEC_FOUNDRYCTL_RE = re.compile(r"^(Exec=)foundryctl(\s|$)", re.MULTILINE)
_XDG_EXEC_RESERVED = frozenset(' \t"\'\\><~|&;$*?()`#')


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


def _find_repo_share_asset(filename: str) -> Path | None:
    """Bounds-checked fallback lookup for repository share/ assets in editable installs."""
    parents = Path(__file__).resolve().parents
    if len(parents) > 2:
        candidate = parents[2] / "share" / filename
        if candidate.is_file():
            return candidate
    return None


def _read_share_asset(filename: str) -> str:
    """Read a desktop asset from bundled package data first, falling back to repo share/."""
    try:
        res_ref = resources.files("foundryctl").joinpath("data", filename)
        if res_ref.is_file():
            return res_ref.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError, ModuleNotFoundError, TypeError):
        pass

    repo_candidate = _find_repo_share_asset(filename)
    if repo_candidate is not None:
        try:
            return repo_candidate.read_text(encoding="utf-8")
        except OSError as exc:
            raise FoundryError(f"Bundled desktop asset {filename!r} could not be read: {exc}") from exc

    raise FoundryError(f"Bundled desktop asset {filename!r} could not be loaded.")


def escape_xdg_exec_arg(arg: str) -> str:
    """Escape an executable path/argument per the XDG Desktop Entry Specification."""
    if not arg or any(ch in arg for ch in ("\r", "\n", "\x00")):
        raise FoundryError(f"Executable path contains invalid control character or is empty: {arg!r}")
    escaped_pct = arg.replace("%", "%%")
    if not any(ch in _XDG_EXEC_RESERVED or ch.isspace() for ch in escaped_pct):
        return escaped_pct
    # 1. Exec-level double-quote escaping for \, ", `, $
    inner = (
        escaped_pct.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
    )
    # 2. Desktop Entry string-value backslash escaping (\ -> \\)
    desktop_escaped = inner.replace("\\", "\\\\")
    return f'"{desktop_escaped}"'


def resolve_foundryctl_executable(override: str | None = None) -> str:
    """Resolve an absolute path to the `foundryctl` CLI executable."""
    if override and override.strip():
        return str(Path(override.strip()).expanduser().resolve())
    found = shutil.which("foundryctl")
    if found:
        return str(Path(found).resolve())
    sibling = Path(sys.executable).resolve().parent / "foundryctl"
    if sibling.exists():
        return str(sibling)
    if sys.argv and sys.argv[0]:
        argv0 = Path(sys.argv[0])
        if argv0.name == "foundryctl" and argv0.exists():
            return str(argv0.resolve())
    return str(sibling)


def install_desktop_entry(
    paths: FoundryPaths | None = None,
    *,
    executable: str | None = None,
) -> dict[str, Any]:
    """Install foundryctl.desktop and foundryctl.svg into XDG user application/icon directories."""
    p = paths or get_paths()
    exec_path = resolve_foundryctl_executable(executable)
    formatted_exec = escape_xdg_exec_arg(exec_path)

    desktop_template = _read_share_asset("foundryctl.desktop")
    rendered_desktop = _EXEC_FOUNDRYCTL_RE.sub(
        lambda m: f"{m.group(1)}{formatted_exec}{m.group(2)}",
        desktop_template,
    )
    svg_content = _read_share_asset("foundryctl.svg")

    desktop_target = p.desktop_entry_file
    icon_target = p.desktop_icon_file
    atomic_write_text(desktop_target, rendered_desktop, mode=0o644)
    atomic_write_text(icon_target, svg_content, mode=0o644)

    return {
        "installed": True,
        "desktop_path": str(desktop_target),
        "icon_path": str(icon_target),
        "exec_path": exec_path,
    }
