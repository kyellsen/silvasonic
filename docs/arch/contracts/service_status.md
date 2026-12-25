# Contract: `service-status`

> **Status:** Normative (**AS-IS** envelope, typed health components/states, `AnalysisMeta`, typed `RecorderStatus`, `version`, and `stopped` semantics) · **Version:** `1.1.0`
> **Source Model:** `silvasonic.core.schemas.status.HeartbeatPayload` (with `ServiceHealth`, `ComponentHealth`, `HealthComponent`, `ComponentHealthState`, `ServiceMeta`, `AnalysisMeta`, `RecorderStatus`)
> **JSON Schema:** [`contracts/service-status/schema.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/service-status/schema.json)
> **Authority:** [ADR-0041](../../adr/0041-service-status-and-logs-without-redis.md), [ADR-0042](../../adr/0042-native-units-rust-first.md) (D-4, D-5, D-8, B-2, B-3, B-3a, B-5, B-5a)

## 1. Purpose

Every Silvasonic station service periodically writes a single JSON document describing its health, activity, release version, and service-specific status. This replaces Redis status keys and container HTTP `/healthy` probes while keeping one identical format across Python and Rust services.

## 2. File Location, Ownership & Transport

*   **AS-IS (containers + native Recorder):** Written to `<runtime_path>/<instance_id>/status.json` (default `/run/silvasonic/<instance_id>/status.json` on stations, mounted at `/run/silvasonic` in containers; on developer hosts without `/run/silvasonic`, `scripts/compose.py` falls back quietly to `$XDG_RUNTIME_DIR/silvasonic`). Containerized Python services still write legacy Redis `SET`/`PUBLISH` alongside the file; the native Rust Recorder writes only `status.json`.
*   **TO-BE (native units, [ADR-0042](../../adr/0042-native-units-rust-first.md)):** Written to `<runtime_path>/<instance_id>/status.json` (default `/run/silvasonic/<instance_id>/status.json`, tmpfs). `/run/silvasonic` is created and owned exclusively by one `systemd-tmpfiles` rule (`silvasonic:silvasonic`, `0755`); no service unit declares `RuntimeDirectory=silvasonic`. Redis is removed.
*   **Atomic replace:** Writers write to `.status.json.tmp` in the instance's subdirectory and call `rename(2)` onto `status.json`. Readers never observe a partial document.
*   **Safety limits:** Readers open files with `O_NOFOLLOW | O_NONBLOCK`, require a regular file, and ignore any document larger than **64 KiB** (`MAX_STATUS_BYTES`).
*   **Best-effort:** A status write failure is logged once until recovery and never interrupts audio capture.

## 3. Freshness, Liveness & End-State Semantics (AS-IS + B-5)

Readers never rely on comparing `timestamp` against the wall clock, because a station without an RTC jumps when NTP first synchronises ([ADR-0041 §2](../../adr/0041-service-status-and-logs-without-redis.md)):

*   Each reader tracks file modification times (`mtime_ns`) against its own monotonic clock (`silvasonic.core.runtime_status.Freshness`).
*   For a running or standby service, a status file counts as stale (absent) once unchanged for `max(30.0, 3 * interval_s)` seconds (`interval_s` defaults to `10.0` when omitted or `null`).
*   **End state never goes stale (B-5):** A status document carrying `recorder.state == "stopped"` represents a terminal state written either before an orderly exit or by `ExecStopPost=` (invoking a subcommand of the Recorder binary reading `$SERVICE_RESULT`, `$EXIT_CODE`, and `$EXIT_STATUS`). Readers **must not** expire a `stopped` document by `mtime` age; it remains valid until the Recorder starts again and overwrites `status.json` or the runtime directory is cleared on reboot.
*   `instance_id` inside the JSON document must match its parent directory name; mismatches are ignored by readers. `HeartbeatPayload` leaves `instance_id` unconstrained at runtime so legacy writers never crash on unusual hardware IDs, while status file writers and readers enforce safe directory names (`silvasonic.core.runtime_status.status_dir_name`, `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`).

## 4. Payload Structure (B-2, B-5)

Top-level fields on `HeartbeatPayload`:

*   **`contract_version`** (optional integer `>= 1`, default `1`): Contract major version (absent means `1`). Readers refuse any document with `contract_version > 1` before full schema validation: `silvasonic.api.heartbeats` logs `api.heartbeat_unsupported_version` and drops the document, `silvasonic.controller.recorder_health` logs `reconciler.recorder_status_malformed` and records the refused version in `detail`, `StatusFilesMonitor` reports the refused version in the `status_files` health detail, and the Rust parser (`parse_service_status`) returns `Err(ContractError)`.
*   **`service`, `instance_id`, `timestamp`, `activity`** (required): Base status envelope emitted by every station service.
*   **`health`** (required, [`ServiceHealth`](#41-typed-servicehealth-and-component-states-v110)): Typed service health object carrying `status` (`"ok"` or `"error"`), optional `live` (`bool`), and `components` keyed by `HealthComponent` (closed for writers, open-on-read for non-empty string keys from newer v1 minor releases).
*   **`meta`** (required, [`ServiceMeta`](#42-typed-analysismeta-v110)): Open telemetry map carrying optional `resources`, typed `analysis` counters (`AnalysisMeta`) for analysis workers, and optional service-specific sections.
*   **`interval_s`** (optional float `> 0`, default `10.0` when absent/null): Expected seconds until the next status update.
*   **`version`** (optional non-empty string, B-5, B-5a): For the native Recorder, **one version source** compiled in at build time from `SILVASONIC_RELEASE_VERSION` (`<version>+<short_sha>`, matching `<manifest.version>+<manifest.commit[:8]>` and the release directory basename `/opt/silvasonic/releases/<version>+<sha>/`), or `<crate>-dev` otherwise (e.g. `"0.13.0-dev"`). `--version` and `status.json` `version` report this exact string; the installer refuses any binary naming another release and verifies `status.version == <manifest.version>+<manifest.commit[:8]>` during rolling restarts and acceptance (B-5a, B-8). Optional for every service.
*   **`recorder`** (optional [`RecorderStatus`](#5-typed-recorderstatus-model-b-5)): Typed status block emitted by native Recorder instances. Keeping `recorder` as its own typed top-level field (rather than tightening `meta`) exports `$defs.RecorderStatus` directly from Pydantic while keeping `HeartbeatPayload` 100 % backward-compatible with legacy Python Recorder `meta.recording` dicts during the Stage 1 transition.

### 4.1 Typed `ServiceHealth` and Component States (v1.1.0)

Within major version `1`, `health` (`ServiceHealth`) and each entry in `health.components` (`ComponentHealth`) are typed in `silvasonic.core.schemas.status` and exported into `contracts/service-status/schema.json`:

*   **`HealthComponent`** (closed string enum for writers; open-on-read for non-empty strings within v1): `init`, `main`, `service`, `database`, `database_schema`, `recorder`, `disk_space`, `controller`, `reconciler`, `recorders`, `device_scan`, `worker_markers`, `status_files`, `processor`, `indexer`, `janitor`, `upload_worker`, `birdnet`, `bats`, `fleet`.
*   **`ComponentHealthState`** (closed string enum for writers; unknown non-empty strings read as `null`/absent within v1): `running`, `idle`, `starting`, `stopped`, `failed`.
*   **`ComponentHealth`**: `healthy` (required `bool`), `details` (optional `str`, default `""`), `required` (optional `bool`, default `true`), and `state` (optional `ComponentHealthState | null`, default `null`; unknown non-empty strings from newer v1 minor releases deserialize as `null`).
*   **Rolling-update compatibility (v1.0.0 ↔ v1.1.0):** `state` is optional so readers accept status files written by services of the previous release (`<= v0.9.6`) that still encode idle/stopped states in `details` (`"idle"`, `"polling"`, `"state: outside_window"`, `"state: disabled"`). Writers likewise keep those `details` strings during the transition (via constants in `silvasonic.core.schemas.status`) so `v0.9.6` readers classify staggered restarts accurately. When `state` is present, new readers use `state` directly and treat `details` as operator-facing prose; the legacy `details` compatibility layer is marked with `LEGACY_DETAILS_REMOVE_IN = "v0.11.0"`.

### 4.2 Typed `AnalysisMeta` (v1.1.0)

Analysis workers (BirdNET, bats) emit their operational counters under `meta.analysis` using the typed `AnalysisMeta` model (`backlog_pending`, `total_analyzed`, `total_detections`, `total_errors`, `avg_inference_ms`, plus optional `total_silent`, `total_skipped`, `windows_total`, `windows_active`). `ServiceMeta` remains open (`additionalProperties: true`) for other telemetry sections (`resources`, `host_resources`, `recording`, `indexer`, `janitor`, `cloud_sync`, `model`, etc.).

## 5. Typed `RecorderStatus` Model (B-5)

`RecorderStatus` is an open, typed model with **no `watchdog_*` keys and no `oom_score_adj`**:

*   **`state`** (required): `"standby"`, `"recording"`, or `"stopped"`.
*   **`reason`** (optional closed vocabulary): `"no_config"`, `"config_rejected"`, `"device_missing"`, `"device_busy"`, `"capture_failed"`, `"stall"`, `"config_changed"`, `"signal"`, `"crashed"`.
    *   Writers **must** populate `reason` whenever `state` is `"standby"` (`no_config`, `config_rejected`, `device_missing`, `device_busy`) or `"stopped"` (`signal`, `stall`, `capture_failed`, `crashed`), and when a running Recorder rejects an edited configuration file while continuing to record (`state: "recording"`, `reason: "config_rejected"`, B-3). Under B-3a, valid configuration changes are taken over in the running process and the Recorder **never exits for a configuration change** (`config_changed` stays in the closed schema vocabulary for compatibility but is not emitted as a `stopped` reason).
*   **`detail`** (optional free-text string): Human-readable explanation complementing `reason`.
*   **`start_count`** (required integer `>= 1`): Starts of this Recorder instance since host boot, persisted in a counter file inside `<runtime_path>/<instance_id>/`.
*   **`frames_dropped`** (required integer `>= 0`): Capture frames dropped since this Recorder process started.
*   **`segments_promoted`** (required integer `>= 0`): Segments promoted since this Recorder process started (retains the exact key name read by `silvasonic.api.activity`).
*   **`config_revision`** (optional integer `>= 1`): Active `recorder-config.revision` currently applied (`null` when in standby with no active config).
*   **`profile_slug`** (optional string): Active `recorder-config.profile_slug` echoed for correlation (B-4).
*   **`clock_synchronized`** (optional bool): Host kernel clock synchronisation state (`adjtimex`; retains the exact key name read by `silvasonic.api.activity`).
*   **`last_segment_at`** (optional RFC 3339 UTC timestamp) and **`level_dbfs`** (optional finite float): Optional telemetry for the last promoted segment start and recent input level.

**Station API mapping rule (Stage 2, B-5):** When `beat.recorder` is present, the Station API reads `RecorderStatus` (`restart_count = start_count - 1`, `restart_limit` omitted, `failure_reason = reason`, `segment_count = segments_promoted`, `clock_synchronized`); otherwise it falls back to legacy `beat.meta["recording"]` (`watchdog_*` keys). The published Station API OpenAPI contract stays unchanged (note: `ActivityState` currently defines `recording`, `starting`, `stopped`, `failed`, `unknown` and has no `standby` member; see [ADR-0042 §5](../../adr/0042-native-units-rust-first.md#5-open-points)).

## 6. Compatibility (B-2)

Within major version `1`, readers in both Python and Rust ignore unknown fields at both top level (`HeartbeatPayload`) and nested levels (`RecorderStatus`, `health`, `meta`), tolerate unknown non-empty component names and read unknown non-empty component states as absent (`None`), and refuse only `contract_version > 1`. Both languages validate `valid_unknown_top_level_field.json`, `valid_unknown_nested_field.json`, and `valid_unknown_component_and_state.json`.
