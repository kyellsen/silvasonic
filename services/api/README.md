# silvasonic-api

> **Status:** Partial (since v0.10.0) · **Tier:** 1 · **Instances:** Single · **Port:** 8000
>
> 📋 **User Stories:** [api.md](../../docs/user_stories/api.md)

**AS-IS:** Serves a mostly read-only slice of the [Station API contract](../../docs/api/index.md) under `/api/v1`: meta, station identity and live status, microphones with their recording state, recordings, detections and their export as a CSV or NDJSON file, species, statistics with recording coverage, storage and upload state, the modules with their switch and state, as JSON read from the station database and the services' heartbeats; and the media behind them — recordings' audio, detection clips and species pictures from the workspaces, read-only, and spectrograms rendered from the audio. One write — switching a module — and only while `SILVASONIC_API_WRITES_ENABLED` is on; no event streams, no sign-in.
**Target:** The whole contract of [ADR-0032](../../docs/adr/0032-api-first-station-contract.md): writes to desired state, media, Server-Sent Events, and authentication with roles ([ADR-0034](../../docs/adr/0034-authentication-and-authorization.md)). Milestone: [v0.10.0](../../docs/development/milestones/milestone_0_10_0.md).

> [!WARNING]
> **AS-IS (temporary): no authentication of its own.** The API publishes its port only on `SILVASONIC_INTERNAL_BIND_ADDRESS` (default `127.0.0.1`) and is reached from the network only through the Gateway, behind the Gateway's basic auth like every other web route. This holds until ADR-0034 is implemented; do not expose the port otherwise.

---

## 1. The Problem / The Gap

*   Every interface so far read the database, Redis and the filesystem directly, and broke when they changed.
*   A dashboard, a fleet server or a script had no stable way to read a station.

## 2. User Benefit

*   One address answers the questions about the station's data, for people and programs alike, in the domain terms of the contract (recording, detection, species, microphone), never tables or paths.
*   The dashboard (v0.11.0) can be built against the contract while the core behind it changes.

## 3. Core Responsibilities

### Inputs

*   HTTP requests under `/api/v1`, routed by the Gateway (`/api/`).
*   The station database, read-only (SQLite, ADR-0037); a second, writable engine only for write routes while writes are enabled.
*   The services' heartbeats (ADR-0019), read from Redis behind the narrow `StatusSource` interface (`heartbeats.py`), which ADR-0041 would swap for files.
*   The Recorder workspace, read-only: its disk usage, and the recordings' audio.
*   The Analysis Worker workspaces (`birdnet`, `bats`), read-only: detection clips and species pictures, each in the workspace of the analyzer that stored it.
*   The station computer's CPU, memory, temperature and uptime (`/proc`, `/sys/class/thermal`, via `psutil`).

### Processing

*   Translates rows into the resources of the contract; storage paths become URLs.
*   Computes the defined aggregations: species statistics, summary, detection timeline, heatmap and confidence histogram (from the hourly rollups), recording coverage, storage forecast.
*   Judges the live status: each microphone's recording state, each component's state and the station's overall `ok` / `degraded` / `error`, and the active alerts derived from it.
*   Answers every error as an RFC 9457 problem document with a stable `code`; every response carries `X-Request-Id`.

### Outputs

*   JSON responses, detection exports (`text/csv`, `application/x-ndjson`) streamed in chunks, media files (`audio/wav`, `image/*`) streamed as they are stored, and greyscale spectrograms (`image/png`) rendered in memory. Nothing is written: not to the database, not to Redis beyond the service's own heartbeat, not to disk.

## 4. Operational Constraints & Rules

| Aspect           | Value / Rule                                                                 |
| ---------------- | ---------------------------------------------------------------------------- |
| **Immutable**    | Yes (configured by environment; settings rows are read per request)          |
| **DB Access**    | Read-Only (`query_only`, lock-free WAL snapshots)                            |
| **Concurrency**  | Event Loop (FastAPI / Uvicorn)                                               |
| **State**        | Stateless                                                                    |
| **Privileges**   | Rootless; no Podman socket, no device access                                 |
| **Resources**    | Low                                                                          |
| **QoS Priority** | `oom_score_adj=300` — Tier 1, above the Recorder (ADR-0020 §2.3); recording never depends on the API |

