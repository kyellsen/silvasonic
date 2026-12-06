# silvasonic-recorder

> **Status:** Implemented (since v0.4.0) · **Tier:** 2 (Application, Managed by Controller) · **Port:** 9500

**AS-IS:** The Recorder is the most critical service in the Silvasonic stack. It captures audio from USB microphones and writes segmented WAV files to the local disk (SD card or SSD). Multiple Recorder instances may run concurrently, each managed by the Controller.
**Target:** Implements the Dual Stream Architecture (Raw + Processed), with Triple Stream (+ Live Opus) 🔮 Future (v1.1.0).

---

## 1. The Problem / The Gap

*   **Hardware Abstraction:** Different microphones (USB, I2S) have different sample rates, bit depths, and quirks. A unified capture layer is needed that works with any ALSA-compatible device.
*   **Reliability:** Recording processes can hang, drift, or crash. A robust watchdog must ensure continuous capture and graceful recovery.
*   **Multi-Purpose Audio:** The system needs high-resolution raw data for science, normalized data for ML inference, and low-latency compressed data for live listening — simultaneously from a single microphone input.

## 2. User Benefit

*   **Plug & Play:** Works with any ALSA-compatible USB microphone. Configuration is injected by the Controller via Microphone Profiles — no manual setup needed. (US-R01)
*   **Uninterrupted Recording:** The recording continues under all circumstances — memory pressure, network failure, or service restarts. Data capture always has priority. (US-R02)
*   **Dual Format:** Simultaneous raw (24-bit, native SR) and processed (48 kHz, 16-bit) output for science and ML. (US-R03)
*   **Live Monitoring:** Listen to the microphone in real-time via Icecast (Opus stream) without stopping or degrading the scientific recording. 🔮 Future (v1.1.0) (US-R04)
*   **Multi-Microphone:** Run multiple microphones in parallel, each with its own isolated instance and workspace. (US-R05)
*   **Self-Healing:** Automatic recovery from pipeline crashes, hangs, and hardware errors — without user intervention. (US-R06)
*   **Configurable Segments:** Segment duration is configurable via Microphone Profile (default: 10s). (US-R07)

---

## 3. Core Responsibilities

### Inputs

*   **Audio Hardware:** ALSA devices via `/dev/snd` hardware mapping. We only support USB microphones for v1.0.0.
*   **Configuration:** Microphone Profile injected as environment variables by the Controller at container creation time (Profile Injection, ADR-0013/ADR-0016). **No database access.**

### Processing

*   **Audio Pipeline:** Subprocess-based engine managing an `ffmpeg` instance. A single ALSA capture is split into multiple output streams in one command (ADR-0024). The option that sets the channel count of the ALSA input is named by the FFmpeg version (`-channels` in 5.1 and 7.1, `-ch_layout` in 9), so the Recorder reads which one its FFmpeg offers before the first capture; a newer FFmpeg ignores `-channels` without an error and opens two channels.
*   **Dual Stream Architecture** ✅ Implemented (v0.4.0):
    1.  **Raw:** Preserves original sample rate and bit depth (direct write via FFmpeg).
    2.  **Processed:** Resampled to 48 kHz / S16LE by FFmpeg for consistent ML input.
