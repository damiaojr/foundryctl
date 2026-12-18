# foundryctl

**Standalone, zero-sudo FoundryVTT server controller for Linux** — powered by rootless Podman, Cloudflare Tunnel, a persistent laptop-aware watchdog, pluggable Restic/Rclone backups, and an optional Gemini (`agy`) operator.

Run FoundryVTT cleanly on a Linux laptop, desktop, or headless box without root privileges, port-forwarding headaches, or manual Docker Compose drift. Every command supports a universal `--json` contract with deterministic schemas and clean exit codes.

---

## Why `foundryctl`?

- **Rootless & Hardened by Default** — Runs `felddy/foundryvtt` and `cloudflare/cloudflared` in a rootless Podman pod bound strictly to `127.0.0.1`, with `--cap-drop=ALL`, `no-new-privileges`, `--read-only` tunnel container, and `0400` Podman secrets synced via stdin.
- **Game-Night Ready DM Workflows** — One-command `session start`, external HTTPS + WebSocket `session check`, live-player `--yes` guardrails, `assets audit`, and compatibility-gated module/system updates.
- **LevelDB-Safe Backups & Offsite Sync** — Choose local `tar` (`gzip`/`zstd`) with SHA-256 sidecars or encrypted, deduplicated `restic` repositories, plus local-first `rclone` offsite sync and atomic disaster recovery.
- **Laptop SRE Built In** — `systemd-inhibit` sleep blocking while running, persistent `systemd --user` watchdog with startup/wake grace periods, automatic incident resolution, idle auto-stop, and low-battery protection.
- **Desktop & AI Native (Optional)** — Pairs with the [`anansi.foundryctl`](https://github.com/damiaojr/omarchy-foundryctl) Omarchy bar plugin, `.desktop` quick actions, bundled Antigravity `SKILL.md`, and bounded read-only Gemini (`agy`) diagnostics.

---

## Architecture

```mermaid
flowchart TB
    DM["Dungeon Master<br/>CLI / .desktop / Omarchy Bar Plugin"] --> CLI["foundryctl CLI<br/>(--json contract + fcntl locks)"]

    subgraph Host["Linux Host (Rootless User Space)"]
        CLI --> POD
        subgraph POD["Rootless Podman Pod (foundryctl-pod)<br/>127.0.0.1:30000 + 127.0.0.1:2000"]
            SRV["foundryctl-server<br/>felddy/foundryvtt<br/>0400 Podman secrets"]
            TUN["foundryctl-tunnel<br/>cloudflared (--read-only)<br/>--metrics 127.0.0.1:2000"]
            TUN -->|"HTTP proxy"| SRV
        end

        WD["systemd --user Watchdog<br/>startup/wake grace · backoff<br/>idle & low-battery stop"] -.->|"probes /api/status & /ready"| POD
        WD -.->|"state.json (0600)"| BAR["Omarchy Bar Plugin<br/>anansi.foundryctl"]
        WD -.->|"optional escalation"| AGY["Gemini Operator (agy)<br/>read-only JSON diagnosis"]

        CLI -->|"tar (gzip/zstd) or restic"| BAK["Local Backups<br/>~/.local/share/foundryctl/backups"]
        BAK -->|"rclone sync / copy"| CLOUD["Offsite Cloud Storage<br/>OneDrive / Drive / B2 / S3"]
    end

    TUN -->|"Outbound HTTPS/QUIC"| CF["Cloudflare Edge"]
    CF -->|"https://vtt.example.com<br/>or *.trycloudflare.com"| PLAYERS["Remote Players"]
```

---

## 60-Second Quickstart

```bash
# 1. Install with uv
git clone https://github.com/damiaojr/foundryctl.git
cd foundryctl
uv tool install --editable .

# 2. Run the guided setup wizard (init, secrets, admin key, tunnel, desktop, doctor)
foundryctl setup

# 3. Start game night (preflight doctor, backup, stack + watchdog, copy invite URL)
foundryctl session start

# 4. Confirm external HTTPS + WebSocket readiness before sharing the link
foundryctl session check

# 5. End cleanly after players log out (stops stack + takes cold post-session backup)
foundryctl session end
```

---

## Explore the Docs

| Section | What You'll Find |
| --- | --- |
| [Getting Started](getting-started.md) | Requirements, `uv tool` install, interactive & headless setup, `doctor`, and XDG layout. |
| [DM Workflows](dm-workflows.md) | Game-night `session` commands, Saga linking, live-player guardrails, package updates, upgrades/rollbacks, and `assets audit`. |
| [Backups & Offsite Sync](backups-and-sync.md) | `tar` vs `restic`, `--world-only`, `--quiesce`, `--pin`, verification, atomic restore, and `rclone` offsite sync. |
| [Cloudflare Tunnels](tunnels.md) | Quick Tunnel vs Named Tunnel (`tunnel setup-named`), loopback `/ready` metrics, `http2`, and admin-key protection. |
| [Security & SRE](security-and-sre.md) | `0400` Podman secrets, container hardening, SSRF/tar-bomb defenses, `systemd-inhibit`, watchdog, and telemetry. |
| [Omarchy & AI Operator](omarchy-and-ai.md) | `omarchy-foundryctl` bar widget, `.desktop` quick actions, Antigravity `SKILL.md`, and structured `agy` diagnosis. |
| [CLI Reference](cli-reference.md) | Auto-generated reference of every `foundryctl` command, subcommand, argument, and option. |
