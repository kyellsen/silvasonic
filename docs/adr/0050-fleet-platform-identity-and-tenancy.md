# ADR-0050: Fleet Platform Identity, Tenancy and Remote Access (Stage 2)

> **Status:** Proposed • **Date:** 2026-12-09 (three-role baseline `viewer` / `operator` / `admin` confirmed by Kyell on 2026-12-09; full ADR to be accepted before exposing a public fleet VM in Fleet Stage 2)
> **Related:** [ADR-0034](0034-authentication-and-authorization.md), [ADR-0035](0035-https-and-certificates.md), [ADR-0044](0044-rollout-and-updates.md), [ADR-0047](0047-fleet-stage-1-status-reports.md), [Fleet Server Deployment](../deployment/fleet_server.md)

*Note 2026-12-25:* that the platform runs in containers, lives in `central/` and shows the public an application of its own is decided in [ADR-0058](0058-central-applications.md). The rest of this record is still proposed.

## 1. Context & Problem

[ADR-0047](0047-fleet-stage-1-status-reports.md) (Fleet Stage 1) covers Kyell's own stations on `brain` with its Console reachable from the tailnet only and no user accounts. As Silvasonic grows to external operators, research groups and agencies on a hosted Hetzner VM (`https://fleet.silvasonic.de`), four requirements arise that deliberately do not belong on a local Raspberry Pi station ([ADR-0034](0034-authentication-and-authorization.md)):

1. **Modern web authentication:** Passkeys (WebAuthn), TOTP + recovery codes, e-mail invitations/account recovery, and institutional SSO (OIDC/SAML brokering for universities and public agencies).
2. **Multi-organisation separation with a minimal initial role model:** private single-station users, research labs and agencies share one hosted platform without seeing each other's stations, while starting with only three understandable roles and leaving clean room for finer project/station roles later.
3. **Remote access without VPN lock-in:** regular users must be able to view status, detections, statistics and manage station settings from anywhere in a browser without installing Tailscale or opening router ports.
4. **Product-family alignment with Arbosphere:** users operating both Silvasonic Fleet and Arbosphere should be able to sign in with one identity without coupling the two codebases through a shared Python auth package.

## 2. Decision

**We propose:** the public Fleet Stage 2 platform runs containerised (Podman Quadlet/Compose) on a hosted VM, cleanly splits **authentication (external FOSS OIDC IdP)** from **authorization and tenancy (Fleet API)**, starts with the same **three roles** as the station (`viewer` / `operator` / `admin`) inside an extensible organisation model, and uses outbound HTTPS as the primary remote access path while keeping Tailscale strictly optional.

### 2.1 Authentication via Self-Hosted FOSS OIDC IdP ("Arbo-ID")

*   **No hand-rolled 2FA, Passkeys or SSO:** matching Arbosphere's rule (`FT-03.R-25`), Passkeys (WebAuthn), TOTP + recovery codes, e-mail verification/reset and institutional OIDC/SAML brokering are delegated to a dedicated self-hosted FOSS OIDC Identity Provider container on the Hetzner infrastructure.
*   **Candidates:**
    *   **ZITADEL** *(preferred for product + multi-org)*: Apache-2.0, Go binary + PostgreSQL (~150–250 MB RAM), native organisations/multi-tenancy, Passkeys, TOTP, OIDC/SAML brokering, audit log.
    *   **Keycloak** *(conservative fallback)*: Apache-2.0, global institutional standard (DFN-AAI / universities / agencies), heavier JVM/Quarkus footprint (~500–800 MB RAM).
*   **Backend-for-Frontend (BFF) session pattern:** the Fleet API integrates the IdP via `authlib` (BSD-3-Clause) using OIDC Authorization Code Flow + PKCE, then issues its own server-side `HttpOnly; Secure; SameSite=Strict` `__Host-` session cookie. The browser SPA never holds JWTs in `localStorage`.
*   **Shared across the product family by protocol, not by Python library:** the same "Arbo-ID" OIDC IdP can serve both `https://fleet.silvasonic.de` and `https://app.arbosphere.de`. Self-hosted fleet instances can plug in any standard OIDC provider or run single-owner local auth. **SMS 2FA is explicitly excluded.**

### 2.2 Authorization & Tenancy: Three Roles, Extensible from Day One

*   **Same three hierarchical roles as [ADR-0034](0034-authentication-and-authorization.md) (confirmed by Kyell on 2026-12-09):**
    *   `viewer` (*Nur Lesen*) — read stations, status, timelines, detections, alerts and exports; manage own read-only tokens.
    *   `operator` (*Lesen & Schreiben*) — everything `viewer` may, plus operational actions (acknowledge alerts, review detections, later operate stations in scope).
    *   `admin` (*Admin*) — everything `operator` may, plus organisation settings, members & roles, station tokens (`sft_`), alarm channels and rollout channel assignments.
