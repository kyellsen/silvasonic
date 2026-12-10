# silvasonic-recorder

> **Status:** `partial` (AS-IS: native Rust recorder implemented & hardened in `crates/silvasonic-recorder/`, ADR-0051 `Proposed` pending Raspberry Pi 5 device verification; legacy Python+FFmpeg codebase remains in `services/recorder/src/` as temporary fallback) · **Tier:** 2 (Application, Managed by Controller or host systemd unit) · **Port:** 9500

**AS-IS:** The Recorder is the most critical service in the Silvasonic stack. The native Rust binary (`crates/silvasonic-recorder/`, [ADR-0051](../../docs/adr/0051-rust-recorder-and-flac-first-storage.md)) captures audio directly from ALSA USB microphones into a lock-free ring buffer and writes sample-accurate lossless `.flac` segments (with `--format wav` fallback) to the local disk. Multiple Recorder instances may run concurrently, each with an isolated workspace.
**TO-BE:** Complete Raspberry Pi 5 multi-day soak and fault-injection verification ([ADR-0051 §4.2](../../docs/adr/0051-rust-recorder-and-flac-first-storage.md)), then retire the legacy Python+FFmpeg fallback; add Triple Stream (+ Live Opus) in v1.1.0.

---

## 1. The Problem / The Gap (AS-IS)

*   **Hardware Abstraction:** Different USB microphones have different sample rates (48 kHz–384 kHz), channel counts, and sample formats (`S16LE`, `S24LE`, `S32LE`). The capture layer must negotiate exact hardware parameters via ALSA without silent resampling.
*   **Data Capture Integrity:** Storage write stalls, disk full, USB disconnects, OOM pressure, or unclean kills must never silently corrupt or delete captured audio.
*   **Multi-Purpose Audio:** The system needs lossless native-rate `raw` segments for scientific archival and bat analysis, plus gain-adjusted 48 kHz `processed` segments for BirdNET inference — simultaneously from one capture stream.

## 2. User Benefit (AS-IS / TO-BE)

*   **Plug & Play (AS-IS):** Works with ALSA USB microphones configured via Microphone Profiles injected by the Controller or a host systemd env file. (US-R01)
*   **Uninterrupted Recording (AS-IS):** Capture is decoupled from disk I/O by a 25 s lock-free ring buffer and protected by `OOMScoreAdjust=-999` and highest CPU priority ([ADR-0020](../../docs/adr/0020-resource-limits-qos.md)). (US-R02)
*   **Dual Format (AS-IS):** Simultaneous lossless `.flac` output for `raw` (native rate/bit depth, zero gain) and `processed` (48 kHz, 16-bit, gain + `libsoxr` HQ). (US-R03)
*   **Live Monitoring (TO-BE — v1.1.0):** Push an Opus stream to Icecast without risking recording continuity. (US-R04)
*   **Multi-Microphone (AS-IS):** One isolated Recorder instance and workspace per microphone. (US-R05)
*   **Self-Healing (AS-IS):** Internal watchdog with exponential back-off (2, 4, 8, 16 s) on transient capture/device faults, plus lossless startup rescue of unfinished segments. (US-R06)
*   **Configurable Segments (AS-IS):** Segment duration comes from the Microphone Profile (10 s for ultrasonic profiles, 30 s for audible 48 kHz profiles). (US-R07)

---

## 3. Core Responsibilities (AS-IS)

### Inputs

*   **Audio Hardware:** Direct ALSA capture (`alsa-rs` on `hw:X,0` via `/dev/snd`), non-blocking `pcm.wait` (250 ms poll). USB microphones only for v1.0.0.
*   **Configuration:** Profile JSON (`SILVASONIC_RECORDER_CONFIG_JSON`) and environment variables injected by the Controller (ADR-0013/ADR-0016) or read from `/etc/silvasonic/recorder/<instance>.env` by the systemd template unit. **No database access.** Invalid JSON or unknown `sample_format`/`format` exits immediately with code `2` (no silent defaults).

### Processing

