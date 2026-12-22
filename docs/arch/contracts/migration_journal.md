# Contract: `migration-journal`

> **Status:** Normative (**AS-IS**) · **Version:** `1.0.0`
> **Source Model:** `silvasonic.core.schemas.migration_journal.MigrationJournal`
> **JSON Schema:** [`contracts/migration-journal/schema.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/migration-journal/schema.json)
> **Authority:** [ADR-0056](../../adr/0056-station-state-layout-for-ab-updates.md) (§2.3, §2.4), [ADR-0042](../../adr/0042-native-units-rust-first.md) (B-2), [ADR-0039](../../adr/0039-schema-migrations.md)

## 1. Purpose (AS-IS)

`migration-journal.json` lives beside the station SQLite database at `<data_root>/database/migration-journal.json`, owned by the station user (`silvasonic`). It is written by `silvasonic.core.database.migrate` and read and appended to by `silvasonic.core.database.recover`.

Its purpose is to eliminate the gap between a schema migration and a release switch (or A/B slot fallback):

*   Before any migrating transaction commits, the migration step writes a durable `intent` entry naming the pre-migration backup.
*   After the transaction commits, the migration step marks that entry `applied` and prunes older backups in journal order.
*   At boot or rollback, `silvasonic-database-recover.service` (`python -m silvasonic.core.database.recover`) compares the database's `PRAGMA user_version` (`V`) against the release's head (`H`) and, when `V > H`, restores the single candidate backup named by the journal and appends a `restore` entry naming the entry it spent and the database file it set aside.

## 2. File Layout & Durability Invariant (AS-IS)

*   **Location:** `<data_root>/database/migration-journal.json` (in the same directory as `silvasonic.db` and its pre-migration backups and set-aside copies).
*   **Durable write protocol:** Every update is written to a fresh temporary file in `<data_root>/database/`, `fsync`ed, atomically renamed over `migration-journal.json` (`os.replace`), and followed by an `fsync` of `<data_root>/database/`.
*   **Intent-before-commit invariant:** The `intent` entry is durable on disk inside the migration's `before_apply` hook (under SQLite's `BEGIN IMMEDIATE` write lock, after `VACUUM INTO` writes the backup and before the first migration statement executes). If the journal cannot be written, the migration fails before it commits. A run with nothing pending or a new database (`user_version == 0`) writes nothing to the journal.
*   **Monotonic ordering by `seq`, never by clock:** Entries are numbered in writing order with strictly increasing positive integers (`seq`). "Newest" always means the highest `seq`, never the latest timestamp, because a Raspberry Pi without an RTC battery can write a later entry with an earlier wall-clock time.

## 3. Document Structure & Field Semantics (AS-IS)

Top-level object (`MigrationJournal`):

*   **`contract_version`** (optional integer `>= 1`, default `1`): Major version of the contract. Readers refuse only `contract_version > 1`.
*   **`entries`** (array of discriminated objects, default `[]`): Ordered log of `migration` and `restore` entries with strictly increasing `seq`.

### 3.1 `kind: "migration"` (`MigrationJournalMigrationEntry`)

*   **`seq`** (integer `>= 1`, required): Monotonic entry number in writing order.
*   **`kind`** (`"migration"`, required): Variant discriminator.
*   **`state`** (`"intent"` | `"applied"`, required): Starts as `"intent"` before commit, updated to `"applied"` after commit. Readers treat an `"intent"` entry whose `to_version == V` as applied.
*   **`from_version`** (integer `>= 1`, required): `PRAGMA user_version` before the migration.
*   **`to_version`** (integer `>= 2`, required): Target `PRAGMA user_version` after the migration.
*   **`backup`** (bare filename, required): Filename of the pre-migration backup in `<data_root>/database/` (no directory separators, no `.` or `..`).
*   **`release`** (optional string or `null`): Release identifier (`SILVASONIC_RELEASE_VERSION`) that ran the migration, if known.
*   **`recorded_at`** (UTC RFC 3339 timestamp, required): Informational timestamp when the `intent` entry was written.
*   **`applied_at`** (optional UTC RFC 3339 timestamp or `null`): Informational timestamp when `state` transitioned to `"applied"`.
*   **`hold`** (optional boolean, default `false`): When `true`, the recover unit refuses to restore this entry's backup (**AS-IS**). Setting `hold: true` from `install.py rollback --keep-database` is **TO-BE (P2)**; until P2, `install.py rollback --keep-database` does not write `hold: true` into `migration-journal.json`.

### 3.2 `kind: "restore"` (`MigrationJournalRestoreEntry`)

*   **`seq`** (integer `>= 1`, required): Monotonic entry number in writing order.
*   **`kind`** (`"restore"`, required): Variant discriminator.
*   **`spends_seq`** (integer `>= 1`, required): `seq` of the `migration` entry this restore spent. A spent migration entry is never selected as a recovery candidate again.
*   **`from_version`** (integer `>= 2`, required): `PRAGMA user_version` of the newer database that was set aside.
*   **`to_version`** (integer `>= 1`, required): `PRAGMA user_version` of the backup restored into place.
*   **`backup`** (bare filename, required): Filename of the backup copied into place.
*   **`set_aside`** (bare filename, required): Filename of the displaced database file set aside in `<data_root>/database/` (e.g. `silvasonic.db.rollback-<stamp>`).
*   **`release`** (optional string or `null`): Release identifier that executed the restore, if known.
*   **`recorded_at`** (UTC RFC 3339 timestamp, required): Informational timestamp when the restore completed.

### 3.3 Cross-Field Rules (AS-IS)

Enforced by the Pydantic model (and by runtime readers/writers):

1.  In a `migration` entry: `to_version > from_version`.
2.  In a `restore` entry: `spends_seq < seq` and `to_version < from_version`.
3.  Across `entries`: `seq` is strictly increasing (no duplicates, no out-of-order entries).
4.  When `spends_seq` refers to an entry still present in `entries`, that entry must have `kind == "migration"`. A `restore` entry whose spent migration entry was later pruned remains valid for as long as its `set_aside` file still exists on disk.

## 4. Pruning Semantics (AS-IS)

*   **Pre-migration backup pruning** (run by `migrate` after marking an entry `applied`):
    *   Once a later migration entry is `applied`, superseded uncommitted `intent` entries (unspent `intent` entries followed by any later migration entry—`applied` or committed-but-unmarked `intent`—whose `from_version < intent.to_version`) do not count toward the three kept backups; they and their files are removed.
    *   Among the remaining committed migration entries, the three with the highest `seq` are kept.
    *   Older entries are removed from `migration-journal.json` durably **before** their backup files are unlinked, so a crash between the two leaves an unnamed file (never restored) and never an entry without its file.
    *   Unnamed backups (written before the journal existed or left by a crash) count as older than every journal entry and are ordered among themselves by filename timestamp, collision counter, and mtime.
*   **Set-aside database pruning** (separate entry point `python -m silvasonic.core.database.migrate --prune-set-aside`, run after a completed update):
    *   Leaves exactly one set-aside database (with its `-wal` and `-shm`): the one named by the highest-numbered `restore` entry **whose file currently exists** on disk; if no `restore` entry names an existing file, the newest unnamed set-aside file by filename timestamp, counter, and mtime.
    *   A `restore` entry is retained in the journal as long as its `set_aside` file exists on disk or the migration entry it spent (`spends_seq`) is still in the journal, whichever lasts longer.

## 5. Compatibility (B-2, AS-IS)

Within major version `1`, readers ignore unknown fields at the top level and inside both entry variants (`MigrationJournalMigrationEntry` and `MigrationJournalRestoreEntry`), default an absent `contract_version` to `1`, and refuse only `contract_version > 1`. Both JSON Schema and Pydantic validate `valid_unknown_top_level_field.json` and `valid_unknown_nested_field.json`.
