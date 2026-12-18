"""Modular Typer CLI package for foundryctl."""

from __future__ import annotations

import typer

from foundryctl.cli.agent import agent_app
from foundryctl.cli.assets import assets_app
from foundryctl.cli.backups import backup_app
from foundryctl.cli.common import console, err_console
from foundryctl.cli.config_cmd import config_app, secrets_app
from foundryctl.cli.packages import modules_app, systems_app, worlds_app
from foundryctl.cli.server import (
    doctor_cmd,
    health_cmd,
    logs_cmd,
    restart_cmd,
    start_cmd,
    status_cmd,
    stop_cmd,
    tunnel_app,
    upgrade_cmd,
    url_cmd,
    version_cmd,
)
from foundryctl.cli.session import session_app
from foundryctl.cli.setup import init_cmd, setup_cmd, skill_app
from foundryctl.cli.watchdog import watchdog_app

app = typer.Typer(
    name="foundryctl",
    help="Rootless Podman + Cloudflare Tunnel controller, watchdog, and Gemini operator for FoundryVTT.",
    no_args_is_help=True,
    pretty_exceptions_enable=False,
)


@app.callback()
def main_callback(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    ctx.obj = {"json": json_output}


# Core top-level commands
app.command("init")(init_cmd)
app.command("setup")(setup_cmd)
app.command("start")(start_cmd)
app.command("stop")(stop_cmd)
app.command("restart")(restart_cmd)
app.command("status")(status_cmd)
app.command("health")(health_cmd)
app.command("doctor")(doctor_cmd)
app.command("url")(url_cmd)
app.command("logs")(logs_cmd)
app.command("version")(version_cmd)
app.command("upgrade")(upgrade_cmd)

# Sub-apps
app.add_typer(config_app, name="config")
app.add_typer(secrets_app, name="secrets")
app.add_typer(backup_app, name="backup")
app.add_typer(worlds_app, name="worlds")
app.add_typer(modules_app, name="modules")
app.add_typer(systems_app, name="systems")
app.add_typer(tunnel_app, name="tunnel")
app.add_typer(watchdog_app, name="watchdog")
app.add_typer(agent_app, name="agent")
app.add_typer(skill_app, name="skill")
app.add_typer(session_app, name="session")
app.add_typer(assets_app, name="assets")


def main() -> None:
    """Console script entry point for `foundryctl`."""
    app()


__all__ = [
    "app",
    "main",
    "console",
    "err_console",
    "config_app",
    "secrets_app",
    "backup_app",
    "worlds_app",
    "modules_app",
    "systems_app",
    "tunnel_app",
    "watchdog_app",
    "agent_app",
    "skill_app",
    "session_app",
    "assets_app",
]
