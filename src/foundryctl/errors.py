"""Domain exception hierarchy for foundryctl."""

from __future__ import annotations


class FoundryError(Exception):
    """Base error with machine-readable code and CLI exit code."""

    code: str = "foundry_error"
    exit_code: int = 1

    def __init__(self, message: str, *, code: str | None = None, exit_code: int | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        if exit_code is not None:
            self.exit_code = exit_code


class ConfigError(FoundryError):
    code = "config_error"
    exit_code = 2


class SecretError(FoundryError):
    code = "secret_error"
    exit_code = 2


class PodmanError(FoundryError):
    code = "podman_error"
    exit_code = 3


class TunnelError(FoundryError):
    code = "tunnel_error"
    exit_code = 4


class BackupError(FoundryError):
    code = "backup_error"
    exit_code = 5


class DataError(FoundryError):
    code = "data_error"
    exit_code = 6


class WatchdogError(FoundryError):
    code = "watchdog_error"
    exit_code = 7


class AgentError(FoundryError):
    code = "agent_error"
    exit_code = 8
