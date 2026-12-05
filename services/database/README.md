# silvasonic-database

> **Status:** Implemented (SQLite since ADR-0037) · **Tier:** 1 (Infrastructure) · **Engine:** SQLite (WAL mode) · **Instances:** Single file · **Port:** none

**AS-IS:** The station database is one SQLite file, `silvasonic.db`, in the `database/` workspace directory. It has no container and no server process. Every service with database access opens the file directly through `silvasonic.core.database`. The decision and what it gives up are in [ADR-0037](../../docs/adr/0037-sqlite-station-database.md).

---

## 1. The Problem / The Gap

*   **State Persistence:** Service configuration, device inventory, desired state, recordings, detections and upload history must survive reboots, container restarts and power loss.
*   **Limited Hardware:** A database server costs a Raspberry Pi hundreds of megabytes of RAM and needs an upgrade on every station in the field.

## 2. User Benefit

*   **Data Integrity:** Transactions (ACID) keep metadata consistent with the files on disk. With WAL and `synchronous = NORMAL`, a power loss can drop the last commits but never corrupts the file.
*   **Nothing to run:** No database container to start, wait for or upgrade. A backup is a file.

---

## 3. Core Responsibilities

### Inputs

*   **SQL from the services with DB access:** Controller, Processor, BirdNET, the development UIs and, as planned, the API service, BatDetect and Weather. **Not** the Recorder (ADR-0013).

### Processing

*   **Relational Storage:** Settings, Microphones, Microphone Profiles, Modules, Species, Users.
*   **Time-Ordered Storage:** Recordings, Detections, Weather Observations and Uploads, indexed by time.
*   **Long-Term Statistics:** Detection Rollups, the number of detections per hour, Microphone and Species (§8).

### Outputs

*   **Result Sets:** Data for all consuming services and the Controller reconciliation loop.

---

## 4. Operational Constraints & Rules

| Aspect           | Value / Rule                                                                                        |
| ---------------- | --------------------------------------------------------------------------------------------------- |
| **Immutable**    | No (stateful by definition)                                                                         |
| **Location**     | `${SILVASONIC_WORKSPACE_PATH}/database/`, mounted read-write at `/data/database` (`:z`)            |
| **Concurrency**  | One writer at a time; readers never block. Every transaction is `BEGIN IMMEDIATE` and must be short |
| **Filesystem**   | Local disk only. Never NFS, SMB or FUSE: SQLite's locks need one kernel and a local file system      |
| **Privileges**   | Rootless; the directory, not only the file, must be writable (WAL and lock index live beside it)   |
| **Resources**    | A few MB of page cache per connection, inside each client                                           |

## 5. Configuration & Environment

| Variable / Mount          | Description                                  | Default / Example              |
| ------------------------- | -------------------------------------------- | ------------------------------ |
| `SILVASONIC_DB_PATH`      | The database file inside a container         | `/data/database/silvasonic.db` |
| `database/` (bind mount)  | Directory with the file and its `-wal`/`-shm` | `/data/database`               |

Every connection gets the same pragmas from `silvasonic.core.database.session`: `journal_mode = WAL`, `synchronous = NORMAL`, `foreign_keys = ON` and a busy timeout. No service sets its own.

---

## 6. Technology Stack

*   **Engine:** SQLite (the version the `python:3.14-slim-bookworm` base image ships, 3.40)
*   **Client Libraries:** `sqlalchemy` (2.0+ async), `aiosqlite`
*   **Inspection:** `sqlite3` on the host, the DB-Viewer in development

---

## 7. Out of Scope

*   **Does NOT** store large binary blobs — WAV/FLAC files reside on the filesystem, only paths are stored here.
*   **Does NOT** listen on a port — nothing outside the station reaches it; the API service will be the network interface (ADR-0032, planned).
*   **Does NOT** contain application logic — it is a passive data store.
*   **Does NOT** replicate to a fleet server — a station reports in API representations instead (ADR-0037).

---

## 8. Implementation Details (Domain Specific)

### Schema Management (Dev-Phase)

