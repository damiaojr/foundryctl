"""Pydantic v2 data models for foundryctl configuration, status, backups, and Foundry data."""

from __future__ import annotations

import ipaddress
import math
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")
SAFE_MODEL_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:/@-]{0,127}$")
SAFE_IMAGE_RE = re.compile(
    r"^(?:[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?(?::[0-9]{1,5})?/)?"
    r"[a-z0-9]+(?:(?:[._]|__|[-]+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|[-]+)[a-z0-9]+)*)*"
    r"(?::[a-zA-Z0-9_][a-zA-Z0-9._-]{0,127})?"
    r"(?:@sha256:[0-9a-f]{64})?$"
)
SAFE_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}$"
)
SAFE_HOST_LABEL_RE = re.compile(
    r"^(?=.{1,253}$)[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*$"
)
SAFE_SIZE_RE = re.compile(r"^[1-9][0-9]*[bkmgBKMG]?$")
_MEM_LIMIT_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(b|k|kb|kib|m|mb|mib|g|gb|gib)?\s*$", re.IGNORECASE)
RCLONE_REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*:.+")
RCLONE_BWLIMIT_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?[kKmMgG]?$")
SAFE_R2_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{6,61}[A-Za-z0-9])$")
SAFE_R2_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")


def _validate_rclone_remote_str(value: str) -> str:
    """Validate an rclone remote target strictly as '<remote_name>:<non_empty_subdir>'."""
    if not isinstance(value, str):
        raise ValueError(f"backup.rclone_remote must be a string; got {type(value).__name__}")
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError(
            f"backup.rclone_remote must not contain newlines or control characters; got {value!r}"
        )
    cleaned = value.strip()
    if not cleaned or cleaned.startswith("-"):
        raise ValueError(
            f"backup.rclone_remote must be a non-empty '<remote>:<subdir>' target and not start with '-'; got {value!r}"
        )
    if not RCLONE_REMOTE_RE.match(cleaned):
        raise ValueError(
            f"backup.rclone_remote must match '<remote_name>:<non_empty_subdir>' (e.g. 'gdrive:foundry-backups'); got {value!r}"
        )
    _, remote_path = cleaned.split(":", 1)
    if not remote_path.strip():
        raise ValueError(
            f"backup.rclone_remote subdirectory path must not be empty or whitespace-only; got {value!r}"
        )
    segments = re.split(r"[/\\]", remote_path)
    for seg in segments:
        if seg.strip() == "..":
            raise ValueError(
                f"backup.rclone_remote must not contain '..' path traversal segments; got {value!r}"
            )
    meaningful_segments = [seg for seg in segments if seg.strip() and seg.strip() != "."]
    if not meaningful_segments:
        raise ValueError(
            f"backup.rclone_remote refuses root-only remote targets to prevent wiping a cloud drive root; "
            f"specify a subdirectory like 'gdrive:foundry-backups'; got {value!r}"
        )
    return cleaned


def _validate_rclone_bwlimit_str(value: str) -> str:
    """Validate an rclone bandwidth limit such as '10M', '500k', or '2.5G'."""
    if not isinstance(value, str):
        raise ValueError(f"backup.rclone_bwlimit must be a string; got {type(value).__name__}")
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError(
            f"backup.rclone_bwlimit must not contain newlines or control characters; got {value!r}"
        )
    cleaned = value.strip()
    if not cleaned or not RCLONE_BWLIMIT_RE.match(cleaned):
        raise ValueError(
            f"backup.rclone_bwlimit must match '<number>[k|M|G]' (e.g. '10M', '500k', '2.5M'); got {value!r}"
        )
    return cleaned


def _validate_safe_identifier(value: str, field_label: str) -> str:
    cleaned = value.strip()
    if not cleaned or cleaned.startswith("-") or not SAFE_NAME_RE.match(cleaned):
        raise ValueError(
            f"{field_label} must start with an alphanumeric character and contain only "
            f"[A-Za-z0-9._-] (no leading '-', whitespace, or slashes); got {value!r}"
        )
    return cleaned


def _validate_image_ref(value: str, field_label: str) -> str:
    cleaned = value.strip()
    if not cleaned or cleaned.startswith("-") or any(c.isspace() for c in cleaned) or not SAFE_IMAGE_RE.match(cleaned):
        raise ValueError(
            f"{field_label} must be a valid OCI image reference (registry/repo:tag and optional @sha256:...); "
            f"got {value!r}"
        )
    return cleaned


def _validate_size_spec(value: str, field_label: str) -> str:
    cleaned = value.strip()
    if not cleaned or cleaned.startswith("-") or not SAFE_SIZE_RE.match(cleaned):
        raise ValueError(
            f"{field_label} must be a positive size like '256m', '1536m', '2g', or '10m'; got {value!r}"
        )
    return cleaned


