# Contract: `recorder-config`

> **Status:** Normative (**TO-BE**, Stage 1) · **Version:** `1.0.0`
> **Source Model:** `silvasonic.core.schemas.recorder.RecorderConfig`
> **JSON Schema:** [`contracts/recorder-config/schema.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/recorder-config/schema.json)
> **Identity Vectors:** [`contracts/recorder-config/examples/device_identity_vectors.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/recorder-config/examples/device_identity_vectors.json)
> **Authority:** [ADR-0042](../../adr/0042-native-units-rust-first.md) (D-3, D-8, B-1 to B-4, B-3a, B-6, B-6a)

## 1. Purpose

**AS-IS:** The Controller injects Recorder settings into each Podman container through environment variables (`SILVASONIC_RECORDER_DEVICE`, `SILVASONIC_RECORDER_PROFILE_SLUG`, `SILVASONIC_INSTANCE_ID`, `SILVASONIC_RECORDER_CONFIG_JSON`) and a bind-mounted workspace directory.

**TO-BE:** `recorder-config` is a standalone model of its own (it no longer reuses the legacy `RecorderRuntimeConfig` sections; B-4). A field appears here only if the native Rust Recorder reads it and behaves differently by it, or echoes it in `RecorderStatus` for correlation (`revision`, `profile_slug`). Legacy fields (`audio.match`, `stream.live_stream_enabled`, `processing.chunk_frames`, `processing.highpass_filter_hz`, `log_startup_s`, `log_summary_interval_s`, every `watchdog_*` field, and the 60 s segment-duration ceiling) are removed.

## 2. File Location, Identity & Lifecycle (TO-BE)

*   **Path:** `<data_root>/config/recorder/<instance_id>.json` (default `/var/lib/silvasonic/config/recorder/<instance_id>.json`), mode `0644`, owner `silvasonic:silvasonic`.
*   **Atomic write & single Controller lever (B-6):** To enable or reconfigure a microphone, the Controller writes to a sibling temporary file, fsyncs, and renames onto `<instance_id>.json`, bumping `revision` on every material change. To disable a microphone, the Controller removes `<instance_id>.json`. The Controller never talks to systemd and no root `reconcile` service exists.
*   **Self-waiting Recorder (B-3, B-3a, B-6, B-6a):** `udev` starts `silvasonic-recorder@<instance_id>.service` for every plugged USB capture device whose identity matches `INSTANCE_ID_PATTERN` (with no `ConditionPathExists=` and no `BindsTo=` on a device unit). The Recorder watches `<data_root>/config/recorder/<instance_id>.json` and its ALSA device by itself:
    *   File absent: stays in `standby` (`reason: "no_config"`) and **never opens or probes the capture device** (during Stage 1 a microphone may still belong to a container Recorder, B-6a).
    *   File invalid, unreadable, higher major `contract_version`, or `instance_id != %i` at start: stays in `standby` (`reason: "config_rejected"` with `detail`), does **not** exit.
    *   File invalid, unreadable, higher major `contract_version`, or `instance_id != %i` while recording: **keeps recording with the active configuration** and reports `state: "recording", reason: "config_rejected"` with `detail` (B-3).
    *   File valid and changed while recording: taken over **in the running process** — finalises the open segment and re-initialises on the same path as a device that went and returned (B-3a). The Recorder **never exits for a configuration change** (with `Restart=always` and growing delay, exiting would cost up to the restart delay cap after earlier restarts); every exit is a failure or the answer to a signal.
    *   File removed while recording: finalises the open segment and returns to `standby` (`reason: "no_config"`), closing the capture device and never probing it while unconfigured.
    *   Device present but busy (`EBUSY`): stays in `standby` (`reason: "device_busy"`) and retries on a fixed interval (B-6a).
*   **Device identity mapping (B-4):** `device` is the **sole** input for locating the sound card; `instance_id` is an opaque identifier that must equal the systemd unit instance `%i` (otherwise rejected per B-3). The function "USB identity → `instance_id`" exists in **exactly two places** — the `udev` rule and the Controller's `device_scanner` — bound by [`device_identity_vectors.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/recorder-config/examples/device_identity_vectors.json):
    *   `{usb_vendor_id}-{usb_product_id}-{usb_serial}` when `usb_serial` is present and non-empty.
    *   `{usb_vendor_id}-{usb_product_id}-port{usb_bus_path}` when `usb_serial` is absent or empty.
    *   A device whose `usb_serial` produces a candidate that does **not** match `INSTANCE_ID_PATTERN` (`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`) gets **no unit** (refused with a clear log message; a fallback is a later, compatible addition).

## 3. Field Catalogue & Readers (B-4)

