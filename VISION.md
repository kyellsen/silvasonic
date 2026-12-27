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

### Containerized (AS-IS — Replaced on Stations by ADR-0042)
**AS-IS:** Station services currently run in **Podman containers** ([ADR-0004](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0004-use-podman.md), superseded for stations by [ADR-0042](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0042-native-units-rust-first.md)). Processes run as root inside each container, with rootless Podman mapping container-root to the unprivileged host user.

### Native systemd Units & Rust-First Language Split (TO-BE — ADR-0042)
**TO-BE:** Decided on 2026-12-10 ([ADR-0042](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0042-native-units-rust-first.md)): every station service runs directly on the host as a **native systemd system unit** under the dedicated unprivileged user `silvasonic` (with **no root code besides the station installer and, later, the network helper**, plus system-package Caddy), with **no containers, no Podman, and no Redis on stations**. Rust is used for the standalone native Recorder (FLAC local storage accepted via [ADR-0051](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0051-rust-recorder-and-flac-first-storage.md), direct cut-over 2026-12-11), ultrasonic bat trigger/DSP, and any compute block meeting [ADR-0045](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0045-rust-signal-kernels.md)'s admission rule (plus the root network helper later strictly for security: no interpreter as root), while ecosystem-bound services stay in **Python** (Processor, Station API, BirdNET, reduced Controller, and the off-station Fleet Server). Tolerant cross-language contracts are defined once in `packages/core` and exported to JSON Schema under `contracts/`. The off-station **fleet server** (`central/fleet`) stays a container deployed as a Podman Quadlet ([ADR-0047](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0047-fleet-stage-1-status-reports.md), [ADR-0058](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0058-central-applications.md)).

### Store & Forward
**TO-BE:** Recordings are written to the local disk (SD card or SSD) first. Synchronization to central infrastructure happens opportunistically — the station never depends on network connectivity for its primary mission.

---

## Services Architecture

**TO-BE ([ADR-0042](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0042-native-units-rust-first.md), accepted 2026-12-10):** A station runs every service as a hardened **native systemd system unit** as user `silvasonic` without containers, Podman, Redis, or any root lifecycle reconciler (replacing both the earlier Podman Quadlet plan of ADR-0014 and the 2026-12-07 plan that deferred non-Recorder units past 2027-01-01). Recording is fully decoupled from the control plane: `udev` starts `silvasonic-recorder@<instance-id>.service` (native Rust binary writing FLAC locally, [ADR-0051](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0051-rust-recorder-and-flac-first-storage.md)) with real kernel `OOMScoreAdjust=-999`; the Recorder waits by itself for `/var/lib/silvasonic/config/recorder/<instance-id>.json` and its ALSA device with no database or network listener. Remaining station services run as native units from an immutable CI release tarball under `/opt/silvasonic/releases/<version>+<sha>/` (`manifest.json`, pre-built target Python venv, linked via `/opt/silvasonic/current`), with persistent state under `/var/lib/silvasonic/`, status files under `/run/silvasonic/` (owned by one `tmpfiles.d` entry), and logs via `systemd-journald`. Only the Gateway (system-package Caddy) faces the network; the Station API binds loopback only. Station `compose.yml` is deleted at the end of Stage 2 once system tests move to the native process harness (B-11); the off-station fleet server stays a container (Podman Quadlet on its host, [ADR-0047](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0047-fleet-stage-1-status-reports.md)).

### Tier 1: Infrastructure (AS-IS: Podman Compose · TO-BE: Native systemd Units)

