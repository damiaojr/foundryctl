# Changelog

All notable changes to `foundryctl` are documented here (mirrors root `CHANGELOG.md`).

## Unreleased — `v0.2.0`

### Added

- **Cloudflare R2 Free-Tier Asset Offload** — `assets.r2_account_id`, `assets.r2_bucket`, `assets.r2_prefix`, `R2_ACCESS_KEY_ID` / `R2_SECRET_ACCESS_KEY` redacted secrets, `0400` Podman secret `/run/secrets/aws.json` (`FOUNDRY_AWS_CONFIG`), `foundryctl assets setup-r2` (borderless auto-copied CORS policy JSON + rollback safety), `foundryctl assets sync-r2` (on-the-fly `rclone copy`), and `assets_r2` doctor check.
- **0ms Restic Backup Summary Cache** — Atomic `0600` `restic-backups-summary.json` cache refreshed by `restic` operations (with repo-mismatch invalidation) so `foundryctl status` reports restic counts in 0ms.
- **Old-Laptop / Low-Spec Hardware Optimizations** — `foundryctl config profile <low-spec|balanced|server>` (keeping `tunnel.protocol = "auto"` across presets including `low-spec` to avoid HTTP/2 `INTERNAL_ERROR` stream drops on large `foundry.mjs` bundles), automatic V8 heap capping (`NODE_OPTIONS`), `--cpus` / `GOMAXPROCS` limits, low-priority `ionice`/`nice` `restic` & `rclone` jobs, zero-churn idle watchdog, and `wifi_power_save` doctor check.
- **Documentation Site & Auto-Generated CLI Reference** — MkDocs Material documentation site (`mkdocs.yml`, `docs/`), deterministic Typer CLI reference generator (`scripts/generate_cli_docs.py` with `--check` drift enforcement), and automated GitHub Pages deployment.
- **Local-First `rclone` Offsite Sync** — `foundryctl backup sync` (`--remote`, `--dry-run`, `--pull --yes`, `--bwlimit`), `backup.rclone_remote`, `backup.rclone_auto_sync`, `backup.rclone_bwlimit`, dedicated `rclone.lock` isolation, root-remote and empty-source wipe protection, `rclone copy` disaster-recovery pulls, and automatic `restic`/`tar` dispatch inside `session start` and `session end`.
- **Pluggable Restic Backend & Verification** — `foundryctl backup restic-init`, `--backend tar|restic`, fast `--world-only` snapshots, `--quiesce` cold snapshots, `--pin`, `--compression zstd`, `foundryctl backup verify`, and backup staleness checks (`backup.stale_warning_days`).
- **DM Session Workflows & Asset Audit** — `foundryctl session start`, `foundryctl session check` (external HTTPS + WebSocket smoke test, power/battery & resource checks), `foundryctl session end` (active-player guard, Saga campaign integration, cold backup + auto-sync), and `foundryctl assets audit`.
- **Worlds, Packages & Safe Upgrades** — `foundryctl worlds create`, compatibility-gated `modules update` / `systems update` (`--check`, `--all`, `--force`), HTTPS/SSRF + zip-slip/zip-bomb defenses, `foundryctl upgrade --check`, and `foundryctl upgrade --rollback <backup-id>`.
- **Cloudflare Tunnel Wizard & Metrics** — `foundryctl tunnel setup-named`, decoupled `foundryctl tunnel restart`, loopback `--metrics /ready` & `/quicktunnel` probes, `tunnel.protocol` (`auto | http2 | quic`), and public `FOUNDRY_ADMIN_KEY` guardrail.
- **Laptop SRE & Watchdog Lifecycle** — `systemd-inhibit` sleep blocking, persistent `systemd --user` watchdog (`foundryctl-watchdog.service`), startup/wake grace periods, automatic `active_incident` auto-clear after consecutive healthy checks, idle auto-stop, low-battery protection, and live container RAM/CPU telemetry.
- **Structured Gemini (`agy`) Diagnosis** — Bounded read-only stdin-piped `agy --mode=plan --disable-slash-commands --output-format json` (`--json-schema` + fallback) diagnosis persisting `status`, `headline`, `root_cause`, and `actions` to `last-diagnosis.json` and `last-diagnosis.md`.
- **Setup Wizard & CI** — Guided `foundryctl setup` wizard, `status --notify`, localized `.desktop` quick actions, and GitHub Actions CI.

### Changed

- **Modular CLI Package** — Split the CLI cleanly into `src/foundryctl/cli/` sub-modules.
- **Defense-in-Depth Hardening** — `0400` Podman secrets via stdin, `--cap-drop=ALL`, `no-new-privileges`, `--read-only` tunnel sidecar, memory/PID/log limits, recursive secret redaction, `0700`/`0600` XDG layout, and `fcntl` lock serialization.
- **Standalone Omarchy Bar Plugin** — Extracted the companion tray widget to [`damiaojr/omarchy-foundryctl`](https://github.com/damiaojr/omarchy-foundryctl).

---

## `v0.1.0` — Initial Release

### Added

- Core `foundryctl` CLI with universal `--json` contract and deterministic exit codes.
- Rootless Podman controller for `felddy/foundryvtt` and `cloudflare/cloudflared`.
- XDG config (`config.toml`), `0600` `secrets.env`, `doctor`, tar backups & restores, world/module/system management, local watchdog, Antigravity `SKILL.md` installer, `.desktop` launcher, and SVG icon.
