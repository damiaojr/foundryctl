"""One-command Dungeon Master session workflows (start and end)."""

from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import os
import re
import shutil
import ssl
import subprocess
from typing import Any
from urllib.parse import urlparse

import typer
from rich.panel import Panel
from rich.table import Table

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
from foundryctl.errors import FoundryError, SecretError
from foundryctl.foundry_data import set_default_world
from foundryctl.models import SAFE_HOSTNAME_RE
from foundryctl.paths import get_paths, stack_lock
from foundryctl.podman import (
    get_server_status,
    get_tunnel_status,
    start_stack,
    stop_stack,
    wait_for_stack_ready,
)
from foundryctl.rclone_sync import sync_backups_offsite
from foundryctl.restic_backend import restic_backup, restic_prune
from foundryctl.secrets import load_secrets, redact
from foundryctl.status import (
    DISK_ERROR_FREE_BYTES,
    DISK_WARN_FREE_BYTES,
    refresh_status,
    run_doctor,
)
from foundryctl.watchdog import read_power_status, set_desired_state, start_watchdog, stop_watchdog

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
                if cfg.backup.backend == "restic":
                    secrets = load_secrets(paths)
                    meta = restic_backup(cfg, paths, secrets, label=bk_label)
                    restic_prune(cfg, paths, secrets)
                else:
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
    no_sync: bool = typer.Option(
        False,
        "--no-sync",
        help="Skip automatic offsite rclone sync even if backup.rclone_auto_sync is enabled.",
    ),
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
        sync_result: dict[str, Any] | None = None
        if not skip_backup:
            if label:
                resolved_label = label
            elif validated_saga:
                resolved_label, saga_warn = _resolve_saga_session_label(validated_saga)
                if saga_warn:
                    warnings.append(saga_warn)
            else:
                resolved_label = "post-session"

            secrets: dict[str, str] | None = None
            with maybe_spinner(f"Creating post-session backup ({resolved_label})...", j):
                if cfg.backup.backend == "restic":
                    secrets = load_secrets(paths)
                    meta = restic_backup(cfg, paths, secrets, label=resolved_label, quiesce=False)
                    restic_prune(cfg, paths, secrets)
                else:
                    meta, _ = create_backup(cfg, paths, label=resolved_label, prune=True, quiesce=False)
                backup_id = meta.id
                resolved_label = meta.label
                warnings.extend(meta.warnings)

            if cfg.backup.rclone_auto_sync and cfg.backup.rclone_remote and not no_sync:
                sync_secrets: dict[str, str] = secrets if secrets is not None else {}
                with maybe_spinner(f"Syncing backups offsite ({cfg.backup.rclone_remote})...", j):
                    try:
                        if secrets is None:
                            try:
                                sync_secrets = load_secrets(paths)
                            except SecretError:
                                sync_secrets = {}
                        sync_result = sync_backups_offsite(cfg, paths, sync_secrets)
                    except Exception as exc:
                        safe_err = redact(str(exc), sync_secrets)
                        sync_result = {
                            "ok": False,
                            "direction": "push",
                            "remote": cfg.backup.rclone_remote,
                            "error": safe_err,
                        }
                        warnings.append(f"Offsite rclone sync failed (local backup succeeded): {safe_err}")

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
        if sync_result is not None:
            result["sync"] = sync_result
        if j:
            emit_json(result)
        else:
            lines = ["FoundryVTT session ended cleanly."]
            if backup_id:
                lines.append(f"Post-session backup: {backup_id}")
            if sync_result is not None and sync_result.get("ok"):
                lines.append(f"Offsite sync: {sync_result['remote']}")
            console.print(Panel.fit("\n".join(lines), title="Session Ended", border_style="green"))
            for warning in warnings:
                console.print(f"[yellow]Warning:[/yellow] {warning}")


def _validate_public_https_url(url: str) -> tuple[str, int, str] | None:
    """Validate that a public probe URL is strictly https:// with a safe public FQDN (no IPs or local domains)."""
    if not url or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in url):
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https":
        return None
    if parsed.username or parsed.password:
        return None
    hostname = parsed.hostname
    if not hostname or hostname.startswith("-"):
        return None
    lower_host = hostname.rstrip(".").lower()
    if lower_host == "localhost" or lower_host.endswith((".local", ".localhost", ".internal")):
        return None
    try:
        ipaddress.ip_address(lower_host)
        return None
    except ValueError:
        pass
    if not SAFE_HOSTNAME_RE.match(lower_host):
        return None
    try:
        port = parsed.port or 443
    except ValueError:
        return None
    if not (1 <= port <= 65535):
        return None
    host_header = lower_host if port == 443 else f"{lower_host}:{port}"
    return lower_host, port, host_header