*   **Extensible schema without premature complexity:**
    *   When user accounts are added to the fleet server, the schema introduces `organization`, `membership(user_id, organization_id, role)` and `station.organization_id` from day one — initially seeded with a single default organisation for single-operator deployments.
    *   Future finer-grained roles or per-project/per-station scoping (e.g., `project_operator`, `guest`, `auditor` limited to stations 1–4 of a thesis project) attach via an optional `station_group_membership` / grant table without breaking existing roles or API routes.
    *   Every route declares `x-required-role` in `docs/api/fleet-openapi.yaml`, enforced by generated role and tenant-isolation tests (mirroring Arbosphere `FT-03`: cross-organisation IDs return `404`, never `403`).
*   **Token separation:**
    *   **Station tokens (`sft_`):** device-bound to one `station_id` ([ADR-0047 §2.3](0047-fleet-stage-1-status-reports.md#23-station-token)); never carry human roles.
    *   **Personal fleet API tokens (`sfp_`):** same construction as `sst_` ([ADR-0034](0034-authentication-and-authorization.md)) — SHA-256 hashed, capped at owner's current role, optional `read_only` / `scopes`, mandatory expiry, and `session_required` for user/role/membership writes.
*   **Database engine for Stage 2:** while Stage 1 on `brain` uses SQLite in WAL mode ([ADR-0047 §2.5](0047-fleet-stage-1-status-reports.md#25-what-the-server-stores)), a public multi-organisation Stage 2 platform collecting detections and user sessions should adopt **PostgreSQL 18 with Row-Level Security** (matching Arbosphere's proven tenancy defence-in-depth).

### 2.3 Remote Access & Support Boundary

*   **Primary remote access via Fleet HTTPS (no VPN required):** status, detections, clips/spectrograms, statistics, desired-state configuration and rollout visibility work through `https://fleet.silvasonic.de` over outbound HTTPS initiated by the station. No inbound ports on the user's router and no Tailscale requirement.
*   **Optional direct access for owners:** owners who want live audio streams, direct local raw-file access or maintenance SSH can optionally join their station to their own Tailscale tailnet ([ADR-0035](0035-https-and-certificates.md), v0.12.0). If Tailscale is absent or down, recording, fleet reporting and RAUC updates continue unaffected.
*   **No permanent operator backdoor onto external stations:** support for third-party operators uses an on-station "Download diagnostic bundle" action (anonymised logs and metrics); if live remote diagnostics are ever added, only as an explicit, user-started, time-bounded tunnel (e.g., 60-minute auto-shutdown), disabled by default.

### 2.4 Public Exposure Gate

No fleet server instance is placed on a public internet address until:

1. All seven open hardening items in [Fleet Server Deployment §2 ("Before the server goes to a public address")](../deployment/fleet_server.md#before-the-server-goes-to-a-public-address) are closed.
2. Proxy-level rate limits, security headers, timeouts and short access-log retention (≤ 7 days) are verified.
3. User authentication, audit logging, tenant isolation tests and an OWASP ASVS review pass.

## 3. Options Considered

*   **Tailscale as the fleet backbone:** Rejected (consistent with [ADR-0047 §3](0047-fleet-stage-1-status-reports.md#3-options-considered) and [ADR-0034 §3](0034-authentication-and-authorization.md#3-options-considered)). Creates vendor/licensing lock-in over 10+ years and undesirable direct network access into third-party audio stations.
*   **Custom 2FA / Passkeys / SAML code inside FastAPI:** Rejected. High security risk and maintenance burden; delegated to a mature FOSS OIDC IdP instead.
*   **Shared Python auth package between Arbosphere and Silvasonic:** Rejected (KISS). Arbosphere runs sync SQLAlchemy + PostgreSQL RLS on Python 3.15 while Silvasonic runs async SQLAlchemy + SQLite on Python 3.14; sharing the OIDC protocol ("Arbo-ID") plus security checklists yields unified sign-in without cross-repo code coupling.
*   **Exposing the Stage 1 SQLite server directly on a public VM with Caddy Basic Auth:** Rejected for external users. Lacks roles, tenancy, 2FA, audit trail and public flood protection.

## 4. Consequences

*   **Positive:**
    *   Local station stays minimal and 100 % offline-capable ([ADR-0034](0034-authentication-and-authorization.md)) while the hosted fleet delivers institutional-grade Passkeys, TOTP and SSO.
    *   Simple three-role mental model from day one with a non-breaking path to multi-organisation and per-project permissions.
    *   Single "Arbo-ID" sign-in across Silvasonic Fleet and Arbosphere without shared backend library coupling.
*   **Negative:**
    *   Running an OIDC IdP adds one container (and its backups/upgrades) to the hosted Hetzner infrastructure once Stage 2 goes public.
    *   Requires migrating the fleet server's persistence layer from Stage 1 SQLite to PostgreSQL 18 when Stage 2 introduces multi-org writes and central detections.
*   **Documents affected:** [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md), [ADR-0034](0034-authentication-and-authorization.md), [ADR-0047](0047-fleet-stage-1-status-reports.md), [Milestone Fleet Stage 1](../development/milestones/milestone_fleet_stage_1.md), [Fleet Server Deployment](../deployment/fleet_server.md).
