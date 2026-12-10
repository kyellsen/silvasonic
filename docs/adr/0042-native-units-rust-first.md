# ADR-0042: Native systemd Units and Rust-First Station Architecture

> **Status:** Accepted • **Date:** 2026-12-10 • **Decision:** Made by the chief on the owner's direction (2026-12-10)
> **Supersedes (for stations):** [ADR-0004](0004-use-podman.md), [ADR-0013](0013-tier2-container-management.md), [ADR-0014](0014-dual-deployment-strategy.md), [ADR-0019](0019-unified-service-infrastructure.md), [ADR-0024](0024-ffmpeg-audio-engine.md), [ADR-0029](0029-system-worker-orchestration.md)
> **Amends:** [ADR-0007](0007-rootless-os-compliance.md), [ADR-0020](0020-resource-limits-qos.md), [ADR-0022](0022-live-log-streaming.md), [ADR-0045](0045-rust-signal-kernels.md)
> **Carries forward:** [ADR-0041](0041-service-status-and-logs-without-redis.md), [ADR-0044](0044-rollout-and-updates.md), [ADR-0047](0047-fleet-stage-1-status-reports.md), [ADR-0048](0048-network-setup-wifi.md), [ADR-0049](0049-reference-hardware-media-and-platforms.md)

## 1. Context & Problem

**AS-IS:** A Silvasonic station runs on a Raspberry Pi 5 (Debian 13, `aarch64`) as a stack of rootless Podman containers managed by `podman-compose` (under a systemd user unit) and a privileged Python Controller speaking to the host Podman socket ([ADR-0004](0004-use-podman.md), [ADR-0013](0013-tier2-container-management.md)). Redis carries status heartbeats, live log streaming, and an unused reconcile nudge ([ADR-0019](0019-unified-service-infrastructure.md), [ADR-0022](0022-live-log-streaming.md)), while status files under `$XDG_RUNTIME_DIR/silvasonic` have been introduced beside Redis for the Station API ([ADR-0041](0041-service-status-and-logs-without-redis.md) stage 1). Only the network helper already runs as a native systemd system unit ([ADR-0048](0048-network-setup-wifi.md)).

Running the station stack on real hardware surfaced structural defects that containers and rootless user units cannot fix cleanly:

1. **No real kernel OOM protection or I/O priority for the Recorder.** Rootless Podman lacks `CAP_SYS_RESOURCE` and silently clamps `oom_score_adj=-999` to the user session's floor (`200` under a user systemd session, `0` under SSH; [ADR-0020 §2.3](0020-resource-limits-qos.md)). On Debian 13, the user slice (`user@1000.service`) delegates `cpu`, `memory`, and `pids` but **not** `io`, so `IOWeight` cannot be enforced for user-owned processes. Podman also dropped Tier 2 CPU quotas when sent without a period.
2. **Recording startup depends on the control plane.** After a power cut, no Recorder can start until `podman-compose` → `database-migrate` → Redis → Controller → SQLite → Podman socket all succeed. Any failure in the orchestration chain blocks audio capture.
3. **Container assumptions collide with native operation.** Every Tier 2 service binds port `9500` on `0.0.0.0`, which collides natively and exposes internal endpoints on the LAN. `/run/silvasonic` had competing `RuntimeDirectory=silvasonic` declarations across units. Container paths (`/data/...`, `/app/...`), container DNS hostnames (`api:8000`), and baked-in ML model layers inside OCI images add deployment weight (~13+ GB in the container image store) and prevent clean reuse in a read-only A/B OS image ([ADR-0044](0044-rollout-and-updates.md)).
4. **Audio capture and ultrasonic DSP bottlenecks.** Driving FFmpeg as a subprocess ties the most critical path to FFmpeg CLI flag drift across releases and adds subprocess supervision complexity. Ultrasonic bat triggering and signal processing in Python/NumPy consume multiple seconds of CPU per 10-second 384 kHz segment.

**Direction (2026-12-10):** The owner set a clear MVP direction: the product is built as an MVP and the measuring station serves as a test bench where planned rollout interruptions are accepted (while silent audio loss and unintended audio deletion remain defects); Rust comes first for heavy workloads and privileged daemons; the Rust Recorder without FFmpeg and a container-free station stack move forward now rather than after 2027-01-01; automated verification is mandatory at every layer; and cross-component interfaces are specified and versioned up front because the station, web application, and fleet server all depend on them.

---

## 2. Decision

**TO-BE:** **We chose:** Every service on a Silvasonic station runs as a **native systemd system unit** under an unprivileged system user `silvasonic` (with targeted exceptions for the root network helper and system Caddy), with **no containers, no Podman, and no Redis on the station**. Heavy workloads and privileged daemons move to **Rust** (starting with the FFmpeg-free Recorder now and ultrasonic bat signal processing next), while ecosystem-bound services stay in **Python**. All cross-language interfaces are defined once as Pydantic models in `packages/core`, exported to JSON Schema under `contracts/`, and tested against shared example suites in both Python and Rust.

The off-station **fleet server** (`services/fleet`) is unaffected by the container exit on stations and remains a container deployed as a Podman Quadlet on its host ([ADR-0047](0047-fleet-stage-1-status-reports.md)).

### 2.1 Language Split (D-1)

Rust is used for heavy real-time/compute workloads and privileged host daemons; Python remains where its web, ML-binding, and orchestration ecosystems deliver the primary value. This supersedes [ADR-0024](0024-ffmpeg-audio-engine.md) for target capture (keeping Python+FFmpeg as fallback until the Stage 1 soak passes) and amends [ADR-0045](0045-rust-signal-kernels.md), which previously restricted Rust to PyO3 signal kernels and kept Recorder capture in FFmpeg.

| Component | AS-IS | TO-BE | Stage |
| --- | --- | --- | --- |
| **Recorder** | Python + FFmpeg in container | **Rust** standalone binary (no FFmpeg), native systemd template unit | Stage 1 (now) |
| **Bat trigger & ultrasonic DSP** | Python / NumPy | **Rust** binary / crate in the same Cargo workspace | Stage 3 (next) |
| **Processor** (Indexer, Janitor, Uploader) | Python in container | Python native unit first; **Rust** after MVP | Stage 2 / Post-MVP |
| **Network helper** (root daemon) | Python native unit | Python native unit first; **Rust** rewrite after MVP | Post-MVP |
| **Controller** | Python managing containers | **Python**, reduced to enrollment, config rendering, unit switching, model selection, status health | Stage 2 |
| **Station API** | FastAPI in container | **Python (FastAPI)** native unit on loopback | Stage 2 |
| **BirdNET worker** | Python (LiteRT / ONNX Runtime) in container | **Python** native unit (inference runs in C++ runtimes) | Stage 2 |
| **Fleet server** (off-station) | FastAPI container (Quadlet) | **Python (FastAPI)** container (unchanged, [ADR-0047](0047-fleet-stage-1-status-reports.md)) | Unchanged |
| **Web interface** | TypeScript / SvelteKit static build | **TypeScript / SvelteKit** static build served by system Caddy ([ADR-0036](0036-svelte-spa-frontend.md)) | Stage 2 |
| **Gateway** | Caddy container | **Caddy** system package on host | Stage 2 |
| **Redis** | Redis container | **Removed** from stations (status files + journald) | Stage 2 |

