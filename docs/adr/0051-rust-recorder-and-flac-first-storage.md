# ADR-0051: Native Rust Recorder Binary and FLAC-First Local Storage

> **Status:** Proposed (implemented and unit/integration-hardened; pending Raspberry Pi 5 soak, reference comparison, and physical fault-injection verification)
> **Date:** 2026-12-09
> **Supersedes:** [ADR-0024](0024-ffmpeg-audio-engine.md) (FFmpeg audio engine, upon acceptance)
> **Amends:** [ADR-0011](0011-audio-recording-strategy.md) §2.3 (local WAV → FLAC), [ADR-0045](0045-rust-signal-kernels.md) (Rust crate workspace)

## 1. Context (AS-IS)

Silvasonic stations record continuously on a Raspberry Pi 5 with limited flash endurance (SD card or NVMe SSD, [ADR-0049](0049-reference-hardware-media-and-platforms.md)) and often constrained remote uplinks ([ADR-0038](0038-connection-classes-and-upload-path.md)). Auditing the previous Python+FFmpeg audio pipeline revealed four compounding limitations:

1. **Uncompressed local WAV + duplicate re-encoding:** The Python+FFmpeg Recorder wrote raw PCM `.wav` segments locally, and the Processor's `UploadWorker` then spawned `ffmpeg -c:a flac -compression_level 5` per file before uploading via `rclone`. Every recorded byte was written twice to disk and decoded/re-encoded on upload.
2. **FFmpeg segment muxer cannot write valid standalone FLAC segments:** Empirical testing showed that `ffmpeg -f segment -segment_format flac` reuses one encoder state across segments, writing `STREAMINFO.total_samples = 0` and an all-zero MD5 on non-final segments and the cumulative stream total/MD5 on the final segment (`flac -t` fails with `MD5 signature mismatch`, and `libsndfile` fails to seek).
3. **Stereo storage for single-capsule USB microphones:** The RØDE NT-USB requires 2-channel ALSA capture (`hw:X,0`) despite having a single condenser capsule, doubling storage, RAM, and upload volume unless channel 0 is selected before writing.
4. **10 s audible segments fragment BirdNET inference:** 10 s segments force redundant overlap windows for BirdNET (3 s / 5 s windows) and create 3× more files, `fsync`s, and SQLite transactions than 30 s segments.

Archive selection policy stays as decided in [ADR-0040](0040-storage-classes.md) §2.2: every stream of every microphone is archived unless an opted-in microphone's ultrasonic raw file is judged silent (`release_silent`). This ADR does **not** amend ADR-0040 §2.2.

## 2. Decision

### 2.1 Native Rust Recorder Binary (`crates/silvasonic-recorder`) — AS-IS

Implement the recording pipeline as a single native Rust binary (`silvasonic-recorder`, dynamically linked against `alsa-lib`, `libsoxr`, and `libFLAC`) with zero Python and zero FFmpeg runtime dependencies:

- **Direct ALSA capture (`alsa-rs` on `hw:X,0`):** Dedicated capture thread with non-blocking ALSA PCM (`pcm.wait` 250 ms poll so `SIGTERM` and stall detection interrupt hung devices promptly), verified negotiated hardware sample rate and channel count, pre-allocated buffers, and no disk/network/stdout blocking on the audio hot path. Explicit `EPIPE`/`ESTRPIPE` XRUN recovery (calling `pcm.start()` only when `pcm.state() == State::Prepared`), rolling-window monotonic XRUN lost-duration measurement (anchored on the first non-zero audio packet and re-anchored every 5 s of steady capture so USB startup latency and crystal drift never accumulate), ALSA `S24_LE` sign normalization, and `S32LE` capture (bit-exact in WAV; top 24 bits in FLAC). (`cpal` is avoided due to ARM sample-rate issues.)
- **Pre-allocated lock-free ring buffer (`rtrb`):** 25 seconds of audio buffered in RAM (~19.2 MB for 384 kHz S16LE mono; ~2.4 MB for 48 kHz mono), absorbing multi-second storage write stalls up to the ring capacity without dropping samples.
- **Exact sample-accurate segmentation, gap cutting & DSP:**
  - `raw` stream: native samples without gain ([ADR-0011](0011-audio-recording-strategy.md)), optional channel selection (`capture_channels=2` → `channels=1` taking channel 0 bit-exactly).
  - `processed` stream: software `gain_db` + `libsoxr` (`SOXR_HQ`) resampling to 48 kHz with a reusable scratch buffer and explicit stall error detection.
  - **Gap boundaries:** Both ring overruns and ALSA XRUNs enqueue an exact sample-position `GapEvent` alongside the sample ring, and unflushed overflow drops are immediately counted in `pending_gap_samples()` so pre-gap segment timestamps stay accurate and monotonic across long storage stalls. The writer bounds every ring pop by the pre-gap availability snapshot, re-observes both queues after every gap flush, drains any frames pushed before producer drop, and synchronises `raw`/`processed` sequence numbers across boundary-adjacent gaps — no segment is promoted as full-length with a silent splice inside, and `segment.short` / `short_segments.missing_s` reports the actual lost audio duration.
  - Per-segment `libFLAC` encoder using `FLAC__stream_encoder_init_stream` over a raw-pointer-owned (`Box::into_raw`) Rust `File` callback sink (compression level 5 default): every segment receives exact `STREAMINFO.total_samples`, a valid 128-bit PCM MD5 checksum, and Vorbis comment provenance tags (`SILVASONIC_RECORDER`, `SILVASONIC_STREAM`, `SILVASONIC_RUN_ID`, `SILVASONIC_SEQ`, `SILVASONIC_STARTED_AT`, `SILVASONIC_CLOCK_SYNCED`). Using `init_stream` ensures write, seek, and flush errors during `finish()` surface as real I/O errors instead of being swallowed by stdio `fclose`.
  - Pure-Rust RIFF/WAVE fallback (`--format wav` / `SILVASONIC_RECORDER_FORMAT=wav`) retained for A/B testing.
- **Strict configuration & fail-fast error handling:**
  - Invalid `SILVASONIC_RECORDER_CONFIG_JSON` or unknown `sample_format` / `format` aborts startup immediately with exit code `2` (no silent fallback to 48 kHz defaults). Backoff and timer floats are clamped to finite ranges.
  - `SIGXFSZ` is ignored so `RLIMIT_FSIZE` surfaces `EFBIG` to the writer thread instead of killing the process silently.
  - Any writer or capture error wakes the supervisor immediately via a condition variable, stops the sibling thread, logs `pipeline.writer_failed` / `pipeline.capture_failed` with the real error, and ends the active pipeline run within 1 s instead of waiting for a stall timeout. The outer `run_watchdog_loop` resets its failure streak only when every enabled stream has promoted at least one segment during the run, and otherwise retries up to `watchdog_max_restarts` (default `5`, exponential back-off `2 + 4 + 8 + 16 = 30 s`) before the process exits non-zero (or immediately when `SILVASONIC_RECORDER_WATCHDOG_MAX_RESTARTS=1`).
- **Durable promotion & lossless startup orphan rescue:**
  - Same v0.6+ filename scheme (`YYYY-MM-DDTHH-MM-SSZ_{dur}s_{run_id}_{seq:08d}[_unsynced].{flac|wav}`), sample-counter timestamps coordinated across `raw` and `processed` via a shared `SegmentMetaRegistry` that re-anchors on NTP `unsynced → synced` transitions, gaps, or wall drift `≥ 2 s`.
  - Read-only `adjtimex(2)` clock sync check, `.buffer/` staging with `user.silvasonic.target` xattr written on segment open, and bounded `DurableMover` (single persistent helper thread + capped debt queue for `fsync(file)`/`fsync(dir)` within 5 s; synchronous `rename` on the caller thread).
  - **Startup orphan rescue never deletes recorded audio:** On startup (and before watchdog restarts), only confirmed 0-byte files (`Ok(meta)` with `len() == 0`; transient `stat()` errors are skipped rather than unlinked) are removed. Non-empty unfinished `.part` FLAC/WAV files are rescued: valid FLACs are promoted directly, truncated/unfinalized FLACs are decoded and re-encoded via `libFLAC` into valid FLACs with exact `STREAMINFO` + MD5, partial WAV headers are patched, and each rescued file is promoted under its derived segment name (xattr → Vorbis tags → file mtime minus decoded audio duration, preserving unique non-overwriting `.collision` / `.N.collision` names on clash). Any non-empty file whose name cannot be derived or whose audio cannot be decoded is preserved under a unique name in `<workspace>/data/recovered/` beside `data/raw/` and `data/processed/`.