*   **Capture Thread (`crates/silvasonic-recorder/src/capture.rs`):** Pre-allocated capture buffers, zero disk/network/stdout blocking on the audio hot path. Handles ALSA `EPIPE`/`ESTRPIPE` XRUN recovery (restarting only from `State::Prepared`) and measures lost frames via a monotonic clock anchored on the first audio packet (re-anchored every 5 s of steady capture so USB startup latency and crystal drift never accumulate).
*   **Lock-Free Ring Buffer (`ring.rs`):** Pre-allocated `rtrb` SPSC ring holding 25 s of audio (~19.2 MB at 384 kHz S16LE mono; ~2.4 MB at 48 kHz mono), paired with a lock-free `GapEvent` queue (`4096` slots) and immediate overflow-lag accounting (`pending_gap_samples()`) so ring overflows and ALSA XRUNs are delivered at their exact sample index with accurate pre-gap timestamps. If the gap-marker queue ever fills up, failed pushes increment `meta.recording.dropped_gap_markers` and coalesce into one combined marker (conserving lost samples) that is pushed as soon as queue room opens; if the producer drops while the queue is still full, the coalesced gap is handed lock-free to `SampleConsumer::pop_gap()` or logged as a warning (`ring.coalesced_gap_undelivered`) with exact frame/sample counts if the consumer is gone or drops without draining.
*   **Writer & DSP Thread (`pipeline.rs`, `dsp.rs`, `ffi_soxr.rs`, `ffi_flac.rs`):**
    1.  **Raw Stream:** Bit-perfect native samples (zero gain, ADR-0011), optional channel selection (`capture_channels=2` → `channels=1`, channel 0 bit-exact).
    2.  **Processed Stream:** Software `gain_db` + continuous `libsoxr` (`SOXR_HQ`) resampling to 48 kHz / 16-bit.
    3.  **Per-Segment Encoding:** Direct `libFLAC` (`FLAC__stream_encoder_init_stream` over a Rust `File`, level 5 default) writing exact `STREAMINFO.total_samples`, a valid 128-bit PCM MD5, and Vorbis comment provenance tags (`SILVASONIC_*`, with `SILVASONIC_STARTED_AT` in microsecond RFC 3339 UTC `YYYY-MM-DDTHH:MM:SS.ffffffZ`). Using `init_stream` ensures write, seek, and flush errors during `finish()` surface as real writer failures. Pure-Rust RIFF/WAVE (`--format wav` / `SILVASONIC_RECORDER_FORMAT=wav`) is retained for A/B testing.
