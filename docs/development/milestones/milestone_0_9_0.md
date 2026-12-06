# Milestone v0.9.0 — Station Data Foundation

> **Target:** v0.9.0 — The schema and database engine the station keeps from v1.0.0 on, and versioned migrations from this release on
>
> **Status:** 🔨 In Progress (audited against `dev` f1266e5f on 2026-12-06: naming, SQLite, migrations up to `0002`, model provenance and species enrichment done, `just ci` green; open: the hardware decisions, the retention of reviewed detections, the deploy unit and `/healthy` of the API, the switch to BirdNET+ V3.0 and its measurement, the release steps. See [Not in `dev`](#not-in-dev-audit-2026-12-06))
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
| **v0.8.1** | Field Hardening (implemented in `dev`, not released) |

---

## Phase 1: Decisions

**Goal:** Every ADR this milestone implements is accepted before its code lands.

### Tasks

- [x] ADR-0033 (naming and global identifiers) accepted
- [x] Accept or reject ADR-0037 (SQLite); on acceptance set ADR-0026 to *Superseded* and carry out the document changes ADR-0037 lists
- [x] ADR-0039: the migration tool (required by ADR-0033 before v1.0.0); it must rebuild tables, as SQLite's `ALTER TABLE` cannot change types or constraints (ADR-0037). Accepted on 2026-12-02; question 4 of its §5 was answered with Phase 4, question 8 stays open
- [x] ADR-0046: permissive analysis models, BirdNET+ V3.0 for birds, bats in the MVP (accepted on 2026-12-02)
- [ ] Reference hardware for v1.0.0 decided (Raspberry Pi 4 or 5, RAM), based on a measurement. The measurement also answers how little is enough: the same board limited to 2 GB and 4 GB of RAM (`mem=` on the kernel command line), and booted from an endurance SD card without the NVMe. Measured since 2026-12-05 on a Raspberry Pi 5, 8 GB, 1 TB NVMe ([hardware](../../hardware.md#measurement-device)): from the NVMe, from an endurance SD card, and five minutes at `mem=2G`. Not measured: 4 GB, a run of hours, BirdNET+ V3.0; not decided
- [ ] ADR-0040: storage classes and the hardware floor, superseding ADR-0015 (SD card allowed for 48 kHz stations, SSD required for ultrasonic recording; the smallest RAM a station runs on). Accepted on 2026-12-05 for the storage classes; it supersedes ADR-0015 only once its §2.6 (SD card, smallest RAM) is decided, which waits on the measurement above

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
- [ ] Before retention is switched on anywhere: decide what happens to a detection whose clip cannot be removed (it stalls the retention) and to reviewed detections (deleted like all others). Each clip path is resolved against its analyzer's own workspace, and a path that leaves it is refused and logged (bug hunt S-03). Built: the path check (`ffd0bf61`); a clip that cannot be removed no longer stalls the retention: its row stays and counts as an error, the rest of the batch is deleted, and a batch of which no clip could be removed ends the cycle ([Processor README](https://github.com/kyellsen/silvasonic/blob/main/services/processor/README.md)). Left: the decision on reviewed detections (`review_state`), which the retention deletes like all others. The retention is off by default (`detection_max_age_days` unset)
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
- [ ] The one-shot step as a unit in `deploy/`, ordered before the database clients (ADR-0039 §5, question 3). No unit yet: `compose.yml` orders the step before every client (`service_completed_successfully`), and the prototype playbook (`deploy/prototype/station.yml`) runs it before it swaps the stacks
- [ ] The API service, web-mock and db-viewer answer `/healthy` themselves: let them report a refused schema version there as the other services do. Not built: the API answers `/healthy` with a plain ok and refuses each request with the 503 problem `database_schema_mismatch`; web-mock and db-viewer answer a plain ok

---

## Phase 5: Analysis Models (ADR-0046)

**Goal:** The schema that freezes with this release already knows which model produced a result, and the bird model is the permissive one.

### Tasks

- [x] Every detection records model, version, SHA-256 of the weights and licence; species and rollups carry the label set they come from (table `analysis_models`; the worker checks its model files against their pinned SHA-256 before it loads them)
- [ ] Species categories from the model's taxonomy instead of comparing the two halves of a label (bug hunt X-09), so non-bird classes and bats get their own group. Built: the category is the taxon group of the class; V3.0 states it per class in its label table, which the worker reads (`labels.py`). Left: BirdNET V2.4 publishes no taxonomy, and its table `taxonomy/birdnet_2_4.csv` holds only the thirteen classes whose label repeats one name; its non-bird species with a common name of their own could be looked up in V3.0's table by scientific name
- [x] Read and record the Acceptable Use Policy of BirdNET+ V3.0 (guidance, no added licence conditions; recorded in ADR-0046 on 2026-12-02)
- [ ] BirdNET worker on BirdNET+ V3.0 on ONNX Runtime, without TensorFlow; V2.4 selectable by a setting. Built in the worker: `onnxruntime` and `soxr` as dependencies; the `model` setting (`birdnet-2.4`, `birdnet-plus-3.0-10k-bnl`; the 12K build pinned but not selectable until it fits the memory limit), followed on the next refresh with the old model released first and loaded again when the new one fails, a failed value not tried again until the setting changes, V2.4 as the fallback at the start; an engine per runtime behind one interface (`engine.py`); resampling 48 kHz to 32 kHz in the worker, the Recorder untouched; the label tables with taxon groups, `record_type` and common names in 36 languages; the range models of V3.0 (the 12K build's by `birdnet_id` in the 14K table, the BNL build's by its own `geo_ix`); all files pinned by SHA-256 in `silvasonic.birdnet.models`, the files from the dataset catalogue (`ZENODO/BIRDNET_PLUS_V3`). Left, with the next image build: the Containerfile installs from `uv.lock` and fetches the V3.0 files against the same pins; the default model moves to V3.0; the worker's memory limit (512 MB in `worker_registry.py`) does not hold the 12K FP32 build, which peaked at 700 MB on x86_64 (BNL FP16: 479 MB, V2.4: 350 MB). The `birdnet` package (1.6.0) brings `pandas`, `pyarrow` and `scipy`, so the worker loads the ONNX file with ONNX Runtime directly, the way ADR-0046 §2 names for that case
- [x] Golden test fixtures for the bird model: reference recordings with expected species and a score tolerance, for every model the setting offers (`tests/system/test_birdnet_real_inference.py`; robin, blackbird and sparrow found by all three, tolerance 0.05)
- [ ] Measure V3.0 against V2.4 on the Raspberry Pi 5 beside a running Recorder (real-time factor, peak memory, CPU) and set the worker's limits from it (ADR-0020). Both V3.0 builds are measured there, also for the second station with 4 GB RAM, and compared on the same recordings; the result sets the default model. Not measured: the device has run V2.4 only (187 to 201 MB), and on f1266e5f the Containerfile still installs `birdnetlib` and the default is `birdnet-2.4`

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
- [ ] Release Checklist (Feature Release)
- [ ] Station: rebuild images; the database is migrated, not recreated (ADR-0039 §2, amended 2026-12-06). Migrated on the measurement device on 2026-12-06: the step wrote its backup at version 1 and reached version 2 in 0.18 s, `ix_recordings_microphone_id` is gone and its successor there, no "database is locked". Because the play skipped stopping the old stack, the old code ran against version 2 for a while and refused it as Phase 4 says (Controller, Processor and BirdNET reported the newer schema; the Recorder recorded on, no audio lost). Left: the start of the new stack on version 2, the first start of a station's stack through the one-shot step

---

## Out of Scope (Deferred)

| Item                                         | Target Version |
| -------------------------------------------- | -------------- |
| Station API on the new schema                | v0.10.0        |
| Fleet server database (TimescaleDB fits there) | post-v1.0.0    |

---

## Not in `dev` (audit 2026-12-06)

What the audit against `dev` f1266e5f found open, whether it blocks the v0.9.0 release, and a recommendation. Moving a task is Kyell's decision.

| Task | Blocks v0.9.0? | Recommendation |
| --- | --- | --- |
| Station on `0002` (Phase 7) | Yes | Migrated on 2026-12-06; the new stack's start on version 2 is the last proof before the tag |
| Release Checklist (Phase 7) | Yes | The release itself, after the station; it also brings §3 in line with the auto-merge workflow ([v0.8.1](milestone_0_8_1.md)) |
| BirdNET+ V3.0 as the default: Containerfile and default (Phase 5) | No | The schema already records the model of every detection, and a new default is a setting value, no migration. Move it with its measurement unless that runs within days |
| V3.0 against V2.4 on the Pi (Phase 5) | No | Measure before the default changes; it also sets the worker's memory limit (512 MB, below the 700 MB of the 12K build). Move with the line above |
| Species categories of V2.4 (Phase 5) | No | Moot once V3.0 is the default, as V3.0 states the group per class; move with the two lines above |
| Reviewed detections and the retention (Phase 3) | No | The retention is off by default and nothing reviews yet; decide with the review in the interface, v0.11.0 |
| The one-shot step as a unit (Phase 4) | No | v0.13.0, where systemd units come (ADR-0042); until then compose and the prototype playbook order it |
| `/healthy` of the API (Phase 4) | No | v0.10.0, with service status in the API (ADR-0041). Drop it for web-mock and db-viewer, which are retired |
| Reference hardware (Phase 1) | No | The schema does not depend on it; decide it with the station image of v0.14.0, after a run of hours and the V3.0 measurement |
| ADR-0040 §2.6, superseding ADR-0015 (Phase 1) | No | Together with the reference hardware; ADR-0015 stands until then |
