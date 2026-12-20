# Changelog

All notable changes to `foundryctl` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased] — v0.2.0

### Added
- **Cloudflare R2 Free-Tier Asset Offload**: Added `assets.*` config (`assets.r2_account_id`, `assets.r2_bucket`, `assets.r2_prefix`), `R2_ACCESS_KEY_ID` / `R2_SECRET_ACCESS_KEY` redacted secrets, zero-leak `0400` Podman secret mounting (`foundryctl-aws-config` -> `/run/secrets/aws.json` via `FOUNDRY_AWS_CONFIG`), `foundryctl assets setup-r2` (interactive or `--secret-key-stdin` with rollback & borderless auto-copied CORS policy JSON), `foundryctl assets sync-r2` (on-the-fly `rclone copy` env config with `rclone_lock`, low-priority throttling, and path/symlink safety), and `assets_r2` checks in `foundryctl doctor`.
- **0ms Restic Backup Summary Cache**: Added atomic `0600` `restic-backups-summary.json` caching updated automatically by `restic_snapshots`, `restic_backup`, `restic_prune`, and `restic_check` (with automatic repository-mismatch invalidation), powering 0ms restic backup summaries in `foundryctl status` without shelling out to `restic`.
- **Old-Laptop / Low-Spec Hardware Optimizations**: Added `foundryctl config profile <low-spec|balanced|server>` presets (keeping `tunnel.protocol = "auto"` across presets so `cloudflared` uses QUIC rather than `http2`, avoiding HTTP/2 `INTERNAL_ERROR` stream drops on large `foundry.mjs` bundles); automatic Node.js V8 heap cap (`NODE_OPTIONS=--max-old-space-size`, configurable via `server.node_max_old_space_mb`), container `--cpus` quotas (`server.cpu_limit`, `tunnel.cpu_limit`), and `tunnel.gomaxprocs`; `ionice -c 3 -t` / `nice -n 15` low-priority `restic` (`GOMAXPROCS=2`) and `rclone` (`--transfers 2`) background jobs (`backup.low_priority = true`); zero-churn idle watchdog (`idle_stopped` skips `podman` forks and SSD writes, backs off to `>=60s`, ignores `watchdog.last_check_at` when stopped, and `foundryctl stop` stops the watchdog by default unless `--keep-watchdog`); and `wifi_power_save` diagnostics in `foundryctl doctor` (with Marvell `mwifiex` + HTTP/2 remediation).
- **Documentation Site & Auto-Generated CLI Reference**: Added MkDocs Material site (`mkdocs.yml`, `docs/`), deterministic Typer CLI reference generator (`scripts/generate_cli_docs.py` with `--check` mode), and GitHub Pages deployment workflow (`.github/workflows/docs.yml`).
- **Native Local-First `rclone` Offsite Backup Sync**: Added `foundryctl backup sync` (`--remote`, `--dry-run`, `--pull --yes`, `--bwlimit`) with `backup.rclone_remote`, `backup.rclone_auto_sync`, and `backup.rclone_bwlimit` config keys, dedicated `rclone.lock` isolation, root-remote & empty-source wipe protection, `rclone copy` disaster-recovery pulls, and automatic restic/tar dispatch in `session start` & `session end`.
- **Pluggable Restic Backend & Backup Verification**: Added `foundryctl backup restic-init`, `--backend tar|restic`, `--world-only` fast snapshots, `--quiesce` cold snapshots, `--pin`, `--compression zstd`, `foundryctl backup verify`, and `backup.stale_warning_days` doctor checks.
- **Game-Night DM Workflows**: Added `foundryctl session start`, `foundryctl session check` (external HTTPS + WebSocket smoke test, power/battery & resource checks), `foundryctl session end` (Saga campaign integration, cold backup + auto-sync), and `foundryctl assets audit` (no-symlink media bandwidth audit).
- **World, Module & System Lifecycle**: Added `foundryctl worlds create`, compatibility-gated `modules update` / `systems update` (`--check`, `--all`, `--force`), automatic pre-update backups, HTTPS/SSRF validation, and zip-slip/zip-bomb archive guards.
- **Container Upgrades & Rollback**: Added `foundryctl upgrade --check`, cold `pre-upgrade` backups with recorded OCI image digests, and `foundryctl upgrade --rollback <backup-id>`.
- **Tunnel Hardening & Named Tunnel Wizard**: Added `foundryctl tunnel setup-named`, `foundryctl tunnel restart`, loopback `--metrics /ready` & `/quicktunnel` probes, configurable `tunnel.protocol` (`auto | http2 | quic`), and `FOUNDRY_ADMIN_KEY` / `Config/admin.txt` public exposure guardrail.
- **Laptop SRE & Watchdog Lifecycle**: Added `systemd-inhibit` sleep blocking (verified via `/proc/<pid>/stat` starttime), persistent `systemd --user` watchdog (`foundryctl-watchdog.service`), startup/wake grace periods, automatic `active_incident` resolution after consecutive healthy checks, idle auto-stop (`watchdog.idle_stop_minutes`), low-battery protection (`watchdog.low_battery_percent`), and live container RAM/CPU telemetry.
- **Structured Gemini (`agy`) Diagnosis**: Upgraded `foundryctl agent diagnose` to run bounded read-only stdin-piped `agy --mode=plan --disable-slash-commands --output-format json` (`--json-schema` + fallback, keeping logs out of `/proc/<pid>/cmdline`) with full world/system/module/backup inventory, persisting structured `status`, `headline`, `root_cause`, and `actions` to `last-diagnosis.json` and `last-diagnosis.md`.
- **Interactive Setup & CI**: Added `foundryctl setup` guided wizard, `status --notify`, localized `.desktop` quick actions (`en`, `pt_BR`, `da`), and GitHub Actions CI (`.github/workflows/ci.yml`).

### Changed
- **Modular CLI Architecture**: Refactored monolithic CLI into `src/foundryctl/cli/` sub-modules (`server`, `session`, `backups`, `packages`, `config_cmd`, `watchdog`, `agent`, `setup`, `assets`, `common`).
- **Hardened Podman & Secret Handling**: Switched container secrets to `0400` Podman secrets streamed via stdin, added `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`, `--read-only` on `cloudflared`, configurable memory/PID/log limits, recursive secret redaction, strict `0700`/`0600` XDG permissions, and `fcntl` lock serialization.
- **Standalone Bar Plugin Split**: Extracted the Omarchy bar plugin into its own repository ([`damiaojr/omarchy-foundryctl`](https://github.com/damiaojr/omarchy-foundryctl)).

## [0.1.0] — Initial Release

### Added
- Initial `foundryctl` CLI with universal `--json` contract and deterministic exit codes.
- Rootless Podman controller for `felddy/foundryvtt` and `cloudflare/cloudflared` Quick/Named tunnels.
- XDG configuration (`config.toml`), `0600` secret management (`secrets.env`), `doctor` diagnostics, tar backups & restores, world/module/system listing and toggling, local watchdog, Antigravity `SKILL.md` installer, `.desktop` launcher, and SVG icon.
