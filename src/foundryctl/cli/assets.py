"""Asset bandwidth audit and Cloudflare R2 offload CLI commands (`foundryctl assets`)."""

from __future__ import annotations

import json
import sys
from typing import Any

import typer
from pydantic import ValidationError
from rich.panel import Panel
from rich.table import Table

from foundryctl.assets import R2_CORS_POLICY, audit_assets, sync_assets_to_r2
from foundryctl.cli.common import (
    console,
    copy_to_clipboard,
    emit_json,
    format_bytes,
    handle_errors,
    is_interactive_tty,
    is_json,
    maybe_spinner,
)
from foundryctl.config import load_config, save_config
from foundryctl.errors import ConfigError, SecretError
from foundryctl.models import AppConfig
from foundryctl.paths import get_paths
from foundryctl.secrets import load_secrets, set_secret, unset_secret

assets_app = typer.Typer(
    help="Audit FoundryVTT media assets and offload media to Cloudflare R2.",
    no_args_is_help=True,
)


@assets_app.command("audit")
def assets_audit_cmd(
    ctx: typer.Context,
    min_mb: float = typer.Option(2.0, "--min-mb", min=0.0, help="Minimum media file size (MiB) to flag as oversized."),
    top: int = typer.Option(20, "--top", min=1, max=500, help="Maximum number of largest oversized files to list."),
    upload_mbps: float = typer.Option(10.0, "--upload-mbps", help="Assumed host upload bandwidth in Mbps for transfer estimates."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Scan FoundryVTT Data/ for heavy image, audio, and video assets that slow down remote player loads."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        report = audit_assets(paths, min_mb=min_mb, top=top, upload_mbps=upload_mbps)
        if j:
            emit_json({"ok": True, **report})
            return

        if not report["exists"]:
            console.print(f"[yellow]Data directory not found:[/yellow] {report['data_dir']}")
            return

        summary_lines = [
            f"Data directory: {report['data_dir']}",
            f"Total Data/:    {format_bytes(report['total_bytes'])} ({report['total_files']} files)",
            f"Total Media:    {format_bytes(report['media_bytes'])} ({report['media_files']} files)",
            f"Oversized (>={min_mb:g} MiB): {report['oversized_count']} files ({format_bytes(report['oversized_bytes'])}) @ {upload_mbps:g} Mbps upload",
        ]
        console.print(Panel.fit("\n".join(summary_lines), title="FoundryVTT Asset Bandwidth Audit", border_style="cyan"))

        if report["oversized_files"]:
            table = Table(title=f"Top {len(report['oversized_files'])} Oversized Media Assets")
            table.add_column("Path", style="bold")
            table.add_column("Category", style="cyan")
            table.add_column("Size", justify="right")
            table.add_column(f"Est. Load ({upload_mbps:g} Mbps)", justify="right")
            for item in report["oversized_files"]:
                table.add_row(
                    item["path"],
                    item["category"],
                    format_bytes(item["size_bytes"]),
                    f"{item['estimated_transfer_seconds']:.1f}s",
                )
            console.print(table)
        else:
            console.print(f"[green]No media assets >= {min_mb:g} MiB found.[/green]")

        tips_text = "\n".join(f"- {tip}" for tip in report["tips"])
        console.print(Panel.fit(tips_text, title="Optimization Tips", border_style="yellow"))


@assets_app.command("setup-r2")
def assets_setup_r2_cmd(
    ctx: typer.Context,
    account_id: str | None = typer.Option(
        None,
        "--account-id",
        help="Cloudflare Account ID (32-char hex from the Cloudflare R2 dashboard).",
    ),
    bucket: str | None = typer.Option(
        None,
        "--bucket",
        help="Cloudflare R2 bucket name (lowercase S3 bucket rules).",
    ),
    access_key_id: str | None = typer.Option(
        None,
        "--access-key-id",
        help="Cloudflare R2 S3 API Token Access Key ID.",
    ),
    secret_key_stdin: bool = typer.Option(
        False,
        "--secret-key-stdin",
        help="Read R2_SECRET_ACCESS_KEY non-interactively from stdin.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Guided setup for Cloudflare R2 free-tier S3 asset offload (mounts 0400 aws.json in FoundryVTT)."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        interactive = is_interactive_tty() and not j

        if not interactive and (
            account_id is None or bucket is None or access_key_id is None or not secret_key_stdin
        ):
            raise ConfigError(
                "Non-interactive `foundryctl assets setup-r2` requires "
                "`--account-id`, `--bucket`, `--access-key-id`, and `--secret-key-stdin`."
            )

        if interactive and (
            account_id is None or bucket is None or access_key_id is None or not secret_key_stdin
        ):
            console.print(
                Panel.fit(
                    "Cloudflare R2 Free-Tier Asset Offload Setup (10 GB storage, zero egress fees)\n"
                    "1. Open Cloudflare Dashboard -> R2 Object Storage -> Create Bucket (e.g. foundry-assets).\n"
                    "2. Copy your Account ID from the R2 overview sidebar.\n"
                    "3. Go to Manage R2 API Tokens -> Create API Token (Object Read & Write for your bucket).\n"
                    "4. Enter the Account ID, bucket name, Access Key ID, and Secret Access Key below.",
                    title="foundryctl assets setup-r2",
                    border_style="cyan",
                )
            )

        raw_account_id = (
            typer.prompt("Cloudflare Account ID", default=cfg.assets.r2_account_id or "")
            if account_id is None
            else account_id
        )
        raw_bucket = (
            typer.prompt("Cloudflare R2 Bucket Name", default=cfg.assets.r2_bucket or "")
            if bucket is None
            else bucket
        )
        raw_access_key = (
            typer.prompt("R2 Access Key ID")
            if access_key_id is None
            else access_key_id
        )
        raw_secret_key = (
            sys.stdin.read()
            if secret_key_stdin
            else typer.prompt("R2 Secret Access Key", hide_input=True)
        )

        clean_access_key = raw_access_key.strip()
        if not clean_access_key:
            raise SecretError("R2_ACCESS_KEY_ID cannot be empty.")
        if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in clean_access_key):
            raise SecretError("R2_ACCESS_KEY_ID must not contain whitespace or control characters.")

        clean_secret_key = raw_secret_key.strip()
        if not clean_secret_key:
            raise SecretError("R2_SECRET_ACCESS_KEY cannot be empty.")
        if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in clean_secret_key):
            raise SecretError("R2_SECRET_ACCESS_KEY must not contain whitespace or control characters.")

        # Pre-validate updated AppConfig BEFORE mutating secrets.env (do not pre-strip so control chars fail)
        updated_data = cfg.model_dump()
        updated_data["assets"]["r2_account_id"] = raw_account_id
        updated_data["assets"]["r2_bucket"] = raw_bucket
        try:
            updated_cfg = AppConfig.model_validate(updated_data)
        except ValidationError as exc:
            raise ConfigError(f"Invalid Cloudflare R2 configuration: {exc}") from exc
        if not updated_cfg.assets.r2_account_id or not updated_cfg.assets.r2_bucket:
            raise ConfigError(
                "Both Cloudflare Account ID (`--account-id`) and R2 Bucket Name (`--bucket`) must be non-empty."
            )

        existing_secrets = load_secrets(paths)
        prev_access_key = existing_secrets.get("R2_ACCESS_KEY_ID")
        prev_secret_key = existing_secrets.get("R2_SECRET_ACCESS_KEY")

        set_secret("R2_ACCESS_KEY_ID", clean_access_key, paths)
        try:
            set_secret("R2_SECRET_ACCESS_KEY", clean_secret_key, paths)
            save_config(updated_cfg, paths)
        except BaseException:
            try:
                if prev_access_key is not None:
                    set_secret("R2_ACCESS_KEY_ID", prev_access_key, paths)
                else:
                    unset_secret("R2_ACCESS_KEY_ID", paths)
                if prev_secret_key is not None:
                    set_secret("R2_SECRET_ACCESS_KEY", prev_secret_key, paths)
                else:
                    unset_secret("R2_SECRET_ACCESS_KEY", paths)
            except Exception:
                pass
            raise

        endpoint = f"https://{updated_cfg.assets.r2_account_id}.r2.cloudflarestorage.com"
        cors_json = json.dumps(R2_CORS_POLICY, indent=2)
        next_steps = [
            "Paste the CORS policy JSON into Cloudflare Dashboard -> R2 -> Bucket Settings -> CORS Policy.",
            "Preview and upload local assets: `foundryctl assets sync-r2 --dry-run` then `foundryctl assets sync-r2`.",
            "Restart FoundryVTT (`foundryctl restart`) to mount `/run/secrets/aws.json` (0400) via `FOUNDRY_AWS_CONFIG`.",
        ]

        result: dict[str, Any] = {
            "ok": True,
            "account_id": updated_cfg.assets.r2_account_id,
            "bucket": updated_cfg.assets.r2_bucket,
            "endpoint": endpoint,
            "secrets_stored": True,
            "cors_policy": R2_CORS_POLICY,
            "next_steps": next_steps,
        }
        if j:
            emit_json(result)
            return

        console.print(
            Panel.fit(
                f"Cloudflare R2 configured for bucket [bold green]{updated_cfg.assets.r2_bucket}[/bold green]\n"
                f"Endpoint: {endpoint}\n"
                f"Credentials stored securely in {paths.secrets_file} (0600).\n"
                f"Config updated in {paths.config_file}.",
                title="Cloudflare R2 Configured",
                border_style="green",
            )
        )
        console.print("[bold]Cloudflare R2 CORS Policy JSON:[/bold]")
        sys.stdout.write(cors_json + "\n")
        sys.stdout.flush()
        copied, _ = copy_to_clipboard(cors_json, best_effort=True)
        if copied:
            console.print("[dim](Copied CORS JSON to clipboard)[/dim]")
        console.print("[bold]Next steps:[/bold]")
        for idx, step in enumerate(next_steps, 1):
            console.print(f"  {idx}. {step}")


@assets_app.command("sync-r2")
def assets_sync_r2_cmd(
    ctx: typer.Context,
    subdir: str = typer.Option(
        "ddb-images",
        "--subdir",
        help="Relative subdirectory under Data/ to copy to Cloudflare R2 (default: ddb-images).",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview files that would be copied without uploading.",
    ),
    bwlimit: str | None = typer.Option(
        None,
        "--bwlimit",
        help="Optional rclone upload bandwidth cap (e.g. 10M, 500k).",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Copy a local FoundryVTT Data/<subdir> directory to Cloudflare R2 via rclone (never deletes bucket files)."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        secrets = load_secrets(paths)
        label = "Previewing Cloudflare R2 asset copy..." if dry_run else f"Copying Data/{subdir} to Cloudflare R2..."
        with maybe_spinner(label, j):
            result = sync_assets_to_r2(
                cfg,
                paths,
                secrets,
                subdir=subdir,
                dry_run=dry_run,
                bwlimit=bwlimit,
            )
        if j:
            emit_json(result)
            return

        mode_tag = " [DRY RUN]" if dry_run else ""
        lines = [
            f"Source:      {result['source']}",
            f"Destination: {result['destination']}",
            f"Endpoint:    {result['endpoint']}",
        ]
        if result["bwlimit"]:
            lines.append(f"BW Limit:    {result['bwlimit']}")
        if result["output"]:
            lines.append(f"Output:      {result['output']}")
        console.print(
            Panel.fit(
                "\n".join(lines),
                title=f"Cloudflare R2 Asset Copy{mode_tag}",
                border_style="green",
            )
        )