*   **Segment Timestamps & Accuracy (`pipeline.rs`):** The first segment anchor is taken lazily when the first audio frames arrive (`wall_now - buffered_s`, not before ALSA opens). Subsequent segments advance nominally by `segment_duration_s` from that anchor and re-anchor on NTP `unsynced → synced` transitions, audio gaps, or when capture wall-clock drift reaches `2 s` (`REANCHOR_DRIFT_THRESHOLD_S`). As a result, segment start times stay accurate to **±2 s** relative to wall clock; under typical ±50 ppm USB crystal drift (~4.3 s/day), timestamps step by ~2 s about twice per day (`clock.reanchored`) with no gap in the audio.
*   **Exact Gap Cutting:** On a ring overflow or ALSA XRUN, the writer flushes and closes the open segment at the exact gap sample and starts a new gap-anchored segment after it. No segment is promoted as full-length with a silent splice inside, and `segment.short` / `short_segments.missing_s` reports the actual lost audio duration.
*   **Fail-Fast Writer Errors:** `SIGXFSZ` is ignored so `RLIMIT_FSIZE` returns `EFBIG`. Any writer or capture error wakes the supervisor immediately, stops the sibling thread, emits a single `pipeline.writer_failed` (with `stream` when known) or `pipeline.capture_failed` error log, and ends the active pipeline run within 1 s. The outer watchdog loop resets its failure streak only when every enabled stream has promoted at least one segment during a run, and otherwise retries up to `watchdog_max_restarts` (default 5, `2 + 4 + 8 + 16 = 30 s` back-off) before the process exits non-zero (or immediately with `SILVASONIC_RECORDER_WATCHDOG_MAX_RESTARTS=1`).
*   **Durable Promotion, Pending-Sync Markers & Lossless Orphan Rescue (`durable.rs`, `ffi_flac.rs`):**
    *   Active segments are written to `.buffer/{stream}/{run_id}_{seq:08d}.part.{flac|wav}` with `user.silvasonic.target` xattr set on open, finalized, synced on a bounded helper thread (`fsync` budget 5 s, capped debt 256), and atomically promoted via `rename` to `data/{stream}/`.
    *   Whenever a file is promoted before its data was synced (stalled `fsync` past the 5 s budget, file `fsync` error, or busy-helper debt path), the mover creates a 0-byte marker `.buffer/pending_sync/{stream}/{final_name}` **before** `fs::rename` and removes it **only** after both destination file `fsync` and directory `fsync` succeed (or on confirmed `ErrorKind::NotFound` during catch-up; non-`NotFound` `stat()` errors such as `EIO` keep the marker). If the marker itself cannot be created after a sync failure, timeout, or busy-helper contention, `DurableMover::promote` fails within its sync budget and leaves the segment intact in `.buffer/` so no unsynced file reaches `data/` unmarked and the writer never blocks indefinitely. Markers left behind by debt eviction are kept on disk and retried during the run by the helper thread, one file at a time, whenever the debt queue has room so the marker count drains back down once storage answers. On journalled filesystems (ext4 default `data=ordered` on Raspberry Pi OS, XFS, Btrfs), strict metadata journal ordering guarantees a power cut cannot commit the `rename` without the earlier marker creation also surviving; non-journalled filesystems (ext2, FAT32/vfat, exFAT) lack cross-directory ordering guarantees without blocking capture on `fsync(pending_sync_dir)`.
    *   Pending-sync verification scans **only** `.buffer/pending_sync/{raw,processed}/` (`O(M)` in marked files; it never walks `data/{raw,processed}/`). **AS-IS:** `durable.rs` provides both the concurrent one-marker-at-a-time checker (`PendingSyncChecker::step` / `verify_one_pending_sync_marker`, safe to drive while live capture and promotions proceed) and `rescue_buffer_orphans` (which rescues `.buffer/` alone), while the binary's `main.rs` on this branch still invokes `rescue_orphans_with_duration` synchronously before `READY=1` and on watchdog restarts. **TO-BE:** the follow-up native-unit life-cycle package wires `rescue_buffer_orphans` before `READY=1` and drives `PendingSyncChecker::step` on a background thread after capture starts. Each marked file is verified in place (FLAC: full decode via `FLAC__stream_decoder_init_stream` over Rust `Read + Seek`, `STREAMINFO` cross-checked against frame headers, `total_samples`, and MD5; WAV: RIFF/data header vs file size), repaired in place if truncated or damaged (`workspace.pending_sync_rescued`), removed if confirmed 0-byte, quarantined in `data/recovered/` if undecodable, and left untouched with its marker on any read, seek, or sync I/O error (`RescueReport.rescue_io_errors`). **Known limit:** Processor's `Indexer` may read an unsynced promoted file before the Recorder's check has repaired it.
    *   Orphan rescue scans `.buffer/{raw,processed}/`: **only confirmed 0-byte files** and stale `.rescue_<old_pid>_*.flac.tmp` / `.verify_<old_pid>_*.flac.tmp` scratch files left by interrupted prior starts are deleted (`stat()` errors are logged and skipped, and active temp files of the current PID are left untouched). Valid FLACs are promoted directly; unfinished or damaged FLACs are decoded via `FLAC__stream_decoder_init_stream` (checking every libFLAC return value, decoder end state, tail-check seek/read I/O, and `written == planned_frames`) and re-encoded into valid FLACs with exact `STREAMINFO` + MD5, preserving exact sample positions by zero-filling missing stretches across both skipping (`libFLAC ≤ 1.4`) and filling (`libFLAC ≥ 1.5`) decoders. Rescue distinguishes three outcomes in log level, counters, and Vorbis comment tags (never writing `"0"` when audio was lost):
        1.  **Clean cut of an unfinished orphan** (stream ends cleanly at EOF, possibly mid-frame without corruption): `workspace.orphan_rescued` at `info` level, not counted as damage, tagged `SILVASONIC_RESCUED_TAIL=truncated`.
        2.  **Interior damage** (decoder errors before the last complete frame; zeros written for missing frames): `workspace.orphan_rescued_damaged` (`warning`), damage counters (`rescued_damaged_segments`, `rescued_replaced_frames`, `rescued_replaced_ms`), tagged `SILVASONIC_RESCUED_REPLACED_FRAMES=<frames>`.
        3.  **Audio dropped at the end** (undecodable/CRC-failed last frame, or a finished/marked file shorter than `STREAMINFO.total_samples`): `warning`, damage counters (`rescued_damaged_segments`, `rescued_dropped_tail_frames`, `rescued_dropped_tail_ms`), tagged `SILVASONIC_RESCUED_DROPPED_TAIL_FRAMES=<frames>` when exact or `unknown` when the lost frame count cannot be known.
        In addition, any `STREAMINFO` sample-rate, channel-count, or bit-depth mismatch against decoded frame headers fails `AlreadyValid`, rewrites with the frames' true parameters, counts as damage, and tags `SILVASONIC_RESCUED_HEADER_REPAIRED=true`. Every rescued copy (and collision/recovered move) is synced (file and destination directory, within a bounded wait) **before** removing the source orphan; on any read error, abort, incomplete pass, or sync error/timeout, the temporary copy is removed and the original orphan remains untouched in `.buffer/` (`workspace.orphan_rescue_io_error`, `RescueReport.rescue_io_errors`) for retry on the next start. Partial WAV headers are patched after capturing pre-mutation `mtime` (untagged WAV orphans fail closed to `_unsynced`), and rescued files are promoted under their derived name (xattr → Vorbis tags → original `mtime` minus decoded audio duration; unique `.collision` / `.N.collision` names preserved on clash). Any non-empty file whose name cannot be derived or whose audio cannot be decoded cleanly (including non-`fLaC`/non-`RIFF` files even with a valid xattr) is kept in `data/recovered/`.