- **Health, observability & systemd unit:**
  - `GET /healthy` HTTP endpoint (`SILVASONIC_RECORDER_HOST`, default `0.0.0.0` in containers and `127.0.0.1` in the host systemd unit; port `9500`, snapshotting status code and JSON body atomically), atomic `status.json` matching `core/runtime_status.py` ([ADR-0041](0041-service-status-and-logs-without-redis.md)), best-effort RESP2 Redis heartbeat matching `core/heartbeat.py` ([ADR-0019](0019-unified-service-infrastructure.md)), structlog-compatible JSON logs ([ADR-0022](0022-live-log-streaming.md)), and native `sd_notify` (`READY=1`, `WATCHDOG=1`, `STOPPING=1`).
  - Health and `status.json` report unhealthy (`active: false`, `healthy: false`, plus `meta.recording.last_promoted_age_s`) whenever any enabled stream has not promoted a segment for longer than `segment_duration_s + 10 s`, and preserve that staleness across watchdog restarts until every enabled stream promotes again.
  - The host unit `deploy/recorder/silvasonic-recorder@.service` enforces [ADR-0020](0020-resource-limits-qos.md) Recorder limits (`OOMScoreAdjust=-999`, `MemoryLow=64M`, `MemoryMax=256M`, `CPUWeight=1000`, `CPUQuota=100%`, `Nice=-10`), sets `WatchdogSec=90s` (3× the internal 2+4+8+16 = 30 s restart back-off) fed from capture-loop heartbeat liveness rather than segment promotion, sets `TimeoutStopSec=60s` so a full 25 s ring drains cleanly, binds `SILVASONIC_RECORDER_HOST=127.0.0.1`, and adds `MemoryDenyWriteExecute`, `RestrictAddressFamilies`, and `SystemCallFilter`.

### 2.2 Full-Stack FLAC-First Storage (Backwards-Compatible with `.wav`) — AS-IS

- **Processor:** `Indexer` and `Janitor` panic fallback handle both `.flac` and `.wav`. `UploadWorker` uploads `.flac` recordings directly without re-encoding or copying (and never unlinks source `.flac` files), encodes legacy `.wav` files in-process via `soundfile`/`libFLAC` into `<system temp>/silvasonic-upload` (local/container temporary directory — not a RAM tmpfs unless mounted as one), uses `async with rclone:` to cache `rclone.conf` once per batch, and removes `ffmpeg` from `services/processor/Containerfile`.
- **Archive Selection:** Unchanged from [ADR-0040](0040-storage-classes.md) §2.2 — every stream (`raw` and `processed`) goes up unless an opted-in microphone's ultrasonic `raw` file is judged silent (`release_silent`).
- **Profiles:** RØDE NT-USB sets `capture_channels: 2`, `channels: 1`. Audible 48 kHz profiles (`rode_nt_usb`, `generic_usb`, `focusrite_scarlett`, `behringer_uphoria`) use `segment_duration_s: 30`; ultrasonic profiles stay at `10 s` for `release_silent` granularity.
- **Analyzers:** BirdNET and Bats workers write detection clips as lossless `.flac` (both decode `.flac` and legacy `.wav` via `soundfile`).
- **Station API & OpenAPI:** `spectrogram.py` decodes `.flac` and `.wav` sequentially via `soundfile` (`libsndfile1` in API image) without backwards seeks. `GET /recordings/{id}/audio` and `GET /detections/{id}/clip` serve `audio/flac` for `.flac` and `audio/wav` for `.wav`; `docs/api/openapi.yaml` declares both.

### 2.3 Rollout & Rollback Reality — AS-IS / TO-BE

- **AS-IS on this branch:** `services/recorder/Containerfile` currently builds and sets `/usr/local/bin/silvasonic-recorder` as the default entrypoint while retaining the Python+FFmpeg package in the image. Standalone native deployment is defined in `deploy/recorder/silvasonic-recorder@.service` and `deploy/recorder/Containerfile.arm64`.
- **Rollback caveats (honest assessment):** Rolling back to the Python+FFmpeg recorder is **not** a one-flag switch without preparation:
  - The legacy Python `FFmpegPipeline` currently reads `config.audio.channels` and ignores `capture_channels` (`A2-F1`, tracked separately), so the RØDE NT-USB profile (`channels: 1`, `capture_channels: 2`) fails under FFmpeg unless reverted or fixed.
  - Existing stations keep seeded profile rows in SQLite (`ProfileBootstrapper` skips existing slugs), and `.flac` files already written to `data/` require the FLAC-capable Processor/API/analyzers.
  - The Controller does not select between Rust and Python entrypoints at runtime.
