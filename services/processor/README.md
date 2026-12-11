# silvasonic-processor

> **Status:** Implemented (since v0.6.0) · **Tier:** 1 (Infrastructure) · **Instances:** Single · **Port:** 9200
>
> 📋 **User Stories:** [processor.md](../../docs/user_stories/processor.md)

**AS-IS:** Background workhorse for data ingestion, metadata indexing, cloud synchronisation, and storage retention management. Bridges the gap between raw audio files on disk and the database. Contains the Janitor — the only component authorized to delete files from the Recorder workspace.
**Target:** Stable infrastructure component running continuously.

---

## 1. The Problem / The Gap

*   **Metadata Gap:** The Recorder writes WAV files to the local disk but has no database access (ADR-0013). Something must scan those files, extract metadata, and register them in the database so analysis workers can find them.
*   **Storage Exhaustion:** A continuously recording device will eventually fill its disk. Without proactive cleanup, the Recorder halts — violating Data Capture Integrity.
*   **Centralized Authority:** File deletion must be the exclusive responsibility of a single, auditable service to prevent race conditions and accidental data loss.

## 2. User Benefit

*   **Automatic Indexing:** Recordings appear in the database (and thus the Web-Interface) within seconds of being written to disk.
*   **Self-Sustaining Device:** The Janitor ensures the device can record indefinitely by cleaning up old data based on configurable thresholds.
*   **Data Safety:** Graduated retention thresholds minimize data loss while guaranteeing the Recorder never stops.

## 3. Core Responsibilities

### Inputs
*   **Filesystem:** Reads newly produced `.wav` and `.flac` files via polling from the Recorder workspace.
*   **Database:** Real-time system configuration updates and metadata.

