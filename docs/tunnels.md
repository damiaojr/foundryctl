# Cloudflare Tunnels

`foundryctl` exposes your local FoundryVTT server over HTTPS without opening router ports, configuring dynamic DNS, or managing TLS certificates by running a hardened `cloudflare/cloudflared` sidecar inside the same rootless Podman pod.

Three modes are supported via `tunnel.mode`:

- **`quick`** (default) — Zero-config ephemeral `https://<random>.trycloudflare.com` URL.
- **`named`** — Permanent custom domain (e.g. `https://vtt.example.com`) via Cloudflare Zero Trust.
- **`none`** — Local-only (`http://127.0.0.1:30000`), no tunnel sidecar container started.

---

## Quick Tunnel vs. Named Tunnel

=== "Quick Tunnel (`quick` — Zero Config)"

    Works out of the box with no Cloudflare account required. Each `start` or `tunnel restart` allocates a fresh `https://<random>.trycloudflare.com` URL.

    ```bash
    foundryctl config set tunnel.mode quick
    foundryctl start
    foundryctl url --copy
    ```

    - Ideal for ad-hoc one-shots, testing, or playing without owning a domain.
    - `foundryctl` discovers the ephemeral URL automatically from cloudflared's loopback metrics endpoint (`/quicktunnel`), falling back to container logs if needed.

=== "Named Tunnel (`named` — Permanent Domain)"

    Best for ongoing campaigns where players bookmark a single permanent URL like `https://vtt.example.com`.

    1. In **Cloudflare Dashboard → Networks → Tunnels** (or **Zero Trust → Networks → Tunnels**), create a **Cloudflared** tunnel, click **Docker**, and copy the `eyJ...` token after `--token `.
    2. Run `foundryctl tunnel setup-named` (or pass `--token-stdin` non-interactively) and start the stack so `cloudflared` connects and Cloudflare enables the **Continue** button:

        ```bash
        foundryctl tunnel setup-named
        ```

        Or non-interactively via stdin (tokens are never accepted as plain CLI flags so they never appear in `ps` or shell history):

        ```bash
        printf '%s\n' "$TOKEN" | foundryctl tunnel setup-named \
          --hostname vtt.example.com \
          --token-stdin
        ```

        Then start (or restart) `foundryctl` so the tunnel establishes an edge connection:

        ```bash
        foundryctl start
        ```

    3. Click **Continue** in Cloudflare, add the **Published application route** (`vtt.example.com` → Service Type **`HTTP`** → URL **`http://127.0.0.1:30000`**), and verify external HTTPS + WebSocket reachability:

        ```bash
        foundryctl session check
        ```

    `tunnel setup-named` validates the FQDN, stores `CLOUDFLARE_TUNNEL_TOKEN` inside `0600` `~/.config/foundryctl/secrets.env` (mounted into `cloudflared` via a `0400` Podman secret), sets `tunnel.mode = "named"` and `tunnel.hostname`, and runs `doctor`.

=== "Local Only (`none`)"

    Disable public exposure completely when running offline or on a LAN:

    ```bash
    foundryctl config set tunnel.mode none
    foundryctl restart
    foundryctl url --local
    ```

---

## Loopback Metrics & Readiness Probes (`/ready`)

Instead of relying solely on fragile log scraping, `foundryctl` starts `cloudflared` with its metrics server bound strictly to loopback inside the pod (`--metrics 127.0.0.1:<metrics_port>`, default `2000`):

- **`GET http://127.0.0.1:2000/ready`** — confirms live edge connections to Cloudflare before reporting `tunnel.state = "connected"`.
- **`GET http://127.0.0.1:2000/quicktunnel`** — retrieves the active Quick Tunnel hostname cleanly in JSON.

!!! note "Port Collision Prevention"
    `config.toml` validation strictly forbids setting `tunnel.metrics_port` equal to `server.port`. If port `2000` is already in use on your host, change it with:

    ```bash
    foundryctl config set tunnel.metrics_port 2024
    ```

---

## Transport Protocol (`tunnel.protocol`)

`cloudflared` negotiates QUIC (UDP) or HTTP/2 (TCP) automatically by default (`tunnel.protocol = "auto"`). Some restrictive hotel, campus, mobile hotspot, or corporate Wi-Fi networks block UDP port `7844`, causing QUIC tunnels to stall or flap.

Force HTTP/2 over TCP in one command:

```bash
foundryctl config set tunnel.protocol http2
foundryctl tunnel restart
```

Valid values: `"auto"` (default), `"http2"`, `"quic"`.

!!! warning "Prefer `auto` (QUIC) Unless UDP `7844` Is Blocked"
    `"auto"` (QUIC) is strongly recommended whenever UDP port `7844` is open. Forcing `"http2"` can cause `HTTP/2 INTERNAL_ERROR` stream resets on large Foundry bundles (such as `scripts/foundry.mjs`, ~1.7 MiB gzipped); use `"http2"` only on networks that strictly block UDP `7844`.

---

## Decoupled Tunnel Restart

If Cloudflare drops a connection or you want to rotate a Quick Tunnel URL mid-session **without** rebooting FoundryVTT or unloading your active world:

```bash
foundryctl tunnel restart
```

`tunnel restart` recreates only the `foundryctl-tunnel` sidecar inside `foundryctl-pod` and waits for `/ready` while `foundryctl-server` stays untouched.

---

## Admin-Key Exposure Guardrail

!!! warning "Public Exposure Protection"
    FoundryVTT ships without an Administrator Password on first boot. Exposing an unprotected setup screen to a public Cloudflare URL lets anyone on the internet claim your server.

Before starting with `tunnel.mode` set to `quick` or `named`, `foundryctl start` and `foundryctl session start` verify that either:

- `FOUNDRY_ADMIN_KEY` is configured in `~/.config/foundryctl/secrets.env`, **or**
- `Config/admin.txt` already exists from a prior FoundryVTT setup.

If neither exists, startup is refused with a clear remediation hint:

```bash
foundryctl secrets set FOUNDRY_ADMIN_KEY
```

You can override this safeguard intentionally (for example, during initial testing) with `--allow-unprotected`.

---

## Tunnel Configuration Keys

| Key | Default | Description |
| --- | --- | --- |
| `tunnel.mode` | `"quick"` | `"quick"`, `"named"`, or `"none"`. |
| `tunnel.image` | `"docker.io/cloudflare/cloudflared:latest"` | OCI image reference for the tunnel sidecar. |
| `tunnel.hostname` | `null` | Public FQDN when `tunnel.mode = "named"` (e.g. `"vtt.example.com"`). |
| `tunnel.protocol` | `"auto"` | Cloudflared transport protocol: `"auto"`, `"http2"`, or `"quic"`. |
| `tunnel.metrics_port` | `2000` | Loopback port for cloudflared's `--metrics` server (`1024..65535`). |
| `tunnel.url_timeout_seconds` | `45` | Seconds to wait for tunnel readiness / Quick Tunnel URL (`5..300`). |
| `tunnel.memory_limit` | `"256m"` | Container memory limit for `foundryctl-tunnel`. |
| `tunnel.cpu_limit` | `null` | Optional CPU quota passed as `--cpus` to `foundryctl-tunnel` (e.g., `0.5` in `low-spec`). |
| `tunnel.gomaxprocs` | `null` | Optional Go `GOMAXPROCS` cap for `cloudflared` (`1..32`, e.g., `1` in `low-spec`). |
| `tunnel.pids_limit` | `128` | Max PIDs for `foundryctl-tunnel`. |
