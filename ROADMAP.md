# Silvasonic — Roadmap

> **Status:** v0.9.2 — Pictures and Names ✅ · in progress: v0.10.0 — Station API

---

## Milestone Roadmap

| Version    | Milestone                                                                                                                                                                                                                                                                 | Status        |
| ---------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------- |
| **v0.1.0** | Requirements Engineering & Specification — Complete specification of all features, tech stack, architecture, and service logic up to v1.0.0 (MVP) in `.md` files with clear roadmap. Repo structure, core pkg, DB, CI pipeline, ADRs, Podman as implementation foundation | ✅ Done        |
| **v0.2.0** | Service Infrastructure — Redis container, `SilvaService` base class, `core.service`, `core.redis`, `core.heartbeat`. All services inherit unified lifecycle. Heartbeats go live (ADR-0019). Web-Mock dev UI                                                               | ✅ Done        |
| **v0.3.0** | Tier 2 Container Management — Podman lifecycle, USB Detection, Profile Matching & Auto-Enrollment, Config Seeding, Log Streaming (ADR-0022), Reconciliation Loop                                                                                                              | ✅ Done        |
| **v0.4.0** | Robust Audio Engine — FFmpeg Dual Stream (Raw `data/raw` + Processed `data/processed` 48kHz S16LE), Segment Promotion, Graceful Shutdown, Watchdog & Auto-Recovery                                                                                                            | ✅ Done        |
| **v0.5.0** | Analysis & Backend Orchestration — Processor Service (Indexer + Janitor), Recording Registration, Data Retention Policy, Config Seeding                                                                                                                                   | ✅ Done        |
| **v0.5.1** | Architecture & Stability Fixes — Core Data Integrity, USB Debouncing, Workspace mapping                                                                                                                                                                                   | ✅ Done        |
| **v0.5.2** | Core Infrastructure Upgrade — Python 3.13 adoption and runtime typing simplification                                                                                                                                                                                  | ✅ Done        |
| **v0.5.3** | Cloud Sync Preparatory Refactoring — Uploader wipe, storage_remotes DB drop, Test Suite Fixes                                                                                                                                                                           | ✅ Done        |
| **v0.6.0** | Processor Cloud Sync — Single-target Upload Worker (FLAC compression, rclone/rsync). Internal async worker within Processor (KISS, single-target)                                                                                                        | ✅ Done     |
| **v0.7.0** | Gateway (Caddy reverse proxy, HTTPS termination, internal routing)                                                                                                                                                                                                        | ✅ Done        |
| **v0.7.1** | DB-Viewer — Database inspector, Data Export UI & Custom SQL Execution                                                                                                                                                                                                     | ✅ Done        |
| **v0.8.0** | BirdNET — On-device avian species classification (Worker Pull via DB, ADR-0018)                                                                                                                                                                                           | ✅ Done        |
| **v0.8.1** | Field Hardening — analysis gaps closed, true segment start times, clock-sync marker, flat Indexer cost, heartbeat grace period, OOM order under rootless Podman, internal ports off the network, per-installation Gateway login. Shipped inside v0.9.0, without a tag of its own | ✅ Done        |
| **v0.9.0** | Station Data Foundation — one name per concept and global identifiers (ADR-0033), SQLite station database (ADR-0037), versioned schema migrations from this release on (ADR-0039), the model of every detection on record (ADR-0046)                                      | ✅ Done        |
| **v0.9.1** | Station Fixes — what the first station runs of v0.9.0 showed: limits for every service in one place with a budget test (ADR-0020), service status files beside Redis (ADR-0041, first step), Recorder and Controller follow-ups, no schema change                         | ✅ Done        |
| **v0.9.2** | Pictures and Names — species pictures from the addresses Wikipedia names today and in every list of the app, BirdNET V2.4's common names in 37 languages, a confidence slider, `web-mock` retired, no schema change                                                       | ✅ Current     |
| v0.10.0    | Station API — one versioned HTTP API as the only way clients read or change a station (ADR-0032), sessions, tokens and roles (ADR-0034), service status without Redis (ADR-0041, first stage), the network operations (ADR-0048)                                                                                 | 🔨 In Progress |
| v0.11.0    | Web-Interface — Svelte single-page app on the Station API (ADR-0036): dashboard, recordings, detections, settings with the station's Wi-Fi (ADR-0048), service control. Replaces `web-mock`                                                                                                                   | 🧩 Begun       |
| *(next free)* | Fleet Stage 1 — stations report their status, a fleet server shows them in the Console and raises an alarm when one falls silent (ADR-0047). Takes its number when it is released                                                                                         | 🧩 Begun       |
| v0.12.0    | Secure Access — HTTPS on every hostname (ADR-0035), remote access via Tailscale                                                                                                                                                                                           | ⏳ Planned     |
| v0.13.0    | Supervisor — systemd runs every service of a station as a native unit, without containers: a template unit per Recorder, started by udev, so that recording starts without Controller and database (ADR-0042, to be written); the other services follow as units in one virtual environment; live logs without Redis (ADR-0041, second stage); the setup access point of a station without a network (ADR-0048). The Recorder's part is drawn forward, see the target below | ⏳ Planned     |
| v0.14.0    | Rollout & Updates — versioned images built by CI, a read-only A/B operating system image written to the station's card or NVMe, update pulled by the station with backup, migration and rollback (ADR-0044). Whether an update has one level, the image alone, or two is decided by a measurement: the recording gap of a reboot when udev starts the Recorder | ⏳ Planned     |
| v0.15.0    | Bats — on-device bat classification with a permissive model, BSG-BAT by default (ADR-0046), and BirdNET+ V3.0 as the bird model's default after its measurement on the station; needs v0.9.0 and v0.10.0                                                                  | 🧩 Begun       |
| v1.0.0     | MVP — a complete station that runs locally and autonomously, reachable on site and via Tailscale: hardening, security and licensing review, field trial on the reference hardware, operator documentation                                                                 | ⏳ Planned     |
| v1.0.0+    |                                                                                                                                                                                                                                                                           |               |
| v1.1.0     | Icecast — Live Opus audio stream from Recorder to Web-Interface                                                                                                                                                                                                           | ⏳ Planned     |
| v1.2.0     | Weather — Environmental data correlation                                                                                                                                                                                                                                  | ⏳ Planned     |
| v1.4.0     | Metadata Export — Daily Parquet snapshot of recordings, detections, weather to cloud (Cloud-Sync extension, analytics-optimized)                                                                                                                                             | ⏳ Planned     |
| v1.5.0     | Metered Uplinks — what a station uploads over LTE or satellite, by data tier and connection class (ADR-0038)                                                                                                                                                              | ⏳ Planned     |
| v1.6.0     | Lite Station — capture-only 48 kHz avian satellite on Raspberry Pi Zero 2 W using the native systemd units (v0.13.0) without local inference, buffering to SD and forwarding segments to a local LAN hub ([Lite Station](https://github.com/kyellsen/silvasonic/blob/main/docs/arch/lite_station.md)) | ⏳ Planned     |

> **Status column:** `✅ Current` is the released version, `🔨 In Progress` a milestone being built for one of the next releases, `🧩 Begun` a later milestone with work already in the tree, `⏳ Planned` one without.
>
> **Pending decisions:** Accepted on 2026-12-02: ADR-0032 (API), ADR-0036 (web interface), ADR-0039 (migrations), ADR-0045 (Rust kernels) and ADR-0046 (analysis models). Accepted on 2026-12-05: ADR-0040 (storage classes); its §2.6 on the SD card and the smallest RAM was answered on 2026-12-06 by ADR-0049. Accepted on 2026-12-06: ADR-0048 (network setup of a station, Wi-Fi), ADR-0047 (fleet stage 1), with the Console reachable from the tailnet only and the server on `brain` as a Podman Quadlet; its alarm channel, the station's critical alerts and its other open questions stay with Kyell; and ADR-0049 (reference hardware, storage media and platforms: a Raspberry Pi 5 with 4 GB and a 256 GB endurance SD card by default, with 8 GB and an NVMe for testing, the prototype and stations with a high write load; Debian, Ubuntu, Mint, Fedora and comparable distributions on arm64 and x86_64; supersedes ADR-0015). ADR-0041 (service status and logs without Redis) is accepted since 2026-12-06 in two stages, its §5: the status files are built with v0.10.0, the logs follow with v0.13.0. Still *Proposed*: 0034, 0035 and 0038. ADR-0032 was amended on 2026-12-06: the contract is written by hand and bound to the models by a test. Not yet written: 0042 (supervisor), 0044 (rollout). Decided by Kyell on 2026-12-07, to be recorded in ADR-0042 once a trial on the measuring station has given it numbers: a station runs its services as native systemd units without containers, the Recorder first; the units replace the Quadlets planned so far, and ADR-0042 names every ADR it supersedes or amends (0013, 0014 and 0029 among them). A Recorder program in Rust beside FFmpeg, which stays the audio engine, is a later change on which nothing waits. Decided by Kyell on 2026-12-05, to be recorded in ADR-0044: a station runs a read-only A/B operating system image from its first installation on. Installing over USB without an SD card, decided the same day, holds for the NVMe of the larger configuration; the reference station boots from its card (ADR-0049), so its image goes onto the card. The first task of each milestone is to accept or reject its ADRs; a rejection re-plans the milestone, not the code. Measurements on the Raspberry Pi 5 (8 GB, NVMe; measured since 2026-12-05) feed the decisions of v0.13.0, v0.14.0 and v0.15.0.
>
> **Moved:** Tailscale was planned for v1.5.0 and is now part of v0.12.0, because v1.0.0 is reachable remotely. Bats were planned for v1.3.0 and are now v0.15.0, part of the MVP (ADR-0046). The marketing website (formerly v0.10.0) is its own project, `kyellsen/silvasonic.de`, and no longer a station version. With the release of v0.9.0 on 2026-12-06: v0.8.1 has no tag of its own, since its fixes reached `dev` together with the schema of v0.9.0; BirdNET+ V3.0 as the default bird model moved from v0.9.0 to v0.15.0, where it is measured on the station beside the bat worker; the other tasks v0.9.0 left open are named, each with its new milestone, in [Milestone v0.9.0](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_9_0.md#moved-to-later-milestones).

---

## Target: Continuous Operation from 2027-01-01 (TO-BE)

Two stations and the fleet view run without interruption from 2027-01-01 and collect a year of data. Until then the stations run at the desk, or outside for some hours, and losing data is accepted.

When time is short the order is data before interface before fleet: identifiers, model provenance, migrations and the storage rule cannot be repaired once continuous operation has begun, while the supervisor, the operating system image, roles and HTTPS can follow during operation. One part of the supervisor does not wait: the recording path. Segment names and the layout of the disk stay in a year of data, and a change to how the Recorder is started is safer before that year than within it.

| What the target needs                                                                                                              | Milestone      | State on 2026-12-06                                          |
| ---------------------------------------------------------------------------------------------------------------------------------- | -------------- | ------------------------------------------------------------ |
| The station's data: schema, migrations, the model of every detection                                                               | v0.9.0         | Released                                                     |
| The storage rule: every stream of every microphone is archived in full, the budget only raises an alarm (ADR-0040); the archive target is connected before any run of more than two or three days | beside v0.10.0 | ADR accepted; the Janitor's stages run, the archive target is not connected |
| The API a person and the fleet need: login, sessions and the writes                                                                | v0.10.0        | 45 of 94 operations served, nine writes among them, no login  |
| The interface: view and listen first, then settings and review                                                                     | v0.11.0        | 22 of 34 tasks; plays in the gate and in CI against the built stack, not yet on a deployed station; no login; of the settings only the station's name, location and time zone can be changed |
| Fleet stage 1: both stations report, a silence reaches a person                                                                    | Fleet Stage 1  | 53 of 65 tasks; no server deployed, it goes onto `brain`     |
| Bats: the worker switched on, with a trigger that stays quiet in a quiet room and a budget for clips                               | v0.15.0        | 8 of 14 tasks; the module is off on every station            |
| The recording path under systemd: the Recorder as a unit of the host, started by udev, with one configuration file per microphone; segment name and workspace layout as one module of core; workspace and database on a data partition of their own, with room for two system slots before it | v0.13.0, drawn forward | Decided on 2026-12-07; a trial with today's Recorder on the measuring station comes first. What has not run cleanly by about 2026-12-28 does not start into the year: the Recorder then stays in its container |
| The second station (Raspberry Pi 5, 4 GB)                                                                                          | —              | Expected in mid-December 2026; installed with the data partition |

Secure Access (v0.12.0), the rest of the Supervisor (v0.13.0: every other service as a native unit, the gate starting units, Redis and compose retired) and Rollout & Updates (v0.14.0) follow during operation; the stations of the target are installed with the prototype playbook, which lays out the data partition and installs the Recorder's unit. During the year a station therefore runs its Recorder under systemd and its other services in containers.

**How releases are cut:** a release closes the milestone in progress, is tagged, and runs on a station before its final tag ([Release Checklist](https://github.com/kyellsen/silvasonic/blob/main/docs/development/release_checklist.md)). A task that does not block it moves, by name, to a later milestone. Work of later milestones may already be in the tree, switched off or marked incomplete; the release notes in the milestone document say what a station can do with the release. Version numbers follow the order of release: Fleet Stage 1 takes the next free number when it is cut, and a milestone released out of the planned order is renumbered then.

---

## Architecture Work beside the Milestones

A review of the whole system on 2026-12-06 named where interfaces and data structures are defined twice or reach across a boundary. Kyell decided on that day which changes are made now. They run beside the milestones and change no behaviour, but for the defects they remove.

| Change | What it removes | State on 2026-12-06 |
| --- | --- | --- |
| The contract is written by hand and bound to the models by a test (ADR-0032) | Nine differences between `docs/api/openapi.yaml` and `core/schemas/api.py` | **AS-IS:** the test is in the gate, six differences are settled, three are listed by name |
| One package for the HTTP pieces two services share, `silvasonic.apikit` | The fleet server imported the Station API | **AS-IS:** the fleet server and the Station API import it; the Station API keeps no copy of its own |
| Gate rules as tests: which package may import which, which module may write which table, the ORM models against the schema the migrations build | Coupling that nobody decided | **AS-IS:** all three are in the gate, each exception with its reason and the condition under which it falls |
| The resource limits of the Tier 2 services in one place, sized for a station with 4 GB RAM | Eleven differences between the Controller and `compose.yml`; four services without a memory limit (ADR-0020) | **TO-BE,** next |
| The rules of a recording's state in one module of core, and a reconciliation at start that makes a booked but empty file honest | A recording listed as complete whose file is empty after a power cut | **TO-BE,** with the Recorder's durable segments |
| Segment name and workspace layout as one module of core | The name is built and parsed in several services; a microphone's workspace name holds its profile | **TO-BE,** before 2027-01-01 |
| The development tools: `db-viewer` read-only, `web-mock` retired | Free SQL on a writing session, started by default | **AS-IS:** `web-mock` is retired (2026-12-07, R11): no ref after v0.9.1 starts it, and the Gateway no longer waits for it; stations drop it with their next rollout. **TO-BE:** `db-viewer` read-only |
| One base package for the analysis workers, `silvasonic.analysis` | BirdNET and bats repeat loop, claim and result writing | **TO-BE,** with the bats trigger |
| A typed schema for the heartbeat's status | Each reader parses the status by hand | **TO-BE,** with status without Redis (ADR-0041, v0.10.0) |
| A register of the modules, a slimmer core, the Janitor split by task | — | **TO-BE,** after 2027-01-01 |

---

## Detailed Implementation Plans

For concrete, phase-level implementation tasks see:

- **[Milestone v0.1.0](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_1_0.md)** — Phases & tasks for Requirements Engineering & Specification
- **[Milestone v0.2.0](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_2_0.md)** — Phases & tasks for Service Infrastructure
- **[Milestone v0.3.0](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_3_0.md)** — Phases & tasks for Tier 2 Container Management
- **[Milestone v0.4.0](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_4_0.md)** — Phases & tasks for Audio Recording (Dual Stream)
- **[Milestone v0.5.0](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_5_0.md)** — Phases & tasks for Analysis & Backend Orchestration
- **[Milestone v0.6.0](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_6_0.md)** — Phases & tasks for Processor Cloud Sync (Upload Worker)
- **[Milestone v0.7.0](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_7_0.md)** — Gateway (Caddy reverse proxy, HTTPS termination, internal routing)
- **[Milestone v0.7.1](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_7_1.md)** — DB-Viewer
- **[Milestone v0.8.0](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_8_0.md)** — BirdNET (On-device Avian Inference)
- **[Milestone v0.8.1](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_8_1.md)** — Field Hardening (shipped inside v0.9.0)
- **[Milestone v0.9.0](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_9_0.md)** — Station Data Foundation (naming, SQLite, migrations)
- **[Milestone v0.9.1](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_9_1.md)** — Station Fixes (limits, status files, Recorder and Controller follow-ups)
- **[Milestone v0.9.2](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_9_2.md)** — Pictures and Names (species pictures, common names, `web-mock` retired)
- **[Milestone v0.10.0](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_10_0.md)** — Station API (contract, authentication, roles)
- **[Milestone v0.11.0](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_11_0.md)** — Web-Interface (Svelte single-page app)
- **[Milestone Fleet Stage 1](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_fleet_stage_1.md)** — Status reports, fleet server, Console (ADR-0047)
- **[Milestone v0.12.0](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_12_0.md)** — Secure Access (HTTPS, Tailscale)
- **[Milestone v0.13.0](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_13_0.md)** — Supervisor (native systemd units)
- **[Milestone v0.14.0](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_14_0.md)** — Rollout & Updates
- **[Milestone v0.15.0](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_0_15_0.md)** — Bats (on-device bat classification, ADR-0046)
- **[Milestone v1.0.0](https://github.com/kyellsen/silvasonic/blob/main/docs/development/milestones/milestone_1_0_0.md)** — MVP (hardening, security and licensing review, field trial, operator docs)

---

## See Also

- **[VISION.md](https://github.com/kyellsen/silvasonic/blob/main/VISION.md)** — Core philosophy, architecture, design principles
- **[README.md](https://github.com/kyellsen/silvasonic/blob/main/README.md)** — Project overview, quick start
- **[docs/index.md](https://github.com/kyellsen/silvasonic/blob/main/docs/index.md)** — Full technical documentation