### Processing
*   **Indexer:** Registers new audio files idempotently. Resolves the workspace directory to the microphone (`microphones.workspace_name` → `recordings.microphone_id`) and extracts metadata. A segment is one row, named by its raw path (`recordings.raw_path` is unique): both streams carry the segment's name and the raw stream is always recorded (ADR-0011). The Recorder promotes the two files independently, so the Indexer registers a segment once both files are there, or the raw file alone in a workspace without processed files (a raw-only microphone). A file that waits more than 30 s for its partner is registered alone, and the partner completes the row when it arrives. `sample_rate_hz` and `channels` are the microphone's native values from the raw file's header; the processed file is the fallback only while the raw file is missing, and the raw file corrects them when it arrives. It remembers which files are indexed and, per stream directory, the directory's modification time. A directory is listed again only when that time changed (a file was promoted or deleted) or a minute has passed; the listing and the header reads run in a worker thread, so a large workspace never blocks the event loop. A poll in which nothing changed costs one `stat` per directory and no query; new files cost one batched existence query. Each new recording commits on its own. A file whose header cannot be read is skipped until the next restart; a database error (`database is locked`, a full disk) ends the cycle, turns the Indexer's health red and leaves the files to the next cycle. A workspace whose microphone is not registered yet is logged once and checked again once a minute. A segment whose name ends in `_unsynced` (clock not synchronised, ADR-0011) is stored with `clock_synced = false`.
*   **Reconciliation Audit:** Heals split-brain states on startup (e.g., handling files blindly deleted during database outages): a row none of whose files remains gets `deleted_at` and `deletion_reason = 'missing'`; a surviving raw or processed file keeps the row. It marks only what it knows is gone: it lists each directory of the rows' files in a worker thread, skips the whole audit if the recordings directory cannot be listed or is empty while recordings are live (a missing mount), leaves the rows of a directory it cannot read alone, and marks nothing if every live row of ten or more would be marked.
*   **Upload Worker:** Sends every file of every recording, as FLAC, to one rclone target, oldest recording first ([ADR-0040](../../docs/adr/0040-storage-classes.md)). It runs while the `cloud_sync` row of the `modules` table is enabled; its tuning (`poll_interval_s`, `bandwidth_limit_bytes_per_s`, `window`, `archive`) is the `sync` settings section. The `window` is `HH:MM` on the wall clock of the station's time zone (`station.timezone`); without one, or with a name that cannot be loaded, it is read in UTC and logged once (`upload_worker.window_in_utc`). On the day the clocks go forward the part of the window in the skipped hour does not happen; on the day they go back the repeated hour is in it twice. The Station API judges the window by the same rule (`silvasonic.core.archive.within_window`). A `sync` section the model refuses stops the upload: no default stands in for a refused field (a broken window is not "always", a broken budget not "none"); the worker logs the fields and reasons without their values (`upload_worker.config_invalid`) and reports `error: config_invalid`. That holds for every bound of the section, `bandwidth_limit_bytes_per_s` at least 1024 among them: a stored value below 1024 stops the upload, unlike the `storage` section, where a refused value costs only its own field. Its health component is optional (`required: false`) in every state: an upload problem never makes the Processor, which also runs the Indexer and the Janitor, unhealthy; the Station API reads the component for `GET /sync` and `sync.failing`.
    *   **What goes up:** both streams a microphone records, raw and processed, each on its own; one microphone's file never stands in for another's.
    *   **Before `cloud_sync` is switched on at a station** (roadmap session's condition, review of 2026-12-05), these are to be fixed or measured: (a) fifty recordings with a missing file, oldest first, fill every batch and block the rest; (b) the target-full markers `"507 "` and `"not enough space"` match too loosely, and a file-specific error that matches blocks the queue without cooldown; (c) `hardware_id` goes into the remote path unslugged, and the path scheme can hardly change after the first archive; (d) done: the Station API raises `sync.budget_ahead` and `sync.budget_exhausted` (ADR-0040 §4); (e) the throughput on the Raspberry Pi, three subprocesses and one SSH connection per file, against about 26,000 files a day for station 1; (f) no microphone is listed in `archive.release_silent` until the bat worker's activity trigger has a guard against dense calling, merged and measured on station recordings: the trigger rule under review could judge a recording full of bats silent, and a silent file is never uploaded.
    *   **Silent files, opt-in:** a microphone whose `hardware_id` is listed in `archive.release_silent` leaves out a raw ultrasonic file (native rate above 48 kHz) once the bat worker finished it (`analysis_state.bats.state = done`) with the activity trigger quiet (`ultrasonic_activity` false) and no detection (`detection_count` 0). Its processed file still goes up. A failed, skipped, missing or unfinished analysis is not silent, and the file goes up. While the `bats` module is on, an opted-in microphone's ultrasonic recording waits, both files, for that analysis until `analysis_wait_h` after its start; past it, it goes up whatever the analysis. Microphones not opted in never wait.
    *   **The budget only reports:** with `budget_bytes`, `budget_start` and `budget_end` set, the bytes uploaded in the period are compared with `budget_bytes × (days since budget_start + 1) / days of the period`. The phase is `none`, `not_started`, `running`, `ahead_of_pace` (with the day the budget runs out at the rate so far), `exhausted` or `ended`; each change is logged once as `upload_worker.budget_phase_changed`, as a warning for the last three, and named in the health message. Nothing is held back or released because of it. The count comes from `uploads` at start and every 10 minutes, and grows with each upload in between.
    *   **Settled:** once every wanted file is uploaded, the recording gets `recordings.uploaded_at`, unless the Indexer added a file to the row while the batch ran; a file added later clears `uploaded_at` again, so a late processed file still goes up; a recording whose only file was released silent has no successful row in `uploads`. Each attempt records its `stream` (`raw`, `processed`); a retry sends only the files not yet uploaded.
    *   **Paths:** `silvasonic/{station}/{profile}-{hardware_id}/{stream}/{YYYY-MM-DD}/{segment}.flac`; a microphone without a profile is filed as `unprofiled-{hardware_id}`. `{station}` is the last 12 hex digits of `station.id` (`0123456789ab`) and nothing else: the name is not in the path, so two stations of the same name never share a folder and a rename does not move the uploads. Without `station.id` (the Controller's seeder writes it once) nothing goes up, and the worker reports `error: no_station_id`. When a legacy WAV recording is encoded to FLAC for upload, the temporary FLAC file waits in `<system temp>/silvasonic-upload` inside the container, never in the Recorder's workspace; source FLAC recordings are uploaded directly without copying.
    *   **Targets:** any rclone remote; the house NAS is reached over SFTP, which the Controller's seeder configures from `SILVASONIC_CLOUD_REMOTE_*` (`TYPE=sftp`, `URL=sftp://host[:port]`) with `shell_type = none`. Every attempt is written to `uploads`. One that never reached the remote (timeout, DNS, connection refused) is marked `"kind": "connection"`, one the target refused for lack of space (quota, full disk, HTTP 507) `"kind": "target_full"`; both end the batch and neither counts against the recording. Five recordings refused in a row end the batch too, and their refusals are re-marked `"kind": "target_failing"` so that none of them counts: OpenSSH's SFTP server reports a full disk only as "Failure". A recording that failed three times for itself is held back for 6 h after its last failure, then tried again.
*   **Janitor:** Enforces retention thresholds by safely deleting files based on disk capacity and synchronization state. It also keeps the database file in bounds: it deletes detections older than a configurable horizon in batches and checkpoints the WAL regularly (ADR-0037).

### Outputs
*   **Database Rows:** Inserts metadata into recordings and uploads ledgers. Deletes detections past the retention horizon; rollups are never touched.
*   **Filesystem:** Safely purges old files from the Recorder workspace.
*   **Cloud Storage:** Uploaded compressed audio files.

## 4. Operational Constraints & Rules

| Aspect           | Value / Rule                                                             |
| ---------------- | ------------------------------------------------------------------------ |
| **Immutable**    | Yes — config via environment variables, restart to reconfigure (ADR-0019)|
| **DB Access**    | Yes — reads/writes metadata, reads dynamic configuration                 |
| **Concurrency**  | Async Event Loop — runs continuous periodic background tasks             |
| **State**        | Stateless (runtime) but explicitly mutates the filesystem                |
| **Privileges**   | Rootless — no hardware access required (ADR-0007)                        |
| **Resources**    | Low — periodic polling and I/O, optimized file operations                |
| **QoS Priority** | `oom_score_adj=300` — Tier 1, above the Recorder (ADR-0020 §2.3) |

> [!IMPORTANT]
> The Processor is **Tier 1 (Infrastructure)** because the Janitor is critical for system survival — without it, the disk fills up and the Recorder halts. Despite being Tier 1, it follows the **Immutable Container** pattern like Tier 2 services (ADR-0019).

> [!WARNING]
> The Processor is the **only** service that mounts the Recorder workspace as `:rw` (for Janitor file deletion). All other consumers mount it `:ro,z` per the Consumer Principle (ADR-0009).

## 5. Configuration & Environment

### Infrastructure (.env / Container Variables)
*(Only list variables/mounts required before the container starts. Never list dynamic DB tuning parameters here).*

| Variable / Mount            | Description                              | Default / Example     |
| --------------------------- | ---------------------------------------- | --------------------- |
| `SILVASONIC_PROCESSOR_PORT` | Health endpoint port                     | `9200`                |
| `SILVASONIC_LOG_DIR`        | Directory for log files                  | `/var/log/silvasonic` |
| `SILVASONIC_RECORDINGS_DIR` | Path to Recorder workspace (Read-Write)  | `/data/recorder`      |
| `SILVASONIC_PROCESSOR_DIR`  | Path to Processor workspace (Read-Write) | `/data/processor`     |

### Application Settings (Dynamic)

> [!NOTE]
> Managed centrally via DB / Pydantic: the `storage` section of the `settings` table (`warning_percent`, `critical_percent`, `emergency_percent`, `cleanup_interval_s`, `cleanup_batch_files`, `index_interval_s`, `detection_max_age_days`, `detection_cleanup_batch_rows`, `wal_checkpoint_interval_s`) and the `sync` section. A stored `storage` value the model refuses costs only its own field, which keeps its value in use, the default at the first load (core's `valid_section`); the Processor logs `processor.settings_invalid` with field names and messages. See [Configuration Architecture](../../docs/adr/0023-configuration-management.md) for factory defaults and developer overrides.

## 6. Technology Stack

*   **Core Logic:** `silvasonic-core` service lifecycle bindings
*   **Audio Metadata:** `soundfile`
*   **Database Driver:** `sqlalchemy` (async), `aiosqlite`
*   **Cloud Transfer:** `soundfile` (libsndfile FLAC encoding for legacy WAV), `rclone` (CLI uploader)

## 7. Out of Scope

*   **Does NOT** record audio (Recorder's job).
*   **Does NOT** analyze audio content for inferences (the job of BirdNET and Bats).
*   **Does NOT** push or assign work to analysis workers (Workers pull tasks via central DB).

## 8. Implementation Details (Domain Specific)

### Janitor Retention Enforcement
The Janitor operates in three escalating modes based on the disk utilization of the workspace's file system, SD card or SSD alike (ADR-0011, ADR-0049):

**Disk use** is a share of the space the services can write, `used / (used + free)` (`silvasonic.core.disk.used_percent`), the measure `df` shows as `Use%` and `GET /storage` reports as `used_percent`. ext4's root reserve (5 % by default) is space no rootless service can write, so it does not count. Until 2026-12-06 the Janitor divided by the total size, reserve included; since then each mode engages earlier, by about the reserve's share of the threshold: on a 5 % reserve Housekeeping starts at 66.5 % of the total size instead of 70 % (3.5 points), Defensive at 76 % instead of 80 %, Panic at 85.5 % instead of 90 %. The thresholds themselves are unchanged. The estimate after a batch and the filesystem fallback's stopping point use the same base. Read the other way round, the same disk shows a higher figure by this measure than by `used / size`: on ext4 with the default 5 % reserve about 3 to 3.5 points near the thresholds. On the measurement device's 125 GB card (2026-12-06, after the update from v0.9.0-rc.1 to v0.9.0-rc.2) the same moment read 68.39 % by the old measure and 71.31 % by the new one: 2.9 points, about 3.6 GB.

1.  **Housekeeping:** The softest tier. Removes files *only* if they are settled (the archive owes nothing more for them: uploaded, or not wanted, ADR-0040) **and** every enabled analyzer is finished with them: its `analysis_state` entry is `done` or `skipped`. An enabled analyzer without an entry has not seen the recording yet, and `failed` is a fault someone fixes before the recording is analysed again: both wait for Defensive. Entries of analyzers that are switched off do not count.
2.  **Defensive:** Engages as disk space grows tighter. Removes files once they are settled. Local analysis success is ignored to prioritize keeping the Recorder alive.
3.  **Panic:** The ultimate failsafe. Removes the oldest files regardless of synchronization or analysis state. Engages when the disk is perilously close to full or when the database connection is offline and blind filesystem operations are required.

**Without an archive** (the `cloud_sync` module off, or on without a target in `sync.remote_type`) nothing will ever be settled, so Housekeeping and Defensive drop the settled condition (Cloud-Sync-Fallback, logged at WARNING once per change: `janitor.cloud_sync_fallback_active` when it starts, `janitor.cloud_sync_fallback_cleared` when it ends; `cloud_sync_fallback` in `janitor.cycle_complete` and `janitor.summary` says it every cycle).

**Cadence.** The Janitor runs in its own task beside the Indexer, every `cleanup_interval_s` (default 60 s) counted from the start of its previous cycle, so a slow Indexer cycle never delays it. Housekeeping deletes up to `cleanup_batch_files` recordings per cycle. Defensive and Panic must free space faster than recording fills it: they go on batch after batch of `cleanup_batch_files`, with a 50 ms pause for other writers between two batches, until the disk is below the Defensive threshold (`critical_percent`), nothing deletable is left, or 30 s have passed. After each batch the Janitor measures the disk again and also estimates the usage from the sizes of the recordings deleted, taking the lower value, so a file system that frees blocks late does not make it delete more than needed. A Panic cycle that falls below `emergency_percent` goes on under Defensive's rules. A batch of which not one recording could be removed ends the cycle.

**Upgrading from v0.9.0-rc.1 or earlier.** The first start on the new measure can find the disk above a threshold it stood below, and the Janitor then deletes once, down to that threshold: at most about the reserve's share of it, 3.5 % of the disk's size on a 5 % reserve (about 8 GB on a 256 GB card).

*   **Without an archive**, Housekeeping deletes `cleanup_batch_files` (50) recordings a minute, the oldest every enabled analyzer is done with first, until the disk is below `warning_percent` (70 % by default) by the new measure.
*   A disk that stood within that share below 80 % or 90 % reaches Defensive or Panic instead. Their batches follow each other without waiting for the next cycle, and they do not wait for the analysis.
*   **To keep the recordings**, set up an archive target before the update (ADR-0040 §2.7): with an archive, Housekeeping and Defensive delete only what the archive holds or does not want. Or copy the recordings off the station first.
*   **On the measurement device's 125 GB card** the change of measure alone was the 3.6 GB above. Housekeeping ran once a minute from 17:45 to 18:06 UTC: 22 cycles, 1,100 recordings, 5.76 GB of raw and processed files, from 73.8 % to 70.0 %, without an error and with no recording deleted before its analysis. It deleted more than the change of measure because the card had also taken 17 minutes of recordings while the Processor was stopped for a measurement, and 1.1 GB of new recordings during the cycles. The card's writes waited up to 1.48 s while it ran; the Recorder lost no audio. Afterwards Housekeeping held 70 % with one cycle of 50 recordings about every five minutes.

When a file is purged by the Janitor, it performs a **Soft Delete** purely on the database side: the file is explicitly unlinked from disk, but its metadata row is preserved with `deleted_at` and `deletion_reason = 'retention'` for historical auditing. Deletions are processed in configurable, throttled batches to prevent disk thrashing.

Per batch the Janitor reads the recordings and their analyzer clips and ends that transaction, removes the files with no transaction open (ADR-0037), and then books the batch in one short transaction: `deleted_at` for every recording whose files are gone, `clip_path = NULL` for every clip removed. A recording whose file cannot be removed stays as it is and counts as an error; the rest of its batch is deleted and booked. Should the booking itself fail, the next cycle finds the same rows, counts the missing files as removed and books them. Every failure is logged with its cause and turns the Janitor's health red with the error named; a database failure skips the cycle, and in Panic mode it falls back to the blind filesystem cleanup.

**Panic filesystem fallback.** When the database cannot free the space in a Panic cycle, the Janitor deletes the oldest finished segments by file mtime instead, raw and processed of one segment together. It runs for one of two reasons, named in `reason` of its log lines and in the Janitor's health (red, `filesystem fallback: <reason>`):

*   `db_unavailable`: the database failed before one recording was deleted (`janitor.db_unavailable_panic_fallback`).
*   `no_deletable_rows`: the database works, its pass ran out of recordings while still under Panic's rules, and the disk, measured again, is still at or above `emergency_percent` (`janitor.no_deletable_rows_panic_fallback`). What fills it is not indexed: the Indexer is behind or stopped, or does not index one workspace. A pass that fell below `emergency_percent` and went on under Defensive's rules never triggers it, because those rules leave unsettled recordings live on purpose.

**Not oldest-first across indexed and unindexed files.** The database pass runs first. When one workspace's unindexed backlog keeps the disk above `emergency_percent`, the Panic pass deletes **every** indexed recording, of every microphone, their whole history down to the segment indexed a minute ago, before the fallback reaches the backlog's older files. Before the fallback existed the backlog was never touched, so this is no regression, but it is not oldest data first.

The fallback deletes batch after batch of `cleanup_batch_files` segments until the disk, measured and estimated from the bytes freed, is below `emergency_percent`, its candidates are used up (its walk keeps the `2 × 20 × cleanup_batch_files` oldest files, at least 20 batches of segments), or its own 30 s budget is spent; the database pass before it had a budget of its own, so such a cycle can take up to a minute. The budget starts once the candidates are chosen and is checked after each batch, so a slow walk of a large tree still deletes the first batch. Should all finished segments together be too few to get below the threshold, the disk is full of something else (database, logs, images): it deletes nothing and logs `janitor.disk_full_not_by_recordings` (CRITICAL), because deleting the newest segments before they are indexed would lose them for nothing. It touches only finished segments, `{workspace}/data/{stream}/*.{flac,wav}` under the recordings directory: the segment the Recorder is writing lies in `{workspace}/.buffer/{stream}/` until the Recorder promotes it atomically to `data/` complete, and a stream directory that resolves outside the recordings directory or a file that is a symlink is skipped. Each deleted file is logged at DEBUG (`janitor.panic_fallback_deleted`, its path below the recordings directory); `janitor.panic_fallback_complete` (WARNING) gives the segments deleted, `bytes_freed`, `rows_booked` and the oldest and newest file deleted. Should the disk have fallen below the threshold by the time the fallback measures, it deletes nothing.

A deleted file can still have a row: every indexed file in `db_unavailable`, and in `no_deletable_rows` a file the Indexer booked between the empty query and the unlink. Right after deleting, the fallback books every row whose raw or processed path it deleted and none of whose files is left on disk, the way the database pass books its own: the recording's analyzer clips are removed and their `clip_path` cleared, and the row gets `deletion_reason = 'retention'`. A row with one file still on disk stays live, and the next Panic pass handles it (an error while the file stays). A row the Indexer commits after that booking, or one whose booking failed, still waits at the head of the upload queue with its file gone until one of the paths below books it. Should that booking fail (`janitor.fallback_booking_failed`, `rows_booked` null; the database is still down), the next Panic pass books the row (a missing file counts as removed); below Panic, Housekeeping and Defensive see it only once it is settled, the analyzers mark it `failed` (`file_missing`), the Upload Worker skips its missing file, and the Reconciliation Audit at the next Processor start books it as `missing`. The fallback does not retry a failed booking itself.

### Janitor Database Maintenance
Every Janitor cycle (`cleanup_interval_s`), whatever the disk usage, the Janitor also looks after the database file (ADR-0037). Both duties are in `silvasonic.processor.database_maintenance`. The checkpoint keeps its own clock: the Janitor's task looks every second whether it is due. A failure in either is logged and never stops the Janitor's loop: the retention tries again in the next cycle, the checkpoint after the next `wal_checkpoint_interval_s`.

**Detection retention.** Unreviewed detections (`review_state = 'unreviewed'`) that started more than `detection_max_age_days` ago are deleted, oldest first. The default is `null`: the retention is off and every detection is kept. `0` means never delete as well; a negative number of days is refused. Reviewed detections (`confirmed` or `rejected`) and their clips are never deleted; only unreviewed rows of `detections` age out, while rollups and recordings stay. Detections of a recording made while the clock was not synchronised (`recordings.clock_synced = 0`, ADR-0011) are never deleted: their `started_at` can lie far in the past although they are new.

SQLite has one writer at a time, so the retention never holds the lock for long:

| Rule | Value |
| --- | --- |
| Rows per batch, each batch one short transaction | `detection_cleanup_batch_rows` (default 500, at most 1000) |
| Pause between two batches, so a waiting writer (BirdNET, the Indexer) gets the lock | 50 ms |
| Batches per Janitor cycle; a backlog is worked off over several cycles | 20 |

With the defaults one cycle deletes at most 10,000 detections. The audio clip of a detection (`{workspace}/{analyzer}/{clip_path}`) is staged in place (atomically renamed) before the short `DELETE ... RETURNING id` transaction with no transaction open, then unlinked once the transaction commits—or restored to its original path if the row was reviewed mid-batch or the delete failed. A clip is only ever touched inside its own analyzer's workspace: the analyzer must be a known one (`ANALYZER_MODULES`) and the path, symlinks followed, must stay below `{workspace}/{analyzer}`; any other stored path is refused and logged (`janitor.detection_clip_outside_workspace`, `janitor.clip_outside_workspace`), and the file it names is left alone. The same rule holds for the clips of recordings the file retention deletes. A detection whose clip cannot be staged stays and is counted as an error, so no clip is left on disk without a row that names it. The detections behind it are still deleted; a batch of which no clip could be staged ends the cycle (`janitor.detection_clips_not_deleted`).

**WAL checkpoint.** Every `wal_checkpoint_interval_s` (default 300, `0` switches it off) and once on the first cycle after start, the Janitor calls `silvasonic.core.database.maintenance.checkpoint_wal`. It runs `wal_checkpoint(PASSIVE)` only: it copies what it can, takes no lock a writer needs and never waits, so no writer ever queues behind it. It does not shrink `silvasonic.db-wal`; once every page is copied, the next writer starts the WAL from its beginning again, so the file stops growing. Pages a reader still needs stay until a later checkpoint. A WAL of 64 MB or more that a checkpoint cannot empty is logged as `janitor.wal_checkpoint_blocked`: some read transaction has been open for a long time.

Deleted detections appear in the Janitor's log summary (`detections_deleted_recent`, `total_detections_deleted`), per ADR-0028.

### Split-Brain Healing
Because the **Panic** mode may blindly unlink files when the database is temporarily unreachable, the Processor always starts with a Reconciliation Audit. This compares the actual files on disk against the database ledger and heals any discrepancies (orphaned rows) before beginning standard polling operations.

## 9. References

*   [ADR-0009: Zero-Trust Data Sharing](../../docs/adr/0009-zero-trust-data-sharing.md) — Consumer Principle
*   [ADR-0011: Audio Recording Strategy](../../docs/adr/0011-audio-recording-strategy.md) — Disk Retention Tiers
*   [ADR-0018: Worker Pull Orchestration](../../docs/adr/0018-worker-pull-orchestration.md) — Worker Self-Service
*   [ADR-0037: SQLite as the Station Database](../../docs/adr/0037-sqlite-station-database.md) — Batched Retention, WAL Checkpoint
*   [User Stories — Processor](../../docs/user_stories/processor.md)
