# silvasonic-controller

> **Status:** Implemented (since v0.3.0; pure-native since Stage 2b P03) · **Tier:** 1 (Infrastructure) · **Instances:** Single · **Port:** none by default (optional `/healthy` on `9100` when `SILVASONIC_HEALTH_HTTP_ENABLED=true`)
>
> 📋 **User Stories:** [controller.md](../../docs/user_stories/controller.md)

**AS-IS:** The Controller is the central native orchestration service of the Silvasonic station (`silvasonic-controller.service`, [ADR-0042](../../docs/adr/0042-native-units-rust-first.md)). It detects USB microphones via `sysfs`, evaluates the device inventory against `microphone_profiles` in SQLite, writes and removes atomic native Recorder configuration files (`<data_root>/config/recorder/<instance_id>.json`, [ADR-0051](../../docs/adr/0051-rust-recorder-and-flac-first-storage.md)), reconciles presence-only worker activation markers (`<data_root>/config/modules/<worker>.enabled`) for `birdnet` and `bats`, and observes service health read-only from `<SILVASONIC_RUNTIME_PATH>/*/status.json` ([ADR-0041](../../docs/adr/0041-service-status-and-logs-without-redis.md)). It runs without Podman, Redis, systemd D-Bus calls, or TCP listening ports.

---

## 1. The Problem / The Gap

*   **Dynamic Hardware:** USB microphones can be plugged and unplugged at any time. Each physical microphone must be bound to a stable identity, workspace directory, and Microphone Profile.
*   **Self-Healing Without Interruption:** Native Recorder units (`silvasonic-recorder@<instance_id>.service`) are supervised by systemd (`Restart=always`, `WatchdogSec=60s`). The Controller keeps their configuration files in sync with hardware and enrollment state without ever stopping or restarting a Recorder.
*   **Declarative Orchestration:** Users toggle optional analysis workers (`birdnet`, `bats`) via the Station UI without SSH access. The Controller translates SQLite `modules` rows into atomic presence-only marker files.

## 2. User Benefit

*   **Plug-and-Play:** Automatically detects connected USB microphones within **≤ 1 second** (polling in the reconciliation loop) and writes the corresponding native Recorder configuration file (`<data_root>/config/recorder/<instance_id>.json`).
*   **Resilience:** A disconnected microphone is detected within 1 second and its config file is removed cleanly after a configurable grace period (debouncing) to survive USB flapping, returning the native Recorder unit to standby. Scan faults, unknown cards, refused/unreadable databases, and Controller restarts or crashes leave existing Recorder config files and running Recorders untouched (K-01).
*   **Control:** Enables/disables optional workers via the Station UI — all routed declaratively through SQLite desired state.

---

## 3. Core Responsibilities

### Inputs

*   **Hardware:** USB audio devices detected via `/proc/asound/cards` and `sysfs` (sharing `device_identity_vectors.json` with `silvasonic-recorder udev-identify` and refusing identities outside `INSTANCE_ID_PATTERN`).
*   **Desired State:** `microphones`, `microphone_profiles`, `modules`, and `settings` from SQLite (`SILVASONIC_DB_PATH` / `<SILVASONIC_DATA_ROOT>/database/silvasonic.db`).
*   **Service Status:** Read-only `<SILVASONIC_RUNTIME_PATH>/*/status.json` files (typed `recorder` blocks via `RecorderHealthMonitor` and station-wide freshness via `StatusFilesMonitor`).

### Processing

*   **Native Recorder Config Lever (`RecorderConfigStore`):** Ensures `<data_root>/recorder/<workspace_name>` exists, builds `contracts/recorder-config` JSON (`RecorderConfig`) from microphone + profile, writes `<data_root>/config/recorder/<instance_id>.json` atomically (`tmp -> fsync -> chmod 0644 -> os.replace -> dir fsync`), raises `revision` only when content changes (no-op on unchanged content), and removes the file when a microphone is disabled, unenrolled, or unplugged past the grace period. **Never starts, stops, creates, or removes a Recorder process or unit.**
*   **Worker Activation Markers (`WorkerMarkerStore`):** Reconciles SQLite `modules` rows for `("birdnet", "bats")` into presence-only `<worker_markers_dir>/<worker>.enabled` files.

### Outputs

