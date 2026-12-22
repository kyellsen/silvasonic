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

*   **SQL from the services with DB access:** Controller, Processor, BirdNET, Bats, the development UIs and, as planned, the API service and Weather. **Not** the Recorder (ADR-0013).

### Processing

*   **Relational Storage:** Settings, Microphones, Microphone Profiles, Modules, Species, Users.
*   **Time-Ordered Storage:** Recordings, Detections, Environment Observations and Uploads, indexed by time.
*   **Long-Term Statistics:** Detection Rollups, the number of detections per hour, Microphone and Species (§8).

### Outputs

*   **Result Sets:** Data for all consuming services and the Controller reconciliation loop.

---

## 4. Operational Constraints & Rules

| Aspect           | Value / Rule                                                                                        |
| ---------------- | --------------------------------------------------------------------------------------------------- |
| **Immutable**    | No (stateful by definition)                                                                         |
| **Location**     | `${SILVASONIC_WORKSPACE_PATH}/database/`, mounted read-write at `/data/database` (`:z`)            |
| **Concurrency**  | One writer at a time; readers never block. Every write transaction is `BEGIN IMMEDIATE`; a read that may find nothing to write runs in a snapshot (plain `BEGIN`, `get_read_session`). Every transaction must be short |
| **Filesystem**   | Local disk only. Never NFS, SMB or FUSE: SQLite's locks need one kernel and a local file system      |
| **Privileges**   | Rootless; the directory, not only the file, must be writable (WAL and lock index live beside it)   |
| **Resources**    | A few MB of page cache per connection, inside each client                                           |

## 5. Configuration & Environment

| Variable / Mount          | Description                                  | Default / Example              |
| ------------------------- | -------------------------------------------- | ------------------------------ |
| `SILVASONIC_DB_PATH`      | The database file inside a container         | `/data/database/silvasonic.db` |
| `database/` (bind mount)  | Directory with the file and its `-wal`/`-shm` | `/data/database`               |
| `SILVASONIC_DB_MIGRATE_LOCK_TIMEOUT_S` | How long the migration step waits for the write lock | `600` |

Every connection gets the same pragmas from `silvasonic.core.database.session`: `journal_mode = WAL`, `synchronous = NORMAL`, `foreign_keys = ON` and a busy timeout. No service sets its own.

---

## 6. Technology Stack

*   **Engine:** SQLite (the version the `python:3.14-slim-trixie` base image ships, 3.46)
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

### Schema Management

**AS-IS** ([ADR-0039](../../docs/adr/0039-schema-migrations.md)). The schema is what the numbered SQL files in [`migrations/`](../../packages/core/src/silvasonic/core/database/migrations/) produce, applied in order. `PRAGMA user_version` counts them: a database at version N has had the files 1 to N applied, and a service accepts only the version of the newest file it ships. **`PRAGMA application_id`** says that the file was built from these files at all: building version 1 sets it to `0x5356534E` ("SVSN"), and a file that holds a schema without it is refused by the step and by every service, whatever its version says.

**Changing the schema**

| Rule         | Detail                                                                                                                   |
| :----------- | :----------------------------------------------------------------------------------------------------------------------- |
| **Add a file** | The next number, `NNNN_<what_changes>.sql`. A released file is never edited: stations have applied it, and a test pins its SHA-256. `0001_baseline.sql` is frozen since `0002` was added. |
| **SQL only** | Statements that define or change the schema and its rows. No `BEGIN`, `COMMIT` or `PRAGMA`: the runner owns the one transaction of a run. A change `ALTER TABLE` cannot make is a table rebuild (ADR-0039 §2). The loader refuses anything else when the package is imported. |
| **Conventions** | Every `CHECK` is named `<table>_<column>_<rule>`, so a violation reports its name. A comment stands inside the statement it explains: only those reach the snapshot. Each statement ends on a line of its own. |
| **Snapshot** | [`schema.sql`](../../packages/core/src/silvasonic/core/database/schema.sql) is generated, never edited and never applied: `uv run python -m silvasonic.core.database.snapshot --write`. It is where the schema is read, and where a rebuild that forgot an index or a trigger shows up in review. |
| **Sync**     | Every change to the DDL **must** be mirrored in the SQLAlchemy models (`packages/core/…/models/`) and vice-versa.         |
| **Settings** | A new field of a settings model gets its default written into the existing rows by the same file; a renamed or removed field is a data migration there ([ADR-0023](../../docs/adr/0023-configuration-management.md)). |
| **Fixture**  | The release that adds a file adds the frozen station database of its version, `packages/core/tests/fixtures/database/v<NNNN>.sql`, and states in the upgrade test what its file does to the rows of the older fixtures. An older fixture is never edited. |

