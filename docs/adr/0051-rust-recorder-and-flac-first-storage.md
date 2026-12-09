# ADR-0051: Native Rust Recorder Binary and FLAC-First Local Storage

> **Status:** Proposed (implemented & hardened, pending 2 h Raspberry Pi 5 verification + workstation RØDE hot-plug test)
> **Date:** 2026-12-09
> **Supersedes:** [ADR-0024](0024-ffmpeg-audio-engine.md) (FFmpeg audio engine)
> **Amends:** [ADR-0011](0011-audio-recording-strategy.md) §2.3 (local WAV → FLAC), [ADR-0040](0040-storage-classes.md) §2.2 (`processed` upload deduplication), [ADR-0045](0045-rust-signal-kernels.md) (Rust crate workspace)

## 1. Context

Silvasonic stations record continuously on a Raspberry Pi 5 with limited flash endurance (SD card or NVMe SSD, ADR-0049) and often constrained cellular/remote uplinks (ADR-0038). Auditing the end-to-end audio pipeline revealed five compounding inefficiencies:

1. **Uncompressed local WAV + duplicate re-encoding:** The Python+FFmpeg Recorder wrote raw PCM `.wav` segments locally, and the Processor's `UploadWorker` then spawned `ffmpeg -c:a flac -compression_level 5` per file into `/data/processor/upload` (disk) before uploading via `rclone`. Every recorded byte was written twice to flash and decoded/re-encoded unnecessarily.
2. **FFmpeg segment muxer cannot write valid FLAC segments:** Empirical testing proved that `ffmpeg -f segment -segment_format flac` reuses one encoder state across segments, writing `STREAMINFO.total_samples = 0` and an all-zero MD5 on non-final segments and the cumulative stream total/MD5 on the final segment (`flac -t` fails with `MD5 signature mismatch`, `libsndfile` fails to seek with `Internal psf_fseek() failed`).
3. **Redundant `processed` archive uploads:** For ultrasonic microphones (384 kHz), `UploadWorker` uploaded both lossless 384 kHz `raw` and derived 48 kHz `processed` (~3.6–5.8 GB/day extra upload), even though `processed` is deterministically derivable from lossless `raw`.
4. **Stereo storage for single-capsule USB microphones:** The RØDE NT-USB requires 2-channel ALSA capture (`hw:X,0`) despite having a single condenser capsule, doubling storage, RAM, and upload volume.
5. **10 s audible segments fragment BirdNET inference:** 10 s segments force redundant overlap windows for both BirdNET V2.4 (3 s windows) and V3.0 (5 s windows) and create 3× more files, `fsync`s, and SQLite transactions than 30 s segments.

## 2. Decision

### 2.1 Native Rust Recorder Binary (`crates/silvasonic-recorder`)
Replace the Python+FFmpeg recording pipeline with a single native Rust binary (`silvasonic-recorder`, ~800 KB stripped ELF) with zero Python and zero FFmpeg runtime dependencies:

- **Direct ALSA capture (`alsa-rs` on `hw:X,0`):** Dedicated capture thread with non-blocking ALSA PCM (`pcm.wait` 250 ms poll so `SIGTERM`/stall watchdog interrupt hung USB devices immediately), verified negotiated hardware sample rate and channel count, pre-allocated buffers, zero heap allocations and zero disk/network/stdout blocking on the audio hot path. Explicit `EPIPE`/`ESTRPIPE` XRUN recovery with atomic counters, ALSA `S24_LE` sign normalization, and full-scale `S32LE` capture (preserved bit-exact in WAV, shifted cleanly to 24-bit in FLAC). (`cpal` is explicitly avoided due to ARM sample-rate issues.)
- **Pre-allocated lock-free ring buffer (`rtrb`):** 25 seconds of audio buffered in RAM (~19.2 MB for 384 kHz S16LE mono; ~2.4 MB for 48 kHz mono), absorbing multi-second SD/NVMe write stalls with zero dropped samples.
- **Exact sample-accurate segmentation & DSP:**
  - `raw` stream: bit-perfect native samples (zero gain applied, ADR-0011), optional channel selection (`capture_channels=2` → `channels=1` taking channel 0 bit-exactly for RØDE NT-USB).
  - `processed` stream: software `gain_db` + high-quality `libsoxr` (`SOXR_HQ`) resampling to 48 kHz.
  - Per-segment `libFLAC` encoder (`FLAC__StreamEncoder`, compression level 5 default): every segment receives exact `STREAMINFO.total_samples`, a valid 128-bit PCM MD5 checksum, and Vorbis comment provenance tags (`SILVASONIC_RECORDER`, `SILVASONIC_STREAM`, `SILVASONIC_RUN_ID`, `SILVASONIC_SEQ`, `SILVASONIC_STARTED_AT`, `SILVASONIC_CLOCK_SYNCED`).
  - Pure-Rust RIFF/WAVE fallback (`--format wav` / `SILVASONIC_RECORDER_FORMAT=wav`) retained for A/B testing.