def parse_memory_limit_mb(limit: str) -> int | None:
    """Parse a container memory limit string (e.g. '1536m', '2g', '512mb', '2097152k') into integer MiB."""
    if not isinstance(limit, str):
        return None
    match = _MEM_LIMIT_RE.match(limit)
    if not match:
        return None
    num = float(match.group(1))
    if not math.isfinite(num) or num <= 0:
        return None
    unit = (match.group(2) or "b").lower()
    if unit in {"m", "mb", "mib"}:
        mb = num
    elif unit in {"g", "gb", "gib"}:
        mb = num * 1024.0
    elif unit in {"k", "kb", "kib"}:
        mb = num / 1024.0
    else:
        mb = num / (1024.0 * 1024.0)
    if not math.isfinite(mb) or mb < 1.0:
        return None
    return int(mb)


def _reject_bool_numeric(v: Any, field_label: str) -> Any:
    if isinstance(v, bool):
        raise ValueError(f"{field_label} must be a number, not a boolean; got {v!r}")
    return v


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
    memory_limit: str = "1536m"
    cpu_limit: float | None = Field(default=None, gt=0.0, le=64.0, allow_inf_nan=False)
    node_max_old_space_mb: int | None = Field(default=None, ge=256, le=32768)
    pids_limit: int = Field(default=256, ge=16, le=65536)
    log_max_size: str = "10m"
    inhibit_sleep: bool = True

    @field_validator("cpu_limit", "node_max_old_space_mb", mode="before")
    @classmethod
    def _reject_bool_limits(cls, v: Any, info: Any) -> Any:
        return _reject_bool_numeric(v, f"server.{info.field_name}")

    @field_validator("cpu_limit")
    @classmethod
    def _validate_cpu_limit(cls, v: float | None) -> float | None:
        if v is None:
            return None
        if not math.isfinite(v):
            raise ValueError(f"server.cpu_limit must be a finite number; got {v!r}")
        return v

    @model_validator(mode="after")
    def _validate_heap_against_memory_limit(self) -> "ServerConfig":
        if self.node_max_old_space_mb is not None:
            mem_mb = parse_memory_limit_mb(self.memory_limit)
            if mem_mb is not None and self.node_max_old_space_mb >= mem_mb:
                raise ValueError(
                    f"server.node_max_old_space_mb ({self.node_max_old_space_mb}) must be strictly less than "
                    f"server.memory_limit ({self.memory_limit} = {mem_mb} MiB)"
                )
        return self

    @field_validator("image")
    @classmethod
    def _validate_image(cls, v: str) -> str:
        return _validate_image_ref(v, "server.image")

    @field_validator("host")
    @classmethod
    def _validate_host(cls, v: str) -> str:
        v = v.strip()
        if not v or v.startswith("-") or any(c.isspace() for c in v):
            raise ValueError("server.host must be a valid non-empty host or IP")
        try:
            ipaddress.ip_address(v)
            return v
        except ValueError:
            pass
        if not SAFE_HOST_LABEL_RE.match(v):
            raise ValueError(f"server.host must be a valid IP address or hostname; got {v!r}")
        return v

    @field_validator("memory_limit")
    @classmethod
    def _validate_memory_limit(cls, v: str) -> str:
        return _validate_size_spec(v, "server.memory_limit")

    @field_validator("log_max_size")
    @classmethod
    def _validate_log_max_size(cls, v: str) -> str:
        return _validate_size_spec(v, "server.log_max_size")

    @field_validator("pod_name", "container_name", "tunnel_container_name")
    @classmethod
    def _validate_names(cls, v: str, info: Any) -> str:
        return _validate_safe_identifier(v, f"server.{info.field_name}")


class TunnelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["quick", "named", "none"] = "quick"
    image: str = "docker.io/cloudflare/cloudflared:latest"
    hostname: str | None = None
    protocol: Literal["auto", "http2", "quic"] = "auto"
    metrics_port: int = Field(default=2000, ge=1024, le=65535)
    url_timeout_seconds: int = Field(default=45, ge=5, le=300)
    memory_limit: str = "256m"
    cpu_limit: float | None = Field(default=None, gt=0.0, le=16.0, allow_inf_nan=False)
    gomaxprocs: int | None = Field(default=None, ge=1, le=32)
    pids_limit: int = Field(default=128, ge=16, le=65536)

    @field_validator("cpu_limit", "gomaxprocs", mode="before")
    @classmethod
    def _reject_bool_limits(cls, v: Any, info: Any) -> Any:
        return _reject_bool_numeric(v, f"tunnel.{info.field_name}")

    @field_validator("cpu_limit")
    @classmethod
    def _validate_cpu_limit(cls, v: float | None) -> float | None:
        if v is None:
            return None
        if not math.isfinite(v):
            raise ValueError(f"tunnel.cpu_limit must be a finite number; got {v!r}")
        return v

    @field_validator("image")
    @classmethod
    def _validate_image(cls, v: str) -> str:
        return _validate_image_ref(v, "tunnel.image")

    @field_validator("hostname")
    @classmethod
    def _normalize_hostname(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip().removeprefix("https://").removeprefix("http://").rstrip("/")
        if not cleaned:
            return None
        if cleaned.startswith("-") or any(c.isspace() for c in cleaned) or not SAFE_HOSTNAME_RE.match(cleaned):
            raise ValueError(f"tunnel.hostname must be a valid public hostname (FQDN); got {v!r}")
        return cleaned

    @field_validator("memory_limit")
    @classmethod
    def _validate_memory_limit(cls, v: str) -> str:
        return _validate_size_spec(v, "tunnel.memory_limit")


class BackupConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    retain: int = Field(default=10, ge=1, le=500)
    compression: Literal["gzip", "zstd"] = "gzip"
    protected_labels: list[str] = Field(default_factory=list)
    backend: Literal["tar", "restic"] = "tar"
    restic_repository: str | None = None
    stale_warning_days: int = Field(default=7, ge=0, le=365)
    rclone_remote: str | None = None
    rclone_auto_sync: bool = False
    rclone_bwlimit: str | None = None
    low_priority: bool = True

    @field_validator("restic_repository")
    @classmethod
    def _validate_restic_repository(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if any(ord(c) < 32 or ord(c) == 127 for c in v):
            raise ValueError(
                f"backup.restic_repository must not contain newlines or control characters; got {v!r}"
            )
        cleaned = v.strip()
        if not cleaned:
            return None
        if cleaned.startswith("-"):
            raise ValueError(
                f"backup.restic_repository must not start with '-'; got {v!r}"
            )
        return cleaned

    @field_validator("rclone_remote")
    @classmethod
    def _validate_rclone_remote(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _validate_rclone_remote_str(v)

    @field_validator("rclone_bwlimit")
    @classmethod
    def _validate_rclone_bwlimit(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _validate_rclone_bwlimit_str(v)


class WatchdogConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    interval_seconds: int = Field(default=15, ge=2, le=3600)
    max_restarts: int = Field(default=3, ge=0, le=50)
    backoff_base_seconds: int = Field(default=5, ge=1, le=300)
    wake_grace_seconds: int = Field(default=45, ge=0, le=600)
    startup_grace_seconds: int = Field(default=30, ge=0, le=300)
    idle_stop_minutes: int = Field(default=0, ge=0, le=1440)
    idle_stop_backup: bool = True
    low_battery_percent: int = Field(default=15, ge=0, le=90)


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


class AssetsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    r2_account_id: str | None = None
    r2_bucket: str | None = None
    r2_prefix: str = ""

    @field_validator("r2_account_id", mode="before")
    @classmethod
    def _validate_r2_account_id(cls, v: Any) -> str | None:
        if v is None:
            return None
        if isinstance(v, bool) or not isinstance(v, str):
            raise ValueError(f"assets.r2_account_id must be a string; got {type(v).__name__}")
        if any(ord(c) < 32 or ord(c) == 127 for c in v):
            raise ValueError(
                f"assets.r2_account_id must not contain newlines or control characters; got {v!r}"
            )
        cleaned = v.strip()
        if not cleaned:
            return None
        if cleaned.startswith("-") or not SAFE_R2_ACCOUNT_ID_RE.match(cleaned):
            raise ValueError(
                f"assets.r2_account_id must be a valid 8-63 character RFC 1123 DNS label "
                f"([A-Za-z0-9-], starting/ending alphanumeric, no '_' or whitespace); got {v!r}"
            )
        return cleaned

    @field_validator("r2_bucket", mode="before")
    @classmethod
    def _validate_r2_bucket(cls, v: Any) -> str | None:
        if v is None:
            return None
        if isinstance(v, bool) or not isinstance(v, str):
            raise ValueError(f"assets.r2_bucket must be a string; got {type(v).__name__}")
        if any(ord(c) < 32 or ord(c) == 127 for c in v):
            raise ValueError(
                f"assets.r2_bucket must not contain newlines or control characters; got {v!r}"
            )
        cleaned = v.strip()
        if not cleaned:
            return None
        if ".." in cleaned or not SAFE_R2_BUCKET_RE.match(cleaned):
            raise ValueError(
                f"assets.r2_bucket must be a valid lowercase S3/R2 bucket name "
                f"(3-63 chars, [a-z0-9.-], no '..'); got {v!r}"
            )
        return cleaned

    @field_validator("r2_prefix", mode="before")
    @classmethod
    def _validate_r2_prefix(cls, v: Any) -> str:
        if v is None:
            return ""
        if isinstance(v, bool) or not isinstance(v, str):
            raise ValueError(f"assets.r2_prefix must be a string; got {type(v).__name__}")
        if any(ord(c) < 32 or ord(c) == 127 for c in v):
            raise ValueError(
                f"assets.r2_prefix must not contain newlines or control characters; got {v!r}"
            )
        cleaned = v.strip()
        if not cleaned:
            return ""
        if cleaned.startswith("/") or cleaned.startswith("-") or "\\" in cleaned:
            raise ValueError(
                f"assets.r2_prefix must be a safe relative prefix without leading '/', leading '-', or '\\'; got {v!r}"
            )
        normalized = cleaned.removesuffix("/")
        segments = normalized.split("/")
        if any(seg in {"", ".", ".."} or seg.strip() in {"", ".", ".."} for seg in segments):
            raise ValueError(
                f"assets.r2_prefix must not contain empty ('//'), '.', or '..' path segments; got {v!r}"
            )
        return normalized


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    server: ServerConfig = Field(default_factory=ServerConfig)
    tunnel: TunnelConfig = Field(default_factory=TunnelConfig)
    backup: BackupConfig = Field(default_factory=BackupConfig)
    watchdog: WatchdogConfig = Field(default_factory=WatchdogConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    assets: AssetsConfig = Field(default_factory=AssetsConfig)

    @model_validator(mode="after")
    def _validate_cross_fields(self) -> "AppConfig":
        if self.tunnel.mode != "none" and self.tunnel.metrics_port == self.server.port:
            raise ValueError(
                f"tunnel.metrics_port ({self.tunnel.metrics_port}) must not equal server.port ({self.server.port})"
            )
        return self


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
    active_users: int | None = None
    foundry_version: str | None = None
    memory_mb: float | None = None
    memory_limit_mb: float | None = None
    cpu_percent: float | None = None
    error: str | None = None


class TunnelStatus(BaseModel):
    enabled: bool = True
    mode: Literal["quick", "named", "none"] = "quick"
    state: Literal["stopped", "starting", "connected", "degraded", "error"] = "stopped"
    public_url: str | None = None
    error: str | None = None


class WatchdogStatus(BaseModel):
    running: bool = False
    pid: int | None = None
    managed_by: Literal["systemd-user", "systemd", "pid", "none"] = "none"
    restart_count: int = 0
    last_check_at: str | None = None
    escalation_enabled: bool = False
    active_incident: str | None = None
    last_incident: str | None = None
    last_incident_at: str | None = None
    last_incident_resolved_at: str | None = None


class AgentStatus(BaseModel):
    active: bool = False
    pid: int | None = None
    window_address: str | None = None
    conversation_id: str | None = None
    escalation_enabled: bool = False
    last_diagnosis_at: str | None = None
    last_diagnosis_summary: str | None = None
    last_diagnosis_status: Literal["healthy", "degraded", "critical", "unknown"] | None = None
    last_diagnosis_actions: list[str] = Field(default_factory=list)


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
    pinned: bool = False
    compression: str = "gzip"
    image_digests: dict[str, str] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    scope: Literal["full", "world-only"] = "full"
    backend: Literal["tar", "restic"] = "tar"


BackupRecord = BackupMeta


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


class DiagnosisReport(BaseModel):
    status: Literal["healthy", "degraded", "critical", "unknown"] = "unknown"
    headline: str
    root_cause: str = ""
    actions: list[str] = Field(default_factory=list)


class AgentState(BaseModel):
    active: bool = False
    pid: int | None = None
    pid_starttime: int | None = None
    window_address: str | None = None
    conversation_id: str | None = None
    escalation_enabled: bool = False
    model: str | None = None
    effort: str | None = None
    started_at: str | None = None
    last_diagnosis_at: str | None = None
    last_diagnosis_summary: str | None = None
    last_diagnosis_status: Literal["healthy", "degraded", "critical", "unknown"] | None = None
    last_diagnosis_actions: list[str] = Field(default_factory=list)


class WatchdogState(BaseModel):
    desired_state: Literal["running", "stopped"] = "stopped"
    managed_by: Literal["systemd-user", "systemd", "pid", "none"] = "none"
    restart_count: int = 0
    healthy_streak: int = 0
    last_check_at: str | None = None
    active_incident: str | None = None
    last_incident: str | None = None
    last_incident_at: str | None = None
    last_incident_resolved_at: str | None = None
    last_restart_at: str | None = None
    wake_grace_until: str | None = None
    idle_since: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
