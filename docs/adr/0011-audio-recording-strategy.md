# ADR-0011: Audio Recording Strategy (Raw vs Processed)

> **Status:** Accepted (amended 2026-03-30; amended 2026-12-10 by [ADR-0042](0042-native-units-rust-first.md) and 2026-12-11 by [ADR-0051](0051-rust-recorder-and-flac-first-storage.md)) • **Date:** 2026-01-31
>
> **Amended 2026-12-10 / 2026-12-11 ([ADR-0042](0042-native-units-rust-first.md) B-1, [ADR-0051](0051-rust-recorder-and-flac-first-storage.md)):** The Dual Stream Architecture (`raw` and optional `processed`) and segment naming stay in force; local storage format moved from WAV to **FLAC** (both streams) written directly by the native Rust Recorder binary (`crates/silvasonic-recorder`, `alsa-rs` + `libsoxr` + `libFLAC`), while legacy `.wav` files remain readable across the stack. CPU figures stay marked unverified until measured on the Raspberry Pi 5.

> **NOTE:** The `processor` (v0.5.0) is implemented. The `uploader` has been archived as a standalone service and is being integrated into the Processor as a Cloud-Sync-Worker (v0.6.0). References to `birdnet`, `batdetect`, or `weather` refer to planned services.

## 1. Context & Problem
The system supports various hardware microphones with different native capabilities (e.g., Dodotronic Ultramic at 384kHz, standard USB mics at 48kHz). Previously, we used terminology like "High Res" and "Low Res" or hardcoded 384kHz/48kHz assumptions. This is brittle and does not scale to different hardware configurations.

We need a standardized way to handle audio streams to ensure downstream services (Analysis, Visualization, Upload) know exactly what to expect, regardless of the input hardware.

## 2. Decision
**We chose:** A Dual Stream Architecture with standardized naming.

**Reasoning:**

1.  **Logical Dual Stream Architecture**: The Recorder service MUST always produce the **Raw** stream. The **Processed** stream is produced when the device's microphone profile sets `processed_enabled: true` (the default). Profiles for microphones whose native sample rate matches the target (48 kHz) set `processed_enabled: false` — no resampling is needed, so `data/raw` IS the analysis-ready stream.
    *   **Raw**: The native, bit-perfect capture from the hardware. Sample rate is variable (hardware-dependent). **Always present.**
    *   **Processed**: A standardized 48 kHz stream derived from the raw input. **Present only when `processed_enabled: true`.**

2.  **Naming Convention**:
    *   Streams and artifacts MUST be named `raw` and `processed`.
    *   We explicitly abandon names like `high`, `low`, `high_res`, `low_res` or specific bitrates (`384k`) in naming conventions (variables, directories, database columns).
    *   **Filename Format**: All files MUST adhere to the v0.6.0 collision-proof format: `YYYY-MM-DDTHH-MM-SSZ_{duration}s_{run_id}_{seq:08d}.wav`. Pre-v0.6.0 legacy fallback formats are strictly forbidden.
    *   **Clock Marker**: A segment named while the system clock was not synchronised (`adjtimex(2)`, the rule `timedatectl` uses) gets the suffix `_unsynced` before `.wav`: `YYYY-MM-DDTHH-MM-SSZ_{duration}s_{run_id}_{seq:08d}_unsynced.wav`. Its timestamp may be off by however long the device ran without a time source; the Indexer stores `recordings.clock_synced = false` for it ([Issue 002](../development/issues/002-ntp-time-jump.md)). Both streams of a segment carry the same name, marker included.

3.  **Local Storage Format**:
    *   **Format**: `WAV` (linear PCM).
    *   **Motivation**: Minimal CPU overhead for writing; instant availability for local seeking/reading without decoding latency.
    *   **Structure** (see [Filesystem Governance](../arch/filesystem_governance.md) for full directory layout):
        *   `data/raw/YYYY-MM-DDTHH-MM-SSZ_{duration}s_{run_id}_{seq}.wav`
        *   `data/processed/YYYY-MM-DDTHH-MM-SSZ_{duration}s_{run_id}_{seq}.wav`

