# `foundryctl`

[![CI](https://github.com/damiaojr/foundryctl/actions/workflows/ci.yml/badge.svg)](https://github.com/damiaojr/foundryctl/actions/workflows/ci.yml)
[![Docs](https://github.com/damiaojr/foundryctl/actions/workflows/docs.yml/badge.svg)](https://damiaojr.github.io/foundryctl/)
[![License: MIT](https://img.shields.io/badge/License-MIT-f59e0b.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-673ab7.svg)](https://www.python.org/downloads/)

Standalone, zero-sudo **FoundryVTT** server controller for **Linux** (desktop or headless server) powered by **rootless Podman**, **Cloudflare Tunnel**, a persistent **watchdog supervisor**, pluggable **Restic/Rclone backups**, and an optional **Antigravity (`agy`) Gemini operator**.

**[Read the Full Documentation →](https://damiaojr.github.io/foundryctl/)** · [Getting Started](docs/getting-started.md) · [DM Workflows](docs/dm-workflows.md) · [Backups & Sync](docs/backups-and-sync.md) · [Tunnels](docs/tunnels.md) · [Security & SRE](docs/security-and-sre.md) · [CLI Reference](docs/cli-reference.md) · [Changelog](CHANGELOG.md)

Works anywhere rootless Podman and Python 3.12+ are available; optional desktop, `systemd`, `restic`, `rclone`, and AI integrations degrade gracefully when absent. Every subcommand supports a universal `--json` contract with deterministic schemas and exit codes.

## Prerequisites

- **Required**: Rootless Podman (`subuid`/`subgid` configured), `uv`, and Python 3.12+.
- **Optional** (graceful degradation when absent):
  - `systemd --user` & `systemd-inhibit` — persistent watchdog unit and sleep/idle inhibition while FoundryVTT runs.
  - `restic` — encrypted, deduplicated local/offsite backup backend (`s3:`, `b2:`, `rclone:`, local path).
  - `rclone` — local-first offsite backup sync (`foundryctl backup sync`, auto-sync after backups).
  - `zstd` — faster/smaller `tar.zst` archives (`--compression zstd`).
  - `agy` (Antigravity CLI) — interactive Gemini operator (`agent start|open`) and structured incident diagnosis (`agent diagnose`).
  - `wl-copy` / `xclip`, `omarchy-launch-tui` / `xdg-terminal-exec`, `hyprctl`, `omarchy-notification-send` / `notify-send`, `saga` — clipboard, terminal window focus, desktop alerts, and Saga DM companion integration.

## Quickstart

```bash
git clone https://github.com/damiaojr/foundryctl.git
cd foundryctl
uv tool install --editable .

# Recommended interactive first-time setup (init, credentials, admin key, tunnel, skill, desktop, doctor)
foundryctl setup
```

For scripted or headless setups:

```bash
foundryctl init --install-desktop --install-skill   # XDG dirs, config.toml, .desktop launcher/icon, SKILL.md
foundryctl skill install                             # Install/update ~/.gemini/config/skills/foundryctl/SKILL.md
foundryctl secrets set FOUNDRY_USERNAME              # Or set FOUNDRY_RELEASE_URL, or cache FoundryVTT-*.zip
foundryctl secrets set FOUNDRY_PASSWORD
foundryctl secrets set FOUNDRY_ADMIN_KEY             # Required before exposing a public tunnel
foundryctl secrets status                            # Booleans only — never prints secret values
foundryctl doctor                                    # Non-destructive environment & config checks
```

> **Omarchy Bar Plugin**: A companion tray widget lives at [`damiaojr/omarchy-foundryctl`](https://github.com/damiaojr/omarchy-foundryctl) (`omarchy plugin add https://github.com/damiaojr/omarchy-foundryctl --enable && omarchy bar put anansi.foundryctl --section tray`).

## Daily DM Workflows

```bash
# 1. Preflight doctor, optional default world, pre-session backup, start stack + watchdog, copy invite URL, open Saga
foundryctl session start --world my-campaign --saga my-campaign

# 2. External pre-game smoke test (local health, active world, external HTTPS & WebSocket handshake, battery, disk/RAM)
foundryctl session check

# 3. Guard connected players (active_users > 0 requires --yes), stop watchdog + stack, take cold post-session backup
foundryctl session end --saga my-campaign
```

`--world`, `--saga`, `--label`, `--skip-backup`, and `--no-watchdog` are all optional.

## Server & Tunnel Lifecycle

```bash
foundryctl start [--no-wait] [--allow-unprotected]
foundryctl stop [--yes] [--keep-watchdog]            # Stop stack (+ idle watchdog unless --keep-watchdog)
foundryctl restart [--no-wait] [--yes]
foundryctl status [--state-only] [--notify]          # Live status + optional desktop notification summary
foundryctl health                                    # Direct /api/status HTTP probe
foundryctl url [--copy] [--local]                    # Print or copy public tunnel (or local) URL
foundryctl logs [--service server|tunnel] [--tail 100] [-f]
```

### Cloudflare Tunnel (`quick` | `named` | `none`)

- **Quick Tunnel (default)**: Zero-config ephemeral `https://<random>.trycloudflare.com` URL.
- **Named Tunnel (permanent URL)**: Guided setup storing `CLOUDFLARE_TUNNEL_TOKEN` (`0600`) and `tunnel.hostname`:
  ```bash
  foundryctl tunnel setup-named                      # Interactive wizard (or --hostname <fqdn> --token-stdin)
  foundryctl tunnel restart                          # Restart only the tunnel sidecar without disturbing FoundryVTT
  ```
- **Local only**: `foundryctl config set tunnel.mode none`.

### Container Upgrades & Rollback

```bash
foundryctl upgrade --check                           # Compare local vs remote OCI image digests
foundryctl upgrade [--no-backup] [--no-restart]      # Cold pre-upgrade backup (records image digests), pull, restart
foundryctl upgrade --rollback <backup-id>            # Pin server/tunnel image digests from backup + print restore steps
```

## Backups & Restore

Supports local `tar` archives (`gzip` or `zstd`) with SHA-256 sidecars and a pluggable `restic` backend for encrypted, deduplicated local or offsite snapshots:

```bash
# Tar snapshots (full or fast world-only; optional quiesce stop/start, pin against retention pruning, zstd)
foundryctl backup create --label pre-session [--world-only] [--quiesce] [--pin] [--compression zstd] [--no-sync]
foundryctl backup list [--backend tar|restic]
foundryctl backup verify <backup-id> [--backend tar|restic]
foundryctl backup restore <backup-id> --yes [--no-pre-backup] [--backend tar|restic]

# Pluggable Restic backend (local path, s3:, b2:, rclone:, etc.)
foundryctl secrets set RESTIC_PASSWORD
foundryctl backup restic-init --repo /path/to/repo   # Initializes repo & saves backup.restic_repository
foundryctl config set backup.backend restic

# Local-first offsite sync via rclone (mirrors local restic repo or tar backups dir)
foundryctl config set backup.rclone_remote gdrive:foundry-backups
foundryctl config set backup.rclone_auto_sync true   # Best-effort auto-sync after `backup create` & `session end`
foundryctl config set backup.rclone_bwlimit 10M      # Optional bandwidth cap
foundryctl backup sync [--remote <remote:subdir>] [--dry-run] [--pull --yes] [--bwlimit 10M]
```

Restores validate SHA-256 checksums and tar member safety (blocking path traversal, absolute paths, device nodes, and symlink/hardlink escapes) and automatically take a `pre-restore` safety backup.

## Package & Asset Management

```bash
# Worlds
foundryctl worlds list
foundryctl worlds create <id> --title "Campaign" --system dnd5e --set-default
foundryctl worlds set-default <id>

# Modules & Systems (HTTPS/SSRF validation, compatibility gating, automatic pre-update backups, zip-slip/bomb guards)
foundryctl modules list
foundryctl modules install <https-manifest-url>
foundryctl modules update --all --check              # Dry-run compatibility check against installed core & system
foundryctl modules update --all [--force]
foundryctl modules remove <id> --yes
foundryctl modules enable <id> | disable <id>        # Respects Foundry v11+ LevelDB safety

foundryctl systems list | install <url> | update --all [--check] [--force] | remove <id> --yes

# Media Bandwidth Audit & Cloudflare R2 Free-Tier Offload
foundryctl assets audit [--min-mb 2] [--top 20] [--upload-mbps 10]
foundryctl assets setup-r2 [--account-id <id> --bucket <name> --access-key-id <id> --secret-key-stdin]
foundryctl assets sync-r2 [--subdir ddb-images] [--dry-run] [--bwlimit 10M]
```

## Security & SRE Highlights

- **Podman Secrets (`0400`) & Secret Hygiene**: Secrets live in `~/.config/foundryctl/secrets.env` (`0600`) and are synced into Podman via stdin and mounted strictly at `0400` inside containers (including `/run/secrets/aws.json` for Cloudflare R2 S3 offload) — never passed as CLI `-e` arguments. Logs, errors, and JSON payloads are recursively redacted (raw, URL-encoded, and JSON-escaped). Public tunnel exposure is blocked unless `FOUNDRY_ADMIN_KEY` or `Config/admin.txt` is configured (or `--allow-unprotected` is explicitly passed).
- **Container Hardening & Resource Quotas**: Rootless Podman pod (`--userns=keep-id`) bound to `127.0.0.1:<port>`, `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`, `--read-only` on the tunnel container, automatic Node.js V8 heap capping (`NODE_OPTIONS=--max-old-space-size`), optional `--cpus` & `GOMAXPROCS` limits, and one-command hardware presets (`foundryctl config profile low-spec | balanced | server`; all presets keep `tunnel.protocol = "auto"` so QUIC avoids HTTP/2 `INTERNAL_ERROR` drops on large `foundry.mjs` streams).
- **Low-Spec / Old-Laptop Friendly**: Zero-churn idle watchdog (`foundryctl stop` stops watchdog by default; idle stopped ticks perform zero `podman` forks and zero SSD writes with `>=60s` backoff), 0ms cached restic backup summaries (`restic-backups-summary.json`), `ionice -c 3 -t` / `nice -n 15` low-priority `restic` & `rclone` background jobs (`backup.low_priority = true`), and `wifi_power_save` diagnostics in `foundryctl doctor`.
- **Strict Filesystem Permissions & Locking**: XDG config/state/runtime directories are `0700`, sensitive state/diagnosis/secret files are `0600`, writes are atomic, and concurrent stack/watchdog mutations are serialized with `fcntl` locks.
- **Sleep Inhibition (`systemd-inhibit`)**: Prevents laptop suspend/idle while FoundryVTT is running (`server.inhibit_sleep = true`), verified by PID + `/proc/<pid>/stat` starttime on teardown.
- **Persistent Watchdog (`systemd --user`)**: Runs via `foundryctl-watchdog.service` (with detached subprocess fallback via `--no-systemd`), featuring startup/wake grace periods (`watchdog.startup_grace_seconds`, `watchdog.wake_grace_seconds`), exponential-backoff restarts (`watchdog.max_restarts`), optional idle auto-stop with pre-stop backup (`watchdog.idle_stop_minutes`, `watchdog.idle_stop_backup`), and laptop low-battery auto-stop protection (`watchdog.low_battery_percent`).
- **Structured Gemini (`agy`) Diagnosis**: `foundryctl agent diagnose` collects redacted status, `doctor`, container logs, and world/system/module/backup inventory, invokes a bounded read-only `agy -p --mode=plan --output-format json` run, and persists a structured JSON report (`status`, `headline`, `root_cause`, `actions`) to `last-diagnosis.json` and `last-diagnosis.md`. Interactive sessions are managed with `foundryctl agent start|open|stop|status`.

## XDG Directory Layout

| Purpose | Default Path |
| --- | --- |
| Configuration | `~/.config/foundryctl/config.toml` |
| Secrets (`0600`) | `~/.config/foundryctl/secrets.env` |
| Foundry `/data` & cache | `~/.local/share/foundryctl/{data,cache}` |
| Backups (`tar.gz`/`tar.zst` + `.json`) | `~/.local/share/foundryctl/backups` |
| Live state, locks, logs, diagnoses (`0700`/`0600`) | `~/.local/state/foundryctl/` |
| Watchdog user unit | `~/.config/systemd/user/foundryctl-watchdog.service` |
| Antigravity skill | `~/.gemini/config/skills/foundryctl/SKILL.md` |

## Development & Testing

```bash
uv sync --dev --group docs
uv run pytest -v
uv run python scripts/generate_cli_docs.py --check
uv run --group docs mkdocs build --strict
desktop-file-validate share/foundryctl.desktop
```

To preview the documentation site locally with live reload, run `uv run --group docs mkdocs serve`.

All tests are hermetic, isolated to temporary `XDG_*` directories with mocked Podman, HTTP, `restic`, `rclone`, `systemd`, `agy`, and desktop interfaces.
