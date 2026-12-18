# ADR-0056: The State Layout of a Station for A/B Updates

> **Status:** Proposed • **Date:** 2026-12-18 • **Decision:** open, the owner decides (questions in §5)
> **Adds fact notes to:** ADR-0042 (§2.4, §2.8) and ADR-0044 (§2.1, §2.3); their decisions stay
> **Related:** [ADR-0020](0020-resource-limits-qos.md), [ADR-0037](0037-sqlite-station-database.md), [ADR-0039](0039-schema-migrations.md), [ADR-0049](0049-reference-hardware-media-and-platforms.md)

This is a design. It changes no code, no test and no unit file. Line numbers are those of commit `7ee18234`; `install.py`, `migrate_station.py` and the unit files are the ones under `deploy/native/`.

## 1. Context & Problem

**AS-IS (2026-12-18).** A station is updated by a release tarball that `install.py` unpacks into `/opt/silvasonic/releases/<id>/` and activates by switching the symlink `/opt/silvasonic/current` (ADR-0042 §2.8). Read-only A/B operating system images (RAUC, [ADR-0044](0044-rollout-and-updates.md)) are deferred until after the MVP. Under A/B no installer runs on the device: whatever `install.py` does today must then be in the image, or be done at boot by a unit that is in the image, or lie on a partition both slots share.

An independent architecture review of the installation package (2026-12-18, verdict *sound with changes*) found that the release tree is immutable and reached through one path, and that the state around it is in the wrong places for that rule. Its findings F3 to F12 were read again against the code for this decision:

| Finding | At `7ee18234` | Read at | Answered in |
| --- | --- | --- | --- |
| F3 installer records beside the releases | **Confirmed.** `managed-host-files.json`, `preserved-host-files/` and `last-migration.json` lie in `/opt/silvasonic/` next to `releases/`, `current` and `previous`. | `install.py:154-156`, `:161-163` | §2.3 |
| F4 the active release is defined twice | **Confirmed.** One function maps release files to `/etc` paths, renders three kinds of file into one list (verbatim files, files derived from the host, foreign files it displaced), and they are written one by one after `current` has switched. | `install.py:3632-3713`, `:4436-4440`, `:7233-7234`, `:7305` | §2.7 |
| F5 (a) the way back for the database exists only in the installer | **Confirmed by reading, not run.** The migration step exits 4 on a database newer than its files; five units require the migration unit; the restore is a function of `install.py`. | `migrate.py:91`, `:401-402`; `silvasonic-api.service:12`; `install.py:5719-5795`, `:6141-6212` | §2.4 |
| F5 (b) the record is written after the migration | **Confirmed.** The migration runs, then the record is saved; without a recorded backup path no backup is selected. | `install.py:5561-5578`, `:5615`, `:5810-5811` | §2.3 |
| F6 migration beside running services | **Partly confirmed.** The installer runs the step through `runuser` while the old services run, so the unit's sandbox and limits do not apply. **Not confirmed:** rows lost between backup and migration. The backup is taken inside the migrating transaction's write lock, and a service refuses the database at its next transaction once the version differs. | `install.py:5561-5578`, `:7213-7234`; `schema.py:448`, `:457-458`, `:476-486`; `session.py:176-200` | §2.3, the migration before the switch |
| F7 every update restarts every Recorder | **Confirmed.** A Recorder matches a release only if its executable lies in that release's directory and reports its identifier, which is compiled in; the main path restarts every active unit. | `install.py:4762-4776`, `:7356`, `:7479-7488`; `scripts/build_release.py:634`; `crates/silvasonic-recorder/build.rs:5` | §5, question 3 |
| F8 one schema field, several meanings | **Confirmed, one part changed.** The contract calls it a minimum, the builder writes the head, the installer uses the previous release's value as a ceiling. Acceptance now requires equality (it accepted a newer database when the review was written). | `release.py:219-226`; `scripts/build_release.py:302-326`; `install.py:6020-6044`; `accept_station.py:2169-2194` | §2.5 |
| F9 the manifest cannot install a bundle without the installer's code | **Confirmed.** `target_os` is checked for being a non-empty string only; the path mapping, the unit names and the Caddy floor are code; the virtual environment is tied to an absolute prefix. | `install.py:1240-1243`, `:3645-3688`, `:6736`, `:82`; `scripts/build_release.py:985-991` | §2.9 |
| F10 authenticity | **Not a question of where state lives; partly re-read.** The builder takes its build time from `SOURCE_DATE_EPOCH` when it is set; the bundle workflow does not set it (searched: no match), runs on a manual dispatch as well as on a tag, and asks a person to compare the checksum; `install.py` has no checksum argument (searched: no match). `fetch_release.py` was not opened. | `scripts/build_release.py:1220-1225`; `.github/workflows/stage2-bundle.yml:16-18`, `:701` | outside this ADR: §2.11 |
| F11 no path from the bundle to a fresh station | **Confirmed.** The user is created by the cut-over tool with `useradd --system` and no fixed number; the Gateway login and the fleet files are written only there; data directories come from the units' `ReadWritePaths=`; no `sysusers.d` file exists in the repository; the Wi-Fi watchdog is installed by the prototype playbook into `/usr/local/sbin`. | `migrate_station.py:4149-4161`, `:4184-4320`; `install.py:3347-3371`, `:4270-4289`; `deploy/prototype/station.yml:2814-2833`; `deploy/wifi-watchdog/silvasonic-wifi-watchdog.service:13` | §2.6 |
| F12 models keyed by path | **Confirmed, one consequence corrected.** A differing file at the same path is replaced (the old one kept as `.replaced-<stamp>`), before the migration and the switch; a rollback stages no models; download and archive parsing run in the root installer. **Not confirmed:** that the older release then analyses with the newer bytes. Both workers check their pinned SHA-256 before loading and stop on a difference, so the older worker does not start. | `install.py:2742-2762`, `:2857-2861`, `:7186-7198`, `:6215-6529`, `:2320`, `:3052`; `services/birdnet/.../models.py:56-66`, `service.py:850`; `services/bats/.../model.py:128-137` | §2.8 |

Three more facts of the code shape the decision:

- **A service accepts exactly one schema version.** `check_version` raises on any difference between `PRAGMA user_version` and the code's head, at connect and at every transaction (`schema.py:476-486`, `session.py:153`, `:176-200`). No code path lets an older release run on a newer schema.
- **The station identifier lives in the database.** The Controller's seeder generates a UUIDv7 into the `station` settings row when the row has none (`services/controller/.../seeder.py:105-113`, `:208-214`). A station whose database is recreated is a new station to the fleet.
- **The Recorder reads nothing but its binary, its configuration file and its data directory.** `station.env` is optional for it, it has no ordering on the service target, the network or time (`silvasonic-recorder@.service:25`, `:39-43`, `:123`).

Measured on the first native station (2026-12-17/18): the cut-over cost one recording gap of 15 s; a reboot and a power cut came back by themselves (boot about 20 s, the Recorder started by udev, a gap of about 17 s); the first update through the installer took 96 s with a Recorder stop of 0.24 s. A Raspberry Pi 5 without an RTC battery boots at its last saved time. Today the operating system and the data share one ext4 file system; the default station is a Pi 5 with 4 GB and an SD card ([ADR-0049](0049-reference-hardware-media-and-platforms.md)).

