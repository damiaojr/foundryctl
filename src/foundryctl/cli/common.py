"""Shared CLI utilities: JSON/error handling, formatting, confirmations, spinners, and notifications."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from typing import Any, Iterator

import typer
from rich.console import Console
from rich.table import Table

from foundryctl.errors import FoundryError
from foundryctl.models import AppConfig, DoctorReport, StatusPayload
from foundryctl.podman import get_server_status
from foundryctl.secrets import redact
from foundryctl.watchdog import sanitize_notification_text

console = Console()
err_console = Console(stderr=True)


def is_json(ctx: typer.Context, local_json: bool) -> bool:
    """Return True if either local or root --json flag is enabled."""
    root_obj = ctx.find_root().obj
    global_json = bool(root_obj.get("json", False)) if isinstance(root_obj, dict) else False
    return bool(local_json or global_json)


def emit_json(payload: Any) -> None:
    """Print deterministic formatted JSON to stdout."""
    typer.echo(json.dumps(payload, indent=2))


def format_bytes(num_bytes: int | float) -> str:
    """Format a byte count using binary IEC units (B, KiB, MiB, GiB)."""
    val = float(num_bytes)
    if val < 0:
        sign = "-"
        val = abs(val)
    else:
        sign = ""
    if val < 1024:
        return f"{sign}{int(val)} B"
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        val /= 1024.0
        if val < 1024.0 or unit == "TiB":
            return f"{sign}{val:.1f} {unit}"
    return f"{sign}{val:.1f} TiB"


def is_interactive_tty() -> bool:
    """Return True when both stdin and stdout are attached to interactive terminals."""
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except Exception:
        return False


def confirm_destructive(
    prompt: str,
    *,
    yes: bool = False,
    json_mode: bool = False,
    error_code: str = "confirmation_required",
) -> None:
    """Require explicit confirmation for destructive actions (TTY prompt or --yes)."""
    if yes:
        return
    if not json_mode and is_interactive_tty():
        confirmed = typer.confirm(prompt, default=False)
        if not confirmed:
            raise FoundryError("Operation cancelled by user.", code="cancelled", exit_code=1)
        return
    raise FoundryError(
        f"Confirmation required: {prompt} Pass --yes to proceed non-interactively.",
        code=error_code,
        exit_code=1,
    )


@contextmanager
def maybe_spinner(message: str, json_mode: bool) -> Iterator[None]:
    """Display a Rich status spinner only when outputting to an interactive non-JSON terminal."""
    show_spinner = False
    if not json_mode:
        try:
            show_spinner = bool(sys.stdout.isatty())
        except Exception:
            show_spinner = False
    if show_spinner:
        with console.status(message):
            yield
    else:
        yield


@contextmanager
def handle_errors(json_mode: bool) -> Iterator[None]:
    """Catch FoundryError and unexpected exceptions and format structured JSON or Rich stderr output."""
    try:
        yield
    except FoundryError as exc:
        safe_msg = redact(str(exc))
        if json_mode:
            emit_json({"ok": False, "code": exc.code, "error": safe_msg})
        else:
            err_console.print(f"[bold red]Error ({exc.code}):[/bold red] {safe_msg}")
        raise typer.Exit(code=exc.exit_code)
    except typer.Exit:
        raise
    except Exception as exc:
        safe_msg = redact(str(exc))
        if json_mode:
            emit_json({"ok": False, "code": "internal_error", "error": safe_msg})
        else:
            err_console.print(f"[bold red]Unexpected error:[/bold red] {safe_msg}")
        raise typer.Exit(code=1)


def copy_to_clipboard(text: str, *, best_effort: bool = False) -> tuple[bool, str | None]:
    """Copy *text* to the system clipboard via wl-copy (when WAYLAND_DISPLAY set) or xclip (when DISPLAY set)."""
    cmd: list[str] | None = None
    tool_name = ""

    if os.environ.get("WAYLAND_DISPLAY"):
        wl_copy = shutil.which("wl-copy")
        if wl_copy:
            cmd = [wl_copy]
            tool_name = "wl-copy"

    if cmd is None and os.environ.get("DISPLAY"):
        xclip = shutil.which("xclip")
        if xclip:
            cmd = [xclip, "-selection", "clipboard"]
            tool_name = "xclip"

    if cmd is None:
        if not os.environ.get("WAYLAND_DISPLAY") and not os.environ.get("DISPLAY"):
            msg = "No graphical clipboard session detected (neither WAYLAND_DISPLAY nor DISPLAY is set)."
        else:
            msg = "Neither `wl-copy` nor `xclip` found in PATH for the active display session."
        if best_effort:
            return False, msg
        raise FoundryError(msg, code="clipboard_error")

    try:
        proc = subprocess.run(
            cmd,
            input=text.encode("utf-8"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        msg = f"Failed copying to clipboard with `{tool_name}`: {exc}"
        if best_effort:
            return False, msg
        raise FoundryError(msg, code="clipboard_error") from exc

    if proc.returncode != 0:
        msg = f"Failed copying URL with `{tool_name}`."
        if best_effort:
            return False, msg
        raise FoundryError(msg, code="clipboard_error")
    return True, None


def send_desktop_notification(
    headline: str,
    description: str,
    *,
    urgency: str = "normal",
) -> bool:
    """Send a sanitized desktop notification via omarchy-notification-send or notify-send."""
    safe_headline = sanitize_notification_text(headline)
    safe_description = sanitize_notification_text(description)

    omarchy_notifier = shutil.which("omarchy-notification-send")
    if omarchy_notifier:
        cmd = [
            omarchy_notifier,
            "--app-name",
            "foundryctl",
            "-u",
            urgency,
            safe_headline,
            safe_description,
        ]
    else:
        notify_send = shutil.which("notify-send")
        if not notify_send:
            return False
        cmd = [
            notify_send,
            "--app-name",
            "foundryctl",
            "-u",
            urgency,
            safe_headline,
            safe_description,
        ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def check_active_users_guard(
    cfg: AppConfig,
    *,
    yes: bool = False,
    json_mode: bool = False,
    action: str = "stop",
) -> int | None:
    """Best-effort probe for connected FoundryVTT players before disruptive server actions."""
    srv = get_server_status(cfg, probe_health=True)
    if srv.state not in {"running", "starting"}:
        return None
    active_users = srv.active_users
    if active_users is not None and active_users > 0 and not yes:
        prompt = f"{active_users} active player(s) are connected to FoundryVTT. Proceed to {action}?"
        if not json_mode and is_interactive_tty():
            if not typer.confirm(prompt, default=False):
                raise FoundryError("Operation cancelled by user.", code="cancelled", exit_code=1)
        else:
            raise FoundryError(
                f"{active_users} active player(s) connected. Pass --yes to {action} anyway.",
                code="active_users_connected",
                exit_code=1,
            )
    return active_users


def render_status_human(payload: StatusPayload) -> None:
    """Render canonical StatusPayload as a Rich table."""
    color_map = {
        "running": "green",
        "starting": "yellow",
        "stopped": "dim",
        "degraded": "orange3",
        "error": "red",
    }
    ov_color = color_map.get(payload.overall, "white")
    table = Table(title=f"FoundryVTT Status [{ov_color}]{payload.overall.upper()}[/{ov_color}]", show_header=True)
    table.add_column("Component", style="bold cyan")
    table.add_column("State")
    table.add_column("Details")

    srv_details = f"{payload.server.local_url} | healthy={payload.server.healthy}"
    if payload.server.active_world:
        srv_details += f" | world={payload.server.active_world}"
    if payload.server.active_users is not None:
        srv_details += f" | users={payload.server.active_users}"
    if payload.server.foundry_version:
        srv_details += f" | v{payload.server.foundry_version}"
    if payload.server.memory_mb is not None:
        if payload.server.memory_limit_mb and payload.server.memory_limit_mb > 0:
            mem_ratio = payload.server.memory_mb / payload.server.memory_limit_mb
            mem_label = f"{payload.server.memory_mb:.0f}/{payload.server.memory_limit_mb:.0f} MiB ({mem_ratio * 100:.0f}%)"
            if mem_ratio >= 0.85:
                srv_details += f" | [bold yellow]mem={mem_label} HIGH[/bold yellow]"
            else:
                srv_details += f" | mem={mem_label}"
        else:
            srv_details += f" | mem={payload.server.memory_mb:.0f} MiB"
    if payload.server.cpu_percent is not None:
        srv_details += f" | cpu={payload.server.cpu_percent:.1f}%"
    if payload.server.error:
        srv_details += f" | error={payload.server.error}"
    table.add_row("Server", payload.server.state, srv_details)

    tun_details = f"mode={payload.tunnel.mode}"
    if payload.tunnel.public_url:
        tun_details += f" | {payload.tunnel.public_url}"
    if payload.tunnel.error:
        tun_details += f" | error={payload.tunnel.error}"
    table.add_row("Tunnel", payload.tunnel.state if payload.tunnel.enabled else "disabled", tun_details)

    wd_state = "running" if payload.watchdog.running else "stopped"
    wd_details = f"managed_by={payload.watchdog.managed_by} | restarts={payload.watchdog.restart_count}"
    if payload.watchdog.pid:
        wd_details += f" | pid={payload.watchdog.pid}"
    if payload.watchdog.active_incident:
        wd_details += f" | incident={payload.watchdog.active_incident}"
    table.add_row("Watchdog", wd_state, wd_details)

    ag_state = "active" if payload.agent.active else "inactive"
    ag_details = f"escalation={payload.agent.escalation_enabled}"
    if payload.agent.last_diagnosis_status:
        ag_details += f" | diag={payload.agent.last_diagnosis_status}"
    if payload.agent.last_diagnosis_at:
        ag_details += f" | last_diag={payload.agent.last_diagnosis_at}"
    table.add_row("Agent", ag_state, ag_details)

    bk_details = f"count={payload.backups.count}"
    if payload.backups.last_backup_id:
        bk_details += f" | latest={payload.backups.last_backup_id}"
    table.add_row("Backups", "ready" if payload.backups.count else "none", bk_details)
    table.add_row("Credentials", "configured" if payload.credentials_configured else "missing", "")
    console.print(table)


def render_doctor_human(report: DoctorReport) -> None:
    """Render DoctorReport as a Rich table."""
    table = Table(title="foundryctl doctor")
    table.add_column("Check", style="bold")
    table.add_column("Status")
    table.add_column("Message")
    table.add_column("Remediation")
    styles = {"ok": "green", "warn": "yellow", "error": "red"}
    for chk in report.checks:
        st = styles.get(chk.status, "white")
        table.add_row(chk.name, f"[{st}]{chk.status.upper()}[/{st}]", chk.message, chk.remediation or "")
    console.print(table)
