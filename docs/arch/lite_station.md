# Lite Station (Raspberry Pi Zero 2 W — Avian Capture Only)

> **Status:** TO-BE (Planned — post-v1.0.0) · **Scope:** Low-Cost Capture-Only Satellite Node

## Overview (TO-BE)

A **Lite Station** is a low-cost, low-power, **48 kHz avian-only capture satellite** running on a **Raspberry Pi Zero 2 W** (512 MB RAM, ~1–1.5 W). It runs the same native station software introduced in [Milestone v0.13.0](../development/milestones/milestone_0_13_0.md) (systemd units without containers or Redis), with on-device analysis (`birdnet`, `bats`) and optional local UI services disabled.

The goal is to make dense multi-node bird monitoring grids (e.g., multiple garden or woodland points) and solar/battery setups significantly cheaper and lower-power than deploying a full Raspberry Pi 5 reference station ([ADR-0049](../adr/0049-reference-hardware-media-and-platforms.md)) at every point, **without** maintaining a separate embedded firmware codebase.

---

## Scope & Explicit Non-Goals (TO-BE)

### In Scope
- **Audible avian capture (48 kHz mono, 16-bit):** ~8.3 GB/day raw PCM (~0.77 Mbit/s), or ~3–4.5 GB/day compressed as FLAC (~0.35–0.45 Mbit/s average) — well within 2.4 GHz Wi-Fi throughput.
- **Full Data Capture Integrity:** Recordings are always written to a local endurance microSD ring buffer first and forwarded opportunistically via **Store & Forward**. Recording never depends on Wi-Fi or hub availability.
- **Standard USB audio inputs:** Plug-and-play USB microphones or low-noise electret capsules (e.g., Primo EM272 / Clippy) on a USB audio adapter, using the same [Microphone Profiles](microphone_profiles.md) as full stations.

### Non-Goals
- **No ultrasonic / bat recording (384 kHz):** Continuous 384 kHz capture produces 66.4 GB/day raw (~33–43 GB/day FLAC, 3.1–6.1 Mbit/s). Sustained uploads at that rate over single-antenna 2.4 GHz Wi-Fi without Ethernet or PoE are brittle outdoors, an SD ring buffer holds under two days, and saving ~€50 on the board is marginal next to a €100–220 ultrasonic microphone. Ultrasonic stations stay on the Raspberry Pi 5 ([ADR-0049](../adr/0049-reference-hardware-media-and-platforms.md)).
- **No raw audio to the fleet server:** The fleet server (`services/fleet`) remains a lightweight metadata and alerting service ([ADR-0047](../adr/0047-fleet-stage-1-status-reports.md)) and never receives audio streams or recordings.
- **No live-only streaming (RTSP without local buffer):** Dropping local storage violates the Core Directive (Data Capture Integrity).

---

## Target Architecture (TO-BE)

### Prerequisite: Container-Free Station (v0.13.0)
Podman, compose, and Redis do not fit comfortably in 512 MB RAM alongside recording and uploads. The Lite Station therefore builds directly on the native systemd supervisor of [v0.13.0](../development/milestones/milestone_0_13_0.md) ([ADR-0042](../adr/0042-native-units-rust-first.md)). The Rust Recorder (v0.13.0 Stage 1) further reduces its memory footprint.

### Services on the Lite Node

| Service / Unit | Role on Lite Station | State |
| --- | --- | --- |
| `silvasonic-recorder@<hardware_id>.service` | udev-started native host unit (`OOMScoreAdjust=-999`), native Rust binary ([ADR-0051](../adr/0051-rust-recorder-and-flac-first-storage.md)) 48 kHz mono FLAC capture into local SD ring buffer | Enabled |
| `processor` | Indexes segments, manages local SD retention (Janitor), and uploads completed FLAC segments via Store & Forward | Enabled |
| `fleet-agent` *(or hub-proxied reporting)* | Reports station health and upload backlog to `services/fleet` (exact mechanism TBD below) | Optional |
| `birdnet`, `bats` | On-device inference workers | Disabled |
| `web-interface`, `gateway`, `icecast`, `db-viewer` | Local UI and streaming | Disabled |

