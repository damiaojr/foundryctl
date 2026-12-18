"""Antigravity (agy) Gemini operator subcommands."""

from __future__ import annotations

import typer
from rich.panel import Panel

from foundryctl.agent import (
    collect_diagnostic_inventory,
    get_agent_status,
    open_agent,
    start_agent,
    stop_agent,
)
from foundryctl.agent import diagnose as agent_diagnose
from foundryctl.cli.common import (
    console,
    emit_json,
    handle_errors,
    is_json,
    maybe_spinner,
    send_desktop_notification,
)
from foundryctl.config import load_config
from foundryctl.paths import get_paths
from foundryctl.podman import get_container_logs
from foundryctl.secrets import load_secrets, redact
from foundryctl.status import refresh_status, run_doctor

agent_app = typer.Typer(help="Control the Antigravity (agy) Gemini FoundryVTT operator.", no_args_is_help=True)


@agent_app.command("start")
def agent_start_cmd(
    ctx: typer.Context,
    model: str | None = typer.Option(None, "--model", help="Override Gemini model for agy."),
    effort: str | None = typer.Option(None, "--effort", help="Override reasoning effort for agy."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Start (or focus) the Antigravity Gemini operator terminal and enable escalation."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        res = start_agent(cfg, paths, model=model, effort=effort)
        refresh_status(cfg, paths, probe_health=False)
        if j:
            emit_json(res)
        else:
            console.print(f"[green]Operator agent {res['action']}[/green] (pid={res['pid']}).")


@agent_app.command("open")
def agent_open_cmd(
    ctx: typer.Context,
    model: str | None = typer.Option(None, "--model", help="Override Gemini model if launching."),
    effort: str | None = typer.Option(None, "--effort", help="Override reasoning effort if launching."),
    notify_on_error: bool = typer.Option(
        False,
        "--notify-on-error",
        help="Send a desktop notification if opening the operator fails.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Focus the running Gemini operator window, or start a new session."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        try:
            res = open_agent(cfg, paths, model=model, effort=effort)
        except Exception as exc:
            if notify_on_error:
                send_desktop_notification(
                    "FoundryVTT Operator Error",
                    redact(str(exc)),
                    urgency="critical",
                )
            raise
        refresh_status(cfg, paths, probe_health=False)
        if j:
            emit_json(res)
        else:
            console.print(f"[green]Operator agent {res['action']}[/green] (window={res['window_address']}).")


@agent_app.command("stop")
def agent_stop_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Disable escalation and terminate the Gemini operator session."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        res = stop_agent(cfg, paths)
        refresh_status(cfg, paths, probe_health=False)
        if j:
            emit_json(res)
        else:
            console.print("[green]Operator agent stopped.[/green]")


@agent_app.command("status")
def agent_status_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show Gemini operator agent status and latest diagnosis summary."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        st = get_agent_status(cfg, paths)
        if j:
            emit_json(st.model_dump())
        else:
            state = "[green]active[/green]" if st.active else "[dim]inactive[/dim]"
            console.print(f"Agent: {state} (pid={st.pid}, window={st.window_address}, escalation={st.escalation_enabled})")
            if st.last_diagnosis_summary:
                title = f"Last Diagnosis ({st.last_diagnosis_at})"
                if st.last_diagnosis_status:
                    title = f"Last Diagnosis [{st.last_diagnosis_status.upper()}] ({st.last_diagnosis_at})"
                body = st.last_diagnosis_summary
                if st.last_diagnosis_actions:
                    body += "\n\nActions:\n" + "\n".join(f"- {act}" for act in st.last_diagnosis_actions)
                console.print(Panel(body, title=title))


@agent_app.command("diagnose")
def agent_diagnose_cmd(
    ctx: typer.Context,
    reason: str | None = typer.Option(None, "--reason", "-r", help="Reason for running diagnosis."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Run a bounded read-only Gemini incident diagnosis using doctor + status + inventory + redacted logs."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        secrets = load_secrets(paths)
        with maybe_spinner("Running Gemini diagnosis...", j):
            st = refresh_status(cfg, paths, probe_health=True)
            doc = run_doctor(cfg, paths)
            inventory = collect_diagnostic_inventory(paths)
            context = {
                "status": st.model_dump(),
                "doctor": doc.model_dump(),
                "inventory": inventory,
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
            emit_json(record)
        else:
            status_val = record.get("status")
            title = (
                f"Gemini Diagnosis [{str(status_val).upper()}] ({record['diagnosed_at']})"
                if status_val
                else f"Gemini Diagnosis ({record['diagnosed_at']})"
            )
            body = record["summary"]
            actions = record.get("actions")
            if isinstance(actions, list) and actions:
                body += "\n\nActions:\n" + "\n".join(f"- {act}" for act in actions)
            console.print(Panel(body, title=title))
