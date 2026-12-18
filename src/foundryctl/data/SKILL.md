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
6. **Guard live sessions & destructive actions**: `stop`, `restart`, and `session end` check for connected players (`active_users > 0`) and refuse non-interactively (`active_users_connected`) unless `--yes` is passed. `backup restore`, `modules remove`, and `systems remove` require `--yes` in non-interactive runs.

## Quick Command Reference

### Setup & Lifecycle
- `foundryctl setup` — Interactive first-time setup wizard (init, credentials/admin key, tunnel mode, optional skill & `.desktop` launcher, doctor check).
- `foundryctl init [--install-skill] [--install-desktop] --json` — Initialize XDG directories, default `config.toml`, and optional skill / `.desktop` entry.
- `foundryctl status --json` — Probe Podman + HTTP `/api/status` + tunnel + watchdog + agent + backups and update `~/.local/state/foundryctl/state.json`.
- `foundryctl status --state-only --json` — Fast read of cached `state.json` without invoking Podman.
- `foundryctl start [--no-wait] [--allow-unprotected] --json` — Start rootless Podman pod (`foundryctl-pod`), FoundryVTT server (`foundryctl-server`), and configured Cloudflare tunnel (`foundryctl-tunnel`), marking watchdog desired state as `running`.
- `foundryctl stop [--yes] --json` — Stop/remove pod and mark watchdog desired state as `stopped`.
- `foundryctl restart [--no-wait] [--allow-unprotected] [--yes] --json` — Cleanly restart pod and containers.
- `foundryctl health --json` — Direct HTTP probe against `http://127.0.0.1:<port>/api/status`.
- `foundryctl doctor --json` — Run non-destructive checks for Podman, config, `0600` secrets, tunnel prerequisites, data dir, port, `agy`, and skill installation.
- `foundryctl url --json` / `foundryctl url --copy` — Show (or copy via `wl-copy`/`xclip`) the public Cloudflare URL or local URL.
- `foundryctl logs --service server --tail 100 [--follow]` / `foundryctl logs --service tunnel --tail 100` — Inspect or stream redacted container logs.

### D&D 5e Session Workflows
- `foundryctl session start [--world <id>] [--label <slug>] [--skip-backup] [--saga <campaign-id>] [--no-watchdog] [--copy/--no-copy] [--allow-unprotected] --json`
  1. Runs `doctor` preflight (aborts on hard errors).
  2. Sets default world if `--world` is passed.
  3. Takes a `pre-session` backup (unless `--skip-backup`).
  4. Starts the Podman stack and watchdog (unless `--no-watchdog`) and waits for readiness.
  5. Copies the invite URL to the clipboard (unless `--no-copy`).
  6. Optionally launches Saga (`saga open <campaign-id>`) if `--saga` is given and `saga` is installed.
- `foundryctl session end [--label <slug>] [--skip-backup] [--saga <campaign-id>] [--yes] --json`
  1. Guards against disconnecting active players (`active_users > 0` requires `--yes`).
  2. Stops the watchdog and FoundryVTT stack cleanly.
  3. Takes a clean cold `post-session` backup (enriched with Saga session slug when `--saga` is given).

### Configuration & Secrets
- `foundryctl config show --json`
- `foundryctl config get <section.key> --json` (e.g. `tunnel.mode`, `server.port`, `backup.retain`)
- `foundryctl config set <section.key> <value> --json`
- `foundryctl config validate --json`
- `foundryctl secrets status --json` — Reports `configured`, `auth_mode` (`credentials|release_url|local_cache|none`), and key presence booleans.

### Backups & Restore
- `foundryctl backup create --label pre-session [--quiesce] [--pin] [--compression gzip|zstd] --json` — Create timestamped archive + SHA-256 metadata and enforce retention pruning.
- `foundryctl backup list --json`
- `foundryctl backup restore <backup-id> --yes [--no-pre-backup] [--allow-unverified] --json` — Verifies SHA-256 + tar path-safety, stops server if running, creates an automatic `pre-restore` safety backup, and restores cleanly.

### Worlds, Modules & Systems
- `foundryctl worlds list --json`
- `foundryctl worlds create <world-id> --title "Campaign Title" [--system dnd5e] [--description "..."] [--core-version 14] [--allow-missing-system] [--set-default] --json`
- `foundryctl worlds set-default <world-id> --json`
- `foundryctl modules list --json`
- `foundryctl modules install <https-manifest-url> --json`
- `foundryctl modules update [<module-id> | --all] [--check] [--no-backup] [--force] --json`
- `foundryctl modules remove <module-id> --yes --json`
- `foundryctl modules enable <module-id> --json` / `disable <module-id> --json`
- `foundryctl systems list --json`
- `foundryctl systems install <https-manifest-url> --json`
- `foundryctl systems update [<system-id> | --all] [--check] [--no-backup] [--force] --json`
- `foundryctl systems remove <system-id> --yes --json`