**Applying it**

*   **A new database** is built by the first connection that opens the file.
*   **An existing database is migrated by one step and never by a service:** [`python -m silvasonic.core.database.migrate`](../../packages/core/src/silvasonic/core/database/migrate.py). In `compose.yml` it is the one-shot service `database-migrate`, which runs the Controller's image and ends before any service that mounts `database/` starts. It applies every pending file in one transaction, all or none. Its exit codes are in the module's docstring and in `--help`.
*   **Updating a station: migrate while the old stack runs, restart only on exit 0.** Recording never waits for the database.
    1.  Build or load the new images; the running stack is not touched.
    2.  `just migrate` runs `database-migrate` from the new image against the live database (`podman-compose run`, its exit code is the step's). It waits for the write lock; the old services soft-fail during the migration and refuse the database from its commit on. The old Controller then leaves every container as it is: its cycle aborts before it compares desired and running containers (`services/controller/tests/integration/test_refused_database.py`). The Recorders have no database and record on.
    3.  Exit 0: `just restart` starts the new Tier 1 images and keeps the running Recorders (ADR-0013). An analysis worker of the old image (BirdNET) reports `database_schema` in its heartbeat, and the new Controller replaces it after the grace period. Any other exit code: restart nothing, the running stack goes on as it is; the step's JSON line names the reason (exit codes in `migrate.py`).
    `just update` is steps 2 and 3: it restarts only when `just migrate` exits 0. Between the commit and the restart the old Processor indexes nothing; the new one indexes the segments written meanwhile. On the prototype station the playbook runs the same order ([deploy/prototype/README.md](../../deploy/prototype/README.md)).
*   **The backup.** Before the first statement the step writes a dated copy `silvasonic.db.pre-migration-<YYYYMMDDTHHMMSSZ>` beside the database with `VACUUM INTO`: the database as it was. Each migration writes its own dated file and never overwrites an earlier backup. The step records each migration in a journal beside the database and prunes old backups itself, keeping those of the three most recent migrations ([migration journal](../../docs/arch/contracts/migration_journal.md)). The step asks for three times the size of the database and its log as free space and changes nothing without it.
*   **Development mounts.** Where a `compose.override.yml` mounts `packages/core/src` into the services ([Service Blueprint](../../docs/development/service_blueprint.md)), `database-migrate` needs the same mount with `PYTHONPATH: /app/develop/core`. Without it the step applies the files of the image while the services expect those of the checkout.
*   **Restoring the backup:** stop every database client, put the backup in place of `silvasonic.db` and delete `silvasonic.db-wal` and `silvasonic.db-shm`. Where the log of the newer database stays, SQLite replays it over the restored file.

**A database at another version**

A service refuses it when it connects and at the start of every transaction (`SchemaVersionError`), so a service that ran through a migration stops writing rows in the old form. It stays alive and reports a health state of its own: the component `database_schema` is unhealthy in `/healthy` (HTTP 503) and in the heartbeat, with the message that says what resolves it. The log has `database.schema_version_refused` once, and `database.schema_version_accepted` when a transaction finds the expected version again. A restart loop would say less, and a locked database must not look the same.

| The database is | Means | Do |
| :-- | :-- | :-- |
| older than the code | The step has not run or has failed. `podman-compose` waits for the step to end but does not read its exit code, so the services start after a failed step and refuse. | Read the step's JSON line, fix the cause, run `just migrate` again. |
| newer than the code | Images older than the database were started. | Start the release that wrote it, or restore the backup. |
| not built from the v0.9.0 baseline | The file has no `application_id` of the baseline: a development schema from before it (the first SQLite schema at version 1, later ones up to 4) or a database built from an earlier state of `0001_baseline.sql`. The services refuse it (`ForeignDatabaseError`, a `SchemaVersionError`), the step exits 6 and changes nothing. | Stop the stack, move `silvasonic.db` aside under a dated name with its `-wal` and `-shm` files, and start: the station creates a new database (below). |

> **TO-BE:** the API service and db-viewer answer `/healthy` themselves and do not read `database_schema` yet; their requests fail on the refused transaction, and the heartbeat of the API service carries the component. The update procedure of v0.14.0 calls the step between its backup and the start of the clients; `deploy/` has no unit for it yet.
Starting without the old database keeps the recordings on disk (the Indexer finds them again) but loses detections and upload history. A database from before ADR-0033 and ADR-0037 (TimescaleDB, old table names) cannot be converted: start with an empty `database/`.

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

**AS-IS:** `detection_rollups` holds the station's long-term statistics (ADR-0037): one row per hour, Microphone, Species, model, clock state and confidence band, with the number of detections.

| Column            | Type      | Meaning                                                                                                  |
| :---------------- | :-------- | :------------------------------------------------------------------------------------------------------- |
| `hour_started_at` | `INTEGER` | Start of the UTC hour that holds the detections' `started_at`. A `CHECK` refuses anything but a full hour |
| `microphone_id`   | `TEXT`    | The Microphone of the recording the detections belong to                                                 |
| `species_id`      | `TEXT`    | The Species of the detections (`detections.species_id`)                                                  |
| `model_id`        | `TEXT`    | The analysis model that reported them (`analysis_models.id`, ADR-0046)                                   |
| `clock_synced`    | `INTEGER` | The recording's clock state (`recordings.clock_synced`), 0 or 1                                          |
| `confidence_band` | `INTEGER` | The tenths the confidence reaches, 0 to 9: band *b* holds `b/10 <= confidence < (b+1)/10`, 1.0 is band 9 |
| `detection_count` | `INTEGER` | Detections counted under this key; at least 1                                                            |

The first six columns are the primary key. The table is `WITHOUT ROWID`, so the key is the table: a time range is read in order, with no second index beside it.

*   **Written with the detections.** `silvasonic.core.database.rollups.store_detections()` inserts the detections and raises their counters (`INSERT … ON CONFLICT … DO UPDATE`) in the caller's transaction. A rollback takes both, so a counter and the rows it counted cannot disagree. Every analyzer writes its detections through this function; an `INSERT` into `detections` anywhere else is not counted.
*   **The hour is the detection's own.** It comes from `detections.started_at` in UTC, not from the recording's start or the time of analysis: a detection in BirdNET's seam window can lie in the hour before its recording. A local hour or day is the reader's arithmetic.
*   **Counted as the analyzer reported it.** A detection without `species_id` is stored but has no species to be counted under.
*   **Thresholds in whole tenths.** Summing the bands from *b* upward gives exactly the detections that `confidence >= b/10` finds; the band is computed by that comparison, not by `floor(confidence × 10)`, which differs at values such as 0.8999999999999999. A threshold between two tenths cannot be answered from here and is refused (ADR-0037).
*   **Independent of what it counted.** No row refers to a detection or a recording, so the counts stay when those rows are deleted.

**TO-BE:** The Janitor's batched retention of old detections (v0.9.0) keeps these rows. The API and the interface read their timelines and heat maps from here instead of scanning `detections` (v0.10.0, v0.11.0). Nothing reviews detections yet; whether a rejected or corrected detection changes a counter is decided with the code that writes the review.

### Switch History

**AS-IS:** `switches` holds every state a Microphone or a Module was switched to, in the order the station wrote them (decided 2026-12-05). Coverage ("was this microphone meant to record at t?") and overdue analysis ("since when is the bat module on?") are computed from it, by the API and the storage alike, through the two views below.

| Column             | Type      | Meaning                                                                                       |
| :----------------- | :-------- | :-------------------------------------------------------------------------------------------- |
| `id`               | `INTEGER` | Order of writing, also where the clock went back                                              |
| `subject`          | `TEXT`    | `microphone` or `module`                                                                      |
| `subject_id`       | `TEXT`    | `microphones.id` (hex) or `modules.id`; no reference, so the history outlives a deleted row   |
| `enabled`          | `INTEGER` | 0 or 1                                                                                        |
| `enrollment_state` | `TEXT`    | `microphones.enrollment_state`; `NULL` for a module                                           |
| `switched_at`      | `INTEGER` | When the state was written, as the station's clock said                                       |
| `estimated`        | `INTEGER` | 1 where a migration estimated the state of a row older than the history; 0 for a trigger's row |

*   **Written by triggers, never by code.** An insert into `microphones` or `modules` writes the row's first state, so no query needs a case without history. An update writes a switch when `enabled` (or a microphone's `enrollment_state`) takes another value, and nothing for any other column. Every writer, the ORM included, is covered.
*   **Only grows.** Two triggers refuse every `UPDATE` and `DELETE` of `switches`. A rebuild of `switches` drops the triggers of `microphones` and `modules` and both views first and creates them again last; a rebuild of `microphones` or `modules` creates their two triggers again (ADR-0039 §2).
*   **Times are what the clock said.** A switch while the clock was unset carries a wrong time, as `recordings` does. The order of the history is the order of writing (`id`), not of the times.