- **TO-BE:** Do not remove the Python+FFmpeg fallback or switch ADR-0051 to `Accepted` until the device verification plan in §4 passes on a bench Raspberry Pi 5.

## 3. Ad-Hoc Workstation Measurements (Unreproduced Reference Only)

The figures below were recorded informally on an x86_64 workstation during initial prototyping. No automated benchmark script in this repository reproduces them yet, and none of them have been measured on the target Raspberry Pi 5 Cortex-A76 hardware:

| Workload | Previous (WAV + FFmpeg) | New (Rust + `libFLAC`) | Notes |
|---|---|---|---|
| 10 s 384 kHz mono S16 encode | ~241.5 ms (`ffmpeg -5`) | ~23.6 ms (`libFLAC` lvl 5) | Informal x86_64 measurement; Pi 5 unmeasured |
| 10 s 48 kHz bird audio encode | ~135.0 ms (`ffmpeg -5`) | ~4.2 ms (`libFLAC` lvl 5) | Informal x86_64 measurement; Pi 5 unmeasured |
| 384 kHz segment size on disk | 7.68 MB (`.wav`) | ~3.92 MB (`.flac`, ~51%) | Matches ADR-0040 §1 measured ratios (0.48–0.62) |
| 48 kHz RØDE NT-USB (2→1 mono FLAC) | 1.92 MB (stereo `.wav`) | ~0.32 MB (mono `.flac`) | Depends on acoustic scene (ADR-0040 §1) |
| Recorder binary / RSS | 683 MB image (~90 MB RSS) | ~800 KB ELF (~25 MB RSS est.) | Pi 5 steady-state RSS unmeasured |
| UploadWorker `.flac` pass-through | `ffmpeg` subprocess → disk | 0 ms re-encode | Verified by unit/integration tests |

## 4. Verification Status & Device Requirements

### 4.1 What Automated Tests Now Cover (AS-IS)

Executed on every push and pull request in `.github/workflows/ci.yml` (natively on `ubuntu-24.04` x86_64 and `ubuntu-24.04-arm` arm64) and in the local gate (`just check`, `just verify`, `just ci`, `just test-rust`):

