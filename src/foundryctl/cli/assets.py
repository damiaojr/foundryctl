"""Asset bandwidth audit CLI commands (`foundryctl assets audit`)."""

from __future__ import annotations

import typer
from rich.panel import Panel
from rich.table import Table

from foundryctl.assets import audit_assets
from foundryctl.cli.common import console, emit_json, format_bytes, handle_errors, is_json
from foundryctl.paths import get_paths

assets_app = typer.Typer(help="Audit FoundryVTT media assets and upload bandwidth impact.", no_args_is_help=True)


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