> **Note on ADR-0051:** The detailed full-stack FLAC-first local storage proposal (**ADR-0051**) stays **`Proposed`** until its field verification and cross-service FLAC storage changes are formally accepted. ADR-0042 decides the Rust Recorder without FFmpeg and native units immediately; `recorder-config` supports both `wav` and `flac` formats so migration is staged cleanly.

### 2.2 Native systemd System Units (D-2)

Every station service runs as a **systemd system unit** (`/etc/systemd/system/` or `/usr/lib/systemd/system/` linked from the active release), grouped under `silvasonic.target`:

*   **Dedicated unprivileged user:** Station services run as system user `silvasonic` (group `silvasonic`, supplementary group `audio` only on the Recorder and Controller; supplementary group `systemd-journal` only on the API for reading `silvasonic-*` journal entries).
*   **Targeted exceptions:** `silvasonic-network-helper.service` runs as `root` with a minimal Unix-socket boundary (`SO_PEERCRED`, [ADR-0048](0048-network-setup-wifi.md)); the Gateway runs under the distribution's `caddy` system package unit with a Silvasonic drop-in/Caddyfile.
*   **Hardening:** Every service unit applies systemd sandboxing (`ProtectSystem=strict`, `ProtectHome=yes`, `NoNewPrivileges=yes`, `PrivateTmp=yes`, `ProtectKernelTunables=yes`, `ProtectKernelModules=yes`, `ProtectControlGroups=yes`, explicit `ReadWritePaths=` / `ReadOnlyPaths=`, `DevicePolicy=closed`, and `IPAddressDeny=any` where no network access is needed).
*   **Why system units:** System units give the Recorder real kernel `OOMScoreAdjust=-999`, `CPUWeight=1000`, `IOWeight=1000`, and `Nice=-10` (impossible under rootless user units or rootless Podman); `udev` activates system units directly on boot and USB hot-plug; and the exact same unit set drops into the read-only `slot-a`/`slot-b` root filesystem of [ADR-0044](0044-rollout-and-updates.md).

### 2.3 Recording Independent of the Control Plane (D-3)

Audio capture never depends on the Station API, the Controller, SQLite, or the network:

1.  A **udev rule** matches connected USB sound cards (`SUBSYSTEM=="sound"`, `KERNEL=="card*"`, `ENV{SOUND_INITIALIZED}=="1"`), derives or matches the microphone's stable `hardware_id` (USB vendor/product/serial or USB port path), exposes a deterministic device alias, and pulls in `silvasonic-recorder@<hardware-id>.service` via `SYSTEMD_WANTS=`.
2.  `silvasonic-recorder@<hardware-id>.service` declares:
    *   `BindsTo=` and `After=` on the microphone's sound device unit so unplugging the microphone stops the Recorder cleanly without restart loops.
    *   `ConditionPathExists=/var/lib/silvasonic/config/recorder/<hardware-id>.json` so unenrolled or disabled microphones do not record.
3.  The Recorder reads **only** `/var/lib/silvasonic/config/recorder/<hardware-id>.json` (contract [`recorder-config`](../arch/contracts/recorder_config.md)). It has **no database access, no network listener, and no Redis connection**.
4.  If the Controller, Station API, Processor, or SQLite database is stopped, crashed, or migrating, an enrolled microphone continues recording — and starts recording automatically on boot or USB replug.

### 2.4 Filesystem Layout & Network Exposure (D-4)

Code, install-time configuration, persistent station data, and volatile runtime state live in four strictly separated roots (preserving the Two-Worlds principle of [ADR-0005](0005-two-worlds-separation.md) and mapping directly onto [ADR-0044 §2.1](0044-rollout-and-updates.md)):