| Rule      | Detail                                                                                                                   |
| :-------- | :----------------------------------------------------------------------------------------------------------------------- |
| **Edit**  | Modify [`schema.sql`](../../packages/core/src/silvasonic/core/database/schema.sql) directly.                              |
| **Apply** | The first connection to a new file applies it and sets `PRAGMA user_version`. To start over, stop the stack and delete `database/`. |
| **Sync**  | Every change to the DDL **must** be mirrored in the SQLAlchemy models (`packages/core/…/models/`) and vice-versa.         |
| **Version** | Raise `SCHEMA_VERSION` in [`schema.py`](../../packages/core/src/silvasonic/core/database/schema.py) with every change to `schema.sql`. Version 2 adds `detection_rollups`; version 3 makes `recordings.raw_path` and `processed_path` unique (one row per segment). A file with another `user_version` is refused by every service (`SchemaVersionError`): a database at an older version must be deleted before the new images start. There is no migration tool yet: stop the stack, delete `database/`, start again. |

> **TO-BE:** from the v0.9.0 release on, a schema change ships as a numbered SQL file that a migration step applies, and `schema.sql` becomes a generated snapshot ([ADR-0039](../../docs/adr/0039-schema-migrations.md), accepted on 2026-12-02; built in v0.9.0 Phase 4). Until that runner exists, the table above is how it works.

Deleting `database/` keeps the recordings on disk (the Indexer finds them again) but loses detections and upload history. A database from before ADR-0033 and ADR-0037 (TimescaleDB, old table names) cannot be converted: start with an empty `database/`.

### Inspecting and Backing Up

```bash
# Read-only look at a running station
sqlite3 "file:$SILVASONIC_WORKSPACE_PATH/database/silvasonic.db?mode=ro" ".tables"

# Consistent copy while every service keeps running
sqlite3 "$SILVASONIC_WORKSPACE_PATH/database/silvasonic.db" "VACUUM INTO '/tmp/silvasonic-backup.db'"
```

Never copy the file with `cp` while services run: the latest commits may still sit in `silvasonic.db-wal`.

### Type Conventions

| Category        | Type in `schema.sql`                       | In Python                                |
| :-------------- | :----------------------------------------- | :--------------------------------------- |
| Identifiers     | `TEXT`, a UUIDv7 as 32 hex digits for rows created at runtime; readable slugs for authored entities | `uuid.UUID` via SQLAlchemy `Uuid` |
| Timestamps      | `INTEGER`, microseconds since the epoch (UTC) | aware `datetime` via `UTCDateTime`     |
| Booleans        | `INTEGER` 0/1 with a `CHECK`               | `bool`                                   |
| Strings         | `TEXT`                                     | `str`                                    |
| Structured data | `TEXT` with `CHECK (json_valid(…))`        | `dict` via SQLAlchemy `JSON`             |

Every table is `STRICT`, so SQLite rejects a value of the wrong type. The ORM generates UUIDv7 ids (`silvasonic.core.ids.uuid7`); the column default builds an equivalent one for raw SQL that leaves `id` out. Raw SQL (`text()`) bypasses the Python types: `silvasonic.core.database` registers adapters so a bound `uuid.UUID` or `datetime` is stored as the ORM stores it, but values read back come as stored — UUIDs as hex text, times as epoch microseconds, JSON as text, booleans as 0/1.

### Hourly Detection Rollups

**AS-IS:** `detection_rollups` holds the station's long-term statistics (ADR-0037): one row per hour, Microphone and Species, with the number of detections.

| Column            | Type      | Meaning                                                                                                  |
| :---------------- | :-------- | :------------------------------------------------------------------------------------------------------- |
| `hour_started_at` | `INTEGER` | Start of the UTC hour that holds the detections' `started_at`. A `CHECK` refuses anything but a full hour |
| `microphone_id`   | `TEXT`    | The Microphone of the recording the detections belong to                                                 |
| `species_id`      | `TEXT`    | The Species of the detections (`detections.species_id`)                                                  |
| `detection_count` | `INTEGER` | Detections counted under this key; at least 1                                                            |

The first three columns are the primary key. The table is `WITHOUT ROWID`, so the key is the table: a time range is read in order, with no second index beside it.