## 5. Configuration & Environment

### Infrastructure (.env / Container Variables)

| Variable / Mount                                 | Description                                                    | Default / Example              |
| ------------------------------------------------ | -------------------------------------------------------------- | ------------------------------ |
| `SILVASONIC_API_PORT`                            | Host port; `compose.yml` pins the container port to `8000`     | `8000`                         |
| `SILVASONIC_DB_PATH`                             | Station database file (SQLite)                                 | `/data/database/silvasonic.db` |
| `SILVASONIC_API_STORAGE_PATH`                    | A path on the recordings' filesystem, measured for storage use | `/data/recorder`               |
| `SILVASONIC_API_RECORDINGS_PATH`                 | Recorder workspace; recordings' paths are relative to it       | `/data/recorder`               |
| `SILVASONIC_API_ANALYZER_WORKSPACES_PATH`        | Parent of one workspace per analyzer, named after it           | `/data`                        |
| `SILVASONIC_REDIS_URL`                           | Redis for the own heartbeat and for reading everyone's         | `redis://redis:6379/0`         |
| `SILVASONIC_API_STATUS_TIMEOUT_S`                | Longest a read of the heartbeats may take                      | `1.0`                          |
| `SILVASONIC_API_WRITES_ENABLED`                  | Accept changes (`PATCH /modules/{id}`); off until sign-in exists (ADR-0034) | `false`                        |
| `SILVASONIC_API_ANALYSIS_REFRESH_S`              | Seconds the analysis reading (alerts, `pending_count`) is reused | `60.0`                         |
| `SILVASONIC_API_EXPORT_MAX_ROWS`                 | Most detections one export file holds; more is `422 export_too_large` | `250000`              |
| `SILVASONIC_API_EXPORT_DEADLINE_S`               | Seconds one export may stream; a longer one is aborted         | `600.0`                        |
| `SILVASONIC_API_CONTRACT_PATH`                   | The Station API contract (`openapi.yaml`); the image sets it   | `/app/docs/api/openapi.yaml`   |
| `${SILVASONIC_WORKSPACE_PATH}/database`          | Database directory (read-write mount: SQLite keeps its WAL there) | `/data/database`            |
| `${SILVASONIC_WORKSPACE_PATH}/recorder:ro`       | Recorder workspace, read-only (Consumer Principle)             | `/data/recorder`               |
| `${SILVASONIC_WORKSPACE_PATH}/birdnet:ro`        | BirdNET workspace, read-only: clips, species pictures          | `/data/birdnet`                |
| `${SILVASONIC_WORKSPACE_PATH}/bats:ro`           | Bats workspace, read-only: clips, species pictures             | `/data/bats`                   |

### Application Settings (Dynamic)

> [!NOTE]
> Managed centrally via DB / Pydantic. See [Configuration Architecture](../../docs/adr/0023-configuration-management.md) for factory defaults and developer overrides.

## 6. Technology Stack

*   **Framework:** `fastapi` on Uvicorn, with the `ServiceContext` lifespan (ADR-0019) for logging, heartbeat and resource metrics.
*   **Database:** `sqlalchemy` async with `aiosqlite`, through `silvasonic.core.database` (read-only engine).
*   **Spectrograms:** `numpy` (short-time FFT); WAV read with the standard library's `wave`, PNG written with `zlib`.
*   **Shapes:** the response models in `silvasonic.core.schemas.api` (AGENTS.md §8).
*   **Contract tests:** `jsonschema` checks every implemented response against `docs/api/openapi.yaml`.

## 7. Out of Scope

*   **Does NOT** authenticate or authorise (yet; ADR-0034).
*   **Does NOT** write: no desired state, no review of detections, no settings.
*   **Does NOT** transcode media: audio is served as the station stores it (WAV).
*   **Does NOT** keep a metrics history (`GET /station/metrics` stays `planned`): `/station/status` carries the current readings.
*   **Does NOT** start, stop or inspect containers (Controller's job), render HTML or terminate TLS (Gateway's job).
*   **Does NOT** touch audio capture; recording continues when the API is down.

