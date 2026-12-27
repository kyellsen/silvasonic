# silvasonic-recorder

> **Status:** `implemented` (AS-IS: standalone native Rust Recorder binary, systemd/udev/tmpfiles units, status contract, segment journal, and Controller config-file/status-file integration; direct cut-over decided 2026-12-11 with full removal of the superseded Python container Recorder; Pi 5 field soak measurements tracked in [ADR-0051 §4.2](../../docs/adr/0051-rust-recorder-and-flac-first-storage.md)) · **Tier:** 2 (Native systemd template unit `silvasonic-recorder@<id>.service`) · **Network Port:** None (opens zero TCP sockets)

**AS-IS:** The Recorder is the most critical service in the Silvasonic stack. Under [ADR-0042](../../docs/adr/0042-native-units-rust-first.md) and [ADR-0051](../../docs/adr/0051-rust-recorder-and-flac-first-storage.md), the native Rust binary (`crates/silvasonic-recorder/`) is the sole Recorder implementation and runs as a standalone, network-isolated systemd system unit (`deploy/native/systemd/silvasonic-recorder@.service`) activated by udev (`deploy/native/udev/90-silvasonic-recorder.rules`). On every rollout, `deploy/prototype/station.yml` proves this udev start path by triggering a `change` event on each plugged USB capture card, reading `udevadm info` for `SYSTEMD_WANTS` and the `systemd` tag, and failing at the end of the play if udev does not want the unit. It captures audio directly from ALSA USB microphones into a lock-free ring buffer, writes lossless `.flac` (or `.wav`) segments and a daily UTC segment journal, and reports typed status to `<SILVASONIC_RUNTIME_PATH>/<instance_id>/status.json`. The Controller configures it atomically via `<SILVASONIC_DATA_ROOT>/config/recorder/<instance_id>.json` and reads its status file without ever touching Podman or Redis for Recorders. The Recorder never runs inside a container.

**TO-BE:** Complete Stage 1 soak and fault verification on the Raspberry Pi 5 measuring station (boot with device plugged, hot-plug, unplug/replug while recording, idle second microphone, `ExecStopPost=` and `WATCHDOG_USEC` on systemd 257, CPU/RSS measurements for ADR-0051 §3), then transition the remaining station services natively in Stage 2.

---

## 1. Native Rust Recorder (**AS-IS**)

### 1.1 Inputs & Subcommands

Production invocation from `silvasonic-recorder@.service`:

```text
/opt/silvasonic/current/bin/silvasonic-recorder run --instance %i --config ${SILVASONIC_DATA_ROOT}/config/recorder/%i.json
```

All subcommands of `silvasonic-recorder`:

| Subcommand | Purpose |
| --- | --- |
| `run --instance <id> --config <file>` | Main self-waiting capture daemon (polls `<file>` every 2 s on SHA-256 content hash and resolves `device` via sysfs). |
| `check-config --instance <id> <file>` | Runs the exact tolerant `contracts/recorder-config` validation used by `run`; prints one JSON object and exits `0` only if acceptable. |
| `udev-identify [--sysfs-root <dir>] [--devpath <path>]` | Called by `90-silvasonic-recorder.rules` via `IMPORT{program}`; prints `SILVASONIC_DEVICE_ID=<id>` on stdout for valid USB sound cards (`device_identity_vectors.json`) or prints nothing on stdout and names the offending character on stderr when refused. |
| `record-stop --instance <id> [--runtime-path <dir>]` | Called by `ExecStopPost=` to write `state: stopped` from `$SERVICE_RESULT`, `$EXIT_CODE`, and `$EXIT_STATUS` when the main process could not write its own final status for the current `start_count`. |
| `verify (--config <file> \| --format flac\|wav) <path>...` | Strictly checks journal lines in `journal/segments-YYYY-MM-DD.jsonl` and the files they name in the configured format (FLAC via full libFLAC decode + `STREAMINFO.total_samples` + MD5; WAV header vs file size; exact frames, size, SHA-256, `started_at` agreement with the segment name to the second, and timeline consistency within `±2.5 s`). Files in `data/` not named by any journal line are counted in `unjournaled_files` without error. Prints one JSON object and exits `0` only if all checks pass. |
| `--version` / `-V` | Prints the compiled-in version (`SILVASONIC_RELEASE_VERSION`, or `<crate>-dev`) and the dynamically linked `libasound`, `libFLAC`, and `libsoxr` versions without touching any file. |

Configuration rules:

*   **One config file (`contracts/recorder-config`):** Read tolerantly within major version 1 (unknown fields ignored everywhere except inside the closed `device` union); a higher `contract_version`, mismatched `instance_id != --instance`, or missing required field (`output_format` has no default) is rejected.
*   **No database access, no network:** The HTTP health server and Redis client are removed; the process opens zero TCP sockets.
*   **Bad configuration never ends a recording:** While recording, an unreadable or invalid config update leaves recording running on the active revision and reports `reason: "config_rejected"` with `detail`. A valid changed config finalises the open segment and re-initialises in-process (preserving `start_count` and process-lifetime counters) without paying a unit restart delay. Removing the config file finalises the open segment and returns to `standby` (`no_config`).

### 1.2 States, Reasons & Station API Mapping

Status is written atomically from one locked snapshot to `<SILVASONIC_RUNTIME_PATH>/<instance_id>/status.json` (`contracts/service-status`, `RecorderStatus`), alongside `<SILVASONIC_RUNTIME_PATH>/<instance_id>/start_count` (starts since boot). No `watchdog_*` or `oom_score_adj` keys are emitted.

| `recorder.state` | `recorder.reason` | Trigger | Station API (`activity.py`) Mapping |
| --- | --- | --- | --- |
| `standby` | `no_config` | Config file absent; capture device is never opened or probed. | `starting` |
| `standby` | `config_rejected` | Config file unreadable, invalid, higher major version, or mismatched `instance_id` on startup. | `failed` (operator action required) |
| `standby` | `device_missing` | Config valid, configured `device` not present in sysfs (or unplugged while recording after finalising). | `failed` (operator action required) |
| `standby` | `device_busy` | Device present in sysfs but ALSA returned `EBUSY`; retried on the fixed 2 s poll interval without exiting. | `failed` (operator action required) |
| `recording` | `null` | Capturing and promoting segments cleanly. | `recording` |
| `recording` | `config_rejected` | Still recording on the active revision after an updated config file failed validation. | `recording` (with `failure_reason: "config_rejected"`) |
| `stopped` | `signal` | Clean shutdown on `SIGTERM`/`SIGINT` after draining the ring, closing the open segment, and waiting for movers up to the exit deadline. | `failed` (never expires as stale in `heartbeats.py`; excluded from live `clock_synced()`) |
| `stopped` | `stall` | No audio frames arrived from capture for `stall_timeout_s`, or the writer stalled longer than `ring_buffer_s` could hold (or systemd watchdog/timeout kill via `record-stop`). | `failed` (never expires as stale) |
| `stopped` | `capture_failed` | Unrecoverable ALSA capture error while device remained present in sysfs. | `failed` (never expires as stale) |
| `stopped` | `crashed` | Storage/writer failure, internal panic, OOM kill, `SIGKILL`, or other unexpected termination. | `failed` (never expires as stale) |

### 1.3 Exit Codes

Every non-zero exit is a failure; valid configuration reloads and device disconnects stay in-process and never exit.

| Exit Code | Constant | Meaning |
| --- | --- | --- |
| `0` | `EXIT_OK` | Clean termination on `SIGTERM`/`SIGINT`, or successful `check-config` / `udev-identify` / `record-stop` / `verify` / `--version`. |
| `1` | `EXIT_CHECK_FAILED` | Validation or verification failure from `check-config`, `udev-identify`, `record-stop`, or `verify`. |
| `2` | `EXIT_USAGE_OR_INSTALL` | CLI usage error, invalid `--instance`, missing runtime root, or duplicate instance/workspace `flock` already held by another process. |
| `10` | `EXIT_STALL` | Capture stalled for `stall_timeout_s`, or writer stalled longer than `ring_buffer_s` could hold. |
| `11` | `EXIT_CAPTURE_FAILED` | Capture error while the configured device remained present in sysfs (or capture thread missed stop deadline). |
| `12` | `EXIT_WRITE_FAILED` | Storage or segment write/promotion failure (including `ENOSPC`/`EFBIG`/`EIO` or writer missing stop deadline). |
| `13` | `EXIT_INTERNAL` | Internal thread spawn failure or panic. |

### 1.4 `ExecStopPost=` (`record-stop`) Mapping

`silvasonic-recorder record-stop --instance %i` reads `$SERVICE_RESULT`, `$EXIT_CODE`, `$EXIT_STATUS`, and optional `$INVOCATION_ID` from systemd. If `<runtime>/<id>/status.json` already contains `recorder.state == "stopped"` for the current invocation and `start_count`, it exits `0` without overwriting it. Otherwise — including when a new invocation crashes before updating `start_count` — it records `state: "stopped"` using:

| `$SERVICE_RESULT` | `$EXIT_STATUS` | Mapped `recorder.reason` |
| --- | --- | --- |
| `watchdog`, `timeout` | any | `stall` |
| `oom-kill`, `core-dump` | any | `crashed` |
| `signal` | `TERM`, `INT`, `15`, `2` | `signal` |
| `signal` | any other (e.g., `KILL`, `9`, `ABRT`) | `crashed` |
| `success` | any | `signal` |
| `exit-code` | `10` | `stall` |
| `exit-code` | `11` | `capture_failed` |
| `exit-code` | any other | `crashed` |
| any other | any | `crashed` |

### 1.5 Processing, Durability & Supervision

*   **Capture Thread (`capture.rs`):** Direct ALSA capture (`alsa-rs`) with pre-allocated buffers, zero disk/stdout blocking on the audio hot path, XRUN recovery with monotonic frame-loss accounting, and sysfs presence checks.
*   **Lock-Free Ring Buffer (`ring.rs`):** Pre-allocated `rtrb` SPSC ring (configurable `ring_buffer_s`, default `25 s`, range `5..=60 s`) paired with a 4096-slot `GapEvent` queue. If the producer drops while a coalesced gap is pending on a full queue, the coalesced gap is handed lock-free to `SampleConsumer::pop_gap()` or logged (`ring.coalesced_gap_undelivered`) if undelivered.
*   **Writer & DSP Thread (`pipeline.rs`, `dsp.rs`, `ffi_soxr.rs`, `ffi_flac.rs`, `wav.rs`):** Writes native-rate `raw` (zero gain, configured `audio.channels`) and optional 48 kHz 16-bit `processed` (`gain_db` + `libsoxr` `SOXR_HQ`) via direct `libFLAC` (`init_stream` over Rust `File`, writing exact `STREAMINFO.total_samples`, 128-bit MD5, and `SILVASONIC_*` Vorbis tags) or pure-Rust RIFF/WAVE. Exact gap cutting prevents silent splices.
*   **Rate-Tracked Timestamps & Pre-NTP Re-anchor (`clock.rs`, `pipeline.rs`):** `SegmentMetaRegistry` maps actual written frames (`frames / nominal_rate_hz`) to `CLOCK_MONOTONIC` with a per-session second-order delay-locked loop (clamped to `±1,000 ppm`, with time constants, gates, and step limits scaled by `segment_duration_s`) and tracks `CLOCK_REALTIME - CLOCK_MONOTONIC` beside it so crystal drift stays within `±50 ms` after settling (`10 minutes` on `10 s` segments; `max(10 minutes, 10 segments)` on longer segments, verified up to `300 s`; `±100 ms` during initial lock on `10 s` segments; consecutive paper seams within `±20 ms` on `10 s` segments, scaling up to `±2 ms/s` of segment duration on longer segments) while wall-clock steps move `started_at` at the next segment without disturbing the rate estimate. Isolated positive late-delivery outliers are ignored; persistent positive residuals (3+ consecutive segments, e.g. a monotonic NTP slew) and strongly negative residuals after a late segment-0 or post-XRUN anchor engage bounded phase-only pull-in while freezing `rate_offset`, followed by a short phase-only settle before rate updates resume. Audio gaps re-anchor phase, settle it phase-only for eight segments and keep the learned rate; until the rate has settled once in a run, a gap also starts the loop's time-constant schedule over, so an xrun during start-up delays the `clock.rate_estimated` line instead of falsifying it; `REANCHOR_DRIFT_THRESHOLD_S` (`2 s`) remains as the last resort for real wall-clock steps (`>= 2 s`) and devices beyond `±1,000 ppm` (`clock.reanchored`). Once settled — and again whenever the estimate shifts by more than `20 ppm` — the Recorder emits one `clock.rate_estimated` log line (`device`, `ppm`, `frames_per_second`; nothing per segment). Recording never waits for NTP: on a station without an RTC battery after a power cut, segments recorded before `adjtimex(2)` reports a synchronised clock are named with `_unsynced` and logged with `clock_synced: false`. When NTP synchronises during the run (`unsynced → synced`), `SegmentMetaRegistry` logs `clock.reanchored` and attaches the optional `clock_reanchor` object (`run_id`, `at_sequence`, `offset_s`) **once** to that first synchronised segment's journal entry (`segment-journal` v1.1.0), carried on the existing off-capture-path `silva-journal-wr` append path without renaming files or touching capture. `offset_s` is the step of `CLOCK_REALTIME - CLOCK_MONOTONIC` between the two segments, so neither audio lost immediately before `at_sequence` nor a short segment `at_sequence - 1` is folded into the clock shift. Runs that start already synchronised omit `clock_reanchor`. **Known limit:** whenever the `at_sequence` journal line is not appended live — whether because power cuts between promoting the audio file to `data/` and appending its line on `silva-journal-wr`, or because `fsync` fails on `at_sequence` and R5 skips its live journal append — startup journal completion (`journal.rs`) backfills any promoted file from disk metadata without `clock_reanchor` (fail-safe: the run's pre-sync segments stay `unsynced` rather than guessing an offset from whole-second filenames).
*   **Durable Sync-First Promotion & Lossless Orphan Rescue (`durable.rs`, `ffi_flac.rs`):**
    *   Active segments are written to `.buffer/{stream}/{run_id}_{seq:08d}.part.{flac|wav}` with `user.silvasonic.target` xattr set on open. When a segment closes, the writer thread hashes it and hands it immediately to that stream's dedicated persistent workspace-lived mover thread (`silva-mover-{stream}`) and moves on to the next segment without waiting for `fsync`.
    *   Each mover thread drains an unbounded FIFO queue strictly in order (no queue cap, no dropped items, no sync timeout, no leaked helper threads): it calls `fsync` on the file in `.buffer/{stream}/`, renames it into `data/{stream}/` **only** after `fsync` returned success in this process, and then calls `fsync` on `data/{stream}/`. No code path renames an unsynced file into `data/`. Immediately after each segment file's `fsync` succeeds (on `raw`, `processed`, and orphan rescue), the Recorder calls `posix_fadvise(POSIX_FADV_DONTNEED)` on the synced file descriptor before renaming it into `data/`, logging `segment.cache_advice_failed` at most once per run without failing promotion if the advice returns an error. A failed mover or journal-writer thread spawn surfaces `pipeline.internal_error` and exits with `EXIT_INTERNAL` (`13`).
    *   Workspace movers and the workspace's dedicated ordered journal writer thread (`silva-journal-wr`) outlive individual capture sessions across in-process configuration reloads, config removals, and device disconnects/replugs, so a promotion stall never forces an exit during reload or unplug. An active-run set (`ActiveRunSet`) tracks every currently recording or still-queued `run_id` so orphan rescue never touches files belonging to live or queued sessions; parked workspace runtimes release their `.recorder.lock` as soon as their queued movers and rescue drain (or on process exit).
    *   Once all enabled streams of a segment have promoted (and their target directories synced), its journal entry is enqueued non-blocking onto `silva-journal-wr`, which runs daily-journal I/O (`O_APPEND` and inter-run gap lookup) off the writer's lock and off the capture path so blocked journal I/O never stalls `silva-writer` or blocks promotion. Every failed journal append logs an error event (`journal.append_failed`), including during `SIGTERM` exit drains or after reloads.
    *   If `fsync` returns an error — on either the live mover or orphan rescue — the file stays in `.buffer/{stream}/`, the error is logged (`segment.sync_failed` or `workspace.orphan_rescue_io_error`), `meta.recording.failed_syncs` increments, the path is recorded in a process-wide failed-sync set, and the process moves on without syncing that file again (including across device unplug/replug, config remove/restore, or workspace switches). The failed segment receives no journal line in this run and does not block later segments' journal lines; at the next process start, orphan rescue promotes it and journal completion fills in its journal line.
    *   **Known limit:** After a failed `fsync`, the kernel may report success for a later `fsync` on the same file, so such a file is judged at the next start by decoding what the kernel returns; a storage medium or card that produces such errors is reported by `meta.recording.failed_syncs`.
    *   Status snapshots atomically carry `meta.recording.awaiting_promotion` (distinct closed segments queued or syncing and not yet promoted across all enabled streams), `meta.recording.oldest_awaiting_promotion_s` (age in seconds of the oldest waiting segment, or `null`), and `meta.recording.failed_syncs` (monotonic count since process start), all read from the same locked snapshot as the rest of `status.json`.
    *   Orphan rescue at workspace entry is the one way leftover files in `.buffer/{raw,processed}/` reach `data/`: it runs once per workspace entry off the capture path on a low-priority (`nice +10`) background thread (`silva-rescue`) launched only after capture delivers frames and the first `WATCHDOG=1` ping is sent. It handles files whose `run_id` is not in the workspace's active-run set and whose path is not in the process's failed-sync set (plus files without a parsable name), removes stale `.rescue_<other_run_id>_*.flac.tmp` scratch files from inactive runs, and never touches files or scratch files belonging to any running or queued `run_id`. Only confirmed 0-byte files and inactive-run scratch files are deleted. Valid FLACs are promoted directly; unfinished or damaged FLACs are decoded via `FLAC__stream_decoder_init_stream` (checking every libFLAC return value, decoder end state, tail-check seek/read I/O, and `written == planned_frames`) and re-encoded into valid FLACs with exact `STREAMINFO` + MD5, preserving exact sample positions. Rescue distinguishes three outcomes in log level, counters, and Vorbis comment tags: clean cut of an unfinished orphan (`workspace.orphan_rescued`, `SILVASONIC_RESCUED_TAIL=truncated`), interior damage (`workspace.orphan_rescued_damaged`, `SILVASONIC_RESCUED_REPLACED_FRAMES=<frames>`), and audio dropped at the end (`SILVASONIC_RESCUED_DROPPED_TAIL_FRAMES=<frames>|unknown`), plus `SILVASONIC_RESCUED_HEADER_REPAIRED=true` on `STREAMINFO` header mismatch. Every rescued file is synced (file then destination directory) before removing its source orphan; if a prior rescue already promoted identical bytes into `data/{stream}/` and crashed before unlinking its source, rescue confirms destination durability and removes the leftover source without creating a `.collision` or `data/recovered/` duplicate. Distinct target collisions keep unique `.collision` names without overwriting `data/`, read/seek/sync errors remove temporary copies and keep the source in `.buffer/` (`workspace.orphan_rescue_io_error`, `RescueReport.rescue_io_errors`; sync errors also increment `meta.recording.failed_syncs` and record the orphan path in `FailedSyncSet` so the same process does not re-sync it), and genuinely undecodable or unnameable non-empty orphans are preserved in `data/recovered/`. Startup journal completion and inter-run gap lookup scan daily journal tails backward in fixed 64 KiB chunks and stream referenced daily files into compact coalesced sequence-range sets, skipping active/queued runs so startup memory stays flat regardless of prior run length.
*   **Exclusive Instance & Workspace Locks + Off-Capture-Path Recovery (`locks.rs`, `journal.rs`, `durable.rs`):** Holds an exclusive non-blocking `flock` on `<runtime>/<instance_id>/.instance.lock` before modifying runtime state. Capture hardware is opened and prepared (`open_capture`) before acquiring `<workspace>/.recorder.lock`, narrowing `WATCHDOG_USEC`, or entering `recording`; the workspace lock is retained across same-workspace in-process reloads and held across config removal, unplug, or workspace switch until its queued movers and background rescue finish draining (releasing as soon as idle, or on process exit). After capture delivers frames and the first `WATCHDOG=1` ping is sent, the low-priority (`nice +10`) background thread (`silva-rescue`) runs `.buffer/` orphan rescue (flushing rescue counters to `status.json` immediately) and then completes missing journal lines for the run named by the journal's last valid complete line (falling back at most one daily file across UTC midnight if the newest file holds no complete prior-run line) plus any runs whose `.buffer/` orphans that rescue pass just promoted (covering both trailing post-crash segments, middle holes left by a failed `fsync`, and runs that exited before writing any journal line). Unterminated crash tails in daily journal files are trimmed back to the last complete line under the journal lock before any append (O(1) 1-byte check on healthy files). A reload within the same workspace reads no journal and lists no directory; a reload moving to a different workspace runs `silva-rescue` for the new workspace once capture is running, flushes rescue counters to status immediately, and completes its journal.
    *   **Known limit (interrupted rescue before journal completion):** If the process stops or is killed (`SIGTERM` past the exit deadline or `SIGKILL`) after `silva-rescue` has promoted an older unjournaled run's `.buffer/` orphans into `data/` but before journal completion runs — and the newer run has already appended journal lines — those older files remain unjournaled in `data/` on subsequent starts (counted in `verify`'s `unjournaled_files`). No audio is lost; all promoted files stay intact in `data/`.
    *   **Known limit (dual-stream failed-sync orphan rescued after journal completion):** In a dual-stream run, if one stream's `fsync` fails while the peer stream was already promoted into `data/` and journal completion runs before the failed-sync orphan can be rescued (for example on a same-process config remove/restore while that path is skipped, or on a restart while the orphan remains unreadable), completion appends a journal line with the missing stream set to `null`. When a later start rescues that orphan into `data/`, the existing append-only journal line is not rewritten. No audio is lost; both streams stay intact in `data/`.
    *   **Known limit (crash after renaming segment 0 before its journal line):** If a crash occurs in the short window after segment 0 of a new run is renamed into `data/` and before its journal line is appended, nothing remains in `.buffer/` and the journal's last complete line still names an older run, so subsequent starts leave segment 0 unjournaled (counted in `verify`'s `unjournaled_files`). No audio is lost; the file stays intact in `data/`.
