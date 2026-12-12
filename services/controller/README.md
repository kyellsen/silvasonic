# silvasonic-controller

> **Status:** Implemented (since v0.3.0) · **Tier:** 1 (Infrastructure) · **Instances:** Single · **Port:** 9100
>
> 📋 **User Stories:** [controller.md](../../docs/user_stories/controller.md)

**AS-IS:** The Controller is the central orchestration service of the Silvasonic system. It detects USB microphones, evaluates the device inventory against the configuration catalog, writes and removes atomic native Recorder configuration files (`<data_root>/config/recorder/<instance_id>.json`, [ADR-0042](../../docs/adr/0042-native-units-rust-first.md), [ADR-0051](../../docs/adr/0051-rust-recorder-and-flac-first-storage.md)), reads native Recorder health strictly from `<SILVASONIC_RUNTIME_PATH>/<instance_id>/status.json` (never Redis, never Podman), and manages remaining Tier 2 analysis worker container lifecycles (`birdnet`, `bats`) via the Podman REST API (`podman-py`). It follows the **State Reconciliation Pattern** — a pure Listener + Actor with no HTTP API beyond `/healthy`.

---

## 1. The Problem / The Gap

*   **Dynamic Hardware:** A static `compose.yml` cannot handle USB microphones being plugged/unplugged. Each physical microphone must be bound to a dedicated Recorder instance with the appropriate Microphone Profile.
*   **Self-Healing:** If a native Recorder unit crashes, systemd restarts it automatically (`Restart=always`); the Controller monitors its status file and keeps the configuration file in sync with hardware and enrollment state.
*   **Orchestration:** Users need to toggle services (e.g., "Enable BirdNET", "Disable Weather") via the Web-Interface without SSH access. The Controller bridges this gap via the State Reconciliation Pattern.

## 2. User Benefit

*   **Plug-and-Play:** Automatically detects connected microphones within **≤ 1 second** (via polling in the reconciliation loop) and writes the corresponding native Recorder configuration file (`<data_root>/config/recorder/<instance_id>.json`, Profile Injection).
*   **Resilience:** Automatically repairs broken Tier 2 worker containers via the reconciliation loop. A disconnected microphone is detected within 1 second and its config file is removed cleanly after a short grace period (debouncing) to survive USB flapping, returning the native Recorder unit to standby.
*   **Control:** Allows enabling/disabling features via the Web-Interface to save power, CPU, or storage — all routed through DB desired state, never direct commands.

---

## 3. Core Responsibilities
### Inputs
*   **Hardware:** USB Audio devices (detected via `sysfs`, sharing `device_identity_vectors.json` with `silvasonic-recorder udev-identify`).
*   **Desired State:** `microphones`, `microphone_profiles` and `modules` from DB (via polling + Redis nudge).
*   **Recorder Health:** Typed `recorder` block in `<SILVASONIC_RUNTIME_PATH>/<instance_id>/status.json` (never Redis).
### Processing
*   **Native Recorder Config Lever (`RecorderConfigStore`):** Builds `contracts/recorder-config` JSON (`RecorderConfig`) from microphone + profile, writes `<data_root>/config/recorder/<instance_id>.json` atomically (`tmp -> fsync -> replace -> dir fsync`), raises `revision` only when content changes (no-op on unchanged content), and removes the file when a microphone is disabled, unenrolled, or unplugged past the grace period. **Never starts, stops, creates, or removes a Recorder process, unit, or container.**
*   **Worker Reconciliation:** Compares actual running Tier 2 analysis worker containers (`birdnet`, `bats`) against DB desired state and auto-repairs/restarts as needed.
### Outputs
*   **Recorder Configs:** Atomic JSON files in `<data_root>/config/recorder/<instance_id>.json` watched by `silvasonic-recorder@<instance_id>.service`.
*   **Worker Containers:** Spawns and stops Tier 2 analysis worker containers (`birdnet`, `bats`) via Podman API.
*   **Logs:** Forwards containerized Tier 2 analysis worker logs to Redis (`silvasonic:logs`). Native Recorder logs go directly to `systemd-journald`.

### Native Mode (**TO-BE**, Stage 2 — `SILVASONIC_CONTROLLER_MODE=native`)

> **Status:** Planned for Stage 2 cutover (code present behind `SILVASONIC_CONTROLLER_MODE=native`; `container` remains the default until `s2-16`, [ADR-0042](../../docs/adr/0042-native-units-rust-first.md)).

When run as a native systemd unit (`silvasonic-controller.service`), the Controller uses `NativeControllerService` and `NativeReconciliationLoop` (sharing the device-scan, profile-match, upsert, and Recorder-config core with container mode) and drops all Podman and Redis dependencies:

*   **Inputs:** USB audio hardware via `sysfs` (refusing identities outside `INSTANCE_ID_PATTERN` at scan time), SQLite desired state (`microphones`, `microphone_profiles`, `modules`, `settings`), and read-only status files under `<SILVASONIC_RUNTIME_PATH>/*/status.json`.
*   **Processing:** Ensures `<data_root>/recorder/<workspace_name>` exists before writing `<data_root>/config/recorder/<instance_id>.json`; reconciles presence-only worker activation markers via `worker_markers.py` instead of Podman containers; observes all service status files read-only (`recorders` and `status_files` optional health components).
*   **Outputs:** Atomic `recorder-config` JSON files, atomic presence-only worker markers (`<worker_markers_dir>/<worker>.enabled`), its own atomic `<SILVASONIC_RUNTIME_PATH>/controller/status.json` (with `meta.host_resources`), and `sd_notify` lifecycle signals (`READY=1`, progress-driven `WATCHDOG=1`, `STOPPING=1`). Opens zero TCP listening ports by default and executes zero Podman or Redis imports.
## 4. Operational Constraints & Rules

| Aspect           | Value / Rule                                                   |
| ---------------- | -------------------------------------------------------------- |
| **Immutable**    | Yes (State authority is DB + Podman)                           |
| **DB Access**    | Yes (Reads microphones/profiles/modules/settings)              |
| **Concurrency**  | Single Control Loop (Event Loop + Polling)                     |
| **State**        | Stateless                                                      |
| **Privileges**   | Privileged (Rootless Podman Socket Group)                      |
| **Resources**    | Low (API commands and sysfs reads)                             |
| **QoS Priority** | `oom_score_adj=300` — Tier 1, above the Recorder (ADR-0020 §2.3) |

## 5. Configuration & Environment

### Infrastructure (.env / Container Variables)
*(Only list variables/mounts required before the container starts. Never list dynamic DB tuning parameters here).*

