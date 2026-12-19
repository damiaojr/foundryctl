"""Server lifecycle, status, health, doctor, URL, logs, version, upgrade, and tunnel commands."""

from __future__ import annotations

import re
import sys
from typing import Any

import typer
from pydantic import ValidationError
from rich.panel import Panel
from rich.table import Table

from foundryctl import __version__
from foundryctl.backups import create_backup, get_backup_meta
from foundryctl.cli.common import (
    check_active_users_guard,
    confirm_destructive,
    console,
    copy_to_clipboard,
    emit_json,
    handle_errors,
    is_interactive_tty,
    is_json,
    maybe_spinner,
    render_doctor_human,
    render_status_human,
    send_desktop_notification,
)
from foundryctl.config import load_config, save_config
from foundryctl.errors import BackupError, ConfigError, FoundryError, SecretError
from foundryctl.foundry_data import read_options
from foundryctl.models import SAFE_HOSTNAME_RE, AppConfig, _validate_image_ref
from foundryctl.paths import get_paths, stack_lock
from foundryctl.podman import (
    check_image_updates,
    get_container_logs,
    get_podman_version,
    get_server_status,
    probe_http_health,
    pull_images,
    restart_stack,
    restart_tunnel,
    start_stack,
    stop_stack,
    stream_container_logs,
    wait_for_stack_ready,
)
from foundryctl.secrets import load_secrets, set_secret, unset_secret
from foundryctl.status import read_cached_status, refresh_status, run_doctor
from foundryctl.watchdog import set_desired_state, stop_watchdog

tunnel_app = typer.Typer(help="Control the Cloudflare Tunnel sidecar container.", no_args_is_help=True)

_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")


def _extract_image_tag(image_ref: str) -> str | None:
    without_digest = image_ref.split("@", 1)[0]
    last_slash = without_digest.rfind("/")
    last_colon = without_digest.rfind(":")
    if last_colon > last_slash:
        return without_digest[last_colon + 1 :].strip()
    return None


def _strip_tag_and_digest(image_ref: str) -> str:
    without_digest = image_ref.split("@", 1)[0]
    last_slash = without_digest.rfind("/")
    last_colon = without_digest.rfind(":")
    if last_colon > last_slash:
        return without_digest[:last_colon]
    return without_digest


def _build_pinned_image_ref(current_image: str, digest_value: str) -> str:
    cleaned = digest_value.strip()
    if "@" in cleaned:
        repo_part, digest_part = cleaned.split("@", 1)
        normalized = f"{repo_part}@{digest_part.lower()}"
        try:
            return _validate_image_ref(normalized, "pinned image")
        except ValueError as exc:
            raise BackupError(f"Invalid recorded image digest reference {digest_value!r}: {exc}") from exc
    match = _DIGEST_RE.search(cleaned.lower())
    if not match:
        raise BackupError(f"Recorded image digest is not a valid sha256 digest: {digest_value!r}")
    base = _strip_tag_and_digest(current_image)
    try:
        return _validate_image_ref(f"{base}@{match.group(0)}", "pinned image")
    except ValueError as exc:
        raise BackupError(f"Invalid pinned image reference for {digest_value!r}: {exc}") from exc


def _detect_major_version_jump(current_version: str | None, target_image: str) -> str | None:
    if not current_version:
        return None
    cur_match = re.match(r"^[vV]?(\d+)", current_version.strip())
    if not cur_match:
        return None
    cur_major = int(cur_match.group(1))
    tag = _extract_image_tag(target_image)
    if not tag:
        return None
    tag_match = re.match(r"^[vV]?(\d+)(?:\.\d+)*$", tag)
    if not tag_match:
        return None
    target_major = int(tag_match.group(1))
    if target_major > cur_major:
        return (
            f"Major FoundryVTT version jump detected: current v{current_version} -> "
            f"target image tag {tag!r} (v{cur_major} -> v{target_major})."
        )
    return None


