"""Typer CLI for foundryctl with universal --json output and Rich human formatting."""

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
from rich.panel import Panel
from rich.table import Table

from foundryctl import __version__
from foundryctl.agent import diagnose as agent_diagnose
from foundryctl.agent import get_agent_status, open_agent, start_agent, stop_agent
from foundryctl.backups import create_backup, list_backups, restore_backup
from foundryctl.config import (
    get_config_value,
    load_config,
    save_config,
    set_config_value,
    validate_config,
)
from foundryctl.errors import DataError, FoundryError, SecretError
from foundryctl.foundry_data import (
    create_world,
    install_package,
    list_modules,
    list_systems,
    list_worlds,
    remove_package,
    set_default_world,
    set_module_enabled,
    update_packages,
)
from foundryctl.models import StatusPayload
from foundryctl.paths import get_paths, stack_lock
from foundryctl.podman import (
    get_container_logs,
    get_podman_version,
    get_server_status,
    probe_http_health,
    pull_images,
    restart_stack,
    start_stack,
    stop_stack,
)
from foundryctl.secrets import (
    ALLOWED_SECRET_KEYS,
    get_secrets_status,
    load_secrets,
    redact,
    set_secret,
    unset_secret,
    validate_secret_key,
)
from foundryctl.skill import get_skill_install_path, install_skill, read_bundled_skill
from foundryctl.status import read_cached_status, refresh_status, run_doctor
from foundryctl.watchdog import (
    get_watchdog_status,
    run_watchdog_loop,
    set_desired_state,
    start_watchdog,
    stop_watchdog,
)

app = typer.Typer(
    name="foundryctl",
    help="Rootless Podman + Cloudflare Tunnel controller, watchdog, and Gemini operator for FoundryVTT.",
    no_args_is_help=True,
    pretty_exceptions_enable=False,
)
config_app = typer.Typer(help="Inspect, update, and validate config.toml.", no_args_is_help=True)
secrets_app = typer.Typer(help="Manage 0600 secrets.env without exposing secret values.", no_args_is_help=True)
backup_app = typer.Typer(help="Create, list, and restore FoundryVTT data snapshots.", no_args_is_help=True)
worlds_app = typer.Typer(help="List, create, and set the default FoundryVTT world.", no_args_is_help=True)
modules_app = typer.Typer(help="List, install, update, remove, and toggle FoundryVTT modules.", no_args_is_help=True)
systems_app = typer.Typer(help="List, install, update, and remove FoundryVTT game systems.", no_args_is_help=True)
watchdog_app = typer.Typer(help="Control the local FoundryVTT watchdog supervisor.", no_args_is_help=True)
agent_app = typer.Typer(help="Control the Antigravity (agy) Gemini FoundryVTT operator.", no_args_is_help=True)
skill_app = typer.Typer(help="Manage the bundled Antigravity SKILL.md for foundryctl.", no_args_is_help=True)

app.add_typer(config_app, name="config")
app.add_typer(secrets_app, name="secrets")
app.add_typer(backup_app, name="backup")
app.add_typer(worlds_app, name="worlds")
app.add_typer(modules_app, name="modules")
app.add_typer(systems_app, name="systems")
app.add_typer(watchdog_app, name="watchdog")
app.add_typer(agent_app, name="agent")
app.add_typer(skill_app, name="skill")

console = Console()
err_console = Console(stderr=True)


def _is_json(ctx: typer.Context, local_json: bool) -> bool:
    root_obj = ctx.find_root().obj
    global_json = bool(root_obj.get("json", False)) if isinstance(root_obj, dict) else False
    return bool(local_json or global_json)


def _emit_json(payload: Any) -> None:
    typer.echo(json.dumps(payload, indent=2))


@contextmanager
def _handle_errors(json_mode: bool) -> Iterator[None]:
    try:
        yield
    except FoundryError as exc:
        safe_msg = redact(str(exc))
        if json_mode:
            _emit_json({"ok": False, "code": exc.code, "error": safe_msg})
        else:
            err_console.print(f"[bold red]Error ({exc.code}):[/bold red] {safe_msg}")
        raise typer.Exit(code=exc.exit_code)
    except typer.Exit:
        raise
    except Exception as exc:
        safe_msg = redact(str(exc))
        if json_mode:
            _emit_json({"ok": False, "code": "internal_error", "error": safe_msg})
        else:
            err_console.print(f"[bold red]Unexpected error:[/bold red] {safe_msg}")
        raise typer.Exit(code=1)


