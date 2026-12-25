# ADR-0059: Station Services Move to Rust, One at a Time

> **Status:** Proposed • **Date:** 2026-12-25 • the direction is the owner's: the station's services move to Rust one after the other, Processor and Controller included. To be confirmed: the conditions (§2.1) and the order (§2.4)
> **Would amend:** [ADR-0042](0042-native-units-rust-first.md) §2.1 (Controller and Processor "Python"), [ADR-0045](0045-rust-signal-kernels.md) §2 (the admission rule, for whole station services)
> **Related:** [ADR-0037](0037-sqlite-station-database.md), [ADR-0039](0039-schema-migrations.md), [ADR-0051](0051-rust-recorder-and-flac-first-storage.md), [ADR-0056](0056-station-state-layout-for-ab-updates.md)

## 1. Context & Problem

The Recorder is a Rust program and shows what an exchange takes: three file contracts with examples both languages must pass, a command line, exit codes, and tests that start the binary. The other services are not there. Two independent reviews of the code on 2026-12-25 came to the same picture:

| Service | Its real interface | Where that is written down |
| --- | --- | --- |
| Network helper | one socket, one message format | documented, 32 golden messages; strictness and error mapping in Python only |
| Fleet agent | Station API, fleet report, status file | contracts; one rule reads the English text of an error message |
| Controller | tables, recorder configuration, worker markers, status words | tables and configuration; the rest in Python only |
| Processor | journal, tables, the files of three services, cloud targets | journal and tables; the rest in Python only |
| Analyzers | tables, the claim on a recording, markers, clips | tables; the rest in Python only |

Four things stand in the way, and none of them is the language itself: rules that exist only as Python code, two languages on one schema, tests that import what they test, and a Processor that deletes recordings.

## 2. Decision

**We propose:** a service may move to Rust as a whole when its boundary no longer knows its language. Making that boundary is work of its own, comes first, and pays off even if the service stays in Python.

### 2.1 Three conditions before the first line of Rust

1. **The interface is in `contracts/`.** Everything another part reads or relies on is a schema, or a rule with cases as files. The Python version passes them.
2. **The service is tested from outside.** A suite starts it as a process and drives it through files, database, sockets and HTTP. The program is a parameter, as `SILVASONIC_RECORDER_BIN` is for the Recorder. The suite is green against the Python version.
3. **Memory and CPU of the Python version are measured** on the reference station, so that the exchange can be judged.

The admission rule of [ADR-0045](0045-rust-signal-kernels.md) stays for kernels inside a Python program. For a whole service these conditions take its place.

### 2.2 The database in two languages

*   **The SQL migrations stay the one definition** of the schema, pinned by hash. Neither language generates it.
*   **One crate, `silvasonic-station-db`,** holds what every Rust service needs of the database: opening it (WAL, waiting time, immediate transactions), the check of the schema version at each transaction, times as integer microseconds, and the typed rows. A test compares its rows with the migrated schema, as the ORM is compared today.
*   **Shared rules get cases as files:** the database before, the call, the database after. Both languages run the same cases. These are the reading of settings (a bad value costs its own field only), stored credentials, the archive budget, the claim on a recording, and the hourly counts with the correction of a late clock.
*   **No rule is kept in two languages for good.** While both exist the cases bind them; the Python version leaves with its last user.

### 2.3 How one service is exchanged

*   It keeps its name, its unit, its directories and its contracts. Nothing else changes in the same release.
*   It arrives in the second slot and is judged by the station's acceptance like every update; the way back is the other slot ([ADR-0056](0056-station-state-layout-for-ab-updates.md)). The database of the older release therefore has to stay readable: an exchange carries no migration.
*   **What deletes, runs beside the old one first.** It decides and writes down what it would delete, and deletes nothing. It takes over when its list agrees with the Python version's for an agreed time, and every difference is explained.
*   The Python version is removed in the release after the one that proved the exchange.

### 2.4 The order

| Step | What | Why here |
| --- | --- | --- |
| 1 | **Network helper** | smallest gap; ends the interpreter in a root process |
| 2 | **Fleet agent** | small, no database; proves the exchange of a whole service on a station |
| 3 | **Bat kernels** in the Python worker | the station's largest gain in computing; the crate `silvasonic-dsp` exists |
| 4 | **Controller** | the first service on the database; few tables, no deletion; brings `silvasonic-station-db` |
| 5 | **Processor, split first:** Indexer | the only consumer of the journal; its input is already a contract |
| 6 | **Processor:** Janitor, then uploads | deletion last, after its time beside the old one |

The Station API and the analyzers are not part of this decision. Inference runs in native libraries already, and two versions of the claim on one table are to be avoided while one analyzer stays in Python.

The split of the Processor needs no Rust. Indexer, Janitor, uploads and species portraits become parts with their own tests in Python first; whether they also become units of their own is decided then, against the memory each unit costs.

## 3. Options Considered

*   **Rewrite a service in one piece without the conditions:** Rejected. The tests of Controller and Processor, about 31,000 lines, import the Python code and could not judge a replacement.
*   **Rust modules inside the Python services** (PyO3): Rejected as the way for services, kept for kernels. It keeps the interpreter and its memory and adds a boundary inside the process.
*   **A service that owns the database, asked by all others:** Rejected. One more process that everything needs, against a file every part can open after a crash of any other.
*   **Leave Controller and Processor in Python** ([ADR-0042](0042-native-units-rust-first.md)): Rejected by the owner's direction. The reason it gave, the data model in one place, is kept by §2.2.

## 4. Consequences

*   **Positive:** each step ends in something usable. The contracts and the outside tests make every service exchangeable, in any language. No Python in the root process after step 1.
*   **Negative:** two languages on one schema for some time, held together by the cases. Every step but the third moves a service that works. The gain in memory is modest and has to be measured: on 2026-12-24 the Controller peaked at 72 MiB and the Processor at 241 MiB, part of it page cache.
*   **When this is accepted:** [ADR-0042](0042-native-units-rust-first.md) §2.1 and [ADR-0045](0045-rust-signal-kernels.md) get a note, and the roadmap gets the steps after the work that is under way.