*   **Live Stream (TO-BE — v1.1.0):** Opus encoding to Icecast mount point (best-effort, never compromising capture).

### Outputs

*   **Filesystem:** Segmented `.flac` (or `.wav`) files in `data/raw/` and `data/processed/` under the Recorder workspace, plus `data/recovered/` if an unnameable/corrupt non-empty orphan is preserved.
*   **Health & Status (`health.rs`):**
    *   HTTP `GET /healthy` (`SILVASONIC_RECORDER_HOST`, default `0.0.0.0` in containers and `127.0.0.1` in the systemd unit; port `9500`), snapshotting the HTTP status code and JSON body atomically from one state read.
    *   Atomic `status.json` matching `core/runtime_status.py` (ADR-0041) and best-effort RESP2 Redis heartbeats (`silvasonic:status:<instance_id>`, channel `silvasonic:status`, min TTL 30 s, ADR-0019), flushing one final snapshot on shutdown/fatal exit so `watchdog_giving_up` and final counters (`pending_sync_files`, `rescued_damaged_segments`, `rescued_replaced_frames`, `rescued_replaced_s`, `dropped_gap_markers`) reach disk and Redis before termination.
    *   Reports unhealthy (`healthy: false`, `active: false`, `meta.recording.last_promoted_age_s`) whenever any enabled stream has not promoted a segment for longer than `segment_duration_s + 10 s`, preserving staleness across watchdog restarts until every enabled stream promotes again.
*   **Logs (`logging.rs`):** Structlog-compatible JSON lines on stdout (ADR-0022).
*   **systemd Notifications:** Native `sd_notify` (`READY=1`, `WATCHDOG=1`, `STOPPING=1`). `WATCHDOG=1` is fed from capture-loop heartbeat liveness, not segment promotion.

---

## 4. Operational Constraints & Rules (AS-IS)

| Aspect           | Value / Rule                                                                                               |
| ---------------- | ---------------------------------------------------------------------------------------------------------- |
| **Immutable**    | Yes — config at startup via env vars, restart to reconfigure (ADR-0019)                                    |
| **DB Access**    | **No** — the Recorder has zero database access (ADR-0013). Config via Profile Injection or unit env file.  |
| **Concurrency**  | Two hot-path threads (ALSA capture + DSP/FLAC writer) joined by a lock-free `rtrb` ring + supervisor/HTTP  |
| **State**        | Stateless (no DB); owns ALSA PCM handle and workspace `.buffer/` → `data/` files                           |
| **Privileges**   | Container: `/dev/snd` access (ADR-0007 §6). Host systemd unit: non-root `silvasonic` user, `DeviceAllow` (`char-alsa rw`, `/dev/urandom r`), `ProtectSystem=strict`, `MemoryDenyWriteExecute=yes`, `RestrictAddressFamilies`, `SystemCallFilter` |
| **Resources**    | Protected per [ADR-0020](../../docs/adr/0020-resource-limits-qos.md): `MemoryLow=64M`, `MemoryMax=256M`, `CPUWeight=1000`, `CPUQuota=100%`, `Nice=-10` |
| **QoS Priority** | `OOMScoreAdjust=-999` — **Protected**. OOM Killer kills this LAST. (ADR-0020)                              |
| **Watchdog**     | Host unit `WatchdogSec=90s` (> 30 s internal back-off sum), `TimeoutStopSec=60s` (drains 25 s ring)        |