def _render_status_human(payload: StatusPayload) -> None:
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
    if payload.server.foundry_version:
        srv_details += f" | v{payload.server.foundry_version}"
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
    table.add_row("Watchdog", wd_state, wd_details)

    ag_state = "active" if payload.agent.active else "inactive"
    ag_details = f"escalation={payload.agent.escalation_enabled}"
    if payload.agent.last_diagnosis_at:
        ag_details += f" | last_diag={payload.agent.last_diagnosis_at}"
    table.add_row("Agent", ag_state, ag_details)

    bk_details = f"count={payload.backups.count}"
    if payload.backups.last_backup_id:
        bk_details += f" | latest={payload.backups.last_backup_id}"
    table.add_row("Backups", "ready" if payload.backups.count else "none", bk_details)
    table.add_row("Credentials", "configured" if payload.credentials_configured else "missing", "")
    console.print(table)


@app.callback()
def main_callback(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    ctx.obj = {"json": json_output}


# --- Core setup & lifecycle commands ---


@app.command()
def init(
    ctx: typer.Context,
    install_skill_flag: bool = typer.Option(False, "--install-skill", help="Also install the bundled Antigravity skill."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Initialize XDG directories and default config.toml."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        paths.ensure_dirs()
        cfg = load_config(paths)
        created_config = not paths.config_file.exists()
        if created_config:
            save_config(cfg, paths)
        skill_res = install_skill(paths) if install_skill_flag else None
        status = refresh_status(cfg, paths, probe_health=False)
        result = {
            "ok": True,
            "created_config": created_config,
            "paths": {
                "config": str(paths.config_file),
                "secrets": str(paths.secrets_file),
                "data": str(paths.data_dir),
                "cache": str(paths.cache_dir),
                "backups": str(paths.backups_dir),
                "state": str(paths.state_file),
            },
            "skill": skill_res,
            "credentials_configured": status.credentials_configured,
        }
        if j:
            _emit_json(result)
        else:
            console.print(Panel.fit(
                f"Initialized foundryctl.\n"
                f"Config:  {paths.config_file}\n"
                f"Data:    {paths.data_dir}\n"
                f"Cache:   {paths.cache_dir}\n"
                f"Backups: {paths.backups_dir}\n"
                f"State:   {paths.state_file}",
                title="foundryctl init",
                border_style="green",
            ))


@app.command()
def start(
    ctx: typer.Context,
    no_wait: bool = typer.Option(False, "--no-wait", help="Return immediately without waiting for health/tunnel URL."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Start the rootless Podman FoundryVTT server and Cloudflare Tunnel."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        with stack_lock(paths):
            set_desired_state("running", paths)
            start_stack(cfg, paths, wait=not no_wait)
        payload = refresh_status(cfg, paths, probe_health=True)
        if j:
            _emit_json(payload.model_dump())
        else:
            _render_status_human(payload)


@app.command()
def stop(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Stop and remove the FoundryVTT Podman pod."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        with stack_lock(paths):
            set_desired_state("stopped", paths)
            stop_stack(cfg, paths)
        payload = refresh_status(cfg, paths, probe_health=False)
        if j:
            _emit_json(payload.model_dump())
        else:
            _render_status_human(payload)


@app.command()
def restart(
    ctx: typer.Context,
    no_wait: bool = typer.Option(False, "--no-wait", help="Return immediately without waiting for health/tunnel URL."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Restart the FoundryVTT Podman pod and Cloudflare Tunnel."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        with stack_lock(paths):
            set_desired_state("running", paths)
            restart_stack(cfg, paths, wait=not no_wait)
        payload = refresh_status(cfg, paths, probe_health=True)
        if j:
            _emit_json(payload.model_dump())
        else:
            _render_status_human(payload)


@app.command()
def status(
    ctx: typer.Context,
    state_only: bool = typer.Option(False, "--state-only", help="Read cached state.json without probing Podman."),
    refresh: bool = typer.Option(True, "--refresh/--no-refresh", help="Probe live Podman/HTTP state and update state.json."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show FoundryVTT, tunnel, watchdog, agent, and backup status."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        if state_only or not refresh:
            payload = read_cached_status(cfg, paths)
        else:
            payload = refresh_status(cfg, paths, probe_health=True, write_state=True)
        if j:
            _emit_json(payload.model_dump())
        else:
            _render_status_human(payload)


@app.command()
def health(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Probe FoundryVTT's local /api/status HTTP endpoint."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        probe = probe_http_health(cfg.server.host, cfg.server.port)
        result = {
            "healthy": probe.healthy,
            "url": f"http://{cfg.server.host}:{cfg.server.port}/api/status",
            "http_status": probe.http_status,
            "active": probe.active,
            "version": probe.version,
            "world": probe.world,
            "system": probe.system,
            "users": probe.users,
            "error": probe.error,
        }
        if j:
            _emit_json(result)
        else:
            state_str = "[green]HEALTHY[/green]" if probe.healthy else "[red]UNHEALTHY[/red]"
            console.print(f"{state_str} {result['url']} (world={probe.world}, version={probe.version})")
        if not probe.healthy:
            raise typer.Exit(code=1)


@app.command()
def doctor(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Run non-destructive configuration, Podman, secrets, and environment checks."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        report = run_doctor(paths=paths)
        if j:
            _emit_json(report.model_dump())
        else:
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
        if not report.ok:
            raise typer.Exit(code=1)


@app.command()
def url(
    ctx: typer.Context,
    copy: bool = typer.Option(False, "--copy", help="Copy URL to clipboard via wl-copy."),
    local: bool = typer.Option(False, "--local", help="Return local loopback URL instead of public tunnel URL."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Print (or copy) the public Cloudflare Tunnel URL or local URL."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        payload = refresh_status(cfg, paths, probe_health=False)
        selected = payload.server.local_url if local else (payload.tunnel.public_url or payload.server.local_url)
        copied = False
        if copy:
            wl_copy = shutil.which("wl-copy")
            if not wl_copy:
                raise FoundryError("`wl-copy` not found in PATH; install `wl-clipboard`.", code="clipboard_error")
            proc = subprocess.run(
                [wl_copy],
                input=selected.encode("utf-8"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                timeout=5,
                check=False,
            )
            if proc.returncode != 0:
                raise FoundryError("Failed copying URL with `wl-copy`.", code="clipboard_error")
            copied = True
        result = {
            "url": selected,
            "public_url": payload.tunnel.public_url,
            "local_url": payload.server.local_url,
            "copied": copied,
        }
        if j:
            _emit_json(result)
        else:
            typer.echo(selected)


@app.command()
def logs(
    ctx: typer.Context,
    service: str = typer.Option("server", "--service", "-s", help="Service logs to view: server or tunnel."),
    tail: int = typer.Option(100, "--tail", "-n", min=1, max=5000, help="Number of log lines."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show redacted logs for the FoundryVTT server or Cloudflare Tunnel container."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        secrets = load_secrets(paths)
        if service == "server":
            container = cfg.server.container_name
        elif service == "tunnel":
            container = cfg.server.tunnel_container_name
        else:
            raise FoundryError(f"Unknown service {service!r}. Use 'server' or 'tunnel'.", code="invalid_argument")
        log_text = get_container_logs(container, tail=tail, secrets=secrets)
        if j:
            _emit_json({"service": service, "container": container, "tail": tail, "logs": log_text})
        else:
            typer.echo(log_text)


@app.command()
def version(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show foundryctl, Python, and Podman versions."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        info = {
            "foundryctl": __version__,
            "python": sys.version.split()[0],
            "podman": get_podman_version(),
        }
        if j:
            _emit_json(info)
        else:
            console.print(f"foundryctl {info['foundryctl']} (Python {info['python']}, {info['podman'] or 'podman unavailable'})")


@app.command()
def upgrade(
    ctx: typer.Context,
    no_backup: bool = typer.Option(False, "--no-backup", help="Skip automatic pre-upgrade backup."),
    no_restart: bool = typer.Option(False, "--no-restart", help="Pull images without restarting a running server."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Create a safety backup, pull latest container images, and restart if running."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        with stack_lock(paths):
            was_running = get_server_status(cfg, probe_health=False).state in {"running", "starting"}
            pre_backup_id: str | None = None
            if not no_backup:
                meta, _ = create_backup(cfg, paths, label="pre-upgrade", prune=True)
                pre_backup_id = meta.id
            pulled = pull_images(cfg, include_tunnel=True)
            restarted = False
            if was_running and not no_restart:
                set_desired_state("running", paths)
                restart_stack(cfg, paths, wait=True)
                restarted = True
        payload = refresh_status(cfg, paths, probe_health=True)
        result = {
            "ok": True,
            "pre_upgrade_backup_id": pre_backup_id,
            "pulled": pulled["pulled"],
            "restarted": restarted,
            "overall": payload.overall,
        }
        if j:
            _emit_json(result)
        else:
            console.print(f"[green]Upgrade complete.[/green] Pulled: {', '.join(pulled['pulled'])} | restarted={restarted}")


# --- config subcommands ---


@config_app.command("show")
def config_show(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show the active configuration."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        cfg = load_config(get_paths())
        data = cfg.model_dump()
        if j:
            _emit_json(data)
        else:
            table = Table(title="foundryctl config")
            table.add_column("Key", style="bold cyan")
            table.add_column("Value")
            for section, values in data.items():
                for k, v in values.items():
                    table.add_row(f"{section}.{k}", "" if v is None else str(v))
            console.print(table)


@config_app.command("get")
def config_get(
    ctx: typer.Context,
    key: str = typer.Argument(..., help="Dotted key, e.g. tunnel.mode or server.port."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Get a single dotted config value."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        cfg = load_config(get_paths())
        value = get_config_value(cfg, key)
        if j:
            _emit_json({"key": key, "value": value})
        else:
            typer.echo("" if value is None else str(value))


@config_app.command("set")
def config_set(
    ctx: typer.Context,
    key: str = typer.Argument(..., help="Dotted key, e.g. tunnel.mode."),
    value: str = typer.Argument(..., help="New value."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Validate and set a dotted config value atomically."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        _, updated_val = set_config_value(key, value, get_paths())
        if j:
            _emit_json({"ok": True, "key": key, "value": updated_val})
        else:
            console.print(f"[green]Updated[/green] {key} = {updated_val!r}")


@config_app.command("validate")
def config_validate(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Validate config.toml syntax and schema."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        valid, issues, _ = validate_config(get_paths())
        if j:
            _emit_json({"valid": valid, "issues": issues})
        else:
            if valid:
                console.print("[green]Configuration is valid.[/green]")
            else:
                for issue in issues:
                    err_console.print(f"[red]- {issue}[/red]")
        if not valid:
            raise typer.Exit(code=2)


# --- secrets subcommands ---


@secrets_app.command("status")
def secrets_status_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show which secrets are configured (booleans only; never prints secret values)."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        info = get_secrets_status(get_paths())
        if j:
            _emit_json(info)
        else:
            table = Table(title=f"Secrets Status (auth_mode={info['auth_mode']})")
            table.add_column("Key", style="bold cyan")
            table.add_column("Configured")
            for k in ALLOWED_SECRET_KEYS:
                present = info["keys"][k]
                table.add_row(k, "[green]yes[/green]" if present else "[dim]no[/dim]")
            console.print(table)


@secrets_app.command("set")
def secrets_set_cmd(
    ctx: typer.Context,
    key: str = typer.Argument(..., help=f"One of: {', '.join(ALLOWED_SECRET_KEYS)}"),
    from_env: bool = typer.Option(False, "--from-env", help="Read value from environment variable matching KEY."),
    from_stdin: bool = typer.Option(False, "--stdin", help="Read secret value from stdin."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Store a secret atomically in 0600 secrets.env (never pass secret values as CLI flags)."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        norm_key = validate_secret_key(key)
        if from_env:
            val = os.environ.get(norm_key, "")
            if not val:
                raise SecretError(f"Environment variable {norm_key} is not set or empty.")
        elif from_stdin or not sys.stdin.isatty():
            val = sys.stdin.read().rstrip("\r\n")
            if not val:
                raise SecretError(f"No secret value provided on stdin for {norm_key}.")
        else:
            val = typer.prompt(f"Enter value for {norm_key}", hide_input=True)

        paths = get_paths()
        set_secret(norm_key, val, paths)
        refresh_status(load_config(paths), paths, probe_health=False)
        info = get_secrets_status(paths)
        result = {
            "ok": True,
            "key": norm_key,
            "configured": True,
            "auth_mode": info["auth_mode"],
            "permissions_ok": info["permissions_ok"],
        }
        if j:
            _emit_json(result)
        else:
            console.print(f"[green]Stored {norm_key}[/green] in {paths.secrets_file} (mode 0600).")


@secrets_app.command("unset")
def secrets_unset_cmd(
    ctx: typer.Context,
    key: str = typer.Argument(..., help="Secret key to remove."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Remove a secret key from secrets.env."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        removed = unset_secret(key, paths)
        refresh_status(load_config(paths), paths, probe_health=False)
        result = {"ok": True, "key": key.strip(), "removed": removed}
        if j:
            _emit_json(result)
        else:
            console.print(f"{'Removed' if removed else 'Not set:'} {key.strip()}")


# --- backup subcommands ---


@backup_app.command("create")
def backup_create_cmd(
    ctx: typer.Context,
    label: str | None = typer.Option(None, "--label", "-l", help="Optional label slug (e.g. pre-session)."),
    no_prune: bool = typer.Option(False, "--no-prune", help="Skip retention pruning."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Create a timestamped tar.gz backup of FoundryVTT data."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        meta, pruned = create_backup(cfg, paths, label=label, prune=not no_prune)
        refresh_status(cfg, paths, probe_health=False)
        result = {"ok": True, "backup": meta.model_dump(), "pruned": pruned}
        if j:
            _emit_json(result)
        else:
            console.print(f"[green]Created backup[/green] {meta.id} ({meta.size_bytes} bytes, sha256={meta.sha256[:12]}...)")


@backup_app.command("list")
def backup_list_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """List available FoundryVTT backups."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        items = list_backups(get_paths())
        if j:
            _emit_json({"backups": [m.model_dump() for m in items], "count": len(items)})
        else:
            table = Table(title="FoundryVTT Backups")
            table.add_column("ID", style="bold cyan")
            table.add_column("Created At")
            table.add_column("Label")
            table.add_column("Size (bytes)", justify="right")
            table.add_column("SHA-256")
            for m in items:
                table.add_row(m.id, m.created_at, m.label or "", str(m.size_bytes), m.sha256[:12])
            console.print(table)


@backup_app.command("restore")
def backup_restore_cmd(
    ctx: typer.Context,
    backup_id: str = typer.Argument(..., help="Backup ID to restore."),
    no_pre_backup: bool = typer.Option(False, "--no-pre-backup", help="Skip automatic pre-restore safety backup."),
    stop_server: bool = typer.Option(True, "--stop-server/--no-stop-server", help="Stop FoundryVTT before restoring."),
    allow_unverified: bool = typer.Option(
        False,
        "--allow-unverified",
        help="Allow restoring an archive that is missing its .json SHA-256 verification sidecar.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Verify SHA-256 + archive safety and restore a FoundryVTT backup."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        with stack_lock(paths):
            stopped_server = False
            if stop_server:
                set_desired_state("stopped", paths)
                if get_server_status(cfg, probe_health=False).state in {"running", "starting"}:
                    stop_stack(cfg, paths)
                    stopped_server = True
            res = restore_backup(
                backup_id,
                cfg,
                paths,
                no_pre_backup=no_pre_backup,
                allow_unverified=allow_unverified,
            )
            res["stopped_server"] = stopped_server
            res["ok"] = True
        refresh_status(cfg, paths, probe_health=False)
        if j:
            _emit_json(res)
        else:
            console.print(f"[green]Restored backup[/green] {res['restored_id']} ({res['entries_extracted']} entries).")


# --- worlds subcommands ---


@worlds_app.command("list")
def worlds_list_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """List installed FoundryVTT worlds."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        worlds = list_worlds(get_paths())
        if j:
            _emit_json({"worlds": [w.model_dump() for w in worlds], "count": len(worlds)})
        else:
            table = Table(title="FoundryVTT Worlds")
            table.add_column("ID", style="bold cyan")
            table.add_column("Title")
            table.add_column("System")
            table.add_column("Default")
            for w in worlds:
                table.add_row(w.id, w.title, w.system or "", "[green]*[/green]" if w.is_default else "")
            console.print(table)


@worlds_app.command("create")
def worlds_create_cmd(
    ctx: typer.Context,
    world_id: str = typer.Argument(..., help="Safe lowercase world slug (e.g. curse-of-strahd)."),
    title: str = typer.Option(..., "--title", "-t", help="Display title for the new world."),
    system: str = typer.Option("dnd5e", "--system", "-s", help="Installed game system ID (default: dnd5e)."),
    description: str = typer.Option("", "--description", "-d", help="Optional world description."),
    core_version: str | None = typer.Option(
        None,
        "--core-version",
        help="FoundryVTT core version (defaults to running version if known, else '14').",
    ),
    set_default: bool = typer.Option(False, "--set-default", help="Also set this world as default in Config/options.json."),
    allow_missing_system: bool = typer.Option(
        False,
        "--allow-missing-system",
        help="Allow creating a world even if the game system is not installed yet.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Create a new FoundryVTT world directory and valid world.json."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        res = create_world(
            world_id,
            title=title,
            system=system,
            description=description,
            core_version=core_version,
            set_default=set_default,
            allow_missing_system=allow_missing_system,
            paths=get_paths(),
        )
        if j:
            _emit_json(res)
        else:
            w = res["world"]
            suffix = " (set as default)" if res["default_set"] else ""
            console.print(f"[green]Created world[/green] {w['id']} ({w['title']}, system={w['system']}){suffix}.")


@worlds_app.command("set-default")
def worlds_set_default_cmd(
    ctx: typer.Context,
    world_id: str = typer.Argument(..., help="World ID to set as default in Config/options.json."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Set the default FoundryVTT world in Config/options.json."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        res = set_default_world(world_id, get_paths())
        res["ok"] = True
        if j:
            _emit_json(res)
        else:
            console.print(f"[green]Default world set to[/green] {res['world']} ({res['title']}).")


# --- modules subcommands ---


@modules_app.command("list")
def modules_list_cmd(
    ctx: typer.Context,
    world: str | None = typer.Option(None, "--world", "-w", help="Optional world ID to check enabled states."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """List installed FoundryVTT modules."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        mods = list_modules(world_id=world, paths=get_paths())
        if j:
            _emit_json({"modules": [m.model_dump() for m in mods], "count": len(mods)})
        else:
            table = Table(title="FoundryVTT Modules")
            table.add_column("ID", style="bold cyan")
            table.add_column("Title")
            table.add_column("Version")
            table.add_column("Enabled")
            for m in mods:
                en = "unknown" if m.enabled is None else ("yes" if m.enabled else "no")
                table.add_row(m.id, m.title, m.version or "", en)
            console.print(table)


@modules_app.command("install")
def modules_install_cmd(
    ctx: typer.Context,
    manifest_url: str = typer.Argument(..., help="HTTPS URL to module.json manifest."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Install a FoundryVTT module from an HTTPS manifest URL."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        res = install_package(manifest_url, "module", get_paths())
        res["ok"] = True
        if j:
            _emit_json(res)
        else:
            console.print(f"[green]Installed module[/green] {res['id']} ({res['version'] or 'unversioned'}).")


def _render_package_update_human(res: dict[str, Any]) -> None:
    kind_plural = "Modules" if res["kind"] == "module" else "Systems"
    mode_str = "Check" if res["check_only"] else "Update"
    table = Table(title=f"FoundryVTT {kind_plural} {mode_str}")
    table.add_column("ID", style="bold cyan")
    table.add_column("Status")
    table.add_column("Current")
    table.add_column("Latest")
    table.add_column("Notes")
    styles = {
        "updated": "green",
        "up_to_date": "dim",
        "update_available": "yellow",
        "skipped": "cyan",
        "error": "red",
    }
    for item in res["results"]:
        st = item["status"]
        color = styles.get(st, "white")
        table.add_row(
            item["id"],
            f"[{color}]{st}[/{color}]",
            item.get("current_version") or "",
            item.get("latest_version") or "",
            item.get("error") or "",
        )
    console.print(table)
    if res.get("backup_id"):
        console.print(f"Pre-update safety backup: {res['backup_id']}")


@modules_app.command("update")
def modules_update_cmd(
    ctx: typer.Context,
    package_id: str | None = typer.Argument(None, help="Installed module ID to update (omit when using --all)."),
    update_all: bool = typer.Option(False, "--all", help="Check/update all installed modules."),
    check: bool = typer.Option(False, "--check", help="Dry-run: check remote manifests without modifying disk."),
    no_backup: bool = typer.Option(False, "--no-backup", help="Skip automatic pre-update safety backup."),
    force: bool = typer.Option(False, "--force", help="Reinstall even if already at the latest version."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Check for or install updates for one or all installed FoundryVTT modules."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        res = update_packages(
            "module",
            package_id=package_id,
            update_all=update_all,
            check_only=check,
            no_backup=no_backup,
            force=force,
            cfg=cfg,
            paths=paths,
        )
        if res.get("backup_id"):
            refresh_status(cfg, paths, probe_health=False)
        if j:
            _emit_json(res)
        else:
            _render_package_update_human(res)
        if not res["ok"]:
            raise typer.Exit(code=DataError.exit_code)


@modules_app.command("remove")
def modules_remove_cmd(
    ctx: typer.Context,
    module_id: str = typer.Argument(..., help="Installed module ID to remove."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Remove an installed FoundryVTT module."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        res = remove_package(module_id, "module", get_paths())
        res["ok"] = True
        if j:
            _emit_json(res)
        else:
            console.print(f"[green]Removed module[/green] {res['id']}.")


@modules_app.command("enable")
def modules_enable_cmd(
    ctx: typer.Context,
    module_id: str = typer.Argument(..., help="Installed module ID."),
    world: str | None = typer.Option(None, "--world", "-w", help="Target world ID (defaults to Config/options.json world)."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Enable a module for a world (respects Foundry v11+ LevelDB safety)."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        res = set_module_enabled(module_id, True, world_id=world, paths=get_paths())
        res["ok"] = True
        if j:
            _emit_json(res)
        else:
            console.print(res["message"])


@modules_app.command("disable")
def modules_disable_cmd(
    ctx: typer.Context,
    module_id: str = typer.Argument(..., help="Installed module ID."),
    world: str | None = typer.Option(None, "--world", "-w", help="Target world ID (defaults to Config/options.json world)."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Disable a module for a world (respects Foundry v11+ LevelDB safety)."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        res = set_module_enabled(module_id, False, world_id=world, paths=get_paths())
        res["ok"] = True
        if j:
            _emit_json(res)
        else:
            console.print(res["message"])


# --- systems subcommands ---


@systems_app.command("list")
def systems_list_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """List installed FoundryVTT game systems."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        systems = list_systems(get_paths())
        if j:
            _emit_json({"systems": [s.model_dump() for s in systems], "count": len(systems)})
        else:
            table = Table(title="FoundryVTT Systems")
            table.add_column("ID", style="bold cyan")
            table.add_column("Title")
            table.add_column("Version")
            for s in systems:
                table.add_row(s.id, s.title, s.version or "")
            console.print(table)


@systems_app.command("install")
def systems_install_cmd(
    ctx: typer.Context,
    manifest_url: str = typer.Argument(..., help="HTTPS URL to system.json manifest."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Install a FoundryVTT game system from an HTTPS manifest URL."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        res = install_package(manifest_url, "system", get_paths())
        res["ok"] = True
        if j:
            _emit_json(res)
        else:
            console.print(f"[green]Installed system[/green] {res['id']} ({res['version'] or 'unversioned'}).")


@systems_app.command("update")
def systems_update_cmd(
    ctx: typer.Context,
    package_id: str | None = typer.Argument(None, help="Installed system ID to update (omit when using --all)."),
    update_all: bool = typer.Option(False, "--all", help="Check/update all installed game systems."),
    check: bool = typer.Option(False, "--check", help="Dry-run: check remote manifests without modifying disk."),
    no_backup: bool = typer.Option(False, "--no-backup", help="Skip automatic pre-update safety backup."),
    force: bool = typer.Option(False, "--force", help="Reinstall even if already at the latest version."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Check for or install updates for one or all installed FoundryVTT game systems."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        res = update_packages(
            "system",
            package_id=package_id,
            update_all=update_all,
            check_only=check,
            no_backup=no_backup,
            force=force,
            cfg=cfg,
            paths=paths,
        )
        if res.get("backup_id"):
            refresh_status(cfg, paths, probe_health=False)
        if j:
            _emit_json(res)
        else:
            _render_package_update_human(res)
        if not res["ok"]:
            raise typer.Exit(code=DataError.exit_code)


@systems_app.command("remove")
def systems_remove_cmd(
    ctx: typer.Context,
    system_id: str = typer.Argument(..., help="Installed system ID to remove."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Remove an installed FoundryVTT game system."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        res = remove_package(system_id, "system", get_paths())
        res["ok"] = True
        if j:
            _emit_json(res)
        else:
            console.print(f"[green]Removed system[/green] {res['id']}.")


# --- watchdog subcommands ---


@watchdog_app.command("start")
def watchdog_start_cmd(
    ctx: typer.Context,
    no_systemd: bool = typer.Option(False, "--no-systemd", help="Use detached subprocess instead of systemd-run."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Start the background watchdog daemon."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        st = start_watchdog(cfg, paths, prefer_systemd=not no_systemd)
        refresh_status(cfg, paths, probe_health=False)
        if j:
            _emit_json(st.model_dump())
        else:
            console.print(f"[green]Watchdog started[/green] (pid={st.pid}, managed_by={st.managed_by}).")


@watchdog_app.command("stop")
def watchdog_stop_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Stop the background watchdog daemon."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        res = stop_watchdog(cfg, paths)
        refresh_status(cfg, paths, probe_health=False)
        if j:
            _emit_json(res)
        else:
            console.print("[green]Watchdog stopped.[/green]")


@watchdog_app.command("status")
def watchdog_status_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show live watchdog status."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        st = get_watchdog_status(cfg, paths)
        if j:
            _emit_json(st.model_dump())
        else:
            state = "[green]running[/green]" if st.running else "[dim]stopped[/dim]"
            console.print(f"Watchdog: {state} (pid={st.pid}, managed_by={st.managed_by}, restarts={st.restart_count})")


@watchdog_app.command("run")
def watchdog_run_cmd(
    ctx: typer.Context,
    once: bool = typer.Option(False, "--once", help="Run a single supervision cycle and exit."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Run the watchdog supervisor loop in the foreground."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        run_watchdog_loop(cfg, paths, max_iterations=1 if once else None)
        if j:
            _emit_json({"ok": True, "completed": True})


# --- agent subcommands ---


@agent_app.command("start")
def agent_start_cmd(
    ctx: typer.Context,
    model: str | None = typer.Option(None, "--model", help="Override Gemini model for agy."),
    effort: str | None = typer.Option(None, "--effort", help="Override reasoning effort for agy."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Start (or focus) the Antigravity Gemini operator terminal and enable escalation."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        res = start_agent(cfg, paths, model=model, effort=effort)
        refresh_status(cfg, paths, probe_health=False)
        if j:
            _emit_json(res)
        else:
            console.print(f"[green]Operator agent {res['action']}[/green] (pid={res['pid']}).")


@agent_app.command("open")
def agent_open_cmd(
    ctx: typer.Context,
    model: str | None = typer.Option(None, "--model", help="Override Gemini model if launching."),
    effort: str | None = typer.Option(None, "--effort", help="Override reasoning effort if launching."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Focus the running Gemini operator window, or start a new session."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        res = open_agent(cfg, paths, model=model, effort=effort)
        refresh_status(cfg, paths, probe_health=False)
        if j:
            _emit_json(res)
        else:
            console.print(f"[green]Operator agent {res['action']}[/green] (window={res['window_address']}).")


@agent_app.command("stop")
def agent_stop_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Disable escalation and terminate the Gemini operator session."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        res = stop_agent(cfg, paths)
        refresh_status(cfg, paths, probe_health=False)
        if j:
            _emit_json(res)
        else:
            console.print("[green]Operator agent stopped.[/green]")


@agent_app.command("status")
def agent_status_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show Gemini operator agent status and latest diagnosis summary."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        st = get_agent_status(cfg, paths)
        if j:
            _emit_json(st.model_dump())
        else:
            state = "[green]active[/green]" if st.active else "[dim]inactive[/dim]"
            console.print(f"Agent: {state} (pid={st.pid}, window={st.window_address}, escalation={st.escalation_enabled})")
            if st.last_diagnosis_summary:
                console.print(Panel(st.last_diagnosis_summary, title=f"Last Diagnosis ({st.last_diagnosis_at})"))


@agent_app.command("diagnose")
def agent_diagnose_cmd(
    ctx: typer.Context,
    reason: str | None = typer.Option(None, "--reason", "-r", help="Reason for running diagnosis."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Run a bounded read-only Gemini incident diagnosis using doctor + status + redacted logs."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        secrets = load_secrets(paths)
        st = refresh_status(cfg, paths, probe_health=True)
        doc = run_doctor(cfg, paths)
        context = {
            "status": st.model_dump(),
            "doctor": doc.model_dump(),
            "server_logs": get_container_logs(cfg.server.container_name, tail=60, secrets=secrets),
            "tunnel_logs": (
                get_container_logs(cfg.server.tunnel_container_name, tail=40, secrets=secrets)
                if cfg.tunnel.mode != "none"
                else ""
            ),
        }
        record = agent_diagnose(cfg, paths, reason=reason, context=context)
        refresh_status(cfg, paths, probe_health=False)
        if j:
            _emit_json(record)
        else:
            console.print(Panel(record["summary"], title=f"Gemini Diagnosis ({record['diagnosed_at']})"))


# --- skill subcommands ---


@skill_app.command("install")
def skill_install_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Install the bundled Antigravity SKILL.md to ~/.gemini/config/skills/foundryctl/SKILL.md."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        res = install_skill(get_paths())
        if j:
            _emit_json(res)
        else:
            console.print(f"[green]Installed skill[/green] to {res['path']}")


@skill_app.command("path")
def skill_path_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show the installation path for the foundryctl Antigravity skill."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        target = get_skill_install_path(get_paths())
        if j:
            _emit_json({"path": str(target), "installed": target.exists()})
        else:
            typer.echo(str(target))


@skill_app.command("print")
def skill_print_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Print the bundled SKILL.md content."""
    j = _is_json(ctx, json_output)
    with _handle_errors(j):
        content = read_bundled_skill()
        if j:
            _emit_json({"content": content})
        else:
            typer.echo(content)
