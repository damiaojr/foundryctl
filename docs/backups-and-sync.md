# Backups & Offsite Sync

FoundryVTT v11+ stores worlds, actors, journals, and module settings inside **LevelDB** databases. `foundryctl` protects campaign data with pluggable local backends (`tar` or `restic`), integrity verification, atomic restores, and local-first `rclone` offsite mirroring.

---

## Choosing a Backup Backend

=== "Tar Archives (`tar` — Default)"

    Zero extra dependencies. Creates self-contained `.tar.gz` (or `.tar.zst` when `zstd` is installed) archives with companion `.json` metadata & SHA-256 checksum sidecars in `~/.local/share/foundryctl/backups/`.

    ```bash
    # Switch to faster, smaller zstd compression (optional)
    foundryctl config set backup.compression zstd

    # Create a full backup
    foundryctl backup create --label pre-session

    # List and inspect backups
    foundryctl backup list
    ```

    - Automatic retention pruning governed by `backup.retain` (default `10`).
    - Pin important milestones (`--pin` or `backup.protected_labels`) so retention pruning never deletes them.

=== "Restic (`restic` — Encrypted & Deduplicated)"

    Ideal for large media-heavy campaigns or direct cloud repositories (`local path`, `s3:`, `b2:`, `rclone:`, `sftp:`). Deduplicates unchanged maps and audio across snapshots with end-to-end encryption.

    ```bash
    # 1. Store your repository encryption passphrase in 0600 secrets.env
    foundryctl secrets set RESTIC_PASSWORD

    # 2. Initialize the repository and save backup.restic_repository
    foundryctl backup restic-init --repo ~/.local/share/foundryctl/restic-repo

    # 3. Make restic the default backend (or pass --backend restic per command)
    foundryctl config set backup.backend restic

    # 4. Create a deduplicated snapshot
    foundryctl backup create --label pre-session
    ```

    !!! tip "Session Integration & 0ms Status Cache"
        `foundryctl session start` and `foundryctl session end` automatically honor `backup.backend` (dispatching to `restic` or `tar` seamlessly). Restic snapshot counts and latest timestamps are cached atomically (`0600`) in `~/.local/state/foundryctl/restic-backups-summary.json` whenever `restic` runs (`backup`, `list`, `prune`, `verify`, `doctor`), so `foundryctl status` reports restic backup summaries in 0ms without spawning `restic`.

---

## Snapshot Scopes, Quiescing, and Pinning

| Flag | Effect |
| --- | --- |
| `--world-only` | Fast snapshot capturing only `Config/` and `Data/worlds/` (skips heavy `modules/`, `systems/`, and shared media libraries). |
| `--quiesce` | Stops FoundryVTT before archiving so LevelDB files are completely closed, then restarts FoundryVTT afterward. |
| `--pin` | Marks the snapshot as pinned so retention pruning (`backup.retain`) skips it. |
| `--compression gzip\|zstd` | Overrides `backup.compression` for a `tar` backup. |
| `--backend tar\|restic` | Overrides `backup.backend` for a single invocation. |
| `--no-sync` | Skips automatic post-backup `rclone` sync even if `backup.rclone_auto_sync = true`. |

Example — take a pinned, cold world-only milestone snapshot before a major campaign arc:

```bash
foundryctl backup create \
  --label act-2-finale \
  --world-only \
  --quiesce \
  --pin \
  --compression zstd
```

!!! warning "Live vs. Cold Backups"
    Taking a backup while FoundryVTT is running is fast and convenient, but LevelDB writes may be in flight. Use `--quiesce` for guaranteed-cold snapshots, or rely on `foundryctl session end` and `foundryctl upgrade`, which always stop the stack before taking their cold snapshots.

---

## Verifying Backups

Never assume a backup is restorable until it is verified:

```bash
foundryctl backup verify <backup-id>
foundryctl backup verify <backup-id> --backend restic --json
```

- **`tar` backend**: verifies the `.json` sidecar SHA-256 digest, inspects every tar member for path-safety (blocking path traversal, absolute paths, device nodes, and symlink/hardlink escapes), and confirms `Config/` or `Data/worlds/` presence.
- **`restic` backend**: confirms the snapshot ID exists and runs `restic check` repository integrity verification.

---

## Atomic LevelDB-Safe Restore

```bash
foundryctl backup restore <backup-id> --yes
```

What happens under the hood:

1. **Integrity & Safety Validation** — verifies SHA-256 checksums and tar member safety (unless `--allow-unverified` is explicitly passed for a legacy tar lacking a `.json` sidecar).
2. **Server Stop** — stops FoundryVTT (default `--stop-server`) so open LevelDB handles cannot corrupt the restored tree.
3. **Automatic `pre-restore` Safety Backup** — takes a safety backup of your current data directory before replacing anything (skip with `--no-pre-backup`).
4. **Clean Atomic Swap** — extracts into a staging directory and swaps cleanly so a failed restore never leaves half-written campaign data.

---

## Local-First Offsite Sync with `rclone`

Instead of waiting on slow cloud uploads during game night, `foundryctl` supports a **local-first** offsite strategy:

- **Fast local backups** land immediately on disk (`tar` directory or local `restic` repository).
- **`rclone` mirrors them offsite** to any `rclone`-supported cloud provider (OneDrive, Google Drive, Backblaze B2, Cloudflare R2, S3, Proton Drive, Dropbox, SFTP, etc.).

### Setup

```bash
# 1. Configure a cloud remote once with rclone
rclone config

# 2. Point foundryctl at a dedicated subdirectory (root targets like `gdrive:` are rejected!)
foundryctl config set backup.rclone_remote gdrive:foundry-backups

# 3. Optional: cap upload bandwidth so cloud sync never saturates your connection
foundryctl config set backup.rclone_bwlimit 10M

# 4. Preview with --dry-run, then run your first push
foundryctl backup sync --dry-run
foundryctl backup sync

# 5. Optional: enable best-effort automatic sync after `backup create` and `session end`
foundryctl config set backup.rclone_auto_sync true
```

### Safety Defenses in `backup sync`

- **Subdirectory Enforcement** — refuses root-only targets (`gdrive:` or `gdrive:/`) and `..` traversal so a misconfiguration can never wipe an entire cloud drive.
- **Empty-Source Wipe Protection** — before running `rclone sync` (push), verifies that the local `restic` repo contains a valid `config` file or that the local `tar` directory contains at least one `.tar.gz`/`.tar.zst` archive. Never mirrors an empty directory over your remote backups.
- **Dedicated Lock Isolation** — uses its own `rclone.lock` (`fcntl`) instead of `stack.lock`, so background cloud uploads never block `start`, `stop`, or `status`.
- **Best-Effort Auto-Sync** — if your laptop is offline during `session end`, the local cold backup still succeeds cleanly and auto-sync records the warning in `~/.local/state/foundryctl/rclone-sync.json` (`0600`).

### Disaster Recovery (`--pull`)

Restoring onto a fresh laptop or after local disk loss uses **`rclone copy`** (never `rclone sync` in pull mode, so existing local files are never deleted):

```bash
# 1. Configure the same backup.backend and backup.rclone_remote (and RESTIC_PASSWORD if restic)
foundryctl config set backup.rclone_remote gdrive:foundry-backups

# 2. Pull backups safely from cloud to local storage
foundryctl backup sync --pull --yes

# 3. Verify and restore the latest snapshot
foundryctl backup list
foundryctl backup verify <backup-id>
foundryctl backup restore <backup-id> --yes
```

---

## Backup Configuration Keys

| Key | Default | Description |
| --- | --- | --- |
| `backup.backend` | `"tar"` | Active backend: `"tar"` or `"restic"`. |
| `backup.compression` | `"gzip"` | Compression for `tar` backups: `"gzip"` or `"zstd"`. |
| `backup.retain` | `10` | Number of unpinned `tar` backups to retain (`1..500`). |
| `backup.protected_labels` | `[]` | Backup labels automatically protected from retention pruning. |
| `backup.restic_repository` | `null` | Restic repository path or URI (e.g. `~/.local/share/foundryctl/restic-repo` or `s3:...`). |
| `backup.stale_warning_days` | `7` | `doctor` warns when the latest backup is older than this many days (`0` disables). |
| `backup.rclone_remote` | `null` | Offsite target in `<remote>:<non_empty_subdir>` format. |
| `backup.rclone_auto_sync` | `false` | Automatically run best-effort `backup sync` after `backup create` and `session end`. |
| `backup.rclone_bwlimit` | `null` | Optional `rclone --bwlimit` cap (e.g. `"10M"`, `"500k"`, `"2.5G"`). |