## 8. Implementation Details (Domain Specific)

*   **Which operations exist** is pinned by `tests/unit/test_contract_coverage.py`: adding or removing one fails that test until its list is updated, so the gap to the contract stays visible.
*   **Planned operations** (`contract.py`). The API reads the contract at start and answers every `x-maturity: planned` operation `404 module_unavailable`, as the contract prescribes for a feature the station lacks; a path the contract does not know, or a `core` operation not built yet, stays `404 not_found`. The list is derived, never kept by hand; the image carries the contract at `SILVASONIC_API_CONTRACT_PATH`. An unreadable contract is logged and leaves those requests `not_found`.
*   **Statistics from rollups.** The detection timeline, the heatmap, the confidence histogram and the summary's detection counts read `detection_rollups` (ADR-0037), which survive detection retention. The confidence histogram (`/stats/detections/confidence`) sums the rollups' confidence bands: always ten bands of a tenth, empty ones with 0; it reads the window's rows by the primary key, which starts with the hour, as the heatmap does, and never touches `detections`. The rollups also count per clock state and confidence band in tenths: a `min_confidence` of a whole tenth (0.0 … 0.9) sums the bands from it upward and counts exactly what the same filter finds on `/detections`; the clock state is summed over. A `min_confidence` between two tenths (or 1.0), a `from`/`to` inside an hour and a time zone whose offset is not whole hours are refused with `422` (`not_supported`, `not_on_hour`) instead of approximated. The rollups count detections later rejected in review. Every rollup row names the model that counted it: `analyzer` selects by the model's analyzer (a species row belongs to whichever analyzer reported it first), `model_id` by the model, and where a request's rows come from two models of one analyzer it is refused with `422` on `model_id` rather than added up. Species counts leave sound classes (`record_type: sound_class`) out; detection counts include them. The summary's `category` narrows its detection and species figures to species of those categories — `bird,bat,mammal,amphibian,insect` leaves out sound classes such as engines and speech — and leaves its recording figures as they are; on the timeline, the heatmap and the confidence histogram `category` narrows the counts the same way.
*   **Species statistics from detections.** They need exact times, confidence and the review, so they come from `detections` and cover only the detections retention has kept. The window's figures group the detections in the window (`ix_detections_started_at`); the first detection ever (`first_ever_detected_at`) is asked afterwards for the species of the returned page only (`ix_detections_species_id`), so its cost follows how often those species were heard, not the size of the table.
*   **Recording state** (`activity.py`). The database says what is wanted: a microphone switched off, not enrolled or disconnected is `stopped`, whatever a heartbeat that has not expired yet says. For every other one the Recorder's heartbeat (instance id = `hardware_id`) says what happens: `recording`, `starting`, or `failed` with a `failure_reason` — the watchdog's last failure, the first unhealthy component, `no_heartbeat`, or `no_profile` (the Controller starts no Recorder without one). While the heartbeats cannot be read it is `unknown`, never a guess.
*   **Live status** (`GET /station/status`, `station_status.py`). Components come from the heartbeats; an expected one without a heartbeat is `failed` (`no_heartbeat`). While BirdNET is switched on and the station has no latitude or longitude, its component says `no_location` (BirdNET then considers every species it knows); its state and the overall state stay as they are. The overall state is `error` when microphones are expected and none records, `degraded` when fewer record than expected, the heartbeats are unreadable, no microphone is expected, a component failed, storage is `critical` or worse, or a Recorder reports an unsynchronised clock; `ok` otherwise. Its `alerts` counts are those of `GET /alerts`.
*   **Alerts** (`GET /alerts`, `alerts.py`). Derived on every request from the sources of the live status; the station stores no alerts yet, so every alert is `active` and one that clears disappears — the fleet server keeps the history, and acknowledging (`POST /alerts/{id}/acknowledge`) is `planned` until an alert table with sign-in and roles exists. Codes and severities come from `silvasonic.core.schemas.alerts`, shared with the fleet server: `recording.stalled` (an expected microphone has failed; not while it is `starting` or the heartbeats are unreadable), `storage.warning` / `storage.critical`, `clock.unsynced`, `station.location_missing`, `sync.failing`, `analysis.stalled` (a switched-on analyzer has finished nothing — `done`, `skipped` or `failed` — for 30 minutes while a recording made in the last day, older than that, waits for it: a dead or stuck worker, to be restarted; its switching on and the station's boot count as a start, so a model loading or a backlog after a restart does not raise it, and the newest finish is looked for beside the oldest waiting recording and after it, so a worker draining an old backlog oldest first is seen working), `analysis.lagging` (a switched-on analyzer that is not stalled, but whose oldest recording made since its last switching on — the module's `updated_at` — still waits after 12 h, half of the 24 h the Upload Worker waits for an analysis before it archives without one (`sync.archive.analysis_wait_h`, a constant until that setting is on this branch): a worker that does not keep up, a matter of resource limits or hardware; a backlog from before the switching on does not count), `analysis.failing` (a switched-on analyzer finished at least 20 recordings `failed` in 30 minutes and none `done`; `skipped` counts neither way; recordings made in the last 24 h are searched). The analysis alerts and the status's `analysis.pending_count` come from one reading of the database, taken at most every `SILVASONIC_API_ANALYSIS_REFRESH_S` (60 s): it reads the analysis state of every recording on disk, about 1 s for a month of five microphones and two analyzers on the workstation, which the waiting count alone used to cost on every status request. The id is a UUIDv5 of station, code and subject. `raised_at` is the earliest start the station knows — the newest segment of a stalled microphone, the last change to location or BirdNET's switch, the first failed upload after the last success, the oldest failure of a failing analyzer, the latest of a stalled analyzer's last finish, switching on and the station's boot, the moment the oldest recording waiting for a lagging analyzer passed 12 h — and otherwise the moment this API process first saw the condition, which a restart resets.
*   **Analysis per recording** (`Recording.analysis`, `routes/recordings.py`). One entry per switched-on analyzer: its stored result, `pending` for no entry or a worker's claim (the contract has no `running`), `skipped` / `file_missing` for audio gone before analysis. `activity` is whether the analyzer's activity trigger fired — for `bats` the stored `ultrasonic_activity` of a `done` entry (`BatsAnalysisState`), `null` for an analyzer without a trigger or without a result. `GET /recordings?activity=bats` keeps the recordings with activity, whether or not a species was named and whether or not the analyzer is still switched on. The filter reads the JSON of every recording it passes: a page takes about 7 ms when 0.25 % of the recordings have activity, while a month of five microphones with no activity at all is scanned whole in about 350 ms on the workstation; `from`/`to` bound it.
*   **Recording coverage** (`GET /stats/recordings/coverage`, `coverage.py`). SQLite joins contiguous segments into islands with window functions, so a year returns a few rows per microphone, not one per segment; Python spreads them over local hours or days. `recorded_s` counts what was recorded, deleted audio included. `expected_s` is the time the microphone was enrolled and switched on, connected or not and the station running or not, so a station that was off shows as a gap; per-hour analyses rest on `recorded_s` alone. It begins no earlier than enrollment and ends at unenrollment or switch-off as far as the database records them, which today is not at all: the microphone's *current* enrollment and switch are taken to have held since `first_seen_at` (or its first recording, if earlier), which with auto-enrollment is the enrollment and for a microphone enrolled by hand its first sighting. A pause longer than 2 s is a gap; the newest 2 minutes are not judged. At most a leap year of hourly buckets per request (`422 range_too_large`).
*   **Modules** (`GET /modules`, `GET /modules/{module_id}`, `modules.py`). One per row of `modules`, which the Controller writes for every feature the station can run, so each is `available`; a row of a module this API knows no category for is left out. `state` comes from the components of the live status — an analyzer's worker heartbeat, the Upload Worker's part of the Processor's for `cloud_sync`: `disabled` once a switched-off module has stopped, `starting` for 3 minutes after a switch-on without a heartbeat (then `failed`, `no_heartbeat`), `unknown` while the heartbeats cannot be read. An analyzer's `activity` counts the recordings waiting for it from the cached analysis reading and takes processed, error and average-duration figures from its heartbeat's `meta.analysis`, since the worker started; `cloud_sync`'s holds the archive's `pending_count` and the last successful upload. Switching (`PATCH /modules/{module_id}`) writes `enabled`, and `updated_at` only when `enabled` changes, so a database trigger that stamps on a change agrees with it; the Controller starts or stops the worker and `state` follows.
*   **Writes** (`writes.py`). Off unless `SILVASONIC_API_WRITES_ENABLED` is on — the decision until sign-in with roles exists (ADR-0034): on, writes sit behind the Gateway's single per-installation login (`basic_auth /*`), which the port binding to `127.0.0.1` keeps the only way in. Off, every write answers `403 writes_disabled`, and `GET /info` says `writes_enabled: false` beforehand, so a client shows no control that would not work. Only write routes use the writable engine; a write is one short `BEGIN IMMEDIATE` transaction with SQLite's 5 s busy timeout, after which a locked database answers `503 database_busy` with `Retry-After`. Each change logs one `api.write` line: resource, id, field, old and new value, time.
*   **Upload state** (`GET /sync`, `GET /sync/uploads`, `routes/sync.py`). From the `cloud_sync` module, the `sync` settings, the `uploads` rows and the Upload Worker's health; the target is shown without user name or password when they are stored encrypted, and with an allow-list of plain options only. `target_state` says whether an archive exists (`off`, `no_target`, `set`); only an archive owes anything, so `pending_count` and `pending_bytes` are `null` unless it is `set`, here, in `StationStatus.sync` and for the alert `sync.failing`. `last_connection_error_at` is the newest attempt the Upload Worker marked `"kind": "connection"` (`silvasonic.core.schemas.cloud_sync.CONNECTION_ERROR_KIND`); newer than `last_success_at` means the target is unreachable.
*   **Media** (`media.py`). Files are opened for reading and never locked; the Recorder promotes a segment by renaming it before the Indexer records it, so a served file is complete. A file opened before the response starts is sent whole even if the Janitor deletes it meanwhile. One byte range per request (RFC 9110), which is what audio players ask; a malformed or multiple range gets the whole file, a range past the end a `416` problem. `ETag` and `Cache-Control` (recordings and clips `immutable`, pictures revalidated daily) spare a phone the second download. A stored path that leaves its workspace is refused (`410`). A gone file is `410 media_unavailable`; an entry without media `404`.
*   **Spectrograms** (`GET /recordings/{id}/spectrogram`, `spectrogram.py`). For ultrasound, which the browser cannot draw; `raw` by default. An 8-bit greyscale PNG without palette, axes or text — the client colours it — with time, frequency and level mapped as the contract describes. Each pixel is the loudest value of its cell, so a 2-ms bat call survives a 10-s image. **Bounded:** one rendering at a time in a worker thread, at most two requests waiting up to 5 s, then `503 busy` with `Retry-After`; the file is read in blocks, so memory does not grow with its length; nothing is written to disk; a strong `ETag` and `immutable` let the client keep the image. Measured on the workstation (Core Ultra 9 285H, one thread) for 10 s at 384 kHz: 70 ms and 15 MiB peak at 1200 × 400, 280 ms and 35 MiB at the contract's largest 4000 × 2000; `numpy` adds 8 MiB to the process.
*   **Bandwidth.** A 10-second segment is about 0.96 MB processed (48 kHz) and 7.7 MB raw (384 kHz); a clip about 0.9 MB. The contract offers WAV only; a compressed format is a contract change, not built silently.
*   **Time zone.** `GET /station` gives the station's IANA time zone (`station.timezone`), `null` until it is set. It is the default of every statistic's `timezone` parameter; while it is unset, or names a zone the time zone database does not know, the statistics count in UTC. Every time on the wire stays UTC. The language is English until it becomes a setting.
*   **Names by language** (`localization.py`). `common_name` and `description` follow one chain: the languages of `Accept-Language`, then English, then the scientific name (a description: `null`). A species carries its full dictionaries; a detection only the chosen name (a dictionary of dozens of languages per row would weigh more than the page). Detections and species answer with `Vary: Accept-Language`; they carry no `ETag` yet, so none has to tell languages apart.
*   **Paging** is by cursor (keyset): stable while new rows arrive, cost independent of the page.
*   **Detections export** (`GET /detections/export`, `export.py`). The filters of `GET /detections` (one dependency, `detection_filters`), always oldest first; `lang` names the language of `common_name` for a plain link and wins over `Accept-Language`; CSV columns, quoting and the guard against spreadsheet formulas are in the contract.
    *   **One at a time.** The app holds one export slot; a second export meanwhile is `429 rate_limited` with `Retry-After`. The slot is free again when the transfer ends, also when the client goes away mid-chunk, or any failure before the file starts.
    *   **Deadline.** A transfer may take `SILVASONIC_API_EXPORT_DEADLINE_S` (default 600 s), ten times the estimated minute of a full file on the station. A longer one — a paused download, a client that stops reading, a very slow selection — is aborted: the connection is dropped without the terminating chunk, `api.export_deadline` is logged with the deadline, and the slot is free. Such an export fails and must be narrowed.
    *   **The fence and the count.** In one snapshot the route reads the largest `rowid` of `detections` and counts the matches at or below it, up to `SILVASONIC_API_EXPORT_MAX_ROWS` + 1 (default 250 000): more is `422 export_too_large` before the first byte. The file then streams under the same fence in keyset chunks of 1000 rows, each in its own read transaction, until a chunk is not full. A new detection gets a `rowid` above the fence, so the file holds every detection that matched when the request arrived and was not deleted since; should more than the limit turn up anyway, the connection is dropped and the client sees a failed download, never a short file. Memory holds one chunk, and a slow download holds no WAL snapshot between chunks.
    *   **Two long reads.** The count reads up to the limit plus one joined rows in one snapshot before the first byte; a chunk of a filter that keeps few rows of a long range walks far for its 1000. Both log `database.slow_transaction` past a second.
    *   **The plan.** Without statistics SQLite serves a species, category, analyzer or microphone filter from its own index and sorts every remaining match for each chunk: cheap for few matches, quadratic for many. From 10 000 matches (`TIME_ORDER_MIN_ROWS`) the chunk query marks those filters `likely()` and walks `ix_detections_started_at` in order; below that the planner chooses.
    *   **Measured** through uvicorn on the workstation (Core Ultra 9 285H, one process without CPU limit), 5 M detections over a year, CSV: one species with 2 595 matches in 0.14 s, 15 556 in 0.93 s, 37 750 in 2.0 s; one species in one month (65 636) in 2.8 s; one microphone in one month (205 480 rows, 54 MB) in 9.4 s, first byte after 0.85 s (the count). Throughput 22 000–25 000 rows/s for CSV, about 10 % less for NDJSON. Without the time-order walk the last two took 29 s and 212 s. The count took 0.3–1.5 s. Resident memory stayed at 139 MB (126 MB idle).
    *   **On the station** nothing is measured yet. The API container runs with `cpus: 0.5` and 256 MB (`compose.yml`): half a core of a Raspberry Pi 5, whose core is itself slower than the workstation's, so expect an export to take four to six times as long — a full 250 000-row file about a minute, the count several seconds.
    *   **Spreadsheets.** The CSV is comma-separated UTF-8 without a byte order mark; Excel opens it correctly through its import (*Data › From Text/CSV*, UTF-8, comma), not by a double click on a German system.

## 9. References

*   [Station API contract](../../docs/api/index.md) · [`openapi.yaml`](../../docs/api/openapi.yaml)
*   [ADR-0032](../../docs/adr/0032-api-first-station-contract.md) — API-First Station Contract
*   [ADR-0033](../../docs/adr/0033-unified-naming-and-global-identifiers.md) — Unified Naming and Global Identifiers
*   [ADR-0037](../../docs/adr/0037-sqlite-station-database.md) — SQLite station database
*   [Port Allocation](../../docs/arch/port_allocation.md)
