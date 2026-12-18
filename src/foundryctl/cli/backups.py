"""Backup creation, listing, and validated restore subcommands."""

from __future__ import annotations

import typer
from rich.table import Table

from foundryctl.backups import create_backup, list_backups, restore_backup
from foundryctl.cli.common import (
    confirm_destructive,
    console,
    emit_json,
    format_bytes,
    handle_errors,
    is_json,
    maybe_spinner,
)
from foundryctl.config import load_config
from foundryctl.errors import BackupError
from foundryctl.paths import get_paths, stack_lock
from foundryctl.podman import get_server_status, stop_stack
from foundryctl.status import refresh_status
from foundryctl.watchdog import set_desired_state

backup_app = typer.Typer(help="Create, list, and restore FoundryVTT data snapshots.", no_args_is_help=True)


@backup_app.command("create")
def backup_create_cmd(
    ctx: typer.Context,
    label: str | None = typer.Option(None, "--label", "-l", help="Optional label slug (e.g. pre-session)."),
    no_prune: bool = typer.Option(False, "--no-prune", help="Skip retention pruning."),
    quiesce: bool = typer.Option(
        False,
        "--quiesce",
        help="Stop FoundryVTT before snapshotting and restart afterwards for LevelDB consistency.",
    ),
    pin: bool = typer.Option(False, "--pin", help="Pin backup so automatic retention pruning skips it."),
    compression: str | None = typer.Option(
        None,
        "--compression",
        help="Archive compression format: gzip or zstd (defaults to config backup.compression).",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Create a timestamped tar.gz or tar.zst backup of FoundryVTT data."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        if compression is not None and compression not in {"gzip", "zstd"}:
            raise BackupError(f"Unsupported --compression {compression!r}. Use 'gzip' or 'zstd'.")
        paths = get_paths()
        cfg = load_config(paths)
        with maybe_spinner("Creating FoundryVTT backup...", j):
            meta, pruned = create_backup(
                cfg,
                paths,
                label=label,
                prune=not no_prune,
                quiesce=quiesce,
                pin=pin,
                compression=compression,  # type: ignore[arg-type]
            )
            refresh_status(cfg, paths, probe_health=False)
        result = {"ok": True, "backup": meta.model_dump(), "pruned": pruned, "warnings": meta.warnings}
        if j:
            emit_json(result)
        else:
            console.print(
                f"[green]Created backup[/green] {meta.id} "
                f"({format_bytes(meta.size_bytes)}, sha256={meta.sha256[:12]}...)"
            )
            for warning in meta.warnings:
                console.print(f"[yellow]Warning:[/yellow] {warning}")


@backup_app.command("list")
def backup_list_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """List available FoundryVTT backups."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        items = list_backups(get_paths())
        if j:
            emit_json({"backups": [m.model_dump() for m in items], "count": len(items)})
        else:
            if not items:
                console.print(
                    "[dim]No backups found.[/dim] Create one with: "
                    "[bold]foundryctl backup create --label pre-session[/bold]"
                )
                return
            table = Table(title="FoundryVTT Backups")
            table.add_column("ID", style="bold cyan")
            table.add_column("Created At")
            table.add_column("Label")
            table.add_column("Size", justify="right")
            table.add_column("Pinned")
            table.add_column("SHA-256")
            for m in items:
                table.add_row(
                    m.id,
                    m.created_at,
                    m.label or "",
                    format_bytes(m.size_bytes),
                    "[green]yes[/green]" if m.pinned else "",
                    m.sha256[:12],
                )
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
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip destructive confirmation prompt."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Verify SHA-256 + archive safety and restore a FoundryVTT backup."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        confirm_destructive(
            f"Restore backup {backup_id!r}? This will overwrite current FoundryVTT data.",
            yes=yes,
            json_mode=j,
        )
        paths = get_paths()
        cfg = load_config(paths)
        with maybe_spinner(f"Restoring backup {backup_id}...", j):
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
            emit_json(res)
        else:
            console.print(f"[green]Restored backup[/green] {res['restored_id']} ({res['entries_extracted']} entries).")
