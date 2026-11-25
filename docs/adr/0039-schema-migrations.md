# ADR-0039: Schema Migrations as Numbered SQL Files

> **Status:** Proposed • **Date:** 2026-11-25 • **Amends on acceptance:** [ADR-0023](0023-configuration-management.md), [ADR-0037](0037-sqlite-station-database.md)

## 1. Context & Problem

[ADR-0033](0033-unified-naming-and-global-identifiers.md) made its rename the last change done by editing the init schema: from the first release on, a schema change ships as a versioned migration, because a station in the field cannot be recreated. It left the tool to this ADR. [Milestone v0.9.0](../development/milestones/milestone_0_9_0.md) integrates the tool (Phase 4) and asks the same ADR how a new or renamed field in `settings` reaches an existing station (Phase 2). [Milestone v0.14.0](../development/milestones/milestone_0_14_0.md) builds the update on it: backup, migrate, restart, health check, and a rollback from the backup.

**Today (AS-IS):** half of the mechanism exists. The first connection to a new database file applies `schema.sql` in one `BEGIN IMMEDIATE` transaction and sets `PRAGMA user_version = 1`; a file with any other version stops the service (`silvasonic.core.database.schema`). What is missing is the step from one version to the next.

That step has to fit this engine, this schema and this device:

*   **`ALTER TABLE` does little.** SQLite renames a table or a column, adds a column and drops a column. A change of type, constraint or default needs the table rebuilt ([ADR-0037](0037-sqlite-station-database.md)). Adding a column is limited too: on a table with rows it accepts no expression default, no `NOT NULL` without a default and no `UNIQUE`, and a column that an index names cannot be dropped. The schema's generated identifiers and its `created_at` and `updated_at` columns all have expression defaults.
*   **The schema is written in SQL, not derived from the models.** It uses `STRICT` tables, unnamed column `CHECK`s, expression defaults, partial indexes and one trigger (`settings_revision`). The ORM models mirror it with Python-side types (`Uuid`, `Boolean`, `JSON`) whose SQLite names a `STRICT` table rejects.
*   **A rebuild collides with foreign keys.** With foreign keys on, dropping a table that rows of another table reference fails, and `PRAGMA foreign_keys` has no effect inside a transaction. A migration therefore needs a connection set up differently from the one every service gets.
*   **Several processes open the file:** the Controller, the Processor, BirdNET, later the API service, Weather and BatDetect. The Recorder does not, and nothing here may touch it.
*   **Nobody is at the device,** and it may have no network.
*   **Settings are JSON, one row per section,** validated by Pydantic models; the seeder inserts a section only when its row is missing ([ADR-0023](0023-configuration-management.md)). A new field with a default therefore already works. A renamed field does not: the model ignores the old key and fills the new one with its default, so the user's value is lost without an error.
*   **Development and station run different SQLite versions.** The interpreter uv installs brings 3.53; the images bring 3.40 ([ADR-0043](0043-python-3-14.md)). SQLite 3.53 accepts `ALTER TABLE` forms that 3.40 does not have, so a migration can pass every local test and fail on a station.

## 2. Decision

**We chose:** numbered SQL files, applied in order by a small runner in `silvasonic.core.database`, with the version in `PRAGMA user_version`. No migration framework and no new dependency.

**Reasoning:**

*   **It extends what exists.** The version counter, the creation of a new file under the write lock and the refusal of an unknown version are in place and tested. The runner adds the loop over the files that are still pending.
*   **A migration is written in the language of the schema.** A rebuild states the table as it shall be, copies the rows, drops the old table, renames the new one and creates its indexes and triggers again, as SQLite documents it. What the file says is what the table gets; nothing depends on what a tool reflects or renders (§3).

    ```sql
    -- 00NN_<what_changes>.sql — shape of a rebuild
    CREATE TABLE new_settings ( /* the table as it shall be */ ) STRICT;
    INSERT INTO new_settings (section, value, revision, updated_at)
        SELECT section, value, revision, updated_at FROM settings;
    DROP TABLE settings;                      -- takes its indexes and triggers with it
    ALTER TABLE new_settings RENAME TO settings;
    CREATE TRIGGER settings_revision /* as before */;
    ```

