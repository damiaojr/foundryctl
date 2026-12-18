#!/usr/bin/env python3
"""Generate deterministic MkDocs CLI reference from `foundryctl.cli:app`."""

from __future__ import annotations

import argparse
import difflib
import os
import re
import sys
import types
from pathlib import Path
from typing import Any, Literal, Union, get_args, get_origin

import typer.main

from foundryctl.cli import app

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = REPO_ROOT / "docs" / "cli-reference.md"

_HTML_TAG_RE = re.compile(r"<([^>`]+)>")


def _normalize_text(text: str) -> str:
    """Normalize machine-specific XDG and home paths to portable `~` paths."""
    for env_var, replacement in (
        ("XDG_CONFIG_HOME", "~/.config"),
        ("XDG_DATA_HOME", "~/.local/share"),
        ("XDG_STATE_HOME", "~/.local/state"),
    ):
        val = os.environ.get(env_var, "").strip().rstrip("/")
        if val and val != "/" and val in text:
            text = text.replace(val, replacement)
    home = str(Path.home())
    if home and home != "/":
        text = text.replace(home, "~")
    return text


def _escape_md_cell(text: str) -> str:
    """Escape Markdown table separators and raw angle-bracket placeholders outside code spans."""
    normalized = _normalize_text(text).replace("\r\n", "\n").replace("\n", " ").strip()
    normalized = re.sub(r"\s+", " ", normalized)
    parts = normalized.split("`")
    escaped_parts: list[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            # Inside inline code span: only escape pipe characters.
            escaped_parts.append(part.replace("|", "\\|"))
        else:
            chunk = part.replace("|", "\\|")
            chunk = _HTML_TAG_RE.sub(r"&lt;\1&gt;", chunk)
            escaped_parts.append(chunk)
    return "`".join(escaped_parts)


def _slugify(heading: str) -> str:
    """Compute a Python-Markdown/MkDocs-compatible anchor slug."""
    slug = heading.lower().replace("`", "")
    slug = re.sub(r"[^a-z0-9\s-]", "", slug)
    slug = re.sub(r"[\s]+", "-", slug.strip())
    slug = re.sub(r"-+", "-", slug)
    return slug


def _is_argument(param: Any) -> bool:
    cls_name = type(param).__name__
    if "Argument" in cls_name:
        return True
    return getattr(param, "param_type_name", None) == "argument"


def _format_annotation(ann: Any) -> str:
    """Format a Python typing annotation into a concise human-readable type label."""
    if ann is None:
        return "text"
    origin = get_origin(ann)
    if origin is Literal:
        choices = [str(v) for v in get_args(ann)]
        return " | ".join(choices)
    if origin in (Union, types.UnionType):
        non_none = [arg for arg in get_args(ann) if arg is not type(None)]
        if len(non_none) == 1:
            return _format_annotation(non_none[0])
        return " | ".join(_format_annotation(arg) for arg in non_none)
    if origin in (list, tuple, set):
        args = get_args(ann)
        inner = _format_annotation(args[0]) if args else "text"
        return f"list[{inner}]"
    if ann is str:
        return "text"
    if ann is int:
        return "integer"
    if ann is float:
        return "float"
    if ann is bool:
        return "flag"
    if ann is Path:
        return "path"
    name = getattr(ann, "__name__", None)
    if isinstance(name, str):
        return name.lower()
    return str(ann)


def _format_param_type(param: Any) -> str:
    """Extract a clean type string compatible with Typer 0.29+ and classic Click."""
    if getattr(param, "is_flag", False) or getattr(param, "is_bool_flag", False):
        return "flag"

    # Typer 0.29+ stores annotation in type_descriptor
    td = getattr(param, "type_descriptor", None)
    if td is not None and getattr(td, "annotation", None) is not None:
        base = _format_annotation(td.annotation)
    else:
        click_type = getattr(param, "type", None)
        if click_type is not None:
            choices = getattr(click_type, "choices", None)
            if choices:
                base = " | ".join(str(c) for c in choices)
            else:
                base = str(getattr(click_type, "name", click_type)).lower()
        else:
            base = "text"

    min_val = getattr(param, "min", None)
    max_val = getattr(param, "max", None)
    if min_val is not None and max_val is not None:
        return f"{base} ({min_val}..{max_val})"
    if min_val is not None:
        return f"{base} (>={min_val})"
    if max_val is not None:
        return f"{base} (<={max_val})"
    return base


def _format_default(param: Any) -> str:
    """Format a parameter default value cleanly."""
    if getattr(param, "required", False):
        return "*required*"
    default = getattr(param, "default", None)
    if default is None:
        return "—"
    if isinstance(default, bool):
        return "`true`" if default else "`false`"
    if isinstance(default, Path):
        return f"`{_normalize_text(str(default))}`"
    if isinstance(default, str):
        if default == "":
            return '`""`'
        return f"`{_normalize_text(default)}`"
    return f"`{default}`"


def _format_option_flags(param: Any) -> str:
    """Format primary and secondary option flags as inline code."""
    opts: list[str] = list(getattr(param, "opts", []) or [])
    secondary: list[str] = list(getattr(param, "secondary_opts", []) or [])
    if secondary:
        combined = " / ".join([*opts, *secondary])
        return f"`{combined}`"
    return ", ".join(f"`{opt}`" for opt in opts)


def _format_arg_name(param: Any) -> str:
    name = (getattr(param, "name", None) or "arg").upper()
    return f"`{name}`"


def _build_usage_line(cmd: Any, full_path: list[str]) -> str:
    """Construct a deterministic CLI usage string for a command or group."""
    parts = [*full_path]
    visible_params = [p for p in getattr(cmd, "params", []) if not getattr(p, "hidden", False)]
    has_options = any(not _is_argument(p) for p in visible_params)
    if has_options:
        parts.append("[OPTIONS]")
    for p in visible_params:
        if _is_argument(p):
            metavar = (getattr(p, "metavar", None) or getattr(p, "name", "arg")).upper()
            if getattr(p, "required", False):
                parts.append(metavar)
            else:
                parts.append(f"[{metavar}]")
    if hasattr(cmd, "commands") and getattr(cmd, "commands", None):
        parts.append("COMMAND [ARGS]...")
    return " ".join(parts)


def _render_params_tables(params: list[Any]) -> list[str]:
    """Render Markdown tables for visible arguments and options."""
    lines: list[str] = []
    visible = [p for p in params if not getattr(p, "hidden", False)]
    arguments = [p for p in visible if _is_argument(p)]
    options = [p for p in visible if not _is_argument(p)]

    if arguments:
        lines.append("**Arguments**")
        lines.append("")
        lines.append("| Argument | Type | Default | Description |")
        lines.append("| --- | --- | --- | --- |")
        for arg in arguments:
            name_cell = _format_arg_name(arg)
            type_cell = f"`{_escape_md_cell(_format_param_type(arg))}`"
            default_cell = _format_default(arg)
            desc_cell = _escape_md_cell(getattr(arg, "help", None) or "")
            lines.append(f"| {name_cell} | {type_cell} | {default_cell} | {desc_cell} |")
        lines.append("")

    if options:
        lines.append("**Options**")
        lines.append("")
        lines.append("| Option | Type | Default | Description |")
        lines.append("| --- | --- | --- | --- |")
        for opt in options:
            flag_cell = _format_option_flags(opt)
            type_cell = f"`{_escape_md_cell(_format_param_type(opt))}`"
            default_cell = _format_default(opt)
            desc_cell = _escape_md_cell(getattr(opt, "help", None) or "")
            lines.append(f"| {flag_cell} | {type_cell} | {default_cell} | {desc_cell} |")
        lines.append("")

    return lines


def _render_command_block(cmd: Any, full_path: list[str], heading_level: int) -> list[str]:
    """Render a single command's heading, usage, help, and parameter tables."""
    lines: list[str] = []
    cmd_str = " ".join(full_path)
    hashes = "#" * heading_level
    lines.append(f"{hashes} `{cmd_str}`")
    lines.append("")
    help_text = _escape_md_cell((getattr(cmd, "help", None) or "").strip()).replace("\\|", "|")
    if help_text:
        lines.append(help_text)
        lines.append("")
    lines.append("```text")
    lines.append(_build_usage_line(cmd, full_path))
    lines.append("```")
    lines.append("")
    lines.extend(_render_params_tables(list(getattr(cmd, "params", []) or [])))

    subcommands: dict[str, Any] = getattr(cmd, "commands", None) or {}
    visible_subs = [(k, v) for k, v in subcommands.items() if not getattr(v, "hidden", False)]
    if visible_subs:
        lines.append("| Subcommand | Summary |")
        lines.append("| --- | --- |")
        for sub_name, sub_cmd in visible_subs:
            sub_full = " ".join([*full_path, sub_name])
            anchor = _slugify(sub_full)
            summary = _escape_md_cell((getattr(sub_cmd, "help", None) or "").split("\n")[0])
            lines.append(f"| [`{sub_full}`](#{anchor}) | {summary} |")
        lines.append("")
        for sub_name, sub_cmd in visible_subs:
            lines.extend(_render_command_block(sub_cmd, [*full_path, sub_name], min(heading_level + 1, 6)))

    return lines


def generate_cli_markdown() -> str:
    """Introspect `foundryctl.cli:app` and return complete Markdown CLI reference."""
    root = typer.main.get_command(app)
    root_name = root.name or "foundryctl"
    subcommands: dict[str, Any] = getattr(root, "commands", None) or {}

    top_leaf_cmds: list[tuple[str, Any]] = []
    top_groups: list[tuple[str, Any]] = []
    for name, sub in subcommands.items():
        if getattr(sub, "hidden", False):
            continue
        if getattr(sub, "commands", None):
            top_groups.append((name, sub))
        else:
            top_leaf_cmds.append((name, sub))

    lines: list[str] = [
        "<!-- Auto-generated by scripts/generate_cli_docs.py — do not edit manually. -->",
        "",
        "# CLI Reference",
        "",
        _normalize_text((getattr(root, "help", None) or "").strip()),
        "",
        "!!! tip \"Universal `--json` Contract\"",
        "    Every command and subcommand accepts `--json` (either before or after the subcommand) and emits deterministic machine-readable JSON with clean exit codes (`0` on success, non-zero with structured error JSON on failure).",
        "",
        "```text",
        _build_usage_line(root, [root_name]),
        "```",
        "",
        "## Command Index",
        "",
        "### Core Commands",
        "",
        "| Command | Summary |",
        "| --- | --- |",
    ]

    for name, cmd in top_leaf_cmds:
        full = f"{root_name} {name}"
        anchor = _slugify(full)
        summary = _escape_md_cell((getattr(cmd, "help", None) or "").split("\n")[0])
        lines.append(f"| [`{full}`](#{anchor}) | {summary} |")
    lines.append("")

    lines.extend(
        [
            "### Command Groups",
            "",
            "| Group | Subcommands | Summary |",
            "| --- | --- | --- |",
        ]
    )
    for name, grp in top_groups:
        full = f"{root_name} {name}"
        anchor = _slugify(full)
        sub_names = [
            f"`{sub_name}`"
            for sub_name, sub_cmd in (getattr(grp, "commands", None) or {}).items()
            if not getattr(sub_cmd, "hidden", False)
        ]
        summary = _escape_md_cell((getattr(grp, "help", None) or "").split("\n")[0])
        lines.append(f"| [`{full}`](#{anchor}) | {', '.join(sub_names)} | {summary} |")
    lines.append("")

    # Root global options (skip shell completion flags if hidden, keep all visible)
    root_params = list(getattr(root, "params", []) or [])
    if root_params:
        lines.append("## Global Options")
        lines.append("")
        lines.extend(_render_params_tables(root_params))

    lines.append("## Core Commands")
    lines.append("")
    for name, cmd in top_leaf_cmds:
        lines.extend(_render_command_block(cmd, [root_name, name], heading_level=3))

    for name, grp in top_groups:
        lines.extend(_render_command_block(grp, [root_name, name], heading_level=2))

    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate or verify MkDocs CLI reference from foundryctl.cli:app.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help="Path to write the generated Markdown file (default: docs/cli-reference.md).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Exit non-zero if the existing CLI reference file is missing or out of date.",
    )
    args = parser.parse_args(argv)

    generated = generate_cli_markdown()
    output_path: Path = args.output

    if args.check:
        if not output_path.is_file():
            print(
                f"ERROR: {output_path} does not exist. Run `python scripts/generate_cli_docs.py`.",
                file=sys.stderr,
            )
            return 1
        existing = output_path.read_text(encoding="utf-8")
        if existing != generated:
            diff = "".join(
                difflib.unified_diff(
                    existing.splitlines(keepends=True),
                    generated.splitlines(keepends=True),
                    fromfile=str(output_path),
                    tofile="generated",
                    n=2,
                )
            )
            print(
                f"ERROR: {output_path} is out of date. Run `python scripts/generate_cli_docs.py`.\n{diff[:4000]}",
                file=sys.stderr,
            )
            return 1
        print(f"OK: {output_path} is up to date.")
        return 0

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(generated, encoding="utf-8")
    print(f"Generated {output_path} ({len(generated.splitlines())} lines).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