*   **Written with the detections.** `silvasonic.core.database.rollups.store_detections()` inserts the detections and raises their counters (`INSERT … ON CONFLICT … DO UPDATE`) in the caller's transaction. A rollback takes both, so a counter and the rows it counted cannot disagree. Every analyzer writes its detections through this function; an `INSERT` into `detections` anywhere else is not counted.
*   **The hour is the detection's own.** It comes from `detections.started_at` in UTC, not from the recording's start or the time of analysis: a detection in BirdNET's seam window can lie in the hour before its recording. A local hour or day is the reader's arithmetic.
*   **Counted as the analyzer reported it.** A detection without `species_id` is stored but has no species to be counted under.
*   **Independent of what it counted.** No row refers to a detection or a recording, so the counts stay when those rows are deleted.

**TO-BE:** The Janitor's batched retention of old detections (v0.9.0) keeps these rows. The API and the interface read their timelines and heat maps from here instead of scanning `detections` (v0.10.0, v0.11.0). Nothing reviews detections yet; whether a rejected or corrected detection changes a counter is decided with the code that writes the review.

### Species Rows

One row per class an analyzer reports (ADR-0033). The analyzer inserts the first block with the first detection of a label and does not touch the row again; the second and third are filled later by the species enrichment ([BirdNET](../birdnet/README.md#species-enrichment-task)) and stay empty on a station without internet.

| Columns                                                         | Holds                                                                                                   | Written by                    |
| :-------------------------------------------------------------- | :------------------------------------------------------------------------------------------------------ | :---------------------------- |
| `id`, `analyzer`, `label`, `scientific_name`, `common_names`, `category`, `watched` | Identity and names of the class                                                         | Analyzer, on first detection  |
| `descriptions`, `description_sources`                           | Plain text by language, and per language the article URL and licence of that text                       | Species enrichment            |
| `image_path`, `image_source`, `image_author`, `image_license`, `image_license_url` | Picture in the analyzer's workspace with its attribution: file page, author, licence name and licence URL as Wikimedia Commons reports them | Species enrichment            |
| `conservation_status`                                           | IUCN Red List status                                                                                    | Nothing yet                   |

A picture is stored only together with its attribution: without a licence name and a file page from Commons no file is downloaded and all five `image_*` columns stay `NULL`. `image_license_url` alone may be `NULL` (Commons gives none for some public-domain files), and `image_author` is `Unknown` when Commons names neither an artist nor a credit. Whoever shows `image_path` shows author, licence and source with it.

### Writing Without Blocking Others

*   Never hold a transaction open across inference, file I/O or a network call. End a read with `rollback()` before such work; write in a short transaction afterwards.
*   A transaction that holds the lock longer than one second is logged as `database.slow_transaction`.
*   Analysis workers claim a recording with one `UPDATE … RETURNING` and a lease, commit, and analyse without a transaction (ADR-0018, ADR-0037).
*   Delete many rows in batches, each batch its own transaction, with a pause in between. The Janitor's detection retention is the example.

### Retention and WAL Checkpoint

The Janitor in the Processor keeps the file in bounds: it deletes detections past `storage.detection_max_age_days` in batches (off by default) and runs a passive WAL checkpoint every `storage.wal_checkpoint_interval_s`. The rules and their values are in the [Processor README](../processor/README.md#janitor-database-maintenance).

`silvasonic.core.database.maintenance.checkpoint_wal` is the only checkpoint a service calls. It runs `wal_checkpoint(PASSIVE)` outside a transaction and never waits, so no writer queues behind it. A read transaction that stays open keeps the WAL from being checkpointed until it ends, and the WAL grows meanwhile: keep reads short as well.

---

## 9. References

- [ADR-0037: SQLite as the Station Database](../../docs/adr/0037-sqlite-station-database.md) — the decision and its trade-offs
- [Database Schema (DDL)](../../packages/core/src/silvasonic/core/database/schema.sql) — SQL source of truth
- [SQLAlchemy Models](../../packages/core/src/silvasonic/core/database/models/) — ORM mirror
- [Filesystem Governance](../../docs/arch/filesystem_governance.md) — the `database/` workspace directory
- [Glossary](../../docs/glossary.md) — canonical definitions of all DB entities
- [VISION.md](../../VISION.md) — services architecture