---

## 5. Configuration & Environment (AS-IS)

*(Only startup variables/mounts are listed here; dynamic station settings live in the Controller database, ADR-0023.)*

| Variable / Mount                    | Description                                                    | Default / Example                                                      |
| ----------------------------------- | -------------------------------------------------------------- | ---------------------------------------------------------------------- |
| `SILVASONIC_RECORDER_HOST`          | HTTP health bind address                                       | `0.0.0.0` (containers) / `127.0.0.1` (host systemd unit)               |
| `SILVASONIC_RECORDER_PORT`          | HTTP health endpoint port                                      | `9500`                                                                 |
| `SILVASONIC_INSTANCE_ID`            | Recorder instance ID for heartbeats and `status.json`          | `ultramic_384_evo`                                                     |
| `SILVASONIC_RECORDER_DEVICE`        | ALSA device identifier                                         | `hw:1,0`                                                               |
| `SILVASONIC_RECORDER_CONFIG_JSON`   | Profile JSON (`audio`, `processing`, `stream`); strictly parsed | `{"audio":{"sample_rate_hz":384000,...}}`                              |
| `SILVASONIC_RECORDER_FORMAT`        | Output container format (`flac` or `wav`)                      | `flac`                                                                 |
| `SILVASONIC_RECORDER_WORKSPACE`     | Instance-isolated recording workspace                          | `/app/workspace`                                                       |
| `SILVASONIC_RUNTIME_PATH`           | Directory for atomic `status.json` (ADR-0041)                  | `/run/silvasonic`                                                      |
| `SILVASONIC_REDIS_URL`              | Optional Redis URL for best-effort heartbeats (empty disables) | `redis://localhost:6379/0`                                             |
| `/dev/snd`                          | ALSA audio device access                                       | device mapping                                                         |

*(Note: `SILVASONIC_RECORDER_PROFILE_SLUG` is injected by the Controller for container metadata and the legacy Python recorder only; the Rust binary does not read it.)*

---

## 6. Technology Stack (AS-IS)

*   **Native Binary (`crates/silvasonic-recorder/`):** Rust (edition 2021, MSRV 1.85), crates `alsa`, `rtrb`, `libc`, `serde`, `serde_json`, `signal-hook`; repository licence (`license-file = "../../LICENCE"`).
*   **Native Shared Libraries (dynamic linking via `pkg-config`):** `alsa-lib`, `libFLAC`, `libsoxr`.
*   **Host Systemd Unit:** [`deploy/recorder/silvasonic-recorder@.service`](../../deploy/recorder/silvasonic-recorder@.service) (see [`deploy/recorder/README.md`](../../deploy/recorder/README.md)).
*   **Legacy Python+FFmpeg Fallback (`services/recorder/src/`):** Temporarily retained alongside the Rust binary in `services/recorder/Containerfile` while [ADR-0051](../../docs/adr/0051-rust-recorder-and-flac-first-storage.md) remains `Proposed`. Note that the legacy Python `FFmpegPipeline` does not yet honour `capture_channels` for single-capsule stereo devices (`rode_nt_usb.yml`).

---

## 7. Out of Scope (AS-IS)

*   **Does NOT** support I2S microphones for v1.0.0 (USB/ALSA only).
*   **Does NOT** analyze audio (BirdNET, Bats, Processor).
*   **Does NOT** upload files to the cloud (Processor Upload Worker).
*   **Does NOT** store metadata in the database (no DB access — ADR-0013).
*   **Does NOT** manage its own container lifecycle or activate microphones (Controller).
*   **Does NOT** provide a UI (Web Interface).

---

## 8. Workspace & Path Structure (AS-IS)

Each Recorder instance owns an isolated workspace directory (ADR-0009):

