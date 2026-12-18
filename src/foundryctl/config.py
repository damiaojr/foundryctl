"""Configuration loading, saving, dotted-key mutation, and validation."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from foundryctl.errors import ConfigError
from foundryctl.models import AppConfig
from foundryctl.paths import FoundryPaths, atomic_write_text, get_paths


def _toml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        # ensure_ascii=False avoids emitting invalid TOML UTF-16 surrogates for non-BMP Unicode.
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_scalar(item) for item in value) + "]"
    raise ConfigError(f"Unsupported TOML value type: {type(value).__name__}")


def dump_toml(data: dict[str, Any]) -> str:
    """Serialize a two-level config dict into valid TOML."""
    lines: list[str] = [
        "# foundryctl configuration",
        "# Managed by `foundryctl config set` — edits are validated against schema.",
        "",
    ]
    for section, section_val in data.items():
        if not isinstance(section_val, dict):
            if section_val is not None:
                lines.append(f"{section} = {_toml_scalar(section_val)}")
            continue
        lines.append(f"[{section}]")
        for key, val in section_val.items():
            if val is None:
                continue
            lines.append(f"{key} = {_toml_scalar(val)}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def load_config(paths: FoundryPaths | None = None) -> AppConfig:
    """Load AppConfig from config.toml, returning defaults if file does not exist."""
    p = paths or get_paths()
    if not p.config_file.exists():
        return AppConfig()
    try:
        raw_text = p.config_file.read_text(encoding="utf-8")
        parsed = tomllib.loads(raw_text)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Failed to parse {p.config_file}: {exc}") from exc
    try:
        return AppConfig.model_validate(parsed)
    except ValidationError as exc:
        raise ConfigError(f"Invalid configuration in {p.config_file}: {exc}") from exc


def save_config(cfg: AppConfig, paths: FoundryPaths | None = None) -> Path:
    """Validate and atomically save AppConfig to config.toml."""
    p = paths or get_paths()
    p.ensure_dirs()
    validated = AppConfig.model_validate(cfg.model_dump())
    toml_text = dump_toml(validated.model_dump())
    # Round-trip safety check
    tomllib.loads(toml_text)
    atomic_write_text(p.config_file, toml_text, mode=0o644)
    return p.config_file


def _coerce_value(raw: str, current: Any, annotation_hint: str = "") -> Any:
    stripped = raw.strip()
    lower = stripped.lower()
    if isinstance(current, list) or "list[" in annotation_hint:
        if not stripped or lower in {"none", "null", "[]"}:
            return []
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ConfigError(f"Expected JSON list or comma-separated values, got {raw!r}") from exc
            if not isinstance(parsed, list):
                raise ConfigError(f"Expected list value, got {raw!r}")
            return [str(item).strip() for item in parsed if str(item).strip()]
        return [item.strip() for item in stripped.split(",") if item.strip()]
    if lower in {"none", "null", ""}:
        return None
    if isinstance(current, bool) or "bool" in annotation_hint:
        if lower in {"true", "1", "yes", "on"}:
            return True
        if lower in {"false", "0", "no", "off"}:
            return False
        raise ConfigError(f"Expected boolean value (true/false), got {raw!r}")
    if isinstance(current, int) and not isinstance(current, bool):
        try:
            return int(stripped)
        except ValueError as exc:
            raise ConfigError(f"Expected integer value, got {raw!r}") from exc
    if "int" in annotation_hint and "str" not in annotation_hint:
        try:
            return int(stripped)
        except ValueError as exc:
            raise ConfigError(f"Expected integer value, got {raw!r}") from exc
    return stripped


def get_config_value(cfg: AppConfig, dotted_key: str) -> Any:
    """Retrieve a value from AppConfig using a dotted key like 'tunnel.mode'."""
    parts = [part for part in dotted_key.strip().split(".") if part]
    if len(parts) != 2:
        raise ConfigError(f"Config key must be in 'section.field' format, got {dotted_key!r}")
    section_name, field_name = parts
    data = cfg.model_dump()
    if section_name not in data or not isinstance(data[section_name], dict):
        raise ConfigError(f"Unknown config section: {section_name!r}")
    if field_name not in data[section_name]:
        raise ConfigError(f"Unknown config key: {dotted_key!r}")
    return data[section_name][field_name]


def set_config_value(
    dotted_key: str,
    raw_value: str,
    paths: FoundryPaths | None = None,
) -> tuple[AppConfig, Any]:
    """Update a dotted config key, validate via Pydantic, and save atomically."""
    p = paths or get_paths()
    cfg = load_config(p)
    parts = [part for part in dotted_key.strip().split(".") if part]
    if len(parts) != 2:
        raise ConfigError(f"Config key must be in 'section.field' format, got {dotted_key!r}")
    section_name, field_name = parts
    data = cfg.model_dump()
    if section_name not in data or not isinstance(data[section_name], dict):
        raise ConfigError(f"Unknown config section: {section_name!r}")
    if field_name not in data[section_name]:
        raise ConfigError(f"Unknown config key: {dotted_key!r}")

    section_model = getattr(cfg, section_name)
    field_info = type(section_model).model_fields[field_name]
    current_val = data[section_name][field_name]
    annotation_hint = str(field_info.annotation)
    coerced = _coerce_value(raw_value, current_val, annotation_hint=annotation_hint)

    data[section_name][field_name] = coerced
    try:
        updated = AppConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"Invalid value for {dotted_key}: {exc}") from exc

    save_config(updated, p)
    return updated, get_config_value(updated, dotted_key)


def validate_config(paths: FoundryPaths | None = None) -> tuple[bool, list[str], AppConfig | None]:
    """Validate config.toml and return (valid, warnings_or_errors, config)."""
    p = paths or get_paths()
    issues: list[str] = []
    try:
        cfg = load_config(p)
    except ConfigError as exc:
        return False, [str(exc)], None

    if cfg.tunnel.mode == "named" and not cfg.tunnel.hostname:
        issues.append("tunnel.mode is 'named' but tunnel.hostname is not configured.")
    if cfg.tunnel.mode != "none" and cfg.tunnel.metrics_port == cfg.server.port:
        issues.append(
            f"tunnel.metrics_port ({cfg.tunnel.metrics_port}) must not equal server.port ({cfg.server.port})."
        )
    if cfg.backup.backend == "restic" and not cfg.backup.restic_repository:
        issues.append("backup.backend is 'restic' but backup.restic_repository is not configured.")
    if cfg.backup.rclone_auto_sync and not cfg.backup.rclone_remote:
        issues.append("backup.rclone_auto_sync is true but backup.rclone_remote is not configured.")
    return len(issues) == 0, issues, cfg
