# Milestone v0.13.0 — Supervisor

> **Target:** v0.13.0 — systemd supervises every station service as a native system unit (`User=silvasonic`), with no containers, no Podman, and no Redis; the Rust Recorder (without FFmpeg) starts from udev and runs independently of the Controller and database
>
> **Status:** 🔨 In Progress ([ADR-0042](../../adr/0042-native-units-rust-first.md) accepted 2026-12-10; Stages 0–2 execute ahead of 2027-01-01)
>
> **References:** [ADR-0042](../../adr/0042-native-units-rust-first.md), [ADR-0004](../../adr/0004-use-podman.md), [ADR-0007](../../adr/0007-rootless-os-compliance.md), [ADR-0013](../../adr/0013-tier2-container-management.md), [ADR-0014](../../adr/0014-dual-deployment-strategy.md), [ADR-0019](../../adr/0019-unified-service-infrastructure.md), [ADR-0020](../../adr/0020-resource-limits-qos.md), [ADR-0029](../../adr/0029-system-worker-orchestration.md), [ADR-0041](../../adr/0041-service-status-and-logs-without-redis.md), [ADR-0044](../../adr/0044-rollout-and-updates.md), [ADR-0045](../../adr/0045-rust-signal-kernels.md), [ADR-0047](../../adr/0047-fleet-stage-1-status-reports.md), [ADR-0048](../../adr/0048-network-setup-wifi.md), [ADR-0049](../../adr/0049-reference-hardware-media-and-platforms.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)
>
> **User Stories:** `n/a`

---

## Overview

**AS-IS:** Today the Controller starts Recorders and workers through the Podman socket from a privileged container, and a user unit runs `podman-compose` at boot. If compose, migration, Redis, the Controller, the database, or Podman is down, no new Recorder starts. Under rootless Podman, `oom_score_adj=-999` is clamped to the user session's floor ([ADR-0020 §2.3](../../adr/0020-resource-limits-qos.md)), and the user slice does not delegate the `io` cgroup controller.

**TO-BE (Decided 2026-12-10 — [ADR-0042](../../adr/0042-native-units-rust-first.md)):** Every station service runs as a hardened **native systemd system unit** as the dedicated unprivileged user `silvasonic` (with targeted exceptions for the root network helper and system-package Caddy). **No containers, no Podman, and no Redis** run on a station. The earlier 2026-12-07 plan (running a Python Recorder host-unit trial first and deferring the remaining services until after 2027-01-01) is **replaced**: the Rust Recorder without FFmpeg (Stage 1) and the full container-free native stack (Stage 2) move forward now ahead of 2027-01-01.

Key binding architecture properties ([ADR-0042](../../adr/0042-native-units-rust-first.md)):

*   **Language split:** Rust for the Recorder (Stage 1), ultrasonic bat trigger and signal processing (Stage 3), and later Processor and network helper (Post-MVP). Python for the Station API (FastAPI), BirdNET, reduced Controller, and off-station Fleet Server (which remains a Podman Quadlet container per [ADR-0047](../../adr/0047-fleet-stage-1-status-reports.md)).
*   **Control-plane independence:** `udev` starts `silvasonic-recorder@<hardware-id>.service`, gated by `BindsTo=` on the sound device and `ConditionPathExists=/var/lib/silvasonic/config/recorder/<hardware-id>.json`. The Recorder reads only that JSON file (no database, no network listener, no Redis).
*   **Layout & network:** Immutable CI release bundles under `/opt/silvasonic/releases/<version>/` (symlinked at `/opt/silvasonic/current`), install-time `/etc/silvasonic/station.env`, single data root `/var/lib/silvasonic/`, and `/run/silvasonic/` owned by one `tmpfiles.d` entry (never `RuntimeDirectory=`). No service listens on `0.0.0.0`; only system-package Caddy faces the network while the Station API binds `127.0.0.1:8000`.
*   **Reduced Controller & journald:** The Controller keeps device scanning, profile matching, enrollment, seeding, config-file rendering, BirdNET model budget selection, status-file health checks, and narrowly scoped polkit control over `silvasonic-*` units; Podman client, container specs, `config_hash`, and the Redis log forwarder are removed. All services log structured JSON to `systemd-journald`, which the Station API reads filtered to `silvasonic-*`.
*   **Single-source contracts:** Pydantic models in `packages/core` export JSON Schema files to `contracts/` (`recorder-config`, `service-status`, `segment-journal`, `release-manifest`, `fleet-report`) with shared valid/invalid fixtures verified in both Python and Rust.
*   **Note on ADR-0051:** The full-stack FLAC-first local storage proposal (**ADR-0051**) stays **`Proposed`** pending soak verification and cross-service adoption; `recorder-config` supports both `wav` and `flac`.

