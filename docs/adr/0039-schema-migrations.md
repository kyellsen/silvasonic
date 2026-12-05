# ADR-0039: Schema Migrations as Numbered SQL Files

> **Status:** Accepted • **Date:** 2026-11-25 (accepted by Kyell on 2026-12-02) • **Amends:** [ADR-0023](0023-configuration-management.md), [ADR-0033](0033-unified-naming-and-global-identifiers.md), [ADR-0037](0037-sqlite-station-database.md)

> **Built** in v0.9.0 Phase 4 (2026-12-05). How the schema is changed and migrated today is in [`services/database/README.md`](../../services/database/README.md#schema-management); §1 below describes the state before.

## 1. Context & Problem

[ADR-0033](0033-unified-naming-and-global-identifiers.md) made its rename the last change done by editing the init schema: from the first release on, a schema change ships as a versioned migration, because a station in the field cannot be recreated. It left the tool to this ADR. [Milestone v0.9.0](../development/milestones/milestone_0_9_0.md) integrates the tool (Phase 4) and asks the same ADR how a new or renamed field in `settings` reaches an existing station (Phase 2). [Milestone v0.14.0](../development/milestones/milestone_0_14_0.md) builds the update on it: backup, migrate, restart, health check, and a rollback from the backup.

**Today (AS-IS):** half of the mechanism exists. The first connection to a new database file applies `schema.sql` in one `BEGIN IMMEDIATE` transaction and sets `PRAGMA user_version = 1`. A file with any other version is refused: the connection fails with `SchemaVersionError` (`silvasonic.core.database.schema`). No service stops on that. Each one treats the refused connection like any other database error, logs it and keeps running without its database, in the soft-fail loops of [ADR-0030](0030-database-resilience.md). What is missing is the step from one version to the next, and a service that tells a wrong schema version from a locked database.

That step has to fit this engine, this schema and this device:

*   **`ALTER TABLE` does little.** SQLite renames a table or a column, adds a column and drops a column. A change of type, constraint or default needs the table rebuilt ([ADR-0037](0037-sqlite-station-database.md)). Adding a column is limited too: it never accepts `UNIQUE`, and on a table with rows no expression default, no `NOT NULL` without a default and, with foreign keys on, no `REFERENCES` column with a default other than `NULL`. Dropping a column fails in the cases SQLite's `ALTER TABLE` documentation lists; this schema meets three of them: a `UNIQUE` column, a column in the `WHERE` of a partial index (`deleted_at`, `uploaded_at`) and a column a trigger names (`settings.section`, `settings.revision`), besides any column an index names. The schema's generated identifiers and its `created_at` and `updated_at` columns all have expression defaults.
*   **The schema is written in SQL, not derived from the models.** It uses `STRICT` tables, unnamed column `CHECK`s, expression defaults, partial indexes, triggers and views. The ORM models mirror it with Python-side types (`Uuid`, `Boolean`, `JSON`) whose SQLite names a `STRICT` table rejects.
*   **A rebuild collides with foreign keys.** With foreign keys on, dropping a table that rows of another table reference fails, and `PRAGMA foreign_keys` has no effect inside a transaction. A migration therefore needs a connection set up differently from the one every service gets.
*   **Several processes open the file:** every container that mounts `database/`. Today these are the Controller, the Processor, BirdNET, web-mock (until the API service replaces it) and, with its profile on, db-viewer; later the API service, Weather and BatDetect. The Recorder does not, and nothing here may touch it.
*   **A Tier 2 database client outlives the Controller.** BirdNET is started by the Controller, keeps running when the Controller stops and is adopted without a restart ([ADR-0013](0013-tier2-container-management.md) §2.4). Stopping the compose services therefore does not stop every database client.
*   **Nobody is at the device,** and it may have no network.
*   **Settings are JSON, one row per section,** validated by Pydantic models; the seeder inserts a section only when its row is missing ([ADR-0023](0023-configuration-management.md)), and then writes it complete. A field added later is read with its default, but no existing row holds it. A renamed field is worse: the model ignores the old key and fills the new one with its default, so the user's value is lost without an error.
*   **Development and station run different SQLite versions.** The interpreter uv installs brings 3.53; the images brought 3.40 when this was written and bring 3.46 since the move to Debian trixie ([ADR-0043](0043-python-3-14.md) §5). SQLite 3.53 accepts `ALTER TABLE` forms that the images' version does not have, so a migration can pass every local test and fail on a station.

## 2. Decision

**We chose:** numbered SQL files, applied in order by a small runner in `silvasonic.core.database`, with the version in `PRAGMA user_version`. No migration framework and no new dependency.

**Reasoning:**

*   **It extends what exists.** The version counter, the creation of a new file under the write lock and the refusal of an unknown version are in place and tested. The runner adds the loop over the files that are still pending. The statement splitter of today does not carry over as it is: it cuts every line at its first `--`, which breaks a data migration with `--` inside a string literal. The runner splits on `sqlite3.complete_statement` alone and leaves comments to SQLite.
*   **A migration is written in the language of the schema.** A rebuild states the table as it shall be, copies the rows, drops the old table, renames the new one and creates its indexes and triggers again, as SQLite documents it. A view, or a trigger of another table, that names the table is dropped first and created again last: the rename fails otherwise. In the baseline these are the triggers of `microphones` and `modules` and the views `switch_intervals` and `switched_on`, which all name `switches` (`silvasonic.test_utils.schema.rebuild` derives such a rebuild from the baseline). What the file says is what the table gets; nothing depends on what a tool reflects or renders (§3).

    ```sql
    -- 00NN_<what_changes>.sql — shape of a rebuild
    -- DROP VIEW / DROP TRIGGER: every view and every trigger of another table that names settings
    CREATE TABLE new_settings ( /* the table as it shall be */ ) STRICT;
    INSERT INTO new_settings (section, value, revision, updated_at)
        SELECT section, value, revision, updated_at FROM settings;
    DROP TABLE settings;                      -- takes its indexes and triggers with it
    ALTER TABLE new_settings RENAME TO settings;
    CREATE TRIGGER settings_revision /* as before */;
    -- CREATE VIEW / CREATE TRIGGER: what the first line dropped
    ```

*   **Files.** `migrations/NNNN_<name>.sql` inside `silvasonic.core.database`, shipped as package data, so every image that can open the database carries them. The number is the version: a database at `user_version = N` has had files 1 to N applied. Numbers are contiguous and there are no branches. A file that was released is never edited.
*   **Baseline.** `0001_baseline.sql` is `schema.sql` as v0.9.0 releases it, and nothing is stamped or converted. Until the v0.9.0 tag the baseline still changes (the rollups of Phase 3) while its number stays 1, so the version cannot tell a database created before the tag from the baseline. Every such database is deleted at the release (Phase 6 of the milestone: recreate the database once, for the last time). From the tag on `user_version = 1` means the baseline, and the file is frozen. `schema.sql` stays as a generated snapshot of the newest version, as SQLite stores it; a test keeps it current. Nothing applies it: it is where the schema is read, and where a rebuild that forgot an index or a trigger shows up in review.
*   **One transaction per run, under the one write lock.** The runner opens a connection of its own with foreign keys off, then: `BEGIN IMMEDIATE`, read the version again, and for each pending file run its statements, require an empty `PRAGMA foreign_key_check` and set `PRAGMA user_version`; one `COMMIT` after the last file. Every pending file is applied or none is, so a database never rests at a version between the one the old images expect and the one the new images expect. The lock is the database's single write lock (ADR-0037): readers keep reading the old schema until the commit, writers wait for their busy timeout and then soft-fail (ADR-0030).
*   **A new database** is built the same way by the first connection, as today: every file from 0001 in one transaction, with the version read again once the lock is held. Services that start together wait for each other, and none reads a version in between. Today the connect hook switches foreign keys on before it builds the schema; under this decision it builds first and switches them on afterwards, so a new and an upgraded database come from the same statements under the same settings.
*   **An existing database is migrated by one step, never by a service.** One entry point (`python -m silvasonic.core.database.migrate`) applies the pending files and reports the result in its exit code.
    *   **The step waits for the lock.** Its busy timeout is its own and far above the 5 s of a service, because another step may be in the middle of a rebuild; when the lock comes, it finds nothing pending. If the wait still runs out, it exits with a code of its own, "locked, another step is running", which a caller must not read as a failed migration.
    *   **Services refuse another version at every `BEGIN`.** A service compares `user_version` with the newest file it ships and refuses on any difference. Today it does so when it connects. A service that kept running through the step holds an open connection, and SQLite lets it go on writing against a schema its code does not know; after a data migration it would write rows in the old form, which no later file visits. The session's `BEGIN IMMEDIATE` hook therefore reads the version under the lock and fails the transaction on a difference.
    *   **A refused version must not look like a locked database.** Today it ends in the soft-fail loops (§1), although ADR-0030 keeps fail-fast for a malformed schema. A service that meets a wrong version has to end, or to show a health state of its own (question 4).
    *   **The caller stops every database client first:** every container that mounts `database/`. Tier 2 clients, today BirdNET, do not stop with the Controller (ADR-0013 §2.4). Until v0.13.0 the caller stops them by their `io.silvasonic.service` label, never by `io.silvasonic.owner=controller`, which the Recorders carry as well; afterwards through their units; ordering a unit before another one starts it first and stops nothing. A Recorder is never stopped.
    *   The update procedure of v0.14.0 calls the step between its backup and the start of the database clients: stop the clients, back up, migrate, start, health check. Until then, and under the systemd units of v0.13.0, something has to run it before the database clients start (§5).
*   **The Recorder is not involved.** It has no database access; the step neither stops nor restarts it. Until v0.13.0 that covers a Recorder that runs, not one that has to start (§4). The step checks the free space first. The backup is a second copy of the database. A rebuild needs up to about twice the rebuilt table with its indexes on top: about once in the write-ahead log, and up to once more as growth of the database file, both at the same time until the log is checkpointed (§3, measured). The file does not shrink again without `VACUUM`. None of it may take room the recordings need.
*   **Forward only.** There are no down scripts.
    *   A run that fails rolls back whole. The database is at its previous version and the previous images still fit, so the price is starting them again.
    *   A run that succeeded on an update that then fails its health check is undone by restoring the backup taken before the step (v0.14.0); the previous images refuse the newer version until then.
    *   Restoring means: stop every database client, replace the database file and delete its `-wal` and `-shm` files. Where the log of the newer database is left in place, SQLite replays it over the restored file.
*   **Settings rows are migrated in the same files.**
    *   Every field of a settings model has a default, and every reader builds the model from the row. Three readers take a key straight from the row today (the Controller's `auto_enrollment`, the station name in the upload worker and in web-mock) and move to the model.
    *   **A row holds every field of its model.** The seeder writes a section complete. To keep that true, the file of the release that adds a field writes the default of that release into the rows that lack it; a **new section** arrives through the seeder.

        ```sql
        UPDATE settings SET value = json_set(value, '$.<field>', <default>)
        WHERE section = '<section>' AND json_type(value, '$.<field>') IS NULL;
        ```

        Without that line the model's default fills the gap only when the row is read. A later change of that default would then reach exactly the stations whose row is older than the field, and two stations on the same release would run with different values, depending on the day they were installed. That is what the code does today: nothing backfills. A writer that stores a partial row (web-mock creates `station` with its name only) follows the same rule.
    *   A **renamed, removed, moved or re-scaled field** is a data migration with SQLite's JSON functions, in the file of the release that changes the model. The trigger raises `revision`, so a client holding the old value in `If-Match` is refused. As an illustration, the rename ADR-0033 once made by hand:

        ```sql
        UPDATE settings
        SET value = json_remove(json_set(value, '$.overlap_s', value -> '$.overlap'), '$.overlap')
        WHERE section = 'birdnet' AND json_type(value, '$.overlap') IS NOT NULL;
        ```

        `->` hands the value over as JSON. `json_extract` would store `true` as `1` and a long integer as a float, and the models, which are not strict, would read both back without an error.
    *   A **changed default** then reaches new stations only: every existing row holds the old value, and a value the user chose cannot be told from one the seeder or a migration wrote. If existing stations shall follow, a migration says so, for rows that still hold the old default.
    *   The same holds for every JSON column whose shape `silvasonic.core.schemas` defines (`microphone_profiles.config`, `recordings.analysis_state`).
*   **Tests.**
    *   Unit: the numbers are contiguous, every file splits into complete statements (a string literal with `--` included) and uses no `ALTER TABLE` form the station's SQLite lacks, and the checksum of every released file is pinned.
    *   Integration, the upgrade test of Phase 4, walks the released versions. For each one it migrates to that version and inserts that version's frozen fixture: a row in every table, and every settings field at a value that is not its default. At the newest version `foreign_key_check` and `integrity_check` are clean, every table is still `STRICT`, the ORM reads every row, the fixture's values are still there (compared, not counted), and every settings row equals what its model dumps (`model_dump(mode="json")`), with unknown keys forbidden. That equality catches a rename without a migration, a new field without its default and a boolean stored as `1`. A fixture of v0.9.0 alone would miss every field and column added after it.
    *   The first view, or the first trigger that names another table, adds a rebuild of the table it names to this test: the upgrade test rebuilds `switches` and `microphones` and checks that every switch, trigger and view is still there.
    *   Integration: a run whose second file fails leaves version and schema untouched; a connection opened before the step fails its next transaction.
    *   The upgrade test also runs once on the SQLite of an image, in the system tier.

## 3. Options Considered

| Criterion | Numbered SQL files (chosen) | Alembic, batch mode | Alembic, runner only | yoyo-migrations | No tool, recreate |
| --- | --- | --- | --- | --- | --- |
| `STRICT` and table rebuilds | Written by hand, as SQLite documents it | From the reflected table: `STRICT`, the unnamed `CHECK`s and the trigger of `settings` were gone. From a table passed in (`copy_from`): `STRICT` and the `CHECK` kept, triggers still by hand | By hand, the same SQL through `op.execute`: `STRICT`, `CHECK` and trigger kept | No rebuild support; by hand, as with plain files | Not needed |
| Foreign keys during a rebuild | The runner switches them off before the transaction and checks them in it | Left to the environment; with them on, the rebuild of `microphones` failed and left `_alembic_tmp_microphones` behind | Left to the environment: our `env.py` switches them off | Left to the migration; a pragma inside its transaction has no effect | — |
| Several services, one file | One step under `BEGIN IMMEDIATE`; services check `user_version` | The same design is possible; the version lives in a table `alembic_version` | The same; the services' check and the creation of a new database move from `user_version` to that table | Four tables of its own, one of them a lock beside SQLite's | The first connection creates |
| Station without network | Files in the package | Files in the package | Files in the package | Files in the package | — |
| Rollback after a failed update | A failed run rolls back whole; afterwards the backup | Whole only when the environment issues `BEGIN` itself; `downgrade()` exists and would go unused | With `BEGIN IMMEDIATE` from our `env.py`, a run whose second revision failed rolled back whole; afterwards the backup | A transaction per migration and rollback files; on SQLite not verified | Nothing to return to |
| Baseline for v0.9.0 | `schema.sql` becomes `0001` | A first revision that executes the same SQL | A first revision that executes the same SQL | A first SQL file | — |
| Upgrade test | Migrate version by version, insert fixtures | The same, through Alembic's API | The same, through Alembic's API | The same, through yoyo's API | None possible |
| Settings rows | JSON functions in the same file; SQL only | Python and SQL in one revision | Python and SQL in one revision | SQL or Python steps | Settings are lost |
| Python 3.14 | Standard library only | Declares 3.14 and 3.15; ran here on 3.14 | The same | Last release 9.0.0 of 2024-08; its PyPI metadata names no Python version beyond "3"; not run | — |
| To learn | SQLite's `ALTER TABLE` limits and the rebuild | The same, plus the environment, the revision graph and the precautions below | The same, plus the environment and the revision graph | The same, plus its file headers, command line and lock | Nothing |
| New dependencies | None | `alembic`, `Mako` | `alembic`, `Mako` | `yoyo-migrations`, `sqlparse`, `tabulate`, `importlib-metadata` | None |

*   **Alembic:** Rejected for the station, in each of the forms examined. It has three parts: a revision runner, the batch rebuild and autogenerate.
    *   **Batch mode from the reflected table** is its default. On `settings` it dropped `STRICT` and the trigger silently and the `CHECK` with a warning; on `recordings` it dropped `STRICT` and the `CHECK`s and kept the expression default, the foreign key and both partial indexes. It can be made safe with five precautions: name every `CHECK` in the baseline, pass `sqlite_strict=True` to every batch call (it is not reflected), create triggers again by hand, declare new columns only with types `STRICT` accepts (`Boolean` failed with `unknown datatype`), and have the environment switch foreign keys off and issue `BEGIN` itself. Each is a rule a migration author has to remember, and three of them fail without an error.
    *   **Batch mode from a table passed in** (`copy_from`, or single constraints through `table_args`) is the documented way without reflection. Given a Core `Table` with `sqlite_strict=True` and the unnamed `CHECK`, the rebuilt table kept both, without a warning. Unnamed `CHECK`s therefore do not rule Alembic out. The price is that every rebuild writes the table out in SQLAlchemy Core with storage types, a third description beside the SQL and the ORM models. Triggers are still created again by hand, and foreign keys and `BEGIN` stay with the environment.
    *   **As a revision runner only**, with migrations as hand-written SQL through `op.execute`, it works, and it is the second choice. With an `env.py` that switches foreign keys off and issues `BEGIN IMMEDIATE`, a rebuild kept `STRICT`, the `CHECK` and the trigger, and a run whose second revision failed rolled back whole. This is the comparison that decides, runner against runner:
        *   It costs two dependencies. The version moves from `user_version` to the table `alembic_version`, so the services' check and the creation of a new database are rewritten instead of extended. What a migration connection needs (foreign keys off, `BEGIN IMMEDIATE`, one transaction) is still ours to write, as `env.py`. Each migration is a Python file around SQL strings.
        *   It brings a tool many know and the sibling project Arbosphere declares, a revision graph that merges two branches where our numbers collide, Python in a migration, and `current` and `history` on the command line.
        *   It puts batch mode and autogenerate one call away, and both damage this schema silently without the precautions above.
    *   **Autogenerate** reported 42 differences between the models and an unchanged database, 39 of them column types: the models describe Python types, the schema storage types. Its documented option `compare_type=False` silences those 39. The other 3 are real drift: `ix_recordings_analysis_pending`, `ix_recordings_upload_pending` and `ix_uploads_attempted_at` stand in `schema.sql` but not in the models, so autogenerate proposes dropping them. A new column would still be rendered with an ORM type that `STRICT` rejects. Autogenerate is therefore no help without reworking the models.
    *   **Async** adds nothing either way: a migration is a one-off step and would run on a synchronous engine. Alembic's async template with `aiosqlite` was not tried.
    *   It remains the natural choice where `ALTER TABLE` does the work, such as a fleet server on PostgreSQL.
*   **yoyo-migrations:** Rejected. It is the chosen option with a dependency in place of the runner: it tracks and applies files, and leaves the rebuild, the foreign keys and the `STRICT` rules to the author just the same. In exchange it brings four tables, one of them a lock of its own beside SQLite's (its behaviour after a power loss was not examined), a last release in August 2024, and no stated support for Python 3.14.
*   **No tool, recreate the database:** Rejected, as ADR-0033 already did. A station would lose its detections, reviews, upload history, settings and users with every schema change.
*   **One transaction per file:** Rejected. With two pending files, from one release or from a skipped one, the first commits and the second fails. The database then rests at a version that neither the old nor the new images accept, and only the backup brings the station back. The price of one transaction per run is that the write-ahead log holds every pending file at once.
*   **Any service migrates on its first connection** (as creation works today): Rejected. A schema change would be a side effect of a restart, possibly by an analysis worker and without a backup, and a failing migration would show as every service running without its database instead of one failed step.
*   **Down migrations:** Rejected. A down script runs only in an emergency and never against real data before that. Restoring a file is simpler, and the lifecycle test planned for v0.14.0 exercises it.
*   **Standalone runners shipped as a binary** (dbmate, goose, Atlas): Not examined.

**How this was checked** (2026-11-25, in scratch databases, those of the first pass built from `schema.sql`; Python 3.14.10, SQLite 3.53.1, SQLAlchemy 2.0.48, Alembic 1.20.1 taken from the uv cache and not added to the lock):

*   Run, engine: `user_version` and DDL roll back with their transaction; `PRAGMA foreign_keys` is ignored inside one; dropping a referenced table fails with foreign keys on; the limits of `ADD COLUMN` and `DROP COLUMN` named in §1 (`UNIQUE` refused on an empty table too, a `REFERENCES` default refused only on a table with rows, `DROP COLUMN` refused for a column in a partial index's `WHERE` and for one a trigger names); `DROP TABLE` removes the table's triggers; during a migration a reader sees the old schema and a writer gets `database is locked`.
*   Run, the transaction: of two files whose second fails, one transaction per file left `user_version` at the first file's number, one transaction for both left version and schema as they were. A second connection read the version in between while a new database was built file by file. A second `BEGIN IMMEDIATE` failed with `database is locked` when its timeout ran out and got the lock with a longer one. A connection opened before a migration read the new version inside its next `BEGIN IMMEDIATE`, and its write was accepted.
*   Run, the rebuild: with a view on the table, or a trigger of another table that changes it, `RENAME` failed (`error in view v: no such table`, `error in trigger …`) and passed with drop and re-create. On 100,000 rows with one index (29.5 MiB) the log held 26.5 MiB inside the transaction; after the commit the file was 44 MiB beside 28 MiB of log; after the connection closed the log was gone and the file stayed at 44 MiB. A review measured 200,000 rows with one index (59 MiB): 57 MiB of log, then a file of 109 MiB. The growth of the file therefore depends on the table and lies between about half and once its size.
*   Run, the restore: a `VACUUM INTO` backup put in place of a migrated database whose `-wal` was left opened at the migrated version; with `-wal` and `-shm` removed it opened at the backup's.
*   Run, settings: the JSON rename and the backfill above, with the revision raised by the trigger only for rows that changed; `json_extract` turned `true` into `1` and a 30-digit integer into a float, `->` kept both; a violated named `CHECK` reports its name, an unnamed one its expression.
*   Run, Alembic: every result in this section; `copy_from` and the runner-only form on tables shaped like `modules` and `settings`, not on the full schema.
*   Read in the code: no service exits on `SchemaVersionError` (`check_database_connection` returns `False`, and `sys.exit` appears only in `silvasonic.core.crypto`); web-mock and db-viewer open the database through the same session module; the connect hook sets `foreign_keys = ON` before it calls `ensure_schema`; Recorders and BirdNET both carry `io.silvasonic.owner=controller` and differ in `io.silvasonic.service`; the statement splitter cuts lines at `--`.
*   Read, not run: SQLite's rebuild procedure, its list of `DROP COLUMN` limits and its statement that `ALTER COLUMN … SET NOT NULL` arrived with 3.53.0 (its `ALTER TABLE` documentation); that `->` exists since 3.38; yoyo's PyPI metadata (9.0.0, classifier "Python :: 3" only, no `Requires-Python`). yoyo was not installed.
*   Counted by a review, not re-run here: the 42 autogenerate differences and the 3 indexes among them.
*   Not verified: anything on SQLite 3.40 itself, whose version is taken from ADR-0043; yoyo on Python 3.14 and on SQLite; how long a rebuild of a large table takes on the reference hardware, and with it the timeout the step needs; what the version check costs per transaction.

## 4. Consequences

*   **Positive:**
    *   A station keeps its detections, reviews and settings across an update; the database is never recreated again.
    *   No dependency is added, so nothing has to follow the next Python version.
    *   A migration reads like the schema, and a review of a rebuild compares two `CREATE TABLE` statements.
    *   A new and an upgraded database are built by the same statements.
    *   A failed run costs a start of the previous images, not a restore, however many files were pending.
    *   An update changes no setting a station runs with unless a file says so.
*   **Negative:**
    *   **This departs from the house rule to prefer a focused library over utility code.** The runner is our own code, about a hundred lines (estimate), to maintain and to test. The library that would replace it is Alembic used as a runner only (§3). It is not chosen because the code it saves is the loop over the files: the connection settings stay ours as its `env.py`, and it replaces the tested `user_version` mechanism instead of extending it. The owner may weigh that differently (question 1).
    *   A rebuild repeats the whole table definition by hand. A forgotten index or trigger is caught by the snapshot and the tests, not by the tool.
    *   The schema keeps two descriptions, the SQL and the ORM models, held together by hand. They have drifted already: three indexes of `schema.sql` are missing from the models (§3). Nothing generates a migration from a changed model.
    *   Migrations are SQL only. A change that needs Python, such as hashing, means extending the runner first.
    *   Numbers are linear: two branches that each add the next file collide after the merge, and one of them is renumbered.
    *   A rebuild of `recordings` or `detections` copies every row through the write-ahead log and holds the write lock meanwhile (time unmeasured). At its peak it needs about twice the table with its indexes, beside the backup, and the pending files of one run add up. The database file stays larger by about the table afterwards; its free pages are reused. Where `ADD COLUMN` suffices, it is preferred.
    *   A new settings field needs a line in a migration file, and its default then stands in the model and in that file.
    *   The services need work this ADR only names: the version check at every `BEGIN`, and a refused version that ends the service or shows as a health state of its own.
    *   **Until v0.13.0 a database the Controller refuses stops new Recorders.** The Controller starts the Recorders and reads the database to do so. A running Recorder goes on, but its restart policy gives up after five failures, and after a reboot none comes back without the Controller. A step that failed or never ran therefore costs recordings from the next power loss on, and before v0.14.0 nothing rolls back by itself. Until both milestones are done, an update that carries a migration needs somebody who can reach the station, and the backup of question 5 is not optional.
    *   Something must stop the database clients, the Tier 2 ones included, and run the step before they start, in each way of starting them: compose, Quadlets and the units of v0.13.0. With a one-shot step ordered before them (question 3), the database clients wait for it at every start, even when nothing is pending; ADR-0037 counts starting without such a wait as a gain.
    *   Local tests run on a newer SQLite than the station's, so the upgrade test has to run in an image as well.
*   **With the acceptance these documents changed (2026-12-02):**
    *   ADR-0033: its closing sentence points here.
    *   ADR-0037: "Migrations rebuild tables" names this ADR instead of Alembic's batch mode, and `foreign_keys = ON` "on every connection" got its one exception, the connection that creates or migrates the schema.
    *   ADR-0023: how a settings field is added, renamed and given a new default.
    *   `services/database/README.md`: schema management names this ADR as the way from v0.9.0 on.
    *   The v0.9.0 milestone: the ADR-0039 task of Phase 1, the settings task of Phase 2 and the tasks of Phase 4.
    *   The v0.14.0 milestone, Phase 4: the order is stop the database clients, back up, migrate, start, health check. A failed step leads back to the previous images without a restore; a failed health check leads to the restore.
*   **These changed with the runner** (v0.9.0 Phase 4, 2026-12-05), because they describe what the code does:
    *   The "Schema Management" section of `services/database/README.md` and the docstring of `silvasonic.core.database.schema`: schema management no longer edits `schema.sql`, and nothing claims any more that an update stops every service.
*   **Still open:**
    *   The one-shot step as a unit in `deploy/`: question 3 names compose and a unit, and compose has it.
    *   The API service, web-mock and db-viewer answer `/healthy` themselves and do not read the health state of question 4.
    *   ADR-0016: only if question 8 is answered with a seeder that updates built-in profiles.

## 5. Questions for the Owner

**Answered on 2026-12-02.** Kyell accepted this ADR as it stands (translated: "yes, as described, and accept it") and did not answer the questions one by one. That reads as follows, and he can overrule any line of it:

| Question | Stands as |
| --- | --- |
| 1 Runner of our own | accepted: the exception to the house rule holds |
| 2 Named `CHECK` constraints | yes, in the baseline before the v0.9.0 tag |
| 3 Who runs the step | the recommendation: a one-shot container ordered before the database clients |
| 4 A refused version | built on 2026-12-05 as: the service stays alive and shows a health state of its own (below); not confirmed by Kyell yet |
| 5 Backup | the recommendation: the step writes one with `VACUUM INTO` |
| 6 Rollback by restore | accepted as §2 describes it; the rollout ADR of v0.14.0 states the loss and the procedure |
| 7 Complete settings rows | the recommendation: complete rows |
| 8 Built-in profiles | still open; the behaviour stays as it is |
| 9 `schema.sql` as a generated snapshot | agreed |

1.  **The exception to the house rule.** Is a runner of our own acceptable here? If not, the second choice is Alembic as a revision runner over hand-written SQL (§3), not its batch mode. The v0.9.0 tag sets no deadline for this: the baseline is the same SQL either way, and a later change of tool would stamp the existing databases.
2.  **Name the `CHECK` constraints in the baseline before the v0.9.0 tag?** It is a few lines of the baseline now and a rebuild of every table after the tag. A violated constraint then reports its name instead of its expression. It does not decide the tool. Recommendation: yes.
3.  **Who runs the step, and who stops the Tier 2 database clients, until the update procedure of v0.14.0 exists?** Recommendation: a one-shot container from an image the station already has, ordered before the database clients, in compose and as a unit; never the startup of a service. Order stops nothing, so whoever starts the update stops the Tier 2 database clients first, and the check at every `BEGIN` catches the one that was missed. ADR-0042 (systemd as supervisor, planned for v0.13.0) then keeps that order.
4.  **What does a service do with a version it refuses?** End the process, which is the fail-fast ADR-0030 words for a malformed schema and under `restart: unless-stopped` a restart loop; or stay alive with a health state of its own that the health check of v0.14.0 can read. Not decided here; today it soft-fails like a locked database.
    *   **Built in v0.9.0 Phase 4 as: stay alive, with a health state of its own.** The refusing connection reports the component `database_schema` for the whole process (`silvasonic.core.health.report_condition`), so `/healthy` answers 503 and the heartbeat carries the message that says what resolves it; the first transaction that finds the expected version clears it. Reasons: ending the process is a restart loop under `restart: unless-stopped` that tells an operator less than a named state, the Controller has to stay up to supervise the Recorders it already started, and the health check of v0.14.0 needs a state it can read. `podman-compose` does not read the exit code of the one-shot step, so this state is also how a failed step shows. Kyell can overrule it: ending the process instead is one place, where the session reports the refusal.
5.  **Who takes the backup until v0.14.0 does, and where does it live?** Recommendation: the step itself writes one with `VACUUM INTO` before it applies anything to a database that holds data. One copy, in the `database/` directory, replaced by the next run and counted in the free-space check; v0.14.0 reuses it and deletes it after a passed health check. A copy left lying moves the Janitor's fill levels against the recordings for good.
6.  **Rollback by restoring the backup.** Rows written between the backup and the restore are lost from the database; the audio files are not, and the Indexer registers them again. Is that acceptable? The rollout ADR of v0.14.0 has to state it either way, together with the restore procedure of §2.
7.  **Settings rows stay complete, so changed defaults reach new stations only.** The price is a line in a migration for every new field. The alternatives: no backfill, as the code works today, where a changed default also reaches every station whose row is older than the field; or rows that hold only what somebody set, which changes the seeder and lets a changed default reach every station that did not set the field. Recommendation: complete rows.
8.  **Built-in microphone profiles.** The seeder skips a profile that exists, so a corrected built-in profile never reaches an existing station. [ADR-0016](0016-hybrid-yaml-db-profiles.md) §4 names the remedy, an explicit migration script or deleting the profile by hand, and this ADR supplies the script: a data migration per correction. A seeder that updates `built_in` rows instead would amend ADR-0016. Not decided here; the behaviour stays as it is.
9.  **`schema.sql` as a generated snapshot** instead of retiring it (the milestone leaves both open). Agreed?
