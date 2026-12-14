---
name: foundryctl
description: Operate, monitor, back up, restore, and troubleshoot a local rootless Podman FoundryVTT server and Cloudflare Tunnel using the `foundryctl` CLI. Use when managing FoundryVTT, checking server/tunnel URLs, managing worlds/modules/systems, running backups, or diagnosing server/watchdog incidents.
---

# `foundryctl` — FoundryVTT Operator Skill

You are assisting a Dungeon Master running **FoundryVTT** locally on Linux/Omarchy via rootless Podman (`felddy/foundryvtt`) and Cloudflare Tunnel (`cloudflared`), controlled through `foundryctl`.

## Core Operating Principles

1. **Always inspect before acting**: Start with `foundryctl status --json` and `foundryctl doctor --json`.
2. **Use `--json` for structured reasoning**: Every `foundryctl` subcommand supports `--json` and returns deterministic JSON with clean exit codes (`0` = ok, non-zero = error JSON).
3. **Protect secrets strictly**:
   - NEVER read, print, echo, or commit `~/.config/foundryctl/secrets.env`.
   - Use `foundryctl secrets status --json` to check whether credentials/tokens are configured (it returns booleans only).
   - To guide the DM to configure secrets, tell them to run `foundryctl secrets set <KEY>` interactively (or via stdin/`--from-env`).
4. **Backup before risky changes**: Before upgrades (`foundryctl upgrade`), restores (`foundryctl backup restore`), or major module/system changes, ensure a fresh backup exists (`foundryctl backup create --label pre-change --json`).
5. **Respect Foundry v11+ LevelDB**: Never directly edit files inside `Data/worlds/<id>/data/settings/` (LevelDB). Use `foundryctl worlds`, `foundryctl modules`, and `foundryctl systems` commands, and direct the DM to Foundry's in-app **Manage Modules** UI when LevelDB applies.

## Quick Command Reference

### Lifecycle & Health
- `foundryctl status --json` — Probe Podman + HTTP `/api/status` + tunnel + watchdog + agent + backups and update `~/.local/state/foundryctl/state.json`.
- `foundryctl status --state-only --json` — Fast read of cached `state.json` without invoking Podman.
- `foundryctl start --json` — Create/start rootless Podman pod (`foundryctl-pod`), FoundryVTT server (`foundryctl-server`), and configured Cloudflare tunnel (`foundryctl-tunnel`), and mark watchdog desired state as `running`.
- `foundryctl stop --json` — Stop/remove pod and mark watchdog desired state as `stopped`.
- `foundryctl restart --json` — Cleanly restart pod and containers.
- `foundryctl health --json` — Direct HTTP probe against `http://127.0.0.1:<port>/api/status`.
- `foundryctl doctor --json` — Run non-destructive checks for Podman, config, `0600` secrets, tunnel prerequisites, data dir, port, `agy`, and skill installation.
- `foundryctl url --json` / `foundryctl url --copy` — Show (or copy via `wl-copy`) the public Cloudflare URL or local URL.
- `foundryctl logs --service server --tail 100` / `foundryctl logs --service tunnel --tail 100` — Inspect redacted container logs.

### Configuration & Secrets
- `foundryctl init --json` — Initialize XDG directories and default `config.toml`.
- `foundryctl config show --json`
- `foundryctl config get <section.key> --json` (e.g. `tunnel.mode`, `server.port`, `backup.retain`)
- `foundryctl config set <section.key> <value> --json`
- `foundryctl config validate --json`
- `foundryctl secrets status --json` — Reports `configured`, `auth_mode` (`credentials|release_url|local_cache|none`), and key presence booleans.

### Backups & Restore
- `foundryctl backup create --label pre-session --json` — Create timestamped `tar.gz` + SHA-256 metadata and enforce retention pruning.
- `foundryctl backup list --json`
- `foundryctl backup restore <backup-id> --json` — Verifies SHA-256 + tar path-safety, stops server if running, creates an automatic `pre-restore` safety backup, and restores cleanly.

### Worlds, Modules & Systems
- `foundryctl worlds list --json`
- `foundryctl worlds create <world-id> --title "Campaign Title" [--system dnd5e] [--description "..."] [--core-version 14] [--allow-missing-system] [--set-default] --json`
- `foundryctl worlds set-default <world-id> --json`
- `foundryctl modules list --json`
- `foundryctl modules install <https-manifest-url> --json`
- `foundryctl modules update [<module-id> | --all] [--check] [--no-backup] [--force] --json`
- `foundryctl modules remove <module-id> --json`
- `foundryctl modules enable <module-id> --json` / `disable <module-id> --json`
- `foundryctl systems list --json`
- `foundryctl systems install <https-manifest-url> --json`
- `foundryctl systems update [<system-id> | --all] [--check] [--no-backup] [--force] --json`
- `foundryctl systems remove <system-id> --json`

### Maintenance, Watchdog & Operator
- `foundryctl version --json`
- `foundryctl upgrade --json` — Creates a `pre-upgrade` backup, pulls latest configured container images, and restarts if running.
- `foundryctl watchdog status --json` / `start --json` / `stop --json`
- `foundryctl agent status --json` / `diagnose --json`

## Standard Troubleshooting Playbook

1. Run `foundryctl status --json` and `foundryctl doctor --json`.
2. If `overall` is `error` or `degraded`:
   - Check `foundryctl logs --service server --tail 100 --json`.
   - If tunnel is failing, check `foundryctl logs --service tunnel --tail 100 --json`.
3. Common fixes:
   - **Missing credentials**: `credentials_configured: false` -> instruct DM to set `FOUNDRY_USERNAME` & `FOUNDRY_PASSWORD`, or `FOUNDRY_RELEASE_URL`, or drop `FoundryVTT-*.zip` into `~/.local/share/foundryctl/cache/`.
   - **Named tunnel failure**: Verify `tunnel.hostname` is set via `foundryctl config get tunnel.hostname` and `CLOUDFLARE_TUNNEL_TOKEN` is set via `foundryctl secrets status --json`.
   - **Port conflict**: Run `foundryctl config set server.port <free-port>` then `foundryctl restart --json`.
   - **Corrupted world/module update**: List backups via `foundryctl backup list --json` and restore the last known good snapshot with `foundryctl backup restore <id> --json`.