*   **Recorder Configs:** Atomic JSON files in `<SILVASONIC_DATA_ROOT>/config/recorder/<instance_id>.json` watched by `silvasonic-recorder@<instance_id>.service`.
*   **Worker Activation Markers:** Atomic presence-only files in `<SILVASONIC_DATA_ROOT>/config/modules/<worker>.enabled` polled by native `birdnet` and `bats` services.
*   **Own Status & Watchdog:** Atomic `<SILVASONIC_RUNTIME_PATH>/controller/status.json` (including `meta.resources` and `meta.host_resources`) plus `sd_notify` lifecycle signals (`READY=1`, progress-driven `WATCHDOG=1`, `STOPPING=1`). Logs structured JSON directly to `systemd-journald`.

---

## 4. Operational Constraints & Rules

| Aspect           | Value / Rule                                                                        |
| ---------------- | ----------------------------------------------------------------------------------- |
| **Unit**         | `silvasonic-controller.service` (`Type=notify`, `WatchdogSec=60s`, `PrivateNetwork=yes`) |
| **DB Access**    | Yes (SQLite: `microphones`, `microphone_profiles`, `modules`, `settings`)           |
| **Concurrency**  | Single native reconciliation loop (`NativeReconciliationLoop`)                      |
| **State**        | Stateless (authority is SQLite + hardware `sysfs`; `.revisions` tracks monotonic config revisions) |
| **Privileges**   | Unprivileged `silvasonic` user in `audio` group; zero Podman, Redis, or D-Bus access |
| **Resources**    | `MemoryHigh=128M`, `MemoryMax=160M`, `CPUQuota=100%`                                |
| **QoS Priority** | `OOMScoreAdjust=300` — Tier 1, above the Recorder (`-999`, [ADR-0020](../../docs/adr/0020-resource-limits-qos.md)) |

## 5. Configuration & Environment

### Environment Variables (**AS-IS**)

Unknown `SILVASONIC_*` variables (such as retired container-era `SILVASONIC_CONTROLLER_MODE` or `SILVASONIC_REDIS_URL` carried by existing station units or env files) are ignored cleanly at startup.

| Environment Variable                           | Description                                                                                            | Default / Native Unit Example             |
| ---------------------------------------------- | ------------------------------------------------------------------------------------------------------ | ----------------------------------------- |
| `SILVASONIC_DATA_ROOT`                         | Unified data root for `database/`, `config/recorder/`, `config/modules/`, and `recorder/<workspace>/`  | `/var/lib/silvasonic`                     |
| `SILVASONIC_RUNTIME_PATH`                      | Runtime directory for status files (Controller + Recorders + workers)                                  | `/run/silvasonic`                         |
| `SILVASONIC_CONFIG_DIR`                        | Seed directory (`defaults.yml`, `profiles/`) checked before `/app/config` and repo walk-up             | `/opt/silvasonic/current/share/config`    |
| `SILVASONIC_STATION_ID_PATH`                   | Override path for the persistent station UUID file                                                     | `/etc/silvasonic/station-id`              |
| `SILVASONIC_STATION_SEED_PATH`                 | Override path for the provisioned station metadata seed (`station-seed.yml`, ADR-0057 §2.5)            | `/etc/silvasonic/station-seed.yml`        |
| `SILVASONIC_RECORDER_CONFIG_DIR`               | Override for `<SILVASONIC_DATA_ROOT>/config/recorder`                                                  | `<SILVASONIC_DATA_ROOT>/config/recorder`  |
| `SILVASONIC_WORKER_MARKERS_DIR`                | Override for `silvasonic.core.paths.worker_markers_dir()` (presence-only worker `.enabled` markers)    | `<SILVASONIC_DATA_ROOT>/config/modules`   |
| `SILVASONIC_HEARTBEAT_INTERVAL_S`              | Interval (seconds) for refreshing `<runtime>/controller/status.json`                                   | `10.0`                                    |
| `SILVASONIC_RECONCILE_INTERVAL_S`              | Interval (seconds) for hardware, Recorder config, and worker marker reconciliation                     | `1.0`                                     |
| `SILVASONIC_DEVICE_OFFLINE_GRACE_PERIOD_S`     | Delay (seconds) before removing Recorder config on USB drop                                            | `3.0`                                     |
| `SILVASONIC_CONTROLLER_LOG_STARTUP_S`          | Duration (seconds) of verbose startup logging                                                          | `300.0`                                   |
| `SILVASONIC_CONTROLLER_LOG_SUMMARY_INTERVAL_S` | Interval (seconds) for steady-state log summaries                                                      | `300.0`                                   |
| `SILVASONIC_CONTROLLER_MONITOR_POLL_INTERVAL_S`| Interval (seconds) for SQLite connectivity health checks                                               | `10.0`                                    |
| `SILVASONIC_HEALTH_HTTP_ENABLED`               | Toggle optional HTTP `/healthy` server; off by default (zero TCP listening ports)                      | `false`                                   |
| `SILVASONIC_CONTROLLER_PORT`                   | Optional HTTP `/healthy` port when `SILVASONIC_HEALTH_HTTP_ENABLED=true`                               | `9100`                                    |
| `SILVASONIC_RELEASE_VERSION`                   | Optional version stamped into `<SILVASONIC_RUNTIME_PATH>/controller/status.json`                       | `0.13.0+<git_sha>`                        |

