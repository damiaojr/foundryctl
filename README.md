# `foundryctl`

Zero-sudo **FoundryVTT** server controller for Linux / Omarchy powered by **rootless Podman**, **Cloudflare Tunnel**, a lightweight **watchdog daemon**, and an **Antigravity (`agy`) Gemini operator**.

## Highlights

- **Rootless Podman Pod (`foundryctl-pod`)**: Runs `docker.io/felddy/foundryvtt:release` and `docker.io/cloudflare/cloudflared:latest` together in one rootless user pod bound strictly to `127.0.0.1:<port>` (default `30000`) — no `sudo`, no router port-forwarding required.
- **Secret Hygiene**: All secrets (`FOUNDRY_USERNAME`, `FOUNDRY_PASSWORD`, `FOUNDRY_RELEASE_URL`, `FOUNDRY_ADMIN_KEY`, `CLOUDFLARE_TUNNEL_TOKEN`) live atomically in `~/.config/foundryctl/secrets.env` (`0600`) and are passed to Podman strictly via temporary `0600` `--env-file` descriptors (never on CLI `-e` flags visible in `ps`). Logs and error messages are automatically redacted.
- **Cloudflare Tunnel Modes**:
  - `quick` (default): Zero-config ephemeral `https://<random>.trycloudflare.com` URL parsed directly from `cloudflared` logs.
  - `named`: Stable custom domain (`https://vtt.example.com`) using `CLOUDFLARE_TUNNEL_TOKEN` + `tunnel.hostname`.
  - `none`: Loopback-only local play.
- **Safe Backups & Restore**: Timestamped `tar.gz` archives with SHA-256 verification, retention pruning, automatic `pre-restore` safety snapshots, and strict tar member validation against path traversal, absolute paths, device nodes, and symlink/hardlink escapes.
- **Foundry Data Management**: List worlds, set default world in `Config/options.json`, list/install/remove modules and game systems with HTTPS-only validation and zip-slip protection, while respecting Foundry v11+ LevelDB safety.
- **Watchdog + Antigravity (`agy`) Gemini Operator**: Monitors server/tunnel health, applies deterministic exponential-backoff restarts, sends Omarchy desktop notifications, and optionally escalates exhausted failures to a bounded read-only Gemini diagnosis (`agy -p --output-format json`).
- **Universal `--json` Contract**: Every subcommand supports `--json` with deterministic schemas and clean exit codes for scripts, AI agents, and the Omarchy bar plugin.

## Prerequisites

- **Rootless Podman** (`podman` working as your normal user, with `subuid`/`subgid` configured)
- **`uv` and Python 3.12+**
- **Optional**:
  - `agy` (Antigravity CLI) for the Gemini operator session and automated incident diagnosis
  - `wl-copy` (`wl-clipboard`) for `foundryctl url --copy` and tray right-click URL copying
  - **Omarchy** shell (`omarchy`, Hyprland, `omarchy-notification-send`) for the bar plugin and desktop launcher integration

## Installation

```bash
git clone https://github.com/damiaojr/foundryctl.git
cd foundryctl
uv tool install --editable .
foundryctl init --install-skill
```

Optionally install the desktop entry & icon for Omarchy's app launcher (`Super + Space`):

```bash
install -Dm644 share/foundryctl.desktop ~/.local/share/applications/foundryctl.desktop
install -Dm644 share/foundryctl.svg ~/.local/share/icons/hicolor/scalable/apps/foundryctl.svg
```

## Omarchy Bar Plugin (`anansi.foundryctl`)

`foundryctl` ships with a native Omarchy shell tray plugin (`plugin/`) that reads `~/.local/state/foundryctl/state.json` and drives the CLI directly:

- **Tray D20 status icon**: Color-coded live state (running, starting, degraded, error, stopped) with **right-click to copy the active invite URL** immediately.
- **`PopupCard` controls**:
  - **Server**: Start / Stop / Restart
  - **Watchdog**: Start / Stop background supervisor
  - **Gemini Agent**: Start / Stop / Open operator terminal
  - **Quick Actions**: Copy URL, Open in Browser, Quick Backup

Install and add it to the Omarchy bar tray:

```bash
./plugin/install-plugin.sh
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
- **Foundry Content**: `worlds list|set-default`, `modules list|install|remove|enable|disable`, `systems list|install|remove`
- **Watchdog**: `watchdog start|stop|status|run`
- **Gemini Operator**: `agent start|open|stop|status|diagnose`
- **Skill**: `skill install|path|print`

## Development & Tests

```bash
uv sync
uv run pytest -v
node --test plugin/tests/test_plugin.mjs
```

All Python tests are hermetic using temporary `XDG_*` directories and mocked Podman/HTTP/`agy`/`hyprctl` interfaces, and the plugin suite verifies QML state/URL helper logic independently.