4.  **Cloud Storage Format**:
    *   **Format**: `FLAC` (Free Lossless Audio Codec).
    *   **Motivation**: Bandwidth efficiency. Uploading uncompressed WAVs is wasteful.
    *   **Policy**: The Processor's Cloud-Sync-Worker converts `raw` artifacts to FLAC on-the-fly (or uses a buffer) before/during upload.

## 3. Options Considered
*   **Single Stream (Processed only):**
    *   *Rejected because*: Losing the raw, bit-perfect recording is unacceptable for scientific purposes. Hardware-native sample rates carry valuable high-frequency data (e.g., bat echolocation).
*   **Hardware-specific naming (`384k`, `48k`):**
    *   *Rejected because*: Brittle. Replacing a microphone with a different native sample rate would require changes across the entire codebase and database schema.

## 4. Consequences
*   **Positive:**
    *   **Downstream Compatibility**: Services like BirdNET consume the preferred audio via `COALESCE(processed_path, raw_path)`, always receiving 48 kHz data without internal resampling.
    *   **Hardware Independence**: Replacing a 384 kHz mic with a 96 kHz mic requires no code changes in downstream consumers, as `processed` remains 48 kHz, and `raw` is just handled as "the archival file".
    *   **Database Schema**: The `recordings` table uses `raw_path` (NOT NULL) and `processed_path` (NULLABLE) columns. Raw-only microphones insert `processed_path = NULL` and `processed_size_bytes = 0`.
    *   **Filesystem**: The workspace directory structure uses `data/raw` and optionally `data/processed` within each microphone folder (see [Filesystem Governance](../arch/filesystem_governance.md)).
    *   **Cross-Service Contract**: The Controller stores `microphones.workspace_name` during enrollment, which the Processor Indexer uses to resolve filesystem paths to the device's stable identity (`microphones.hardware_id`).
*   **Negative:**
    *   Requires up to double the storage for local recordings when both streams are active (raw + processed).
    *   CPU overhead for real-time resampling to produce the processed stream (handled natively by `libsoxr` in the Rust Recorder, see [ADR-0051](0051-rust-recorder-and-flac-first-storage.md)).

## 5. Future: Live Opus Stream (v1.1.0)

> **Status:** Planned

In v1.1.0, the Recorder will produce a **third output stream**, extending the Dual Stream Architecture to a **Triple Stream Architecture**:

| Stream        | Format    | Destination       | Purpose                         |
| ------------- | --------- | ----------------- | ------------------------------- |
| **Raw**       | WAV (PCM) | NVMe (local)      | Archival, scientific analysis   |
| **Processed** | WAV (PCM) | NVMe (local)      | BirdNET, BatDetect, consumption |
| **Live**      | Opus      | Icecast (network) | Real-time monitoring via Web-UI |

The Live stream is **best-effort** — if Icecast is unavailable, the Recorder continues writing Raw and Processed without interruption. **Data Capture Integrity applies:** the live stream must never compromise the recording pipeline.

Each Recorder pushes its Opus stream to a dedicated **mount point** on the Icecast server (e.g. `/mic-ultramic.opus`). The Web-Interface allows the user to select which microphone to listen to by switching the mount point URL.

## 6. Retention Policy (v0.5.0 — The Janitor)

> **Status:** Implemented (since v0.5.0)
> **Service:** `processor` (Tier 1, Critical)

To prevent storage exhaustion on the edge device (typical: 256 GB NVMe), the `processor` service implements a centralized background cleanup task, colloquially called "The Janitor".

### Design Decision

We have decided to enforce **Data Capture Integrity** via an escalating retention policy based on local disk utilization. As storage fills up, the policy progressively sacrifices first local analysis completeness, and eventually remote backup guarantees, to ensure the Recorder never faces a "Disk Full" scenario and never stops recording.

