# Milestone v0.9.0 — Station Data Foundation

> **Target:** v0.9.0 — The schema and database engine the station keeps from v1.0.0 on, and versioned migrations from this release on
>
> **Status:** ✅ Released as v0.9.0 (first release commit of 2026-12-06; its candidate `v0.9.0-rc.1` lost audio in its station run, and the second candidate, with the Recorder's fix, passed it and carries the final tag, see [Candidates](#candidates) and [Station run](#station-run)). Naming, SQLite, migrations up to `0002`, model provenance and species enrichment are in it; what it left open moved to [later milestones](#moved-to-later-milestones). See the [release notes](#release-notes)
>
> **References:** [ADR-0033](../../adr/0033-unified-naming-and-global-identifiers.md), [ADR-0037](../../adr/0037-sqlite-station-database.md), [ADR-0039](../../adr/0039-schema-migrations.md), [ADR-0046](../../adr/0046-permissive-analysis-models.md), [ADR-0018](../../adr/0018-worker-pull-orchestration.md), [ADR-0030](../../adr/0030-database-resilience.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)
>
> **User Stories:** `n/a` (foundation for [API](../../user_stories/api.md) and [Dashboard](../../user_stories/dashboard.md))

---

## Overview

Everything after this release builds on the station's data: the API (v0.10.0), the interface (v0.11.0) and the update mechanism (v0.14.0). This milestone sets the schema the station keeps: names and identifiers per ADR-0033, the engine per ADR-0037, in the baseline migration `0001`, which is frozen since `0002` (2026-12-06, ADR-0039 §2). Every schema change ships as a versioned migration, because a station in the field cannot be recreated.

A station on the v0.8.0 schema (PostgreSQL) cannot be migrated: it starts v0.9.0 with an empty SQLite database. The recordings on disk are kept and indexed again; detections and upload history are lost. A station built from `dev` since the baseline is migrated, not recreated (Phase 7).

### Prerequisites

| Milestone  | Feature                    |
| ---------- | -------------------------- |
| **v0.8.1** | Field Hardening (shipped inside this release) |

---

## Phase 1: Decisions

**Goal:** Every ADR this milestone implements is accepted before its code lands.

### Tasks

- [x] ADR-0033 (naming and global identifiers) accepted
- [x] Accept or reject ADR-0037 (SQLite); on acceptance set ADR-0026 to *Superseded* and carry out the document changes ADR-0037 lists
- [x] ADR-0039: the migration tool (required by ADR-0033 before v1.0.0); it must rebuild tables, as SQLite's `ALTER TABLE` cannot change types or constraints (ADR-0037). Accepted on 2026-12-02; question 4 of its §5 was answered with Phase 4, question 8 stays open
- [x] ADR-0046: permissive analysis models, BirdNET+ V3.0 for birds, bats in the MVP (accepted on 2026-12-02)
- [ ] Reference hardware for v1.0.0 decided (Raspberry Pi 4 or 5, RAM), based on a measurement. The measurement also answers how little is enough: the same board limited to 2 GB and 4 GB of RAM (`mem=` on the kernel command line), and booted from an endurance SD card without the NVMe. Measured since 2026-12-05 on a Raspberry Pi 5, 8 GB, 1 TB NVMe ([hardware](../../hardware.md#measurement-device)): from the NVMe, from an endurance SD card, and five minutes at `mem=2G`. Not measured: 4 GB, a run of hours, BirdNET+ V3.0; not decided. **What is left moved to [v0.14.0](milestone_0_14_0.md#carried-over-from-v090) with the release**
- [ ] ADR-0040: storage classes and the hardware floor, superseding ADR-0015 (SD card allowed for 48 kHz stations, SSD required for ultrasonic recording; the smallest RAM a station runs on). Accepted on 2026-12-05 for the storage classes; it supersedes ADR-0015 only once its §2.6 (SD card, smallest RAM) is decided, which waits on the measurement above. **What is left moved to [v0.14.0](milestone_0_14_0.md#carried-over-from-v090) with the release**

---

## Phase 2: One Name per Concept (ADR-0033)

**Goal:** A field means the same in the database, the models, the API and the interface.

### Tasks

- [x] Schema, ORM models, services, microphone profiles and tests renamed; UUIDv7 identifiers
- [x] System tests pass after the rename
- [x] Settings schema evolution: how a new or renamed field in `settings` reaches an existing station (decided in ADR-0039 §2; built with Phase 4)

---

## Phase 3: SQLite Station Database (ADR-0037)

**Goal:** One database file in WAL mode instead of a database server.

### Tasks

- [x] `silvasonic.core.database` opens every connection with WAL, `synchronous=NORMAL`, foreign keys and a busy timeout; `STRICT` tables
- [x] BirdNET claims a recording in a short transaction with a lease instead of a row lock held during inference
- [x] Hourly rollups per microphone and species, written with each detection (`detection_rollups`)
- [x] Janitor: batched retention of old detections (off by default), regular passive WAL checkpoint
- [x] Switch history of microphones and modules in the baseline (`switches`, written by triggers, only grows), read through the views `switch_intervals` and `switched_on` (decided 2026-12-05, ADR-0037)
- [x] `species.record_type`: a sound class (engine, voice) is told apart from a species in the baseline; BirdNET V2.4 derives it from the category until V3.0 states it per class
- [x] Decide before the schema freezes whether a rollup row needs more key or columns: decided 2026-12-05, the key gains the recording's clock state and the confidence band in tenths, in the baseline (ADR-0037). A `min_confidence` filter on statistics is answerable in whole tenths; one between two tenths is refused
- [x] Retention and checkpoint follow the clock instead of every Nth Indexer cycle, which can take many seconds on a full disk (the Janitor runs in its own task; bug hunt P-01)
- [ ] Before retention is switched on anywhere: decide what happens to a detection whose clip cannot be removed (it stalls the retention) and to reviewed detections (deleted like all others). Each clip path is resolved against its analyzer's own workspace, and a path that leaves it is refused and logged (bug hunt S-03). Built: the path check (`ffd0bf61`); a clip that cannot be removed no longer stalls the retention: its row stays and counts as an error, the rest of the batch is deleted, and a batch of which no clip could be removed ends the cycle ([Processor README](https://github.com/kyellsen/silvasonic/blob/main/services/processor/README.md)). Left: the decision on reviewed detections (`review_state`), which the retention deletes like all others. The retention is off by default (`detection_max_age_days` unset). **What is left moved to [v0.11.0](milestone_0_11_0.md#carried-over-from-v090) with the release**
- [x] Remove the `database` container, its port and the `POSTGRES_*` variables
- [x] Integration tests run against a temporary database file instead of a TimescaleDB container

---

## Phase 4: Versioned Migrations

**Goal:** A station can be updated without losing data from here on.

### Tasks

- [x] Migration runner integrated per ADR-0039: numbered SQL files, one transaction per run, a one-shot step before the database clients (`database-migrate` in `compose.yml`), a backup with `VACUUM INTO` first
- [x] Baseline migration with named `CHECK` constraints; `schema.sql` becomes a snapshot generated from the migrations. The baseline is frozen since `0002` (2026-12-06, ADR-0039 §2): a schema change of this milestone is a new migration file with its pinned checksum, its fixture `v<NNNN>.sql` and a regenerated `schema.sql`
- [x] A test that upgrades a database at the baseline to the current head: the frozen fixture of every released version, compared row by row
- [x] What a service does with a database version it refuses (ADR-0039 §5, question 4): it stays alive and reports the health component `database_schema`. Built that way; Kyell has not confirmed it
- [x] Run the system tier on images built from this state: `tests/system/test_database_migration_image.py` (the migration files, the fixtures and a table rebuild on the SQLite of the image) and a start of the stack through the one-shot step. The four tests passed at schema version 2 in GitHub run 47615115613 on `dev` f1266e5f (2026-12-06). No test starts the stack through the one-shot step (the smoke tier starts its own containers); a station's first such start is the rollout in Phase 7
- [ ] The one-shot step as a unit in `deploy/`, ordered before the database clients (ADR-0039 §5, question 3). No unit yet: `compose.yml` orders the step before every client (`service_completed_successfully`), and the prototype playbook (`deploy/prototype/station.yml`) runs it before it swaps the stacks. **What is left moved to [v0.13.0](milestone_0_13_0.md#carried-over-from-v090-to-be) with the release**
- [ ] The API service, web-mock and db-viewer answer `/healthy` themselves: let them report a refused schema version there as the other services do. Not built: the API answers `/healthy` with a plain ok and refuses each request with the 503 problem `database_schema_mismatch`; web-mock and db-viewer answer a plain ok. **What is left moved to [v0.10.0](milestone_0_10_0.md#carried-over-from-v090) with the release**

---

## Phase 5: Analysis Models (ADR-0046)

**Goal:** The schema that freezes with this release already knows which model produced a result, and the bird model is the permissive one.

### Tasks

- [x] Every detection records model, version, SHA-256 of the weights and licence; species and rollups carry the label set they come from (table `analysis_models`; the worker checks its model files against their pinned SHA-256 before it loads them)
- [ ] Species categories from the model's taxonomy instead of comparing the two halves of a label (bug hunt X-09), so non-bird classes and bats get their own group. Built: the category is the taxon group of the class; V3.0 states it per class in its label table, which the worker reads (`labels.py`). Left: BirdNET V2.4 publishes no taxonomy, and its table `taxonomy/birdnet_2_4.csv` holds only the thirteen classes whose label repeats one name; its non-bird species with a common name of their own could be looked up in V3.0's table by scientific name. **What is left moved to [v0.15.0](milestone_0_15_0.md#carried-over-from-v090) with the release**
- [x] Read and record the Acceptable Use Policy of BirdNET+ V3.0 (guidance, no added licence conditions; recorded in ADR-0046 on 2026-12-02)
- [ ] BirdNET worker on BirdNET+ V3.0 on ONNX Runtime, without TensorFlow; V2.4 selectable by a setting. Built in the worker: `onnxruntime` and `soxr` as dependencies; the `model` setting (`birdnet-2.4`, `birdnet-plus-3.0-10k-bnl`; the 12K build pinned but not selectable until it fits the memory limit), followed on the next refresh with the old model released first and loaded again when the new one fails, a failed value not tried again until the setting changes, V2.4 as the fallback at the start; an engine per runtime behind one interface (`engine.py`); resampling 48 kHz to 32 kHz in the worker, the Recorder untouched; the label tables with taxon groups, `record_type` and common names in 36 languages; the range models of V3.0 (the 12K build's by `birdnet_id` in the 14K table, the BNL build's by its own `geo_ix`); all files pinned by SHA-256 in `silvasonic.birdnet.models`, the files from the dataset catalogue (`ZENODO/BIRDNET_PLUS_V3`). Left, with the next image build: the Containerfile installs from `uv.lock` and fetches the V3.0 files against the same pins; the default model moves to V3.0; the worker's memory limit (512 MB in `worker_registry.py`) does not hold the 12K FP32 build, which peaked at 700 MB on x86_64 (BNL FP16: 479 MB, V2.4: 350 MB). The `birdnet` package (1.6.0) brings `pandas`, `pyarrow` and `scipy`, so the worker loads the ONNX file with ONNX Runtime directly, the way ADR-0046 §2 names for that case. **What is left moved to [v0.15.0](milestone_0_15_0.md#carried-over-from-v090) with the release**
- [x] Golden test fixtures for the bird model: reference recordings with expected species and a score tolerance, for every model the setting offers (`tests/system/test_birdnet_real_inference.py`; robin, blackbird and sparrow found by all three, tolerance 0.05)
- [ ] Measure V3.0 against V2.4 on the Raspberry Pi 5 beside a running Recorder (real-time factor, peak memory, CPU) and set the worker's limits from it (ADR-0020). Both V3.0 builds are measured there, also for the second station with 4 GB RAM, and compared on the same recordings; the result sets the default model. Not measured: the device has run V2.4 only (187 to 201 MB), and on f1266e5f the Containerfile still installs `birdnetlib` and the default is `birdnet-2.4`. **What is left moved to [v0.15.0](milestone_0_15_0.md#carried-over-from-v090) with the release**

---

## Phase 6: Species Reference Data

**Goal:** Detected species carry a description and image for the interface.

### Tasks

- [x] Wikipedia enrichment into the `species` row
- [x] Run enrichment as its own background task instead of inside the analysis loop, so a station without internet never waits on it
- [x] Store author and licence of each image before the interface shows it
- [x] Back off on every Wikimedia failure, not only on the two summary lookups: a Commons or picture failure, HTTP 429 or 5xx no longer counts as a finished lookup; descriptions already fetched are written first, and the failed label goes to the end of the queue so one title that keeps failing cannot stall the others

---

## Phase 7: Release

### Tasks

- [x] `just ci` passes, including smoke and system tests: GitHub run 47615115613 of "Silvasonic CI" on `dev` f1266e5f, 2026-12-06 (unit 3310, integration 1048, system 54 passed, then smoke and e2e); before it the local gate runs 16 to 20
- [x] ~~Repeat the v0.8.1 measurement on the same hardware with the same script: SQLite against PostgreSQL, RAM per container, fsync load on the SD card~~ — outdated: there was no v0.8.1 measurement and no PostgreSQL station is left to compare against. The runs of 2026-12-05 already ran SQLite and give RAM per container and the SD card's writes and flushes ([hardware](../../hardware.md#runs-from-an-sd-card)); a run of hours is part of the V3.0 measurement in Phase 5
- [x] Release Checklist (Feature Release): the gates and what each showed are in the [release notes](#release-notes); the final tag's message names the CI run and the station run
- [x] Station: rebuild images; the database is migrated, not recreated (ADR-0039 §2, amended 2026-12-06). Done on the measurement device on 2026-12-06 with `dev` f1266e5f: the step wrote its backup at version 1 and reached version 2 in 0.18 s, `ix_recordings_microphone_id` is gone and its successor there, no "database is locked". The play skipped stopping the old stack, so the old code ran against version 2 for a while and refused it as Phase 4 says (Controller, Processor and BirdNET reported the newer schema; the Recorders recorded on, no audio lost). After a stop and a start the new stack runs on version 2 through the one-shot step: every service healthy on the new images, both Recorders recording again after 15 to 17 s, and the Processor indexed the 108 recordings the old stack had left within a second. The play now reads from the station whether the stack must stop, not from its own push (`deploy/prototype/station.yml`)

---

## Out of Scope (Deferred)

| Item                                         | Target Version |
| -------------------------------------------- | -------------- |
| Station API on the new schema                | v0.10.0        |
| Fleet server database (TimescaleDB fits there) | post-v1.0.0    |

---

## Moved to Later Milestones

What the audit against `dev` f1266e5f (2026-12-06) found open and the release did not need. Each task is carried by the milestone named here, under "Carried over from v0.9.0".

| Task | Moved to | Why it did not block |
| --- | --- | --- |
| BirdNET+ V3.0 as the default: Containerfile and default model (Phase 5) | [v0.15.0](milestone_0_15_0.md#carried-over-from-v090) | The schema records the model of every detection, and a new default is a setting value, no migration |
| V3.0 against V2.4 on the station, and the worker's limits from it (Phase 5) | [v0.15.0](milestone_0_15_0.md#carried-over-from-v090) | Measured before the default changes, in the same run as the bat worker |
| Species categories of V2.4 (Phase 5) | [v0.15.0](milestone_0_15_0.md#carried-over-from-v090) | Moot once V3.0 is the default, which states the group per class |
| Reviewed detections and the retention (Phase 3) | [v0.11.0](milestone_0_11_0.md#carried-over-from-v090) | The retention is off by default and nothing reviews yet; decided with the review in the interface |
| `/healthy` of the API reports a refused schema version (Phase 4) | [v0.10.0](milestone_0_10_0.md#carried-over-from-v090) | The API refuses each request with `database_schema_mismatch`; dropped for web-mock and db-viewer, which are retired |
| Gate check of version and ROADMAP status (from v0.8.1) | [v0.10.0](milestone_0_10_0.md#carried-over-from-v090) | They agree since this release; the check keeps them so |
| The one-shot migration step as a unit (Phase 4) | [v0.13.0](milestone_0_13_0.md#carried-over-from-v090-to-be) | Compose and the prototype playbook order the step before every database client |
| Reference hardware for v1.0.0 (Phase 1) | [v0.14.0](milestone_0_14_0.md#carried-over-from-v090) | The schema does not depend on it; decided with the station image, after a run of hours |
| ADR-0040 §2.6, superseding ADR-0015 (Phase 1) | [v0.14.0](milestone_0_14_0.md#carried-over-from-v090) | Together with the reference hardware; ADR-0015 stands until then |

---

## Release Notes

> **AS-IS:** the state of the third release commit of v0.9.0, 2026-12-06 (`802ee917`), the commit of the candidate `v0.9.0-rc.2` and of the final tag `v0.9.0`. The station run and what it showed were added afterwards on `dev`; the tagged tree does not hold them.

v0.9.0 is the first tag since v0.8.0 (2026-04-12). It carries the fixes of [v0.8.1](milestone_0_8_1.md) and this milestone, and beside them work of later milestones that is in the tree but not finished.

### Candidates

- **`v0.9.0-rc.1`** (commit `c03e747f`) failed its station run. On the measurement device, running from an SD card with one ultrasonic microphone at 384 kHz, three of the four criteria of the [Release Checklist](../release_checklist.md) §4 were met: the database stood at schema version 2, every service was healthy and no container restarted, no service logged a locked database, and the analysis kept up with the recordings. The third was not: in about three hours (11:52 to 15:01 UTC) five segments lost audio, 3.78 s in all (0.390, 0.665, 0.655, 0.982 and 1.089 s), each while the card stalled its writes, with 427 to 846 ms per write in the worst second.
    - The cause, measured on the device: while a write hung, FFmpeg stopped reading the microphone; the ALSA ring buffer, 0.341 s at 384 kHz, overran, and the device restarted with the ring's content discarded. The loss is the whole time the reader stood still. The PCM status, sampled every 100 ms, showed the read pointer standing and the overrun; a trace of the USB host controller showed no error before it.
    - The Recorder did not notice: FFmpeg prints a line that repeats the one before it only once, and the Recorder logged FFmpeg's lines at debug level.
- The second release commit (`932603d8`) got no tag. Its CI run (47670308705) failed in four cases of the Recorder's write-stall test: they read packets smaller than the FFmpeg 6.1 of the CI runner accepts, which the FFmpeg 7.1 of the Recorder image and the workstation's read, so the local gate had passed. The test now skips such a case with the limit in its reason and has a case every FFmpeg runs. The Recorder itself is the same in both commits.
- **`v0.9.0-rc.2`** is the third release commit. It passed its [station run](#station-run), and the final tag `v0.9.0` is set on it.
    - Its Recorder regroups the input into packets of 10 ms and queues up to 20 s of them in memory before each output, so the reader goes on while a write hangs; it logs and counts every FFmpeg warning and error, and reports a segment that comes out short ([Recorder: Input Buffer](https://github.com/kyellsen/silvasonic/blob/main/services/recorder/README.md#input-buffer)).
    - What is shown: a stall of 5 s costs no sample in the integration tests, and 19 s were lossless with the FFmpeg of the Recorder image, both on the workstation. On the station, before the run, 14 forced write stalls of 1 to 19 s lost no audio; the first candidate had lost 37.2 s in 12 stalls of 1 to 5 s.
    - Known with it: a segment whose end falls in a stall the queues carried is named up to 20 s late, and a stop during a stall can lose what the queues still hold.
    - Beside the fix the candidate holds what `dev` gained since the first: more of the Station API and the Station app, the stages Test Tiers and Release Consistency in the gate, and a system test that runs the migration step as the playbook does. A station on `v0.9.0-rc.1` has nothing to migrate.

### Station run

`v0.9.0-rc.2` ran on the measurement device on 2026-12-06 from 17:45:15 to 19:47:22 UTC, 2.04 h: a Raspberry Pi 5 on an SD card of 125 GB with one ultrasonic microphone at 384 kHz, rolled out by the candidate's tag with a stop gap of about 27 s. It met the four criteria of the [Release Checklist](../release_checklist.md) §4; the message of the tag `v0.9.0` carries the same figures.

- **Migration:** the database stood at schema version 2 with nothing pending, so the step had nothing to migrate and wrote no backup.
- **Services:** nine containers on the candidate's images, none restarted, health checks and heartbeats in order.
- **Recorder:** one run, 732 raw and 732 processed segments, none short, no XRUN, no FFmpeg error and no overrun. No audio was lost outside the stop gap, while single writes to the card waited up to 1.48 s.
- **Analysis:** the backlog was 0 at the start and at the end, and no service logged a locked database.

What the run showed beside the criteria:

- **The Janitor after the upgrade.** Disk use is measured as `used / (used + free)` since this candidate, which reads about 3 points higher on ext4's default reserve. The first start found the card at 73.8 % and Housekeeping deleted for 21 minutes, one pass a minute: 22 passes, 1,100 recordings, 5.8 GB, the oldest fully analysed first. 2.9 points of the drop came from the measure; the rest was recording made while the Processor had stood for a measurement before the run.
- **The CPU limit of Tier 2 containers is not in force.** The Recorder's and BirdNET's `cpu.max` read `max` on the station: the Controller passes a CPU quota without a period, and the station's Podman 5.4 with crun 1.21 drops it. A container started there with `--cpus 1`, which passes both, read `100000 100000`. Memory limits and the OOM order are in force. The Recorder used 4 % of one core and BirdNET 8 %, so nothing was starved in this run.
- **Port 8443 of the Gateway gave no answer on the station;** port 8080 answered behind the login. Not followed up yet.
- **For about 45 s (18:48:31 to 18:49:16 UTC) the station could not be reached over the network.** Recording and analysis went on; the cause lies on the network path and is not established.
- **A health-check timer without its container went on failing** until it was stopped by hand. It came from a measurement before the rollout, which had started the Controller inside a transient unit and ended that unit; the playbook stopped the timers of every container it replaced.

### What a station does with v0.9.0

- Records every microphone in two streams, indexes the segments and analyses them with BirdNET V2.4; the Janitor frees space in three stages.
- Keeps its state in one SQLite file. A schema change arrives as a numbered migration that runs before any service starts, after a backup of the file; a service that meets a schema version it does not know stays alive and reports it.
- Names every detection's model, version, checksum and licence.
- Serves the read side of the Station API and the Station app behind the Gateway's login: overview, detections, species, timeline with spectrograms, station status, storage, uploads and logs.
- Is rolled out by the prototype playbook ([deploy/prototype](https://github.com/kyellsen/silvasonic/blob/main/deploy/prototype/README.md)), by a tag or a commit. The playbook stops the stack only when the station does not run that ref, and installs a user unit that starts the stack when the station boots; Quadlets and a supervisor follow with [v0.13.0](milestone_0_13_0.md).

### Upgrading

- A station on v0.8.0 (PostgreSQL) cannot be migrated. It starts v0.9.0 with an empty database; the recordings on disk are kept and indexed again, detections and upload history are lost.
- A station built from `dev` since the baseline `0001` is migrated in place.

### In the tree, not finished

- **Station API** ([v0.10.0](milestone_0_10_0.md)): 45 of the contract's 94 operations. There is no login of its own: the Gateway's basic auth guards every path, and the seeded `admin` user with a default password has no consumer yet. Its nine writes are off unless `SILVASONIC_API_WRITES_ENABLED` is set.
- **Station app** ([v0.11.0](milestone_0_11_0.md)): it plays recordings and clips against the built stack in the gate and in CI, not yet on a deployed station. Of the settings only the station's name, location and time zone can be changed, where writes are on. `web-mock` and `db-viewer` are still part of the stack.
- **Bats** ([v0.15.0](milestone_0_15_0.md)): the worker is in the image and its module is seeded switched off. It stays off: its trigger fires in a quiet room, and clips have no budget yet.
- **Fleet** ([Fleet Stage 1](milestone_fleet_stage_1.md)): fleet server, Fleet-Agent and the Console's list of stations. No server is deployed; ADR-0047 was accepted on 2026-12-06.
- **BirdNET+ V3.0**: built into the worker and selectable by a setting on a development machine; the image still installs V2.4 only.

### Known gaps

- In Panic the Janitor deletes by the database. Files that were never indexed are not freed while any microphone still delivers rows; a fix is under review.
- Cloud Sync is off by default, and no archive target is connected on the measurement device.
- Redis is still the channel for heartbeats, logs and the nudge (ADR-0041, accepted in two stages on 2026-12-06, is not built yet).
- Without an archive target a station holds its storage at the Housekeeping threshold of 70 % and deletes the oldest analysed recordings as new ones arrive.
- The CPU limit of a Recorder or an analysis worker is not in force on a station with Podman 5.4 ([Station run](#station-run)); the fix is in work on `dev`.

### Gates of the Release Checklist

The gates of a feature release ([Release Checklist](../release_checklist.md) §0), checked on 2026-12-06 by a read of the tree that was independent of the sessions that wrote it, and by the gate runs.

| Gate | Result |
| --- | --- |
| Changed-path test audit | Done by area over the 699 commits since v0.8.0: every area has tests in the tiers its code needs. Three notes: the ORM model `weather.py` has no runtime user and no check against `schema.sql`; no test or CI step validates `deploy/fleet/` (compose file, Caddyfile); the app's shell state is reached only by the Playwright suite |
| No new test anti-patterns | A sample of the twelve test files that grew most is clean, but for a mocked database session in one integration test (`services/controller/tests/integration/test_podman_hang.py`) and the placeholder in `tests/e2e/` |
| Critical path verification | Migrations, the Janitor's stages, the Recorder's promotion and watchdog, the Controller's reconciliation, the workers' claims, uploads, the API's write switch, the fleet server's intake and admin listener, and the resource limits each have named tests. Two notes: no test reads the limits from a running container, and the compose template for BirdNET states other limits than the Controller's registry, which is the one in use |
| Smoke tests | Every service of the release has one; those of `bats`, the fleet server and the Fleet-Agent were added for this release |
| `just ci` | Passed in the local gate, together with the web gate and the Playwright suite in its container: for the first candidate on the tree of its release commit, for the second on the tree this commit adds its notes to (gate run 36 of 2026-12-06): unit 3890, integration 1314, system 58, smoke 35, the stack specs 8 of 8, the web gate's 274 unit tests and 292 Playwright tests, and the check stages under the Python 3.12 of the CI runner. On GitHub the release commit passed run 47674444494 of "Silvasonic CI" (unit 3890, integration 1306, system 58, smoke 35, e2e 1) and the arm64 image build 47674444652 |
| Station run | `v0.9.0-rc.1` failed it ([Candidates](#candidates)); `v0.9.0-rc.2` passed it ([Station run](#station-run)). Before the first candidate, `dev` f1266e5f ran on the measurement device (Phase 7) |
| Hardware tests (recommended) | Not run for this release |

Beyond the gates, at the first candidate: the Playwright suite ran in no CI job, and nothing enforced that a test carries exactly one tier marker matching its directory. Since then the suite's stack specs run in the gate and in CI, the stage Test Tiers enforces the marker, and the gate validates the Compose file and the Caddyfile of `deploy/fleet/`. Every change merged since the first candidate passed a review independent of the session that wrote it and a local gate run before its merge.