### Maintenance, Watchdog & Operator
- `foundryctl version --json`
- `foundryctl upgrade --check --json` — Compare local vs remote container image digests without pulling.
- `foundryctl upgrade [--no-backup] [--no-restart] [--yes] --json` — Stops running server cleanly, takes a cold `pre-upgrade` backup, pulls configured container images, and restarts if previously running.
- `foundryctl upgrade --rollback <backup-id> --json` — Pins `server.image` / `tunnel.image` in `config.toml` to the exact digests recorded in `<backup-id>` and outputs restore instructions.
- `foundryctl tunnel restart --json` — Restart only the Cloudflare Tunnel sidecar without disturbing FoundryVTT.
- `foundryctl watchdog status --json` / `start --json` / `stop --json`
- `foundryctl agent status --json` / `open [--notify-on-error] --json` / `diagnose --json`

## Playbooks

### 1. Pre-Session & Post-Session D&D 5e Playbook
- **Before players arrive**:
  1. Run `foundryctl session start --world <world-id> --saga <campaign-id> --json` (or omit `--world`/`--saga` to use defaults).
  2. Confirm `overall == "running"` and share the invite URL (`tunnel.public_url`) with players.
- **After the session ends**:
  1. Verify players have logged out (`foundryctl status --json` -> `server.active_users == 0`).
  2. Run `foundryctl session end --saga <campaign-id> --json` to stop watchdog + stack and take a cold post-session snapshot.

### 2. Compatibility-Checked Package & Core Upgrade + Rollback Playbook
1. **Dry-run packages first**:
   - `foundryctl systems update --all --check --json`
   - `foundryctl modules update --all --check --json`
   - Inspect any items with `status == "incompatible"` (e.g. requires newer Foundry core or different game system). Those are automatically skipped unless `--force` is explicitly passed.
2. **Apply compatible package updates** (prefer stopping the server first to avoid hot reloads):
   - `foundryctl systems update --all --json`
   - `foundryctl modules update --all --json`
   - Only pass `--force` if the DM explicitly wants to override a compatibility warning or reinstall.
3. **Check & apply FoundryVTT core container upgrade**:
   - `foundryctl upgrade --check --json`
   - `foundryctl upgrade --json` (creates a cold `pre-upgrade` backup with pinned `image_digests`, pulls images, restarts if previously running).
4. **Roll back a bad upgrade**:
   - Find the `pre-upgrade` backup ID via `foundryctl backup list --json`.
   - Pin the previous container digests: `foundryctl upgrade --rollback <backup-id> --json`.
   - Follow the returned steps: `foundryctl stop --yes`, `foundryctl backup restore <backup-id> --yes`, `foundryctl start`.

### 3. Named Cloudflare Tunnel Setup (Permanent URL)
Quick Tunnels (`trycloudflare.com`) rotate URLs on every restart. For a permanent invite URL (e.g. `https://vtt.example.com`):
1. In **Cloudflare Zero Trust Dashboard** -> **Networks** -> **Tunnels**, create a Cloudflared tunnel and copy its **Tunnel Token**.
2. Add a **Public Hostname** route on that tunnel pointing `vtt.example.com` -> `HTTP` -> `127.0.0.1:30000`.
3. Configure `foundryctl`:
   - `foundryctl config set tunnel.mode named`
   - `foundryctl config set tunnel.hostname vtt.example.com`
   - `foundryctl secrets set CLOUDFLARE_TUNNEL_TOKEN` (paste token interactively; never pass on CLI args)
   - Ensure `FOUNDRY_ADMIN_KEY` is also set (`foundryctl secrets set FOUNDRY_ADMIN_KEY`).
4. Verify and restart:
   - `foundryctl doctor --json`
   - `foundryctl restart --json`

## Standard Troubleshooting Playbook

1. Run `foundryctl status --json` and `foundryctl doctor --json`.
2. If `overall` is `error` or `degraded`:
   - Check `foundryctl logs --service server --tail 100 --json`.
   - If tunnel is failing, check `foundryctl logs --service tunnel --tail 100 --json` or try `foundryctl tunnel restart --json`.
   - For deeper analysis, run `foundryctl agent diagnose --json` (automatically includes worlds, systems, modules, and last 3 backups).
3. Common fixes:
   - **Missing credentials**: `credentials_configured: false` -> instruct DM to set `FOUNDRY_USERNAME` & `FOUNDRY_PASSWORD`, or `FOUNDRY_RELEASE_URL`, or drop `FoundryVTT-*.zip` into `~/.local/share/foundryctl/cache/`.
   - **Named tunnel failure**: Verify `tunnel.hostname` is set via `foundryctl config get tunnel.hostname` and `CLOUDFLARE_TUNNEL_TOKEN` is set via `foundryctl secrets status --json`.
   - **Port conflict**: Run `foundryctl config set server.port <free-port>` then `foundryctl restart --yes --json`.
   - **Corrupted world/module update**: List backups via `foundryctl backup list --json` and restore the last known good snapshot with `foundryctl backup restore <id> --yes --json`.
