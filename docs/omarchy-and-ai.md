# Omarchy & AI Operator

`foundryctl` is completely standalone on any Linux system, and unlocks deep desktop and AI workflows when paired with **Omarchy** and the **Antigravity (`agy`)** CLI.

---

## Companion Omarchy Bar Plugin (`omarchy-foundryctl`)

A dedicated, marketplace-ready Omarchy tray bar widget lives in [`damiaojr/omarchy-foundryctl`](https://github.com/damiaojr/omarchy-foundryctl) (latest **`v1.2.0`**):

```bash
omarchy plugin add https://github.com/damiaojr/omarchy-foundryctl --enable
omarchy bar put anansi.foundryctl --section tray
```

### Highlights

- Reads `foundryctl status --state-only --json` and `state.json` cleanly with zero blocking UI stalls.
- Shows live status indicator (`running`, `starting`, `degraded`, `error`, `stopped`), active world, connected player count, and container RAM/CPU telemetry (including high-memory `>=85%` warnings).
- Surfaces active watchdog incidents (`active_incident`) and structured Gemini diagnosis headlines/actions right from the popup card.
- Quick actions for Start / Stop / Restart (with 2-click Stop/Restart safety confirmation to prevent accidental mid-session drops), Copy Invite URL, Open Local Foundry, Run Diagnosis, and Open Operator Terminal, localized in `en`, `pt-BR`, and `da` with RTL mirroring support.

---

## Desktop Launcher (`.desktop`) & Quick Actions

Install the XDG `.desktop` entry and D20 anvil SVG icon with:

```bash
foundryctl init --install-desktop
```

This installs:

- `~/.local/share/applications/foundryctl.desktop`
- `~/.local/share/icons/hicolor/scalable/apps/foundryctl.svg`

Clicking **FoundryVTT Control** in your app launcher opens or focuses the interactive Gemini operator (`foundryctl agent open --notify-on-error`). Right-clicking the launcher provides native desktop quick actions (localized in English, `pt_BR`, and `da`):

- **Start Server** — `foundryctl start`
- **Stop Server** — `foundryctl stop`
- **Open Local Foundry** — `xdg-open http://127.0.0.1:30000`
- **Server Status** — `foundryctl status --notify`

---

## Antigravity Skill (`SKILL.md`)

`foundryctl` bundles a complete operator playbook (`src/foundryctl/data/SKILL.md`) so AI coding/operations agents know every `--json` schema, LevelDB safety rule, secret hygiene policy, and D&D game-night playbook without guessing.

```bash
# Install or refresh ~/.gemini/config/skills/foundryctl/SKILL.md
foundryctl skill install

# Print installed path or full skill markdown
foundryctl skill path
foundryctl skill print
```

---

## Gemini (`agy`) Operator & Structured Diagnosis

### Interactive Operator Session

Launch or focus a dedicated terminal window running the Antigravity Gemini operator preloaded with FoundryVTT context:

```bash
foundryctl agent open                    # Starts or focuses the Hyprland/terminal window
foundryctl agent start --model <model>   # Start with explicit model/effort override
foundryctl agent status --json           # Running state, PID, window address, last diagnosis
foundryctl agent stop
```

Configure defaults in `config.toml`:

```bash
foundryctl config set agent.model gemini-2.5-pro
foundryctl config set agent.effort medium
foundryctl config set agent.window_title foundryctl-agent
```

### Bounded Read-Only Incident Diagnosis (`agent diagnose`)

When something looks wrong — or automatically when `agent.escalation_enabled = true` and the watchdog exhausts restarts — run:

```bash
foundryctl agent diagnose --reason "Players cannot connect through tunnel"
foundryctl agent diagnose --json
```

How `agent diagnose` works safely:

1. **Redacted Evidence Snapshot** — gathers current `status`, `doctor` checks, redacted `server` and `tunnel` container logs, and a compact inventory of installed worlds, systems, modules, and the 3 most recent backups.
2. **Read-Only Bounded Run** — pipes the redacted prompt via stdin to `agy --mode=plan --disable-slash-commands --input-format text --output-format json --print-timeout <N>s` (with `--json-schema` and automatic fallback if unsupported, keeping logs out of `/proc/<pid>/cmdline`) using `agent.diagnose_timeout_seconds` (default `90s`). It cannot mutate containers or files.
3. **Structured Output & Persistence** — parses a structured `DiagnosisReport` (`status`: `healthy | degraded | critical | unknown`, `headline`, `root_cause`, `actions`) and atomically persists:
   - `~/.local/state/foundryctl/last-diagnosis.json` (`0600`)
   - `~/.local/state/foundryctl/last-diagnosis.md` (`0600`)

The latest diagnosis summary, status, and recommended actions are automatically reflected in `foundryctl status --json` and the Omarchy bar plugin.