*Amended 2026-12-06:* Disk utilization is a share of the space the station's services can write: `used / (used + free)`, as `df` computes `Use%`. ext4 reserves blocks for root (5 % by default), which no rootless service can write, so the disk is full for the Recorder at `used + free`, not at its total size. `GET /storage` reports the same share, from one core function (`silvasonic.core.disk`). Measured against the total, as before, every threshold engaged later than its number says: on a 5 % reserve the emergency threshold of 90 % of the total was 94.7 % of the writable space.

### Batch Size Limit

Deletions are limited to `cleanup_batch_files` (default: **50**) files per cleanup cycle to prevent I/O storms and excessive database load. At 10-second segments, this corresponds to ~8 minutes of audio per batch.

*Amended 2026-12-02:* `cleanup_batch_files` is the size of one deletion batch, booked in one short transaction (ADR-0037). Housekeeping deletes one batch per cycle. Defensive and Panic go on batch after batch until the disk is below the Defensive threshold or a time budget is spent, because one batch per cycle can fall behind an ultrasonic microphone on a full disk. The cadence is in the [Processor Service Documentation](../services/processor.md).

*Amended 2026-12-06:* Panic also deletes past a **working** database. Files the Indexer has not booked (it is behind or stopped, or does not index one workspace) are invisible to the database, so Panic alone could leave the disk full while the Recorder stops. When the Panic pass runs out of deletable recordings and the disk is still at or above the emergency threshold, the Janitor deletes the oldest finished segments by file mtime, batch after batch down to below that threshold, as it already did when the database is unusable. Only finished segments in `data/` are touched, never the one being written, and nothing is deleted when the finished segments together cannot free enough, because then something else fills the disk. The rows of the files it deleted are booked at once, with their analyzer clips removed, as the database pass books its own; a row with a file still on disk stays live. This is not oldest-first across indexed and unindexed data: the database pass runs first and, while an unindexed backlog keeps the disk above the threshold, deletes every indexed recording, of every microphone, before the fallback reaches the backlog's older files.

### Upload-Fallback (Pre-v0.6.0)

When upload is not enabled (the `cloud_sync` row of the `modules` table is switched off or missing), the `uploaded_at` condition in Housekeeping and Defensive modes is skipped. This prevents the Janitor from remaining idle until the Panic threshold is reached. The fallback is logged at `WARNING` level with the key `janitor.cloud_sync_fallback_active`.
If upload *is* enabled, the `uploaded_at` condition is strictly interpreted as meaning the file has been successfully uploaded to the configured remote target.

*Amended 2026-12-05 ([ADR-0040](0040-storage-classes.md)):* `uploaded_at` means **settled**: the archive owes nothing more for the recording, because every file the archive wanted is uploaded or it wanted none. A file the archive does not want is released to the Janitor as if it were uploaded. The fallback also applies when the `cloud_sync` module is on but no target (`sync.remote_type`) is set.

*Amended 2026-12-06:* the warning comes once when the fallback starts, `janitor.cloud_sync_fallback_cleared` once when it ends; `cloud_sync_fallback` in the cycle's own log lines says it every cycle.

The exact implementation details, thresholds, and deletion rules are maintained authoritatively in the **[Processor Service Documentation](../services/processor.md)**.

## 7. Implementation: Native Rust Recorder (v0.13.0 — AS-IS)

> **Status:** Implemented (direct cut-over 2026-12-11, superseding v0.4.0 [ADR-0024](0024-ffmpeg-audio-engine.md))
> **See:** [ADR-0051](0051-rust-recorder-and-flac-first-storage.md) and [ADR-0042](0042-native-units-rust-first.md) for the full architectural decision.

The Dual Stream output (Raw + Processed) is produced by the standalone native Rust binary (`crates/silvasonic-recorder`), running as a `udev`-activated systemd template unit (`silvasonic-recorder@<instance_id>.service`). It captures directly from ALSA into a lock-free ring buffer, resamples to 48 kHz via `libsoxr`, encodes lossless `.flac` segments directly via `libFLAC`, and atomically promotes synced segments from `.buffer/` to `data/` alongside a daily UTC segment journal.

