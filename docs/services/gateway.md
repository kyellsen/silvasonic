# Gateway Service

> **Status:** planned - Not implemented · **Tier:** 1 · **Instances:** Single · **Ports:** 8080 (HTTP dev) / 80 (prod); HTTPS 8443 (dev) / 443 (prod) TO-BE with v0.12.0, not published while Caddy serves only port 80
>
> [!WARNING]
> **Drift Warning:** This is an illustrative TO-BE specification. Directory structures, ports, and Caddyfile details are placeholders and subject to change during actual implementation.

**TO-BE:** Caddy-based reverse proxy providing a unified entry point, HTTPS termination, internal routing, and authentication for all Silvasonic web services.

---

## 1. The Problem / The Gap

*   **Single Entry Point:** The system runs multiple web services (Web-Interface, Icecast). Users should not need to remember individual ports — everything must be accessible via one hostname.
*   **Security:** A central point for TLS termination and authentication (Basic Auth or mutual TLS) is required, especially for field-deployed devices accessible over Tailscale.

## 2. User Benefit

*   **Ease of Use:** Access the entire system via `https://silvasonic.local` — the Gateway routes requests transparently to the correct backend.
*   **Performance:** Caddy handles static asset compression (gzip/brotli) and caching efficiently.
*   **Security:** Automatic HTTPS (via Caddy's built-in ACME support) without manual certificate management.

## 3. Core Responsibilities

### Inputs

*   **HTTP/HTTPS Requests:** From user browsers, external API clients, and Tailscale-tunneled connections.

### Processing

*   **Reverse Proxying:** Path-based routing to internal services (e.g., `/` → Web-Interface, `/stream` → Icecast).
*   **TLS Termination:** Handles HTTPS; backends communicate over plain HTTP on the internal network. Tailscale HTTPS is used for true valid certificates on `.local`/tailnet domains.
*   **Authentication:** Enforces custom login page authentication for the frontend (falling back to Basic Auth/Tailscale ACLs where custom auth isn't supported).
*   **Compression & Caching:** Automatic gzip/brotli for static assets.

### Outputs

*   **HTTP/HTTPS Responses:** Proxied responses from internal services.

## 4. Operational Constraints & Rules

| Aspect           | Value / Rule                                                           |
| ---------------- | ---------------------------------------------------------------------- |
| **Immutable**    | No — long-running server, but config-driven (Caddyfile reload)         |
| **DB Access**    | No                                                                     |
| **Concurrency**  | High — async I/O, handles many concurrent connections                  |
| **State**        | Stateless (request routing) + TLS certificate state (`caddy_data`)     |
| **Privileges**   | Rootless (AS-IS: binds to 80 inside the container, 443 with TLS in v0.12.0, Podman maps them to host ports; TO-BE after v0.13.0: native systemd unit, [ADR-0042](../adr/0042-native-units-rust-first.md)) |
| **Resources**    | Low — minimal CPU and memory footprint                                 |
| **QoS Priority** | `oom_score_adj=300` — Tier 1, above the Recorder (ADR-0020 §2.3) |

> [!NOTE]
> In production, the Gateway is the **only** service exposing ports to the host: 80 today, 443 with TLS (TO-BE, v0.12.0). All other services communicate exclusively via the internal `silvasonic-net` Podman network (AS-IS; TO-BE after v0.13.0, station services run as native systemd units without containers, [ADR-0042](../adr/0042-native-units-rust-first.md)).

## 5. Configuration & Environment

| Variable / Mount                | Description                        | Default / Example                                            |
| ------------------------------- | ---------------------------------- | ------------------------------------------------------------ |
| `SILVASONIC_GATEWAY_HTTP_PORT`  | Host-exposed HTTP port             | `8080` (dev) / `80` (prod)                                   |
| `SILVASONIC_GATEWAY_HTTPS_PORT` | Host-exposed HTTPS port (TO-BE, v0.12.0; not in `compose.yml` yet) | `8443` (dev) / `443` (prod)                                  |
| `SILVASONIC_DOMAIN_NAME`        | Hostname for the station           | `silvasonic.local`                                           |
| Caddyfile mount                 | Caddy configuration (read-only)    | `./services/gateway/Caddyfile:/etc/caddy/Caddyfile:ro,z`     |
| Named Volume                    | TLS certificates (ACME), persisted | `caddy_data:/data`                                           |
| Named Volume / Tmpfs            | Caddy runtime config state         | `caddy_config:/config`                                       |
| Log mount                       | Caddy access/error logs            | `${SILVASONIC_WORKSPACE_PATH}/gateway/logs:/var/log/caddy:z` |

> [!NOTE]
> Caddy's `/data` (certificates) is an explicit exception in ADR-0006 and uses a **Named Volume** for safe persistence, similar to the database.

### Example Caddyfile Structure (MVP)

```caddyfile
# For local dev without Tailscale: http://silvasonic.local
# For field deployed with Tailscale: https://silvasonic.tailnet-xyz.ts.net

{$SILVASONIC_DOMAIN_NAME:silvasonic.local} {
    # Logging
    log {
        output file /var/log/caddy/access.log
    }

    # Proxy root to Web-Interface
    handle /* {
        reverse_proxy web_interface:8000
    }

    # Proxy live stream to Icecast
    handle /stream/* {
        reverse_proxy icecast:8080
    }
}
```

## 6. Technology Stack

*   **Base Image:** `caddy:2-alpine`
*   **Web Server:** Caddy 2 — automatic HTTPS, simple Caddyfile configuration
*   **Build File:** `services/gateway/Containerfile`

> [!NOTE]
> Gateway is **not a Python service** — it has no `pyproject.toml`, no `silvasonic.*` package, and does not use the `SilvaService` base class. It is a pure infrastructure container with a Caddyfile configuration.

## 7. Open Questions & Future Ideas

*   Rate limiting for external access via Tailscale.
*   Custom Login Page integration: Caddy supports `forward_auth` which could bounce unauthenticated users to a custom FastAPI login page (Web-Interface) instead of the ugly browser-native Basic Auth popup.
*   Alternatives considered and rejected: Nginx (config too verbose for single-appliance use case), Traefik (overkill for a single-node deployment).

## 8. Out of Scope

*   **Does NOT** run application logic (Web-Interface's job).
*   **Does NOT** generate HTML or serve a UI (Web-Interface's job).
*   **Does NOT** store data (Database's job).
*   **Does NOT** manage hardware or containers (Controller's job).
*   **Does NOT** handle internal service messaging (Redis's job).
*   **Does NOT** stream audio (Icecast's job — Gateway only proxies to it).

## 9. References

*   [Port Allocation](../arch/port_allocation.md) — Gateway on port 8080 (dev), 80 (prod); HTTPS 8443/443 TO-BE
*   [ADR-0003](../adr/0003-frontend-architecture.md) — Frontend Architecture
*   [ADR-0006](../adr/0006-bind-mounts-over-volumes.md) — Bind Mounts vs. Named Volumes
*   [Glossary: Gateway](../glossary.md) — canonical definition
*   [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md) — milestone (v0.7.0)