*   **Files.** `migrations/NNNN_<name>.sql` inside `silvasonic.core.database`, shipped as package data, so every image that can open the database carries them. The number is the version: a database at `user_version = N` has had files 1 to N applied. Numbers are contiguous and there are no branches. A file that was released is never edited.
*   **Baseline.** `0001_baseline.sql` is `schema.sql` as v0.9.0 releases it. `user_version = 1` already means exactly that, so nothing is stamped or converted. Until the v0.9.0 tag the baseline still changes (the rollups of Phase 3); from the tag on it is frozen. `schema.sql` stays as a generated snapshot of the newest version, as SQLite stores it; a test keeps it current. Nothing applies it: it is where the schema is read, and where a rebuild that forgot an index or a trigger shows up in review.
*   **A new database** is built by applying every file from 0001, by the first connection, as today. A new and an upgraded database then come from the same statements.
*   **An existing database is migrated by one step, never by a service.** One entry point (`python -m silvasonic.core.database.migrate`) applies the pending files and reports the result in its exit code. Services keep today's behaviour: they compare `user_version` with the newest file they ship and stop on any difference, which is the fail-fast [ADR-0030](0030-database-resilience.md) asks for. The caller stops the database clients first: a service checks the version only when it connects, so one that kept running would go on against a schema it does not know, and SQLite cannot prevent that. The update procedure of v0.14.0 calls the step between its backup and the restart. Until then, and under the systemd units of v0.13.0, something has to run it before the database clients start (§5).
*   **One transaction per file, under the one write lock.** The runner switches foreign keys off, then for each pending file: `BEGIN IMMEDIATE`, read the version again, run the statements, require an empty `PRAGMA foreign_key_check`, set `PRAGMA user_version`, `COMMIT`. Schema, data and version change together or not at all. The lock is the database's single write lock (ADR-0037): readers keep reading the old schema until the commit, writers wait for their busy timeout and then soft-fail (ADR-0030). Two steps started at once queue on that lock, and the second finds nothing pending.
*   **The Recorder is not involved.** It has no database access; the step neither stops nor restarts it. The step checks the free space first: a rebuild passes through the write-ahead log and the backup is a second copy of the file, and neither may take room the recordings need.
*   **Forward only.** There are no down scripts. A migration that fails rolls back; the database is at its previous version and the previous images still fit, so the price is a restart. A migration that succeeded on an update that then fails its health check is undone by restoring the backup taken before the step (v0.14.0); the previous images refuse the newer version until then.
*   **Settings rows are migrated in the same files.**
    *   Every field of a settings model has a default, and every reader builds the model from the row. A **new field** then needs no migration, and a **new section** arrives through the seeder. Two readers take a key straight from the row today (the Controller's `auto_enrollment`, the upload worker's station name) and move to the model.
    *   A **renamed, removed, moved or re-scaled field** is a data migration with SQLite's JSON functions, in the file of the release that changes the model. The trigger raises `revision`, so a client holding the old value in `If-Match` is refused. As an illustration, the rename ADR-0033 once made by hand:

        ```sql
        UPDATE settings
        SET value = json_remove(json_set(value, '$.overlap_s', json_extract(value, '$.overlap')), '$.overlap')
        WHERE section = 'birdnet' AND json_type(value, '$.overlap') IS NOT NULL;
        ```

    *   A **changed default** reaches new stations only. The seeder writes each section complete, so a value the user chose cannot be told from one the seeder wrote. If existing stations shall follow, a migration says so, for rows that still hold the old default.
    *   The same holds for every JSON column whose shape `silvasonic.core.schemas` defines (`microphone_profiles.config`, `recordings.analysis_state`).
*   **Tests.**
    *   Unit: the numbers are contiguous, every file splits into complete statements and uses no `ALTER TABLE` form the station's SQLite lacks, and the checksum of every released file is pinned.
    *   Integration, the upgrade test of Phase 4: apply `0001`, insert a frozen fixture with a row in every table and the settings as v0.9.0 seeds them, run the step. Then the version is the newest, `foreign_key_check` and `integrity_check` are clean, every table is still `STRICT`, no row is missing, the ORM reads every row, and every settings row validates against its model with unknown keys forbidden. That last check is what catches a rename without a migration.
    *   Integration: a file that fails leaves version and schema untouched.
    *   The upgrade test also runs once on the SQLite of an image, in the system tier.

## 3. Options Considered