- **Sample-exact capture, DSP & FLAC integrity:** Bit-exact PCM round-trips decoded via `flac -d` and verified via `flac -t` for 384 kHz S16LE, S24LE, S32LE, 2→1 channel selection, continuous `libsoxr` 48 kHz resampling (plus uncut Python `soxr` HQ comparison in `tests/system/test_recorder_segment_integrity.py`), WAV fallback, and multi-second write stalls within ring capacity.
- **Lossless startup orphan rescue (R1 / A1-F1):** Mid-segment process kill leaves non-empty partial FLAC that is rescued on next startup and passes `flac -t`; untagged partial files survive; unnameable/undecodable non-empty files are preserved in `data/recovered/`; only confirmed 0-byte files are removed (`stat()` errors are never unlinked); repeated collisions get unique `.collision` / `.N.collision` names without overwriting earlier audio.
- **Writer fail-fast & promotion-freshness health (R2 / A1-F2):** Injected `NoSpace`, `IoError`, `RenameFailed`, and `FinishFailed` faults on both `raw` and `processed` streams end the active pipeline run within 1 s with the real error; dual-stream watchdog tests (including a live binary test with read-only `data/processed`) verify permanent `processed` failures reach `watchdog_max_restarts` and exit non-zero instead of looping forever; a real `RLIMIT_FSIZE` child-process test (`WATCHDOG_MAX_RESTARTS=1`) verifies `SIGXFSZ`-safe `EFBIG` handling and non-zero exit; `health.rs` and `status.json` flip unhealthy once any enabled stream exceeds `segment_duration_s + 10 s` without promoting, preserve that staleness across watchdog restarts, snapshot `/healthy` status and body atomically, and report `last_promoted_age_s`.
- **Exact gap cutting on overflow & XRUN (R3 / A1-F3, A1-F4):** Ring overflows (including unflushed overflow lag and monotonic pre/post-gap timestamps), concurrent gaps during gap flushes, post-gap shutdown drains, boundary-adjacent dual-stream XRUNs (`+0`, `+1`, `+4` raw frames), decoded `processed` PCM splice checks, and 10-hour ±50 ppm USB crystal drift simulations (with 80 ms USB startup latency) verify zero silent splices, zero dropped post-gap frames, 1:1 `raw`/`processed` sequence pairing, and accurate lost duration in `short_segments.missing_s`.
- **Systemd unit protection & capture-liveness watchdog (R4 / A1-F7):** Integration test asserts ADR-0020 resource limits, watchdog timing coherence (`WatchdogSec >` internal restart back-off), `SILVASONIC_RECORDER_HOST=127.0.0.1`, hardening directives, and `systemd-analyze verify` exit 0; capture-loop liveness test verifies `WATCHDOG=1` fires from capture heartbeats before any segment promotion.
- **Strict config & `libFLAC` `init_stream` finish checks (R5 / A1-F8, A1-F9, A1-F12):** Invalid JSON or unknown formats exit with code `2`; `FLAC__stream_encoder_init_stream` owns its callback sink via `Box::into_raw` (no `Box` aliasing UB, verified leak-free on error and drop) and surfaces write, seek, and flush errors during `finish()`.
- **Processor & archive compatibility (R7, R8):** ADR-0040 §2.2 dual-stream archive selection, late-processed race guard, partial-upload single-stream retry, vanished-FLAC audit safety, `async with rclone:` batch lifecycle, and mandatory Rust binary / `flac -t` hardware-test contracts.

### 4.2 What Only a Run on the Real Raspberry Pi 5 Device Can Show (TO-BE)

Automated tests run against a mock capture source and cannot prove real ALSA hardware or flash-storage behaviour. Before changing ADR-0051 from `Proposed` to `Accepted` or retiring the Python+FFmpeg fallback, the following must pass on a bench Raspberry Pi 5 (4 GB RAM, endurance SD card, [ADR-0049](0049-reference-hardware-media-and-platforms.md)):

1. **Real USB ALSA capture & hot-plug:** Physical unplug/replug cycles (repeated, both UltraMic 384K EVO and RØDE NT-USB) verifying `alsa-rs` `ENODEV`/`ESTRPIPE` recovery, ALSA card renumbering, clean `SIGTERM` drain, and zero stuck handles (`just test-hw` and `just test-hw-manual`).
2. **Reference comparison against FFmpeg:** Parallel capture via `snd-aloop` or dual microphones comparing raw PCM bit-for-bit and processed 48 kHz spectra between the Rust and FFmpeg recorders.
3. **Multi-day soak under real station load (≥ 72 h):** UltraMic 384 kHz + 48 kHz mic running alongside BirdNET and Bats workers on an SD card, auditing that total promoted frames match elapsed monotonic time × sample rate within logged XRUN gaps, and measuring actual Pi 5 Cortex-A76 CPU%, steady-state RSS, and `memory.events`.
4. **Device fault injection:** Scripted power cuts (verifying filesystem/card flush honesty and startup rescue after real power loss), real `ENOSPC` on a small loop filesystem, real `EIO` (`dm-flakey`/`dm-error`), sustained > 25 s write stalls (`io.max wiops=1`), CPU-starvation ALSA XRUNs, and real NTP forward/backward steps plus unsynced boot without RTC.

## 5. Consequences

- **Positive:** Halves ultrasonic flash writes compared to local WAV, eliminates duplicate UploadWorker FLAC encoding, decouples ALSA capture from storage latency via a 25 s lock-free ring, preserves partial segments across hard stops instead of discarding them, cuts segments cleanly at gaps with accurate lost-time accounting, and removes FFmpeg from the Processor image.
- **Trade-offs:** Adds a Rust workspace (`crates/silvasonic-recorder`, 6 minimal crates, repository licence via `license-file = "../../LICENCE"`), native audio library dependencies (`libasound2`, `libflac`, `libsoxr`), and a Rust CI matrix (`ubuntu-24.04` + `ubuntu-24.04-arm`).