**The problem.** A second station is about to be provisioned from the bundle ([ADR-0042 §2.9](0042-native-units-rust-first.md), Stage 4). Every station built on today's layout carries a user with a number of its own, identity mixed with other files, records beside the code and a database whose way back depends on an operator. Each of these is a migration per station later, and one of them (F5) is a defect today, with or without A/B.

## 2. Decision

**TO-BE. We chose:** every file a station holds belongs to exactly one of four classes, each class has one place, and the pieces that are in the wrong place today move now, on the single-partition station, in seven packages (§6). RAUC, partitions and images are not built; §2.11 says what waits for them.

### 2.1 Four classes

| Class | What it is | Who writes it | Where it lives |
| --- | --- | --- | --- |
| **image** | Code, units, default configuration. The same bytes on every station of one release. | The release build. Never written on the station after it is verified. | `/opt/silvasonic/releases/<id>/`, reached only through `/opt/silvasonic/current`. Under A/B: the slot. |
| **identity** | What makes this station this station and nothing else: identifier, keys, credentials, logins, network. Small, rarely written. | Provisioning and the owner's commands, as root. No service writes it. | `/etc/silvasonic/`, which holds identity and operator settings and nothing else. Under A/B: a root-owned directory both slots share, mounted at that path (on which partition: §5, question 4). |
| **operator settings** (a sub-class kept with identity, not a fifth place) | What the operator chose for this station and no release decides: today four keys, `SILVASONIC_API_WRITES_ENABLED` and `SILVASONIC_ARCHIVE_BUDGET_{BYTES,START,END}`. Not identity, because two stations may carry the same values; not an image default, because a release must not reset them. | The operator, as root, and the cut-over tool once. No install, update or rollback rewrites them; no service writes them. | `/etc/silvasonic/station.env`, verbatim. Under A/B: in the directory of identity, so they survive a slot switch and a rollback as identity does. |
| **data** | What the station produces and what an update needs to remember: database, recordings, models, the migration journal and its backups, the installer's records. | The services (unprivileged) and the installer (root), each in its own directory. | `/var/lib/silvasonic/` (services) and `/var/lib/silvasonic-install/` (installer). Under A/B: the data partition. |
| **derived** | What can be made again from image, identity, data and the host at every boot. | A unit of the release or `tmpfiles.d`, at boot. | `/run`. Never `/etc`. |

Three rules follow, and every later package is checked against them:

1. **Nothing but a release lies under `/opt/silvasonic`.** No record, no marker, no preserved file.
2. **`/etc/silvasonic` holds identity and operator settings only.** A file there is one of the two or it is not there.
3. **The Recorder depends on the image and on its own data directory, and on nothing else of any class.** No identity file, no record, no derived file and no unit of this ADR is ordered before it.

### 2.2 The inventory

"Tarball only" means: needed by `install.py` on a mutable operating system, absent in an image.

| Item | Class | Today | Target |
| --- | --- | --- | --- |
| Release tree (binary, interpreter, virtual environment, web build, `share/`, `deploy/`, `manifest.json`, `release.env`) | image | `/opt/silvasonic/releases/<id>/` (`install.py:161`; `scripts/build_release.py:1352`) | unchanged |
| `current` | image | symlink in `/opt/silvasonic` (`install.py:162`) | unchanged; a fixed link in an image |
| `previous` | image, tarball only | symlink (`install.py:163`) | unchanged; the other slot under A/B |
| Default configuration (`share/config`, `share/openapi.yaml`) | image | read from `current` (`silvasonic-controller.service:29`, `silvasonic-api.service:31`) | unchanged |
| Unit, target, slice, udev, journald and Caddy drop-in files | image (verbatim) | copies in `/etc` (`install.py:3649-3688`) | reached through `current` (§2.7) |
| `tmpfiles.d/silvasonic.conf` | image (verbatim) | rendered with owner and runtime path (`install.py:3606-3629`) | verbatim on a standard station and in an image, once the user is fixed (§2.6); still rendered on a host that deviates (next rows) |
| `sysusers.d/silvasonic.conf` | image (verbatim) | does not exist; user from `useradd` (`migrate_station.py:4149-4161`) | new (§2.6) |
| Enablement of `silvasonic.target` | image | link in `/etc` through `systemctl enable` (`install.py:6731`) | a link the image ships; the installer keeps `systemctl enable` |
| `station.env`: data root, runtime path | image default | `/etc/silvasonic/station.env`, written by `init-env` when the file is absent (`install.py:6532-6561`), required by two units (`silvasonic-database-migrate.service:23`, `silvasonic-fleet-agent.service:34`) | the units' built-in defaults; the two lines are an optional override on a host that deviates, tarball only |
| `station.env`: `SILVASONIC_API_WRITES_ENABLED`, `SILVASONIC_ARCHIVE_BUDGET_{BYTES,START,END}` | operator settings | the same file: the cut-over tool appends each of the four keys the Stage 1 `.env` set (`migrate_station.py:90-94`, `:4751-4773`). The Station API reads the first, default `False` (`services/api/src/silvasonic/api/settings.py:149-156`); the Controller's seeder reads the other three, all or none (`seeder.py:505-525`). Both units read the file and neither sets a key (`silvasonic-api.service:26-36`, `silvasonic-controller.service:34`) | unchanged in place: `/etc/silvasonic/station.env`, verbatim, on every station. The file exists where the operator or the cut-over tool set a key; no install, update or rollback rewrites it (§2.6) |
| `10-silvasonic-station.conf` drop-ins | host override, tarball only | rendered for every unit (`install.py:3215-3297`, `:3589-3603`, `:3696-3701`) | written only where user, data root or runtime path deviate from the defaults, together with the two path lines of `station.env` and a rendered `tmpfiles.d` file (§2.6); none on a standard station |
| `20-silvasonic-ram.conf` | derived | rendered once from `/proc/meminfo` into `/etc` (`install.py:3703-3711`) | set at every boot (§2.7) |
| `/etc/caddy/Caddyfile` | derived from the Caddy version | rendered at install (`install.py:437-449`, `:3675-3676`) | unchanged on a tarball station; fixed at image build under A/B |
| Encryption key | identity | `/etc/silvasonic/credentials/encryption-key` (`install.py:3515-3586`) | unchanged |
| Fleet token, `fleet.env` | identity | `/etc/silvasonic/credentials/fleet-token`, `/etc/silvasonic/fleet.env`, written by the cut-over tool only (`migrate_station.py:4297-4320`) | unchanged path; a command of the installer sets them (§2.6) |
| Gateway login | identity | `/etc/silvasonic/gateway.env`, cut-over tool only (`migrate_station.py:4270-4281`) | unchanged path; a command of the installer sets it |
| Station identifier | identity | database row only (`seeder.py:208-214`) | `/etc/silvasonic/station-id`; the database row stays the copy the services read (§2.6) |
| Network-helper opt-in | identity | enablement link of its own `[Install]` (`silvasonic.target:5-6`, `silvasonic-network-helper.service:76-77`) | marker `/etc/silvasonic/network-helper.enabled` with `ConditionPathExists=`; the unit joins the target's `Wants=` and loses its `[Install]`, which is how the fleet agent is built (`silvasonic-fleet-agent.service:11`, `silvasonic.target:13`); §2.6 |
| Wi-Fi profiles and country, host name, machine id, SSH host keys, remote-access node state, later TLS keys | identity, outside the package | the operating system's own paths; not written by this repository's installer | named here so the image design persists them (§2.11) |
| Cut-over state | none | `/etc/silvasonic/stage2-migration/**` (`migrate_station.py:65`) | deleted when the fallback window closes; until then the one exception to rule 2 |
| Database, `-wal`, `-shm` | data | `<data_root>/database/` (`silvasonic-database-migrate.service:26`, `:59`) | unchanged |
| Pre-migration backups, set-aside databases | data | beside the database, three backups kept (`install.py:157-158`, `:5373-5434`, `:5719-5732`) | unchanged in place; named by the journal and pruned by the migration step in the journal's order (§2.3) |
| Migration record | data | `/opt/silvasonic/last-migration.json` (`install.py:156`) | `<data_root>/database/migration-journal.json`, written by the migration step (§2.3) |
| Recordings, segment journals | data | `<data_root>/recorder/` (`silvasonic-recorder@.service:123`) | unchanged |
| Recorder configuration, module markers | data | `<data_root>/config/` (`silvasonic-controller.service:74`) | unchanged |
| Worker and service state | data | `<data_root>/{controller,processor,birdnet,bats}/` (`silvasonic-processor.service:73`) | unchanged |
| Network-helper state | data | `<data_root>/network-helper/`, root-owned `0700`, created by the unit's `StateDirectory=`, which is always below `/var/lib` (`silvasonic-network-helper.service:26-27`, `:35`) | the same directory, created by `tmpfiles.d`; the unit drops `StateDirectory=` (§2.6) |
| Models | data | `<data_root>/models/<path>` (`install.py:2817-2821`) | `<data_root>/models/sha256/` by content (§2.8) |
| Host-file list, pending markers, preserved foreign files | data, tarball only | `/opt/silvasonic/managed-host-files.json`, `preserved-host-files/` (`install.py:154-155`, `:3831`) | `/var/lib/silvasonic-install/` (§2.3) |
| Journal of systemd, saved clock, Caddy state | data, outside the package | `Storage=persistent` (`50-silvasonic.conf:8`), `ReadWritePaths=/var/lib/caddy` (`caddy.service.d/silvasonic.conf:45`); the saved clock is the time-sync daemon's own file | named here; must be on the data partition, or a slot boots at its build time |
| Runtime directories, status files, start counters | derived | `/run/silvasonic/**` and `/run/silvasonic-network-helper` by `tmpfiles.d` (`tmpfiles/silvasonic.conf:13-22`); `/run/caddy` by `RuntimeDirectory=` (`caddy.service.d/silvasonic.conf:20`) | unchanged |
| Locks, staging directories | derived / transient | `/run/silvasonic-install.lock` (`install.py:164`), `.staging-*` (`install.py:1860`) | unchanged; stale staging directories are removed at the start of an install |