| Criterion | Numbered SQL files (chosen) | Alembic, batch mode | yoyo-migrations | No tool, recreate |
| --- | --- | --- | --- | --- |
| `STRICT` and table rebuilds | Written by hand, as SQLite documents it | Rebuilds from the reflected table: `STRICT`, the unnamed `CHECK`s and the trigger of `settings` were gone afterwards | No rebuild support; by hand, as with plain files | Not needed |
| Foreign keys during a rebuild | The runner switches them off before the transaction and checks them in it | Left to the environment; with them on, the rebuild of `microphones` failed and left `_alembic_tmp_microphones` behind | Left to the migration; a pragma inside its transaction has no effect | — |
| Several services, one file | One step under `BEGIN IMMEDIATE`; services check `user_version` | The same design is possible; the version lives in a table `alembic_version` | Four tables of its own, one of them a lock beside SQLite's | The first connection creates |
| Station without network | Files in the package | Files in the package | Files in the package | — |
| Rollback after a failed update | A failed file rolls back whole; afterwards the backup | Whole only when the environment issues `BEGIN` itself; `downgrade()` exists and would go unused | A transaction per migration and rollback files; on SQLite not verified | Nothing to return to |
| Baseline for v0.9.0 | `schema.sql` becomes `0001`; `user_version = 1` already means it | A first revision that executes the same SQL | A first SQL file | — |
| Upgrade test | Apply `0001`, insert rows, run the step | The same, through Alembic's API | The same, through yoyo's API | None possible |
| Settings rows | JSON functions in the same file; SQL only | Python and SQL in one revision | SQL or Python steps | Settings are lost |
| Python 3.14 | Standard library only | Declares 3.14 and 3.15; ran here on 3.14 | Last release 2024-08; its documentation names nothing after 3.11; not run | — |
| To learn | SQLite's `ALTER TABLE` limits and the rebuild | The same, plus the environment, the revision graph and the precautions below | The same, plus its file headers, command line and lock | Nothing |
| New dependencies | None | `alembic`, `Mako` | `yoyo-migrations`, `sqlparse`, `tabulate`, `importlib-metadata` | None |

*   **Alembic with batch operations:** Rejected for the station. Of its three parts — revision runner, batch rebuild, autogenerate — only the first works on this schema as it is.
    *   **Batch mode** rebuilds a table from what SQLAlchemy reflects. On `settings` it dropped `STRICT` and the trigger silently and the `CHECK` with a warning; on `recordings` it dropped `STRICT` and the `CHECK`s and kept the expression default, the foreign key and both partial indexes. It can be made safe with five precautions: name every `CHECK` in the baseline, pass `sqlite_strict=True` to every batch call (it is not reflected), create triggers again by hand, declare new columns only with types `STRICT` accepts (`Boolean` failed with `unknown datatype`), and have the environment switch foreign keys off and issue `BEGIN` itself (with `transactional_ddl`, a failed migration then rolled back whole). Each is a rule a migration author has to remember, and three of them fail without an error.
    *   **Autogenerate** reported 42 differences between the models and an unchanged database, 39 of them column types: the models describe Python types, the schema storage types. It is usable only after the models are reworked to render the schema's own types.
    *   **Async** adds nothing either way: a migration is a one-off step and would run on a synchronous engine. Alembic's async template with `aiosqlite` was not tried.
    *   It remains the natural choice where `ALTER TABLE` does the work, such as a fleet server on PostgreSQL. The sibling project Arbosphere declares it as a dependency, so it is learnt there in any case.
*   **yoyo-migrations:** Rejected. It is the chosen option with a dependency in place of the runner: it tracks and applies files, and leaves the rebuild, the foreign keys and the `STRICT` rules to the author just the same. In exchange it brings four tables, one of them a lock of its own whose behaviour after a power loss its documentation does not describe, a last release in August 2024, and no stated support for Python 3.14.
*   **No tool, recreate the database:** Rejected, as ADR-0033 already did. A station would lose its detections, reviews, upload history, settings and users with every schema change.
*   **Any service migrates on its first connection** (as creation works today): Rejected. A schema change would be a side effect of a restart, possibly by an analysis worker and without a backup, and a failing migration would show as services restarting in a loop instead of one failed step.
*   **Down migrations:** Rejected. A down script runs only in an emergency and never against real data before that. Restoring a file is simpler, and the lifecycle test planned for v0.14.0 exercises it.
*   **Standalone runners shipped as a binary** (dbmate, goose, Atlas): Not examined.

**How this was checked** (2026-11-25, in scratch databases built from `schema.sql`; Python 3.14.10, SQLite 3.53.1, SQLAlchemy 2.0.48, Alembic 1.20.1 taken from the uv cache and not added to the lock):

