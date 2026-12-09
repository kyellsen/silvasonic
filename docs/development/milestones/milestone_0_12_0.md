# Milestone v0.12.0 — Secure Access

> **Target:** v0.12.0 — HTTPS on every hostname, and remote access to the station through Tailscale
>
> **Status:** ⏳ Planned
>
> **References:** [ADR-0035](../../adr/0035-https-and-certificates.md), [ADR-0034](../../adr/0034-authentication-and-authorization.md), [ADR-0044](../../adr/0044-rollout-and-updates.md), [ADR-0050](../../adr/0050-fleet-platform-identity-and-tenancy.md), [Tailscale spec](../../services/tailscale.md), [Port Allocation](../../arch/port_allocation.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)
>
> **User Stories:** [Gateway Stories](../../user_stories/gateway.md)

---

## Overview

Since v0.8.1 only the Gateway listens on the network, and since v0.10.0 the API authenticates every request. This milestone encrypts that path and opens an **optional** second one: direct owner access to the station from a phone or laptop anywhere through the owner's own tailnet (for live audio, local raw data and maintenance SSH). Tailscale is strictly optional and **never** required for fleet reporting or A/B updates ([ADR-0044](../../adr/0044-rollout-and-updates.md), [ADR-0050](../../adr/0050-fleet-platform-identity-and-tenancy.md)). No public tunnel: a device that records audio stays off the public internet (ADR-0035).

**Execution order:** this milestone runs **after v0.13.0 (native systemd units)** and **v0.14.0 (A/B rollout)** while keeping its number so links stay stable. Because stations no longer run containers after v0.13.0, Caddy and Tailscale are set up once natively on the host with their state persisted on the `data` partition.

### Prerequisites

| Milestone   | Feature                                                        |
| ----------- | -------------------------------------------------------------- |
| **v0.10.0** | Station API with authentication                                |
| **v0.11.0** | Web-Interface                                                  |
| **v0.13.0** | Native systemd units on the host (no station containers left)  |

---

## Phase 1: Decisions

### Tasks

- [ ] Accept or reject ADR-0035
- [x] Where Tailscale and Caddy run on the station: natively on the host with persistent state on the `data` partition (settled by the container-free station decision of 2026-12-07 / v0.13.0 and [ADR-0044](../../adr/0044-rollout-and-updates.md))

---

## Phase 2: HTTPS (ADR-0035)

**Goal:** Every name the station answers under gets a certificate; plain HTTP only redirects.

### Tasks

- [ ] The station's own certificate authority for LAN names (`silvasonic.local`, IP address)
- [ ] Installing the station's authority on a client is documented
- [ ] HTTP answers with a redirect only; remove the plain-HTTP session-cookie fallback of ADR-0034 §5.3 once every hostname serves HTTPS

---

## Phase 3: Tailscale

**Goal:** The station is reachable at `<station>.<tailnet>.ts.net` with a publicly trusted certificate.

### Tasks

- [ ] Optional Tailscale join on the host (`tailscaled` state persisted on the `data` partition), configured by the owner at or after installation
- [ ] Native Caddy obtains the certificate from the local Tailscale daemon (`TS_PERMIT_CERT_UID` for the unprivileged Caddy service user)
- [ ] Station names that do not identify owner or location (they appear in Certificate Transparency logs)
- [ ] The station keeps recording, updating (ADR-0044), reporting to its fleet (ADR-0047) and staying usable on the LAN while Tailscale is absent or down

---

## Out of Scope (Deferred)

| Item                                   | Target Version |
| -------------------------------------- | -------------- |
| Fleet-wide access to many stations     | post-v1.0.0    |
| Metered uplinks (LTE, satellite)       | v1.5.0         |