### Central Analysis on a Local LAN Hub
Completed segments (FLAC plus recording and time-provenance metadata) are pushed via Store & Forward over the local network to a **Silvasonic Hub** (e.g., an existing Raspberry Pi 5 station, a mini-PC, or a home server/NAS on the same LAN). The Hub ingests segments under the satellite's own station and microphone identity, runs the avian analysis workers (`birdnet` / Perch), stores detections, and serves the Web-Interface.

---

## Hardware Baseline & Budgets (TO-BE, Unmeasured)

| Component | Target Specification | Notes |
| --- | --- | --- |
| **Board** | Raspberry Pi Zero 2 W | Quad-core Cortex-A53 (arm64), 512 MB RAM, 2.4 GHz Wi-Fi, 1× micro-USB OTG |
| **Power** | ~1.0–1.5 W typical | USB power supply or solar/battery pack |
| **Storage** | 128–256 GB endurance microSD card | At 48 kHz mono raw, 256 GB holds ~16 days before Housekeeping ([ADR-0049](../adr/0049-reference-hardware-media-and-platforms.md) §2.2); >30 days with FLAC |
| **Audio** | 48 kHz mono USB microphone or low-noise electret capsule + USB audio adapter | Connect via a 1–2 m shielded USB OTG extension to keep analog stages away from board EMI; add foam + fur windscreen outdoors |
| **Memory budget** | <200 MiB total RSS (services + OS) | Must leave comfortable headroom on 512 MB RAM without swap thrashing |

---

## Open Questions & Trial Before Implementation (TO-BE)

None of the items below have been measured or decided yet; an ADR will formalize the design after a bench trial on real hardware:

1. **Pi Zero 2 W bench trial:** Measure memory usage (RSS + page cache), CPU load of FLAC encoding (levels 1–5 at 48 kHz), SD write latency, and 2.4 GHz Wi-Fi upload stability over ≥24 hours under native v0.13.0 systemd units.
2. **Hub ingest contract:** Define how a central Silvasonic Hub receives satellite segments (e.g., authenticated HTTP ingest or shared archive drop-zone) while preserving `station_id`, `microphone_id`, segment timestamps, and clock-sync provenance ([ADR-0033](../adr/0033-unified-naming-and-global-identifiers.md)).
3. **Health reporting without full API:** Decide whether a Lite node runs a minimal status reporter directly to `services/fleet` (reading ADR-0041 status files instead of a full Station API process) or lets the Hub report satellite liveness.
4. **OS image & rollout:** Check whether the read-only A/B OS image of [v0.14.0](../development/milestones/milestone_0_14_0.md) can ship one shared arm64 image for both Pi 5 and Pi Zero 2 W or needs a dedicated Zero 2 W image variant.
5. **Controller footprint:** Verify whether the native Controller (udev/profile matching without Podman) fits the 512 MB RAM budget or whether Lite nodes use static per-microphone configuration files written at provisioning time.

---

## References

- [VISION.md](../VISION.md) — Hardware platform and deployment models
- [ROADMAP.md](../ROADMAP.md) — Scheduled as `v1.6.0` (post-v1.0.0)
- [ADR-0047: Fleet Stage 1](../adr/0047-fleet-stage-1-status-reports.md) — Fleet server stays metadata-only
- [ADR-0049: Reference Hardware, Storage Media and Platforms](../adr/0049-reference-hardware-media-and-platforms.md) — Pi 5 reference station and SD buffer calculations
- [Milestone v0.13.0 — Supervisor](../development/milestones/milestone_0_13_0.md) — Native systemd units prerequisite
- [Milestone v0.14.0 — Rollout & Updates](../development/milestones/milestone_0_14_0.md) — Read-only A/B OS image
