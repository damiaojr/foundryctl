"""Worlds, modules, and game systems management subcommands."""

from __future__ import annotations

from typing import Any

import typer
from rich.table import Table

from foundryctl.cli.common import (
    confirm_destructive,
    console,
    emit_json,
    handle_errors,
    is_json,
    maybe_spinner,
)
from foundryctl.config import load_config
from foundryctl.errors import DataError
from foundryctl.foundry_data import (
    create_world,
    install_package,
    list_modules,
    list_systems,
    list_worlds,
    read_options,
    remove_package,
    set_default_world,
    set_module_enabled,
    update_packages,
)
from foundryctl.models import AppConfig
from foundryctl.paths import FoundryPaths, get_paths
from foundryctl.podman import get_server_status
from foundryctl.status import read_cached_status, refresh_status

worlds_app = typer.Typer(help="List, create, and set the default FoundryVTT world.", no_args_is_help=True)
modules_app = typer.Typer(help="List, install, update, remove, and toggle FoundryVTT modules.", no_args_is_help=True)
systems_app = typer.Typer(help="List, install, update, and remove FoundryVTT game systems.", no_args_is_help=True)


def _resolve_live_core_context(cfg: AppConfig, paths: FoundryPaths) -> tuple[str | None, bool]:
    """Resolve current FoundryVTT core version and whether the server container is currently running."""
    srv = get_server_status(cfg, probe_health=True)
    server_running = srv.state in {"running", "starting"}
    core_version = srv.foundry_version
    if not core_version:
        cached = read_cached_status(cfg, paths)
        core_version = cached.server.foundry_version
    if not core_version:
        try:
            opt_ver = read_options(paths).get("version")
            if opt_ver:
                core_version = str(opt_ver).strip()
        except DataError:
            pass
    return core_version, server_running


def _format_compat_summary(compat: dict[str, Any] | None) -> str:
    if not isinstance(compat, dict):
        return ""
    parts: list[str] = []
    if compat.get("minimum"):
        parts.append(f"min={compat['minimum']}")
    if compat.get("verified"):
        parts.append(f"ver={compat['verified']}")
    if compat.get("maximum"):
        parts.append(f"max={compat['maximum']}")
    return ", ".join(parts)


def _render_package_update_human(res: dict[str, Any]) -> None:
    kind_plural = "Modules" if res["kind"] == "module" else "Systems"
    mode_str = "Check" if res["check_only"] else "Update"
    table = Table(title=f"FoundryVTT {kind_plural} {mode_str}")
    table.add_column("ID", style="bold cyan")
    table.add_column("Status")
    table.add_column("Current")
    table.add_column("Latest")
    table.add_column("Compatibility")
    table.add_column("Notes")
    styles = {
        "updated": "green",
        "up_to_date": "dim",
        "update_available": "yellow",
        "incompatible": "magenta",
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
            _format_compat_summary(item.get("compatibility")),
            item.get("error") or "",
        )
    console.print(table)
    if res.get("backup_id"):
        console.print(f"Pre-update safety backup: {res['backup_id']}")
    for warning in res.get("warnings") or ():
        console.print(f"[yellow]Warning:[/yellow] {warning}")


# --- worlds subcommands ---