- **Durable promotion & station contracts:**
  - Same v0.6+ filename scheme (`YYYY-MM-DDTHH-MM-SSZ_{dur}s_{run_id}_{seq:08d}[_unsynced].{flac|wav}`), sample-counter timestamps coordinated across `raw` and `processed` via a shared `SegmentMetaRegistry` that re-anchors cleanly on NTP `unsynced → synced` transitions, XRUN/ring-overrun gaps (closing partial segments and recording `short_segments`), or real-time wall drift `≥ 2 s` without losing monotonicity across ring-buffered write stalls.
  - Read-only `adjtimex(2)` clock sync check, `.buffer/` staging with `user.silvasonic.target` xattr, bounded `DurableMover` (single persistent helper thread + capped debt queue for `fsync(file)`/`fsync(dir)` within 5 s budget; synchronous `rename` on the caller thread so no phantom promotions occur), and strict xattr-validated non-overwriting startup orphan rescue (`hard_link` + `remove_file`, `.collision` preservation).
  - `GET /healthy` HTTP endpoint on port 9500, atomic `status.json` matching `core/runtime_status.py` (ADR-0041), best-effort RESP2 Redis heartbeat matching `core/heartbeat.py` (`silvasonic:status:<instance_id>`, channel `silvasonic:status`, min TTL 30 s, ADR-0019), structlog-compatible JSON logs (ADR-0022), and native `sd_notify` (`READY=1`, `WATCHDOG=1`, `STOPPING=1`) with `WatchdogSec=120s` in `deploy/recorder/silvasonic-recorder@.service`.

### 2.2 Full-Stack FLAC-First Storage (Backwards-Compatible with `.wav`)
- **Processor:** `Indexer` and `Janitor` panic fallback handle both `.flac` and `.wav`. `UploadWorker` uploads `.flac` recordings directly without re-encoding or copying (and never unlinks source `.flac` files!), encodes legacy `.wav` files in-process via `soundfile`/`libFLAC` into `/tmp/silvasonic-upload` (RAM tmpfs), caches `rclone.conf` once per batch, and removes `ffmpeg` from `services/processor/Containerfile`.
- **Archive Selection (amending ADR-0040 §2.2):** `select_files` uploads `raw` unless `judged_silent` is true; `processed` is only uploaded when `raw` is released silent.
- **Profiles:** RØDE NT-USB sets `capture_channels: 2`, `channels: 1`. Audible 48 kHz profiles (`rode_nt_usb`, `generic_usb`, `focusrite_scarlett`, `behringer_uphoria`) use `segment_duration_s: 30`; ultrasonic profiles stay at `10 s` for `release_silent` granularity.
- **Analyzers:** BirdNET and Bats workers write detection clips as lossless `.flac` (both already decode `.flac` via `soundfile`).
- **Station API & OpenAPI:** `spectrogram.py` decodes `.flac` and `.wav` sequentially via `soundfile` (`libsndfile1` in API image) without backwards seeks. `GET /recordings/{id}/audio` and `GET /detections/{id}/clip` serve `audio/flac` for `.flac` and `audio/wav` for `.wav`; `docs/api/openapi.yaml` declares both.

