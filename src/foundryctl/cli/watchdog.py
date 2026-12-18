"""Watchdog supervisor subcommands."""

from __future__ import annotations

import typer

from foundryctl.cli.common import console, emit_json, handle_errors, is_json
from foundryctl.config import load_config
from foundryctl.paths import get_paths
from foundryctl.status import refresh_status
from foundryctl.watchdog import get_watchdog_status, run_watchdog_loop, start_watchdog, stop_watchdog

watchdog_app = typer.Typer(help="Control the local FoundryVTT watchdog supervisor.", no_args_is_help=True)


@watchdog_app.command("start")
def watchdog_start_cmd(
    ctx: typer.Context,
    no_systemd: bool = typer.Option(False, "--no-systemd", help="Use detached subprocess instead of systemd --user."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Start the background watchdog daemon."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        st = start_watchdog(cfg, paths, prefer_systemd=not no_systemd)
        refresh_status(cfg, paths, probe_health=False)
        if j:
            emit_json(st.model_dump())
        else:
            console.print(f"[green]Watchdog started[/green] (pid={st.pid}, managed_by={st.managed_by}).")


@watchdog_app.command("stop")
def watchdog_stop_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Stop the background watchdog daemon."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        res = stop_watchdog(cfg, paths)
        refresh_status(cfg, paths, probe_health=False)
        if j:
            emit_json(res)
        else:
            console.print("[green]Watchdog stopped.[/green]")


@watchdog_app.command("status")
def watchdog_status_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show live watchdog status."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        st = get_watchdog_status(cfg, paths)
        if j:
            emit_json(st.model_dump())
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
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        run_watchdog_loop(cfg, paths, max_iterations=1 if once else None)
        if j:
            emit_json({"ok": True, "completed": True})
