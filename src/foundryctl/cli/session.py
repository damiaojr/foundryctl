"""One-command Dungeon Master session workflows (start and end)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from typing import Any

import typer
from rich.panel import Panel

from foundryctl.backups import _sanitize_label, create_backup
from foundryctl.cli.common import (
    check_active_users_guard,
    console,
    copy_to_clipboard,
    emit_json,
    handle_errors,
    is_json,
    maybe_spinner,
    render_status_human,
)
from foundryctl.config import load_config
from foundryctl.errors import FoundryError
from foundryctl.foundry_data import set_default_world
from foundryctl.paths import get_paths, stack_lock
from foundryctl.podman import start_stack, stop_stack, wait_for_stack_ready
from foundryctl.status import refresh_status, run_doctor
from foundryctl.watchdog import set_desired_state, start_watchdog, stop_watchdog

session_app = typer.Typer(help="One-command D&D session start and end workflows.", no_args_is_help=True)

SAFE_SAGA_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")


def _validate_saga_id(campaign_id: str) -> str:
    """Validate --saga campaign ID against a safe slug/ID pattern (no leading '-', whitespace, or control chars)."""
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in campaign_id):
        raise FoundryError(
            f"Invalid --saga campaign ID {campaign_id!r}: whitespace and control characters are not allowed.",
            code="invalid_argument",
        )
    cleaned = campaign_id.strip()
    if not cleaned or cleaned.startswith("-") or ".." in cleaned or not SAFE_SAGA_ID_RE.match(cleaned):
        raise FoundryError(
            f"Invalid --saga campaign ID {campaign_id!r}: must start with an alphanumeric character and contain only [A-Za-z0-9._-].",
            code="invalid_argument",
        )
    return cleaned


def _launch_saga_open(campaign_id: str) -> tuple[bool, int | None, str | None]:
    """Best-effort detached launch of `saga open <campaign_id>`."""
    saga_bin = shutil.which("saga")
    if not saga_bin:
        return False, None, "Saga CLI (`saga`) not found in PATH; skipping Saga launch."
    try:
        proc = subprocess.Popen(
            [saga_bin, "open", campaign_id],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True, getattr(proc, "pid", None), None
    except OSError as exc:
        return False, None, f"Failed to launch Saga (`saga open {campaign_id}`): {exc}"


def _resolve_saga_session_label(campaign_id: str) -> tuple[str, str | None]:
    """Query `saga show <id> --json` to derive a sanitized post-session backup label."""
    saga_bin = shutil.which("saga")
    if not saga_bin:
        return "post-session", "Saga CLI (`saga`) not found in PATH; using default 'post-session' label."
    try:
        proc = subprocess.run(
            [saga_bin, "show", campaign_id, "--json"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "post-session", f"Could not query Saga (`saga show {campaign_id} --json`): {exc}"
    if proc.returncode != 0 or not proc.stdout.strip():
        return "post-session", f"Saga returned non-zero exit ({proc.returncode}); using default 'post-session' label."
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return "post-session", "Could not parse Saga JSON output; using default 'post-session' label."

    slug_source: str | None = None
    if isinstance(data, dict):
        # Prefer active/latest session title or number, falling back to campaign title/name/id
        for session_key in ("activeSession", "currentSession", "session"):
            sess = data.get(session_key)
            if isinstance(sess, dict):
                cand = sess.get("title") or sess.get("name") or (
                    f"session-{sess['number']}" if sess.get("number") is not None else None
                )
                if cand:
                    slug_source = str(cand)
                    break
        if not slug_source and isinstance(data.get("sessions"), list) and data["sessions"]:
            last = data["sessions"][-1]
            if isinstance(last, dict):
                cand = last.get("title") or last.get("name") or (
                    f"session-{last['number']}" if last.get("number") is not None else None
                )
                if cand:
                    slug_source = str(cand)
        if not slug_source:
            for key in ("title", "name", "id"):
                if data.get(key):
                    slug_source = str(data[key])
                    break

    clean_slug = _sanitize_label(slug_source)
    if clean_slug:
        enriched = _sanitize_label(f"post-session-{clean_slug}")
        if enriched:
            return enriched, None
    return "post-session", None


@session_app.command("start")
def session_start_cmd(
    ctx: typer.Context,
    world: str | None = typer.Option(None, "--world", "-w", help="Set this world as default before starting."),
    label: str | None = typer.Option(None, "--label", "-l", help="Custom label for the pre-session backup."),
    skip_backup: bool = typer.Option(False, "--skip-backup", help="Skip the pre-session backup."),
    saga: str | None = typer.Option(None, "--saga", help="Optional Saga campaign ID/file to open alongside FoundryVTT."),
    no_watchdog: bool = typer.Option(False, "--no-watchdog", help="Do not start the background watchdog."),
    copy: bool = typer.Option(True, "--copy/--no-copy", help="Copy public invite URL to clipboard (best-effort)."),
    allow_unprotected: bool = typer.Option(
        False,
        "--allow-unprotected",
        help="Allow exposing FoundryVTT via public tunnel without FOUNDRY_ADMIN_KEY or Config/admin.txt.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Run doctor preflight, pre-session backup, start stack + watchdog, copy invite URL, and optionally open Saga."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        warnings: list[str] = []
        validated_saga = _validate_saga_id(saga) if saga is not None else None

        # 1. Doctor preflight (fail on hard errors)
        report = run_doctor(cfg, paths)
        if not report.ok:
            failed = [f"{c.name}: {c.message}" for c in report.checks if c.status == "error"]
            raise FoundryError(
                f"Preflight doctor checks failed: {'; '.join(failed)}",
                code="preflight_failed",
                exit_code=1,
            )

        # 2. Optional default world switch
        world_res: dict[str, Any] | None = None
        if world:
            world_res = set_default_world(world, paths)

        # 3. Pre-session backup
        backup_id: str | None = None
        if not skip_backup:
            bk_label = label or "pre-session"
            with maybe_spinner(f"Creating pre-session backup ({bk_label})...", j):
                meta, _ = create_backup(cfg, paths, label=bk_label, prune=True)
                backup_id = meta.id
                warnings.extend(meta.warnings)

        # 4. Start stack + wait for readiness (mark desired_state=running only after start_stack succeeds)
        with maybe_spinner("Starting FoundryVTT session stack...", j):
            with stack_lock(paths):
                start_stack(cfg, paths, wait=False, allow_unprotected=allow_unprotected)
                set_desired_state("running", paths)
            wait_for_stack_ready(cfg, paths)

        payload = refresh_status(cfg, paths, probe_health=True)
        if (
            payload.overall in {"error", "stopped"}
            or payload.server.state in {"error", "stopped", "exited"}
            or not payload.server.healthy
        ):
            with stack_lock(paths):
                set_desired_state("stopped", paths)
            detail = (
                payload.server.error
                or payload.tunnel.error
                or f"overall={payload.overall}, server={payload.server.state}, healthy={payload.server.healthy}"
            )
            raise FoundryError(
                f"FoundryVTT did not become healthy during session start: {detail}",
                code="session_start_failed",
                exit_code=1,
            )

        watchdog_started = False
        if not no_watchdog:
            try:
                wd_status = start_watchdog(cfg, paths)
                watchdog_started = bool(wd_status.running)
            except Exception as exc:
                warnings.append(f"Watchdog could not be started: {exc}")
            payload = refresh_status(cfg, paths, probe_health=False)

        # 5. Best-effort copy invite URL
        invite_url = payload.tunnel.public_url or payload.server.local_url
        copied = False
        if copy and invite_url:
            copied, clip_warn = copy_to_clipboard(invite_url, best_effort=True)
            if clip_warn:
                warnings.append(clip_warn)

        # 6. Optional Saga launch
        saga_launched = False
        saga_pid: int | None = None
        if validated_saga:
            saga_launched, saga_pid, saga_warn = _launch_saga_open(validated_saga)
            if saga_warn:
                warnings.append(saga_warn)

        result: dict[str, Any] = {
            "ok": True,
            "world": world_res["world"] if world_res else payload.server.active_world,
            "backup_id": backup_id,
            "invite_url": invite_url,
            "public_url": payload.tunnel.public_url,
            "local_url": payload.server.local_url,
            "copied": copied,
            "watchdog_started": watchdog_started,
            "saga_launched": saga_launched,
            "saga_pid": saga_pid,
            "warnings": warnings,
            "status": payload.model_dump(),
        }
        if j:
            emit_json(result)
        else:
            render_status_human(payload)
            lines = [f"Invite URL: [bold green]{invite_url}[/bold green]" + (" (copied)" if copied else "")]
            if backup_id:
                lines.append(f"Pre-session backup: {backup_id}")
            if watchdog_started:
                lines.append("Watchdog: active")
            if saga_launched:
                lines.append(f"Saga: opened {saga} (pid={saga_pid})")
            console.print(Panel.fit("\n".join(lines), title="Session Ready", border_style="green"))
            for warning in warnings:
                console.print(f"[yellow]Warning:[/yellow] {warning}")


@session_app.command("end")
def session_end_cmd(
    ctx: typer.Context,
    label: str | None = typer.Option(None, "--label", "-l", help="Custom label for the post-session backup."),
    skip_backup: bool = typer.Option(False, "--skip-backup", help="Skip the post-session backup."),
    saga: str | None = typer.Option(None, "--saga", help="Optional Saga campaign ID/file to enrich backup label."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Proceed even if active players are still connected."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Guard active players, stop watchdog and stack cleanly, and take a cold post-session backup."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        warnings: list[str] = []
        validated_saga = _validate_saga_id(saga) if saga is not None else None

        # 1. Active players guard
        check_active_users_guard(cfg, yes=yes, json_mode=j, action="end the session")

        # 2. Stop watchdog + stop stack cleanly
        watchdog_stopped = False
        with maybe_spinner("Stopping watchdog and FoundryVTT stack...", j):
            try:
                wd_res = stop_watchdog(cfg, paths)
                watchdog_stopped = bool(wd_res.get("stopped", True))
            except Exception as exc:
                warnings.append(f"Watchdog stop warning: {exc}")
            with stack_lock(paths):
                set_desired_state("stopped", paths)
                stop_stack(cfg, paths)

        # 3. Cold post-session backup
        backup_id: str | None = None
        resolved_label: str | None = None
        if not skip_backup:
            if label:
                resolved_label = label
            elif validated_saga:
                resolved_label, saga_warn = _resolve_saga_session_label(validated_saga)
                if saga_warn:
                    warnings.append(saga_warn)
            else:
                resolved_label = "post-session"

            with maybe_spinner(f"Creating post-session backup ({resolved_label})...", j):
                meta, _ = create_backup(cfg, paths, label=resolved_label, prune=True, quiesce=False)
                backup_id = meta.id
                resolved_label = meta.label
                warnings.extend(meta.warnings)

        payload = refresh_status(cfg, paths, probe_health=False)
        result: dict[str, Any] = {
            "ok": True,
            "stopped": True,
            "watchdog_stopped": watchdog_stopped,
            "backup_id": backup_id,
            "backup_label": resolved_label,
            "warnings": warnings,
            "status": payload.model_dump(),
        }
        if j:
            emit_json(result)
        else:
            lines = ["FoundryVTT session ended cleanly."]
            if backup_id:
                lines.append(f"Post-session backup: {backup_id}")
            console.print(Panel.fit("\n".join(lines), title="Session Ended", border_style="green"))
            for warning in warnings:
                console.print(f"[yellow]Warning:[/yellow] {warning}")