*   **Segment Writing:** Files are written in configurable segments (default: 10 seconds, configurable via Microphone Profile).
*   **Buffer → Data Workflow:** While a segment is being actively written by FFmpeg, it is stored in `.buffer/{stream}/`. A background promotion routine detects completed segments, syncs each to the disk and atomically moves it to `data/{stream}/`, then syncs that directory ([Power Loss](#power-loss)). This ensures the Processor only picks up complete files, on the disk unless the disk was too slow to answer. Segments left in `.buffer/` by a hard stop (power loss, OOM kill) are moved to `data/` when the Recorder starts, under the name the promotion routine gave or would have given them (start = file mtime minus the audio the file holds), so the Processor indexes them too.
*   **Triple Stream Architecture** 🔮 Future (v1.1.0):
    3.  **Live (Opus):** Encodes to Ogg/Opus (64 kbps) and pushes to Icecast mount point. Best-effort — never compromises Data Capture Integrity (ADR-0011).

### Outputs

*   **Filesystem:** Segmented WAV files in `data/raw/` and `data/processed/` directories under the Recorder instance workspace on the local disk (moved there from `.buffer/`).
*   **Icecast Stream:** 🔮 Future (v1.1.0) — Pushes Opus audio directly to an Icecast mount point (e.g., `/mic-ultramic.opus`).
*   **Redis Heartbeats:** Fire-and-forget heartbeats via `SilvaService` base class (ADR-0019). Zero coupling to the recording loop — if Redis is unavailable, heartbeats are silently skipped.

---

## 4. Operational Constraints & Rules

| Aspect           | Value / Rule                                                                             |
| ---------------- | ---------------------------------------------------------------------------------------- |
| **Immutable**    | Yes — config at startup via env vars, restart to reconfigure (ADR-0019)                  |
| **DB Access**    | **No** — the Recorder has zero database access (ADR-0013). Config via Profile Injection. |
| **Concurrency**  | Multi-process — audio capture is isolated in an FFmpeg subprocess, Python wrapper handles orchestration |
| **State**        | Stateless (no DB) but manages ALSA hardware locks and file handles at runtime            |
| **Privileges**   | Privileged (`privileged: true`) — `/dev/snd` ALSA access, Podman rootless is the sandbox (ADR-0007 §6) |
| **Resources**    | Medium — continuous I/O to the disk, FFmpeg resampling CPU usage scales with sample rate     |
| **QoS Priority** | `oom_score_adj=-999` — **Protected**. OOM Killer kills this LAST. (ADR-0020)             |
| **Retry Limit**  | Container restart limits apply to prevent infinite loops (managed by Controller)         |

---

## 5. Configuration & Environment

### Infrastructure (.env / Container Variables)
*(Only list variables/mounts required before the container starts. Never list dynamic DB tuning parameters here).*

| Variable / Mount                    | Description                                        | Default / Example                                                      |
| ----------------------------------- | -------------------------------------------------- | ---------------------------------------------------------------------- |
| `SILVASONIC_RECORDER_PORT`          | Health endpoint port                               | `9500`                                                                 |
| `SILVASONIC_RECORDER_DEVICE`        | ALSA device identifier                             | `hw:1,0`                                                               |
| `SILVASONIC_RECORDER_PROFILE_SLUG`  | Microphone Profile slug                            | `ultramic_384_evo`                                                     |
| `SILVASONIC_RECORDER_CONFIG_JSON`   | Full profile configuration parameters              | `{"audio":{"sample_rate_hz":384000,...}}`                               |
| `SILVASONIC_ICECAST_URL`            | Target for Opus Stream                             | `icecast://user:pass@host:port/mount`                                  |
| `/dev/snd`                          | ALSA audio device access                           | (device mapping)                                                       |
| Workspace mount                     | Recording workspace (instance-isolated)            | `${SILVASONIC_WORKSPACE_PATH}/recorder/{workspace_dir}:/app/workspace:z` |

### Application Settings (Dynamic)

> [!NOTE]
> Managed centrally via DB / Pydantic. See [Configuration Architecture](../../docs/adr/0023-configuration-management.md) for factory defaults and developer overrides.
> *(Note: The Recorder itself has no DB access and config is injected by the Controller via Profile Injection).*

---

## 6. Technology Stack

*   **Audio Engine:** `ffmpeg` (subprocess management and capture)
*   **System Dependencies:** `ffmpeg`, `alsa-utils`
*   **Python:** `silvasonic-core` (SilvaService base class, health monitoring), `structlog` (JSON logging)
*   **Base Image:** `python:3.14-slim-trixie` (Dockerfile)

---

## 7. Out of Scope

*   **Does NOT** compress files to FLAC (Processor Cloud-Sync-Worker's job).
*   **Does NOT** support I2S microphones for v1.0.0 (USB/ALSA only).
*   **Does NOT** analyze audio (the job of BirdNET, Bats and the Processor).
*   **Does NOT** upload files to the cloud (Processor Cloud-Sync-Worker's job).
*   **Does NOT** provide a UI (Web-Interface's job).
*   **Does NOT** store metadata in the database (no DB access — ADR-0013).
*   **Does NOT** manage its own container lifecycle (Controller's job).
*   **Does NOT** serve the Icecast endpoint (Icecast's job — Recorder only pushes to it).
*   **Does NOT** activate/deactivate individual microphones (Controller's job).

---

## 8. Implementation Details (Domain Specific)
### Immutability Rules

The Recorder is an **immutable Tier 2** service. This means:

- **No database access.** The Recorder does not open the station database. This is strictly forbidden (ADR-0013).
- **Profile Injection.** All configuration is provided via environment variables set by the Controller at container creation time.
- **No self-modification.** The Recorder does not change its own state or configuration at runtime.
- **Stateless container.** The only persistent artifact is the audio data written to the bind-mounted workspace volume.

---

### Workspace & Path Structure

Each Recorder instance gets its own **isolated** workspace directory. The Controller mounts **only** the instance-specific subdirectory into the container — the Recorder never sees the parent `recorder/` directory (ADR-0009, US-R02).

**Host layout** (managed by Controller):
```
workspace/recorder/
└── {workspace_dir}/          # e.g. "ultramic-384-evo-034f"
    ├── data/
    │   ├── raw/              # pcm_s24le, native sample rate
    │   │   └── YYYY-MM-DDTHH-MM-SSZ_{duration}s_{run_id}_{seq}.wav
    │   └── processed/        # pcm_s16le, 48 kHz
    │       └── YYYY-MM-DDTHH-MM-SSZ_{duration}s_{run_id}_{seq}.wav
    └── .buffer/
        ├── raw/
        │   └── *.wav         # actively being written
        └── processed/
            └── *.wav
```

A segment named while the system clock is not synchronised ends in `_unsynced.wav` instead of `.wav` (ADR-0011, Issue 002).

**Container view** (`/app/workspace`):
```
/app/workspace/
├── data/raw/YYYY-MM-DDTHH-MM-SSZ_{duration}s_{run_id}_{seq}.wav
├── data/processed/YYYY-MM-DDTHH-MM-SSZ_{duration}s_{run_id}_{seq}.wav
├── .buffer/raw/*.wav
└── .buffer/processed/*.wav
```

> [!IMPORTANT]
> The Processor reads **only** from `data/`. Files in `.buffer/` are incomplete and must not be touched.

---

### Reliability & Recovery

The Recorder implements multiple layers of protection to ensure Data Capture Integrity (ADR-0011):

### OOM Protection

*   **Highest QoS Priority / Protected Status**. The Recorder is configured to be the last service terminated under memory pressure (ADR-0020).
*   All analysis services (BirdNET, Bats, Weather) are expendable (`+500`) and will be killed first under memory pressure.

> [!CAUTION]
> The Recorder's protected status makes it the **most protected** process on the system. This is the final line of defense for Data Capture Integrity.

### Multi-Level Recovery

| Level | Mechanism                                                                                       | Scope                                      |
| ----- | ----------------------------------------------------------------------------------------------- | ------------------------------------------ |
| 1     | **Subprocess Monitor** — monitors the FFmpeg process state and checks for errors or hangs       | Restarts the pipeline within the container |
| 2     | **Container Restart** — Container engine restarts the entire container according to its policy  | Handles container-level crashes            |
| 3     | **Controller Health Check** (reconciliation interval) — detects unresponsive Recorders and recreates them | Handles unrecoverable states               |

### Power Loss

> **Status:** AS-IS. The loss before the syncs was measured on the measurement device on 2026-12-06; the effect of the syncs, and their cost to FFmpeg, are not measured yet.

*   **What a promotion does.** It `fsync`s the closed segment, moves it into `data/` with `os.replace`, and `fsync`s `data/{stream}/` (`durable.py`). A segment moved durably is on the disk, file and name. Before, a hard power cut took the last ~30 s of each stream: the kernel writes dirty pages back after 30 s by default (`dirty_expire_centisecs` 3000), the segments promoted in that time came back as empty files, and the database already listed them.
*   **What a power cut still costs.** The segment FFmpeg is writing, up to one segment length (10 s by default), and the ones whose syncs are still under way. FFmpeg does not sync while it writes, so the orphan of that segment comes back with whatever part of it the kernel had written: often nothing. An orphan with no audio (0 bytes, or a header without a frame) is deleted at the start. A disk that acknowledges a flush it has not done loses more, which no software can see.
*   **A slow disk delays durability, never recording.** All syncs of a stream run in one helper thread. A promotion pass waits for them at most `SYNC_TIMEOUT_S` (5 s) in all, then moves its files without them. While the helper is busy, the next segments move at once. Every file moved without its syncs is synced later, as soon as the disk answers (`segment.sync_late`); until then it is as safe as before the syncs, and the Indexer may list it first. Nothing downstream marks such a file yet; a start-up check of the newest rows in the Processor is planned to find it after a power cut. The rescue of orphans at the start and the last pass at a stop or watchdog restart wait for no sync, so neither delays recording. When the container stops, syncs still open end with the process: the kernel writes those files back within 30 s by default, and a system shutdown syncs every filesystem. A lock per stream lets one promoter at a time work on a `.buffer/` directory, for the whole of its run: a promoter that outlives its stop holds the next one off until it ends, and one stopped while it still waits promotes nothing. A promoter never touches the newest file of the running FFmpeg.
*   **FFmpeg and the journal.** FFmpeg never waits for the promoter. On ext4, though, each `fsync` forces a journal commit (up to four per segment length for two streams, on top of the 5 s periodic commit), and a write by FFmpeg that needs the journal can wait for it. On a healthy disk that takes milliseconds; a longer wait is carried by the output queues ([Input Buffer](#input-buffer)). To measure it, compare `interval_overruns`, `interval_short_segments` and `total_missing_s` with `sync_max_s` in `recording.summary` (all at the default log level), over the same hours, on an SD card and on NVMe.
*   **A name survives an undone move.** Before its sync, each file gets its name in `data/` as the extended attribute `user.silvasonic.target`. If a power cut undoes the move after the Indexer listed the file, the rescue reads it and gives the file back exactly that name, clock marker included. The rescue takes that name only if it is a segment name for the file's own run and sequence, with no path in it, and only if no file of that name is in `data/` yet; otherwise it names the file from its mtime. If that name is taken too, the file stays in `.buffer/` as `<name>.collision` for a person to look at (`workspace.orphan_name_taken`); nothing in `data/` is ever overwritten. On a filesystem without extended attributes the rescue always names the file from its mtime, and `segment.target_xattr_failed` says so once per error.
*   **Assumption: ext4 with its default `data=ordered`, or XFS.** `.buffer/` and `data/` are on one filesystem (`os.replace` needs it), and a rename across their directories is one journal transaction. So after a crash the file is in one of the two places, never in both, and the source directory needs no sync of its own.
*   **What it costs, in the log.** `segment.sync_slow` names a durable promotion whose syncs took longer than 0.5 s. `segment.not_durable` gives the reason (`sync_timeout`, `sync_pending`, `sync_deferred`, `sync_failed`, `sync_unavailable`) at the 1st, 2nd, 4th, 8th … promotion in a row that was not durable, and `segment.durable_again` the end of such a run. `segment.sync_failed` is a write error the disk reported, also logged at 1, 2, 4, 8 … failures in a row, so a filesystem that refuses every sync does not flood the log. A sync that fails after its promotion stopped waiting is logged too. `segment.sync_thread_failed` means the helper thread could not be started (`sync_unavailable`): the files are moved without their syncs, and the next move tries again. A rescue that cannot move an orphan logs `workspace.orphan_move_failed` and goes on. `segment.sync_late` counts the files synced after their move: `cause=deferred` is the catch-up of moves that never wait (the final pass of a stop, the rescue) and comes with every clean stop; `cause=slow` means a file was not synced within its own move, the line to read for a sluggish card. That includes the files a pass moved after its 5 s were spent, which also count as `sync_timeout` or `sync_pending` in `segment.not_durable`. `segment.sync_debt_full` means more than 256 files of one stream waited for a sync, and the oldest were left to the kernel. `recording.summary` carries `sync_max_s`, which includes the age of a sync that is still hanging, plus `interval_not_durable` and `total_not_durable`. A segment moved without its syncs still counts in `segments_promoted`, so the watchdog does not take a slow disk for a stalled FFmpeg.
*   **A sync that never returns.** Its thread waits in the kernel (state D). The process can then only exit once the disk answers, and `podman stop` waits as well. FFmpeg's own writes would hang the same way.
*   **A stop with a backlog.** The final pass moves every closed segment of its run without waiting for a sync, a few milliseconds each, but a backlog left by a hanging disk can outlast the 3 s the pipeline waits for its promoters; the stop then logs `pipeline.promoter_still_running`, and the process exit ends the pass. Nothing is lost: what it did not move stays in `.buffer/`, and the next start rescues it under the name the promoter would have given it, a recorded name included.

### Input Buffer

> **Status:** AS-IS. Built after a station run on an SD card lost 0.392 s inside one segment during a stall of about 3 s (2026-12-06). The stall the queues hold is measured on the workstation; on the station it is not measured yet.

*   **Where audio waits while a write hangs.** FFmpeg reads the microphone in ALSA periods and takes the shortest the device allows. The kernel's USB audio driver allows 1 ms on a full-speed device and down to 125 µs on a high-speed one (`sound/usb/pcm.c`), so FFmpeg reads 1000 to 8000 packets a second. Its ALSA input holds at most 131072 frames (FFmpeg 7.1, not configurable: 0.34 s at 384 kHz, 2.7 s at 48 kHz). Behind it every queue of the ffmpeg tool holds 8 packets, except the one before each muxer, which `-thread_queue_size` sets; FFmpeg 7.1 ignores that option on an input: only its muxer setup reads it (`fftools/ffmpeg_mux_init.c`), and with the image's FFmpeg a 3 s write stall at 384 kHz and 1 ms packets lost 3.01 s without it, 2.93 s with `-thread_queue_size 15000` on the input and 0.04 s with it on the outputs, behind a ring of 8 KiB (2026-12-06). Each output therefore first regroups the samples into packets of 10 ms (`asetnsamples`, `PACKET_S`) and then queues up to 2000 of them (`MUX_QUEUE_PACKETS`): 20 s (`WRITE_STALL_BUFFER_S`) on every device. `asetnsamples` runs with `p=0`, so it never pads and changes no sample: Raw stays bit-perfect (ADR-0011). When a write hangs longer than the queue holds, FFmpeg stops reading, the ring buffer overruns, and the audio of that time is gone: the segment stays on its wall-clock grid and comes out short.

*   **Which thread reads, and why it goes on reading.** FFmpeg 7.1 runs one thread per input (`input_thread` in `fftools/ffmpeg_demux.c`) that calls `snd_pcm_readi` and hands each packet to the scheduler; decoding, the filters (`asetnsamples`, resampling, gain), encoding and each muxer run in threads of their own, joined by queues. The reader does no file I/O. It blocks only when the queue it sends into is full, and that queue drains as long as the next one has room, back to the queue before each muxer: those 2000 packets are the room it has while the muxer's write hangs. The scheduler does not stop it earlier: it holds back an input only when one output's packets reach their queue more than 100 ms ahead of another's (`SCHEDULE_TOLERANCE`, counted when a packet is queued, not when it is written), and Raw and Processed are queued in step. So the reader goes on for 20 s of hanging writes. Measured on the station: reader stalls of about 1 s, gaps in the Controller's cycle up to 3.2 s (2026-12-06).

*   **Which stall costs no audio.** A write that hangs up to 20 s, plus the ring buffer (about 20.3 s at 384 kHz, 22.7 s at 48 kHz) by design; measured lossless at 19 s, at 384 kHz and at 48 kHz, with FFmpeg 7.1 from the Recorder image and with FFmpeg 9.0, at 125 µs and 1 ms periods. A longer one costs everything from the moment the queue is full until the writes go on again: once the ring overruns, ALSA stops the device, and FFmpeg's recovery (`snd_pcm_prepare`) discards what the ring held, so the loss is the whole time the reader stood still, not that time minus the ring (measured on the station: a reader stall of 0.98 s lost 0.982 s, 2026-12-06). Without the Recorder's packets and queues a 3 s stall at 384 kHz lost 2.54 s at 1 ms periods. A stall of the reading thread itself, with no CPU for it, is carried by the ring buffer alone. Too little CPU for seconds is no stall the queues carry: FFmpeg then reads behind real time and the ring overruns. Measured on the workstation, host-level and without container limits (2026-12-06): with 125 µs periods at 48 kHz (8000 packets a second) beside 24 busy threads on 16 cores, three of four runs of the write-stall case lost 2.6–4.1 s of 8 s while its producer never fell a 10 ms tick behind (the test names the producer's lateness when it fails); beside 6 busy threads none lost anything. ADR-0020 gives the Recorder a CPU cap (`cpu_limit` 1.0), not precedence over the other containers, and on the station that cap can throttle FFmpeg's reader itself: a cgroup that has used its quota waits for the next 100 ms period, which the ring carries only while it is rare. `tests/integration/test_write_stall.py` runs the Recorder's own output arguments against a 5 s stall at 48 kHz (1 ms and 125 µs periods) and at 384 kHz with the station's 1 ms periods and 0.341 s ring, checks that the raw segments hold exactly the bytes produced, and runs the same stall without packets and queues, which must drop audio.

*   **Memory.** The queues take memory only while they fill: about 1 MB per second of stall for a 384 kHz Recorder (Raw and Processed together) and 0.33 MB per second for a 48 kHz one, so about 20 MB and 7 MB when full (measured: +18.8 MB and +6.2 MB after 19 s). Each microphone has its own Recorder container and limit. A 384 kHz Recorder at rest takes about 66 MB in its cgroup (Python and FFmpeg, mock source, measured 2026-12-06), so with full queues about 86 MB against the Recorder's memory limit ([ADR-0020 §2.1](../../docs/adr/0020-resource-limits-qos.md)): about 170 MB to spare under a limit of 256m.

*   **Sample formats.** The Raw queue holds the capture format: S24 and S32 take 1.5 and 2 times the S16 share. A 384 kHz Recorder then holds about 25 and 33 MB with full queues (Processed stays S16 at 48 kHz), still far under the limit (ADR-0020 §2.1).

*   **A stop during a stall.** Until now a stop lost at most what FFmpeg held, about 0.34 s; now the queues hold up to 20 s in memory that the card has not taken. The stop sends SIGINT and waits 5 s for FFmpeg to write the queues out and finalise its segments, then SIGTERM and 3 s more, then kills it (Podman's own stop timeout is 10 s). A card that answers again within those seconds costs nothing; one that does not loses what the queues still hold, up to 20 s.

*   **Segment names after a carried stall.** A segment's start is its file's mtime minus the audio it holds ([Workspace & Path Structure](#workspace--path-structure)). After a stall the queues carried, FFmpeg closes the files late by as long as the queue held, so a segment whose end falls in the stall is named up to 20 s late; the audio is complete. Taking the start from FFmpeg's own timestamps is a follow-up.

*   **With the durable promotion.** The `fsync` per segment ([Power Loss](#power-loss)) runs in the promoter, never in FFmpeg, but on ext4 it adds journal commits that FFmpeg's writes can wait for. Those waits are what the queues carry: a card that stalls the writes for up to 20 s costs no audio, durable promotion or not; a longer stall loses the audio beyond it and is reported as a short segment.
*   **What is proven about the field loss.** On rc.1 (2026-12-06, from 11:52) five segments lost audio, 3.78 s in all (0.390, 0.665, 0.655, 0.982, 1.089 s), each at a latency spike of the card of 427–846 ms per write. The cause is the ALSA reader standing still while the card stalls, and nothing before ALSA: at 15:00, traced on the USB host controller, the read pointer stood, the ring overran 0.35 s later, and the only xHCI errors (10 Missed Service Errors) came 70 ms after the stream restarted, a consequence, not the cause; no other xHCI error in the window. At 14:51 the PCM status, sampled every 100 ms, showed the cause: FFmpeg's read pointer stood still for about 0.98 s, the ring filled, the device went to XRUN at 131445 frames (ring 131072) and restarted with reset pointers; the segment lost 0.982 s. FFmpeg 7.1 logs `ALSA buffer xrun.` at warning level on every failed read (`libavdevice/alsa.c`, `ff_alsa_xrun_recover`), yet rc.1 counted one line for all four: libavutil in the Recorder image collapses consecutive identical lines unless `repeat` is set (checked by calling its log callback); that this hid them is likely, not proven per event. The Recorder's own sign does not depend on FFmpeg's log: `segment.short` is a warning per segment with the seconds missing, measured against the segment's nominal length on FFmpeg's wall-clock grid (from 0.1 s).
*   **What it reports.** `pipeline.alsa_buffer`, read two, four and eight seconds after each start until the device is open (`pipeline.alsa_buffer_unknown` after the third read), gives the period (`period_s`) and ring buffer (`alsa_buffer_s`) the device got and `write_stall_s`, the stall the queue and the ring buffer hold together. Every FFmpeg warning and error is logged as `ffmpeg.warning` or `ffmpeg.error` with its text (at most 10 a minute; the next one names how many were left out). FFmpeg runs with `-loglevel repeat+level+warning`: without `repeat` the ffmpeg tool prints a line that repeats the one before it only once and the rest as "Last message repeated N times", and only when a different line comes; such a line is still counted as N more of its line, and the heartbeat's `recording.ffmpeg` carries the counts of warnings, errors and overruns, the last line and its time, as does the health detail. One warning is not counted: FFmpeg 7.1 prints `Guessed Channel Layout` once per start for an input that gives its channel count but not their layout, as every ALSA device and the mock's WAV file do; the Recorder logs it as `ffmpeg.known_warning` at info level and keeps it out of the counts and the last line. Up to `v0.9.0-rc.2` the Recorder counted it, so a Recorder of those releases starts with `warnings=1` and that line as its last; it says nothing about the recording. A segment shorter than its nominal length by more than 0.1 s is logged as `segment.short` with the seconds missing, and counted per stream in `recording.summary` (`interval_short_segments`, `total_short_segments`, `total_missing_s`) and in the heartbeat's `recording.short_segments`. Not counted: the last segment before a stop, a file of an earlier run, and the two segments around a clock jump (`segment.short_after_clock_jump`).

### Retry Limits

*   Container restart policies (e.g., `restart: on-failure`) apply to prevent infinite restart loops from persistent hardware errors. The exact configuration is managed by the Controller's container specification.

### Independence

*   A Redis outage does **not** stop the recording — heartbeats are silently skipped.
*   A Controller outage does **not** stop running Recorders — they continue independently.

---

### Multi-Instance Operation

*   One Recorder container per USB microphone.
*   Each instance has its own isolated workspace (`recorder/{name}/`).
*   Instances are spawned by the Controller, each with its own profile injection.
*   Activation/deactivation of individual microphones is a **Controller responsibility** (via database / web interface).

---

## 9. References

- [ADR-0009: Zero-Trust Data Sharing](../../docs/adr/0009-zero-trust-data-sharing.md) — Consumer Principle
- [ADR-0011: Audio Recording Strategy](../../docs/adr/0011-audio-recording-strategy.md) — Dual/Triple Stream
- [ADR-0013: Tier 2 Container Management](../../docs/adr/0013-tier2-container-management.md) — no DB access
- [ADR-0016: Hybrid YAML/DB Profile Management](../../docs/adr/0016-hybrid-yaml-db-profiles.md)
- [ADR-0019: Unified Service Infrastructure](../../docs/adr/0019-unified-service-infrastructure.md) — SilvaService lifecycle, heartbeats
- [ADR-0020: Resource Limits & QoS](../../docs/adr/0020-resource-limits-qos.md) — oom_score_adj=-999
- [Microphone Profiles](../../docs/arch/microphone_profiles.md) — Profile format (seed files live with the Controller)
- [Port Allocation](../../docs/arch/port_allocation.md) — Recorder on port 9500
- [Glossary](../../docs/glossary.md) — Dual/Triple Stream Architecture, Recorder definition
- [User Stories — Recorder](../../docs/user_stories/recorder.md) — US-R01 through US-R07
- [ROADMAP.md](../../ROADMAP.md) — roadmap entries
