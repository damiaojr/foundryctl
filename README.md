# `foundryctl`

Standalone, zero-sudo **FoundryVTT** server controller for **Linux** (desktop or headless server) powered by **rootless Podman**, **Cloudflare Tunnel**, a lightweight **watchdog daemon**, and an optional **Antigravity (`agy`) Gemini operator**.

No specific desktop environment or distribution is required — `foundryctl` works anywhere rootless Podman and Python 3.12+ are available, while optional desktop integrations degrade gracefully when absent.

## Highlights

- **Rootless Podman Pod (`foundryctl-pod`)**: Runs `docker.io/felddy/foundryvtt:release` and `docker.io/cloudflare/cloudflared:latest` together in one rootless user pod (`--userns=keep-id`) bound strictly to `127.0.0.1:<port>` (default `30000`) — no `sudo`, no router port-forwarding required.
- **Secret Hygiene**: All secrets (`FOUNDRY_USERNAME`, `FOUNDRY_PASSWORD`, `FOUNDRY_RELEASE_URL`, `FOUNDRY_ADMIN_KEY`, `CLOUDFLARE_TUNNEL_TOKEN`) live atomically in `~/.config/foundryctl/secrets.env` (`0600`) and are passed to Podman strictly via temporary `0600` `--env-file` descriptors (never on CLI `-e` flags visible in `ps`). Logs and error messages are automatically redacted.
- **Cloudflare Tunnel Modes**:
  - `quick` (default): Zero-config ephemeral `https://<random>.trycloudflare.com` URL parsed directly from `cloudflared` logs.
  - `named`: Stable custom domain (`https://vtt.example.com`) using `CLOUDFLARE_TUNNEL_TOKEN` + `tunnel.hostname`.
  - `none`: Loopback-only local play.
- **Safe Backups & Restore**: Timestamped `tar.gz` archives with SHA-256 verification, retention pruning, automatic `pre-restore` safety snapshots, and strict tar member validation against path traversal, absolute paths, device nodes, and symlink/hardlink escapes.
- **Foundry Data Management**: List/create worlds, set default world in `Config/options.json`, list/install/update/remove modules and game systems with HTTPS-only redirect/SSRF validation, downgrade-safe version checks, automatic `pre-update` backups, and zip-slip/zip-bomb protection, while respecting Foundry v11+ LevelDB safety.
- **Watchdog + Antigravity (`agy`) Gemini Operator**: Monitors server/tunnel health, applies deterministic exponential-backoff restarts, sends optional desktop notifications, and optionally escalates exhausted failures to a bounded read-only Gemini diagnosis (`agy -p --mode=plan --output-format json`).
- **Universal `--json` Contract**: Every subcommand supports `--json` with deterministic schemas and clean exit codes for scripts, AI agents, and companion UIs.

## Prerequisites

### Required (Standalone CLI & Headless Servers)
- **Rootless Podman** (`podman` working as your normal user, with `subuid`/`subgid` configured)
- **`uv` and Python 3.12+**

### Optional Desktop & AI Integrations (graceful degradation when absent)
- **`agy`** (Antigravity CLI) — enables interactive Gemini operator sessions (`foundryctl agent start|open`) and automated incident diagnosis (`foundryctl agent diagnose`).
- **`wl-copy`** (`wl-clipboard`) — enables `foundryctl url --copy` on Wayland (`foundryctl url` still prints the URL cleanly without it).
- **`omarchy-launch-tui` / `xdg-terminal-exec`** — used to open a dedicated terminal window for `foundryctl agent start|open`.
- **`hyprctl`** (Hyprland) — detects and focuses/closes an existing `foundryctl-agent` window instead of opening duplicates.
- **`omarchy-notification-send`** — delivers desktop alerts when the watchdog exhausts restarts or completes a diagnosis (logged to `watchdog.log` either way).

## Installation

```bash
git clone https://github.com/damiaojr/foundryctl.git
cd foundryctl
uv tool install --editable .
foundryctl init --install-skill
```

