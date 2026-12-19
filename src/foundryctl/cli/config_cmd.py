"""Configuration and secrets management subcommands."""

from __future__ import annotations

import os
import sys

import typer
from rich.table import Table

from foundryctl.cli.common import console, emit_json, err_console, handle_errors, is_json
from foundryctl.config import (
    apply_config_profile,
    get_config_value,
    load_config,
    set_config_value,
    validate_config,
)
from foundryctl.errors import SecretError
from foundryctl.paths import get_paths
from foundryctl.secrets import (
    ALLOWED_SECRET_KEYS,
    get_secrets_status,
    set_secret,
    unset_secret,
    validate_secret_key,
)
from foundryctl.status import refresh_status

config_app = typer.Typer(help="Inspect, update, and validate config.toml.", no_args_is_help=True)
secrets_app = typer.Typer(help="Manage 0600 secrets.env without exposing secret values.", no_args_is_help=True)


@config_app.command("show")
def config_show(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show the active configuration."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        cfg = load_config(get_paths())
        data = cfg.model_dump()
        if j:
            emit_json(data)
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
    j = is_json(ctx, json_output)
    with handle_errors(j):
        cfg = load_config(get_paths())
        value = get_config_value(cfg, key)
        if j:
            emit_json({"key": key, "value": value})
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
    j = is_json(ctx, json_output)
    with handle_errors(j):
        _, updated_val = set_config_value(key, value, get_paths())
        if j:
            emit_json({"ok": True, "key": key, "value": updated_val})
        else:
            console.print(f"[green]Updated[/green] {key} = {updated_val!r}")


@config_app.command("profile")
def config_profile(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Hardware profile preset: low-spec, balanced, or server."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Apply a hardware resource profile preset (low-spec, balanced, or server) to config.toml."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        _, applied = apply_config_profile(name, paths)
        clean_name = name.strip().lower()
        if j:
            emit_json(
                {
                    "ok": True,
                    "profile": clean_name,
                    "applied": applied,
                    "config_file": str(paths.config_file),
                }
            )
        else:
            table = Table(title=f"Applied hardware profile: {clean_name}")
            table.add_column("Key", style="bold cyan")
            table.add_column("Previous")
            table.add_column("New", style="green")
            for entry in applied:
                old_str = "none" if entry["old"] is None else str(entry["old"])
                new_str = "none" if entry["new"] is None else str(entry["new"])
                table.add_row(entry["key"], old_str, new_str)
            console.print(table)
            console.print(
                f"[green]Saved[/green] {paths.config_file}. "
                "Restart the stack (`foundryctl restart`) for container limits to take effect."
            )


@config_app.command("validate")
def config_validate(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Validate config.toml syntax and schema."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        valid, issues, _ = validate_config(get_paths())
        if j:
            emit_json({"valid": valid, "issues": issues})
        else:
            if valid:
                console.print("[green]Configuration is valid.[/green]")
            else:
                for issue in issues:
                    err_console.print(f"[red]- {issue}[/red]")
        if not valid:
            raise typer.Exit(code=2)


@secrets_app.command("status")
def secrets_status_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show which secrets are configured (booleans only; never prints secret values)."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        info = get_secrets_status(get_paths())
        if j:
            emit_json(info)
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
    j = is_json(ctx, json_output)
    with handle_errors(j):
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
            emit_json(result)
        else:
            console.print(f"[green]Stored {norm_key}[/green] in {paths.secrets_file} (mode 0600).")


@secrets_app.command("unset")
def secrets_unset_cmd(
    ctx: typer.Context,
    key: str = typer.Argument(..., help="Secret key to remove."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Remove a secret key from secrets.env."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        removed = unset_secret(key, paths)
        refresh_status(load_config(paths), paths, probe_health=False)
        result = {"ok": True, "key": key.strip(), "removed": removed}
        if j:
            emit_json(result)
        else:
            console.print(f"{'Removed' if removed else 'Not set:'} {key.strip()}")