| Service      | Role                                                                            | Criticality       | Status    |
| ----------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------- | ------------ |
| **database**   | Central state management (SQLite file, no server process — ADR-0037)                                  | Critical        | ✅ AS-IS   |
| **redis**     | **AS-IS:** Status bus and live-log Pub/Sub (ADR-0017, ADR-0019). **TO-BE:** Retired in v0.13.0 Stage 2 — replaced by `/run/silvasonic/*/status.json` (ADR-0041) and `systemd-journald` (ADR-0042) | Life Support *(retiring)* | ✅ AS-IS / 🗑️ Retiring |
| **controller**  | **AS-IS:** Hardware/Container manager via Podman socket. **TO-BE (ADR-0042):** Rebuilt once natively in Stage 2 — USB enrollment, DB seeding, writing/removing atomic `/var/lib/silvasonic/config/` recorder configs and worker marker files (never talks to systemd, restarts nothing, counts no back-off), choosing models within the installer-written RAM limit, and status-file health checks | Critical        | ✅ AS-IS   |
| **api** | Station API `/api/v1` ([ADR-0032](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0032-api-first-station-contract.md)): Python (FastAPI) on loopback (`127.0.0.1:8000` in TO-BE), reading `/run/silvasonic/` status files and `silvasonic-*` journald logs. The only way clients read or change the station ([README](https://github.com/kyellsen/silvasonic/blob/main/services/api/README.md), [ROADMAP](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)) | Life Support | 🔨 In Progress |
| **web-interface** | Local management console: the Station app, a Svelte single-page app the Gateway serves ([ADR-0036](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0036-svelte-spa-frontend.md)). Its development predecessor `web-mock` was retired on 2026-12-07 | Life Support / Optional | 🔨 In Progress |
| **gateway**    | Caddy Reverse Proxy handling HTTP/HTTPS termination and internal routing (**AS-IS:** container; **TO-BE:** system-package Caddy facing the network, proxying `/api/*` to loopback, ADR-0042; authentication moves to API in ADR-0034) | Critical        | ✅ AS-IS   |
| **processor**   | Data Ingestion (per-segment journal ingestion in TO-BE), Janitor, Cloud-Sync-Worker, and (**TO-BE**) the sole unit fetching species portraits over the internet. Clean-up logic is critical for survival (**AS-IS:** Python container; **TO-BE:** Python native unit in Stage 2, ADR-0042) | Critical        | ✅ AS-IS   |
| **network-helper** | Minimal root host system unit managing NetworkManager Wi-Fi profiles over D-Bus behind a `SO_PEERCRED` Unix socket ([ADR-0048](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0048-network-setup-wifi.md); Stage 2 runs the native Rust binary under [ADR-0059](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0059-station-services-to-rust.md) step 1 — no interpreter as root; Python version stays for one more release) | Optional | ✅ AS-IS |
| **fleet-agent** | Reports the station's status to a fleet server once a minute, read through the Station API ([ADR-0047](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0047-fleet-stage-1-status-reports.md)). Runs only on a station that has a fleet server (compose profile `fleet`); no database access, no recordings | Optional | ✅ AS-IS |
| **icecast**    | Streaming server. Receives live Opus audio from Recorder instances and serves it via HTTP to Web-Interface and clients                   | Life Support / Optional | ⏳ Planned |
| **tailscale**   | Optional owner-controlled remote access (direct SSH, live audio, raw data) — never required for fleet reporting or updates (ADR-0035, ADR-0044) | Life Support / Optional | ⏳ Planned |

> **Beside the stations (`central/`):** Central applications live in `central/`, separate from station services in `services/`, and run in containers ([ADR-0058](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0058-central-applications.md)). Today that is the **fleet server** (`central/fleet`), which runs on a machine of the operator's and receives the stations' reports; see Deployment & Fleet Management below.

### Tier 2: Application (AS-IS: Managed by Controller · TO-BE: Native systemd Units)

> **AS-IS:** All Tier 2 containers are immutable; the Processor (Tier 1) is also immutable — see [ADR-0019](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0019-unified-service-infrastructure.md). **TO-BE ([ADR-0042](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0042-native-units-rust-first.md)):** each Recorder runs as a `udev`-started native systemd template unit that waits by itself for `/var/lib/silvasonic/config/recorder/<instance-id>.json` and its ALSA device (no DB, no network listener, no root reconciler), while analysis workers run as offline native units with systemd restart/backoff and installer-written RAM drop-ins.

| Service    | Role                                                                                                                          | Criticality   | Status    |
| ------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------- | ------------- |
| **recorder** | Critical path. **AS-IS ([ADR-0042](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0042-native-units-rust-first.md), [ADR-0051](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0051-rust-recorder-and-flac-first-storage.md), Stage 1 direct cut-over 2026-12-11):** standalone native Rust binary (`crates/silvasonic-recorder`), run as a `udev`-started systemd template unit (`OOMScoreAdjust=-999`, `CPUWeight=1000`, `IOWeight=1000`, `MemoryMax=256M`), configured atomically via `<data_root>/config/recorder/<instance_id>.json`, writing dual-stream FLAC locally and a per-segment `segment-journal` NDJSON log, and reporting typed status to `<SILVASONIC_RUNTIME_PATH>/<instance_id>/status.json` with zero DB, Redis, or control-plane dependency. **TO-BE:** Pi 5 field soak measurement and 🔮 live Opus stream to Icecast | Critical     | ✅ AS-IS |

| **birdnet**  | On-device inference for avian species classification (**AS-IS:** Python container; **TO-BE:** Python native unit per ADR-0042; inference in C++ LiteRT / ONNX Runtime) | Core Feature   | 🔨 In Progress |
| **bats** | On-device inference for bat species classification (**TO-BE Stage 3:** ultrasonic trigger and signal processing in Rust per ADR-0042)                                                     | Optional Feature | 🔨 In Progress |
| **weather**  | Correlates acoustic data with environmental measurements                                                                                                 | Optional Feature | ⏳ Planned |

---

## Design Principles

1. **Resilience over Features** — The station must survive power outages, network loss, and disk pressure gracefully. Recording never stops unless physically impossible.
2. **Autonomy** — Zero human intervention required for normal operation. Self-healing, self-monitoring, self-reporting.
3. **Reproducibility** — **AS-IS:** Containerized builds with pinned versions. **TO-BE ([ADR-0042](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0042-native-units-rust-first.md)):** Single CI-built release tarballs (`/opt/silvasonic/releases/<version>+<sha>/manifest.json`) per tested commit with pre-built target Python venvs, SHA-256 manifests (`release-manifest`), verified model downloads, and atomic `/opt/silvasonic/current` switch + rollback (read-only A/B OS images under [ADR-0044](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0044-rollout-and-updates.md) deferred until after MVP).
4. **Transparency** — Structured logging (JSON to `systemd-journald` in TO-BE), typed status files (`service-status`), health metrics, and remote observability built in from day one.
5. **Security by Default** — **AS-IS:** Container isolation, minimal attack surface. **TO-BE ([ADR-0042](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0042-native-units-rust-first.md)):** Dedicated unprivileged `silvasonic` system user, strict systemd unit sandboxing (including `InaccessiblePaths=/run/dbus/system_bus_socket` outside the network helper and group `silvasonic-net` isolation for its socket), loopback-only Station API, zero `0.0.0.0` listeners outside the Gateway, and zero custom root code outside the installer and network helper.
6. **Resource Isolation** — **AS-IS:** Managed containers run with explicit memory/CPU limits and `oom_score_adj` clamped by rootless Podman. **TO-BE ([ADR-0020](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0020-resource-limits-qos.md) amended by [ADR-0042](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0042-native-units-rust-first.md)):** Native systemd system units enforce `MemoryHigh`, `MemoryMax`, `CPUWeight`, `IOWeight`, `Nice`, and true kernel `OOMScoreAdjust=-999` on the Recorder so analysis workers are always sacrificed before audio capture.
7. **Agent-Native** — **TO-BE ([ADR-0055](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0055-agent-native-access-mcp.md)):** Assistants are first-class clients of the station and the fleet server: they read and act through MCP over the same contract as the web app, identified as agents in every request and in the audit log, while every act that stops capture or removes data stays with people.

---

## Deployment & Fleet Management

**AS-IS (Fleet Stage 1, [ADR-0047](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0047-fleet-stage-1-status-reports.md)):** A station can report to one **fleet server**. Its `fleet-agent` reads the station through the Station API and pushes a status report once a minute; nothing flows from the server to a station, and a station without a fleet server runs nothing extra. The fleet server keeps the last report, a thin history and the daily detection counts, raises an alarm when a station falls silent or a microphone stops recording, and shows the fleet in the **Console**, the Station app facing a fleet server. It is built as an image from this repository, with a deployment template ([Fleet Server](https://github.com/kyellsen/silvasonic/blob/main/docs/deployment/fleet_server.md)) and runs on a machine of the operator's, a home machine as a Podman Quadlet or a rented VM. Its Console is read from the operator's tailnet only. The state of the work is in the [milestone](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_fleet_stage_1.md).

**TO-BE:** A second stage collects results centrally on a hosted VM (`fleet.silvasonic.de`) with OIDC authentication and multi-organisation tenancy ([ADR-0050](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0050-fleet-platform-identity-and-tenancy.md)); audio goes from a station straight to its storage target, and the fleet server carries metadata only ([ADR-0038](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0038-connection-classes-and-upload-path.md)). Stations operate behind residential routers or CGNAT using two decoupled **outbound HTTPS** models without any VPN lock-in:

1. **Autonomous Station (Single Node):** Updated during the MVP via CI-built release tarballs with `/opt/silvasonic/current` and automatic rollback ([ADR-0042](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0042-native-units-rust-first.md)), and managed locally through the Station API ([ADR-0034](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0034-authentication-and-authorization.md)). Read-only A/B OS images with signed RAUC pull updates ([ADR-0044](https://github.com/kyellsen/silvasonic/blob/main/docs/adr/0044-rollout-and-updates.md)) are deferred until after MVP to be decided again with operating experience.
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
