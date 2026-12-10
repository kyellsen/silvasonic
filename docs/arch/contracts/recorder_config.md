# Contract: `recorder-config`

> **Status:** Normative (**TO-BE**, Stage 1) · **Version:** `1.0.0`
> **Source Model:** `silvasonic.core.schemas.recorder.RecorderConfig`
> **JSON Schema:** [`contracts/recorder-config/schema.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/recorder-config/schema.json)
> **Authority:** [ADR-0042](../../adr/0042-native-units-rust-first.md) (D-3, D-8)

## 1. Purpose

**AS-IS:** The Controller injects Recorder settings into each Podman container through environment variables (`SILVASONIC_RECORDER_DEVICE`, `SILVASONIC_RECORDER_PROFILE_SLUG`, `SILVASONIC_INSTANCE_ID`, `SILVASONIC_RECORDER_CONFIG_JSON`) and a bind-mounted workspace directory.

**TO-BE:** Recording no longer depends on the Controller or SQLite at startup. The Controller renders one self-contained JSON configuration file per enrolled, enabled microphone, and the udev-started Recorder unit reads that file and nothing else.

## 2. File Location & Lifecycle (TO-BE)

*   **Path:** `<data_root>/config/recorder/<instance_id>.json` (default `/var/lib/silvasonic/config/recorder/<hardware_id>.json`), mode `0644`, owner `silvasonic:silvasonic`.
*   **Atomic write:** The Controller writes to a sibling temporary file, fsyncs, and renames onto `<instance_id>.json`, bumping `revision` on every material change.
*   **Activation gate:** `silvasonic-recorder@<instance_id>.service` carries `ConditionPathExists=/var/lib/silvasonic/config/recorder/%i.json`. When a microphone is disabled or unenrolled, the Controller removes the file (or moves it aside) and stops the unit.
*   **Immutability:** A running Recorder never modifies its config file and never reloads mid-run. When `revision` changes, the Controller restarts the unit cleanly.

## 3. Semantics of Key Fields

Full field types, defaults, and bounds live in the generated schema; this section records the cross-service invariants:

*   **`revision`** (`integer >= 1`): Monotonically increasing counter per microphone maintained by the Controller. Replaces Podman `config_hash` drift tracking and is echoed in the Recorder's `service-status` telemetry (`meta.recording.config_revision`).
*   **`instance_id`**: Stable hardware identifier (`microphones.hardware_id`), also used as the systemd template instance `%i` and the subdirectory name under `/run/silvasonic/`. Must satisfy `INSTANCE_ID_PATTERN` (`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`); when a USB device reports a sysfs serial containing punctuation or whitespace, the Controller and udev rule sanitize `instance_id` deterministically while preserving the verbatim sysfs string in `device.usb_serial` for hardware matching.
*   **`workspace_name`**: Stable directory name under `<data_root>/recorder/` allocated once by the Controller at enrollment and stored in `microphones.workspace_name`. The Processor Indexer resolves recordings back to `microphone_id` through this directory name; it never changes when a profile is reassigned.
*   **`device`** (discriminated union on `kind`): Replaces transient `hw:N,0` card indexes that shift across reboots:
    *   `usb_serial`: matches sysfs USB vendor ID, product ID, and serial number (`alsa_subdevice` defaults to `0`).
    *   `usb_port`: matches sysfs USB vendor ID, product ID, and physical USB bus path (for microphones without a unique serial).
    *   `alsa`: explicit ALSA capture device string (for non-USB cards and loopback/CI test rigs).
*   **`audio`, `processing`, `stream`**: Reuse the exact `AudioConfig`, `ProcessingConfig`, and `StreamConfig` sections of `RecorderRuntimeConfig` ([ADR-0016](../../adr/0016-hybrid-yaml-db-profiles.md)).
*   **`output_format` & `flac_compression_level`**: Choose between `"wav"` (current baseline) and `"flac"` (Rust Recorder / ADR-0051 proposed FLAC-first storage).
*   **Operational intervals** (`heartbeat_interval_s`, `ring_buffer_s`, `watchdog_stall_timeout_s`, `log_startup_s`, `log_summary_interval_s`): Optional fields carrying the defaults previously passed via `SILVASONIC_RECORDER_*` environment variables.

## 4. Compatibility

Within major version `1`, new fields are optional with defaults and the Recorder ignores unknown top-level keys. Variant objects inside `device` disallow unknown fields (`additionalProperties: false`) so malformed hardware selectors fail fast with exit code `2` rather than recording from defaults.
