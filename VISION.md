# Silvasonic — Vision

**Autonomous Bioacoustic Recording Station for Raspberry Pi 5**

---

## Core Philosophy: Data Capture Integrity

**TO-BE:** Silvasonic is a **recording station first**. Every design decision is subordinate to one principle:

> **Data Capture Integrity is paramount.** 
> Any operation that risks the continuity of sound recording is forbidden.

**TO-BE:** The system is designed to run autonomously for **years** without human intervention, buffering data on its local disk (SD card or SSD) and synchronizing with central servers (e.g., Nextcloud) via a **Store & Forward** architecture.

---

## Architecture Vision

### Hardware Platform
- **Raspberry Pi 5** as the compute node for full autonomous stations
- **Local disk (SD card or SSD)**: an endurance SD card on the reference station, an NVMe SSD where many Recorders or an ultrasonic microphone write ([ADR-0049](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0049-reference-hardware-media-and-platforms.md))
- Professional-grade audio interface for full-spectrum capture
- **TO-BE (post-v1.0):** **Raspberry Pi Zero 2 W** as an optional low-cost, capture-only **Lite Station** for 48 kHz avian monitoring (local SD ring buffer + Store & Forward upload to a local LAN hub, no on-device inference — see [Lite Station](https://github.com/kyellsen/silvasonic/blob/main/docs/arch/lite_station.md))

### Soundscape Scope
**TO-BE:** Silvasonic captures the **entire soundscape** — from low-frequency avian vocalizations to ultrasonic bat echolocation calls. The system is not limited to a single species or frequency band.

### Containerized
**AS-IS:** All services run in **Podman containers** (see ADR-0004). Processes run as root inside the container for simplicity; Podman's rootless mode maps container-root to an unprivileged host user automatically. This maximizes security and isolation while simplifying deployment and updates on remote devices.

### Store & Forward
**TO-BE:** Recordings are written to the local disk (SD card or SSD) first. Synchronization to central infrastructure happens opportunistically — the station never depends on network connectivity for its primary mission.

---

## Services Architecture

**TO-BE:** Decided on 2026-12-07 (to be recorded in ADR-0042 after a trial on the measuring station): a station runs its services as native systemd units without containers, replacing the Quadlets planned earlier. The recording path moves first before 2027-01-01 — the Recorder as a native host template unit started by udev, decoupled from Controller, database and Podman with real `OOMScoreAdjust=-999`, and station state on a data partition of its own. The remaining station services follow after 2027-01-01 as native units in one virtual environment, retiring compose, the Podman half of the Controller and Redis. Until that switch-over, the two-tier container layout below remains the system as built; the fleet server stays a container (Podman Quadlet on its host, [ADR-0047](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0047-fleet-stage-1-status-reports.md)).

### Tier 1: Infrastructure (AS-IS: Podman Compose · TO-BE: Native systemd Units)

| Service      | Role                                                                            | Criticality       | Status    |
| ----------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------- | ------------ |
| **database**   | Central state management (SQLite file, no server process — ADR-0037)                                  | Critical        | ✅ AS-IS   |
| **redis**     | Status bus (Pub/Sub heartbeats, Key-Value status cache) and Reconcile-Nudge for immediate Controller wake-up (ADR-0017, ADR-0019)             | Life Support      | ✅ AS-IS   |
| **controller**  | Hardware/Container manager. Detects USB microphones, manages service lifecycles via State Reconciliation (DB + Redis nudge). No HTTP API beyond `/healthy` | Critical        | ✅ AS-IS   |
| **api** | Station API `/api/v1` ([ADR-0032](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0032-api-first-station-contract.md)): the only way any client — Web-Interface, fleet-agent, script — reads or changes the station. Partly built; the served operations are counted in ROADMAP ([README](https://github.com/kyellsen/silvasonic/blob/main/services/api/README.md), [ROADMAP](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)) | Life Support | 🔨 In Progress |
| **web-interface** | Local management console: the Station app, a Svelte single-page app the Gateway serves ([ADR-0036](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0036-svelte-spa-frontend.md)). Its development predecessor `web-mock` was retired on 2026-12-07 | Life Support / Optional | 🔨 In Progress |
| **db-viewer**     | Developer UI. Database inspector, custom SQL execution, and data export (CSV/JSON/Parquet). Requires `COMPOSE_PROFILES=db-viewer`. | Optional                | ✅ AS-IS    |
| **gateway**    | Caddy Reverse Proxy handling HTTPS termination and internal routing (authentication moves from Gateway basic auth to the API in ADR-0034) | Critical        | ✅ AS-IS   |
| **processor**   | Data Ingestion, Indexing, Janitor, and Cloud-Sync-Worker . Immutable — config at startup, restart to reconfigure. Clean-up logic is critical for survival | Critical        | ✅ AS-IS   |
| **fleet-agent** | Reports the station's status to a fleet server once a minute, read through the Station API ([ADR-0047](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0047-fleet-stage-1-status-reports.md)). Runs only on a station that has a fleet server (compose profile `fleet`); no database access, no recordings | Optional | ✅ AS-IS |
| **icecast**    | Streaming server. Receives live Opus audio from Recorder instances and serves it via HTTP to Web-Interface and clients                   | Life Support / Optional | ⏳ Planned |
| **tailscale**   | Optional owner-controlled remote access (direct SSH, live audio, raw data) — never required for fleet reporting or updates (ADR-0035, ADR-0044) | Life Support / Optional | ⏳ Planned |

> **Beside the stations:** the **fleet server** (`services/fleet`) is a service of this repository but not of a station. It runs on a machine of the operator's and receives the stations' reports; see Deployment & Fleet Management below.

### Tier 2: Application (AS-IS: Managed by Controller · TO-BE: Native systemd Units)

> **AS-IS:** All Tier 2 containers are immutable; the Processor (Tier 1) is also immutable — see [ADR-0019](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0019-unified-service-infrastructure.md). **TO-BE:** under native systemd units (ADR-0042, to be written), each Recorder runs as a host template unit started by udev from a per-microphone configuration file rather than a Controller-managed container.

| Service    | Role                                                                                                                          | Criticality   | Status    |
| ------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------- | ------------- |
| **recorder** | Critical path. **AS-IS:** Managed directly by Controller via Profile Injection (No DB Access). Captures audio via FFmpeg subprocess (ADR-0024), writes dual-stream output (Raw Native & Processed 48kHz) to the local disk. **TO-BE (pulled forward, `ADR-0051`):** native Rust Recorder binary (`crates/silvasonic-recorder`) run as a udev-started systemd template unit (`OOMScoreAdjust=-999`), capturing via `alsa-rs` into a 25 s `rtrb` RAM ring buffer with `libsoxr` 48 kHz resampling and direct `libFLAC` encoding (replacing FFmpeg in Recorder and Processor; Python+FFmpeg remains fallback until the Pi 5 soak passes). 🔮 Will send a live Opus stream to Icecast | Critical     | ✅ AS-IS / 🔨 Rust TO-BE |

| **birdnet**  | On-device inference for avian species classification                                                                                                   | Core Feature   | 🔨 In Progress |
| **bats** | On-device inference for bat species classification                                                                                                    | Optional Feature | 🔨 In Progress |
| **weather**  | Correlates acoustic data with environmental measurements                                                                                                 | Optional Feature | ⏳ Planned |

---

## Design Principles

1. **Resilience over Features** — The station must survive power outages, network loss, and disk pressure gracefully. Recording never stops unless physically impossible.
2. **Autonomy** — Zero human intervention required for normal operation. Self-healing, self-monitoring, self-reporting.
3. **Reproducibility** — Fully containerized builds with pinned versions. A fresh deployment must produce identical behavior.
4. **Transparency** — Structured logging (JSON), health metrics, and remote observability built in from day one.
5. **Security by Default** — Container isolation, minimal attack surface.
6. **Resource Isolation** — Every managed container runs with explicit memory and CPU limits (cgroups v2). The Recorder requests `oom_score_adj=-999`; rootless Podman clamps that to the user session's value, so every other container runs above it and the OOM Killer takes the Recorder last. Analysis workers are expendable; the recording stream is not. See [ADR-0020](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0020-resource-limits-qos.md).

---

## Deployment & Fleet Management

**AS-IS (Fleet Stage 1, [ADR-0047](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0047-fleet-stage-1-status-reports.md)):** A station can report to one **fleet server**. Its `fleet-agent` reads the station through the Station API and pushes a status report once a minute; nothing flows from the server to a station, and a station without a fleet server runs nothing extra. The fleet server keeps the last report, a thin history and the daily detection counts, raises an alarm when a station falls silent or a microphone stops recording, and shows the fleet in the **Console**, the Station app facing a fleet server. It is built as an image from this repository, with a deployment template ([Fleet Server](https://github.com/kyellsen/silvasonic/blob/main/docs/deployment/fleet_server.md)) and runs on a machine of the operator's, a home machine as a Podman Quadlet or a rented VM. Its Console is read from the operator's tailnet only. The state of the work is in the [milestone](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_fleet_stage_1.md).

**TO-BE:** A second stage collects results centrally on a hosted VM (`fleet.silvasonic.de`) with OIDC authentication and multi-organisation tenancy ([ADR-0050](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0050-fleet-platform-identity-and-tenancy.md)); audio goes from a station straight to its storage target, and the fleet server carries metadata only ([ADR-0038](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0038-connection-classes-and-upload-path.md)). Stations operate behind residential routers or CGNAT using two decoupled **outbound HTTPS** models without any VPN lock-in:

1. **Autonomous Station (Single Node):** Flashed from a CI-built read-only A/B OS image ([ADR-0044](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0044-rollout-and-updates.md)) and managed locally through the Station API ([ADR-0034](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0034-authentication-and-authorization.md)). Pulls signed RAUC updates over HTTPS from `updates.silvasonic.de` (`auto` default, user opt-out) — works completely independently of any fleet server or VPN.
2. **Fleet Mode:** Stations push status and (in Stage 2) metadata over outbound HTTPS with device-bound `sft_` tokens to a fleet server ([ADR-0047](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0047-fleet-stage-1-status-reports.md), [ADR-0050](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0050-fleet-platform-identity-and-tenancy.md)) and pull signed A/B updates via their assigned rollout channel (`beta` / `stable`). Tailscale stays strictly optional for direct owner maintenance and live audio ([ADR-0035](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0035-https-and-certificates.md)).
3. **Lite / Satellite Mode (TO-BE):** Low-power 48 kHz avian capture-only nodes (Raspberry Pi Zero 2 W) that run the native station recorder and Store & Forward uploader without local analysis workers, forwarding segments to a central LAN hub — see [Lite Station](https://github.com/kyellsen/silvasonic/blob/main/docs/arch/lite_station.md).

---

## Roadmap

For the milestone roadmap see **[ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)**.

## Beyond v1.0: Ecosystem Sentinel (Ideas)

Below is a compact overview of recommended hardware sensors to enhance the ecosystem monitoring capabilities in the distant future. These are unstructured ideas and not yet scheduled.

### 1. Light
- **Sensor**: BH1750 or TSL2591
- **Measurement**: Light intensity in Lux (from starlight to direct sunlight).
- **Purpose**: Precise determination of twilight (Dawn Chorus) and monitoring of light pollution levels.

### 2. Climate & Air Quality
- **Sensor**: BME680
- **Measurement**: Temperature, Humidity, Air Pressure, Gas Resistance (VOCs).
- **Purpose**: Collection of basic weather data and detection of poor air quality (e.g., smoke, exhaust fumes).

### 3. Particulate Matter
- **Sensor**: Sensirion SPS30
- **Measurement**: Particle sizes PM1.0, PM2.5, PM10.
- **Purpose**: Correlating biological activity levels with anthropogenic pollution load (traffic, industry).

### 4. Soil Conditions
- **Sensor**: Capacitive Soil Moisture v1.2
- **Measurement**: Soil moisture content.
- **Purpose**: Predicting food availability for ground-dwelling species (worms, insects, amphibians).

### 5. Storm & Lightning
- **Sensor**: AS3935 (Franklin Lightning Sensor)
- **Measurement**: Electromagnetic discharges (lightning) up to 40km distance.
- **Purpose**: Analyzing animal behavior changes prior to storms (reacting to pressure drops or silence).

### 6. Astronomy (Virtual Sensor)
- **Sensor**: Suncalc / Mooncalc API (Software-based)
- **Measurement**: Moon phases, sun position.
- **Purpose**: Studying behavioral changes relative to lunar cycles (e.g., bat activity at full moon vs. new moon).

---

## See Also

- **[README.md](https://github.com/kyellsen/silvasonic/blob/main/README.md)** — Project overview, quick start, structure (human-facing)
- **[ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)** — Milestone roadmap (version targets & status)
- **[AGENTS.md](https://github.com/kyellsen/silvasonic/blob/main/AGENTS.md)** — Binding rules for AI coding assistants
- **[docs/index.md](https://github.com/kyellsen/silvasonic/blob/main/docs/index.md)** — Full technical documentation

> **🤖 AI Agents:** This document is normative. When designing or implementing new services, you **MUST** consult the Services Architecture and Design Principles above. Do not build entire services autonomously — proceed step by step after human review.