@worlds_app.command("list")
def worlds_list_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """List installed FoundryVTT worlds."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        worlds = list_worlds(get_paths())
        if j:
            emit_json({"worlds": [w.model_dump() for w in worlds], "count": len(worlds)})
        else:
            if not worlds:
                console.print(
                    "[dim]No worlds installed.[/dim] Create one with: "
                    '[bold]foundryctl worlds create <id> --title "Campaign Title"[/bold]'
                )
                return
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
    j = is_json(ctx, json_output)
    with handle_errors(j):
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
            emit_json(res)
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
    j = is_json(ctx, json_output)
    with handle_errors(j):
        res = set_default_world(world_id, get_paths())
        res["ok"] = True
        if j:
            emit_json(res)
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
    j = is_json(ctx, json_output)
    with handle_errors(j):
        mods = list_modules(world_id=world, paths=get_paths())
        if j:
            emit_json({"modules": [m.model_dump() for m in mods], "count": len(mods)})
        else:
            if not mods:
                console.print(
                    "[dim]No modules installed.[/dim] Install one with: "
                    "[bold]foundryctl modules install <https-manifest-url>[/bold]"
                )
                return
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
    j = is_json(ctx, json_output)
    with handle_errors(j):
        res = install_package(manifest_url, "module", get_paths())
        res["ok"] = True
        if j:
            emit_json(res)
        else:
            console.print(f"[green]Installed module[/green] {res['id']} ({res['version'] or 'unversioned'}).")


@modules_app.command("update")
def modules_update_cmd(
    ctx: typer.Context,
    package_id: str | None = typer.Argument(None, help="Installed module ID to update (omit when using --all)."),
    update_all: bool = typer.Option(False, "--all", help="Check/update all installed modules."),
    check: bool = typer.Option(False, "--check", help="Dry-run: check remote manifests without modifying disk."),
    no_backup: bool = typer.Option(False, "--no-backup", help="Skip automatic pre-update safety backup."),
    force: bool = typer.Option(
        False,
        "--force",
        help="Bypass compatibility checks and reinstall even if already at the latest version.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Check for or install updates for one or all installed FoundryVTT modules."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        core_version, server_running = _resolve_live_core_context(cfg, paths)
        installed_systems = list_systems(paths)
        spinner_msg = "Checking module updates..." if check else "Updating FoundryVTT modules..."
        with maybe_spinner(spinner_msg, j):
            res = update_packages(
                "module",
                package_id=package_id,
                update_all=update_all,
                check_only=check,
                no_backup=no_backup,
                force=force,
                core_version=core_version,
                installed_systems=installed_systems,
                server_running=server_running,
                cfg=cfg,
                paths=paths,
            )
            if res.get("backup_id"):
                refresh_status(cfg, paths, probe_health=False)
        if j:
            emit_json(res)
        else:
            _render_package_update_human(res)
        if not res["ok"]:
            raise typer.Exit(code=DataError.exit_code)


@modules_app.command("remove")
def modules_remove_cmd(
    ctx: typer.Context,
    module_id: str = typer.Argument(..., help="Installed module ID to remove."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip destructive confirmation prompt."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Remove an installed FoundryVTT module."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        confirm_destructive(f"Remove module {module_id!r}?", yes=yes, json_mode=j)
        res = remove_package(module_id, "module", get_paths())
        res["ok"] = True
        if j:
            emit_json(res)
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
    j = is_json(ctx, json_output)
    with handle_errors(j):
        res = set_module_enabled(module_id, True, world_id=world, paths=get_paths())
        res["ok"] = True
        if j:
            emit_json(res)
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
    j = is_json(ctx, json_output)
    with handle_errors(j):
        res = set_module_enabled(module_id, False, world_id=world, paths=get_paths())
        res["ok"] = True
        if j:
            emit_json(res)
        else:
            console.print(res["message"])


# --- systems subcommands ---


@systems_app.command("list")
def systems_list_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """List installed FoundryVTT game systems."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        systems = list_systems(get_paths())
        if j:
            emit_json({"systems": [s.model_dump() for s in systems], "count": len(systems)})
        else:
            if not systems:
                console.print(
                    "[dim]No game systems installed.[/dim] Install one with: "
                    "[bold]foundryctl systems install <https-manifest-url>[/bold]"
                )
                return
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
    j = is_json(ctx, json_output)
    with handle_errors(j):
        res = install_package(manifest_url, "system", get_paths())
        res["ok"] = True
        if j:
            emit_json(res)
        else:
            console.print(f"[green]Installed system[/green] {res['id']} ({res['version'] or 'unversioned'}).")


@systems_app.command("update")
def systems_update_cmd(
    ctx: typer.Context,
    package_id: str | None = typer.Argument(None, help="Installed system ID to update (omit when using --all)."),
    update_all: bool = typer.Option(False, "--all", help="Check/update all installed game systems."),
    check: bool = typer.Option(False, "--check", help="Dry-run: check remote manifests without modifying disk."),
    no_backup: bool = typer.Option(False, "--no-backup", help="Skip automatic pre-update safety backup."),
    force: bool = typer.Option(
        False,
        "--force",
        help="Bypass compatibility checks and reinstall even if already at the latest version.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Check for or install updates for one or all installed FoundryVTT game systems."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        core_version, server_running = _resolve_live_core_context(cfg, paths)
        spinner_msg = "Checking system updates..." if check else "Updating FoundryVTT systems..."
        with maybe_spinner(spinner_msg, j):
            res = update_packages(
                "system",
                package_id=package_id,
                update_all=update_all,
                check_only=check,
                no_backup=no_backup,
                force=force,
                core_version=core_version,
                server_running=server_running,
                cfg=cfg,
                paths=paths,
            )
            if res.get("backup_id"):
                refresh_status(cfg, paths, probe_health=False)
        if j:
            emit_json(res)
        else:
            _render_package_update_human(res)
        if not res["ok"]:
            raise typer.Exit(code=DataError.exit_code)


@systems_app.command("remove")
def systems_remove_cmd(
    ctx: typer.Context,
    system_id: str = typer.Argument(..., help="Installed system ID to remove."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip destructive confirmation prompt."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Remove an installed FoundryVTT game system."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        confirm_destructive(f"Remove game system {system_id!r}?", yes=yes, json_mode=j)
        res = remove_package(system_id, "system", get_paths())
        res["ok"] = True
        if j:
            emit_json(res)
        else:
            console.print(f"[green]Removed system[/green] {res['id']}.")
