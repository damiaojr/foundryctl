"""Pydantic v2 data models for foundryctl configuration, status, backups, and Foundry data."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")
SAFE_MODEL_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:/@-]{0,127}$")


def _validate_safe_identifier(value: str, field_label: str) -> str:
    cleaned = value.strip()
    if not cleaned or cleaned.startswith("-") or not SAFE_NAME_RE.match(cleaned):
        raise ValueError(
            f"{field_label} must start with an alphanumeric character and contain only "
            f"[A-Za-z0-9._-] (no leading '-', whitespace, or slashes); got {value!r}"
        )
    return cleaned


class ServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image: str = "docker.io/felddy/foundryvtt:release"
    host: str = "127.0.0.1"
    port: int = Field(default=30000, ge=1, le=65535)
    pod_name: str = "foundryctl-pod"
    container_name: str = "foundryctl-server"
    tunnel_container_name: str = "foundryctl-tunnel"
    minify_static_files: bool = True
    preserve_config: bool = True
    startup_timeout_seconds: int = Field(default=120, ge=5, le=600)

    @field_validator("host")
    @classmethod
    def _validate_host(cls, v: str) -> str:
        v = v.strip()
        if not v or v.startswith("-"):
            raise ValueError("server.host must be a valid non-empty host or IP")
        return v

    @field_validator("pod_name", "container_name", "tunnel_container_name")
    @classmethod
    def _validate_names(cls, v: str, info: Any) -> str:
        return _validate_safe_identifier(v, f"server.{info.field_name}")


class TunnelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["quick", "named", "none"] = "quick"
    image: str = "docker.io/cloudflare/cloudflared:latest"
    hostname: str | None = None
    url_timeout_seconds: int = Field(default=45, ge=5, le=300)

    @field_validator("hostname")
    @classmethod
    def _normalize_hostname(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip().removeprefix("https://").removeprefix("http://").rstrip("/")
        return cleaned or None


class BackupConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    retain: int = Field(default=10, ge=1, le=500)


class WatchdogConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    interval_seconds: int = Field(default=15, ge=2, le=3600)
    max_restarts: int = Field(default=3, ge=0, le=50)
    backoff_base_seconds: int = Field(default=5, ge=1, le=300)


class AgentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str | None = None
    effort: Literal["none", "low", "medium", "high", "xhigh", "max"] | None = None
    escalation_enabled: bool = False
    diagnose_timeout_seconds: int = Field(default=90, ge=10, le=600)
    window_title: str = "foundryctl-agent"

    @field_validator("window_title")
    @classmethod
    def _validate_window_title(cls, v: str) -> str:
        return _validate_safe_identifier(v, "agent.window_title")

    @field_validator("model")
    @classmethod
    def _validate_model(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return None
        if cleaned.startswith("-") or not SAFE_MODEL_RE.match(cleaned):
            raise ValueError(f"agent.model contains unsafe characters or leading '-': {v!r}")
        return cleaned


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    server: ServerConfig = Field(default_factory=ServerConfig)
    tunnel: TunnelConfig = Field(default_factory=TunnelConfig)
    backup: BackupConfig = Field(default_factory=BackupConfig)
    watchdog: WatchdogConfig = Field(default_factory=WatchdogConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)


# --- Canonical state.json / status --json models ---


class ServerStatus(BaseModel):
    state: Literal["stopped", "starting", "running", "exited", "error"] = "stopped"
    healthy: bool = False
    container_name: str = "foundryctl-server"
    image: str = "docker.io/felddy/foundryvtt:release"
    port: int = 30000
    local_url: str = "http://127.0.0.1:30000"
    uptime_seconds: int = 0
    active_world: str | None = None
    foundry_version: str | None = None
    error: str | None = None


class TunnelStatus(BaseModel):
    enabled: bool = True
    mode: Literal["quick", "named", "none"] = "quick"
    state: Literal["stopped", "starting", "connected", "error"] = "stopped"
    public_url: str | None = None
    error: str | None = None


class WatchdogStatus(BaseModel):
    running: bool = False
    pid: int | None = None
    managed_by: Literal["systemd", "pid", "none"] = "none"
    restart_count: int = 0
    last_check_at: str | None = None
    escalation_enabled: bool = False
    last_incident: str | None = None


class AgentStatus(BaseModel):
    active: bool = False
    pid: int | None = None
    window_address: str | None = None
    conversation_id: str | None = None
    escalation_enabled: bool = False
    last_diagnosis_at: str | None = None
    last_diagnosis_summary: str | None = None


class BackupsSummary(BaseModel):
    count: int = 0
    last_backup_at: str | None = None
    last_backup_id: str | None = None


class StatusPayload(BaseModel):
    schema_version: int = 1
    updated_at: str
    overall: Literal["stopped", "starting", "running", "degraded", "error"] = "stopped"
    server: ServerStatus = Field(default_factory=ServerStatus)
    tunnel: TunnelStatus = Field(default_factory=TunnelStatus)
    watchdog: WatchdogStatus = Field(default_factory=WatchdogStatus)
    agent: AgentStatus = Field(default_factory=AgentStatus)
    backups: BackupsSummary = Field(default_factory=BackupsSummary)
    credentials_configured: bool = False


# --- Operational / metadata models ---


class BackupMeta(BaseModel):
    id: str
    created_at: str
    label: str | None = None
    filename: str
    size_bytes: int
    sha256: str
    foundry_version: str | None = None


class WorldInfo(BaseModel):
    id: str
    title: str
    system: str | None = None
    version: str | None = None
    core_version: str | None = None
    is_default: bool = False
    path: str


class ModuleInfo(BaseModel):
    id: str
    title: str
    version: str | None = None
    manifest: str | None = None
    enabled: bool | None = None
    path: str


class SystemInfo(BaseModel):
    id: str
    title: str
    version: str | None = None
    manifest: str | None = None
    path: str


class DoctorCheck(BaseModel):
    name: str
    status: Literal["ok", "warn", "error"]
    message: str
    remediation: str | None = None


class DoctorReport(BaseModel):
    ok: bool
    checked_at: str
    checks: list[DoctorCheck] = Field(default_factory=list)


class AgentState(BaseModel):
    active: bool = False
    pid: int | None = None
    window_address: str | None = None
    conversation_id: str | None = None
    escalation_enabled: bool = False
    model: str | None = None
    effort: str | None = None
    started_at: str | None = None
    last_diagnosis_at: str | None = None
    last_diagnosis_summary: str | None = None


class WatchdogState(BaseModel):
    desired_state: Literal["running", "stopped"] = "stopped"
    managed_by: Literal["systemd", "pid", "none"] = "none"
    restart_count: int = 0
    last_check_at: str | None = None
    last_incident: str | None = None
    last_restart_at: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