| Environment Variable                         | Description                                            | Default / Example                  |
| ------------------------------------------ | ------------------------------------------------------ | ---------------------------------- |
| `SILVASONIC_CONTROLLER_PORT`               | Health endpoint port                                   | `9100`                             |
| `SILVASONIC_REDIS_URL`                     | Redis connection URL                                   | `redis://localhost:6379/0`         |
| `SILVASONIC_HEARTBEAT_INTERVAL_S`          | Interval for Redis heartbeat                           | `10.0`                             |
| `SILVASONIC_RECONCILE_INTERVAL_S`          | Interval for container state evaluation                | `1.0`                              |
| `SILVASONIC_DEVICE_OFFLINE_GRACE_PERIOD_S` | Delay before removing Recorder config on USB drop      | `3.0`                              |
| `SILVASONIC_CONTROLLER_LOG_STARTUP_S`      | Duration of verbose startup logging                    | `300.0`                            |
| `SILVASONIC_CONTROLLER_LOG_SUMMARY_INTERVAL_S` | Interval for steady-state log summaries         | `300.0`                            |
| `SILVASONIC_CONTROLLER_MONITOR_POLL_INTERVAL_S`| Interval for DB/Podman health checks             | `10.0`                             |
| `SILVASONIC_RECORDER_CONFIG_DIR`           | Directory for atomic native Recorder JSON config files | `/data/config/recorder`            |
| `SILVASONIC_RUNTIME_PATH`                  | Runtime directory for status files (Controller + Recorders + workers) | `/run/silvasonic`     |
| `SILVASONIC_LOG_FORWARDER_POLL_INTERVAL_S` | Interval for Podman-to-Redis worker log streaming      | `1.0`                              |

### Native Mode Environment (**TO-BE**, Stage 2)

| Environment Variable              | Description                                                                                             | Default / Native Unit Example             |
| --------------------------------- | ------------------------------------------------------------------------------------------------------- | ----------------------------------------- |
| `SILVASONIC_CONTROLLER_MODE`      | Operating mode (`container` default under E-5; `native` runs without Podman or Redis)                   | `container` / `native`                    |
| `SILVASONIC_DATA_ROOT`            | Unified data root for `database/`, `config/recorder/`, `config/modules/`, and `recorder/<workspace>/`   | `/var/lib/silvasonic`                     |
| `SILVASONIC_CONFIG_DIR`           | Seed directory (`defaults.yml`, `profiles/`) checked before `/app/config` and repo walk-up (Ruling E-2) | `/usr/share/silvasonic/config`            |
| `SILVASONIC_WORKER_MARKERS_DIR`   | Override for `silvasonic.core.paths.worker_markers_dir()` (presence-only worker `.enabled` markers)     | `<SILVASONIC_DATA_ROOT>/config/modules`   |
| `SILVASONIC_HEALTH_HTTP_ENABLED`  | Toggle legacy HTTP `/healthy` server; off by default in native mode (zero TCP listening ports)          | `false`                                   |
| `SILVASONIC_REDIS_URL`            | Ignored in `native` mode (accepted empty `""`; zero Redis modules imported)                             | `""`                                      |
| `SILVASONIC_RELEASE_VERSION`      | Optional version stamped into `<SILVASONIC_RUNTIME_PATH>/controller/status.json`                        | `0.13.0+<git_sha>`                        |

### Required Container Mounts & Access

| Mount / Access               | Purpose                                   | Target Path / Group                                               |
| ---------------------------- | ----------------------------------------- | ----------------------------------------------------------------- |
| Podman socket                | Orchestrate Tier 2 analysis worker containers | `/var/run/container.sock` (with `podman` group)               |
| Station database             | Read/write SQLite station database (ADR-0037) | `${SILVASONIC_WORKSPACE_PATH}/database:/data/database:z` (pinned via `SILVASONIC_DB_PATH=/data/database/silvasonic.db`) |
| Controller workspace         | Read system config                        | `${SILVASONIC_WORKSPACE_PATH}/controller:/app/workspace:z`        |
| Recorder config directory    | Write/remove atomic `recorder-config` JSON files | `${SILVASONIC_WORKSPACE_PATH}/config/recorder:/data/config/recorder:z` (pinned via `SILVASONIC_RECORDER_CONFIG_DIR=/data/config/recorder`) |
| Runtime directory            | Own status file, native Recorder health reads, worker subdirs (ADR-0041, ADR-0042) | `${SILVASONIC_RUNTIME_PATH}:/run/silvasonic:z`, with `SILVASONIC_RUNTIME_PATH=/run/silvasonic` and `SILVASONIC_RUNTIME_HOST_PATH` the host path |

### Application Settings (Dynamic)

> [!NOTE]
> Managed centrally via DB / Pydantic. See [Configuration Architecture](../../docs/adr/0023-configuration-management.md) for factory defaults and developer overrides.

---

## 6. Technology Stack

*   **Container Management:** `podman-py` (Podman REST API client)
*   **Hardware Detection:** Direct `sysfs` reads via `pathlib` (USB metadata extraction — zero external dependencies)
*   **Database:** `sqlalchemy` (2.0+ async), `aiosqlite`
*   **Redis:** `redis-py` (async, for heartbeats + nudge subscription)
*   **Config:** `pydantic` (Service configuration schemas, Microphone Profiles)
*   **Core:** Standardized Service Lifecycle Framework (provides unified Health checks and Redis Publishing via `silvasonic-core`)
*   **Base Image:** `python:3.14-slim-trixie` (Dockerfile)

---

## 7. Out of Scope

