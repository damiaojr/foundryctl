"""Initialization, interactive setup wizard, desktop launcher, and Antigravity skill commands."""

from __future__ import annotations

from typing import Any

import typer
from rich.panel import Panel

from foundryctl.cli.common import (
    console,
    emit_json,
    handle_errors,
    is_interactive_tty,
    is_json,
    render_doctor_human,
)
from foundryctl.config import load_config, save_config
from foundryctl.errors import ConfigError
from foundryctl.paths import get_paths
from foundryctl.secrets import get_secrets_status, set_secret
from foundryctl.skill import (
    get_skill_install_path,
    install_desktop_entry,
    install_skill,
    read_bundled_skill,
)
from foundryctl.status import refresh_status, run_doctor

skill_app = typer.Typer(help="Manage the bundled Antigravity SKILL.md for foundryctl.", no_args_is_help=True)


def init_cmd(
    ctx: typer.Context,
    install_skill_flag: bool = typer.Option(False, "--install-skill", help="Also install the bundled Antigravity skill."),
    install_desktop_flag: bool = typer.Option(
        False,
        "--install-desktop",
        help="Install foundryctl.desktop launcher and SVG icon to XDG user directories.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Initialize XDG directories and default config.toml."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        paths.ensure_dirs()
        cfg = load_config(paths)
        created_config = not paths.config_file.exists()
        if created_config:
            save_config(cfg, paths)
        skill_res = install_skill(paths) if install_skill_flag else None
        desktop_res = install_desktop_entry(paths) if install_desktop_flag else None
        status = refresh_status(cfg, paths, probe_health=False)
        result: dict[str, Any] = {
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
            "desktop": desktop_res,
            "credentials_configured": status.credentials_configured,
        }
        if j:
            emit_json(result)
        else:
            lines = [
                "Initialized foundryctl.",
                f"Config:  {paths.config_file}",
                f"Data:    {paths.data_dir}",
                f"Cache:   {paths.cache_dir}",
                f"Backups: {paths.backups_dir}",
                f"State:   {paths.state_file}",
            ]
            if skill_res:
                lines.append(f"Skill:   {skill_res['path']}")
            if desktop_res:
                lines.append(f"Desktop: {desktop_res['desktop_path']}")
                lines.append(f"Icon:    {desktop_res['icon_path']}")
            console.print(Panel.fit("\n".join(lines), title="foundryctl init", border_style="green"))


def setup_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON (rejected: setup requires an interactive terminal)."),
) -> None:
    """Interactive setup wizard: init, credentials, tunnel mode, optional skill/desktop, and doctor."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        if j or not is_interactive_tty():
            raise ConfigError(
                "foundryctl setup requires an interactive terminal; use init/config/secrets for non-interactive automation."
            )
        paths = get_paths()
        paths.ensure_dirs()
        cfg = load_config(paths)
        created_config = not paths.config_file.exists()
        if created_config:
            save_config(cfg, paths)

        if not j:
            console.print(
                Panel.fit(
                    "Welcome to the foundryctl interactive setup wizard.\n"
                    "Leave any secret prompt blank to skip or keep the existing value.",
                    title="foundryctl setup",
                    border_style="cyan",
                )
            )

        secrets_set: list[str] = []
        username = typer.prompt("FoundryVTT username (leave blank to skip)", default="", show_default=False).strip()
        if username:
            set_secret("FOUNDRY_USERNAME", username, paths)
            secrets_set.append("FOUNDRY_USERNAME")

        password = typer.prompt(
            "FoundryVTT password (leave blank to skip)",
            default="",
            show_default=False,
            hide_input=True,
        ).strip()
        if password:
            set_secret("FOUNDRY_PASSWORD", password, paths)
            secrets_set.append("FOUNDRY_PASSWORD")

        admin_key = typer.prompt(
            "FoundryVTT admin access key (recommended for public tunnels, leave blank to skip)",
            default="",
            show_default=False,
            hide_input=True,
        ).strip()
        if admin_key:
            set_secret("FOUNDRY_ADMIN_KEY", admin_key, paths)
            secrets_set.append("FOUNDRY_ADMIN_KEY")

        tunnel_mode = typer.prompt(
            "Cloudflare Tunnel mode (quick / named / none)",
            default=cfg.tunnel.mode,
        ).strip().lower()
        if tunnel_mode not in {"quick", "named", "none"}:
            raise ConfigError(f"Invalid tunnel mode {tunnel_mode!r}. Expected 'quick', 'named', or 'none'.")
        cfg.tunnel.mode = tunnel_mode  # type: ignore[assignment]

        if tunnel_mode == "named":
            hostname = typer.prompt(
                "Named tunnel public hostname (e.g. vtt.example.com)",
                default=cfg.tunnel.hostname or "",
            ).strip()
            if hostname:
                cfg.tunnel.hostname = hostname
            tunnel_token = typer.prompt(
                "Cloudflare Tunnel token (leave blank to keep existing)",
                default="",
                show_default=False,
                hide_input=True,
            ).strip()
            if tunnel_token:
                set_secret("CLOUDFLARE_TUNNEL_TOKEN", tunnel_token, paths)
                secrets_set.append("CLOUDFLARE_TUNNEL_TOKEN")

        save_config(cfg, paths)

        skill_res: dict[str, Any] | None = None
        if typer.confirm("Install bundled Antigravity SKILL.md?", default=True):
            skill_res = install_skill(paths)

        desktop_res: dict[str, Any] | None = None
        if typer.confirm("Install desktop launcher (.desktop) and SVG icon?", default=True):
            desktop_res = install_desktop_entry(paths)

        refresh_status(cfg, paths, probe_health=False)
        report = run_doctor(cfg, paths)
        sec_info = get_secrets_status(paths)

        result = {
            "ok": report.ok,
            "created_config": created_config,
            "tunnel_mode": cfg.tunnel.mode,
            "tunnel_hostname": cfg.tunnel.hostname,
            "secrets_updated": secrets_set,
            "credentials_configured": sec_info["configured"],
            "skill": skill_res,
            "desktop": desktop_res,
            "doctor": report.model_dump(),
        }
        if j:
            emit_json(result)
        else:
            console.print("[green]Setup saved.[/green] Running doctor verification...")
            render_doctor_human(report)


@skill_app.command("install")
def skill_install_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Install the bundled Antigravity SKILL.md to ~/.gemini/config/skills/foundryctl/SKILL.md."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        res = install_skill(get_paths())
        if j:
            emit_json(res)
        else:
            console.print(f"[green]Installed skill[/green] to {res['path']}")


@skill_app.command("path")
def skill_path_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show the installation path for the foundryctl Antigravity skill."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        target = get_skill_install_path(get_paths())
        if j:
            emit_json({"path": str(target), "installed": target.exists()})
        else:
            typer.echo(str(target))


@skill_app.command("print")
def skill_print_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Print the bundled SKILL.md content."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        content = read_bundled_skill()
        if j:
            emit_json({"content": content})
        else:
            typer.echo(content)
