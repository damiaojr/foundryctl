"""XDG path management, atomic filesystem primitives, and fcntl file locks."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

_REENTRANT_LOCK_GUARD = threading.Lock()
_REENTRANT_LOCKS: dict[Path, tuple[int, Any]] = {}


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format with Z suffix."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _xdg_dir(env_var: str, fallback_rel: tuple[str, ...]) -> Path:
    val = os.environ.get(env_var, "").strip()
    if val:
        return Path(val).expanduser()
    return Path.home().joinpath(*fallback_rel)


@dataclass(frozen=True)
class FoundryPaths:
    config_dir: Path
    data_root: Path
    state_dir: Path
    home_dir: Path

    @property
    def config_file(self) -> Path:
        return self.config_dir / "config.toml"

    @property
    def secrets_file(self) -> Path:
        return self.config_dir / "secrets.env"

    @property
    def data_dir(self) -> Path:
        return self.data_root / "data"

    @property
    def cache_dir(self) -> Path:
        return self.data_root / "cache"

    @property
    def backups_dir(self) -> Path:
        return self.data_root / "backups"

    @property
    def state_file(self) -> Path:
        return self.state_dir / "state.json"

    @property
    def runtime_dir(self) -> Path:
        return self.state_dir / "run"

    @property
    def watchdog_pid_file(self) -> Path:
        return self.state_dir / "watchdog.pid"

    @property
    def watchdog_log_file(self) -> Path:
        return self.state_dir / "watchdog.log"

    @property
    def watchdog_state_file(self) -> Path:
        return self.state_dir / "watchdog.json"

    @property
    def agent_state_file(self) -> Path:
        return self.state_dir / "agent.json"

    @property
    def last_diagnosis_file(self) -> Path:
        return self.state_dir / "last-diagnosis.json"

    @property
    def last_diagnosis_md_file(self) -> Path:
        return self.state_dir / "last-diagnosis.md"

    @property
    def rclone_sync_state_file(self) -> Path:
        return self.state_dir / "rclone-sync.json"

    @property
    def restic_summary_cache_file(self) -> Path:
        return self.state_dir / "restic-backups-summary.json"

    @property
    def stack_lock_file(self) -> Path:
        return self.runtime_dir / "stack.lock"

    @property
    def rclone_lock_file(self) -> Path:
        return self.runtime_dir / "rclone.lock"

    @property
    def watchdog_state_lock_file(self) -> Path:
        return self.runtime_dir / "watchdog-state.lock"

    @property
    def watchdog_instance_lock_file(self) -> Path:
        return self.runtime_dir / "watchdog.lock"

    @property
    def inhibit_state_file(self) -> Path:
        return self.runtime_dir / "inhibit.json"

    @property
    def systemd_user_unit_file(self) -> Path:
        return self.config_dir.parent / "systemd" / "user" / "foundryctl-watchdog.service"

    @property
    def skill_install_file(self) -> Path:
        return self.home_dir / ".gemini" / "config" / "skills" / "foundryctl" / "SKILL.md"

    @property
    def desktop_entry_file(self) -> Path:
        return self.data_root.parent / "applications" / "foundryctl.desktop"

    @property
    def desktop_icon_file(self) -> Path:
        return self.data_root.parent / "icons" / "hicolor" / "scalable" / "apps" / "foundryctl.svg"

    def ensure_dirs(self) -> None:
        """Create required XDG directories with strict 0700 permissions on private roots."""
        for directory in (
            self.config_dir,
            self.data_root,
            self.data_dir,
            self.cache_dir,
            self.backups_dir,
            self.state_dir,
            self.runtime_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        for private_dir in (
            self.config_dir,
            self.data_root,
            self.state_dir,
            self.backups_dir,
            self.runtime_dir,
        ):
            try:
                os.chmod(private_dir, 0o700)
            except OSError:
                pass


def get_paths() -> FoundryPaths:
    """Resolve XDG-compliant paths dynamically from environment variables."""
    config_base = _xdg_dir("XDG_CONFIG_HOME", (".config",))
    data_base = _xdg_dir("XDG_DATA_HOME", (".local", "share"))
    state_base = _xdg_dir("XDG_STATE_HOME", (".local", "state"))
    return FoundryPaths(
        config_dir=config_base / "foundryctl",
        data_root=data_base / "foundryctl",
        state_dir=state_base / "foundryctl",
        home_dir=Path.home(),
    )


def atomic_write_text(path: Path, content: str, *, mode: int | None = 0o600) -> None:
    """Atomically write UTF-8 text to *path* using a same-directory temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        if mode is not None:
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        if mode is not None:
            os.chmod(path, mode)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, data: Any, *, mode: int | None = 0o600) -> None:
    """Atomically serialize *data* as formatted JSON to *path*."""
    payload = json.dumps(data, indent=2, sort_keys=False) + "\n"
    atomic_write_text(path, payload, mode=mode)


@contextmanager
def file_lock(lock_path: Path, *, blocking: bool = True, reentrant: bool = True) -> Iterator[None]:
    """Acquire an exclusive fcntl.flock on *lock_path* (optionally in-process reentrant)."""
    resolved = lock_path.resolve()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if reentrant:
        with _REENTRANT_LOCK_GUARD:
            existing = _REENTRANT_LOCKS.get(resolved)
            if existing is not None:
                count, handle = existing
                _REENTRANT_LOCKS[resolved] = (count + 1, handle)
                already_held = True
            else:
                already_held = False
        if already_held:
            try:
                yield
            finally:
                with _REENTRANT_LOCK_GUARD:
                    count, handle = _REENTRANT_LOCKS[resolved]
                    _REENTRANT_LOCKS[resolved] = (count - 1, handle)
            return

    handle = lock_path.open("a+", encoding="utf-8")
    try:
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(handle.fileno(), flags)
        if reentrant:
            with _REENTRANT_LOCK_GUARD:
                _REENTRANT_LOCKS[resolved] = (1, handle)
        try:
            yield
        finally:
            if reentrant:
                with _REENTRANT_LOCK_GUARD:
                    _REENTRANT_LOCKS.pop(resolved, None)
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        handle.close()


@contextmanager
def stack_lock(paths: FoundryPaths | None = None) -> Iterator[None]:
    """Serialize Podman stack start/stop/restart/upgrade/restore operations."""
    p = paths or get_paths()
    p.ensure_dirs()
    with file_lock(p.stack_lock_file, blocking=True, reentrant=True):
        yield


@contextmanager
def watchdog_state_lock(paths: FoundryPaths | None = None) -> Iterator[None]:
    """Serialize read-modify-write updates to watchdog.json."""
    p = paths or get_paths()
    p.ensure_dirs()
    with file_lock(p.watchdog_state_lock_file, blocking=True, reentrant=True):
        yield
