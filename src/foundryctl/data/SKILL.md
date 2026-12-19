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
   - Use `foundryctl secrets status --json` to check whether credentials/tokens (`FOUNDRY_*`, `CLOUDFLARE_TUNNEL_TOKEN`, `RESTIC_PASSWORD`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`) are configured (booleans only).
   - To guide the DM to configure secrets, tell them to run `foundryctl secrets set <KEY>` interactively (or via stdin/`--from-env`).
4. **Backup before risky changes**: Before upgrades (`foundryctl upgrade`), restores (`foundryctl backup restore`), or major module/system changes, ensure a fresh backup exists (`foundryctl backup create --label pre-change --json`).
5. **Respect Foundry v11+ LevelDB**: Never directly edit files inside `Data/worlds/<id>/data/settings/` (LevelDB). Use `foundryctl worlds`, `foundryctl modules`, and `foundryctl systems` commands, and direct the DM to Foundry's in-app **Manage Modules** UI when LevelDB applies.
6. **Guard live sessions & destructive actions**: `stop`, `restart`, and `session end` check for connected players (`active_users > 0`) and refuse non-interactively (`active_users_connected`) unless `--yes` is passed. `backup restore`, `modules remove`, and `systems remove` require `--yes` in non-interactive runs.

## Quick Command Reference

### Setup & Lifecycle
- `foundryctl setup` — Interactive first-time setup wizard (init, credentials/admin key, tunnel mode, optional skill & `.desktop` launcher, doctor check).
- `foundryctl init [--install-skill] [--install-desktop] --json` — Initialize XDG directories, default `config.toml`, and optional skill / `.desktop` entry.
- `foundryctl status [--notify] --json` — Probe Podman + HTTP `/api/status` + tunnel + watchdog + agent + backups and update `~/.local/state/foundryctl/state.json`.
- `foundryctl status --state-only --json` — Fast read of cached `state.json` without invoking Podman.
- `foundryctl start [--no-wait] [--allow-unprotected] --json` — Start rootless Podman pod (`foundryctl-pod`), FoundryVTT server (`foundryctl-server`), and configured Cloudflare tunnel (`foundryctl-tunnel`), mounting Podman secrets at `0400` and marking watchdog desired state as `running`.
- `foundryctl stop [--yes] [--keep-watchdog] --json` — Stop/remove pod, stop any running watchdog (unless `--keep-watchdog`), clean up Podman secrets & `systemd-inhibit`, and mark watchdog desired state as `stopped`.
- `foundryctl restart [--no-wait] [--allow-unprotected] [--yes] --json` — Cleanly restart pod and containers.
- `foundryctl health --json` — Direct HTTP probe against `http://127.0.0.1:<port>/api/status`.
- `foundryctl doctor --json` — Run non-destructive checks for Podman, config, `0600` secrets, tunnel prerequisites, data dir, disk space, backup staleness, port, `agy`, skill installation, and `wifi_power_save`.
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
- `foundryctl session check --json` — External pre-game smoke test verifying local `server_health`, `active_world`, external `public_url` HTTPS `/api/status` + WebSocket upgrade handshake, laptop `power`/battery safety, and disk/container memory `resources` (returns `ready_for_players`).
- `foundryctl session end [--label <slug>] [--skip-backup] [--no-sync] [--saga <campaign-id>] [--yes] --json`
  1. Guards against disconnecting active players (`active_users > 0` requires `--yes`).
  2. Stops the watchdog and FoundryVTT stack cleanly.
  3. Takes a clean cold `post-session` backup (enriched with Saga session slug when `--saga` is given) and runs best-effort offsite `rclone` sync when `backup.rclone_auto_sync` is enabled (unless `--no-sync`).

### Configuration & Secrets
- `foundryctl config show --json`
- `foundryctl config get <section.key> --json`
- `foundryctl config set <section.key> <value> --json`
- `foundryctl config profile <low-spec|balanced|server> --json` — Apply a hardware resource preset (`memory_limit`, `cpu_limit`, `node_max_old_space_mb`, `gomaxprocs`, `tunnel.protocol`, watchdog/backup tuning) without overwriting unrelated keys. All presets (including `low-spec`) use `tunnel.protocol = "auto"` because `http2` can drop large `foundry.mjs` streams with HTTP/2 `INTERNAL_ERROR` on Cloudflare Named Tunnels, whereas `auto`/QUIC completes cleanly.
- `foundryctl config validate --json`
- `foundryctl secrets status --json` — Reports `configured`, `auth_mode` (`credentials|release_url|local_cache|none`), and key presence booleans.
- Notable watchdog & backup config keys:
  - `watchdog.idle_stop_minutes` (default `0` = disabled; auto-stop after N idle minutes with `active_users == 0`)
  - `watchdog.idle_stop_backup` (default `true`; take a backup before idle auto-stop)
  - `watchdog.low_battery_percent` (default `15`, `0` = disabled; auto-stop when discharging at or below threshold)
  - `watchdog.startup_grace_seconds` (default `30`) & `watchdog.wake_grace_seconds` (default `45`)
  - `backup.backend` (`tar` | `restic`), `backup.restic_repository`, `backup.compression` (`gzip` | `zstd`), `backup.retain`, `backup.stale_warning_days` (default `7`)
  - `server.cpu_limit`, `server.node_max_old_space_mb` (auto-defaults to 70% of `server.memory_limit` via `NODE_OPTIONS`), `tunnel.cpu_limit`, `tunnel.gomaxprocs`
  - `backup.rclone_remote` (`<remote>:<subdir>`), `backup.rclone_auto_sync` (default `false`), `backup.rclone_bwlimit` (e.g. `10M`, `500k`), `backup.low_priority` (default `true`; wraps `restic`/`rclone` with `ionice -c 3 -t` + `nice -n 15`, `GOMAXPROCS=2`, `--transfers 2`)
  - `assets.r2_account_id`, `assets.r2_bucket`, `assets.r2_prefix` (Cloudflare R2 S3 asset offload; mounts `0400` `/run/secrets/aws.json` via `FOUNDRY_AWS_CONFIG`)

### Backups & Restore
- `foundryctl backup create --label pre-session [--world-only] [--quiesce] [--pin] [--compression gzip|zstd] [--backend tar|restic] [--no-sync] --json` — Create a full or fast `--world-only` (`Config/` + `Data/worlds/`) snapshot, enforce retention pruning, and optionally auto-sync offsite via `rclone`.
- `foundryctl backup list [--backend tar|restic] --json`
- `foundryctl backup verify <backup-id> [--backend tar|restic] --json` — Verify tar SHA-256 + archive path-safety + worlds/config presence, or run `restic check` + snapshot lookup.
- `foundryctl backup restic-init [--repo <path-or-uri>] --json` — Initialize a deduplicated/offsite restic repository (requires `RESTIC_PASSWORD` secret) and persist `backup.restic_repository`.
- `foundryctl backup sync [--remote <remote:subdir>] [--dry-run] [--pull --yes] [--bwlimit <rate>] --json` — Push local backups (`rclone sync`) or pull them back (`rclone copy`, never deletes local files) with dedicated lock isolation and empty-source wipe protection.
- `foundryctl backup restore <backup-id> --yes [--no-pre-backup] [--allow-unverified] [--backend tar|restic] --json` — Verifies integrity + safety, stops server if running, creates an automatic `pre-restore` safety backup, and restores cleanly.

### Worlds, Modules, Systems & Assets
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
- `foundryctl assets audit [--min-mb 2] [--top 20] [--upload-mbps 10] --json` — Scan `Data/` for oversized images, audio, and video assets, estimate remote player transfer times, and report optimization tips.
- `foundryctl assets setup-r2 [--account-id <id> --bucket <name> --access-key-id <id> --secret-key-stdin] --json` — Configure Cloudflare R2 free-tier S3 offload (`assets.r2_*` + `0600` R2 secrets) and emit the Cloudflare R2 CORS JSON policy.
- `foundryctl assets sync-r2 [--subdir ddb-images] [--dry-run] [--bwlimit <rate>] --json` — Copy `Data/<subdir>` to Cloudflare R2 via on-the-fly `rclone copy` env config (never deletes bucket files).

### Maintenance, Tunnel, Watchdog & Operator
- `foundryctl version --json`
- `foundryctl upgrade --check --json` — Compare local vs remote container image digests without pulling.
- `foundryctl upgrade [--no-backup] [--no-restart] [--yes] --json` — Stops running server cleanly, takes a cold `pre-upgrade` backup, pulls configured container images, and restarts if previously running.
- `foundryctl upgrade --rollback <backup-id> --json` — Pins `server.image` / `tunnel.image` in `config.toml` to the exact digests recorded in `<backup-id>` and outputs restore instructions.
- `foundryctl tunnel restart --json` — Restart only the Cloudflare Tunnel sidecar without disturbing FoundryVTT.
- `foundryctl tunnel setup-named [--hostname <fqdn> --token-stdin] --json` — Guided setup for a permanent Cloudflare Zero Trust Named Tunnel (stores `CLOUDFLARE_TUNNEL_TOKEN` in `0600` `secrets.env`, sets `tunnel.mode = "named"` and `tunnel.hostname`, and runs `doctor`).
- `foundryctl watchdog status --json` / `start [--no-systemd] --json` / `stop --json` — Managed via `systemd --user` (`foundryctl-watchdog.service`) by default, with detached PID fallback.
- `foundryctl agent status --json` / `open [--notify-on-error] --json` / `diagnose [--reason "..."] --json` — `agent diagnose` runs a bounded read-only Gemini check and returns structured JSON (`status`: `healthy|degraded|critical|unknown`, `headline`, `root_cause`, `actions`, plus `summary` and `report_path`).

## Playbooks

### 1. Pre-Session & Post-Session D&D 5e Playbook
- **Before players arrive**:
  1. Run `foundryctl session start --world <world-id> --saga <campaign-id> --json` (or omit `--world`/`--saga` to use defaults).
  2. Run `foundryctl session check --json` to confirm `ready_for_players == true` (external HTTPS + WebSocket, active world, power, disk/memory) before sharing `invite_url`.
  3. Optionally run `foundryctl assets audit --json` when preparing a new map-heavy session to spot oversized assets before players load in.
- **After the session ends**:
  1. Verify players have logged out (`foundryctl status --json` -> `server.active_users == 0`).
  2. Run `foundryctl session end --saga <campaign-id> --json` to stop watchdog + stack and take a cold post-session snapshot.
  3. Periodically verify backups with `foundryctl backup verify <backup-id> --json`.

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
3. Run the guided command (interactive, or `--hostname <fqdn> --token-stdin` non-interactively; never pass tokens in CLI args):
   - `foundryctl tunnel setup-named`
   - Ensure `FOUNDRY_ADMIN_KEY` is also set (`foundryctl secrets set FOUNDRY_ADMIN_KEY`).
4. Restart and verify external HTTPS + WebSocket reachability:
   - `foundryctl restart --json`
   - `foundryctl session check --json`

### 4. Deduplicated / Offsite Restic Backups
1. Tell the DM to set `RESTIC_PASSWORD` interactively: `foundryctl secrets set RESTIC_PASSWORD`.
2. Initialize the repository and persist its URI: `foundryctl backup restic-init --repo <path-or-uri> --json`.
3. Switch default backend (or pass `--backend restic` per command): `foundryctl config set backup.backend restic --json`.
4. Create and verify a snapshot: `foundryctl backup create --label offsite --json` and `foundryctl backup verify <snapshot-id> --json`.

## Standard Troubleshooting Playbook

1. Run `foundryctl status --json` and `foundryctl doctor --json`.
2. If `overall` is `error` or `degraded`:
   - Check `foundryctl logs --service server --tail 100 --json`.
   - If tunnel is failing, check `foundryctl logs --service tunnel --tail 100 --json` or try `foundryctl tunnel restart --json`.
   - For deeper analysis, run `foundryctl agent diagnose --json` and inspect structured `status`, `headline`, `root_cause`, and `actions` (automatically includes worlds, systems, modules, and last 3 backups).
3. Common fixes:
   - **Missing credentials**: `credentials_configured: false` -> instruct DM to set `FOUNDRY_USERNAME` & `FOUNDRY_PASSWORD`, or `FOUNDRY_RELEASE_URL`, or drop `FoundryVTT-*.zip` into `~/.local/share/foundryctl/cache/`.
   - **Named tunnel failure**: Verify `tunnel.hostname` via `foundryctl config get tunnel.hostname` and `CLOUDFLARE_TUNNEL_TOKEN` via `foundryctl secrets status --json`, or rerun `foundryctl tunnel setup-named`.
   - **Port conflict**: Run `foundryctl config set server.port <free-port>` then `foundryctl restart --yes --json`.
   - **Corrupted world/module update**: List backups via `foundryctl backup list --json`, verify via `foundryctl backup verify <id> --json`, and restore with `foundryctl backup restore <id> --yes --json`.
