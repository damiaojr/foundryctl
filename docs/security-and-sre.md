# Security & SRE

`foundryctl` is designed for real-world self-hosting on a personal Linux laptop: tight container and secret isolation paired with resilient laptop-aware supervision.

---

## Security Architecture

### `0400` Podman Secrets & Secret Hygiene

- Secrets (`FOUNDRY_USERNAME`, `FOUNDRY_PASSWORD`, `FOUNDRY_ADMIN_KEY`, `FOUNDRY_RELEASE_URL`, `CLOUDFLARE_TUNNEL_TOKEN`, `RESTIC_PASSWORD`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`) live exclusively in `~/.config/foundryctl/secrets.env` with strict **`0600`** permissions inside a **`0700`** directory.
- On `start`, secrets are streamed into Podman via **stdin** (`podman secret create`) and mounted read-only at **`0400`** inside containers (including `/run/secrets/aws.json` via `FOUNDRY_AWS_CONFIG` when Cloudflare R2 offload is configured) — never passed as `-e KEY=VALUE` command-line arguments (preventing exposure via `ps` or `podman inspect`).
- On `stop`, temporary Podman secrets are cleaned up automatically.
- **Recursive Redaction**: logs (`foundryctl logs`), errors, diagnosis prompts, and `--json` outputs recursively scrub secret values in raw, URL-encoded, and JSON-escaped forms.
- `foundryctl secrets status` reports presence booleans and auth mode (`credentials | release_url | local_cache | none`) — never secret values.

### Rootless Container Hardening

Both `foundryctl-server` and `foundryctl-tunnel` run inside a rootless Podman pod (`--userns=keep-id`) with defense-in-depth defaults:

| Control | Server (`foundryctl-server`) | Tunnel (`foundryctl-tunnel`) |
| --- | --- | --- |
| Network bind | `127.0.0.1:30000` (loopback only) | Shares pod loopback + `127.0.0.1:2000` |
| Capabilities | `--cap-drop=ALL` | `--cap-drop=ALL` |
| Privilege escalation | `--security-opt=no-new-privileges:true` | `--security-opt=no-new-privileges:true` |
| Root filesystem | Writable `/data` volume only | `--read-only` root filesystem |
| Memory limit | `server.memory_limit` (`1536m`) | `tunnel.memory_limit` (`256m`) |
| V8 heap / Go threads | `NODE_OPTIONS=--max-old-space-size` (70% of RAM or `server.node_max_old_space_mb`) | `tunnel.gomaxprocs` (`GOMAXPROCS`) |
| CPU quota | `server.cpu_limit` (`--cpus`, optional) | `tunnel.cpu_limit` (`--cpus`, optional) |
| PIDs limit | `server.pids_limit` (`256`) | `tunnel.pids_limit` (`128`) |
| Log rotation | `server.log_max_size` (`10m`) | `server.log_max_size` (`10m`) |

### Strict Filesystem Layout & Atomic Locking

- XDG config, state, and runtime directories are created with **`0700`** permissions.
- State files (`state.json`, `watchdog.json`, `agent.json`, `rclone-sync.json`, `restic-backups-summary.json`, `last-diagnosis.json`, `last-diagnosis.md`) are written **atomically** (temp file + rename) at **`0600`**.
- Concurrent mutations are serialized via `fcntl` locks under `~/.local/state/foundryctl/run/`:
  - `stack.lock` — server/tunnel lifecycle & restores
  - `watchdog-state.lock` & `watchdog.lock` — supervisor state & single-instance guard
  - `rclone.lock` — isolated offsite backup transfers (never blocks stack operations)

### Supply-Chain, SSRF, and Archive Defenses

- **Manifest & Package Downloads** (`modules`/`systems` install & update): enforce HTTPS URLs and validate resolved IPs to block SSRF into loopback, link-local, RFC1918 private, or multicast ranges; enforce strict download size caps and zip-slip / zip-bomb extraction guards.
- **Tar Backup Verification & Restore**: validates SHA-256 checksums and rejects archives containing `..` path traversal, absolute paths, device/FIFO nodes, or symlink/hardlink escapes outside the extraction root.
- **Asset Audit (`assets audit`)**: strictly walks `Data/` with `followlinks=False` and `lstat()`, counting and skipping symlinks safely.
- **Pydantic Strict Validation**: `config.toml` rejects unknown keys (`extra="forbid"`), shell metacharacters, leading-dash flag injection, unsafe OCI references, and root-only `rclone` remotes.

---

## Laptop SRE & Watchdog Supervisor

Running a VTT server on a laptop brings unique failure modes: accidental suspend mid-game, Wi-Fi drops after resume, draining batteries, and forgotten idle servers.

### Sleep Inhibition (`systemd-inhibit`)

When `server.inhibit_sleep = true` (default), `foundryctl start` spawns a detached `systemd-inhibit --what=idle:sleep` guard so your laptop will not suspend while a session is live.

- Tracks both PID and `/proc/<pid>/stat` process start time in `inhibit.json`.
- On `stop`, verifies PID, start time, and command line before terminating so a recycled OS PID is never signaled by mistake.

### Persistent `systemd --user` Watchdog

```bash
foundryctl watchdog start        # Installs & starts foundryctl-watchdog.service
foundryctl watchdog status       # Shows running state, PID, restarts, active_incident
foundryctl watchdog stop         # Stops supervisor cleanly
```

- Uses a persistent `systemd --user` unit (`~/.config/systemd/user/foundryctl-watchdog.service`) when `systemd` is available, with automatic detached subprocess fallback (`--no-systemd`).
- Tracks `desired_state` (`running` vs `stopped`) so manually stopping the server (`foundryctl stop`) never fights the watchdog.
- **Zero-churn idle behavior**: `foundryctl stop` stops any running watchdog by default (pass `--keep-watchdog` to leave it active). If kept running while stopped, the watchdog skips `podman inspect` forks and `watchdog.json`/`state.json` writes, backing off its sleep interval to at least `60s`.

### Grace Periods, Backoff & Auto-Clearing Incidents

- **Startup Grace (`watchdog.startup_grace_seconds`, default `30s`)** — avoids premature restarts while FoundryVTT initializes its world and LevelDB stores.
- **Wake Grace (`watchdog.wake_grace_seconds`, default `45s`)** — detects system resume via monotonic/wall-clock jump and gives Wi-Fi and Cloudflare Tunnel time to reconnect before counting failures.
- **Exponential Backoff (`watchdog.max_restarts`, default `3`; `watchdog.backoff_base_seconds`, default `5s`)** — restarts unhealthy server or tunnel containers with bounded backoff.
- **Active Incident Lifecycle**:
  - `watchdog.active_incident` reflects any ongoing failure or restart exhaustion.
  - Once the stack records **2 consecutive healthy checks** (`healthy_streak >= 2`), `active_incident` clears automatically and `last_incident_resolved_at` is stamped while preserving `last_incident` history for post-game review.

### Idle Auto-Stop & Low-Battery Protection

| Feature | Config Key | Default | Behavior |
| --- | --- | --- | --- |
| **Idle Auto-Stop** | `watchdog.idle_stop_minutes` | `0` (disabled) | When `active_users == 0` continuously for N minutes, takes an optional backup (`watchdog.idle_stop_backup = true`) and stops the stack cleanly. |
| **Low-Battery Protection** | `watchdog.low_battery_percent` | `15` (`0` = disabled) | Reads `/sys/class/power_supply/*`; if discharging at or below threshold, cleanly stops FoundryVTT before sudden power loss can corrupt LevelDB. |

Example — enable 90-minute idle auto-stop with automatic pre-stop backup:

```bash
foundryctl config set watchdog.idle_stop_minutes 90
foundryctl config set watchdog.idle_stop_backup true
foundryctl config set watchdog.low_battery_percent 15
```

### Live Container Telemetry

`foundryctl status` (and `state.json`) collects live container resource telemetry from Podman:

- `server.memory_mb` & `server.memory_limit_mb`
- `server.cpu_percent`
- `server.active_world`, `server.active_users`, `server.foundry_version`, `server.uptime_seconds`

This feeds both `foundryctl session check` and the companion Omarchy tray bar widget.

### Old-Laptop / Low-Spec Hardware Optimizations

Apply a curated hardware resource preset in one command without touching unrelated settings (such as tunnel hostnames or backup remotes):

```bash
foundryctl config profile low-spec   # 1280m RAM, 1.5 CPU, 896 MB V8 heap, 160m/0.5 CPU/GOMAXPROCS=1 auto tunnel, 30s poll, 120m idle stop
foundryctl config profile balanced   # Default laptop balance (1536m RAM, auto V8 heap, low-priority backups)
foundryctl config profile server     # Always-on host (3072m RAM, inhibit_sleep=false, battery guard off, full backup priority)
```

Additional low-spec safeguards:

- **V8 Heap Cap (`NODE_OPTIONS`)**: Automatically sets `--max-old-space-size` to `70%` of `server.memory_limit` (min `256` MB) or explicit `server.node_max_old_space_mb`, preventing Node.js from hitting hard cgroup OOM kills.
- **Tunnel Transport (`tunnel.protocol = "auto"`)**: `low-spec` keeps `tunnel.protocol = "auto"` so `cloudflared` negotiates QUIC by default — `http2` has been observed dropping large `1.68 MiB` `foundry.mjs` streams with HTTP/2 `INTERNAL_ERROR` on Cloudflare Named Tunnels, whereas `auto`/QUIC completes reliably.
- **Low-Priority Background Backups (`backup.low_priority = true`)**: Wraps `restic` (`backup`/`prune`/`check`) and `rclone` (`sync`/`copy`) with `ionice -c 3 -t` and `nice -n 15`, sets `GOMAXPROCS=2` for `restic`, and passes `--transfers 2` to `rclone` to avoid saturating slow SSDs or laptop CPUs.
- **Wi-Fi Power-Save Diagnostics (`wifi_power_save`)**: `foundryctl doctor` probes Linux wireless interfaces via `iw dev <iface> get power_save` and warns when power-save is enabled (with targeted advice for Marvell `mwifiex` UDP/WebSocket jitter and `tunnel.protocol = "http2"`).
