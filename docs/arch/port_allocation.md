# Port Allocation

> **Status:** Normative (Mandatory) · **Implemented:** Partial (since v0.1.0) — Redis (6379), Controller (9100), Processor (9200), API (8000), Fleet-Agent (9300), Gateway HTTP (80/8080) are AS-IS; Database is SQLite (no port) and the native Recorder opens no TCP port (network-isolated)
> **Scope:** System-wide port scheme

All Silvasonic services use a consistent port scheme. `.env` chooses the host ports; the internal ports are fixed in `compose.yml`.

## Port Table

| Service                | Internal Port | Host Port (Dev) | `.env` Variable                 | Status             |
| ---------------------- | ------------- | --------------- | ------------------------------- | ------------------ |
| **Redis**              | 6379          | 6379            | `SILVASONIC_REDIS_PORT`         | ✅ Implemented |
| **Controller**         | 9100          | 9100            | `SILVASONIC_CONTROLLER_PORT`    | ✅ Implemented      |
| **API** (Station API)  | 8000          | 8000            | `SILVASONIC_API_PORT`           | 🚧 Partial (v0.10.0) |
| **Processor**          | 9200          | 9200            | `SILVASONIC_PROCESSOR_PORT`     | ✅ Implemented  |
| **Fleet-Agent** (Health) | 9300        | —               | — (internal only)               | ✅ Implemented (ADR-0047) |
| **Recorder** (Native)  | —             | —               | — (no TCP port; status file at `/run/silvasonic/<id>/status.json`) | ✅ Implemented (ADR-0042, ADR-0051) |
| **BirdNET** (Health)   | 9500          | —               | — (internal only)               | 📋 Planned     |
| **Bats** (Health)      | 9500          | —               | — (internal only)               | 🚧 Partial (v0.15.0) |
| **Weather** (Health)   | 9500          | —               | — (internal only)               | 📋 Planned     |
| Gateway (Caddy) HTTP   | 80            | 8080            | `SILVASONIC_GATEWAY_HTTP_PORT`  | ✅ Implemented |
| Gateway (Caddy) HTTPS  | 443           | 8443            | `SILVASONIC_GATEWAY_HTTPS_PORT` | 📋 Planned (v0.12.0): not published until Caddy serves 443 |
| **Icecast**            | 8080          | 8080            | `SILVASONIC_ICECAST_PORT`       | 📋 Planned     |

> **Note:** Tailscale creates a VPN overlay — no dedicated ports needed.

> **Note:** Port `8000` was reserved for the Web-Interface, which no longer runs a process of its own ([ADR-0036](../adr/0036-svelte-spa-frontend.md)); the API took it. Until the API authenticates ([ADR-0034](../adr/0034-authentication-and-authorization.md)) its host port must stay on the internal bind address; the network reaches it through the Gateway (`/api/`).

> **Note (AS-IS):** A `.env` variable chooses only the host port. The Controller, the Processor and the API also read their `SILVASONIC_*_PORT` variable as their own listen port (pydantic-settings) and load `.env` through `env_file:`, so `compose.yml` pins the internal port under `environment:` (Controller `9100`, Processor `9200`, API `8000`), which wins over `env_file:`. The port mapping, the healthcheck and the Gateway address that fixed port; `tests/unit/test_compose_ports.py` keeps the pin, the mapping and the healthcheck in step.

## Principles

1. **Standard ports** for well-known services (Redis 6379, HTTP 80/443)
2. **`80XX` range** for web-facing services (API 8000, Icecast 8080; 8001 was the retired Web-Mock)
3. **`91XX` range** for Silvasonic service APIs (Controller 9100, Processor 9200)
4. **`9500`** unified internal health port for services without their own API
5. All host-exposed ports configurable via `.env`; internal ports are fixed in `compose.yml`
6. **Only the Gateway listens on the network.** Every other host port binds to `SILVASONIC_INTERNAL_BIND_ADDRESS` (default `127.0.0.1`): reachable from the device itself for development, not from the LAN. Remote access goes through the Gateway and its authentication.
7. **No internal port collisions** — each service uses a unique internal port to avoid confusion

## Health Port Convention

- Services **with an API** (Controller, API): Health is a route on the API port (`/healthy` on `9100`, `8000`)
- Containerized Tier 2 workers **without an API** (BirdNET, Bats, Weather): Use `silvasonic.core.health` on default port `9500`
- Compose health checks run **inside** the container — no host port needed
- The native Rust Recorder runs with network isolation (`PrivateNetwork=yes`), opens no TCP port, and reports health via `<SILVASONIC_RUNTIME_PATH>/<instance_id>/status.json`

## Production vs. Development

- **Production**: Only Caddy exposes ports (80 today, 443 with TLS in v0.12.0 — requires `net.ipv4.ip_unprivileged_port_start=80` in `/etc/sysctl.conf` or override via `.env`). All other services communicate via the internal `silvasonic-net` Podman network.
- **Development**: Gateway uses 8080 (rootless-safe; 8443 with TLS in v0.12.0). Controller (9100), Processor (9200), API (8000), Redis (6379) exposed on localhost for debugging. The native Recorder has no TCP port.