### 2.3 Records, and the intent before a migration

**The migration journal.** The step that migrates (`python -m silvasonic.core.database.migrate`) writes its own record, because every migration passes through it: the installer calls it (`install.py:5561-5578`) and the unit calls it at boot (`silvasonic-database-migrate.service:26`). The step already has the place for it: a hook that runs after the backup is written and before the first statement, inside the write lock (`migrate.py:269-271`, `:285-290`; `schema.py:457-458`).

- File: `<data_root>/database/migration-journal.json`, owned by the station user, beside the database it describes. It is a new contract, `migration-journal`, with its model in `packages/core` and tolerant reading as every contract (ADR-0042 §2.7).
- One entry per run that had something to apply: version before, version the run goes to, the backup's file name (a bare name in the same directory), the release that ran it, the time, and a state: `intent`, then `applied`. Entries are appended and numbered in the order they are written. "Newest" in this ADR means the highest number, never the latest time: a board without an RTC battery can write a later entry with an earlier time (§1).
- **Invariant:** the entry in state `intent`, naming the backup, is durable (written to a temporary file, synced, renamed, directory synced) before the migrating transaction commits. A reader treats an `intent` whose target version equals the database's version as applied. There is then no moment at which a migrated database has no recorded backup, whoever started the step and wherever the power fails.
- **Pruning follows the journal and moves into the step.** Today the installer prunes after the step and keeps three backups, newest first by the time stamp in the file name and then by the file's modification time (`install.py:157`, `:5336-5349`, `:5373-5395`, `:5701-5710`); the step itself removes only the `.partial` leftovers of an interrupted backup (`migrate.py:159-164`). That is the clock again, which can put a newer backup behind an older one, and it is code that does not run under A/B. The migration step prunes instead, after its entry is `applied`: it keeps the backups of the three migration entries with the highest numbers, of which its own is one, and for every older entry removes the entry from the journal first and the backup after it. A crash between the two leaves a file without an entry, which is never restored (§2.4), and never an entry without its file. A backup that no entry names, written before the journal existed or left by such a crash, counts as older than every entry; among themselves these files keep today's order. A pruning that fails is reported and fails nothing, as today (`install.py:5711-5714`). An entry is kept as long as its backup exists.

**The migration before the switch runs under the service manager (F6).** On the tarball path the order stays as ADR-0039 §2 changed it on 2026-12-06 and as ADR-0042 §2.8 step 2 states it: the new release's step runs before `current` switches, the old services keep running, and a step that fails leaves them as they were. What changes is how the installer starts it: as a transient unit that carries the migration unit's user, limits and sandbox (`silvasonic-database-migrate.service:16-17`, `:29-34`, `:37-59`), no longer through `runuser` from the root shell (`install.py:5561-5578`). ADR-0042 §2.8 step 2 and `docs/arch/contracts/release_manifest.md` §2 step 5 already say "via a systemd oneshot unit"; the code follows the text. The step is then held to `MemoryMax=256M` and `IOWeight=100` beside a capture slice at weight 1000 (`silvasonic-capture.slice:25-26`), where today nothing bounds it.

Stopping the service target before the step was considered and is not done. Readers go on reading until the commit; from the commit on the old services refuse the database (`schema.py:476-486`) until the restart that follows in any case. Stopping first would add the whole length of backup and migration as downtime of API, indexing and analysis and would save no row, because the backup is taken under the write lock (`schema.py:448`, `:457-458`). Neither choice touches a Recorder: the target contains none (`silvasonic.target:13`). Under A/B the step can only run after the switch, in the migration unit at boot; journal and recover unit are the same in both orders.

**The installer's records.** They are trusted by a root process that deletes the files they list, so they cannot lie in a directory the station user owns. They move to `/var/lib/silvasonic-install/` (`root:root`, `0700`): the host-file list with its pending markers, the preserved foreign files, and the release switch in progress (from, to). `last-migration.json` is not moved; the journal replaces its schema half and the switch record its release half. `/opt/silvasonic` then holds releases only.