### Application Settings (Dynamic)

> [!NOTE]
> Managed centrally via DB / Pydantic. See [Configuration Architecture](../../docs/adr/0023-configuration-management.md) for factory defaults and developer overrides.

---

## 6. Technology Stack

*   **Hardware Detection:** Direct `/proc/asound/cards` and `sysfs` reads via `pathlib` (zero external dependencies)
*   **Database:** `sqlalchemy` (2.0+ async), `aiosqlite` (SQLite, [ADR-0037](../../docs/adr/0037-sqlite-station-database.md))
*   **Config:** `pydantic` V2, `pydantic-settings`, `pyyaml` (`safe_load` only)
*   **Lifecycle & Telemetry:** `NativeControllerService`, `HealthMonitor`, `StatusFileWriter`, `HostResourceCollector`, `sd_notify` (zero Podman, zero Redis)

---

## 7. Out of Scope

*   **Does NOT** process audio data (Recorder + Processor's job).
*   **Does NOT** serve the User Interface (Station API + Caddy's job).
*   **Does NOT** perform heavy inference (BirdNET and Bats' job).
*   **Does NOT** start, stop, or restart systemd units or containers (unit supervision belongs strictly to systemd).
*   **Does NOT** expose an HTTP API by default — CRUD operations are handled by the Station API ([ADR-0032](../../docs/adr/0032-station-api-contract.md)).

---

## 8. Implementation Details (Domain Specific)

### Responsibility Split

| Concept                   | DB Table              | Role                                                                                                       |
| ------------------------- | --------------------- | ---------------------------------------------------------------------------------------------------------- |
| **Microphone Inventory**  | `microphones`         | Tracks *what* hardware is plugged in — hardware id, serial number, model, user label, `connection_state`, administrative state (`enrollment_state`). |
| **Configuration Catalog** | `microphone_profiles` | Defines *how* a Recorder should behave for a given class of device — sample rate, channels, match criteria. |
| **Optional Workers**      | `modules`             | Enables or disables `birdnet`, `bats`, and `cloud_sync`.                                                   |

The Controller reads these tables and reconciles native Recorder config files (`<data_root>/config/recorder/<instance_id>.json`) and worker activation markers (`<data_root>/config/modules/<worker>.enabled`).

---

### Startup & Seeding

> **Status:** ✅ Implemented · **User Stories:** [US-C06](../../docs/user_stories/controller.md#us-c06-mikrofon-profile-verwalten-), [US-C08](../../docs/user_stories/controller.md#us-c08-funktioniert-sofort-nach-installation-)

On every startup, the Controller runs idempotent seeders in sequence (Config → Profiles → Modules → Cloud Sync → Archive Budget):

1.  **Config Seeder (`ConfigSeeder`):** Populates `settings` from `config/defaults.yml` (and optional `defaults.override.yml`) (`station`, `recording`, `storage`, `sync`, `birdnet`, `bats`; e.g. `recording.auto_enrollment: true`). Existing rows are never overwritten. When inserting a missing `station` section, it also reads `/etc/silvasonic/station-seed.yml` (`SILVASONIC_STATION_SEED_PATH`, validated by `silvasonic.core.schemas.station_seed.StationSeed`, ADR-0057 §2.5) and takes `name`, `latitude`, `longitude` and `timezone` from it over `defaults.yml` and `defaults.override.yml`; `microphone_profile` is accepted as an expectation and not applied. Missing seed files are quiet (debug only); symlinks, files over 64 KiB, invalid YAML, unknown keys/versions, or schema-refused values log one warning naming fields (never values) and fall back to defaults without half-applying. It also takes `station.id` from `/etc/silvasonic/station-id` (`SILVASONIC_STATION_ID_PATH`, ADR-0056 §2.6) or generates a UUIDv7 when absent.
2.  **Profile Bootstrapper (`ProfileBootstrapper`):** Reads YAML seed files from `profiles/` and inserts missing built-in rows into `microphone_profiles` after validating against [`MicrophoneProfile`](../../packages/core/src/silvasonic/core/schemas/microphones.py). Existing slugs are skipped so user profiles are preserved.
3.  **Module Seeder (`ModuleSeeder`):** Inserts default rows into `modules` from `DEFAULT_WORKER_MODULES` (`birdnet` enabled, `bats` disabled) and `cloud_sync` (disabled until configured). Existing rows are never overwritten.
4.  **Cloud Sync Seeder (`CloudSyncSeeder`):** When all four `SILVASONIC_CLOUD_REMOTE_*` variables are set, encrypts credentials with the Fernet key (`LoadCredential=encryption-key`), writes the `sync` section, and enables `cloud_sync`.
5.  **Archive Budget Seeder (`ArchiveBudgetSeeder`):** When all three `SILVASONIC_ARCHIVE_BUDGET_*` variables are set (`_BYTES`, `_START`, `_END`), updates `sync.archive`; absent, it changes nothing.

`seeder._get_config_dir()` checks `SILVASONIC_CONFIG_DIR` first (never memoized across environment changes), then `/app/config`, then the repository walk-up (`config/` beside `pyproject.toml`).

> **No default user seeding ([ADR-0034](../../docs/adr/0034-authentication-and-authorization.md)) — AS-IS:** The Controller does **not** seed any rows into `users`; fresh stations receive a per-station setup code and create their first administrator through the Station API's `POST /setup`.

---

### Microphone State Evaluation

> **Status:** ✅ Implemented

The Controller writes a native Recorder configuration file (`<data_root>/config/recorder/<instance_id>.json`) for a Microphone **only** when all of the following conditions are met:

*   The hardware is verified as physically present (`connection_state = connected`).
*   The microphone is administratively enabled by a user (`enabled`).
*   The microphone has successfully completed enrollment (`enrollment_state = enrolled`).
*   A specific Microphone Profile is assigned (`profile_slug`).

Two further rules keep a Recorder out of another microphone's workspace directory:

*   **The workspace name is claimed, once.** A Recorder config is built only under the name the hardware scan stored in `workspace_name`: derived from the first profile's slug and a hardware suffix (`workspace_names.py`), numbered when another microphone holds it (K-02), up to `-99`; past that no name is stored, and `device_scanner.workspace_name_exhausted` says so once. A first profile assigned through the Station API waits for the next scan, about a second (`reconciler.workspace_name_unclaimed`, info at once, warning after `HELD_WARN_CYCLES` = 3 cycles). Once stored, the name is the microphone's identity: a changed or removed profile never moves or frees it, so the Indexer finds every segment under the name it was recorded under.
*   **One microphone per name.** Two configs for one workspace directory are never merged into one (`reconciler.workspace_name_claimed_twice`, warning at once).

A microphone held by either rule, or whose config fails to build (missing profile or invalid profile config), gets no new config file; its `hardware_id` is passed in `preserve_ids` so any existing config file on disk stays untouched and a running Recorder keeps recording (K-01), while the optional `recorders` health component reports `awaiting_workspace_name` or `config_invalid`.

### Enrollment State Machine

| Transition           | Payload Effect                                       | Controller Action                                            |
| -------------------- | ---------------------------------------------------- | ------------------------------------------------------------ |
| **Enroll**           | `enrollment_state → enrolled`, `profile_slug` set    | Next reconcile cycle writes `<instance_id>.json` so the native Recorder starts recording. |
| **Unenroll / Reset** | `enrollment_state → pending`, `profile_slug → null`  | Controller removes `<instance_id>.json` immediately; the native Recorder finalises the open segment and returns to standby. |
| **Ignore**           | `enrollment_state → ignored`                         | Controller suppresses logs for this Microphone and never writes a config file. |
| **Emergency Stop**   | `enabled → false`                                    | Immediate removal of `<instance_id>.json`, regardless of enrollment state. |

### Enrollment State Values

| Value      | Meaning                                                                              |
| ---------- | ------------------------------------------------------------------------------------ |
| `pending`  | New microphone detected, not yet assigned a profile. Default state.                  |
| `enrolled` | Assigned a Microphone Profile. Eligible for recording.                               |
| `ignored`  | Suppressed. Controller will never write a Recorder config file for this microphone.  |

---

### USB Detection

> **Status:** ✅ Implemented

A hardware scan runs inside every reconciliation cycle (default interval: `1.0 s`):

*   Enumerates all `USB-Audio` ALSA cards via `/proc/asound/cards` (built-in audio such as `bcm2835` is ignored) and walks `sysfs` to extract VID, PID, serial, and bus path.
*   **USB serial refusal (`device_scanner.py`):** Every derived identity is checked against `INSTANCE_ID_PATTERN` (`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`). Refused cards are logged once per state change (`device_scanner.serial_refused` / `device_scanner.refused_card_cleared`), count as present so an existing DB row is not marked disconnected, mark optional `device_scan` unhealthy, and do not hold sibling microphones.
*   **A read error is never an unplugged microphone.** When `/proc/asound/cards` cannot be read (`DeviceScanError`) or any USB-Audio card's `sysfs` metadata cannot be read whole (`unknown_cards`), no microphone is marked disconnected and `RecorderConfigStore.sync` runs with `remove_orphans=False, overwrite_existing=False` so every existing config file stays untouched on disk and running Recorders keep recording (K-01). State changes are power-of-2 damped (`reconciler.device_scan_failed` / `reconciler.device_scan_recovered`, `reconciler.cards_unknown` / `reconciler.cards_known_again`) and surfaced in optional health components `device_scan` and `recorders`.

---

### Device Identity & Stable Naming

> **Status:** ✅ Implemented · **User Story:** [US-C01](../../docs/user_stories/controller.md#us-c01-mikrofon-einstecken--sofort-erkannt-️)

| Scenario                             | Identification Method                     | Stability                                  |
| ------------------------------------ | ----------------------------------------- | ------------------------------------------ |
| USB device **with** serial number    | `{vendor_id}-{product_id}-{serial}`       | ✅ Globally unique, survives port changes   |
| USB device **without** serial number | `{vendor_id}-{product_id}-port{bus_path}` | ⚠️ Stable as long as same physical USB port |

The stable device ID is stored as `microphones.hardware_id` (matching `silvasonic-recorder udev-identify` via `device_identity_vectors.json`), and determines the Recorder unit `silvasonic-recorder@<instance_id>.service`, config file `<data_root>/config/recorder/<instance_id>.json`, and status file `<SILVASONIC_RUNTIME_PATH>/<instance_id>/status.json`. The workspace directory `<data_root>/recorder/<workspace_name>/` is claimed once via `workspace_names.py` (`{slug}-{suffix}`).

---

### Profile Matching & Auto-Enrollment

> **Status:** ✅ Implemented

When a new USB device is detected, `ProfileMatcher` matches it against all `microphone_profiles` using structured `MatchCriteria`:

| Score   | Condition                        | Result                                                 |
| ------- | -------------------------------- | ------------------------------------------------------ |
| **100** | USB Vendor ID + Product ID match | **Auto-Enrollment** (when `recording.auto_enrollment` is `true`) |
| **50**  | ALSA name substring match only   | **Suggestion** — user confirms in Station UI           |
| **0**   | No match                         | **Pending** — user selects profile manually            |

See [Microphone Profiles](../../docs/arch/microphone_profiles.md) for the full profile specification.

---

### Reconciliation Loop

> **Status:** ✅ Implemented (`native_reconciler.py`, `native_service.py`)

Each reconciliation cycle (`NativeReconciliationLoop._reconcile_once`) executes five steps:

1.  **Hardware USB Scan:** Scans `/proc/asound/cards` + `sysfs`, matches profiles, upserts detected microphones, and applies disconnect grace-period hysteresis (`DEVICE_OFFLINE_GRACE_PERIOD_S`).
2.  **SQLite Evaluation:** Evaluates eligible microphones (`MicrophoneStateEvaluator`) and enabled worker modules (`evaluate_worker_module_states`). A failed microphone query aborts the cycle with `CycleAbortedError` before touching any config file or worker marker (K-01). A failed `modules` query logs `reconciler.worker_evaluator_failed`, marks `worker_markers` unhealthy, preserves existing markers, still syncs Recorder configs, and aborts the cycle after observability.
3.  **Recorder Config Sync & Health (`recorder_config.py`, `recorder_health.py`):** Ensures `<data_root>/recorder/<workspace_name>` exists, atomically syncs `<data_root>/config/recorder/<instance_id>.json` (leaving unchanged files untouched without bumping `revision`, persisting monotonic revisions in `.revisions`, sweeping stale `.*.tmp` crash leftovers, isolating per-microphone I/O errors), and observes `<SILVASONIC_RUNTIME_PATH>/<instance_id>/status.json` read-only for the optional `recorders` health component.
4.  **Presence-Only Worker Activation Markers (`worker_markers.py`):** For `("birdnet", "bats")`, atomically writes `<worker_markers_dir>/<worker>.enabled` (`{"contract_version": 1, "updated_at": "<rfc3339>"}\n`, untouched when already present) when enabled, unlinks it when disabled, and preserves existing markers when a module row is missing (`worker_markers.module_row_missing` / `worker_markers.module_row_restored`).
5.  **Read-Only Status-File Observability (`StatusFilesMonitor`):** Reads `<SILVASONIC_RUNTIME_PATH>/*/status.json` via `silvasonic.core.runtime_status.read_status_files()` and reports freshness in the optional `status_files` health component.

**Slow/Stuck Cycle Watchdog & Honest `sd_notify`:**

*   `_watch_cycles()` checks the active cycle every `CYCLE_WATCH_INTERVAL_S` (`5 s`): logs `reconciler.cycle_slow` at `10 s` and `reconciler.cycle_stuck` (marking optional `reconciler` unhealthy) at `180 s`, and `reconciler.cycle_recovered` once it finishes.
*   `NativeControllerService` sends `READY=1` after seeding and initial scan, sends `WATCHDOG=1` strictly from `_record_loop_progress()` after every completed cycle (never from a side timer, with the inter-cycle sleep capped at half `WatchdogSec`), handles `SIGTERM`/`SIGINT` without raising, cancels in-flight setup or cycles promptly on shutdown, and sends `STOPPING=1`.

---

### Shutdown Semantics

> **Status:** ✅ Implemented

| Scenario                      | Behavior                                                                                     |
| ----------------------------- | -------------------------------------------------------------------------------------------- |
| **Deliberate stop** (SIGTERM) | Sends `STOPPING=1`, emits `controller.final_summary`, exits `0`. Existing Recorder config files, worker markers, and running native Recorders stay untouched. |
| **Controller crash** (SIGKILL)| Running native Recorders and workers keep running with their on-disk config/marker files intact. Systemd restarts `silvasonic-controller.service` (`Restart=on-failure`, `RestartSec=5s`). |
| **Controller restart**        | Re-runs idempotent seeders and adopts existing Recorder config files and worker markers without rewriting or bumping `revision` when desired state is unchanged. |

> **Priority:** Data Capture Integrity > Clean Shutdown. A Recorder must never be interrupted by a Controller restart, crash, or database outage.

---

### Resource Limits & QoS Enforcement

> **Status:** ✅ Implemented

Resource limits and QoS priorities are enforced directly by the native systemd units under `deploy/native/` ([ADR-0020](../../docs/adr/0020-resource-limits-qos.md), [ADR-0042](../../docs/adr/0042-native-units-rust-first.md)):

*   **Controller (`silvasonic-controller.service`):** `MemoryHigh=128M`, `MemoryMax=160M`, `CPUQuota=100%`, `OOMScoreAdjust=300`.
*   **Recorder (`silvasonic-recorder@.service`):** `MemoryMax=256M`, `CPUWeight=1000`, `IOWeight=1000`, `Nice=-10`, `OOMScoreAdjust=-999` (protected inside `silvasonic-capture.slice`, completely isolated from Controller and database units).

---

## 9. References

- [ADR-0016: Hybrid YAML/DB Profile Management](../../docs/adr/0016-hybrid-yaml-db-profiles.md)
- [ADR-0017: Service State Management](../../docs/adr/0017-service-state-management.md)
- [ADR-0020: Resource Limits & QoS](../../docs/adr/0020-resource-limits-qos.md)
- [ADR-0023: Configuration Management](../../docs/adr/0023-configuration-management.md)
- [ADR-0041: Service Status & Logs without Redis](../../docs/adr/0041-service-status-and-logs-without-redis.md)
- [ADR-0042: Native systemd Units & Rust-First](../../docs/adr/0042-native-units-rust-first.md)
- [ADR-0051: Native Rust Recorder & FLAC-First Storage](../../docs/adr/0051-rust-recorder-and-flac-first-storage.md)
- [Microphone Profiles](../../docs/arch/microphone_profiles.md) — Profile seed files
- [Glossary](../../docs/glossary.md) — canonical definitions
- [VISION.md](../../VISION.md) — services architecture