### Prerequisites

| Milestone   | Feature                                                   |
| ----------- | --------------------------------------------------------- |
| **v0.8.1**  | Hardware measurement (decides the resource budget)        |
| **v0.10.0** | Status without Redis (ADR-0041, first stage)              |

---

## Active Plan: Native Units & Rust-First Rollout (Decided 2026-12-10, TO-BE)

Dates are targets, not commitments. Full architectural detail and the unit layout table live in [ADR-0042](../../adr/0042-native-units-rust-first.md).

### Stage 0: Architecture, Contracts & Groundwork (Target: 2026-12-11)

- [x] Accept [ADR-0042](../../adr/0042-native-units-rust-first.md) (native systemd system units, Rust-first language split, unit layout table, open points) and mark superseded/amended ADRs
- [x] Lock the five cross-language contracts (`recorder-config`, `service-status`, `segment-journal`, `release-manifest`, `fleet-report`) in `packages/core`, `scripts/export_contracts.py`, `contracts/`, and `docs/arch/contracts/` with unit tests
- [ ] Land surviving pre-cutover fixes (network helper disabled until fixed, bat trigger with schema migration, web app fixes)

### Stage 1: Rust Recorder without FFmpeg & Native Unit (Target: 2026-12-13)

**Goal:** The Rust Recorder runs natively as a `udev`-started systemd system unit with `OOMScoreAdjust=-999`, reading `recorder-config`, writing `service-status` and `segment-journal`, and proven under fault injection on the measuring station.

- [ ] Fix review findings on the Rust Recorder (orphan handling, honest health reporting, systemd limits, watchdog alignment with stall tolerance, licence metadata)
- [ ] Bind Rust types against `contracts/recorder-config`, `contracts/service-status`, and `contracts/segment-journal` and run the shared `valid_*` / `invalid_*` fixture tests in `cargo test`
- [ ] Fault-injection test suite against dummy hardware (loopback audio to bit-exact output, disk full, SIGKILL, ALSA xrun / ring overrun)
- [ ] Ship `silvasonic-recorder@.service`, `90-silvasonic-recorder.rules`, and `tmpfiles.d/silvasonic.conf` in the CI release bundle (`aarch64` built in Debian 13 + `x86_64`) with `release-manifest.json`
- [ ] Roll out Stage 1 release bundle on the measuring station and pass the automated acceptance check (gap list, status file, soak)

### Stage 2: Full Container-Free, Redis-Free Station Stack (Target: 2026-12-18)

**Goal:** Every remaining station service runs as a native systemd system unit from `/opt/silvasonic/current`; Podman, `compose.yml` on stations, and Redis are retired; deployment runs end-to-end through the CI release bundle with automatic rollback.