| Root | Ownership & Mode | Contents |
| --- | --- | --- |
| `/opt/silvasonic/releases/<version>/` | `root:root`, read-only to `silvasonic` | Immutable release directory: Rust binaries (`bin/`), uv-managed pinned CPython interpreter + `uv sync --frozen` virtualenv (`venv/`), static web build (`web/`), systemd units / udev / tmpfiles / polkit templates (`deploy/`), SQL migrations, OpenAPI contract + defaults/profiles (`share/`), and `release-manifest.json`. Symlink `/opt/silvasonic/current` points atomically to the active release. |
| `/etc/silvasonic/station.env` | `root:silvasonic`, `0640` | Install-time station settings only (`SILVASONIC_DATA_ROOT`, Gateway bind settings). |
| `/etc/silvasonic/fleet.env` *(optional)* | `root:silvasonic`, `0640` | Optional fleet server endpoint configuration; its presence gates `silvasonic-fleet-agent.service` via `ConditionPathExists=/etc/silvasonic/fleet.env`. Secrets such as the fleet station token move to systemd `LoadCredential=` files readable only by their owning unit. |
| `/var/lib/silvasonic/` (`SILVASONIC_DATA_ROOT`) | `silvasonic:silvasonic` (except `network-helper/` `root:root` `0700`) | Single configurable data root so mounting a dedicated `data` partition requires zero code changes. Subdirectories: `config/` (Controller-generated configs such as `config/recorder/<hardware-id>.json`), `database/` (`silvasonic.db`, `-wal`, `-shm`, migration backups), `recorder/<workspace_name>/{.buffer,data}/{raw,processed}/` (plus segment journals), `processor/`, `birdnet/`, `bats/`, `controller/`, `models/` (pinned ML weights and labels verified by SHA-256), `network-helper/`. |
| `/run/silvasonic/` | Created by **one** `tmpfiles.d` config (`silvasonic:silvasonic`, `0755`, plus static singleton subdirs) | Volatile tmpfs runtime directory. **No unit sets `RuntimeDirectory=silvasonic`** (eliminating the dual-owner race where stopping one unit could delete another unit's files or sockets). Holds `/run/silvasonic/<service-id>/status.json` ([ADR-0041](0041-service-status-and-logs-without-redis.md)) and `/run/silvasonic/network-helper.sock` ([ADR-0048](0048-network-setup-wifi.md)). |

**Network exposure rule:**

*   **No Silvasonic service binds `0.0.0.0`.**
*   Recorder, Controller, Processor, BirdNET, Bats, and Fleet-Agent open **no TCP listening port at all**. Health is reported through `/run/silvasonic/<service-id>/status.json` plus systemd `sd_notify` (`READY=1`, `WATCHDOG=1`, `STOPPING=1`).
*   The Station API listens strictly on loopback (`127.0.0.1:8000`).
*   Only the Gateway (system-package Caddy) faces the network (port `80`, and `443` with v0.12.0 / [ADR-0035](0035-https-and-certificates.md)), serving `/opt/silvasonic/current/web` and reverse-proxying `/api/*` to `127.0.0.1:8000`.

### 2.5 Reduced Controller & Journald Logging (D-5)

The Controller sheds container orchestration and becomes a small, unprivileged host-reconciliation daemon:

*   **Kept:** ALSA/sysfs USB device scanning (`device_scanner`), profile matching (`profile_matcher`), microphone enrollment and `microphones` repository (`workspace_name` allocation), database seeding (`defaults.yml`, profiles, modules, auth defaults), rendering database state into atomic configuration files under `/var/lib/silvasonic/config/` (with monotonic `revision`), starting/stopping/restarting `silvasonic-*` units through systemd over D-Bus authorized by a narrowly scoped **polkit rule restricted solely to `silvasonic-*.service` units**, choosing the BirdNET model against the host RAM budget ([ADR-0020](0020-resource-limits-qos.md), [ADR-0046](0046-permissive-analysis-models.md)), and reading `/run/silvasonic/*/status.json` for health monitoring.
*   **Removed:** `podman_client`, `container_manager`, container `Tier2ServiceSpec` / `config_hash` logic, `nudge_subscriber`, and `log_forwarder`.
*   **Logs via journald:** Every station service writes structured JSON lines to stdout/stderr, collected by `systemd-journald`. The Station API's `GET /logs` and `GET /logs/stream` routes read the journal filtered exclusively to `silvasonic-*.service` units. Redis leaves the station completely (completing [ADR-0041](0041-service-status-and-logs-without-redis.md) stage 2 and amending [ADR-0022](0022-live-log-streaming.md)).

### 2.6 Resource Limits & QoS under systemd (D-6)

[ADR-0020](0020-resource-limits-qos.md)'s 4 GB Pi 5 memory budget (2560 MiB cap across two Recorders, all infrastructure services, and both analysis workers) and OOM priority hierarchy move verbatim to systemd cgroup v2 unit directives:

*   `MemoryHigh` (soft throttle ceiling before hard OOM) and `MemoryMax` (hard cap).
*   `CPUWeight` (relative scheduling share under contention) and `CPUQuota` (upper bound on background/helper services).
*   `IOWeight` (block I/O priority — now enforceable because system units have `io` controller access).
*   `OOMScoreAdjust` (`-999` Recorder, `300` core infrastructure, `500` analysis workers, `900` network helper) and `Nice` (`-10` Recorder, `0` infrastructure, `+10` analysis workers).

Removing Redis frees 128 MiB, accommodating `silvasonic-network-helper.service` (128 MiB) while holding the total default 4 GB Pi 5 shipped budget at **2464 MiB ≤ 2560 MiB** (see §2.10).

### 2.7 Single-Source Contracts (D-7, D-8)

To keep Python services, Rust binaries, and external tools (web app, fleet server) aligned without hand-maintained duplicate types:

*   **Source of truth:** Pydantic v2 models in `packages/core/src/silvasonic/core/schemas/` ([AGENTS.md §8](https://github.com/kyellsen/silvasonic/blob/main/AGENTS.md)).
*   **JSON Schema export:** `scripts/export_contracts.py` deterministically exports Draft 2020-12 JSON Schema files to top-level [`contracts/`](https://github.com/kyellsen/silvasonic/blob/main/contracts/README.md).
*   **Rust codegen / validation:** Rust crates generate or bind their `serde` types from `contracts/<name>/schema.json`.
*   **Drift gate & cross-language fixtures:** A unit test fails if any checked-in `schema.json` differs from `scripts/export_contracts.py`. Every contract ships with `valid_*.json` and `invalid_*.json` examples that both Python and Rust test suites must verify.

Five contracts are fixed now (prose specifications under [`docs/arch/contracts/`](../arch/contracts/index.md)):

1.  **`recorder-config`** ([spec](../arch/contracts/recorder_config.md)) — JSON config file written by the Controller and read by the Recorder (`revision`, `instance_id`, `profile_slug`, `workspace_name`, discriminated `device` selector, `audio`/`processing`/`stream` sections, output format, runtime intervals).
2.  **`service-status`** ([spec](../arch/contracts/service_status.md)) — `/run/silvasonic/<instance_id>/status.json` heartbeat payload (`HeartbeatPayload`).
3.  **`segment-journal`** ([spec](../arch/contracts/segment_journal.md)) — Daily UTC NDJSON file (`<data_root>/recorder/<workspace_name>/data/<stream>/segments-YYYY-MM-DD.jsonl`) appended by the Recorder beside each stream on segment promotion (`name`, `stream`, `started_at`, `sample_rate_hz`, `channels`, `frames`, `duration_s`, `size_bytes`, `sha256`, `gap_before_s`, `run_id`), enabling the Indexer to ingest segments without probing audio headers.
4.  **`release-manifest`** ([spec](../arch/contracts/release_manifest.md)) — `release-manifest.json` per CI release bundle (`version`, `commit`, `built_at`, `target_arch`, `artifacts` with `size_bytes` and `sha256`, `min_schema_version`, `contracts` version map, optional pinned `models`).
5.  **`fleet-report`** ([spec](../arch/contracts/fleet_report.md)) — `StationReport` sent outbound by `fleet-agent` to `POST /api/v1/reports`; reuses the exact Station API schemas (`Station`, `StationStatus`, `Microphone`, `Storage`, `DetectionTimeline`, `Alert`), adds `protocol_version`, and fixes the compatibility rule (server accepts current and previous protocol version; additions are optional; nothing is removed within a major version; outbound-only).

### 2.8 Releases, Rollout & Measuring-Station Migration (D-9, D-10)

*   **Release build (D-9):** CI builds one release bundle for the exact tested commit: Rust binaries compiled for `aarch64` in a Debian 13 environment (matching target glibc 2.41) and `x86_64`, the static SvelteKit web build, systemd unit / udev / tmpfiles / polkit files, SQL migrations, OpenAPI contract and profile defaults, and `release-manifest.json`.
*   **Station install & rollback (D-9):** The station unpacks the verified bundle into `/opt/silvasonic/releases/<version>/`, provisions the root-owned pinned Python venv (`uv sync --frozen` using the pinned CPython 3.14 interpreter), fetches pinned ML models with SHA-256 verification into `/var/lib/silvasonic/models/`, and records the previous `/opt/silvasonic/current` target and pre-migration SQLite `PRAGMA user_version`. Next, it runs the **new** release's migration entrypoint directly (`/opt/silvasonic/releases/<version>/venv/bin/python -m silvasonic.core.database.migrate`, which writes a consistent `VACUUM INTO` backup beside `silvasonic.db` before applying pending SQL files per [ADR-0039](0039-schema-migrations.md); a non-zero exit aborts with the running release untouched). On migration success, the installer atomically flips `/opt/silvasonic/current`, refreshes shipped systemd/udev/tmpfiles/polkit files, runs `systemctl daemon-reload` and `systemd-tmpfiles --create`, restarts `silvasonic-database-migrate.service` (now executing against the new `current`) and `silvasonic.target` (propagating via `PartOf=silvasonic.target` to all running Tier 1 daemons), and explicitly restarts any active `silvasonic-recorder@*.service` instances plus active analysis workers (`silvasonic-birdnet.service`, `silvasonic-bats.service`) and `caddy.service` (when web/Caddyfile artifacts changed). It then runs a strictly local automated acceptance check (every active unit running from the new release, genuine audio segment promotion by the new Recorder, local API health). **On acceptance-check failure (rollback):** the installer flips `/opt/silvasonic/current` back to the previous release, refreshes unit files and runs `systemctl daemon-reload`; if `PRAGMA user_version` increased during the upgrade, it stops all database-client units (`silvasonic.target`, `silvasonic-birdnet.service`, `silvasonic-bats.service`), replaces `silvasonic.db` with the pre-migration `VACUUM INTO` backup, and deletes the `-wal` and `-shm` files beside it (preventing WAL replay and `EXIT_NEWER` / `SchemaVersionError`, matching [ADR-0044 §2.3](0044-rollout-and-updates.md)); finally it restarts `silvasonic-database-migrate.service`, `silvasonic.target`, active `silvasonic-recorder@*.service` instances, and enabled workers (`silvasonic-birdnet.service`, `silvasonic-bats.service`).
*   **Safety net during cut-over:** On the measuring station, the previous container stack stays installed (stopped) for one week after cut-over as an immediate fallback.
*   **Forward path to A/B OS images:** [ADR-0044](0044-rollout-and-updates.md) RAUC bundles later carry the exact same `/opt/silvasonic/releases/<version>/` tree inside read-only `slot-a`/`slot-b` while keeping `/var/lib/silvasonic/` on the `data` partition.
*   **Measuring-station migration (D-10):** The existing workspace is moved once into `/var/lib/silvasonic/` and handed over to `silvasonic:silvasonic`; nothing is deleted. Rebooting, kernel command line edits, boot order changes, and network configuration remain owner-executed actions.

### 2.9 Target Rollout Stages (D-11)

Dates are targets, not commitments; details live in [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md) and [Milestone v0.13.0](../development/milestones/milestone_0_13_0.md).

| Stage | Scope | Target Date |
| --- | --- | --- |
| **Stage 0** | Switch workflow, land surviving fixes (network helper off, bat trigger with migration, app fixes), lock contracts and architecture (this ADR) | 2026-12-11 |
| **Stage 1** | Rust Recorder without FFmpeg: fix review findings, fault-injection tests, release bundle, udev-started unit, rollout on the measuring station | 2026-12-13 |
| **Stage 2** | Container-free station stack: slimmed Controller, all services as native systemd units, Redis and Podman removed, release-bundle deployment | 2026-12-18 |
| **Stage 3** *(parallel from Stage 1)* | Authentication in small slices ([ADR-0034](0034-authentication-and-authorization.md)), web app fixes and live events, bat trigger in Rust, negative test, bat module re-enabled | 2026-12-22 |
| **Stage 4** | Fleet server operational with fixed alarms ([ADR-0047](0047-fleet-stage-1-status-reports.md)), second station provisioned cleanly from the release bundle | 2026-12-28 |
| **Stage 5** | Continuous soak run of both stations, final cleanup before 2027-01-01 | 2026-12-31 |
| **Post-MVP** | Processor and network helper in Rust, RAUC A/B OS updates ([ADR-0044](0044-rollout-and-updates.md)), fleet-triggered updates | 2027 |

### 2.10 Unit Layout Table (TO-BE)

All units run as systemd **system units**. Unit files themselves are authored in the Stage 1 and Stage 2 implementation packages. Every service besides `caddy.service` and `silvasonic-network-helper.service` uses the common baseline hardening block (`NoNewPrivileges=yes`, `PrivateTmp=yes`, `ProtectSystem=strict`, `ProtectHome=yes`, `ProtectKernelTunables=yes`, `ProtectKernelModules=yes`, `ProtectControlGroups=yes`, `ProtectClock=yes`, `LockPersonality=yes`, `RestrictSUIDSGID=yes`, `MemoryDenyWriteExecute=yes` except where JIT/ONNX/Python ctypes requires `no`, `CapabilityBoundingSet=`).

| Unit | User / Group (+ Supp. Groups) | Type & Health / Watchdog | Started By & Ordering | Reads / Writes | Limits & QoS (`MemHigh` / `MemMax` / `CPU` / `IO` / `OOM` / `Nice`) | Unit-Specific Hardening & Network |
| --- | --- | --- | --- | --- | --- | --- |
| **`silvasonic.target`** | — | Target | `WantedBy=multi-user.target` | — | — | Aggregates enabled Tier 1 units (`Wants=` API, Controller, Processor, optional Fleet-Agent/Network-Helper; each declares `PartOf=silvasonic.target` so `systemctl restart/stop silvasonic.target` propagates to running daemons). Never includes or blocks Recorders. |
| **`silvasonic-database-migrate.service`** | `silvasonic:silvasonic` | `Type=oneshot`, `RemainAfterExit=yes` | `RequiredBy=` DB-client units; `Before=silvasonic-controller.service silvasonic-processor.service silvasonic-api.service silvasonic-birdnet.service silvasonic-bats.service` (restarted explicitly after flipping `current` on rollout/rollback) | **R:** `/opt/silvasonic/current`, `/etc/silvasonic/station.env` · **RW:** `/var/lib/silvasonic/database` | `192M` / `256M` / `CPUQuota=50%` / `IOWeight=100` / `OOM=300` / `Nice=0` | `PrivateNetwork=yes`, `DevicePolicy=closed`, `ReadWritePaths=/var/lib/silvasonic/database` |
| **`silvasonic-recorder@<hardware-id>.service`** | `silvasonic:silvasonic` (`audio`) | `Type=notify`, `NotifyAccess=main`, `WatchdogSec=90s` (fed on segment promotion only; aligns with `recorder-config` `segment_duration_s <= 60s`), `Restart=on-failure`, `RestartSec=3s`, `TimeoutStopSec=25s` | **udev rule** (`SYSTEMD_WANTS=`); `BindsTo=` + `After=` sound device alias; `ConditionPathExists=/var/lib/silvasonic/config/recorder/%i.json`; independent of `silvasonic.target` (restarted explicitly by installer on rollout/rollback) | **R:** `/opt/silvasonic/current`, `/etc/silvasonic/station.env`, `/var/lib/silvasonic/config/recorder/%i.json` · **RW:** `/var/lib/silvasonic/recorder`, `/run/silvasonic` (creates dynamic `%i/status.json` subdir on hot-plug) · **Dev:** `/dev/snd` | `192M` / `256M` / `CPUWeight=1000` / `IOWeight=1000` / `OOM=-999` / `Nice=-10` | `PrivateNetwork=yes` (no TCP listener), `DevicePolicy=closed`, `DeviceAllow=char-alsa rw`, `RestrictAddressFamilies=AF_UNIX` (for `sd_notify`), `MemoryDenyWriteExecute=yes` |
| **`silvasonic-controller.service`** | `silvasonic:silvasonic` (`audio`) | `Type=notify`, `WatchdogSec=60s`, `Restart=on-failure`, `RestartSec=5s` | `WantedBy=silvasonic.target`; `PartOf=silvasonic.target`; `After=silvasonic-database-migrate.service` | **R:** `/opt/silvasonic/current`, `/etc/silvasonic/station.env`, `/proc/asound`, `/sys/class/sound`, `/run/silvasonic` · **RW:** `/var/lib/silvasonic/database`, `/var/lib/silvasonic/config`, `/var/lib/silvasonic/controller`, `/var/lib/silvasonic/recorder` (mkdir only), `/run/silvasonic/controller` | `128M` / `160M` / `CPUWeight=100` / `CPUQuota=100%` / `IOWeight=100` / `OOM=300` / `Nice=0` | `PrivateNetwork=yes` (no TCP port), `RestrictAddressFamilies=AF_UNIX` (system D-Bus for scoped polkit unit control + `sd_notify`), `DevicePolicy=closed` |
| **`silvasonic-processor.service`** | `silvasonic:silvasonic` | `Type=notify`, `WatchdogSec=120s`, `Restart=on-failure`, `RestartSec=5s` | `WantedBy=silvasonic.target`; `PartOf=silvasonic.target`; `After=silvasonic-database-migrate.service silvasonic-controller.service` | **R:** `/opt/silvasonic/current`, `/etc/silvasonic/station.env` · **RW:** `/var/lib/silvasonic/database`, `/var/lib/silvasonic/recorder` (Janitor delete authority), `/var/lib/silvasonic/processor`, `/var/lib/silvasonic/birdnet` (clip cleanup), `/var/lib/silvasonic/bats` (clip cleanup), `/run/silvasonic/processor` | `160M` / `192M` / `CPUWeight=80` / `CPUQuota=100%` / `IOWeight=80` / `OOM=300` / `Nice=5` | Outbound network allowed only for Cloud-Sync (`rclone`); no listening TCP port (`RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6`), `DevicePolicy=closed` |
| **`silvasonic-api.service`** | `silvasonic:silvasonic` (`systemd-journal`) | `Type=notify`, `WatchdogSec=60s`, `Restart=on-failure`, `RestartSec=5s` | `WantedBy=silvasonic.target`; `PartOf=silvasonic.target`; `After=silvasonic-database-migrate.service silvasonic-controller.service` | **R:** `/opt/silvasonic/current`, `/etc/silvasonic/station.env`, `/var/lib/silvasonic/recorder`, `/var/lib/silvasonic/birdnet`, `/var/lib/silvasonic/bats`, `/run/silvasonic`, journal (`silvasonic-*`) · **RW:** `/var/lib/silvasonic/database` (WAL/writes when enabled), `/run/silvasonic/api` | `192M` / `256M` / `CPUWeight=100` / `CPUQuota=50%` / `IOWeight=100` / `OOM=300` / `Nice=0` | Binds **`127.0.0.1:8000` only**; `IPAddressDeny=any`, `IPAddressAllow=localhost`, `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6` (`AF_UNIX` `connect()` to `/run/silvasonic/network-helper.sock` works under `ProtectSystem=strict` without `ReadWritePaths=`), `DevicePolicy=closed` |
| **`silvasonic-birdnet.service`** | `silvasonic:silvasonic` | `Type=notify`, `WatchdogSec=180s`, `Restart=no` (Controller supervises start backoff) | Started/stopped by Controller via scoped polkit when `modules.birdnet.enabled=true` (restarted/stopped explicitly by installer on rollout/rollback); `After=silvasonic-database-migrate.service` | **R:** `/opt/silvasonic/current`, `/etc/silvasonic/station.env`, `/var/lib/silvasonic/config/birdnet.env`, `/var/lib/silvasonic/models`, `/var/lib/silvasonic/recorder` · **RW:** `/var/lib/silvasonic/database`, `/var/lib/silvasonic/birdnet`, `/run/silvasonic/birdnet` | Default V2.4: `448M` / `512M` (model-adjusted via drop-in/property: BNL `768M`, 12K `1088M`) / `CPUWeight=50` / `CPUQuota=100%` / `IOWeight=50` / `OOM=500` / `Nice=10` | No listening port; outbound HTTPS only when Wikipedia enrichment is enabled (otherwise `IPAddressDeny=any`), `DevicePolicy=closed`, `MemoryDenyWriteExecute=no` (ONNX/LiteRT JIT) |
| **`silvasonic-bats.service`** | `silvasonic:silvasonic` | `Type=notify`, `WatchdogSec=180s`, `Restart=no` (Controller supervises start backoff) | Started/stopped by Controller via scoped polkit when `modules.bats.enabled=true` (restarted/stopped explicitly by installer on rollout/rollback); `After=silvasonic-database-migrate.service` | **R:** `/opt/silvasonic/current`, `/etc/silvasonic/station.env`, `/var/lib/silvasonic/models`, `/var/lib/silvasonic/recorder` · **RW:** `/var/lib/silvasonic/database`, `/var/lib/silvasonic/bats`, `/run/silvasonic/bats` | `448M` / `512M` / `CPUWeight=50` / `CPUQuota=100%` / `IOWeight=50` / `OOM=500` / `Nice=10` | No listening port; `DevicePolicy=closed`, `MemoryDenyWriteExecute=no` (ONNX Runtime), `Environment=OPENBLAS_NUM_THREADS=1` |
| **`silvasonic-fleet-agent.service`** | `silvasonic:silvasonic` | `Type=notify`, `WatchdogSec=120s`, `Restart=on-failure`, `RestartSec=10s` | `WantedBy=silvasonic.target`; `PartOf=silvasonic.target` (when fleet reporting is configured); `ConditionPathExists=/etc/silvasonic/fleet.env`; `After=silvasonic-api.service network-online.target` | **R:** `/opt/silvasonic/current`, `/etc/silvasonic/fleet.env`, `LoadCredential=fleet-token` · **RW:** `/run/silvasonic/fleet-agent` (no DB, no recordings) | `96M` / `128M` / `CPUWeight=20` / `CPUQuota=10%` / `IOWeight=50` / `OOM=300` / `Nice=10` | Outbound-only HTTP(S) to `127.0.0.1:8000` and fleet server; no listening port; `DevicePolicy=closed`, `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6` |
| **`silvasonic-network-helper.service`** | `root:root` | `Type=notify` (or `simple` until Rust rewrite), `Restart=on-failure`, `RestartSec=5s` | `WantedBy=silvasonic.target`; `PartOf=silvasonic.target`; `After=NetworkManager.service dbus.service` | **R:** `/opt/silvasonic/current`, system D-Bus · **RW:** `/var/lib/silvasonic/network-helper` (`0700`), `/run/silvasonic` (creates and binds `network-helper.sock` `root:silvasonic`, `0660`, `SO_PEERCRED`) | `96M` / `128M` / `CPUWeight=20` / `CPUQuota=25%` / `IOWeight=50` / `OOM=900` / `Nice=10` | **No `RuntimeDirectory=silvasonic`** (owned by `tmpfiles.d`); `PrivateTmp=yes`, `ProtectHome=yes`, `ProtectKernelModules=yes`, `ProtectKernelTunables=yes`, `ProtectControlGroups=yes`, `RestrictRealtime=yes`, `NoNewPrivileges=yes`, `RestrictAddressFamilies=AF_UNIX AF_NETLINK` |
| **`caddy.service` (drop-in)** | `caddy:caddy` | `Type=notify`, system package unit | `WantedBy=multi-user.target`; `After=network-online.target silvasonic-api.service` | **R:** `/etc/caddy/Caddyfile`, `/opt/silvasonic/current/web` (plus `EnvironmentFile=-/etc/silvasonic/station.env` read by systemd PID 1 as root for Gateway bind settings without adding `caddy` to group `silvasonic`) · **RW:** `/var/lib/caddy`, `/var/log/caddy` | `48M` / `64M` / `CPUWeight=50` / `CPUQuota=50%` / `IOWeight=50` / `OOM=300` / `Nice=0` | **Only unit facing the network** (`:80`, later `:443`); proxies `/api/*` → `127.0.0.1:8000`; `AmbientCapabilities=CAP_NET_BIND_SERVICE`, `ProtectHome=yes`, `ProtectSystem=strict` |

**4 GB Pi 5 steady-state memory sum (two Recorders + all infrastructure + BirdNET V2.4 + Bats):**
`64 (Caddy) + 160 (Controller) + 192 (Processor) + 256 (API) + 128 (Fleet-Agent) + 128 (Network-Helper) + 2 × 256 (Recorders) + 512 (BirdNET) + 512 (Bats) = 2464 MiB ≤ 2560 MiB` ([ADR-0020 §2.1](0020-resource-limits-qos.md)). `silvasonic-database-migrate.service` (`256M`) is a one-shot running ahead of the database clients.

**Supporting host drop-ins shipped with each release:**
*   `tmpfiles.d/silvasonic.conf` — sole owner of `/run/silvasonic` (`d /run/silvasonic 0755 silvasonic silvasonic -`) and pre-creates the static singleton status subdirectories (`d /run/silvasonic/controller`, `/run/silvasonic/processor`, `/run/silvasonic/api`, `/run/silvasonic/birdnet`, `/run/silvasonic/bats`, `/run/silvasonic/fleet-agent` `0755 silvasonic silvasonic -`) so per-service `ReadWritePaths=/run/silvasonic/<svc>` never fails with `226/NAMESPACE` on fresh tmpfs; dynamic `silvasonic-recorder@.service` instances keep `ReadWritePaths=/run/silvasonic` so they can create `%i/` on hot-plug.
*   `udev/90-silvasonic-recorder.rules` — binds enrolled USB microphones to `silvasonic-recorder@<hardware-id>.service`.
*   `polkit-1/rules.d/50-silvasonic-controller.rules` — allows user `silvasonic` only `org.freedesktop.systemd1.manage-units` (start/stop/restart/reload) on units matching `^silvasonic-.*\.service$`.

---

## 3. Options Considered

*   **Rootless systemd user units (`systemctl --user`):** Rejected. User managers cannot set negative `OOMScoreAdjust` (silently clamped to the session floor), Debian 13 does not delegate the `io` cgroup controller to `user@1000.service` so `IOWeight` is unavailable, `udev` cannot natively activate user template units without brittle hooks, and `$XDG_RUNTIME_DIR` depends on `user-runtime-dir@` rather than existing before user login at `/run/silvasonic`.
*   **Keeping Podman containers (or Quadlets) for Python services while running only the Recorder natively:** Rejected. Maintaining two runtime worlds on the same edge device preserves OCI image builds, ~13+ GB of container storage overhead on the station, UID-mapping ownership mismatches between native `silvasonic` and rootless containers, and container networking/mount plumbing — without delivering stronger isolation than systemd unit sandboxing inside a dedicated appliance OS. Containers stay only where they fit: the off-station fleet server ([ADR-0047](0047-fleet-stage-1-status-reports.md)).
*   **Rewriting the Station API in Rust now:** Rejected. The Station API is I/O-bound (SQLite reads/writes and JSON serialization), not CPU-bound; it has the largest code surface (~9,000 LOC) with authentication and roles ([ADR-0034](0034-authentication-and-authorization.md)) actively under development; the SvelteKit frontend generates its client types from `docs/api/openapi.yaml`; and Python remains installed on every station for BirdNET and the Controller anyway. Rewriting the API now would delay the MVP for negligible runtime gain.
*   **Keeping Redis for status or live logs:** Rejected. Carries forward [ADR-0041](0041-service-status-and-logs-without-redis.md): status files already serve the API, and native system units write directly to `systemd-journald`, eliminating the broker and the Controller's log forwarder.
*   **Having the Controller start Recorder units instead of udev:** Rejected. Coupling Recorder startup to the Controller reintroduces the control-plane dependency that D-3 eliminates; if SQLite or the Controller fails after a power cut, udev + `ConditionPathExists=` still starts every enrolled microphone.

---

## 4. Consequences

*   **Positive:**
    *   **True Data Capture Integrity:** The Recorder receives real kernel `OOMScoreAdjust=-999`, `CPUWeight=1000`, `IOWeight=1000`, and `Nice=-10`, has no database or network listener, and starts from `udev` even if every control-plane service is stopped.
    *   **Eliminates Podman, `podman-compose`, and Redis on stations:** Removes container runtime overhead, ~13+ GB of image layers on disk, port-9500 collisions, and the Redis broker.
    *   **Single release artifact & rollback:** CI builds and checksums one release directory per tested commit, directly compatible with later RAUC A/B slots ([ADR-0044](0044-rollout-and-updates.md)).
    *   **Zero drift across Python and Rust:** Pydantic schemas in `packages/core` generate `contracts/<name>/schema.json`, verified in CI with shared valid/invalid fixtures.
    *   **Focused Rust investment:** Rust is applied where real-time determinism and CPU cost actually matter (Recorder, ultrasonic bat DSP, later Processor and root network helper).
*   **Negative:**
    *   **Two toolchains in CI:** CI must build and test both Python (pinned 3.14) and Rust (`aarch64` in Debian 13 + `x86_64`), plus cross-language contract checks.
    *   **Host dependency management:** Host binaries/libraries (`caddy`, `rclone`, `ffmpeg` while Python Processor encodes FLAC, `libasound2t64`, `libflac14`, `libsoxr0`) must be installed by provisioning or baked into the A/B OS image rather than hidden in Containerfiles.
    *   **Test harness transition:** Integration and system tests that currently rely on `compose.yml` and a Redis testcontainer must migrate to native process/unit harnesses in Stage 2.
    *   **One-time station migration:** Moving the measuring station workspace into `/var/lib/silvasonic/` and switching ownership to `silvasonic:silvasonic` requires a planned maintenance window (with the stopped container stack retained for one week as rollback).

### Relationship to Other ADRs

| ADR | Effect | Summary |
| --- | --- | --- |
| [ADR-0004](0004-use-podman.md) | **Superseded for stations** | Stations run native systemd system units without Podman; Podman stays for the off-station fleet server ([ADR-0047](0047-fleet-stage-1-status-reports.md)). |
| [ADR-0007](0007-rootless-os-compliance.md) | **Amended** | Unprivileged execution moves from rootless Podman to systemd system units as user `silvasonic` with systemd sandboxing. |
| [ADR-0013](0013-tier2-container-management.md) | **Superseded for stations** | Controller no longer manages Tier 2 containers via `podman-py`; udev starts Recorders, Controller manages config files and worker units via scoped polkit. |
| [ADR-0014](0014-dual-deployment-strategy.md) | **Superseded for stations** | Native systemd system units replace Podman Quadlets on stations; Quadlets remain for the fleet server. |
| [ADR-0019](0019-unified-service-infrastructure.md) | **Superseded for stations** | HTTP `:9500/healthy` and Redis heartbeats are replaced by `/run/silvasonic/<id>/status.json` + `sd_notify` watchdog. |
| [ADR-0020](0020-resource-limits-qos.md) | **Amended** | Budget and OOM hierarchy move from Podman flags to systemd directives (`MemoryHigh`, `MemoryMax`, `CPUWeight`, `IOWeight`, `OOMScoreAdjust`, `Nice`). |
| [ADR-0022](0022-live-log-streaming.md) | **Amended** | Live logs come from `systemd-journald` filtered to `silvasonic-*` units instead of `podman logs` via Redis. |
| [ADR-0024](0024-ffmpeg-audio-engine.md) | **Superseded for stations** | Target Recorder capture leaves the FFmpeg subprocess for the standalone Rust binary; Python+FFmpeg stays as fallback until the Stage 1 soak passes. |
| [ADR-0029](0029-system-worker-orchestration.md) | **Superseded for stations** | Analysis workers (`birdnet`, `bats`) run as systemd units toggled by the Controller rather than Podman containers. |
| [ADR-0041](0041-service-status-and-logs-without-redis.md) | **Carried forward** | Status files at `/run/silvasonic/<id>/status.json` are standardized as the `service-status` contract; stage 2 logs land on `systemd-journald` instead of `log.jsonl`. |
| [ADR-0045](0045-rust-signal-kernels.md) | **Amended** | Capture leaves FFmpeg for a standalone Rust Recorder binary; Rust also covers ultrasonic DSP now and Processor/network-helper post-MVP. |

---

## 5. Open Points

Items that cannot be settled from the repository alone and must be confirmed during Stage 1/2 implementation or on-device measurement:

1.  **Static vs. dynamic linking of `libFLAC` and `libsoxr` (and `libasound`) in the Rust Recorder.**
    *   *Options:* (a) Dynamically link against Debian 13 system packages (`libasound2t64`, `libflac14`, `libsoxr0`, all already present on Debian 13 / Raspberry Pi OS); (b) statically link `libFLAC` and `libsoxr` while dynamically linking `libasound2` and `glibc`; (c) pure-Rust FLAC encoder / resampler crates.
    *   *Recommendation:* Option (a) for the Debian 13 station release bundle (smallest binary, distro security updates, zero vendored C build complexity, verified via `ldd` in a Debian 13 CI build container). Revisit option (b) only if general-Linux distros ([ADR-0049 §2.4](0049-reference-hardware-media-and-platforms.md)) hit SONAME mismatches on `libflac14`/`libsoxr0`.
2.  **`systemd-journald` retention and write wear on an endurance SD card.**
    *   *Options:* (a) Persistent journald with tight caps (`Storage=persistent`, `SystemMaxUse=128M`, `SystemMaxFileSize=16M`, `MaxRetentionSec=14day`, `SyncIntervalSec=5m`, `Compress=yes`); (b) volatile journald (`Storage=volatile`, RAM only, zero SD writes, loses pre-crash logs across power cuts); (c) persistent on NVMe, tightly capped or volatile on SD.
    *   *Recommendation:* Option (a) — persistent with strict size/sync caps so crash forensics survive power loss while keeping SD write amplification bounded; measure daily bytes written in the Stage 1/2 Pi 5 soak before v1.0.0.
3.  **How the Station API locates `openapi.yaml` (and how the Controller locates `config/` defaults/profiles) outside a Git checkout.**
    *   *Options:* (a) Ship `openapi.yaml` and `config/` under `/opt/silvasonic/releases/<version>/share/` and pass `SILVASONIC_API_CONTRACT_PATH` and `SILVASONIC_CONFIG_DIR` explicitly in the systemd unit files; (b) package them as wheel data via `importlib.resources` (like SQL migrations in `silvasonic.core.database`).
    *   *Recommendation:* Option (a) immediately for Stage 2 release bundles (zero brittle `parents[N]` traversal), and optionally add `importlib.resources` fallback later so wheel installs work standalone too.
4.  **First-time enrollment handoff, USB serial sanitization, and live config-revision reloads between Controller and udev-started Recorders.**
    *   *Options:* (a) When a newly enrolled microphone receives its `workspace_name` and `/var/lib/silvasonic/config/recorder/<hardware-id>.json` (or when `revision` is bumped), the Controller calls `systemctl start` / `systemctl restart silvasonic-recorder@<hardware-id>.service` via the scoped polkit rule, while udev owns boot and hot-plug starts; (b) the Controller triggers `udevadm trigger` or the Recorder watches its config file with inotify. For USB devices whose raw sysfs serial contains spaces or punctuation, the Controller and udev rule must derive the same sanitized `instance_id` matching `INSTANCE_ID_PATTERN` while passing the verbatim sysfs serial in `device.usb_serial` (see [`recorder-config`](../arch/contracts/recorder_config.md)).
    *   *Recommendation:* Option (a) — explicit, auditable, matches D-5 (scoped polkit rule for `silvasonic-*`), and keeps the Recorder strictly immutable per run with no in-process config reload state machine.
5.  **Applying dynamic model-dependent `MemoryMax` to `silvasonic-birdnet.service`.**
    *   *Options:* (a) Controller writes `/var/lib/silvasonic/config/birdnet.env` (`SILVASONIC_BIRDNET_MODEL=...`) and updates `MemoryMax`/`MemoryHigh` on `silvasonic-birdnet.service` via systemd's `SetUnitProperties` over D-Bus (authorized in the same scoped polkit rule for `silvasonic-birdnet.service`) before starting/restarting the unit; (b) ship separate static unit templates per memory tier (`512M` / `768M` / `1088M`).
    *   *Recommendation:* Option (a) — keeps one `silvasonic-birdnet.service` unit name everywhere (monitoring, logs, status file) while enforcing [ADR-0020 §2.1](0020-resource-limits-qos.md)'s exact model memory ceilings.
6.  **`WatchdogSec` vs. internal ALSA recovery backoff in the Rust Recorder.**
    *   *Options:* (a) Remove multi-retry exponential backoff inside the Recorder and let systemd be the single supervisor (`WatchdogSec=90s`, fed strictly on segment promotion, `Restart=on-failure`, `RestartSec=3s`); (b) keep internal retry and raise `WatchdogSec` above total backoff duration.
    *   *Recommendation:* Option (a) — eliminates two competing supervisors, aligns with `recorder-config`'s bounds (`stream.segment_duration_s <= 60s`, `watchdog_stall_timeout_s <= 90s`, K-07 invariant `watchdog_stall_timeout_s >= segment_duration_s + 10s`), covers a 30 s or 60 s segment plus a 20 s write stall cleanly within 90 s, and guarantees systemd restarts a genuinely stalled Recorder (any future profile exceeding 60 s segments must raise `WatchdogSec` via a systemd drop-in).
7.  **Packaging and licensing alignment before Stage 1/2 release builds.**
    *   *Findings:* `dbus_fast` (required by `silvasonic-network-helper` at runtime) is absent from `pyproject.toml`/`uv.lock`; `silvasonic-bats` currently installs via `uv pip install -e` rather than `uv sync --frozen`; and the Rust Recorder crate prototype carried `license = "MIT"` instead of the repository licence (`CC BY-NC-SA 4.0`, `LICENCE`).
    *   *Recommendation:* Declare `dbus-fast` in `services/network-helper/pyproject.toml` and lock it in `uv.lock`, move `bats` to workspace `uv sync --frozen`, and align Rust crate licence metadata before cutting the Stage 1/2 release bundles.
8.  **Segment-journal retention and pruning policy (daily UTC layout is fixed in §2.7 and [`segment-journal`](../arch/contracts/segment_journal.md)).**
    *   *Options:* (a) The Processor Janitor removes a closed past-day `segments-YYYY-MM-DD.jsonl` file once every segment referenced by that UTC day has been indexed and aged out, plus a 7-day forensic buffer; (b) fixed 30-day journal retention independent of audio segment retention.
    *   *Recommendation:* Option (a) — bounds disk usage automatically with zero locking against the active day's file while preserving a short forensic trail for gap inspection after audio pruning.
9.  **Fleet-Agent secret delivery and future Station API viewer token ([ADR-0034](0034-authentication-and-authorization.md), [ADR-0047](0047-fleet-stage-1-status-reports.md)).**
    *   *Options:* (a) Pass the station fleet token (`sft_...`) and future local API viewer token (`sst_...`) via systemd `LoadCredential=` files (`0600`, `root:root`), keeping secrets out of `/etc/silvasonic/station.env`; (b) separate per-unit `EnvironmentFile` (`0600`, owned by `silvasonic`).
    *   *Recommendation:* Option (a) — `LoadCredential=` is native to systemd 257, works cleanly with `User=silvasonic`, and prevents other `silvasonic` units from reading the fleet token.
10. **Service adoption of `fleet-report` `protocol_version`.**
    *   *Note:* The `fleet-report` contract and `silvasonic.core.schemas.fleet.StationReport` now define optional `protocol_version` (default `1`, `ge=1`). Updating `services/fleet-agent` to emit `protocol_version: 1` explicitly, updating `services/fleet` to enforce the `N` / `N - 1` acceptance rule, and adding `protocol_version` to the `docs/api/fleet-openapi.yaml` example (which `services/fleet-agent/tests/unit/test_agent.py` asserts exact key equality against) belong to the Stage 4 fleet service package.