*   **Bounded Exit & systemd Watchdog:** `READY=1` is sent as soon as the first standby status is written. `WATCHDOG=1` ticks in `standby` (`health::sd_watchdog_ping_interval`, derived from `WATCHDOG_USEC` or defaulting to 10 s under `WATCHDOG_USEC=60000000`) and while `recording` *only* as captured audio frames advance (`WATCHDOG_USEC = 2 * stall_timeout_s`). Capture stalls end the run with `EXIT_STALL` after `stall_timeout_s`; writer stalls absorbed within `ring_buffer_s` cost no samples and trigger no restart, while a writer blocked longer than what `ring_buffer_s` can still hold ends the run with `EXIT_STALL` without losing already-written segments. Promotion stalls and blocked rescue syncs do not stall or restart the pipeline. On `SIGTERM`, `STOPPING=1` is sent immediately, the open segment is closed and handed to the mover, and one shared `DEFAULT_EXIT_DEADLINE_MS = 35000` (fitting `TimeoutStopSec=45s`) bounds movers, `silva-journal-wr`, and `silva-rescue` together so the process exits cleanly with code `0` by that deadline even if a live or rescue `fsync` is still blocked (leaving unpromoted segments in `.buffer/` for the next start's rescue). Before handing off on in-process reload, config removal, or unplug, `WATCHDOG_USEC=60000000` and `WATCHDOG=1` are restored immediately without waiting for blocked movers. Final `stopped` status uses `/proc/self`-only metrics without calling `statvfs` on the data disk and performs zero directory scans on exit.
*   **Structured Events:** Emits JSON lines to stdout/journald for lifecycle and fault events (never one log line per segment). Inter-run gaps between restarts are logged as `recorder.inter_run_gap` with `lost_s`.

### 1.6 Files Written

```text
<SILVASONIC_RUNTIME_PATH>/<instance_id>/
├── .instance.lock                      # exclusive flock held while this instance runs
├── status.json                         # atomic service-status document (RecorderStatus)
├── start_count                         # atomic boot-scoped process start counter
└── invocation_id                       # last systemd $INVOCATION_ID written by this instance (when set)

<SILVASONIC_DATA_ROOT>/recorder/<workspace_name>/
├── .recorder.lock                      # exclusive flock held while workspace is active
├── journal/
│   └── segments-YYYY-MM-DD.jsonl       # daily UTC NDJSON segment journal (O_APPEND, no extra fsync)
├── data/
│   ├── raw/                            # lossless FLAC (or WAV), native rate, zero gain
│   │   └── YYYY-MM-DDTHH-MM-SSZ_{duration}s_{run_id}_{seq:08d}[_unsynced].flac
│   ├── processed/                      # optional 48 kHz S16, gain + libsoxr
│   └── recovered/                      # non-empty orphans whose name or audio could not be rescued
└── .buffer/
    ├── raw/*.part.{flac,wav}           # active and closed-awaiting-sync segments (never read by Processor)
    └── processed/*.part.{flac,wav}     # active and closed-awaiting-sync segments (never read by Processor)
```

### 1.7 Units, udev & tmpfiles

All native host deployment files live under [`deploy/native/`](../../deploy/native/README.md):

*   `deploy/native/udev/90-silvasonic-recorder.rules`
*   `deploy/native/systemd/silvasonic-recorder@.service`
*   `deploy/native/systemd/silvasonic-capture.slice`
*   `deploy/native/systemd/silvasonic.slice`
*   `deploy/native/tmpfiles/silvasonic.conf`

### 1.8 Final vs Transitional in Stage 1

*   **Final:** The Rust binary and all subcommands (`run`, `check-config`, `udev-identify`, `record-stop`, `verify`, `--version`), the `recorder-config` / `service-status` / `segment-journal` contracts, self-waiting lifecycle, Controller atomic config-file lever and status-file health reading, Station API typed `RecorderStatus` mapping and `stopped` non-staleness rule, udev rule, template unit, tmpfiles entry, and dynamic linking against system `libasound`, `libFLAC`, and `libsoxr`.
*   **Transitional (Stage 1 until Stage 2 retires remaining station containers):**
    *   The Stage 1 installer applies a drop-in overriding `User=`, `Group=`, `ReadWritePaths=`, and `ProtectHome=` so the unit records into the existing workspace as the existing station user while the rest of the stack remains in rootless containers.
    *   `silvasonic.slice` and `silvasonic-capture.slice` exist to give capture `CPUWeight=1000` / `IOWeight=1000` against rootless containers in `user.slice`; Stage 2 revisits slice placement once all services run natively.
    *   Recorder structured JSON logs go directly to `systemd-journald` (`journalctl -u 'silvasonic-recorder@*'`) and are not shown in the Station API log view until Stage 2 migrates all station logs to `systemd-journald` ([ADR-0022](../../docs/adr/0022-live-log-streaming.md), [ADR-0042](../../docs/adr/0042-native-units-rust-first.md)).

---

## 2. Operational Constraints & Rules (**AS-IS**)

| Aspect | Value / Rule |
| --- | --- |
| **Config Model** | Single `contracts/recorder-config` JSON file polled every 2 s; live reload in-process on valid changes; invalid updates keep recording. |
| **DB Access** | **No** — zero database access (ADR-0013, ADR-0042). |
| **Network** | **None** — `PrivateNetwork=yes`, `IPAddressDeny=any`, `RestrictAddressFamilies=AF_UNIX` (only `sd_notify`). |
| **Concurrency** | Dedicated ALSA capture thread (`silva-capture`) + DSP/encoder writer thread (`silva-writer`) joined by a lock-free `rtrb` ring, workspace-lived persistent sync-first mover threads per enabled stream (`silva-mover-{raw,processed}`) and ordered journal writer (`silva-journal-wr`), plus config watcher (`silva-cfgwatch`), status writer (`silva-status`), and off-capture-path low-priority orphan rescue & journal completion thread (`silva-rescue`). |
| **Privileges** | Native systemd unit: non-root `silvasonic` user (Stage 1 drop-in overrides to station user), `SupplementaryGroups=audio`, `DevicePolicy=closed`, `DeviceAllow` (`char-alsa rw`, `/dev/urandom r`), `ProtectSystem=strict`, `CapabilityBoundingSet=`, `NoNewPrivileges=yes`, `MemoryDenyWriteExecute=yes`, `ProtectClock=no` (read-only `adjtimex(2)`), `SystemCallFilter=@system-service @clock`. |
| **Resources** | Protected per [ADR-0020](../../docs/adr/0020-resource-limits-qos.md) and [ADR-0042](../../docs/adr/0042-native-units-rust-first.md): `MemoryLow=64M`, `MemoryHigh=192M`, `MemoryMax=256M`, `CPUWeight=1000`, `IOWeight=1000`, `Nice=-10`. |
| **QoS Priority** | `OOMScoreAdjust=-999` — **Protected**. OOM Killer kills this LAST. |
| **Supervision** | `WatchdogSec=60s` upper bound (narrowed to `2 * stall_timeout_s` while recording), `TimeoutStopSec=45s`, `Restart=always`, `RestartSec=2s`, `RestartSteps=5`, `RestartMaxDelaySec=60s`, `StartLimitIntervalSec=0`. |

---

## 3. Environment Variables (**AS-IS**)

Production units optionally load `/etc/silvasonic/station.env` (`EnvironmentFile=-/etc/silvasonic/station.env`) supplying only `SILVASONIC_DATA_ROOT` and `SILVASONIC_RUNTIME_PATH` (defaulting to `/var/lib/silvasonic` and `/run/silvasonic` when absent). Every other variable is strictly for tests or local development; no environment variable duplicates a `recorder-config` field.

| Variable | Scope | Description | Default |
| --- | --- | --- | --- |
| `SILVASONIC_DATA_ROOT` | Production | Station data root containing `config/recorder/` and `recorder/<workspace_name>/`. | `/var/lib/silvasonic` |
| `SILVASONIC_RUNTIME_PATH` | Production | Volatile runtime directory for `<instance_id>/status.json` and `start_count`. | `/run/silvasonic` |
| `SILVASONIC_DEVELOPMENT_MODE` | Dev / Test | Human-readable console logs when `true`; JSON lines when `false`. | `false` |
| `SILVASONIC_RECORDER_TEST_MOCK_SOURCE` | Test only | Use synthetic mock sine capture source instead of ALSA hardware. | `false` |
| `SILVASONIC_RECORDER_TEST_MOCK_FILE` | Test only | Looped WAV fixture path for mock capture source. | unset |
| `SILVASONIC_RECORDER_TEST_FAST_MOCK` | Test only | Disable real-time pacing in mock source. | `false` |
| `SILVASONIC_RECORDER_TEST_WRITE_DELAY_MS` | Test only | Inject a one-shot write stall on segment 0 promotion (ms). | `0` |
| `SILVASONIC_RECORDER_TEST_SYSFS_ROOT` | Test only | Override `/sys` root for deterministic sysfs and hot-plug tests. | `/sys` |
| `SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS` | Test only | Override 2000 ms config/device poll interval (clamped `50..=60000`). | `2000` |
| `SILVASONIC_RECORDER_TEST_BUSY_FILE` | Test only | Flag file simulating `EBUSY` (`device_busy`) in mock mode. | unset |
| `SILVASONIC_RECORDER_TEST_STALL_FILE` | Test only | Flag file halting mock frame emission to test stall exit `10`. | unset |
| `SILVASONIC_RECORDER_TEST_CAPTURE_ERROR_FILE` | Test only | Flag file injecting a fatal capture error to test exit `11`. | unset |
| `SILVASONIC_RECORDER_TEST_EXIT_DEADLINE_MS` | Test only | Override total exit stop deadline in milliseconds (`100..=120000`). | `35000` |
| `SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS` | Test only | Stop cleanly after capturing N segments in automated tests. | unset |

Additional test-only hooks read directly by `durable::fsync_path` (`SILVASONIC_RECORDER_TEST_SYNC_BLOCK_FILE` and `SILVASONIC_RECORDER_TEST_SYNC_ENTERED_FILE`) allow binary tests to hold file `fsync` deterministically without changing `config.rs`.

---

## 4. Technology Stack (**AS-IS**)

*   **Native Binary (`crates/silvasonic-recorder/`):** Rust (edition 2021, MSRV 1.85), crates `alsa`, `rtrb`, `libc`, `serde`, `serde_json`, `signal-hook`.
*   **Native Shared Libraries (dynamic linking via `pkg-config`):** `libasound`, `libFLAC`, `libsoxr`.
*   **Host Deployment Files:** [`deploy/native/README.md`](../../deploy/native/README.md).

---

## 5. Out of Scope (**AS-IS**)

*   **Does NOT** support I2S microphones for v1.0.0 (USB/ALSA only).
*   **Does NOT** analyze audio (BirdNET, Bats, Processor).
*   **Does NOT** upload files to the cloud (Processor Upload Worker).
*   **Does NOT** access SQLite, talk to D-Bus/systemd, or open network sockets.
*   **Does NOT** manage microphone enrollment or generate config files (Controller).
*   **Does NOT** provide a UI (Web Interface).

---

## 6. References

- [ADR-0009: Zero-Trust Data Sharing](../../docs/adr/0009-zero-trust-data-sharing.md) — Consumer Principle
- [ADR-0011: Audio Recording Strategy](../../docs/adr/0011-audio-recording-strategy.md) — Dual/Triple Stream
- [ADR-0013: Tier 2 Container Management](../../docs/adr/0013-tier2-container-management.md) — No DB access
- [ADR-0020: Resource Limits & QoS](../../docs/adr/0020-resource-limits-qos.md) — Recorder limits & `OOMScoreAdjust=-999`
- [ADR-0041: Service Status and Logs Without Redis](../../docs/adr/0041-service-status-and-logs-without-redis.md) — Atomic `status.json`
- [ADR-0042: Native systemd Units and Rust-First Station Architecture](../../docs/adr/0042-native-units-rust-first.md) — Native Recorder lifecycle & Stage 1/2 rollout
- [ADR-0051: Native Rust Recorder & FLAC-First Storage](../../docs/adr/0051-rust-recorder-and-flac-first-storage.md) — Audio engine & storage format
- [Native Deployment Files](../../deploy/native/README.md) — udev, systemd units, slices, tmpfiles
- [Contracts](../../contracts/README.md) — `recorder-config`, `service-status`, `segment-journal`
- [Glossary](../../docs/glossary.md) — Domain terminology