```text
workspace/recorder/{workspace_dir}/    # e.g. "ultramic-384-evo-034f"
├── data/
│   ├── raw/                           # lossless FLAC (or WAV), native sample rate, zero gain
│   │   └── YYYY-MM-DDTHH-MM-SSZ_{duration}s_{run_id}_{seq:08d}[_unsynced].flac
│   ├── processed/                     # lossless FLAC (or WAV), 48 kHz S16, gain + libsoxr
│   │   └── YYYY-MM-DDTHH-MM-SSZ_{duration}s_{run_id}_{seq:08d}[_unsynced].flac
│   └── recovered/                     # non-empty orphans whose name or audio could not be rescued
└── .buffer/
    ├── raw/*.part.flac                # actively being written (never read by Processor)
    ├── processed/*.part.flac
    └── pending_sync/                  # 0-byte markers for promotions awaiting fsync confirmation
        ├── raw/<final_name>
        └── processed/<final_name>
```

*   Unsynchronized system clocks (`adjtimex` fail-closed) append `_unsynced` before the extension (ADR-0011).
*   The Processor Indexer scans only `data/raw/` and `data/processed/`. `data/recovered/` is preserved for inspection; Janitor's Panic fallback walks `data/recovered/` for `.flac` and `.wav` files only, while non-audio extensions and `.buffer/*/*.collision` files remain for manual cleanup.

### Reliability & Multi-Level Recovery (AS-IS)

| Level | Mechanism                                                                                 | Scope                                       |
| ----- | ----------------------------------------------------------------------------------------- | ------------------------------------------- |
| 1     | **Internal Watchdog (`pipeline.rs`)** — rescues orphans, retries on capture/writer errors with exponential back-off (2, 4, 8, 16 s), gives up and exits non-zero after `watchdog_max_restarts` | Restarts pipeline within the process        |
| 2     | **systemd / Container Restart** — host unit `WatchdogSec=90s` fed by capture liveness, `TimeoutStopSec=60s`; container restart policy | Handles process/container crashes and hangs |
| 3     | **Controller Reconciliation** — detects unhealthy/missing Recorders via `status.json`/Redis/HTTP | Handles unrecoverable states                |

### Testing & Verification (AS-IS / TO-BE)

*   **AS-IS (Automated Gate & CI):** `just check-rust` (`cargo fmt --check`, `cargo clippy --workspace --all-targets -- -D warnings`) and `just test-rust` (`cargo test --workspace`) run in `just check`, `just verify`, `just ci`, and `.github/workflows/ci.yml` natively on both `x86_64` and `arm64`. Hardware tests (`just test-hw`, `just test-hw-manual`) fail loudly if the Rust binary or `flac` CLI is missing.
*   **TO-BE (Device Verification):** Real USB ALSA capture, multi-day Pi 5 soak, FFmpeg reference comparison, and physical fault injection are tracked in [ADR-0051 §4.2](../../docs/adr/0051-rust-recorder-and-flac-first-storage.md).

---

## 9. References

- [ADR-0009: Zero-Trust Data Sharing](../../docs/adr/0009-zero-trust-data-sharing.md) — Consumer Principle
- [ADR-0011: Audio Recording Strategy](../../docs/adr/0011-audio-recording-strategy.md) — Dual/Triple Stream
- [ADR-0013: Tier 2 Container Management](../../docs/adr/0013-tier2-container-management.md) — No DB access
- [ADR-0016: Hybrid YAML/DB Profile Management](../../docs/adr/0016-hybrid-yaml-db-profiles.md) — Profile Injection
- [ADR-0019: Unified Service Infrastructure](../../docs/adr/0019-unified-service-infrastructure.md) — Health & heartbeats
- [ADR-0020: Resource Limits & QoS](../../docs/adr/0020-resource-limits-qos.md) — Recorder limits & `oom_score_adj=-999`
- [ADR-0041: Service Status and Logs Without Redis](../../docs/adr/0041-service-status-and-logs-without-redis.md) — Atomic `status.json`
- [ADR-0051: Native Rust Recorder & FLAC-First Storage](../../docs/adr/0051-rust-recorder-and-flac-first-storage.md) — Architecture & verification status
- [Native Host Unit Deployment](../../deploy/recorder/README.md) — systemd unit setup
- [Microphone Profiles](../../docs/arch/microphone_profiles.md) — Profile schema
- [Port Allocation](../../docs/arch/port_allocation.md) — Port 9500
- [Glossary](../../docs/glossary.md) — Domain terminology
- [User Stories — Recorder](../../docs/user_stories/recorder.md) — US-R01 through US-R07