**Pending markers need no reader at boot.** A boot rebuilds the service manager's state and starts the enabled target, which is what `reloads_pending` and `stage2_start_pending` ask for. Each marker is stored with the boot identifier under which it was set; the installer treats a marker from an earlier boot as satisfied and re-applies host files, which is idempotent. What a boot cannot repair by itself is unit files of two releases side by side; §2.7 removes that state instead of repairing it.

### 2.4 What restores a consistent state at boot

**A unit in every release: `silvasonic-database-recover.service`.** A oneshot with `RemainAfterExit=yes`, run as the station user with the sandbox of the migration unit and write access to the database directory only. The migration unit requires it and is ordered after it; the five database clients require the migration unit as today. It is the "early one-shot boot unit" of [ADR-0044 §2.3](0044-rollout-and-updates.md) step 6, built for the tarball path first. No code of ours runs as root for it.

It compares the head `H` of the release it belongs to with the version `V` of the database and reads the journal.

| Found | It does | Result |
| --- | --- | --- |
| no database file | nothing; the first connection builds the schema | success |
| `V <= H` | nothing, whatever the journal holds: an open `intent` is then a migration that did not commit, or one that committed and was not marked, and neither is undone; going forward is the migration unit's job | success |
| `V > H`, and the candidate entry (below) started from a version `<= H`, is not on `hold`, and its backup is a regular file in the database directory that reports the entry's version | sets the database, its `-wal` and `-shm` aside under dated names, copies the backup into place (temporary file, sync, rename, directory sync), checks the version, appends a `restore` entry naming the entry it used and what was set aside | success; the migration unit then finds `V <= H` |
| anything else with `V > H` | nothing | failure |

**One candidate, never a search.** The journal can hold several entries, because backups are kept. Exactly one of them may be used: the entry of the run that produced the database as it is, which is the newest migration entry, by its number, whose target version equals `V` (an `intent` at that version counts as applied; entries of runs that did not commit have another target and are passed over). A `restore` entry spends the entry it names, and a spent entry is never the candidate again. If the candidate is spent, on `hold`, started above `H`, or has a backup that fails a check, the unit refuses. It never falls back to an older entry: after a migration, a rollback and the same migration again, weeks later, the first run's backup still lies in the directory, and restoring it in place of the second run's would drop those weeks without a word.

**What it refuses**, each with an exit code of its own and one log line that says what resolves it:

- a database newer than the code without a candidate: no entry has `V` as its target, or the one that has is spent. It never substitutes an unrecorded backup, the installer's rule today (`install.py:5805-5811`, `:6064-6076`), and never an older recorded one;
- a candidate whose backup is missing, a symbolic link, outside the database directory, of another version than recorded, or without the station's `application_id`;
- a candidate marked `hold`, which `rollback --keep-database` sets: the operator chose to keep the newer database and services stopped (`install.py:6373-6400`);
- too little free space for the copy by the migration step's own rule (ADR-0039 §2: nothing may take room the recordings need);
- a database another process holds the write lock on.

It never deletes a file, never runs a migration, never downgrades a schema, never touches a recording, a Recorder or its configuration, never changes `current` or a slot, never needs the network.

On refusal the database clients stay down, as they do today when the migration step exits 4, and the Recorder records. The difference to today is that the common cases restore by themselves: a power cut between migration and switch (F5 a), a migration whose record was never written (F5 b, closed by §2.3), and later a slot that rolled back.

**One chain for tarball and slot.** `install.py rollback` and the installer's automatic rollback stop the service target, switch `current`, and restart the recover unit, the migration unit and the target. The restore inside `install.py` stays only for a rollback to a release that does not ship the unit, and goes when no such release can be `previous` any more.

### 2.5 The schema range of a release

The manifest states two numbers (release-manifest 1.2.0, added fields):

- **`schema_version`**, the head: the `user_version` this release's migration step produces and its services require. It replaces `min_schema_version`, whose value is the head already (`scripts/build_release.py:302-326`). Readers take `schema_version` and fall back to `min_schema_version` for a release built before the change; the builder writes both for as long as an installer without the new name can meet the bundle.
- **`min_compatible_schema_version`**: the lowest head of an older release that may run against this release's schema without a restore. Default and only value for now: equal to `schema_version`, meaning no older release may. The migration step copies it into its journal entry, because under A/B the older slot cannot read the newer slot's manifest.

| Who | When | Checks |
| --- | --- | --- |
| Release build | build | `schema_version` equals the number of migration files; the minimum is not above it |
| Installer | before it unpacks | refuses an install whose `schema_version` is below `V`, and names `rollback`; today this fails later, in the migration step (`install.py:5587-5593`) |
| Migration step | every run | refuses `V > H` with exit 4 (`migrate.py:401-402`), unchanged |
| Recover unit | every boot, every rollback | `V > H`: restore or refuse (§2.4) |
| Every database client | every connection and transaction | `V == H` (`schema.py:476-486`), unchanged |
| Acceptance | after an update | `V == schema_version` (`accept_station.py:2169-2194`) |
| Rollback planner (installer; later the update control) | before a rollback | says whether the database will be restored and from which time, before anything changes (`install.py:5876`) |

A minimum below the head would let a rollback keep the database. No code can use that today, because a service accepts one version only. Whether to build it is the owner's (§5, question 2); the field exists so that a later release can state it without a new contract.

### 2.6 Users, directories and mounts