def _is_socketio_400_body(body_bytes: bytes) -> bool:
    """Return True if an HTTP 400 body is a genuine Engine.IO / Socket.IO JSON handshake error payload."""
    if not body_bytes:
        return False
    try:
        payload = json.loads(body_bytes.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(payload, dict):
        return False
    code = payload.get("code")
    message = payload.get("message")
    return isinstance(code, int) and not isinstance(code, bool) and isinstance(message, str) and bool(message.strip())


def probe_public_url(url: str, *, timeout: float = 8.0) -> dict[str, Any]:
    """Probe an external https:// FoundryVTT URL via GET /api/status and a WebSocket upgrade handshake."""
    validated = _validate_public_https_url(url)
    if validated is None:
        return {
            "ok": False,
            "http_status": None,
            "ws_status": None,
            "ws_reachable": False,
            "error": f"Invalid public URL {url!r}: only https:// URLs with a valid hostname are allowed.",
        }
    hostname, port, host_header = validated
    ssl_ctx = ssl.create_default_context()

    http_status: int | None = None
    conn: http.client.HTTPSConnection | None = None
    try:
        conn = http.client.HTTPSConnection(hostname, port=port, timeout=timeout, context=ssl_ctx)
        conn.request(
            "GET",
            "/api/status",
            headers={
                "Host": host_header,
                "Accept": "application/json",
                "User-Agent": "foundryctl-session-check/1",
            },
        )
        resp = conn.getresponse()
        http_status = int(resp.status)
        resp.read(65536)
    except (ssl.SSLError, http.client.HTTPException, OSError, TimeoutError) as exc:
        return {
            "ok": False,
            "http_status": http_status,
            "ws_status": None,
            "ws_reachable": False,
            "error": f"HTTPS /api/status probe failed: {exc}",
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    if http_status != 200:
        return {
            "ok": False,
            "http_status": http_status,
            "ws_status": None,
            "ws_reachable": False,
            "error": f"External /api/status returned HTTP {http_status} (expected 200).",
        }

    ws_status: int | None = None
    ws_body = b""
    ws_conn: http.client.HTTPSConnection | None = None
    try:
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        ws_conn = http.client.HTTPSConnection(hostname, port=port, timeout=timeout, context=ssl_ctx)
        ws_conn.request(
            "GET",
            "/socket.io/?EIO=4&transport=websocket",
            headers={
                "Host": host_header,
                "Connection": "Upgrade",
                "Upgrade": "websocket",
                "Sec-WebSocket-Version": "13",
                "Sec-WebSocket-Key": ws_key,
                "Origin": f"https://{host_header}",
                "User-Agent": "foundryctl-session-check/1",
            },
        )
        ws_resp = ws_conn.getresponse()
        ws_status = int(ws_resp.status)
        if ws_status != 101:
            ws_body = ws_resp.read(4096)
    except (ssl.SSLError, http.client.HTTPException, OSError, TimeoutError) as exc:
        return {
            "ok": False,
            "http_status": http_status,
            "ws_status": ws_status,
            "ws_reachable": False,
            "error": f"WebSocket upgrade probe failed: {exc}",
        }
    finally:
        if ws_conn is not None:
            try:
                ws_conn.close()
            except Exception:
                pass

    ws_reachable = ws_status == 101 or (ws_status == 400 and _is_socketio_400_body(ws_body))
    if not ws_reachable:
        return {
            "ok": False,
            "http_status": http_status,
            "ws_status": ws_status,
            "ws_reachable": False,
            "error": f"External WebSocket upgrade probe returned HTTP {ws_status} (expected 101 or Socket.IO 400).",
        }

    return {
        "ok": True,
        "http_status": http_status,
        "ws_status": ws_status,
        "ws_reachable": True,
        "error": None,
    }


@session_app.command("check")
def session_check_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Run an external pre-game smoke test verifying health, active world, tunnel HTTPS/WS, power, and resources."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        secrets = load_secrets(paths)

        with maybe_spinner("Running pre-game session smoke checks...", j):
            srv = get_server_status(cfg, probe_health=True)
            tun = get_tunnel_status(cfg, secrets=secrets)

            checks: list[dict[str, Any]] = []

            # 1. Local server health
            if srv.state == "running" and srv.healthy:
                details = f"Healthy at {srv.local_url}/api/status"
                if srv.foundry_version:
                    details += f" (v{srv.foundry_version})"
                if srv.active_users is not None:
                    details += f", users={srv.active_users}"
                checks.append(
                    {"name": "server_health", "status": "ok", "message": details, "remediation": None}
                )
            else:
                err_detail = f" ({srv.error})" if srv.error else ""
                checks.append(
                    {
                        "name": "server_health",
                        "status": "error",
                        "message": f"Server is {srv.state} (healthy={srv.healthy}){err_detail}.",
                        "remediation": "Run `foundryctl start` or inspect `foundryctl logs`.",
                    }
                )

            # 2. Active world
            if not srv.healthy:
                checks.append(
                    {
                        "name": "active_world",
                        "status": "error",
                        "message": "Cannot verify active world while FoundryVTT server is unhealthy.",
                        "remediation": "Resolve server_health before checking the active world.",
                    }
                )
            elif srv.active_world:
                checks.append(
                    {
                        "name": "active_world",
                        "status": "ok",
                        "message": f"Active world loaded: {srv.active_world}.",
                        "remediation": None,
                    }
                )
            else:
                checks.append(
                    {
                        "name": "active_world",
                        "status": "warn",
                        "message": "No active world loaded — FoundryVTT is still on the Setup screen.",
                        "remediation": "Launch a world in FoundryVTT Setup or run `foundryctl worlds set-default <id>`.",
                    }
                )

            # 3. Public tunnel URL (HTTPS + WebSocket probe)
            public_url_ok = True
            if not tun.enabled:
                checks.append(
                    {
                        "name": "public_url",
                        "status": "ok",
                        "message": "Public tunnel disabled (`tunnel.mode = \"none\"`); local-only mode.",
                        "remediation": None,
                    }
                )
            elif not tun.public_url:
                public_url_ok = False
                checks.append(
                    {
                        "name": "public_url",
                        "status": "error",
                        "message": f"Tunnel is enabled ({tun.mode}) but no public URL is available (state={tun.state}).",
                        "remediation": "Inspect `foundryctl logs --service tunnel` or run `foundryctl tunnel restart`.",
                    }
                )
            else:
                ext_probe = probe_public_url(tun.public_url, timeout=8.0)
                if ext_probe["ok"]:
                    checks.append(
                        {
                            "name": "public_url",
                            "status": "ok",
                            "message": (
                                f"External HTTPS (/api/status HTTP {ext_probe['http_status']}) & "
                                f"WebSocket (HTTP {ext_probe['ws_status']}) OK at {tun.public_url}."
                            ),
                            "remediation": None,
                        }
                    )
                else:
                    public_url_ok = False
                    checks.append(
                        {
                            "name": "public_url",
                            "status": "error",
                            "message": f"External probe failed for {tun.public_url}: {ext_probe['error']}",
                            "remediation": "Run `foundryctl tunnel restart` and verify Cloudflare Tunnel connectivity.",
                        }
                    )

            # 4. Laptop power safety
            power = read_power_status()
            batt_pct = power.get("battery_percent")
            batt_st = power.get("battery_status")
            if power.get("discharging"):
                threshold = cfg.watchdog.low_battery_percent
                if threshold > 0 and batt_pct is not None and batt_pct <= threshold:
                    checks.append(
                        {
                            "name": "power",
                            "status": "error",
                            "message": (
                                f"Battery critically low ({batt_pct}%, discharging <= {threshold}% threshold)."
                            ),
                            "remediation": "Plug in AC power immediately before starting the session.",
                        }
                    )
                else:
                    pct_str = f"{batt_pct}%" if batt_pct is not None else "unknown%"
                    checks.append(
                        {
                            "name": "power",
                            "status": "warn",
                            "message": f"Laptop running on battery ({pct_str}, discharging).",
                            "remediation": "Plug in AC power for a multi-hour FoundryVTT session.",
                        }
                    )
            elif batt_pct is not None:
                st_label = f", {batt_st}" if batt_st else ""
                checks.append(
                    {
                        "name": "power",
                        "status": "ok",
                        "message": f"On AC power (battery {batt_pct}%{st_label}).",
                        "remediation": None,
                    }
                )
            else:
                checks.append(
                    {
                        "name": "power",
                        "status": "ok",
                        "message": "AC / desktop power (no battery detected).",
                        "remediation": None,
                    }
                )

            # 5. Resources (disk free space + container memory)
            res_status = "ok"
            res_parts: list[str] = []
            res_remediations: list[str] = []

            try:
                paths.ensure_dirs()
                usage = shutil.disk_usage(paths.backups_dir)
                free_bytes = int(usage.free)
                free_gib = free_bytes / (1024 * 1024 * 1024)
                if free_bytes < DISK_ERROR_FREE_BYTES:
                    res_status = "error"
                    res_parts.append(f"disk critically low ({free_bytes / (1024 * 1024):.0f} MiB free)")
                    res_remediations.append("Free disk space or prune old backups immediately.")
                elif free_bytes < DISK_WARN_FREE_BYTES:
                    res_status = "warn"
                    res_parts.append(f"disk low ({free_gib:.2f} GiB free)")
                    res_remediations.append("Free disk space or reduce `backup.retain`.")
                else:
                    res_parts.append(f"disk {free_gib:.2f} GiB free")
            except OSError as exc:
                res_status = "error"
                res_parts.append(f"disk check failed ({exc})")

            if srv.memory_mb is not None and srv.memory_limit_mb and srv.memory_limit_mb > 0:
                mem_ratio = srv.memory_mb / srv.memory_limit_mb
                mem_desc = f"memory {srv.memory_mb:.0f}/{srv.memory_limit_mb:.0f} MiB ({mem_ratio * 100:.0f}%)"
                if mem_ratio >= 0.85:
                    if res_status == "ok":
                        res_status = "warn"
                    res_parts.append(f"HIGH {mem_desc}")
                    res_remediations.append(
                        "Consider raising `server.memory_limit` or disabling heavy modules."
                    )
                else:
                    res_parts.append(mem_desc)
            if srv.cpu_percent is not None:
                res_parts.append(f"cpu {srv.cpu_percent:.1f}%")

            checks.append(
                {
                    "name": "resources",
                    "status": res_status,
                    "message": "; ".join(res_parts) + ".",
                    "remediation": " ".join(res_remediations) if res_remediations else None,
                }
            )

        ok = all(chk["status"] != "error" for chk in checks)
        ready_for_players = bool(
            ok
            and srv.healthy
            and srv.active_world
            and ((not tun.enabled) or (bool(tun.public_url) and public_url_ok))
        )
        invite_url = tun.public_url or srv.local_url
        result: dict[str, Any] = {
            "ok": ok,
            "ready_for_players": ready_for_players,
            "active_world": srv.active_world,
            "local_url": srv.local_url,
            "invite_url": invite_url,
            "checks": checks,
        }
        if j:
            emit_json(result)
        else:
            table = Table(title="FoundryVTT Pre-Game Session Check")
            table.add_column("Check", style="bold")
            table.add_column("Status")
            table.add_column("Message")
            table.add_column("Remediation")
            styles = {"ok": "green", "warn": "yellow", "error": "red"}
            for chk in checks:
                st = styles.get(chk["status"], "white")
                table.add_row(
                    chk["name"],
                    f"[{st}]{chk['status'].upper()}[/{st}]",
                    chk["message"],
                    chk["remediation"] or "",
                )
            console.print(table)
            if ready_for_players:
                console.print(
                    Panel.fit(
                        f"Ready for players! Invite URL: [bold green]{invite_url}[/bold green]\n"
                        f"Active world: {srv.active_world}",
                        title="Session Check: READY",
                        border_style="green",
                    )
                )
            else:
                border = "red" if not ok else "yellow"
                summary_msg = (
                    "Resolve errors above before inviting players."
                    if not ok
                    else "Server is reachable, but check warnings (e.g. launch a world from Setup)."
                )
                console.print(Panel.fit(summary_msg, title="Session Check: NOT READY", border_style=border))
        if not ok:
            raise typer.Exit(code=1)