- [ ] Slim the Controller: drop `podman_client`, `container_manager`, container specs, `config_hash`, `nudge_subscriber`, and `log_forwarder`; add atomic `/var/lib/silvasonic/config/` writer, scoped polkit systemd unit control (`silvasonic-*`), BirdNET model/memory property selection, and status-file health checks
- [ ] Author native systemd system unit files for `silvasonic.target`, `silvasonic-database-migrate.service`, `silvasonic-controller.service`, `silvasonic-processor.service`, `silvasonic-api.service`, `silvasonic-birdnet.service`, `silvasonic-bats.service`, `silvasonic-fleet-agent.service`, `silvasonic-network-helper.service`, and `caddy.service` drop-in matching [ADR-0042 §2.10](../../adr/0042-native-units-rust-first.md#210-unit-layout-table-to-be)
- [ ] Switch Processor Indexer to ingest `segment-journal` entries (with fallback probe for unjournaled files); remove all Redis dependencies, ports, and `SILVASONIC_REDIS_*` variables
- [ ] Move Station API live logs (`GET /logs`, `GET /logs/stream`) to read `systemd-journald` filtered to `silvasonic-*` units (completing [ADR-0041](../../adr/0041-service-status-and-logs-without-redis.md) stage 2 and amending [ADR-0022](../../adr/0022-live-log-streaming.md)); bind API strictly to `127.0.0.1:8000`
- [ ] Fix packaging gaps for the root-owned `uv sync --frozen` release venv (`silvasonic-bats` from `uv.lock`, `dbus-fast` declared for `network-helper`), and fetch + SHA-256 verify pinned ML models into `/var/lib/silvasonic/models/`
- [ ] Station installer: unpack `/opt/silvasonic/releases/<version>/`, verify `release-manifest.json`, run `silvasonic-database-migrate.service`, switch `current`, restart `silvasonic.target`, run acceptance check, roll back `current` on failure
- [ ] Migrate the measuring station workspace once to `/var/lib/silvasonic/` (`silvasonic:silvasonic`, deleting nothing); retain the stopped container stack for one week as fallback
- [ ] CI runs full-stack native process tests on `x86_64` and `aarch64` without Redis or Podman

### Parallel & Follow-On Stages (Cross-Milestone Context)

- **Stage 3 (Target: 2026-12-22, parallel from Stage 1):** Station authentication in small slices (v0.10.0, [ADR-0034](../../adr/0034-authentication-and-authorization.md)), web app fixes & live events (v0.11.0), ultrasonic bat trigger and signal processing in Rust + negative test + re-enabling the bat module (v0.15.0).
- **Stage 4 (Target: 2026-12-28):** Fleet server operational with fixed alarms ([ADR-0047](../../adr/0047-fleet-stage-1-status-reports.md), adopting `protocol_version` in `fleet-agent` and `fleet`), second station provisioned cleanly from the release bundle.
- **Stage 5 (Target: 2026-12-31):** Continuous soak of both stations and final cleanup ahead of 2027-01-01.
- **Post-MVP (2027):** Processor and network helper rewritten in Rust ([ADR-0042 §2.1](../../adr/0042-native-units-rust-first.md#21-language-split-d-1)); network setup access point ([ADR-0048 §2.5](../../adr/0048-network-setup-wifi.md)); RAUC A/B OS image carrying the same release layout (v0.14.0, [ADR-0044](../../adr/0044-rollout-and-updates.md)); fleet-triggered updates.

---

## Carried Over from v0.9.0 (TO-BE)

A task that [v0.9.0](milestone_0_9_0.md#moved-to-later-milestones) left open and that Stage 2 completes:

- [ ] The one-shot migration step as `silvasonic-database-migrate.service`, ordered before all database-client units ([ADR-0039 §5](../../adr/0039-schema-migrations.md)).

---

## Replaced Historical Plan (2026-12-07 / 2026-12-09 — Kept for Record)

> **Replaced on 2026-12-10 by the Active Plan above ([ADR-0042](../../adr/0042-native-units-rust-first.md)).** Kept intact for history; no tasks below are executed separately.

*   **Replaced Phase 1 (2026-12-07):** Planned a trial with the existing Python+FFmpeg Recorder as a native host unit (`silvasonic-recorder@<hardware_id>.service`) before writing ADR-0042, moving only the recording path and the `boot`/`slot-a`/`slot-b`/`data` partition layout ahead of 2027-01-01 with a ~2026-12-28 cut-off while keeping the Controller's container stack running for all other services. *Replaced by Stage 1 (Rust Recorder without FFmpeg directly) and Stage 2 (full container exit before 2027-01-01).*
*   **Replaced Phase 2 (2026-12-07):** Deferred migrating the remaining station services to native units, removing Podman/compose/Redis, and switching logs to journald until *after* 2027-01-01. *Pulled forward into Stage 2 (target 2026-12-18).*
*   **Replaced Phase 3 (2026-12-06):** Network helper host unit + 10-minute setup access point ([ADR-0048](../../adr/0048-network-setup-wifi.md)). *The network helper unit moves into Stage 2 (and Rust post-MVP); the setup access point remains tracked for host networking follow-up.*
*   **Replaced Phase 4 (2026-12-09):** Grouped the Rust Recorder binary with full-stack FLAC-first local storage under **ADR-0051 (proposed)** as a late phase with Python+FFmpeg fallback. *The FFmpeg-free Rust Recorder is now Stage 1 under accepted [ADR-0042](../../adr/0042-native-units-rust-first.md); full-stack FLAC-first storage details remain **ADR-0051 (proposed)**.*

---

## Out of Scope (Deferred)

| Item                                  | Target Version |
| ------------------------------------- | -------------- |
| Read-only A/B OS image & RAUC pull updates | v0.14.0 ([ADR-0044](../../adr/0044-rollout-and-updates.md)) |
| HTTPS & optional Tailscale on native host | v0.12.0 ([ADR-0035](../../adr/0035-https-and-certificates.md)) |
| Processor & network helper rewrite in Rust | Post-MVP (2027) |
