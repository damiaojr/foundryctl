"""Backup creation, listing, verification, restic initialization, and validated restore subcommands."""

from __future__ import annotations

from typing import Literal

import typer
from pydantic import ValidationError
from rich.table import Table

from foundryctl.backups import create_backup, list_backups, restore_backup, verify_backup
from foundryctl.cli.common import (
    confirm_destructive,
    console,
    emit_json,
    err_console,
    format_bytes,
    handle_errors,
    is_json,
    maybe_spinner,
)
from foundryctl.config import load_config, save_config
from foundryctl.errors import BackupError, ConfigError
from foundryctl.models import AppConfig
from foundryctl.paths import get_paths, stack_lock
from foundryctl.podman import get_server_status, stop_stack
from foundryctl.restic_backend import (
    restic_backup,
    restic_check,
    restic_init,
    restic_prune,
    restic_restore,
    restic_snapshots,
)
from foundryctl.secrets import load_secrets
from foundryctl.status import refresh_status
from foundryctl.watchdog import set_desired_state

backup_app = typer.Typer(help="Create, list, verify, and restore FoundryVTT data snapshots.", no_args_is_help=True)


def _resolve_backend(cfg: AppConfig, backend: str | None) -> Literal["tar", "restic"]:
    if backend is None:
        return cfg.backup.backend
    normalized = backend.strip().lower()
    if normalized == "tar":
        return "tar"
    if normalized == "restic":
        return "restic"
    raise BackupError(f"Unsupported --backend {backend!r}. Use 'tar' or 'restic'.")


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
        help="Archive compression format for tar backend: gzip or zstd (defaults to config backup.compression).",
    ),
    world_only: bool = typer.Option(
        False,
        "--world-only",
        help="Fast backup of Config/ and Data/worlds/ only (skips modules, systems, and static assets).",
    ),
    backend: str | None = typer.Option(
        None,
        "--backend",
        help="Backup backend override: tar or restic (defaults to config backup.backend).",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Create a FoundryVTT backup using the tar or restic backend."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        chosen_backend = _resolve_backend(cfg, backend)
        if chosen_backend == "tar" and compression is not None and compression not in {"gzip", "zstd"}:
            raise BackupError(f"Unsupported --compression {compression!r}. Use 'gzip' or 'zstd'.")

        with maybe_spinner(f"Creating FoundryVTT {chosen_backend} backup...", j):
            if chosen_backend == "restic":
                secrets = load_secrets(paths)
                meta = restic_backup(
                    cfg,
                    paths,
                    secrets,
                    label=label,
                    pin=pin,
                    world_only=world_only,
                    quiesce=quiesce,
                )
                pruned = restic_prune(cfg, paths, secrets) if not no_prune else []
            else:
                meta, pruned = create_backup(
                    cfg,
                    paths,
                    label=label,
                    prune=not no_prune,
                    quiesce=quiesce,
                    pin=pin,
                    compression=compression,  # type: ignore[arg-type]
                    world_only=world_only,
                )
            refresh_status(cfg, paths, probe_health=False)
        result = {"ok": True, "backup": meta.model_dump(), "pruned": pruned, "warnings": meta.warnings}
        if j:
            emit_json(result)
        else:
            detail_parts = [format_bytes(meta.size_bytes), f"scope={meta.scope}", f"backend={meta.backend}"]
            if meta.sha256:
                detail_parts.append(f"sha256={meta.sha256[:12]}...")
            console.print(f"[green]Created backup[/green] {meta.id} ({', '.join(detail_parts)})")
            for warning in meta.warnings:
                console.print(f"[yellow]Warning:[/yellow] {warning}")


@backup_app.command("list")
def backup_list_cmd(
    ctx: typer.Context,
    backend: str | None = typer.Option(
        None,
        "--backend",
        help="Backup backend override: tar or restic (defaults to config backup.backend).",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """List available FoundryVTT backups."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        chosen_backend = _resolve_backend(cfg, backend)
        if chosen_backend == "restic":
            items = restic_snapshots(cfg, paths, load_secrets(paths))
        else:
            items = list_backups(paths)
        if j:
            emit_json({"backups": [m.model_dump() for m in items], "count": len(items), "backend": chosen_backend})
        else:
            if not items:
                console.print(
                    "[dim]No backups found.[/dim] Create one with: "
                    "[bold]foundryctl backup create --label pre-session[/bold]"
                )
                return
            table = Table(title=f"FoundryVTT Backups ({chosen_backend})")
            table.add_column("ID", style="bold cyan")
            table.add_column("Created At")
            table.add_column("Label")
            table.add_column("Scope")
            table.add_column("Size", justify="right")
            table.add_column("Pinned")
            table.add_column("SHA-256")
            for m in items:
                table.add_row(
                    m.id,
                    m.created_at,
                    m.label or "",
                    m.scope,
                    format_bytes(m.size_bytes),
                    "[green]yes[/green]" if m.pinned else "",
                    m.sha256[:12] if m.sha256 else "-",
                )
            console.print(table)


@backup_app.command("verify")
def backup_verify_cmd(
    ctx: typer.Context,
    backup_id: str = typer.Argument(..., help="Backup ID (tar) or snapshot ID (restic) to verify."),
    backend: str | None = typer.Option(
        None,
        "--backend",
        help="Backup backend override: tar or restic (defaults to config backup.backend).",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Verify backup integrity (SHA-256 + archive safety for tar; `restic check` + snapshot lookup for restic)."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        chosen_backend = _resolve_backend(cfg, backend)
        with maybe_spinner(f"Verifying {chosen_backend} backup {backup_id}...", j):
            if chosen_backend == "restic":
                res = restic_check(cfg, paths, load_secrets(paths), snapshot_id=backup_id)
            else:
                res = verify_backup(backup_id, cfg, paths, backend="tar")
        if j:
            emit_json(res)
        else:
            if res["ok"]:
                if chosen_backend == "restic":
                    console.print(f"[green]Verified restic snapshot[/green] {res['backup_id']} (repository OK).")
                else:
                    worlds = ", ".join(res["worlds_found"]) if res["worlds_found"] else "none"
                    console.print(
                        f"[green]Verified backup[/green] {res['backup_id']} "
                        f"({format_bytes(res['size_bytes'])}, {res['members_count']} members, "
                        f"config={'yes' if res['has_config'] else 'no'}, worlds={worlds})"
                    )
            else:
                err_console.print(f"[red]Backup verification failed[/red] for {backup_id}:")
                for err in res.get("errors", []):
                    err_console.print(f"  [red]- {err}[/red]")
        if not res["ok"]:
            raise typer.Exit(code=BackupError.exit_code)


@backup_app.command("restic-init")
def backup_restic_init_cmd(
    ctx: typer.Context,
    repo: str | None = typer.Option(
        None,
        "--repo",
        help="Restic repository path or URI (e.g. /path/to/repo, s3:..., b2:..., rclone:...). Saved to config.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Initialize a restic backup repository and optionally save backup.restic_repository to config.toml."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        config_saved = False
        target_cfg = cfg
        if repo is not None:
            data = cfg.model_dump()
            data["backup"]["restic_repository"] = repo
            try:
                target_cfg = AppConfig.model_validate(data)
            except ValidationError as exc:
                raise ConfigError(f"Invalid value for backup.restic_repository: {exc}") from exc

        secrets = load_secrets(paths)
        with maybe_spinner("Initializing restic repository...", j):
            res = restic_init(target_cfg, paths, secrets, repository=target_cfg.backup.restic_repository)
            if repo is not None:
                save_config(target_cfg, paths)
                config_saved = True
        res["config_saved"] = config_saved
        if j:
            emit_json(res)
        else:
            status_word = "already initialized" if res["already_initialized"] else "initialized"
            console.print(f"[green]Restic repository {status_word}:[/green] {res['repository']}")
            if config_saved:
                console.print("[dim]Saved backup.restic_repository to config.toml.[/dim]")


@backup_app.command("restore")
def backup_restore_cmd(
    ctx: typer.Context,
    backup_id: str = typer.Argument(..., help="Backup ID (tar) or snapshot ID (restic) to restore."),
    no_pre_backup: bool = typer.Option(False, "--no-pre-backup", help="Skip automatic pre-restore safety backup."),
    stop_server: bool = typer.Option(True, "--stop-server/--no-stop-server", help="Stop FoundryVTT before restoring."),
    allow_unverified: bool = typer.Option(
        False,
        "--allow-unverified",
        help="Allow restoring a tar archive that is missing its .json SHA-256 verification sidecar.",
    ),
    backend: str | None = typer.Option(
        None,
        "--backend",
        help="Backup backend override: tar or restic (defaults to config backup.backend).",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip destructive confirmation prompt."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Verify integrity + archive safety and atomically restore a FoundryVTT backup."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        confirm_destructive(
            f"Restore backup {backup_id!r}? This will overwrite current FoundryVTT data.",
            yes=yes,
            json_mode=j,
        )
        paths = get_paths()
        cfg = load_config(paths)
        chosen_backend = _resolve_backend(cfg, backend)
        with maybe_spinner(f"Restoring {chosen_backend} backup {backup_id}...", j):
            with stack_lock(paths):
                stopped_server = False
                if stop_server:
                    set_desired_state("stopped", paths)
                    if get_server_status(cfg, probe_health=False).state in {"running", "starting"}:
                        stop_stack(cfg, paths)
                        stopped_server = True
                if chosen_backend == "restic":
                    res = restic_restore(
                        cfg,
                        paths,
                        load_secrets(paths),
                        backup_id,
                        no_pre_backup=no_pre_backup,
                    )
                else:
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
            console.print(
                f"[green]Restored backup[/green] {res['restored_id']} "
                f"({res['entries_extracted']} entries, scope={res.get('scope', 'full')}, backend={chosen_backend})."
            )