*   **Does NOT** process audio data (Recorder + Processor's job).
*   **Does NOT** serve the User Interface (Web-Interface's job).
*   **Does NOT** store business data persistently (Database's job).
*   **Does NOT** perform heavy inference (the job of BirdNET and Bats).
*   **Does NOT** expose an HTTP API beyond `/healthy` — CRUD operations are handled by the Web-Interface (FastAPI + Swagger, see [ADR-0003](../../docs/adr/0003-frontend-architecture.md)). Control actions are routed declaratively via DB + Redis nudge (see §Reconcile-Nudge Subscriber above).

---

## 8. Implementation Details (Domain Specific)
### Responsibility Split

| Concept                   | DB Table              | Role                                                                                                       |
| ------------------------- | --------------------- | ---------------------------------------------------------------------------------------------------------- |
| **Microphone Inventory**  | `microphones`         | Tracks *what* hardware is plugged in — hardware id, serial number, model, user label, `connection_state`, administrative state (`enrollment_state`). |
| **Configuration Catalog** | `microphone_profiles` | Defines *how* a Recorder should behave for a given class of device — sample rate, channels, match criteria. |

The Controller reads both tables and decides which microphones should have a native Recorder configuration file (`<data_root>/config/recorder/<instance_id>.json`).

---

### Startup & Seeding

> **Status:** ✅ Implemented · **User Stories:** [US-C06](../../docs/user_stories/controller.md#us-c06-mikrofon-profile-verwalten-), [US-C08](../../docs/user_stories/controller.md#us-c08-funktioniert-sofort-nach-installation-)

On every startup, the Controller runs idempotent seeders in sequence (Config → Profiles → Modules → Cloud Sync → Archive Budget):

### 1. Config Seeder

Populates the `settings` table with one row per section from `config/defaults.yml` (`station`, `recording`, `storage`, `sync`, `birdnet`, `bats`; e.g. `recording.auto_enrollment: true`). Each section is only inserted if it does **not** already exist — user-modified values are never overwritten. When the `station` section is first created, it receives a UUIDv7 `id` from the database (`SELECT uuidv7()`); an existing id is never overwritten. Every write increments the section's `revision` (database trigger).

### 2. Profile Bootstrapper

Reads YAML seed files from the bundled `profiles/` directory and writes them to the `microphone_profiles` table:

*   For each seed file, check if a profile with the same `slug` already exists in the DB.
*   **Exists → skip.** This protects user-created or user-modified profiles.
*   **Does not exist → insert** the system profile.

All profiles (seed and user-created) are validated against the [`MicrophoneProfile` Pydantic schema](../../packages/core/src/silvasonic/core/schemas/microphones.py) before being persisted. Invalid profiles are rejected with an error in the log. Seeded profiles are marked `built_in`.

### 3. Module Seeder

Inserts one row per optional feature into the `modules` table: each Tier 2 singleton worker of `SYSTEM_WORKERS` (switched on or off as its entry's `enabled_by_default` says: `birdnet` on, `bats` off) and `cloud_sync` (switched off until a remote target is configured). Existing rows are never overwritten. The Cloud Sync Seeder switches `cloud_sync` on when all `SILVASONIC_CLOUD_REMOTE_*` variables are set and writes the target into the `sync` section.

### 4. Archive Budget Seeder

Writes the archive budget of [ADR-0040 §2.4](../../docs/adr/0040-storage-classes.md) when all three `SILVASONIC_ARCHIVE_BUDGET_*` variables are set: `_BYTES` (an integer), `_START` and `_END` (dates, both inclusive). They replace `budget_bytes`, `budget_start` and `budget_end` in the `archive` object of the `sync` section and leave every other setting alone. Like the cloud target, the variables win at every start while they are present; absent, the seeder does nothing. Partial or invalid values are logged and change nothing.

> **No default user seeding ([ADR-0034](../../docs/adr/0034-authentication-and-authorization.md)) — AS-IS / TO-BE:** **AS-IS:** The Controller does **not** seed any rows into `users`; the Station API serves `POST /setup`, `/auth/*`, `/users` and `GET /audit-log`, while existing domain routes do not enforce sign-in yet and `GET /info` is unchanged. **TO-BE (Stage 2):** Fresh stations receive a per-station setup code via the native Stage 2 stack and create their first administrator through `POST /setup`.

### After a Database Reset

If the database is wiped, the next Controller startup restores all defaults automatically — the system is immediately operational again (see [ADR-0023](../../docs/adr/0023-configuration-management.md)).

---

### Microphone State Evaluation

> **Status:** ✅ Implemented

The Controller writes a native Recorder configuration file (`<data_root>/config/recorder/<instance_id>.json`) for a Microphone **only** when all of the following conditions are met:

*   The hardware is verified as physically present (`connection_state = connected`).
*   The microphone is administratively enabled by a user (`enabled`).
*   The microphone has successfully completed the enrollment process (`enrollment_state = enrolled`).
*   A specific Microphone Profile is firmly assigned to the microphone (`profile_slug`).

If any condition is not met, the Controller will not write (or will remove) the configuration file for that Microphone, returning the native Recorder unit to standby.

Two further rules keep a Recorder out of another microphone's workspace directory:

*   **The workspace name is claimed, once.** A Recorder config is built only under the name the hardware scan stored in `workspace_name`: derived from the first profile's slug and a hardware suffix, numbered when another microphone holds it (K-02), up to `-99`; past that no name is stored, and `device_scanner.workspace_name_exhausted` says so once. A first profile assigned through the Station API waits for the next scan, about a second (`reconciler.workspace_name_unclaimed`, info at once, a warning after three cycles). Once stored, the name is the microphone's identity: a changed or removed profile never moves or frees it, and the config is built under it with the new profile's settings, so the slug in the name may be an earlier profile's. The Indexer finds every segment under the name it was recorded under, and no other microphone can inherit them.
*   **One microphone per name.** Two configs for one workspace directory are never merged into one. With the rule above and the UNIQUE column this cannot happen; if it does, both microphones are held (`reconciler.workspace_name_claimed_twice`, a warning at once).

A microphone held by either rule, or whose config fails to build (for example an invalid `instance_id` or a profile with `raw_enabled: false`), gets no new config file; its `hardware_id` is passed in `preserve_ids` so any existing config file on disk stays untouched and a running Recorder keeps recording (K-01), while the optional `recorders` health component reports the failure. Each time a microphone enters a hold it is logged again. `reconciler.microphone_released` marks its end when the microphone gets its config; `reconciler.microphone_hold_ended` when it leaves the hold otherwise: disabled, unplugged, unenrolled, or held for another reason.

The scan matches a profile only onto a microphone still `pending`. An `ignored` set through the Station API stays ignored when a new profile would match. A microphone set back to `pending` is matched again at the next scan. Unplugging and replugging keeps the row, and with it `ignored`; a microphone without a USB serial moved to another port has a new `hardware_id`, so it gets a new row and may be enrolled.

### Enrollment State Machine

| Transition           | Payload Effect                                       | Controller Action                                            |
| -------------------- | ---------------------------------------------------- | ------------------------------------------------------------ |
| **Enroll**           | `enrollment_state → enrolled`, `profile_slug` set    | Next reconcile loop writes `<instance_id>.json` so the native Recorder starts recording. |
| **Unenroll / Reset** | `enrollment_state → pending`, `profile_slug → null`  | Controller removes `<instance_id>.json` immediately; the native Recorder finalises the open segment and returns to standby. |
| **Ignore**           | `enrollment_state → ignored`                         | Controller suppresses logs for this Microphone and never writes a config file. |
| **Emergency Stop**   | `enabled → false`                                    | Immediate removal of `<instance_id>.json`, regardless of enrollment state. |

### Enrollment State Values

| Value      | Meaning                                                             |
| ---------- | ------------------------------------------------------------------- |
| `pending`  | New microphone detected, not yet assigned a profile. Default state.     |
| `enrolled` | Assigned a Microphone Profile. Eligible for recording.                  |
| `ignored`  | Suppressed. Controller will never write a Recorder config file for this microphone. |

---

### USB Detection

> **Status:** ✅ Implemented

The Controller detects **all** USB audio devices on the host — not only those with a known Microphone Profile.

### Polling-Based Detection (≤ 1 s)

A background hardware scanning routine runs inside the reconciliation loop (interval: 1 second):

*   Enumerates all ALSA cards via `/proc/asound/cards`.
*   Correlates each card with its USB parent via `sysfs` to extract stable identifiers (VID, PID, Serial).
*   Detects new devices → `microphones` row (new rows: `name` = model, `first_seen_at` = now) + profile matching + atomic `<instance_id>.json` write.
*   Detects removed devices → debounces transient drops (grace period) → sets `connection_state=disconnected` + removes `<instance_id>.json`.
*   **A read error is never an unplugged microphone.** A card list that cannot be read (`/proc/asound/cards` missing, permission, I/O error) writes nothing to the database for that cycle and calls `RecorderConfigStore.sync(..., remove_orphans=False, overwrite_existing=False)`, so every existing config file stays untouched on disk and running native Recorders keep recording; analysis workers are reconciled as always. A USB-Audio card whose sysfs data cannot be read whole (vendor or product id or `serial` unreadable, the device or the card's own directory gone while being read, so that the walk may have climbed to the hub above, no USB parent below the root hub) is unknown for that cycle and skipped, instead of getting a port-bound id that would make it a new microphone and the old one look unplugged; while any card is unknown, no microphone is marked disconnected, `RecorderConfigStore.sync` also pauses orphan removal and existing-file overwrites (`remove_orphans=False, overwrite_existing=False`), and the rest of the cycle runs. A missing `serial` file is no error: many devices have none. Each state is logged when it changes, not every cycle, and a state that flips logs at its 1st, 2nd, 4th, 8th … change until it has been quiet for 10 minutes (`reconciler.device_scan_failed` / `reconciler.device_scan_recovered`, `reconciler.cards_unknown` with the reason per card / `reconciler.cards_known_again`, each with `changes`); a card list unreadable at startup is also logged once as `controller.initial_scan_failed`. The state is shown in the optional health component `device_scan` (`required=False`, so `/healthy` stays as it is).
*   **Health checks (Recorders vs. analysis workers):** Native Recorders are observed strictly from `<SILVASONIC_RUNTIME_PATH>/<instance_id>/status.json` (`RecorderHealthMonitor`, step 2.5) — missing, stale, malformed, stopped, standby, or `config_rejected` states are logged on transition and reported in the optional `recorders` health component, and the Controller never restarts a Recorder (supervision belongs to systemd). For containerized Tier 2 **analysis workers** (`birdnet`, `bats`), the Controller checks each container's Redis heartbeat (`_filter_healthy`, step 3.5): a stale heartbeat removes the worker after `sync_state` (`_worker_removals`, recreated on the next cycle), and a missing, unreadable, or lapsed-watchdog (`reconciler.heartbeat_not_live`) heartbeat does the same after `stale_timeout_s` (45 s). A worker whose heartbeat reports an error while it still reports `live` is kept so it does not loop hashing model files beside the Recorder (`reconciler.WORKER_SERVICES`, logged once as `reconciler.worker_error_kept`). Any legacy container labelled `io.silvasonic.service=recorder` is filtered out before `sync_state` and never touched by Podman.

**Timing:** USB plug → kernel detects (~50 ms) → next poll cycle (≤ 1 s) → DB write + reconcile → **microphone connected ≤ 1 second**. Disconnects are delayed by a configurable grace period (e.g. 3s) to prevent USB flapping.

> **Design Decision:** Polling was chosen over event-driven udev monitoring (Netlink) because Netlink sockets do not function in rootless Podman containers (User-Namespace limitation). USB metadata is read directly from `sysfs` attribute files (`pathlib`) — no external libraries required.

### USB ↔ ALSA Correlation

For each ALSA card, the Controller walks the `sysfs` tree via `pathlib` to extract stable USB identifiers:

```python
# Pseudocode: correlate ALSA card with USB device via sysfs
card_path = Path(f"/sys/class/sound/card{idx}").resolve()

# Walk up to find USB parent (subsystem=usb, DEVTYPE=usb_device)
current = card_path
while current != current.parent:
    if (current / "subsystem").is_symlink():
        if Path(os.readlink(current / "subsystem")).name == "usb":
            vendor_id = (current / "idVendor").read_text().strip()  # e.g., "2578"
            product_id = (current / "idProduct").read_text().strip()  # e.g., "0001"
            serial = (current / "serial").read_text().strip()  # may be empty
            break
    current = current.parent
```

Only cards with the `USB-Audio` driver are scanned: built-in audio such as the Raspberry Pi's `bcm2835` is never registered. A USB-Audio card without a USB parent in `sysfs` is unknown for that cycle (see above).

---

### Device Identity & Stable Naming

> **Status:** ✅ Implemented · **User Story:** [US-C01](../../docs/user_stories/controller.md#us-c01-mikrofon-einstecken--sofort-erkannt-️)

Re-plugging a microphone must re-activate the same Recorder with the same workspace, storage, and identity — no duplicate Recorders. Each physical microphone is identified by a **stable device ID** that survives unplugging and re-plugging:

| Scenario                             | Identification Method                     | Stability                                  |
| ------------------------------------ | ----------------------------------------- | ------------------------------------------ |
| USB device **with** serial number    | `{vendor_id}-{product_id}-{serial}`       | ✅ Globally unique, survives port changes   |
| USB device **without** serial number | `{vendor_id}-{product_id}-port{bus_path}` | ⚠️ Stable as long as same physical USB port |

The stable device ID is stored as `microphones.hardware_id` (unique; the primary key `microphones.id` is a UUIDv7 that other tables reference). It is the native Recorder's **`instance_id`** (matching `silvasonic-recorder udev-identify`), the config file stem `<data_root>/config/recorder/<instance_id>.json`, and the status directory `<SILVASONIC_RUNTIME_PATH>/<instance_id>/status.json`.

The Recorder's unit and storage directory are bound to the microphone's identity and **workspace name** (`microphones.workspace_name`):

*   **Native Recorder unit:** `silvasonic-recorder@<instance_id>.service` (configured via `<data_root>/config/recorder/<instance_id>.json`)
*   **Workspace directory:** `<data_root>/recorder/<workspace_name>/`

The scan claims the workspace name once, as `{slug}-{suffix}`. The **slug** is that of the profile the microphone had when the name was claimed; the **suffix** is derived from the device's hardware identity (last 4 chars of USB serial, USB bus path, or ALSA card index). A later profile change never renames it, so the slug in the name may be an earlier profile's (see [Microphone State Evaluation](#microphone-state-evaluation)).

This ensures that **re-plugging a microphone re-activates the same Recorder** with the same workspace, storage, and identity — no duplicate Recorders are created.

> **Note:** Not all USB devices provide a serial number. Budget USB microphones often omit it. In this case, the port-based fallback is used. Moving the microphone to a different USB port will create a new microphone entry (with a warning in the Web-Interface).

---

### Profile Matching & Auto-Enrollment

> **Status:** ✅ Implemented

When a new USB device is detected, the Controller matches it against all `microphone_profiles` using structured `MatchCriteria`:

### Match Criteria (part of the profile's `config` JSONB)

```yaml
# Example: ultramic_384_evo.yml
audio:
  match:
    usb_vendor_id: "2578"           # Primary — registered, never changes
    usb_product_id: "0001"          # Primary — together with vendor = unique device type
    alsa_name_contains: "ultramic"  # Secondary — case-insensitive substring fallback
```

### Matching Algorithm

| Score   | Condition                        | Result                                                 |
| ------- | -------------------------------- | ------------------------------------------------------ |
| **100** | USB Vendor ID + Product ID match | **Auto-Enrollment** (device is enrolled automatically) |
| **50**  | ALSA name substring match only   | **Suggestion** — user confirms in Web-Interface        |
| **0**   | No match                         | **Pending** — user selects profile manually            |

### Auto-Enrollment Setting

Auto-Enrollment is controlled by the `auto_enrollment` flag in the `recording` section of the `settings` table. Default: `true`. Can be changed at runtime via the Web-Interface — the Controller reads this setting on every reconciliation cycle (no restart required).

When `auto_enrollment` is `false`, all new microphones remain `pending` regardless of match score — the user must always confirm enrollment manually.

See [Microphone Profiles](../../docs/arch/microphone_profiles.md) for the full profile specification.

### Reconciliation Loop

> **Status:** ✅ Implemented

The Controller runs a periodic reconciliation loop (interval: see `DEFAULT_RECONCILE_INTERVAL_S` in `reconciler.py`) that:

1.  Compares desired native Recorder configurations (`microphones` + `microphone_profiles`) against `<SILVASONIC_RECORDER_CONFIG_DIR>/`, atomically writing/updating/removing `<instance_id>.json` files and observing health from `<SILVASONIC_RUNTIME_PATH>/<instance_id>/status.json` (step 2.5).
2.  Compares desired Tier 2 analysis worker containers (`modules`) against running containers queried via Podman labels (steps 3–6).

Recorders are mapped 1:1 to plugged devices via native systemd units (`silvasonic-recorder@<instance_id>.service`). Upload is handled internally by the Processor's Cloud-Sync-Worker (v0.6.0) and is not managed by the Controller: the `cloud_sync` row of the `modules` table is read by the Processor, while the Controller orchestrates only the Tier 2 singleton workers of `SYSTEM_WORKERS` whose module is switched on.

Every Tier 2 **worker** container is tagged with labels for lifecycle management:

```
io.silvasonic.tier: "2"
io.silvasonic.owner: "controller"
io.silvasonic.service: "birdnet"   # or "bats"
io.silvasonic.device_id: "birdnet"
io.silvasonic.config_hash: <sha256[:12]>
```

On startup, the Controller queries all containers with `io.silvasonic.owner=controller`, skips any legacy Recorder container, and adopts running analysis workers without restarting. Native Recorders run outside Podman and are unaffected by Controller restarts.

#### Who restarts a service that ends

*   **A native Recorder is supervised and restarted by systemd** (`deploy/native/systemd/silvasonic-recorder@.service`: `Restart=always`, `WatchdogSec=60s` narrowed via `WATCHDOG_USEC`). The Controller never starts, stops, or restarts Recorders — it only writes/removes `<instance_id>.json` and reports status from `<runtime>/<instance_id>/status.json`.
*   **A Tier 2 worker container is restarted by the reconciler only.** Its restart policy is `no` (`WORKER_RESTART_POLICY`). The reconciler lists running containers only, so a container that has ended is missing from the list; at the next cycle (`RECONCILE_INTERVAL_S`, 1 s) it removes the exited container and creates it again, unless the start backoff holds it (below). The log line `container_manager.start.replacing_exited` names its `exit_code` and `oom_killed` where Podman reports them. While the Controller is down, an ended worker stays down; the Controller's next start brings it back.
*   **Why a worker has no `on-failure` (measured 2026-12-06):** with it, Podman's five immediate restarts ran before the reconciler saw the worker gone, so a hold followed a series of six runs, and a series of 120 s or longer counted as a long run. A worker whose every run lasted about 20 s or more (BirdNET killed for memory 25 s into its model load) was never held.
*   **A worker that keeps ending soon after its start waits** (`start_backoff.py`). One that is gone again within 120 s of its start (killed for memory while it loads its model, or removed for a lapsed watchdog) had a short run; its next start waits 10 s, twice as long after each further short run, at most 600 s. The wait is logged once per step (`reconciler.start_held`) and shows in the optional health component `start_backoff`. A container that runs is never stopped for it; one that someone else starts while it is held (an operator) ends its hold, and its run counts from then.
*   **What starts the count again:** a run of 120 s or longer; **switching the module off and on again**, the way to retry at once after fixing the cause (the worker must be off for one reconcile cycle, about a second, so that the Controller sees it); a restart of the Controller; a new `config_hash`. A worker's `config_hash` changes only with its limits, mounts or environment, which come from the code and the worker registry: the model and the worker's settings are in the database, and the image is the `:latest` tag, so switching the model or rebuilding the image does **not** clear a hold.
*   **Only registered workers are held (`HELD_SERVICES`).** Any spec whose `io.silvasonic.service` label is missing or outside `SYSTEM_WORKERS` is never held by mistake; its short runs are only counted (`reconciler.short_run` at 1, 2, 4, 8 … short runs) and shown in `start_backoff`.
*   **A fault in the backoff starts everything.** Should the step raise, the cycle goes on with every desired worker container, as without the backoff: logged as `reconciler.start_backoff_failed` (at 1, 2, 4 … faults in a row), shown in `start_backoff`, and not counted as a failed cycle.
*   The counts live in the Controller's memory only.

#### When Podman does not answer

*   **No call waits without end** (`podman_client.py`). Every request has a timeout of 5 s to connect and 30 s of silence while reading (`DEFAULT_TIMEOUT`); creating and starting a container may read for 120 s (`START_TIMEOUT`), so a heavy start on a loaded Pi is not cut off by mistake; a stop keeps podman-py's own 1.5 × its grace period. A ping has 5 s (`PING_TIMEOUT`), and only one runs at a time: a call that finds one running returns the last known state at once, so a Podman that hangs binds one thread, not one per ping. **One failed ping is not a lost engine:** only 3 failed pings in a row (`PING_FAILURES_TO_DISCONNECT`, about 30 s at the 10-s poll, the read limit of every other request) mark Podman disconnected, which turns the required `podman` health component red and refuses worker starts and stops (native Recorder config sync in step 2.5 runs before Podman and is unaffected). The component says how many pings failed meanwhile (`Connected; 1 ping(s) failed in a row`, logged as `podman.ping_failed`, `podman.ping_recovered`). Normal calls take milliseconds (list 2 ms, create and start 0.2 s, measured on the workstation 2026-12-06).
*   **Never a pull.** A container is created and started without podman-py's `run()`, which pulls an image it does not find. A missing image fails the start at once (`container_manager.start.failed`).
*   **An unknown answer is never "nothing there".** A listing that fails or times out aborts the worker portion of the cycle before any start or stop (`reconciler.listing_failed`, counted as a failed cycle; logged at the 1st, 2nd, 4th, 8th … failure in a row, and once as `reconciler.listing_recovered` when a listing works again): no worker container is stopped, replaced or removed, and no short run is counted. An inspect that fails skips that container's start in this cycle (`container_manager.start.inspect_failed`), because creating it could collide with one that runs.
*   **A container left in `created` is started.** Podman goes on with a create when the client gives up, and podman-py's follow-up request after a create can fail on its own: either leaves a container in `created` (or `configured`) that nobody would start. When its config hash is the spec's and no create or start for it is in flight in this process, the next cycle sends its start (`container_manager.start.starting_created`) instead of waiting. A container in `initialized` or `stopping`, or one in `created` with an older config, is left alone for 120 s after its creation (`IN_PROGRESS_S`, logged as `container_manager.start.in_progress`), so it is not killed in the middle of its start; after that it counts as stuck and is replaced. A start that Podman refuses removes the container at once, unless an inspect right after shows it running (an earlier start that timed out finished meanwhile: it counts as started, `podman.refused_start_already_running`) or cannot be read (left alone, the outcome unknown); one that times out leaves it, and if the container is older than 120 s by then, the next cycle replaces it instead of sending the same start again.
*   **A start that could not be tried is no short run.** `sync_state` returns the names whose start was deferred: Podman not connected or unreachable, the inspect failed, a start in progress, a create or start that timed out. The start backoff counts no short run for them, so a Podman stall does not hold a worker. A start that Podman refuses (a missing image, a bad spec) still counts, so a worker that cannot start is held.
*   **Recorder configs first, then workers, then unhealthy worker removals.** Native Recorder config sync (step 2.5) runs before Podman and isolates per-microphone I/O errors so one failing config write blocks neither other microphones, orphan removals, nor Tier 2 worker reconciliation. Within Podman (`sync_state`), desired Tier 2 workers are started or replaced before orphans are removed, and unhealthy workers noted by `_filter_healthy` are removed after `sync_state` by the container id seen (`reconciler.worker_removed`), so a successor just started for a changed config keeps running.
*   **"Unknown" is shown as unknown.** A listing that fails in the health monitor leaves the `containers` component healthy with "unknown: the listing failed": the component is required, and red would turn `/healthy` false on every Podman stall (the `reconciler` component already shows aborted cycles). `controller.summary` logs `containers_running="unknown"` instead of 0.
*   **A cycle that hangs is seen.** A watchdog on the event loop checks the running cycle every 5 s: one over 10 s is logged once as `reconciler.cycle_slow` (with its length), one over 180 s (`CYCLE_STUCK_S`) as `reconciler.cycle_stuck` and turns the optional health component `reconciler` unhealthy ("cycle running for N s"); `reconciler.cycle_recovered` logs its length once it ends. The component is optional, so it changes neither `/healthy` nor the Compose healthcheck, and `GET /station/status` shows only the Controller's aggregate status and heartbeat, not this component.

> See [Milestone v0.3.0](../../docs/development/milestone_0_3_0.md) for historical background.

---

### Native Recorder Config Lever & Health (**AS-IS**, 2026-12-11)

> **Status:** ✅ Implemented · **User Story:** [US-C06](../../docs/user_stories/controller.md#us-c06-mikrofon-profile-verwalten-)

The native Rust Recorder has **no database access** and runs outside Podman as a `udev`-activated systemd template unit (`silvasonic-recorder@<instance_id>.service`, [ADR-0042](../../docs/adr/0042-native-units-rust-first.md), [ADR-0051](../../docs/adr/0051-rust-recorder-and-flac-first-storage.md)):

*   **File lever (`recorder_config.py`, `RecorderConfigStore`):** For every connected, enrolled, enabled microphone with a profile and claimed `workspace_name`, `build_recorder_config()` builds a `contracts/recorder-config` `RecorderConfig` (`instance_id == hardware_id`, matching `silvasonic-recorder udev-identify` via `device_identity_vectors.json`, `output_format` taken from the profile's `stream.format`, defaulting to `"flac"`). `RecorderConfigStore.sync()` writes `<SILVASONIC_RECORDER_CONFIG_DIR>/<instance_id>.json` atomically (`tmp -> fsync -> chmod 0644 -> os.replace -> dir fsync`), leaves unchanged files untouched without bumping `revision`, persists per-instance revisions in `.revisions` so `revision` keeps rising across removals and Controller restarts, cleans up stale `.*.tmp` crash leftovers, isolates per-microphone I/O failures so other microphones and orphan removals still run, refuses any `instance_id` or symlink resolving outside the config directory, and unlinks config files for microphones that are disabled, unenrolled, or disconnected past the grace period.
*   **Zero Podman calls for Recorders:** The Controller never creates, starts, stops, restarts, or removes Recorder containers or systemd units.
*   **Status-file health (`recorder_health.py`, `RecorderHealthMonitor`):** On each reconciliation cycle the Controller reads `<SILVASONIC_RUNTIME_PATH>/<instance_id>/status.json` (typed `recorder` block, never Redis) for every microphone with a built `RecorderConfig`, classifying `recording`, `standby`, `config_rejected`, `stopped`, `stale`, `missing`, or `malformed` and reporting state transitions in logs and the optional `recorders` health component. Microphones held during evaluation keep any existing config file on disk via `preserve_ids`; an unclaimed `workspace_name` awaiting the next scan is surfaced in the optional `recorders` component as `awaiting_workspace_name`, while the remaining evaluation holds (missing profile, duplicate workspace name, or invalid profile config) are surfaced as `config_invalid` (config sync failures appear as `config_sync_failed`). A stale, missing, or malformed status file is reported only — the Controller never restarts a Recorder (supervision and restarts belong to systemd).

### Seed & Protection Logic

Profiles are bootstrapped from YAML seed files into the database on every Controller startup (see §Startup & Seeding above, [ADR-0016](../../docs/adr/0016-hybrid-yaml-db-profiles.md)).

*   **KISS principle:** If a profile with the same `slug` already exists → skip. User profiles are never overwritten.
*   All profiles are validated against the [`MicrophoneProfile` Pydantic schema](../../packages/core/src/silvasonic/core/schemas/microphones.py) before persistence.
*   **Seed directory resolution (`SILVASONIC_CONFIG_DIR`, TO-BE / Ruling E-2):** `seeder._get_config_dir()` checks `SILVASONIC_CONFIG_DIR` first (never memoized across environment changes), then falls back to `/app/config` and finally the repository walk-up (`config/` beside `pyproject.toml`), allowing native installations to load seeds from `/usr/share/silvasonic/config`.

See [Microphone Profiles](../../docs/arch/microphone_profiles.md) for the full profile specification.

---

### Native Mode Engine (**TO-BE**, Stage 2 — `SILVASONIC_CONTROLLER_MODE=native`)

> **Status:** Planned for Stage 2 cutover (code present behind `SILVASONIC_CONTROLLER_MODE=native`; `container` remains the default until `s2-16`, [ADR-0042](../../docs/adr/0042-native-units-rust-first.md) §2.4, §2.5, §2.10).

*   **Shared reconciliation core (`native_reconciler.py`, `reconciler.py`):** Both modes share `ReconciliationCore` and `MicrophoneStateEvaluator` for USB scanning, profile matching, microphone upserts, offline debouncing, Recorder config synthesis, and `RecorderHealthMonitor` status checks. `workspace_names.py` (`generate_workspace_name`, `_device_suffix`) is extracted from `container_spec.py` so native mode never touches container-spec modules.
*   **Recorder workspace directory & atomic config lever (`recorder_config.py`):** In native mode, `RecorderConfigStore` receives `recorder_dir = silvasonic.core.paths.recorder_dir()` and ensures `<data_root>/recorder/<workspace_name>` exists (with strict path confinement inside `recorder_dir`) before atomically writing `<data_root>/config/recorder/<instance_id>.json` (`tmp -> fsync -> chmod 0644 -> os.replace -> dir fsync`). Unchanged content is detected by comparing the parsed `RecorderConfig` model excluding `revision`, leaving the existing file untouched on disk without rewriting or bumping `revision`; `.revisions` persists monotonic revisions across removals and restarts; scan faults (`DeviceScanError` or non-empty `unknown_cards`, passing `remove_orphans=False, overwrite_existing=False`) and evaluation holds (`preserve_ids`) neither remove nor overwrite existing files so active recordings continue untouched (K-01), and `recorders` health details report `changes held: unidentified card <N>` while unknown cards hold changes.
*   **Presence-only worker activation markers (`worker_markers.py`, Ruling E-1):** Instead of starting or stopping Podman containers, `NativeReconciliationLoop` reconciles `modules` rows for `("birdnet", "bats")` into presence-only files inside `silvasonic.core.paths.worker_markers_dir()` (`<worker>.enabled`). Enabling writes one compact JSON line `{"contract_version": 1, "updated_at": "<rfc3339>"}\n` atomically (`tmp -> fsync -> chmod 0644 -> os.replace -> dir fsync`, leaving existing files untouched without rewriting); an explicit disabled row unlinks `<worker>.enabled`. Workers treat file existence alone as the activation signal and never parse its contents. A missing row in `modules` is treated as no information (leaving the existing marker untouched and logging `worker_markers.module_row_missing` once per state change), and a failed `modules` database read leaves every existing marker untouched (K-01) while Recorder config sync still proceeds.
*   **USB serial refusal (`device_scanner.py`):** Every scanned USB device identity is checked against `INSTANCE_ID_PATTERN` (`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`) via `validate_instance_id` inside `DeviceScanner.scan()`. Any card whose derived identity violates the pattern (empty, leading character outside `[A-Za-z0-9]`, any subsequent character outside `[A-Za-z0-9._-]`, or length `> 128`) is refused at scan time, excluded from `scan.devices` and `scan.unknown_cards`, and logged **once per card and state change** (`device_scanner.serial_refused` with the offending character/reason; `device_scanner.refused_card_cleared` when resolved). While plugged in, a refused card counts as present (an existing DB row is not marked disconnected; no row is created if absent), marks the optional `device_scan` component unhealthy with card index and reason, and does not hold config changes for sibling microphones.
*   **Read-only status-file observability (`StatusFilesMonitor`, `RecorderHealthMonitor`):** Alongside `RecorderHealthMonitor`'s per-microphone `recorders` component, `NativeReconciliationLoop` scans `<SILVASONIC_RUNTIME_PATH>/*/status.json` read-only via `silvasonic.core.runtime_status.read_status_files()` and reports freshness counts (`<N> fresh`), `stale (<age> s)`, `malformed`, `instance_id_mismatch`, `no status files`, or `runtime directory missing`/`unreadable` in the optional `status_files` health component without issuing Podman, Redis, or D-Bus calls.
*   **Native lifecycle, safe signals, and honest watchdog (`native_service.py`, `__main__.py`):**
    *   `__main__.py` dispatches on `SILVASONIC_CONTROLLER_MODE`: `"native"` instantiates `NativeControllerService` without importing `podman`, `redis`, `SilvaService`, `ServiceContext`, or any container-mode Controller module.
    *   `NativeControllerService` opens zero TCP ports unless `SILVASONIC_HEALTH_HTTP_ENABLED` is explicitly truthy, writes `<SILVASONIC_RUNTIME_PATH>/controller/status.json` atomically with `meta.resources` and `meta.host_resources`, and emits `READY=1` after seeding and initial scan.
    *   `SIGTERM` and `SIGINT` handlers only record the signal and set `_shutdown_event` without raising (Python 3.14 safety); both setup awaits (seeders, initial scan, first database check) and in-flight reconcile cycles are cancelled promptly when `_shutdown_event` fires, exiting cleanly without advancing the watchdog and sending `STOPPING=1`.
    *   `WATCHDOG=1` is sent strictly from `_record_loop_progress()` right after every completed reconciliation cycle (with the inter-cycle wait capped at half `WatchdogSec`) — never from a side timer — so one slow cycle below `WatchdogSec` survives while a hung hardware scan or stalled database query lets systemd's watchdog lapse honestly.

---

### Shutdown Semantics

> **Status:** ✅ Implemented

| Scenario                      | Behavior                                                                                   |
| ----------------------------- | ------------------------------------------------------------------------------------------ |
| **Deliberate stop** (SIGTERM) | The Controller exits and leaves native Recorders and Tier 2 worker containers running (ADR-0013 §2.4); `just stop` (`scripts/stop.py`) stops and removes Tier 2 worker containers before `compose down`. |
| **Controller crash**          | Native Recorders and Tier 2 worker containers **keep running**. A native Recorder that exits is restarted by systemd (`Restart=always`); a worker container that ends stays down until the Controller is back. |
| **Controller restart**        | Syncs `<data_root>/config/recorder/` without touching unchanged files and adopts existing Tier 2 worker containers via label query without restarting them. |

> **Priority:** Data Capture Integrity > Clean Shutdown. A Recorder must never be interrupted by a Controller restart.

---

### Reconcile-Nudge Subscriber

> **Status:** ✅ Implemented

The Controller follows the **State Reconciliation Pattern** (inspired by Kubernetes Operators). It has **no HTTP API** beyond `/healthy` — control is exclusively declarative:

1.  **Web-Interface** writes desired state to the database (e.g., `enabled=false`).
2.  **Web-Interface** sends `PUBLISH silvasonic:nudge "reconcile"` — a simple wake-up signal.
3.  **Controller** (subscribed) wakes up, reads DB, reconciles native Recorder config files (`<data_root>/config/recorder/`), and reconciles Tier 2 worker containers via `podman-py`.

### Control Flow

*   **All state changes** (enable/disable, change profile, emergency stop): Web-Interface → DB write → Redis nudge → Controller reconciles immediately
*   **Timer fallback**: If the nudge is lost (Controller restarting), the reconciliation timer catches up automatically. The DB desired state is never lost.

See [ADR-0017](../../docs/adr/0017-service-state-management.md) and [Messaging Patterns](../../docs/arch/messaging_patterns.md).



---

### Redis: Heartbeat & Host Metrics

> **Status:** ✅ Implemented · **User Story:** [US-C05](../../docs/user_stories/controller.md#us-c05-systemstatus-im-dashboard-)

The Controller publishes its own heartbeat like every service (via `SilvaService`, see [ADR-0019](../../docs/adr/0019-unified-service-infrastructure.md)).

**Host Resource Monitoring:** In addition to the standard per-process `meta.resources` that every `SilvaService` includes, the Controller publishes **host-level** metrics in `meta.host_resources`:

*   Total CPU utilization and core count
*   Total RAM used/total/percent
*   Storage used/total/percent (for `SILVASONIC_WORKSPACE_PATH`)

This enables the Web-Interface dashboard to display system-wide resource gauges alongside per-service metrics. The Controller uses shared standard telemetry components from `silvasonic-core` for this.

> **Note:** Each Tier 2 service publishes its own status independently via its own `SilvaService` heartbeat. The Controller does **not** publish on behalf of other services.

**Status files (ADR-0041 §5, ADR-0042):** Every service writes `<SILVASONIC_RUNTIME_PATH>/<instance_id>/status.json` (default host path `/run/silvasonic`). Native Recorders write directly into `/run/silvasonic/<instance_id>/status.json` on the host, and the Controller reads them there (`RecorderHealthMonitor`, never Redis). For containerized Tier 2 analysis workers (`birdnet`, `bats`), where the station has a runtime directory (`SILVASONIC_RUNTIME_PATH`, with `SILVASONIC_RUNTIME_HOST_PATH` for the host's view of it), each worker gets its own subdirectory mounted at `/run/silvasonic/<instance_id>` and nothing else of it. The mount is optional: a subdirectory the Controller cannot make is left out and the worker starts without it (`container_manager.optional_mount_skipped`); a start Podman refuses is tried once more without it (`container_manager.start_without_optional_mounts`). Either way the container carries `io.silvasonic.runtime_mount=absent` and no `SILVASONIC_RUNTIME_PATH`, while the worker watchdog still reads its Redis key (`tests/unit/test_reconciler_status_files.py`). The runtime directory's host path is not part of `config_hash` (only the mount's target is), so a fallback runtime directory never recreates a running worker; `io.silvasonic.runtime_source` records the host directory its mount came from.

---

### Live Log Streaming

> **Status:** ✅ Implemented · **User Story:** [US-C09](../../docs/user_stories/controller.md#us-c09-dienst-logs-live-im-browser-)

The Controller forwards **containerized Tier 2 analysis worker** (`birdnet`, `bats`) logs via Redis Pub/Sub ([ADR-0022](../../docs/adr/0022-live-log-streaming.md)); the Station API reads them and serves them to the Station app. Native Recorder units (`silvasonic-recorder@*.service`) log structured JSON directly to `systemd-journald` (`journalctl -u 'silvasonic-recorder@*'`) and are **not** forwarded through `silvasonic:logs` (Stage 2 moves all station logs to `systemd-journald`, [ADR-0042](../../docs/adr/0042-native-units-rust-first.md)):

```
Worker Container → stdout (structlog) → Controller (podman logs --follow) → PUBLISH silvasonic:logs → Station API (LogHub; GET /logs, GET /logs/stream as SSE) → Station app
```

*   The Controller reads stdout of each managed worker container through **one** long-lived `podman logs --follow --timestamps` request, read by a daemon thread of its own (not asyncio's default executor).
*   The first attach to a container asks for the last 50 lines only; a re-attach starts `since` the last forwarded line and skips, in the replayed overlap only, the lines it already forwarded, so a line is neither lost nor repeated. A running stream is never filtered (bursts with one timestamp and backward clock steps pass). The timestamp prefix is stripped before the line is parsed.
*   A stream that ends is logged at info, one that fails at warning; either is re-attached after a backoff (5 s, doubling up to 60 s). An empty (possibly failed) container listing cancels no stream, and resume points survive a container's absence from the listing for 10 minutes.
*   Each log line is published as JSON to the `silvasonic:logs` Redis channel; when a follow task falls 1000 lines behind, further lines are dropped.
*   **Fire-and-forget:** If no subscriber is connected, log messages are simply discarded (no backpressure, no persistence).
*   The Station API holds one subscription per process, keeps the newest lines in memory and delivers them to the browser via Server-Sent Events (SSE); see the [API README](../api/README.md) §8 *Log lines*.
*   The Controller starts every Tier 2 worker container with `SILVASONIC_DEVELOPMENT_MODE=false` (`TIER2_DEVELOPMENT_MODE` in `container_spec.py`), so structlog renders JSON and a line arrives with its level. A line that is no JSON object (e.g., a crash traceback before logging is set up) arrives as `raw`.
*   **A long line arrives whole.** conmon cuts a line longer than its 8 KiB buffer into pieces, each with its own timestamp and all but the last without the final newline (measured with k8s-file and journald, 2026-12-06: a 20 KiB line arrived as three frames). The reader puts the pieces together, with the first piece's timestamp, up to 128 KiB (`MAX_LINE_BYTES`), so a long JSON traceback arrives as one structured line. Of a longer line the rest is dropped; the line goes out `raw`, cut, with its full length in bytes in `fields.truncated_line`. A JSON piece never goes out as a line of its own.
*   A JSON line's other keys — everything beside `event`, `level`, `timestamp`, `service` and `logger`, structlog's `exception` included — travel as `fields`. A value is at most 8 KiB as JSON; a larger one goes as its text, cut with `…`, and is named in `fields.truncated_fields`. A payload stays under 32 KiB: the largest fields are dropped and named in `fields.dropped_fields`. No line, however it is made, stops the forwarder; one it cannot read goes out as `raw` text. `truncated_fields`, `dropped_fields` and `truncated_line` are the forwarder's own notes (`FORWARDER_NOTES` in `silvasonic.core.schemas.logs`): a key a service logs under one of these names arrives as `logged_<name>`.

---

### Resource Limits & QoS Enforcement

> **Status:** ✅ Implemented

The Controller enforces **mandatory resource limits** on every Tier 2 analysis worker container it spawns (`SYSTEM_WORKERS` in `worker_registry.py`: `memory_limit`, `cpu_limit`, `oom_score_adj=500`, [ADR-0020](../../docs/adr/0020-resource-limits-qos.md)). The native Recorder's resource limits and QoS (`MemoryMax=256M`, `CPUWeight=1000`, `IOWeight=1000`, `Nice=-10`, `OOMScoreAdjust=-999`) are enforced directly by `deploy/native/systemd/silvasonic-recorder@.service` ([ADR-0042](../../docs/adr/0042-native-units-rust-first.md), [ADR-0051](../../docs/adr/0051-rust-recorder-and-flac-first-storage.md)).

### Container Operational Constraints & Rules

Specific technical rules the Controller must obey:

*   **Concurrency**: **Single Control Loop**. Avoids race conditions by serializing orchestration actions.
*   **State**: **Stateless** (Authority is DB + config directory + Podman states).
*   **Privileges**: **High Privilege**. Requires access to Podman Socket (Group `podman`) for remaining Tier 2 analysis workers until Stage 2.

---

## 9. References

- [ADR-0013: Tier 2 Container Management](../../docs/adr/0013-tier2-container-management.md)
- [ADR-0016: Hybrid YAML/DB Profile Management](../../docs/adr/0016-hybrid-yaml-db-profiles.md)
- [ADR-0017: Service State Management](../../docs/adr/0017-service-state-management.md)
- [ADR-0019: Unified Service Infrastructure](../../docs/adr/0019-unified-service-infrastructure.md)
- [ADR-0020: Resource Limits & QoS](../../docs/adr/0020-resource-limits-qos.md)
- [Milestone v0.3.0](../../docs/development/milestone_0_3_0.md) — Step-by-step implementation plan
- [Messaging Patterns](../../docs/arch/messaging_patterns.md) — State Reconciliation Pattern, Nudge
- [Port Allocation](../../docs/arch/port_allocation.md) — Controller on port 9100
- [Microphone Profiles](../../docs/arch/microphone_profiles.md) — Profile seed files
- [Glossary](../../docs/glossary.md) — canonical definitions
- [VISION.md](../../VISION.md) — services architecture
