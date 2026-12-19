"""Secret storage (0600 atomic secrets.env) and log redaction helpers."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any
from urllib.parse import quote

from foundryctl.errors import SecretError
from foundryctl.paths import FoundryPaths, atomic_write_text, get_paths

ALLOWED_SECRET_KEYS: tuple[str, ...] = (
    "FOUNDRY_USERNAME",
    "FOUNDRY_PASSWORD",
    "FOUNDRY_RELEASE_URL",
    "FOUNDRY_ADMIN_KEY",
    "FOUNDRY_LICENSE_KEY",
    "CLOUDFLARE_TUNNEL_TOKEN",
    "RESTIC_PASSWORD",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
)
ALLOWED_SECRET_KEY_SET = frozenset(ALLOWED_SECRET_KEYS)
# Keys whose values should be scrubbed from logs/diagnostics (excludes FOUNDRY_USERNAME to avoid corrupting logs).
REDACTED_SECRET_KEYS = frozenset(
    {
        "FOUNDRY_PASSWORD",
        "FOUNDRY_RELEASE_URL",
        "FOUNDRY_ADMIN_KEY",
        "FOUNDRY_LICENSE_KEY",
        "CLOUDFLARE_TUNNEL_TOKEN",
        "RESTIC_PASSWORD",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
    }
)


def validate_secret_key(key: str) -> str:
    normalized = key.strip()
    if normalized not in ALLOWED_SECRET_KEY_SET:
        allowed = ", ".join(ALLOWED_SECRET_KEYS)
        raise SecretError(f"Unsupported secret key {key!r}. Allowed keys: {allowed}")
    return normalized


def validate_secret_value(key: str, value: str) -> str:
    if "\n" in value or "\r" in value or "\x00" in value:
        raise SecretError(f"Secret value for {key} must not contain newlines or NUL bytes.")
    return value


def load_secrets(paths: FoundryPaths | None = None) -> dict[str, str]:
    """Load secrets from secrets.env. Returns empty dict if file does not exist."""
    p = paths or get_paths()
    if not p.secrets_file.exists():
        return {}
    secrets: dict[str, str] = {}
    try:
        text = p.secrets_file.read_text(encoding="utf-8")
    except OSError as exc:
        raise SecretError(f"Failed to read {p.secrets_file}: {exc}") from exc

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise SecretError(f"Malformed line {lineno} in {p.secrets_file}")
        key, val = line.split("=", 1)
        key = key.strip()
        if key in ALLOWED_SECRET_KEY_SET and val != "":
            secrets[key] = val
    return secrets


def save_secrets(secrets: dict[str, str], paths: FoundryPaths | None = None) -> Path:
    """Atomically write secrets.env with strict 0600 permissions."""
    p = paths or get_paths()
    p.ensure_dirs()
    lines = [
        "# foundryctl secrets (mode 0600) — do not share or commit",
    ]
    for key in ALLOWED_SECRET_KEYS:
        val = secrets.get(key)
        if val is not None and val != "":
            validate_secret_value(key, val)
            lines.append(f"{key}={val}")
    content = "\n".join(lines) + "\n"
    atomic_write_text(p.secrets_file, content, mode=0o600)
    return p.secrets_file


def set_secret(key: str, value: str, paths: FoundryPaths | None = None) -> Path:
    """Set or update a single secret key atomically with 0600 permissions."""
    norm_key = validate_secret_key(key)
    clean_val = validate_secret_value(norm_key, value)
    if not clean_val:
        raise SecretError(f"Secret value for {norm_key} cannot be empty. Use `secrets unset {norm_key}` to remove it.")
    secrets = load_secrets(paths)
    secrets[norm_key] = clean_val
    return save_secrets(secrets, paths)


def unset_secret(key: str, paths: FoundryPaths | None = None) -> bool:
    """Remove a single secret key. Returns True if key existed."""
    norm_key = validate_secret_key(key)
    secrets = load_secrets(paths)
    existed = norm_key in secrets
    if existed:
        del secrets[norm_key]
        save_secrets(secrets, paths)
    return existed


def has_admin_key_configured(secrets: dict[str, str] | None = None, paths: FoundryPaths | None = None) -> bool:
    """Return True if FoundryVTT admin key is configured via secret or Config/admin.txt."""
    p = paths or get_paths()
    loaded = secrets if secrets is not None else load_secrets(p)
    if loaded.get("FOUNDRY_ADMIN_KEY"):
        return True
    return (p.data_dir / "Config" / "admin.txt").is_file()


def has_local_foundry_cache(paths: FoundryPaths | None = None) -> bool:
    """Check whether a local FoundryVTT-*.zip archive exists in cache_dir."""
    p = paths or get_paths()
    if not p.cache_dir.exists():
        return False
    return any(p.cache_dir.glob("FoundryVTT-*.zip")) or any(p.cache_dir.glob("foundryvtt-*.zip"))


def secrets_permissions_ok(paths: FoundryPaths | None = None) -> bool:
    """Return True if secrets.env either does not exist or has no group/other permissions."""
    p = paths or get_paths()
    if not p.secrets_file.exists():
        return True
    st = os.stat(p.secrets_file)
    return (stat.S_IMODE(st.st_mode) & 0o077) == 0


def detect_auth_mode(secrets: dict[str, str], paths: FoundryPaths | None = None) -> str:
    """Detect FoundryVTT download/auth mode: credentials | release_url | local_cache | none."""
    if secrets.get("FOUNDRY_USERNAME") and secrets.get("FOUNDRY_PASSWORD"):
        return "credentials"
    if secrets.get("FOUNDRY_RELEASE_URL"):
        return "release_url"
    if has_local_foundry_cache(paths):
        return "local_cache"
    return "none"


def get_secrets_status(paths: FoundryPaths | None = None) -> dict[str, Any]:
    """Return safe secret status metadata. NEVER returns secret values."""
    p = paths or get_paths()
    secrets = load_secrets(p)
    auth_mode = detect_auth_mode(secrets, p)
    return {
        "configured": auth_mode != "none",
        "auth_mode": auth_mode,
        "file_exists": p.secrets_file.exists(),
        "permissions_ok": secrets_permissions_ok(p),
        "keys": {key: bool(secrets.get(key)) for key in ALLOWED_SECRET_KEYS},
    }


def _redaction_candidates(secrets: dict[str, str] | None = None) -> list[str]:
    if secrets is None:
        try:
            secrets = load_secrets()
        except SecretError:
            secrets = {}
    candidates: set[str] = set()
    for key, val in secrets.items():
        if not val or key == "FOUNDRY_USERNAME":
            continue
        candidates.add(val)
        encoded = quote(val, safe="")
        if encoded and encoded != val:
            candidates.add(encoded)
        json_escaped = json.dumps(val)[1:-1]
        if json_escaped and json_escaped != val:
            candidates.add(json_escaped)
        json_utf8 = json.dumps(val, ensure_ascii=False)[1:-1]
        if json_utf8 and json_utf8 != val:
            candidates.add(json_utf8)
    # Replace longest secrets first to prevent partial overlap leaks.
    return sorted(candidates, key=len, reverse=True)


def redact(text: str, secrets: dict[str, str] | None = None) -> str:
    """Scrub sensitive secret values (raw, URL-encoded, and JSON-escaped) from *text*."""
    if not text:
        return text
    redacted = text
    for secret_val in _redaction_candidates(secrets):
        redacted = redacted.replace(secret_val, "[REDACTED]")
    return redacted


def redact_data(obj: Any, secrets: dict[str, str] | None = None) -> Any:
    """Recursively redact sensitive secrets across strings inside dicts/lists prior to serialization."""
    candidates = _redaction_candidates(secrets)
    if not candidates:
        return obj

    def _scrub_str(s: str) -> str:
        out = s
        for secret_val in candidates:
            out = out.replace(secret_val, "[REDACTED]")
        return out

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            return _scrub_str(node)
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if isinstance(node, tuple):
            return tuple(_walk(item) for item in node)
        if isinstance(node, dict):
            return {_walk(k): _walk(v) for k, v in node.items()}
        return node

    return _walk(obj)