### 2.3 Rollout, Verification & Fast FFmpeg Retirement
During the short verification window only, `services/recorder/Containerfile` ships `/usr/local/bin/silvasonic-recorder` as the default entrypoint while temporarily preserving the Python+FFmpeg fallback (`--entrypoint python ... -m silvasonic.recorder`). Standalone native deployment (`deploy/recorder/silvasonic-recorder@.service` + `deploy/recorder/Containerfile.arm64`) also allows direct host-unit verification on the Raspberry Pi 5.

**Accelerated retirement decision (2026-12-09):** Because rolling back to the previous image or git revision is fast and deterministic, carrying `ffmpeg` and the Python+FFmpeg fallback until `v1.0.0` slows development unnecessarily. Directly after the **2 h Raspberry Pi 5 continuous verification** and the **local workstation RØDE NT-USB hot-plug test** pass, `ffmpeg` and the Python+FFmpeg recorder fallback are removed promptly and the running Raspberry Pi 5 station rolls over cleanly to the Rust Recorder (alongside BirdNET V3.0).

## 3. Empirical Benchmarks (Workstation x86_64)

| Workload | Previous (WAV + FFmpeg) | New (Rust + `libFLAC`) | Savings |
|---|---|---|---|
| 10 s 384 kHz mono S16 encode | 241.5 ms (`ffmpeg -5`) | 23.6 ms (`libFLAC` lvl 5) | **10.2× faster** |
| 10 s 48 kHz real bird audio encode | 135.0 ms (`ffmpeg -5`) | 4.2 ms (`libFLAC` lvl 5) | **32.1× faster** |
| 384 kHz segment size on flash | 7.68 MB (`.wav`) | 3.92 MB (`.flac`, 51.1%) | **−49% flash writes** |
| 48 kHz RØDE NT-USB (2→1 mono FLAC) | 1.92 MB (stereo `.wav`) | 0.32 MB (mono `.flac`, 16.6%) | **−83% flash & upload** |
| Recorder release binary | 683 MB image (~90 MB RSS) | **778 KB ELF** (~25 MB RSS) | **−70% RAM, zero FFmpeg** |
| UploadWorker per-file encoding | `ffmpeg` subprocess → disk | **0 ms** (direct `.flac` pass-through) | **−100% upload encode CPU** |

## 4. Consequences & Verification Criteria

- **Positive:** Halves ultrasonic flash wear, cuts RØDE storage/upload by 83%, eliminates ~4 GB/day redundant `processed` uploads, removes FFmpeg from Processor and native Recorder, absorbs 20+ second storage stalls without sample loss, and cuts Recorder footprint to < 1 MB binary + ~25 MB RSS.
- **Trade-offs:** Adds a Rust build stage to `services/recorder/Containerfile` (6 minimal crates, < 10 s native build) and `libsndfile1` (~2 MB) to `services/api/Containerfile`.
- **Verification Criteria (before promptly retiring FFmpeg & the Python+FFmpeg fallback):**
  1. **2 h continuous dual-stream 384 kHz capture on Raspberry Pi 5** (revised down from 72 h on 2026-12-09, backed by instant rollback) with `overruns == 0`, `ring_overruns == 0`, and 100% `flac -t` pass rate.
  2. **Local workstation USB hot-plug reconnect test with the RØDE NT-USB microphone** (`ENODEV` → watchdog recovery without corrupt segments or stuck handles) plus verified clean `SIGTERM` drain.
  3. **Measured Pi 5 Cortex-A76 CPU% and RSS** well below the Python+FFmpeg baseline.
  4. **Prompt FFmpeg removal:** Once criteria 1–3 pass, remove `ffmpeg` and the Python+FFmpeg fallback from `services/recorder/` and deploy the clean Rust Recorder (+ BirdNET V3.0) on the active Raspberry Pi 5 station immediately rather than waiting for `v1.0.0`.