| View               | Answers                    | Columns                                                                                                   |
| :----------------- | :------------------------- | :-------------------------------------------------------------------------------------------------------- |
| `switch_intervals` | Was it on at *t*?          | `switch_id`, `subject`, `subject_id`, `enabled`, `enrollment_state`, `active`, `started_at`, `ended_at` (`NULL`: now), `estimated` |
| `switched_on`      | Since when has it been on? | `subject`, `subject_id`, `switched_on_at`, `on_now`, `estimated`; no row for one never on                 |

`active` is a module switched on, or a microphone switched on **and** enrolled, the state the Controller records from. A microphone or module was on at *t* if

```sql
SELECT 1 FROM switch_intervals
WHERE subject = :subject AND subject_id = :id AND active
  AND started_at <= :t AND (ended_at IS NULL OR ended_at > :t)
```

finds a row; the expected time of a range is the sum of the active intervals clipped to it. `switched_on_at` is the start of the latest active interval that follows an inactive one: a second active state in a row is no new switch-on.

### Species Rows

One row per class an analyzer reports (ADR-0033). The analyzer inserts the first block with the first detection of a label and does not touch the row again; the second and third are filled later by the species enrichment ([BirdNET](../birdnet/README.md#species-enrichment-task)) and stay empty on a station without internet.

| Columns                                                         | Holds                                                                                                   | Written by                    |
| :-------------------------------------------------------------- | :------------------------------------------------------------------------------------------------------ | :---------------------------- |
| `id`, `analyzer`, `label`, `scientific_name`, `common_names`, `category`, `record_type`, `watched` | Identity and names of the class; `record_type` is `species` for a taxon and `sound_class` for a sound that is none (engine, voice), which is not counted as a species | Analyzer, on first detection  |
| `descriptions`, `description_sources`                           | Plain text by language, and per language the article URL and licence of that text                       | Species enrichment            |
| `image_path`, `image_source`, `image_author`, `image_license`, `image_license_url` | Picture in the analyzer's workspace with its attribution: file page, author, licence name and licence URL as Wikimedia Commons reports them | Species enrichment            |
| `conservation_status`                                           | IUCN Red List status                                                                                    | Nothing yet                   |

A picture is stored only together with its attribution: without a licence name and a file page from Commons no file is downloaded and all five `image_*` columns stay `NULL`. `image_license_url` alone may be `NULL` (Commons gives none for some public-domain files), and `image_author` is `Unknown` when Commons names neither an artist nor a credit. Whoever shows `image_path` shows author, licence and source with it.

### Writing Without Blocking Others

*   Never hold a transaction open across inference, file I/O or a network call. End a read with `rollback()` before such work; write in a short transaction afterwards.
*   A transaction that holds the lock longer than one second is logged as `database.slow_transaction`.
*   Analysis workers find the next recording in a snapshot, claim it with one `UPDATE … RETURNING` and a lease, by its id and under the same condition, commit, and analyse without a transaction (ADR-0018, ADR-0037).
*   Delete many rows in batches, each batch its own transaction, with a pause in between. The Janitor's detection retention is the example.

### Retention and WAL Checkpoint

The Janitor in the Processor keeps the file in bounds: it deletes detections past `storage.detection_max_age_days` in batches (off by default) and runs a passive WAL checkpoint every `storage.wal_checkpoint_interval_s`. The rules and their values are in the [Processor README](../processor/README.md#janitor-database-maintenance).

`silvasonic.core.database.maintenance.checkpoint_wal` is the only checkpoint a service calls. It runs `wal_checkpoint(PASSIVE)` outside a transaction and never waits, so no writer queues behind it. A read transaction that stays open keeps the WAL from being checkpointed until it ends, and the WAL grows meanwhile: keep reads short as well.

---

## 9. References

- [ADR-0037: SQLite as the Station Database](../../docs/adr/0037-sqlite-station-database.md) — the decision and its trade-offs
- [Migration files](../../packages/core/src/silvasonic/core/database/migrations/) — SQL source of truth
- [Database Schema (DDL)](../../packages/core/src/silvasonic/core/database/schema.sql) — generated snapshot of the newest version
- [SQLAlchemy Models](../../packages/core/src/silvasonic/core/database/models/) — ORM mirror
- [Filesystem Governance](../../docs/arch/filesystem_governance.md) — the `database/` workspace directory
- [Glossary](../../docs/glossary.md) — canonical definitions of all DB entities
- [VISION.md](../../VISION.md) — services architecture
