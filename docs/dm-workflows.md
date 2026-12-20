# DM Workflows

`foundryctl` is built around a Dungeon Master's real weekly cadence: fast pre-game launch, external verification before players click the link, zero-accident live session protection, clean cold post-session backups, and safe maintenance between sessions.

---

## Game-Night Session Loop

### 1. Start the Session

```bash
foundryctl session start --world curse-of-strahd --saga curse-of-strahd
```

In a single command, `session start` orchestrates:

1. **Preflight `doctor`** — aborts immediately if a hard configuration or Podman error exists.
2. **Default World Selection** — if `--world` is passed, updates `Config/options.json` before boot.
3. **Pre-Session Backup** — creates a `pre-session` snapshot using your configured backend (`tar` or `restic`) unless `--skip-backup` is passed.
4. **Stack + Watchdog Startup** — starts the Podman pod (`foundryctl-server` + `foundryctl-tunnel`), activates `systemd-inhibit`, starts the persistent watchdog (unless `--no-watchdog`), and waits for readiness.
5. **Clipboard Invite URL** — copies the public Cloudflare Tunnel URL (or local URL when `tunnel.mode = "none"`) to your clipboard unless `--no-copy` is passed.
6. **Optional Saga Companion** — if `--saga <campaign-id>` is provided and `saga` is installed, launches `saga open <campaign-id>` alongside FoundryVTT.

### 2. Verify Readiness Before Inviting Players

```bash
foundryctl session check
foundryctl session check --json
```

`session check` runs an external pre-game smoke test returning `ready_for_players: true|false`:

- **Local server health** (`/api/status`) and **active world** check
- **External HTTPS `/api/status` probe** over the public Cloudflare Tunnel URL
- **External WebSocket upgrade handshake** (verifying Socket.IO/WebSocket connectivity through Cloudflare)
- **Laptop power & battery check** (warns if discharging near `watchdog.low_battery_percent`)
- **Disk space & container RAM/CPU telemetry**

### 3. End the Session Cleanly

```bash
foundryctl session end --saga curse-of-strahd
```

1. **Active-Player Guard** — probes `/api/status` and refuses to stop if `active_users > 0` unless you confirm interactively or pass `--yes`.
2. **Clean Teardown** — stops the watchdog and Podman stack, releasing `systemd-inhibit` and removing mounted Podman secrets.
3. **Cold Post-Session Backup** — takes a clean, quiescent `post-session` snapshot (tagged with the Saga campaign slug when `--saga` is given) while LevelDB files are closed.
4. **Best-Effort Offsite Sync** — if `backup.rclone_auto_sync = true` (and `--no-sync` is not passed), automatically mirrors the new backup offsite via `rclone`.

---

## Live-Player Guardrails

Accidentally killing the server mid-combat corrupts momentum — and potentially LevelDB state. All disruptive lifecycle commands inspect `server.active_users`:

- `foundryctl stop`
- `foundryctl restart`
- `foundryctl upgrade`
- `foundryctl session end`

When `active_users > 0`:

- **Interactive terminal**: prompts for explicit confirmation before proceeding.
- **Non-interactive / `--json` mode**: fails cleanly with error code `active_users_connected` unless `--yes` (`-y`) is explicitly supplied.

---

## Managing Worlds, Modules, and Systems

### Worlds

```bash
foundryctl worlds list
foundryctl worlds create curse-of-strahd \
  --title "Curse of Strahd" \
  --system dnd5e \
  --set-default
foundryctl worlds set-default curse-of-strahd
```

### Compatibility-Gated Module & System Updates

FoundryVTT modules and game systems frequently break when updated against an older Foundry core version. `foundryctl` fetches remote manifests (with HTTPS + SSRF protection) and verifies compatibility against your installed Foundry core and game system versions **before** touching disk:

```bash
# 1. Dry-run compatibility check first
foundryctl systems update --all --check
foundryctl modules update --all --check

# 2. Apply compatible updates (takes an automatic pre-update safety backup)
foundryctl systems update --all
foundryctl modules update --all
```

- Incompatible updates are flagged (`status: "incompatible"`) and **automatically skipped** unless you explicitly pass `--force`.
- Archive extraction is guarded against zip-slip path traversal and zip-bomb size explosions.
- `modules enable` / `modules disable` respects Foundry v11+ LevelDB safety and never corrupts `Data/worlds/<id>/data/settings/`.