Every field in `RecorderConfig` and the exact component that reads it:

| Field | Required / Default | Reader & Effect |
| --- | --- | --- |
| `contract_version` | Optional (`1`, `>= 1`) | **Rust Recorder config loader:** absent means `1`; rejects any file with `contract_version > 1` (B-2, B-3). |
| `revision` | Required (`>= 1`) | **Rust Recorder config watcher & status writer:** detects configuration updates and echoes the active value in `RecorderStatus.config_revision` for correlation. |
| `instance_id` | Required (`INSTANCE_ID_PATTERN`) | **Rust Recorder config validator:** must equal the systemd unit instance `%i` (else rejected per B-3); identifies the status directory `<runtime_path>/<instance_id>/`. |
| `profile_slug` | Required (`PROFILE_SLUG_PATTERN`) | **Rust Recorder status writer:** echoed in `RecorderStatus.profile_slug` for correlation with the database profile. |
| `workspace_name` | Required (`WORKSPACE_NAME_PATTERN`) | **Rust Recorder workspace & journal writer:** selects `<data_root>/recorder/<workspace_name>/{.buffer,data,journal}/`. |
| `device` | Required (`DeviceSelector` union) | **Rust Recorder ALSA device resolver:** sole input for locating the capture card (`usb_serial`, `usb_port`, or explicit `alsa` device string plus `alsa_subdevice` for USB variants). |
| `audio.sample_rate_hz` | Required (`>= 1`) | **Rust Recorder ALSA capture setup & segmenter:** configures hardware capture sample rate in Hz and computes exact segment frame counts and capture-rate gap frames. |
| `audio.channels` | Optional (`1`, `>= 1`) | **Rust Recorder ALSA capture setup & encoder:** configures hardware channel count (one channel per capsule by default, B-1). |
| `audio.sample_format` | Optional (`"S16LE"`) | **Rust Recorder ALSA capture setup & sample converter:** selects ALSA PCM capture format (`"S16LE"`, `"S24LE"`, or `"S32LE"`). |
| `processing.gain_db` | Optional (`0.0`) | **Rust Recorder DSP stage:** applies software gain in dB to the processed stream (`0.0` disables gain). |
| `stream.raw_enabled` | Optional (`true`, `Literal[True]`) | **Rust Recorder pipeline:** native-rate raw stream under `data/raw/` is always enabled ([ADR-0011](../../adr/0011-audio-recording-strategy.md) and [`segment-journal`](segment_journal.md) require `files.raw`; `false` is rejected by both JSON Schema and Pydantic). |
| `stream.processed_enabled` | Optional (`true`) | **Rust Recorder resampler & pipeline:** enables 48 kHz resampling (`libsoxr`) and writing under `data/processed/`. |
| `stream.segment_duration_s` | Optional (`10`, `>= 1`) | **Rust Recorder segment cutter & naming:** sets nominal segment rotation length in seconds (no 60 s cap, B-4) and the `<duration>s` token in segment names. |
| `output_format` | **Required (no default, B-1)** | **Rust Recorder encoder & `verify` tool:** selects local segment container format (`"flac"` or `"wav"`) and filename extension. FLAC is the station default (B-1), with no schema default so the choice is always explicit. |
| `flac_compression_level` | Optional (`5`, `0..8`) | **Rust Recorder `libFLAC` encoder:** sets FLAC compression level when `output_format == "flac"`. |
| `heartbeat_interval_s` | Optional (`10.0`, `1..60`) | **Rust Recorder status timer:** sets interval between atomic `status.json` updates and populates `interval_s` in `service-status`. |
| `ring_buffer_s` | Optional (`25`, `5..60`) | **Rust Recorder capture ring buffer:** allocates the `rtrb` in-memory ring buffer depth in seconds to absorb disk-writer lag without dropping capture frames. |
| `stall_timeout_s` | Optional (`10.0`, `5..30`) | **Rust Recorder stall detector & systemd watchdog:** seconds without incoming capture frames before finalising the open segment and exiting for restart; narrows systemd `WatchdogSec=60s` via `WATCHDOG_USEC` to `2 * stall_timeout_s` (A-1). |

## 4. Compatibility (B-2)

Within major version `1`, readers in both Python and Rust ignore unknown fields at every level (`RecorderConfig`, `audio`, `processing`, `stream`) and refuse only a document with `contract_version > 1`. Only the closed `DeviceSelector` variants (`usb_serial`, `usb_port`, `alsa`) forbid unknown fields (`additionalProperties: false`) so malformed hardware selectors cannot match the wrong union branch. Both languages validate `valid_unknown_top_level_field.json` and `valid_unknown_nested_field.json`.
