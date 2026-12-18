# Getting Started

`foundryctl` works on any modern Linux distribution with rootless Podman and Python 3.12+. Optional desktop, `systemd`, `restic`, `rclone`, and AI integrations degrade gracefully when absent.

## Requirements

### Required

- **Linux** (desktop or headless server)
- **Rootless Podman** with `/etc/subuid` and `/etc/subgid` configured for your user
- **Python 3.12+** and [`uv`](https://docs.astral.sh/uv/)
- **FoundryVTT license** — either:
  - FoundryVTT account credentials (`FOUNDRY_USERNAME` + `FOUNDRY_PASSWORD`),
  - a timed download URL (`FOUNDRY_RELEASE_URL`), or
  - a local `FoundryVTT-*.zip` archive placed in `~/.local/share/foundryctl/cache/`.

### Optional Integrations

| Tool | Enables |
| --- | --- |
| `systemd --user` & `systemd-inhibit` | Persistent `foundryctl-watchdog.service` unit and sleep/idle inhibition while FoundryVTT runs. |
| `restic` | Encrypted, deduplicated local or remote backups (`backup.backend = "restic"`). |
| `rclone` | Local-first offsite backup mirroring (`foundryctl backup sync` and auto-sync). |
| `zstd` | Faster, smaller `.tar.zst` backup archives (`backup.compression = "zstd"`). |
| `agy` (Antigravity CLI) | Interactive Gemini operator (`agent open`) and structured diagnosis (`agent diagnose`). |
| `wl-copy` / `xclip` | Automatic clipboard copy for `url --copy` and `session start`. |
| `omarchy-notification-send` / `notify-send` | Desktop notifications for `status --notify`, watchdog alerts, and `.desktop` actions. |
| `saga` | Optional one-command D&D campaign companion launch during `session start`. |

---

## Installation

Install `foundryctl` globally into `~/.local/bin` via `uv tool`:

```bash
git clone https://github.com/damiaojr/foundryctl.git
cd foundryctl
uv tool install --editable .
```

Verify the installation:

```bash
foundryctl version
```

---

## First-Time Setup

=== "Interactive Wizard (Recommended)"

    Run the guided wizard to initialize XDG directories, store secrets (`0600`), set `FOUNDRY_ADMIN_KEY`, choose a tunnel mode, optionally install the `.desktop` launcher and Antigravity skill, and run `doctor`:

    ```bash
    foundryctl setup
    ```

    !!! note
        `foundryctl setup` requires an interactive terminal (it rejects `--json` so secrets are never echoed into automation logs).

=== "Headless / Scripted Setup"

    For servers or scripted provisioning, run each step explicitly:

    ```bash
    # 1. Create XDG directories, config.toml, .desktop launcher/icon, and SKILL.md
    foundryctl init --install-desktop --install-skill

    # 2. Store Foundry credentials & required admin key (interactive prompt or --stdin / --from-env)
    foundryctl secrets set FOUNDRY_USERNAME
    foundryctl secrets set FOUNDRY_PASSWORD
    foundryctl secrets set FOUNDRY_ADMIN_KEY

    # 3. Verify secret presence (booleans only — never prints values)
    foundryctl secrets status --json

    # 4. Run non-destructive environment & config checks
    foundryctl doctor
    ```

    !!! tip "Installing or Updating the Antigravity Skill Separately"
        You can refresh `~/.gemini/config/skills/foundryctl/SKILL.md` at any time with:

        ```bash
        foundryctl skill install
        foundryctl skill path
        ```

---

## Checking Your Environment with `doctor`

`foundryctl doctor` performs non-destructive diagnostics before you start a session:

```bash
foundryctl doctor
foundryctl doctor --json
```

It checks:

- Rootless Podman binary availability and rootless `subuid`/`subgid` runtime
- `config.toml` schema & cross-field validation
- `secrets.env` permissions (`0600`), Foundry auth mode, and `FOUNDRY_ADMIN_KEY` presence
- Tunnel prerequisites (`tunnel.mode`, `tunnel.hostname`, `CLOUDFLARE_TUNNEL_TOKEN` for named tunnels)
- Data directory writability, free disk space, and port availability
- Backup freshness (`backup.stale_warning_days`, default `7` days) and `rclone` remote configuration if enabled
- Optional `agy` CLI and installed Antigravity skill status

---

## XDG Directory Layout

`foundryctl` respects `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, and `XDG_STATE_HOME` across all commands:

| Purpose | Default Path | Permissions |
| --- | --- | --- |
| Configuration (`AppConfig`) | `~/.config/foundryctl/config.toml` | `0644` |
| Secrets (`FOUNDRY_*`, tokens, `RESTIC_PASSWORD`) | `~/.config/foundryctl/secrets.env` | `0600` (dir `0700`) |
| Foundry `/data` & release cache | `~/.local/share/foundryctl/{data,cache}` | user-owned |
| Local `tar` backups & `.json` SHA-256 sidecars | `~/.local/share/foundryctl/backups` | user-owned |
| Live state, `fcntl` locks, watchdog logs, diagnoses | `~/.local/state/foundryctl/` | `0700` / `0600` |
| Persistent watchdog user unit | `~/.config/systemd/user/foundryctl-watchdog.service` | `0644` |
| Desktop launcher & icon | `~/.local/share/applications/foundryctl.desktop` & `icons/` | `0644` |
| Antigravity operator skill | `~/.gemini/config/skills/foundryctl/SKILL.md` | `0644` |

---

## Next Steps

- Prepare your first game night in [DM Workflows](dm-workflows.md).
- Set up encrypted or offsite backups in [Backups & Offsite Sync](backups-and-sync.md).
- Switch from rotating Quick Tunnel URLs to a permanent domain in [Cloudflare Tunnels](tunnels.md).