- **`sysusers.d/silvasonic.conf`** in every release creates user and group `silvasonic` with the **fixed number 450** for both, home `/var/lib/silvasonic`, no login shell. Two images built on different days then agree on who owns the data partition. Supplementary groups stay per unit (`silvasonic-recorder@.service:87`). The number is taken from the middle of the system range; which numbers the distribution's tools hand out first was not checked (§7). It can be changed until the first image ships and never after. A station whose user exists is meant to keep its number: the first station keeps the one `useradd` gave it until it is reflashed.
- **`tmpfiles.d/silvasonic.conf`** gains the data root and its directories (`recorder`, `config`, `config/recorder`, `database`, `models`, `controller`, `processor`, `birdnet`, `bats` for the station user; `network-helper` `0700 root`), beside the runtime lines it has. The installer stops deriving directories from `ReadWritePaths=` (`install.py:3347-3371`): the file names them. The network helper's unit drops `StateDirectory=silvasonic/network-helper` and its mode line (`silvasonic-network-helper.service:26-27`) with it: on a host with another data root they would create an unused `/var/lib/silvasonic/network-helper` at every start of the helper, beside the directory the rendered file names.
- **A host that deviates keeps all of its override or none of it.** Where `station.env` names another data root or runtime path, or the data root belongs to another user (a general Linux host, [ADR-0049 §2.4](0049-reference-hardware-media-and-platforms.md)), the installer writes three things together, as it does today: `station.env`, the `10-silvasonic-station.conf` drop-ins with the rewritten paths, and `tmpfiles.d/silvasonic.conf` as a real file rendered from the release's file, with the data-root lines rewritten as the runtime lines are today (`install.py:3606-3629`), in place of the link of §2.7. The drop-ins add `RequiresMountsFor=` for the data root they name. Without the rendered file the drop-ins would point at directories nothing creates, and the units would fail in their namespace set-up. `station.env` has no key for the user and gets none: the installer takes the station user from the owner of the data root, as today (`install.py:890-917`). For this one file such a host keeps a copy and with it the window of §2.10; a standard station and an image have no path line in `station.env`, no drop-in and no rendered file.
- **`RequiresMountsFor=/var/lib/silvasonic`** on every unit that reads or writes there, the Recorder included. No unit has it today (searched: no match in the repository's units). The leading `-` on the Recorder's data path goes with it. It was put there for Stage 1 stations that kept their workspace elsewhere, so that a missing path is skipped at start and does not fail the unit (`silvasonic-recorder@.service:118-123`). Once `tmpfiles.d` creates the directory and the mount is required, a missing directory is a fault the unit's state should show. What the Recorder itself does without a writable data directory was not verified (§7).
- **`station.env` becomes optional in every unit, and stays the place of the operator's settings.** No unit needs the file to start: data root and runtime path are the units' defaults. The four operator keys of §2.1 stay in it on every station, so a standard station has the file if the operator or the cut-over tool set one of them, and none otherwise. No install, update or rollback writes these keys: `init-env` writes the file only when it is absent (`install.py:6532-6561`), and the command that writes path lines on a deviating host keeps every other line as it is.
- **The two path keys become optional inside the file as well.** A standard station whose operator set a key has a `station.env` without `SILVASONIC_DATA_ROOT` and `SILVASONIC_RUNTIME_PATH`, and today three readers refuse exactly that file. The installer's reader raises a precondition error for the missing keys (`install.py:938-944`), and `install`, `rollback` and `init-env` all call it (`install.py:6544`, `:6833`, `:7606`). Station acceptance reports each key as missing (`accept_station.py:1598-1600`). Recorder acceptance raises (`accept_recorder.py:326-328`). All three take the units' defaults for a key that is absent, as for a file that is absent: `/var/lib/silvasonic` and `/run/silvasonic` (`silvasonic-api.service:28-29`). A key that is present is validated as today.
- **On a fresh station domain writes are off.** The default comes from the image: `API_WRITES_ENABLED` is `False` in the Station API's settings, which name the reason, sign-in with roles is not yet enforced on domain routes (`services/api/src/silvasonic/api/settings.py:149-156`). No unit sets the key, and neither `init-identity` nor the installer writes it. Such a station reports `writes_enabled: false` (`services/api/src/silvasonic/api/routes/meta.py:22-32`) and answers a domain write with `403 writes_disabled` (`services/api/src/silvasonic/api/writes.py:47-61`) until the operator puts `SILVASONIC_API_WRITES_ENABLED=true` into `station.env`. The archive budget is the same: none is seeded until the operator sets all three keys (`seeder.py:505-525`).
- **Identity gets commands of its own:** `install.py init-identity` (station identifier, encryption key), `set-gateway-login`, `set-fleet`, `set-network-helper on|off`. They are what a fresh station needs instead of the cut-over tool. `init-identity` writes `/etc/silvasonic/station-id` from the database row when the station has one, and generates it otherwise; the Controller's seeder takes the file's value when it creates the row. A database that already holds an identifier is never rewritten.
- **The network helper's switch moves in one step, and a station that has it on keeps it on.** The helper is outside the target's `Wants=` today so that its own `[Install]` can switch it (`silvasonic.target:5-6`, `:13`); with the marker it joins `Wants=` and is skipped while the marker is absent. The first install that ships the marker writes it when it finds the unit enabled and leaves the enablement link where it is: the link is removed only after the verification that follows the switch has passed, so a rollback out of a failed verification returns to a release that still finds its helper enabled. A later rollback to a release whose target does not name the helper in `Wants=` puts the link back when the marker is present, because that release does not read the marker. The cut-over tool, which re-enables the unit today (`migrate_station.py:4928-4930`), writes the marker. Acceptance reads the marker where it asks `is-enabled` today (`accept_station.py:2368`) and treats a helper without marker as it treats the fleet agent without `fleet.env` (`accept_station.py:1378-1383`).

### 2.7 Host files: verbatim and derived

**Verbatim** files are the same bytes on every station of a release: units, target, slices, the udev rule, `tmpfiles.d`, `sysusers.d`, the journald drop-in, the Caddy drop-in. **An image can ship every one of them**, under the operating system's vendor directories.

On a tarball station they stop being copies. The installer places a symbolic link per file in the host directory, pointing into `/opt/silvasonic/current/deploy/…`. The set of links changes only when a release adds or removes a host file; the content changes with `current`. **The switch of `current` is then the only switch**, followed by one reload of the service manager. A power cut at any point leaves the unit files of exactly one release, and the boot loads them. This is the mechanism the Recorder already depends on: its unit and the udev rule call `/opt/silvasonic/current/bin/silvasonic-recorder` (`silvasonic-recorder@.service:43`, `90-silvasonic-recorder.rules:27`).

That the service manager of Debian 13 loads linked unit files, a linked template unit and linked drop-ins through `current` is **not verified**; package P6 proves it in the station in a box before anything else. If it does not hold, the copies stay and the cost named in §2.10 stays with them.

**Derived** files depend on the host:

| File | Depends on | Made | An image ships |
| --- | --- | --- | --- |
| Worker memory class | the board's RAM | at every boot, by a oneshot of the release ordered before the two workers and before nothing else, through the service manager's own runtime properties under a memory condition; the units carry the 4 GB values, so a station where the oneshot fails runs with the safe class | the oneshot |
| `Caddyfile` | the Caddy version (`install.py:432-449`) | at install on a tarball station; at image build under A/B | the rendered file |
| Runtime directories | nothing | at boot by `tmpfiles.d` | the `tmpfiles.d` file |
| `10-silvasonic-station.conf`, and the rendered `tmpfiles.d/silvasonic.conf` beside it | a user, data root or runtime path that deviates | at install, tarball only | nothing |

A generator of the service manager is not used for the memory class: generators run before any unit is loaded, so their run time would be added to the time before the Recorder starts, at every boot.

The manifest lists every host file with its source, its destination and its class (§2.9). The installer's path table (`install.py:3645-3688`) becomes data.

### 2.8 Models by content hash

- **Store:** `<data_root>/models/sha256/<first two hex digits>/<sha256>`, one file per content, never replaced. The manifest's `models` list already carries each file's `sha256`; the workers already carry the same pins (`services/birdnet/.../models.py:48-66`, `services/bats/.../model.py:128-137`).
- **Lookup:** a worker opens the file for its pinned hash and checks it as today. Where a runtime needs a file name, the worker links the name to the store in its own runtime directory, which is derived.
- **Fetch:** one fetcher in `packages/core`, given a manifest, run as the station user. The installer starts it as a transient unit, as it starts the migration before the switch (§2.3): the station user, the network allowed, write access to `<data_root>/models` only, and the analysis workers' CPU and I/O weights (`silvasonic-birdnet.service:46-50`), a twentieth of capture's. Its memory ceiling is set in P7 from a measured fetch. No download and no archive is opened by root, and `runuser` is used for neither step. Because nothing is replaced, the models of the next release can be fetched while the current one runs.
- **Across a rollback:** both releases find their own bytes; nothing is staged back.
- **References:** the fetcher writes `<data_root>/models/refs/<release-id>.json`, a copy of that release's list. What is kept follows the releases the station can still run, not a count and not a time: on a tarball station every release that has a directory under `/opt/silvasonic/releases/`, which includes `current` and `previous`; under A/B the release of each slot. After a completed update the installer removes the reference files of releases that are gone, and then the contents no remaining reference names. Nothing is removed at boot, and nothing by a worker. An install that was aborted leaves a release directory and so keeps its models until that release is pruned.
- **Adoption:** the first install with the store links the existing verified files into it; no model is fetched again.

### 2.9 Host requirements in the manifest

Added to release-manifest 1.2.0, each optional for a reader and required of the builder:

- `host.os`: identifier and version as `/etc/os-release` states them. The installer compares; today `target_os` is never compared with the host (`install.py:1240-1243`).
- `host.packages`: name, minimum version where one matters, and which unit needs it (Caddy 2.6.2, the audio and codec libraries, the cloud-sync tool; the list ADR-0042 §4 names as a consequence).
- `host.python`: the interpreter's version and the absolute prefix the virtual environment is tied to (`scripts/build_release.py:985-991`).
- `host_files`: for each, the path in the bundle, the destination, `verbatim` or `derived`.
- `units`: the target, the migration unit, the recover unit, the Recorder template, by name, instead of literals in the installer (`install.py:6736`).
- `schema_version`, `min_compatible_schema_version` (§2.5).

The installer checks the host part before it unpacks and refuses with the list of what is missing. An image builder reads the same fields and needs no line of `install.py`.

### 2.10 What each decision costs in recording time

The Recorder has no database, no identity file and no ordering on any unit named here (rule 3), so most rows are zero by construction. "Not measured" is said where it is.

| Decision | During an update | During a rollback | At boot |
| --- | --- | --- | --- |
| Journal written, and backups pruned, by the migration step (§2.3) | none; one small synced write and the removal of old backups on the medium the audio is written to, inside the step's unit and its I/O weight | none | none |
| Installer records under `/var/lib/silvasonic-install` (§2.3) | none | none | none |
| Migration before the switch as a transient unit, target not stopped (§2.3) | none; the step's memory and I/O are bounded beside capture, where today they are not | none | none |
| Recover unit (§2.4) | none | none; the Recorders restart as today | none for the Recorder. Database clients start later by one interpreter start (not measured on the board), and by the copy of the database when it restores |
| Schema range (§2.5) | none | none | none |
| Fixed user (§2.6) | none | none | none; it removes the case in which a new image cannot write recordings at all |
| Identity and operator settings in `/etc/silvasonic` only; identity set by its own commands, `station.env` optional in every unit and rewritten by no install (§2.2, §2.6) | none | none | none: the Recorder reads no identity file and none of the four operator keys, and a missing file cannot stop it |
| `RequiresMountsFor=` on the Recorder (§2.6) | none | none | on one partition the path is on the root file system, which is mounted before any service: expected none, to be measured. With a data partition the Recorder starts when the partition is mounted, which is when it can write |
| Verbatim files through `current` (§2.7) | none; removes the window in which a power cut leaves unit files of two releases. A Recorder unit that does not fit its binary is restarted without end (`silvasonic-recorder@.service:27`, `:52`) and records nothing until someone logs in | same | none |
| Memory class at boot (§2.7) | none | none | none: ordered before the workers only |
| Models by content (§2.8) | none; the fetch writes to the medium the audio is written to, at the workers' I/O weight of 50 against capture's 1000, where today nothing sets its weight | none | none |
| Host requirements checked first (§2.9) | saves the two Recorder restarts of an install that would fail and roll back | none | none |
| **Today's tarball update, kept** | 0.24 s per microphone, measured | the same again | about 17 s gap per reboot, measured |
| **A/B as ADR-0044 describes it, later** | one reboot per update: about 17 s | one more reboot | the same |

The last two rows are the largest numbers on this page and are not decided here: question 1 in §5.

### 2.11 What changes now, and what waits for RAUC

**Now**, on the single-partition station, in this order (§6): the migration journal and the recover unit; the installer's records out of `/opt`; fixed user, directories and mount dependency; identity with its own commands; the manifest's new fields; verbatim files through `current` and the memory class at boot; models by content.

**Waits for RAUC**, and is not designed here:

- the partition table, and how the data partition backs `/var/lib/silvasonic`, `/var/lib/silvasonic-install` and `/etc/silvasonic`; its mount options, and what a station does when it does not mount;
- the read-only root, and how the identity and data items marked "outside the package" in §2.2 are persisted;
- the image build that consumes the manifest; signing and the trust anchor;
- `tryboot`, the watchdog, the health check, `pending_upgrade.json` and the update audit log. The recover unit decides from the database version and the journal, not from that marker, so it needs none of them;
- whether the application is part of the slot (§5, question 1);
- turning the first station, with its own user number, into an image station;
- the end of the tarball-only parts: `previous`, the host-file list, the preserved files, the restore inside `install.py`.

**Outside this ADR, before and after RAUC:** the review's three guards for the tarball path (F10): a checksum or attestation that the installer or the fetch tool requires, the build time taken from the commit, and bundling only a commit whose CI run is green. They change the bundle workflow, `fetch_release.py` and one argument of `install.py`, and the place of no state. They are in none of the seven packages and need one of their own.

## 3. Options Considered

* **Keep today's layout and solve A/B with RAUC:** Rejected. The second station would be built with a user number of its own, a login only the cut-over tool can write and records beside the code, and so would every station after it; each is then a migration per station. The defect of F5 costs today, without A/B: after a power cut between migration and switch the station runs without API, indexing and analysis until someone logs in. And the image would be designed around the misplaced state instead of the state being placed for it.
* **Move to RAUC now:** Rejected. ADR-0044 is deferred to be decided again with operating experience, and that experience is two days old. It needs an image pipeline, an offline root certificate, `tryboot` and watchdog integration and a reflash of the running station, none of it measured, and the test tiers that would prove an image (the station in a box, the station VM) are planned, not built. It would also make every update a reboot, about 17 s of gap where the installer costs 0.24 s per microphone. Every change of this ADR is needed by an image as well, so nothing here is thrown away.
* **An overlay file system over `/` or `/etc`, upper layer on the data partition:** Rejected. It makes every path writable again, so no file has a class. A file once changed is copied up and from then on hides the file of every later image: the second source of truth of F4, invisible. A slot rollback does not roll the upper layer back. An upper layer in memory instead loses identity at every boot. And the overlay is one more mount that must succeed before the Recorder's unit file can be read. System extension images are the same mechanism applied to `/usr` and `/opt` and replace the tree under running processes.
* **Keep the restore in the installer and call it from a boot unit:** Rejected. It runs the installer, a root tool of 8,000 lines, unattended at every boot. The recover unit is unprivileged and can reach one directory.
* **Repair half-applied host files at boot:** Rejected. A repair must finish before the Recorder's unit is loaded, so it would be ordered before the Recorder at every boot. Removing the state (§2.7) costs nothing at boot.
* **Stop the service target before the migration, or switch first and migrate in the unit, on the tarball path:** Rejected. Stopping first adds the length of backup and migration as downtime and saves no row (§2.3). Switching first gives up that a failed step leaves the running release untouched (ADR-0042 §2.8 step 2); an image has no other order, a tarball station has.
* **Installer records inside the data root:** Rejected. The station user owns that directory, and root deletes the files the list names.
* **`StateDirectory=` and dynamic users instead of `sysusers.d` and `tmpfiles.d`:** Rejected. Several units share the directories, the Recorder's instances appear on hot-plug, and a dynamic user has no number two images can agree on. One unit used `StateDirectory=` when this was written, the network helper (`silvasonic-network-helper.service:26-27`); P3 drops it there (§2.6).
* **Down migrations instead of restore:** Rejected in ADR-0039 §3; nothing here changes that.

## 4. Consequences

* **Positive:**
    * A station that loses power during an update, or a slot that rolls back, returns to a database its code accepts without an operator, and says why when it cannot.
    * A fresh station can be built from the bundle alone; the second station needs no cut-over tool.
    * The switch of `current` is the whole switch.
    * An image builder can consume the bundle through its manifest; the installer shrinks to what a mutable host needs.
    * Tarball rollback and slot rollback are the same code and are tested once.
* **Negative:**
    * The migration step gains a duty and a contract; a defect in it is a defect in the one path every migration takes.
    * One more oneshot before the database clients at every boot.
    * Until the first station is reflashed, two user numbers exist in the field.
    * The installer grows before it shrinks: one-time moves of records and models, and the old restore for releases without the unit.
    * Linked unit files are unproven on the target's service manager; the proof is the first task of P6 and its failure keeps the copies.
    * Most proofs need the station in a box and two need the station VM. Neither exists (ROADMAP, Stage 2b). A package whose proof is a box test lands with its unit tests and names the box test it owes.
* **Documents that change with the packages, not with this ADR:** ADR-0042 §2.4, §2.8 and §2.10, `docs/arch/contracts/release_manifest.md`, a new `docs/arch/contracts/migration_journal.md`, `deploy/native/README.md`.

## 5. Open for the Owner

1. **Under A/B, is the application part of the slot?** Every update is then a reboot: about 17 s without recording, and the same again for a rollback, where the installer today costs 0.24 s per microphone.
    * (a) One image, as ADR-0044 §2.2 decides: one tested combination, one mechanism, a reboot for every update.
    * (b) Slots for the operating system, the release tree beside them: a reboot only when the operating system changes. ADR-0044 §3 rejected separate update paths for their untested combinations; one signed bundle that carries both parts and applies the one that changed would keep one tested combination. It needs the release tree readable before udev's first pass over the sound cards, which is unproven.
    * (c) Decide in the revisit of ADR-0044, with the reboot gap and the update frequency of some weeks.
    * **Recommendation: (c), with (b) kept possible.** (b) is the option that records more, by about 17 s for every update that leaves the operating system alone. Nothing in §2 prefers one: the layout reaches everything through `current` in both, and no package of §6 may close (b). The number that decides is how often a station is updated.
2. **May a rollback keep the database when the newer schema only added to it?** Today and under §2.5 every rollback across a schema change restores the backup. Recordings are indexed again from their journals; reviews, settings and detections written since are in the set-aside file only. After an automatic rollback that is minutes; after "boot previous version" (ADR-0044 §2.5) it can be days.
    * (a) Always restore. No new code; the loss is stated before the rollback.
    * (b) Let a release declare a lower minimum, and let services accept a newer database down to it. A wrong declaration lets old code write rows no later migration visits (ADR-0039 §2).
    * **Recommendation: (a) for the MVP;** decide (b) before a rollback days later becomes a button.
3. **Should an update leave a Recorder running when the Recorder did not change (F7)?**
    * (a) Restart every Recorder at every update, as today: 0.24 s per microphone and update.
    * (b) Restart a Recorder only when its binary or its unit changed. It records more: the 0.24 s on every update that does not touch the Recorder, on the tarball path; nothing under a reboot. It needs a Recorder version of its own instead of the release identifier (ruling B-5a), a build that produces the same binary from the same source, and a release directory that is not pruned while a process runs from it.
    * **Recommendation: (b), built after the seven packages and only if question 1 leaves updates without a reboot.** Until then the cost of (a) is known and small; nothing in §2 stands in the way of (b).
4. **Does identity lie on the data medium or on a partition of its own?** On a card station there is one medium either way. Where the data is on an SSD and the system on a card, a replaced SSD is a new station to the fleet unless identity lies with the system.
    * **Recommendation: a directory of the data partition.** A new token binds a station again; a fifth partition is fixed for the life of the image.
5. **How long are set-aside databases kept?** A restore never deletes (ADR-0042 §2.8), so each one leaves a copy of the database that the Janitor cannot free, out of the space the recordings use.
    * (a) For ever, as today. (b) The newest one; older ones are removed after the next completed update. (c) For a number of days.
    * **Recommendation: (b).**
6. **The Wi-Fi watchdog** runs on the first station from the prototype playbook, outside the manifest. Into the bundle as a verbatim host file, or retired with the playbook?
    * **Recommendation: into the bundle with P4** if the station still needs it after the network helper ([ADR-0048](0048-network-setup-wifi.md)); the owner knows whether it does.

## 6. Implementation

Seven packages, built one after the other: each touches `deploy/native/**`, so none runs beside another. The profile is the one AGENTS.md §9 gives. "Box" is the planned station in a box (a Debian 13 container with systemd), "VM" the planned station VM; where a tier does not exist when a package lands, the package names the test it owes.

| # | Package | Scope in files | What it proves | Tier | Depends on |
| --- | --- | --- | --- | --- | --- |
| P1 | **Migration journal and recover unit** (`deep`: a contract, and it restores stored data) | `packages/core/src/silvasonic/core/schemas/`, `contracts/migration-journal/`, `packages/core/src/silvasonic/core/database/{migrate,recover}.py`, `scripts/export_contracts.py`, `scripts/build_release.py` (the contract and file lists, `:88-94`, `:107-130`), `deploy/native/stage2/systemd/silvasonic-database-{recover,migrate}.service`, `docs/arch/contracts/` | The invariant of §2.3 at every point a process can die; every row and every refusal of §2.4; with a journal of a migration, its restore and the same migration again, the second backup is restored and the first never, also when the second entry carries the earlier time, and a `hold` or a missing backup on the second refuses; with more than three backups, of which the newest entry carries an earlier time than an older one, pruning keeps the three highest-numbered, and a kill between its two writes leaves no entry without its file | unit (the decision table; a fault hook at each write); integration (real database files); box (boot with a database newer than the code: restored before a client starts; without an entry: refused, clients down, Recorder unit unaffected) | — |
| P2 | **The installer uses journal and unit; records leave `/opt`** | `deploy/native/install.py` (its own pruning of backups goes, `:5336-5435`, `:5701-5714`), `deploy/native/accept_station.py`, their tests, `deploy/native/README.md`, `docs/arch/contracts/release_manifest.md` | The migration before the switch runs in a transient unit with the migration unit's limits; a kill at each step, then a re-run or a reboot, ends in one release with a database it accepts; `/opt/silvasonic` holds releases only; rollback to a release without the unit still restores | unit; box (kill at each step, container restart, update with a schema change, rollback) | P1 |
| P3 | **User, directories, mounts** | `deploy/native/sysusers/`, `deploy/native/tmpfiles/`, every unit under `deploy/native/systemd/` and `deploy/native/stage2/systemd/`, `deploy/native/install.py`, `scripts/build_release.py` (required files and artifact kinds, `:97-104`, `:441-456`), `deploy/native/accept_station.py` and `deploy/native/accept_recorder.py` (with the installer the three readers that require `station.env` and its two path keys today: `install.py:920-944`, `accept_station.py:1581-1600`, `accept_recorder.py:315-328`) | An empty root gets user 450 and every directory without the installer creating one; an existing user keeps its number; the Recorder's start is not later than before; both acceptance tools pass on a station without `station.env`; with a `station.env` that holds only `SILVASONIC_API_WRITES_ENABLED=true`, an update, a rollback and both acceptance tools pass on the default paths; a host with another data root and runtime path in `station.env` starts every unit, after a restart as well, and the network helper started there, whose unit no longer carries `StateDirectory=`, creates no `/var/lib/silvasonic/network-helper` | unit (the three readers of `station.env`: no file, a file with operator keys only, a file with both path keys); box (empty root; a standard root whose `station.env` holds one operator key, updated and rolled back; a root with a deviating `station.env`, restarted, the network helper started; `systemd-analyze` on the Recorder's chain); VM (a data partition that mounts late, and one that does not mount) | P2 |
| P4 | **Identity and the fresh station** (`deep`: it writes the Gateway login and the fleet token) | `deploy/native/install.py` (`init-identity`, `set-gateway-login`, `set-fleet`, `set-network-helper`, the one-time move of the helper's enablement to the marker), `deploy/native/stage2/systemd/silvasonic-network-helper.service`, `deploy/native/stage2/systemd/silvasonic.target`, `deploy/native/accept_station.py`, `deploy/native/migrate_station.py`, `services/controller/src/silvasonic/controller/seeder.py`, `deploy/native/README.md` | A station from the bundle alone: sign-in through the Gateway works, the fleet agent starts with its token, a recreated database keeps the station identifier; `/etc/silvasonic` holds identity and operator settings only; on a fresh install an authenticated `GET /api/v1/info` reports `writes_enabled: false` and an authenticated `PATCH /api/v1/station` is refused with `403 writes_disabled`, the default §2.6 states; an update over a root of `7ee18234` whose `station.env` holds `SILVASONIC_API_WRITES_ENABLED=true` and the three `SILVASONIC_ARCHIVE_BUDGET_*` keys keeps the four lines, and writes stay on; on a fresh install whose `station.env` holds only `SILVASONIC_API_WRITES_ENABLED=true`, the same `PATCH` succeeds and acceptance passes; the helper runs with the marker and is skipped without it, and acceptance passes in both; a station that had the helper enabled has the marker and a running helper after the update, and when the verification after the switch is made to fail, the helper is enabled and active on the release it rolled back to | unit; box (empty root to an authenticated request and a refused domain write, then with the one operator key to an accepted one, with and without the marker; an update over a root of `7ee18234` that holds the four keys and the helper's enablement link; the same update with a forced rollback after the switch) | P3 |
| P5 | **Manifest 1.2.0** (`deep`: a contract) | `packages/core/src/silvasonic/core/schemas/release.py`, `contracts/release-manifest/`, `scripts/export_contracts.py` (the contract's version, `:71`), `scripts/build_release.py`, `deploy/native/install.py`, `deploy/native/accept_station.py`, `docs/arch/contracts/release_manifest.md` | A host tree built from the manifest's `host_files` alone equals the one the installer builds; an install on a host that lacks a package, or onto a newer database, is refused before anything changes; a bundle of the previous manifest version still installs and rolls back | unit; box | P4 |
| P6 | **Verbatim files through `current`, memory class at boot** | `deploy/native/install.py` (the apply function), `deploy/native/stage2/systemd/` (the oneshot), `deploy/native/ram_dropin.py`, `scripts/build_release.py` (the required files, `:107-130`) | First: the service manager loads linked units, the linked template and linked drop-ins through `current`. Then: the switch plus one reload is the whole update; a power cut between switch and reload boots one release; both memory classes get their limits | box (unit loading, switch, restart); VM (power cut between switch and reload; the Recorder started by udev from a linked unit; a 4 GB and an 8 GB machine) | P5, P3 |
| P7 | **Models by content, one unprivileged fetcher** | `packages/core/src/silvasonic/core/` (store, fetcher, `paths.py`), `services/birdnet/`, `services/bats/`, `deploy/native/install.py`, `deploy/native/migrate_station.py` (its second fetcher goes) | Two releases with different bytes for one model name each load their own, after the update and after the rollback; an interrupted fetch resumes; no download runs as root, and the fetch runs in a transient unit with the weights of §2.8; the models of `previous` survive two aborted installs of newer releases; existing models are adopted without a fetch | unit; box (a local server, update, rollback) | P6 |

P1 and P2 close the defect that exists today and come first. P3 and P4 come before the second station is provisioned. P7 is last because a path collision needs an upstream model to be re-released under its old name.

## 7. What Was Verified and What Was Not

**Read for this decision, at `7ee18234`:** `install.py` for constants, unpack and sync, models, host files and their state, the Recorder check, the `station.env` reader, the migration record, the pre-switch migration, backup selection and pruning, rollback, the service restart and the install command (about half of its 8,259 lines); the cited lines of `migrate_station.py`, `scripts/build_release.py`, `accept_station.py`, `accept_recorder.py`, `migrate.py`, `schema.py`, `session.py`, the seeder and the workers' model checks; the service target, the migration unit, the udev rule, the `tmpfiles.d` file and the journald and Caddy drop-ins in full; of the other units the dependency, user, environment, credential, path and install lines, found by search, not their hardening blocks; of the `Caddyfile` the lines found by search.

**Not verified:**

- Nothing was executed. Every statement about behaviour is from reading.
- The service manager's behaviour on Debian 13: linked unit files through a symlinked directory, a memory condition with runtime properties, how `sysusers.d` treats a user that exists or a number that is taken, which system numbers the distribution's tools allocate first, what `RequiresMountsFor=` adds on one partition, a transient unit that carries the migration unit's limits and sandbox, and one for the fetcher with the network allowed. Each is the first proof of the package that relies on it.
- The time of one interpreter start and of a database copy on the board, and the size of the station's database.
- Where the time-sync daemon keeps its saved clock, and the operating system's paths for network profiles: taken from the documentation of those programs, not from this repository.
- What the Recorder does when its data directory is on a file system that is not mounted.
- Of review finding F10 only the lines cited in §1 were read; `fetch_release.py` and the rest of the workflow were not. The parts of F6 and F12 marked "not confirmed" in §1 are those where the code read says otherwise.
- `migrate_station.py`, `scripts/build_release.py` and `accept_station.py` beyond the cited lines; the bundle workflow; `fetch_release.py`.