*   Run: `user_version` and DDL roll back with their transaction; `PRAGMA foreign_keys` is ignored inside one; dropping a referenced table fails with foreign keys on; the limits of `ADD COLUMN` and `DROP COLUMN` named in §1; `DROP TABLE` removes the table's triggers; during a migration a reader sees the old schema and a writer gets `database is locked`; the JSON rename above, with the revision raised by the trigger; every Alembic result in this section.
*   Read, not run: SQLite's rebuild procedure and its statement that `ALTER COLUMN … SET NOT NULL` arrived with 3.53.0 (its `ALTER TABLE` documentation); yoyo's documentation and PyPI metadata. yoyo was not installed.
*   Not verified: anything on SQLite 3.40 itself, whose version is taken from ADR-0043; yoyo on Python 3.14 and on SQLite; how long a rebuild of a large table takes on the reference hardware and how much space it needs.

## 4. Consequences

*   **Positive:**
    *   A station keeps its detections, reviews and settings across an update; the database is never recreated again.
    *   No dependency is added, so nothing has to follow the next Python version.
    *   A migration reads like the schema, and a review of a rebuild compares two `CREATE TABLE` statements.
    *   A new and an upgraded database are built by the same statements.
    *   A failed migration costs a restart, not a restore.
*   **Negative:**
    *   **This departs from the house rule to prefer a focused library over utility code.** The runner is our own code, about a hundred lines (estimate), to maintain and to test. The reason is that no library examined does the hard part for this schema: the rebuild stays ours with each of them.
    *   A rebuild repeats the whole table definition by hand. A forgotten index or trigger is caught by the snapshot and the tests, not by the tool.
    *   The schema keeps two descriptions, the SQL and the ORM models, held together by hand and by a test, as today. Nothing generates a migration from a changed model.
    *   Migrations are SQL only. A change that needs Python, such as hashing, means extending the runner first.
    *   Numbers are linear: two branches that each add the next file collide after the merge, and one of them is renumbered.
    *   A rebuild of `recordings` or `detections` copies every row through the write-ahead log, takes time and space in proportion, and holds the write lock meanwhile (unmeasured). Where `ADD COLUMN` suffices, it is preferred.
    *   Something must run the step before the database clients start, in each way of starting them: compose, Quadlets and the units of v0.13.0. For a database that is current, services still start without waiting.
    *   Local tests run on a newer SQLite than the station's, so the upgrade test has to run in an image as well.
*   **On acceptance these documents change:**
    *   ADR-0033: its closing sentence points here.
    *   ADR-0037: "Migrations rebuild tables" names this ADR instead of Alembic's batch mode.
    *   ADR-0023: how a settings field is added, renamed and given a new default.
    *   `services/database/README.md`: schema management no longer edits `schema.sql`.
    *   The v0.9.0 milestone: the ADR-0039 task of Phase 1 and the settings task of Phase 2.

## 5. Questions for the Owner

1.  **The exception to the house rule.** Is a runner of our own acceptable here? If not, the second choice is Alembic with the five precautions of §3, and its first one has a deadline, see question 2.
2.  **Name the `CHECK` constraints in the baseline before the v0.9.0 tag?** It is a few lines of the baseline now and a rebuild of every table after the tag. It keeps Alembic possible, and a violated constraint then reports its name instead of its expression. Recommendation: yes.
3.  **Who runs the step until the update procedure of v0.14.0 exists?** Recommendation: a one-shot container from an image the station already has, ordered before the database clients, in compose and as a unit; never the startup of a service. ADR-0042 (systemd as supervisor, planned for v0.13.0) then keeps that order.
4.  **Who takes the backup until v0.14.0 does?** Recommendation: the step itself writes one with `VACUUM INTO` before the first pending file of a database that holds data, and v0.14.0 reuses it.
5.  **Rollback by restoring the backup.** Rows written between the backup and the restore are lost from the database; the audio files are not, and the Indexer registers them again. Is that acceptable? The rollout ADR of v0.14.0 has to state it either way.
6.  **Changed defaults reach new stations only.** Agreed?
7.  **Built-in microphone profiles.** The seeder skips a profile that exists, so a corrected built-in profile never reaches an existing station. A data migration per correction, or a seeder that updates `built_in` rows? Not decided here; the behaviour stays as it is.
8.  **`schema.sql` as a generated snapshot** instead of retiring it (the milestone leaves both open). Agreed?