!!! tip "Best Practice: Update Between Sessions"
    Stop FoundryVTT (`foundryctl stop`) before running `systems update --all` or `modules update --all` so Foundry reloads freshly updated manifests cleanly on next start.

---

## Safe Container Upgrades & Rollbacks

Check whether newer `felddy/foundryvtt` or `cloudflare/cloudflared` container images are available without pulling:

```bash
foundryctl upgrade --check
```

Apply an upgrade safely:

```bash
foundryctl upgrade
```

`foundryctl upgrade`:

1. Checks active players (requires `--yes` if players are connected).
2. Stops the running stack cleanly.
3. Takes a cold `pre-upgrade` backup and records the exact OCI `image_digests` in backup metadata.
4. Pulls the configured server and tunnel images.
5. Restarts the stack if it was running previously (unless `--no-restart` is passed).

### Rolling Back a Bad Upgrade

If a new FoundryVTT release breaks critical modules:

```bash
# 1. Find the pre-upgrade backup ID
foundryctl backup list

# 2. Pin server.image and tunnel.image in config.toml to the exact digests from that backup
foundryctl upgrade --rollback <backup-id>

# 3. Restore data and restart on the pinned previous release
foundryctl stop --yes
foundryctl backup restore <backup-id> --yes
foundryctl start
```

---

## Pre-Game Media Bandwidth Audit

Heavy uncompressed battlemaps, WAV soundtracks, or raw MP4 scenes can stall remote players over home upload links. Audit `Data/` before game night:

```bash
foundryctl assets audit --min-mb 2 --top 20 --upload-mbps 10
foundryctl assets audit --json
```

`assets audit`:

- Walks `Data/` safely with `followlinks=False` (never follows symlinks outside Foundry data).
- Classifies **images**, **audio**, and **video** files exceeding `--min-mb` (default `2.0` MiB).
- Estimates per-player transfer times at your configured `--upload-mbps` (default `10.0` Mbps).
- Prints actionable optimization tips (`WebP` for maps, `Opus/Ogg` for audio, `WebM` for animated scenes, or S3/Cloudflare R2 offloading).

### Offloading Heavy Assets to Cloudflare R2 (Free Tier)

To serve heavy battlemaps, tokens, and DDB Importer libraries from Cloudflare's edge instead of your home upload link (Cloudflare R2 offers 10 GB storage and zero egress fees):

```bash
# 1. Guided wizard: saves assets.r2_account_id / assets.r2_bucket, stores R2_ACCESS_KEY_ID & R2_SECRET_ACCESS_KEY (0600), and prints borderless raw CORS JSON (auto-copied to clipboard)
foundryctl assets setup-r2

# 2. Preview and copy Data/ddb-images (or any Data/<subdir>) to R2 via rclone (never deletes existing bucket files)
foundryctl assets sync-r2 --subdir ddb-images --dry-run
foundryctl assets sync-r2 --subdir ddb-images

# 3. Restart FoundryVTT to mount /run/secrets/aws.json (0400) via FOUNDRY_AWS_CONFIG
foundryctl restart
```

- `foundryctl assets setup-r2` prints borderless raw CORS JSON so it can be pasted cleanly into Cloudflare and auto-copies it to your clipboard (`wl-copy`/`xclip`, best-effort).
- `foundryctl start` / `restart` streams the FoundryVTT v13/v14 S3 config (`region: "auto"`, `forcePathStyle: true`, `buckets: [...]`) into a `0400` Podman secret (`foundryctl-aws-config`) — credentials never touch disk inside `/data`.
- `foundryctl assets sync-r2` configures `rclone` on the fly via environment variables (no manual `rclone config` needed), uses `rclone copy` with `ionice`/`nice` low-priority throttling when `backup.low_priority = true`, and rejects `..` or symlinked paths.
- `foundryctl doctor` checks `assets_r2` whenever `assets.r2_account_id` or `assets.r2_bucket` is set.

!!! tip "Public Access & Custom Domain"
    `<account_id>.r2.cloudflarestorage.com` is the private S3 API endpoint used by FoundryVTT to upload and list files. For players' browsers to fetch assets directly, connect a **Custom Domain** (e.g. `assets.example.com`, which adds free full Cloudflare CDN caching) or enable the **Public Development URL** (`pub-*.r2.dev`) under **R2 → Bucket → Settings**.