def start_cmd(
    ctx: typer.Context,
    no_wait: bool = typer.Option(False, "--no-wait", help="Return immediately without waiting for health/tunnel URL."),
    allow_unprotected: bool = typer.Option(
        False,
        "--allow-unprotected",
        help="Allow exposing FoundryVTT via public tunnel without FOUNDRY_ADMIN_KEY or Config/admin.txt.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Start the rootless Podman FoundryVTT server and Cloudflare Tunnel."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        with maybe_spinner("Starting FoundryVTT stack...", j):
            with stack_lock(paths):
                set_desired_state("running", paths)
                start_stack(cfg, paths, wait=False, allow_unprotected=allow_unprotected)
            if not no_wait:
                wait_for_stack_ready(cfg, paths)
            payload = refresh_status(cfg, paths, probe_health=True)
        if j:
            emit_json(payload.model_dump())
        else:
            render_status_human(payload)


def stop_cmd(
    ctx: typer.Context,
    yes: bool = typer.Option(False, "--yes", "-y", help="Proceed even if active players are connected."),
    keep_watchdog: bool = typer.Option(
        False,
        "--keep-watchdog",
        help="Keep any running background watchdog alive after stopping FoundryVTT.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Stop and remove the FoundryVTT Podman pod."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        check_active_users_guard(cfg, yes=yes, json_mode=j, action="stop")
        with stack_lock(paths):
            set_desired_state("stopped", paths)
            stop_stack(cfg, paths)
        if not keep_watchdog:
            try:
                stop_watchdog(cfg, paths)
            except Exception:
                pass
        payload = refresh_status(cfg, paths, probe_health=False)
        if j:
            emit_json(payload.model_dump())
        else:
            render_status_human(payload)


def restart_cmd(
    ctx: typer.Context,
    no_wait: bool = typer.Option(False, "--no-wait", help="Return immediately without waiting for health/tunnel URL."),
    allow_unprotected: bool = typer.Option(
        False,
        "--allow-unprotected",
        help="Allow exposing FoundryVTT via public tunnel without FOUNDRY_ADMIN_KEY or Config/admin.txt.",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Proceed even if active players are connected."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Restart the FoundryVTT Podman pod and Cloudflare Tunnel."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        check_active_users_guard(cfg, yes=yes, json_mode=j, action="restart")
        with maybe_spinner("Restarting FoundryVTT stack...", j):
            with stack_lock(paths):
                set_desired_state("running", paths)
                restart_stack(cfg, paths, wait=False, allow_unprotected=allow_unprotected)
            if not no_wait:
                wait_for_stack_ready(cfg, paths)
            payload = refresh_status(cfg, paths, probe_health=True)
        if j:
            emit_json(payload.model_dump())
        else:
            render_status_human(payload)


def status_cmd(
    ctx: typer.Context,
    state_only: bool = typer.Option(False, "--state-only", help="Read cached state.json without probing Podman."),
    refresh: bool = typer.Option(True, "--refresh/--no-refresh", help="Probe live Podman/HTTP state and update state.json."),
    notify: bool = typer.Option(False, "--notify", help="Send a concise desktop notification summarizing server status."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show FoundryVTT, tunnel, watchdog, agent, and backup status."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        if state_only or not refresh:
            payload = read_cached_status(cfg, paths)
        else:
            payload = refresh_status(cfg, paths, probe_health=True, write_state=True)
        if notify:
            parts: list[str] = []
            if payload.server.active_world:
                parts.append(f"World: {payload.server.active_world}")
            if payload.server.active_users is not None:
                parts.append(f"Users: {payload.server.active_users}")
            active_url = payload.tunnel.public_url or payload.server.local_url
            if active_url:
                parts.append(active_url)
            urgency = "critical" if payload.overall == "error" else "normal"
            send_desktop_notification(
                f"FoundryVTT: {payload.overall.upper()}",
                " | ".join(parts) or f"Server is {payload.server.state}",
                urgency=urgency,
            )
        if j:
            emit_json(payload.model_dump())
        else:
            render_status_human(payload)


def health_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Probe FoundryVTT's local /api/status HTTP endpoint."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        probe = probe_http_health(cfg.server.host, cfg.server.port)
        result = {
            "healthy": probe.healthy,
            "url": f"http://{cfg.server.host}:{cfg.server.port}/api/status",
            "http_status": probe.http_status,
            "active": probe.active,
            "version": probe.version,
            "world": probe.world,
            "system": probe.system,
            "users": probe.users,
            "error": probe.error,
        }
        if j:
            emit_json(result)
        else:
            state_str = "[green]HEALTHY[/green]" if probe.healthy else "[red]UNHEALTHY[/red]"
            console.print(f"{state_str} {result['url']} (world={probe.world}, version={probe.version})")
        if not probe.healthy:
            raise typer.Exit(code=1)


def doctor_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Run non-destructive configuration, Podman, secrets, and environment checks."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        report = run_doctor(paths=paths)
        if j:
            emit_json(report.model_dump())
        else:
            render_doctor_human(report)
        if not report.ok:
            raise typer.Exit(code=1)


def url_cmd(
    ctx: typer.Context,
    copy: bool = typer.Option(False, "--copy", help="Copy URL to clipboard via wl-copy or xclip."),
    local: bool = typer.Option(False, "--local", help="Return local loopback URL instead of public tunnel URL."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Print (or copy) the public Cloudflare Tunnel URL or local URL."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        payload = refresh_status(cfg, paths, probe_health=False)
        selected = payload.server.local_url if local else (payload.tunnel.public_url or payload.server.local_url)
        copied = False
        if copy:
            copied, _ = copy_to_clipboard(selected, best_effort=False)
        result = {
            "url": selected,
            "public_url": payload.tunnel.public_url,
            "local_url": payload.server.local_url,
            "copied": copied,
        }
        if j:
            emit_json(result)
        else:
            typer.echo(selected)


def logs_cmd(
    ctx: typer.Context,
    service: str = typer.Option("server", "--service", "-s", help="Service logs to view: server or tunnel."),
    tail: int = typer.Option(100, "--tail", "-n", min=1, max=5000, help="Number of log lines."),
    follow: bool = typer.Option(False, "--follow", "-f", help="Stream live logs continuously (incompatible with --json)."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show or stream redacted logs for the FoundryVTT server or Cloudflare Tunnel container."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        secrets = load_secrets(paths)
        if service == "server":
            container = cfg.server.container_name
        elif service == "tunnel":
            container = cfg.server.tunnel_container_name
        else:
            raise FoundryError(f"Unknown service {service!r}. Use 'server' or 'tunnel'.", code="invalid_argument")

        if follow:
            if j:
                raise FoundryError("`--follow` cannot be combined with `--json`.", code="invalid_argument")
            rc = stream_container_logs(
                container,
                tail=tail,
                secrets=secrets,
                write_fn=lambda line: typer.echo(line, nl=False),
            )
            if rc != 0:
                raise typer.Exit(code=rc)
            return

        log_text = get_container_logs(container, tail=tail, secrets=secrets)
        if j:
            emit_json({"service": service, "container": container, "tail": tail, "logs": log_text})
        else:
            typer.echo(log_text)


def version_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show foundryctl, Python, and Podman versions."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        info = {
            "foundryctl": __version__,
            "python": sys.version.split()[0],
            "podman": get_podman_version(),
        }
        if j:
            emit_json(info)
        else:
            console.print(f"foundryctl {info['foundryctl']} (Python {info['python']}, {info['podman'] or 'podman unavailable'})")


def upgrade_cmd(
    ctx: typer.Context,
    check: bool = typer.Option(False, "--check", help="Check current vs remote image digests without pulling."),
    rollback: str | None = typer.Option(
        None,
        "--rollback",
        help="Pin server/tunnel images in config.toml to the digests recorded in a backup ID.",
    ),
    no_backup: bool = typer.Option(False, "--no-backup", help="Skip automatic pre-upgrade backup."),
    no_restart: bool = typer.Option(False, "--no-restart", help="Pull images without restarting a running server."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompts for active players or major upgrades."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Check, apply, or roll back container image upgrades with safe cold pre-upgrade backups."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        if check and rollback:
            raise FoundryError("Specify either `--check` or `--rollback`, not both.", code="invalid_argument")

        paths = get_paths()
        cfg = load_config(paths)

        # --- Rollback mode ---
        if rollback:
            meta = get_backup_meta(rollback, paths)
            if not meta.image_digests:
                raise BackupError(
                    f"Backup {meta.id!r} has no recorded image_digests; cannot roll back container images."
                )
            updated_images: dict[str, str] = {}
            if "server" in meta.image_digests:
                pinned_server = _build_pinned_image_ref(cfg.server.image, meta.image_digests["server"])
                cfg.server.image = pinned_server
                updated_images["server"] = pinned_server
            if "tunnel" in meta.image_digests:
                pinned_tunnel = _build_pinned_image_ref(cfg.tunnel.image, meta.image_digests["tunnel"])
                cfg.tunnel.image = pinned_tunnel
                updated_images["tunnel"] = pinned_tunnel
            if not updated_images:
                raise BackupError(f"Backup {meta.id!r} image_digests contained no recognized server/tunnel entries.")

            save_config(cfg, paths)
            instructions = [
                "foundryctl stop --yes",
                f"foundryctl backup restore {meta.id} --yes",
                "foundryctl start",
            ]
            result: dict[str, Any] = {
                "ok": True,
                "rollback_backup_id": meta.id,
                "updated_images": updated_images,
                "instructions": instructions,
            }
            if j:
                emit_json(result)
            else:
                lines = [f"Pinned container images from backup [bold cyan]{meta.id}[/bold cyan]:"]
                for role, ref in updated_images.items():
                    lines.append(f"  {role}.image = {ref}")
                lines.append("\nNext steps to complete rollback:")
                for idx, step in enumerate(instructions, 1):
                    lines.append(f"  {idx}. {step}")
                console.print(Panel.fit("\n".join(lines), title="Upgrade Rollback Prepared", border_style="yellow"))
            return

        # Resolve current Foundry version for major-jump detection
        srv = get_server_status(cfg, probe_health=True)
        was_running = srv.state in {"running", "starting"}
        current_version = srv.foundry_version
        if not current_version:
            current_version = read_cached_status(cfg, paths).server.foundry_version
        if not current_version:
            try:
                opt_ver = read_options(paths).get("version")
                if opt_ver:
                    current_version = str(opt_ver).strip()
            except Exception:
                pass
        major_jump_warning = _detect_major_version_jump(current_version, cfg.server.image)

        # --- Check-only mode ---
        if check:
            with maybe_spinner("Checking remote container image digests...", j):
                chk = check_image_updates(cfg, include_tunnel=True)
            warnings = [major_jump_warning] if major_jump_warning else []
            check_result = {
                "ok": True,
                "check_only": True,
                "images": chk["images"],
                "update_available": chk["update_available"],
                "warnings": warnings,
            }
            if j:
                emit_json(check_result)
            else:
                table = Table(title="Container Image Update Check")
                table.add_column("Component", style="bold cyan")
                table.add_column("Image")
                table.add_column("Local Digest")
                table.add_column("Remote Digest")
                table.add_column("Status")
                for role, info in chk["images"].items():
                    upd = info["update_available"]
                    if upd is True:
                        st = "[yellow]update available[/yellow]"
                    elif upd is False:
                        st = "[green]up to date[/green]"
                    else:
                        st = "[dim]unknown[/dim]"
                    local_short = (info.get("local_sha256") or "")[:19] or "-"
                    remote_short = (info.get("remote_digest") or "")[:19] or "-"
                    table.add_row(role, info["image"], local_short, remote_short, st)
                console.print(table)
                for w in warnings:
                    console.print(f"[yellow]Warning:[/yellow] {w}")
            return

        # --- Apply upgrade ---
        warnings_list: list[str] = []
        if major_jump_warning:
            warnings_list.append(major_jump_warning)
            confirm_destructive(
                f"{major_jump_warning} Continue with upgrade?",
                yes=yes,
                json_mode=j,
                error_code="major_upgrade_confirmation_required",
            )

        if was_running:
            warnings_list.append(
                "FoundryVTT server is currently running; it will be stopped for a consistent pre-upgrade backup and restarted."
                if not no_restart
                else "FoundryVTT server is running while pulling images (--no-restart set); restart manually to apply."
            )
            if not no_restart:
                check_active_users_guard(cfg, yes=yes, json_mode=j, action="upgrade")

        with maybe_spinner("Upgrading FoundryVTT container images...", j):
            with stack_lock(paths):
                pre_backup_id: str | None = None
                restarted = False
                stopped_for_upgrade = False

                if was_running and not no_restart:
                    set_desired_state("stopped", paths)
                    stop_stack(cfg, paths)
                    stopped_for_upgrade = True

                try:
                    if not no_backup:
                        meta, _ = create_backup(
                            cfg,
                            paths,
                            label="pre-upgrade",
                            prune=True,
                            quiesce=False,
                            _lock_held=True,
                        )
                        pre_backup_id = meta.id
                        warnings_list.extend(meta.warnings)

                    pulled = pull_images(cfg, include_tunnel=True)

                    if stopped_for_upgrade:
                        stopped_for_upgrade = False
                        set_desired_state("running", paths)
                        start_stack(cfg, paths, wait=False, allow_unprotected=True)
                        restarted = True
                except BaseException:
                    if stopped_for_upgrade:
                        try:
                            set_desired_state("running", paths)
                            start_stack(cfg, paths, wait=False, allow_unprotected=True)
                        except Exception:
                            pass
                    raise

            if restarted:
                wait_for_stack_ready(cfg, paths)
            payload = refresh_status(cfg, paths, probe_health=True)

        upgrade_result = {
            "ok": True,
            "pre_upgrade_backup_id": pre_backup_id,
            "pulled": pulled["pulled"],
            "restarted": restarted,
            "overall": payload.overall,
            "warnings": warnings_list,
        }
        if j:
            emit_json(upgrade_result)
        else:
            console.print(
                f"[green]Upgrade complete.[/green] Pulled: {', '.join(pulled['pulled'])} | restarted={restarted}"
            )
            if pre_backup_id:
                console.print(f"Pre-upgrade safety backup: {pre_backup_id}")
            for w in warnings_list:
                console.print(f"[yellow]Warning:[/yellow] {w}")


@tunnel_app.command("restart")
def tunnel_restart_cmd(
    ctx: typer.Context,
    no_wait: bool = typer.Option(False, "--no-wait", help="Return immediately without waiting for tunnel readiness."),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Restart only the Cloudflare Tunnel container without restarting FoundryVTT."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        secrets = load_secrets(paths)
        with maybe_spinner("Restarting Cloudflare Tunnel...", j):
            tun = restart_tunnel(cfg, paths, secrets, wait=not no_wait)
            payload = refresh_status(cfg, paths, probe_health=True)
        result = {
            "ok": True,
            "tunnel": tun.model_dump(),
            "overall": payload.overall,
        }
        if j:
            emit_json(result)
        else:
            url_str = f" | {tun.public_url}" if tun.public_url else ""
            err_str = f" | error={tun.error}" if tun.error else ""
            console.print(f"[green]Tunnel restarted[/green] (mode={tun.mode}, state={tun.state}{url_str}{err_str}).")


@tunnel_app.command("setup-named")
def tunnel_setup_named_cmd(
    ctx: typer.Context,
    hostname: str | None = typer.Option(
        None,
        "--hostname",
        help="Public FQDN routed to FoundryVTT (e.g. vtt.example.com).",
    ),
    token_stdin: bool = typer.Option(
        False,
        "--token-stdin",
        help="Read CLOUDFLARE_TUNNEL_TOKEN non-interactively from stdin.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Guided setup for a permanent Cloudflare Zero Trust Named Tunnel."""
    j = is_json(ctx, json_output)
    with handle_errors(j):
        paths = get_paths()
        cfg = load_config(paths)
        interactive = is_interactive_tty() and not j

        if not interactive and (hostname is None or not token_stdin):
            raise ConfigError(
                "Non-interactive `foundryctl tunnel setup-named` requires both "
                "`--hostname <fqdn>` and `--token-stdin`."
            )

        if interactive and (hostname is None or not token_stdin):
            console.print(
                Panel.fit(
                    "Cloudflare Zero Trust Named Tunnel Setup\n"
                    "1. Open Cloudflare Zero Trust Dashboard -> Networks -> Tunnels -> Create a tunnel (Cloudflared).\n"
                    "2. Copy the tunnel connector token (the long value after `--token`).\n"
                    f"3. Under Public Hostname, route your FQDN (e.g. vtt.example.com) to http://127.0.0.1:{cfg.server.port}.\n"
                    "4. Enter the public hostname and connector token below.",
                    title="foundryctl tunnel setup-named",
                    border_style="cyan",
                )
            )

        if hostname is None:
            raw_hostname = typer.prompt(
                "Public hostname (FQDN, e.g. vtt.example.com)",
                default=cfg.tunnel.hostname or "",
            )
        else:
            raw_hostname = hostname

        clean_hostname = raw_hostname.strip().removeprefix("https://").removeprefix("http://").rstrip("/")
        if (
            not clean_hostname
            or clean_hostname.startswith("-")
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in clean_hostname)
            or not SAFE_HOSTNAME_RE.match(clean_hostname)
        ):
            raise ConfigError(
                f"Invalid hostname {raw_hostname!r}: must be a valid public FQDN (e.g. vtt.example.com)."
            )

        if token_stdin:
            raw_token = sys.stdin.read()
        else:
            raw_token = typer.prompt("Cloudflare Tunnel token", hide_input=True)

        clean_token = raw_token.strip()
        if not clean_token:
            raise SecretError("CLOUDFLARE_TUNNEL_TOKEN cannot be empty.")
        if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in clean_token):
            raise SecretError("CLOUDFLARE_TUNNEL_TOKEN must not contain whitespace or control characters.")

        # Validate updated AppConfig BEFORE mutating secrets.env
        updated_data = cfg.model_dump()
        updated_data["tunnel"]["mode"] = "named"
        updated_data["tunnel"]["hostname"] = clean_hostname
        try:
            updated_cfg = AppConfig.model_validate(updated_data)
        except ValidationError as exc:
            raise ConfigError(f"Invalid named tunnel configuration: {exc}") from exc

        prev_token = load_secrets(paths).get("CLOUDFLARE_TUNNEL_TOKEN")
        set_secret("CLOUDFLARE_TUNNEL_TOKEN", clean_token, paths)
        try:
            save_config(updated_cfg, paths)
        except BaseException:
            try:
                if prev_token is not None:
                    set_secret("CLOUDFLARE_TUNNEL_TOKEN", prev_token, paths)
                else:
                    unset_secret("CLOUDFLARE_TUNNEL_TOKEN", paths)
            except Exception:
                pass
            raise

        report = run_doctor(updated_cfg, paths)

        public_url = f"https://{clean_hostname}"
        next_steps = [
            f"Confirm your Cloudflare Public Hostname routes {public_url} -> http://127.0.0.1:{updated_cfg.server.port}.",
            "Run `foundryctl restart` (or `foundryctl start`) to activate the named tunnel.",
            "Run `foundryctl session check` to verify external HTTPS and WebSocket reachability.",
        ]
        result: dict[str, Any] = {
            "ok": True,
            "mode": "named",
            "hostname": clean_hostname,
            "public_url": public_url,
            "token_stored": True,
            "doctor": report.model_dump(),
            "next_steps": next_steps,
        }
        if j:
            emit_json(result)
        else:
            console.print(
                Panel.fit(
                    f"Named tunnel configured for [bold green]{public_url}[/bold green]\n"
                    f"Token stored securely in {paths.secrets_file} (0600).\n"
                    f"Config updated in {paths.config_file}.",
                    title="Named Tunnel Configured",
                    border_style="green",
                )
            )
            render_doctor_human(report)
            console.print("[bold]Next steps:[/bold]")
            for idx, step in enumerate(next_steps, 1):
                console.print(f"  {idx}. {step}")