Optionally install the XDG desktop entry & icon for desktop app launchers:

```bash
install -Dm644 share/foundryctl.desktop ~/.local/share/applications/foundryctl.desktop
install -Dm644 share/foundryctl.svg ~/.local/share/icons/hicolor/scalable/apps/foundryctl.svg
```

## Omarchy Bar Plugin

Looking for a tray widget for **Omarchy**? The companion Omarchy bar plugin lives in its own dedicated repository: **[`damiaojr/omarchy-foundryctl`](https://github.com/damiaojr/omarchy-foundryctl)**.

It adds a color-coded D20 tray icon (right-click to copy the invite URL) and a `PopupCard` with quick Server, Watchdog, Gemini Agent, URL, Browser, and Backup controls backed by `foundryctl`:

```bash
omarchy plugin add https://github.com/damiaojr/omarchy-foundryctl --enable
omarchy bar put anansi.foundryctl --section tray
```

## Quick Start

### 1. Configure FoundryVTT Credentials (choose one method)

- **FoundryVTT Account (recommended)**:
  ```bash
  foundryctl secrets set FOUNDRY_USERNAME
  foundryctl secrets set FOUNDRY_PASSWORD
  foundryctl secrets set FOUNDRY_ADMIN_KEY   # optional
  ```
- **Timed Release URL**:
  ```bash
  foundryctl secrets set FOUNDRY_RELEASE_URL
  ```
- **Local Cached Zip**:
  Copy your downloaded `FoundryVTT-*.zip` into `~/.local/share/foundryctl/cache/`.

Verify configuration without printing secrets:
```bash
foundryctl secrets status
foundryctl doctor
```

### 2. Configure Cloudflare Tunnel

- **Quick Tunnel (default)**: Ready out of the box (`tunnel.mode = "quick"`).
- **Named Tunnel (custom domain)**:
  ```bash
  foundryctl config set tunnel.mode named
  foundryctl config set tunnel.hostname vtt.example.com
  foundryctl secrets set CLOUDFLARE_TUNNEL_TOKEN
  ```
- **Local only**:
  ```bash
  foundryctl config set tunnel.mode none
  ```

### 3. Start & Share URL

```bash
foundryctl start
foundryctl url --copy
```

## XDG Directory Layout

| Purpose | Default Path |
| --- | --- |
| Configuration | `~/.config/foundryctl/config.toml` |
| Secrets (`0600`) | `~/.config/foundryctl/secrets.env` |
| Foundry `/data` volume | `~/.local/share/foundryctl/data` |
| Local zip cache (`/data/container_cache`) | `~/.local/share/foundryctl/cache` |
| Backups (`*.tar.gz` + `*.json`) | `~/.local/share/foundryctl/backups` |
| Live state (`state.json`, PID, logs, diagnoses) | `~/.local/state/foundryctl/` |
| Installed Antigravity skill | `~/.gemini/config/skills/foundryctl/SKILL.md` |

## CLI Reference

Every command accepts `--json` (either before or after the subcommand):

- **Setup & Diagnostics**: `init`, `doctor`, `health`, `status [--state-only]`, `version`, `upgrade`
- **Config & Secrets**: `config show|get|set|validate`, `secrets status|set|unset`
- **Server & Tunnel**: `start`, `stop`, `restart`, `url [--copy] [--local]`, `logs [--service server|tunnel] [--tail N]`
- **Backups**: `backup create [--label NAME]`, `backup list`, `backup restore <id>`
- **Foundry Content**: `worlds list|create|set-default`, `modules list|install|update|remove|enable|disable`, `systems list|install|update|remove`
- **Watchdog**: `watchdog start|stop|status|run`
- **Gemini Operator**: `agent start|open|stop|status|diagnose`
- **Skill**: `skill install|path|print`

## Development & Tests

```bash
uv sync
uv run pytest -v
```

All tests are hermetic using temporary `XDG_*` directories and mocked Podman/HTTP/`agy`/`hyprctl` interfaces.
