# ADR-0060: Several Models on One Recording — Every Call Counted Once

> **Status:** Proposed • **Date:** 2026-12-29 • a design; nothing of it is built, and accepting it is the owner's
> **Designs what** [ADR-0046](0046-permissive-analysis-models.md) §6 left open • **Builds on:** [ADR-0018](0018-worker-pull-orchestration.md) (one state per recording and analyzer), [ADR-0037](0037-sqlite-station-database.md) (hourly rollups), [ADR-0039](0039-schema-migrations.md)
> **Related:** [ADR-0020](0020-resource-limits-qos.md), [ADR-0032](0032-api-first-station-contract.md), [ADR-0042](0042-native-units-rust-first.md) (§2.6, the memory sum), [ADR-0055](0055-agent-native-access-mcp.md), [ADR-0059](0059-station-services-to-rust.md)

## 1. Context & Problem

**AS-IS (2026-12-29, `main` at `96ca6d12`; every line below was read in the code).** The owner decided on 2026-12-28 that one recording may be analysed by BirdNET+ V3.0 and beside it by special models for single groups, and that detections are never merged or overwritten ([ADR-0046 §6](0046-permissive-analysis-models.md#6-amendment-2026-12-28-v24-goes-several-models-may-read-one-recording)). The base exists: `recordings.analysis_state` holds one entry per analyzer, and every detection and every rollup row names its model. Four things are missing.

*   **Two analyzers that hear the same species are added up.** `detection_rollups` is keyed by hour, microphone, species, model, clock state and confidence band (`RollupKey` in `core/database/rollups.py`), and every statistic sums over the models (`services/api/src/silvasonic/api/routes/stats.py`). The species list reads `detections` and does the same (`window_stats` in `routes/species.py`). The fleet agent adds the `species_count` of each analyzer's timeline (`_merge_timelines` in `fleet_agent/collect.py`).
*   **Two models of one analyzer in a range are refused.** `refuse_mixed_models` (`routes/stats.py`) answers `422` on all five detection statistics until `model_id` chooses. A station changes its build by `auto`, by an update or by a new version, so every long range is refused. The fleet agent works around it by asking for the model that reported last (`_resolve_active_model`), which leaves the days of the earlier model out of its eight-day timeline.
*   **A renamed species is two species.** `species.id` is the slug of the scientific name (`species_id` in `core/schemas/species.py`), so V2.4's `corvus-monedula` and V3.0's `coloeus-monedula` are two rows and two series (ADR-0046 §5).
*   **An analyzer is named in many places** (§2.5).

**The class lists, compared** (`services/birdnet/tests/fixtures/label_tables/*.json` with `CHIROPTERA_GENERA`, against `LABELS` in `services/bats/src/silvasonic/bats/model.py`): V3.0 names 36 bats in the 12K build and 21 in BNL; BSG-BAT names 21. **One species is in both by name, *Vespertilio murinus*.** One more is a candidate for the same species under two names: `Cnephaeus nilssonii` ("Northern Serotine") in V3.0 and `Eptesicus nilssonii` ("Northern bat") in BSG-BAT. The other 34 bats of the 12K build (19 of BNL) are unknown to the bat worker, *Myotis dasycneme* among them, which ADR-0046 §1 lists as a German species BSG-BAT lacks. The two read different streams of one recording row: BirdNET the processed stream at 48 kHz (`recording.processed_path or recording.raw_path`, `birdnet/service.py`), the bat worker the raw stream at 384 kHz only (`_ANALYSABLE`, `bats/service.py`).

**Three facts of the write path shape the decision.**

*   **One result per recording and analyzer.** `claim_next` claims only a recording without the analyzer's entry or with a claim past its lease, `finish` writes only under that claim, and `release_exhausted` reopens only entries that failed with `attempts_exhausted`, which stored no detection (`core/database/pull.py`). No code analyses a recording twice with one analyzer, and the measuring scripts (`scripts/measure_birdnet_models.py`, `scripts/birdnet_model_probe.py`) open no database. `refuse_mixed_models` therefore guards against a sum the write path cannot produce: two models of one analyzer in an hour analysed different recordings.
*   **A `done` entry does not name its model** (`AnalysisState` in `core/schemas/analysis.py`: `model` is set on `attempts_exhausted` only). An hour without detections leaves no trace of who analysed it.
*   **A recording is 10 s long by default** (`StreamConfig.segment_duration_s`), so `recordings` grows by 8,640 rows a day and 3,153,600 a year for each microphone.

## 2. Decision

**TO-BE. We chose:** each species has one leading model per hour and microphone, decided at reading time from facts the station stores as it analyses; the rule is views in the schema that every reader uses; a range across a change of model is answered and names its models; a renamed species is joined by a reviewed table at reading time; and an analyzer is one entry of data.

### 2.1 Which detections count

The chief's proposal was: each species group has one leading analyzer on a station, the special model where it is switched on, else BirdNET. Worked through the cases below it holds in its core and fails in two words, "group" and "switched on". The rule that passes all of them:

> **A model leads where it can answer:** for a species it can name, in a group its analyzer is entered for, in an hour of a microphone whose audio it has finished. Where several lead, the one of the highest rank counts. Where none leads, the general model counts, which is BirdNET.

Lists, counts, exports and the fleet report take the leading model's detections. Every other detection stays stored as it was written, can be chosen (§2.3), and shows on the leading one as agreement or contradiction (§2.7).

| Case | What the rule gives |
| --- | --- |
| The special model is switched on or off in the middle of a range | Leading follows what was analysed, not the switch: the hours the special model finished are its own, the others BirdNET's. The answer names both with their hours (§2.3) |
| It was on but had a backlog, was held or crashed for hours | It has no result for those hours, so it does not lead them, and BirdNET's detections count. The answer shows the hours as not analysed by it, never as "nothing heard". When the worker catches up (`claim_next` takes the oldest recording still on disk first, or the newest where `processing_order` says so), those hours become its own; audio deleted before that stays BirdNET's. `failed` and `skipped` are no result |
| A species only BirdNET knows, in a group the special model leads | BirdNET leads that species. Group-wide leading would remove 34 of the 36 bats of the 12K build from every list the moment the bat worker is switched on: species absent because a model cannot name them. The group's total is the sum over its species, each from its own leading model |
| A person confirmed a detection of the non-leading model | It counts wherever detections are read (species list and page, detection lists, export): a person's word outranks a rank. The hourly statistics stay what the models reported, as they already count a detection rejected later (module text of `routes/stats.py`); see §5, question 2 |
| A bat call audible at 48 kHz | Both models name *Vespertilio murinus*. At the ultrasonic microphone the bat worker leads it in the hours it analysed; BirdNET's detection at the same time shows as agreement. Alone, it does not count, is listed under BirdNET and can be confirmed. At a 48 kHz microphone the bat worker never has a result, so BirdNET leads there. Known limit: the bat worker's trigger listens from 15 kHz up (`BatsSettings.trigger_min_frequency_hz`), so it can miss an audible call of a species it leads |
| A second bird model later, both covering birds | The entry of each analyzer carries a rank, unique within a group (§2.5). The special model leads the species it names, BirdNET the rest of its 9,788 birds. Where the two name one call differently and the special model cannot name BirdNET's species, the call counts under both names: accepted, and countable (detections of the general model that overlap one of a leading model in the same recording and group) |

**Granularity and its limit.** Leading is decided per hour and microphone, because the statistics are hourly and outlive the detections. A special model that finished a part of an hour's recordings leads the whole hour; BirdNET's detections of its species in the rest of that hour do not count. With a backlog this heals when the hour is finished; where recordings of an hour failed for good, the loss is bounded by that hour and the stored figures show it (`recordings` of both models in §2.2).

**Agreement and contradiction** are computed for display only: the detections of other analyzers in the same recording that overlap in time. Same species: agreement. Another species of the same group: contradiction. Nothing is merged, and no count depends on it.

### 2.2 Where the rule lives

**Computed at reading time, from stored facts.** Three small tables hold what happened; two views give every row its current name, and two more hold the rule. A fact is written wherever the thing it describes is written, so the two cannot part.

| Object | Holds | Written by |
| --- | --- | --- |
| `analysis_coverage (hour_started_at, microphone_id, model_id, recordings, estimated)` | How many recordings of that hour and microphone the model finished as `done`. A recording counts in every hour it lies in | Three writers, as `detection_rollups` has. **`finish`** (`core/database/pull.py`), in the transaction that stores the result and the rollups, from `started_at` and `duration_s` as the row holds them in that transaction. **The Indexer's `clock_reanchor`** (`_apply_clock_reanchors` and `_shift_detections_for_reanchor` in `processor/indexer.py`), which already moves a recording's detections and rollups to the corrected hour, moves its coverage in the same transaction: one down in the old hours, one up in the new, a row at 0 deleted. **A migration** for rows older than the table, `estimated = 1` as in `switches` |
| `analysis_models.lead_rank` and `led_species (model_id, species_id, reported_as)` | The rank of the model's analyzer and the species it leads: the classes of its label set in the groups of its entry. `species_id` is the current name (§2.4), `reported_as` the model's own. `0` and no rows for the general model | `register_analysis_model`, once per model, from what the worker passes beside its provenance: rank and led species, in the bat worker as constants until its entry holds them (§2.5). No analyzer changes a row afterwards (as today), and a row that differs stops the worker (`AnalysisModelConflictError`), so a migration sets the same values for a model that is registered already and makes no row for one that never ran. A new pair of names rewrites `species_id` from `reported_as` by a trigger; any other correction is a migration |
| `species_synonyms` | §2.4 | a migration |
| Views `named_rollups`, `named_detections` | Every row of `detection_rollups` and of `detections`, its species under the current name (§2.4). Nothing is left out | — |
| Views `counted_rollups`, `counted_detections` | The named rows whose model leads; of the detections also those with `review_state = 'confirmed'` | — |

A row counts unless a model of another analyzer with a higher `lead_rank` has a row in `analysis_coverage` for the same hour and microphone and leads the row's species. That is one `NOT EXISTS` over three primary keys: `led_species` is asked by `(model_id, species_id)` with the row's current name, which is why it stores current names. Mapping `led_species` at reading instead would scan every species a special model leads for every rollup row, bearable for 21 bats and not for a bird model.

**Which model a `done` entry without `model_id` had** (the backfill, and a `clock_reanchor` of a recording finished before the table existed): the model of that recording's detections of the analyzer; without any, the model of the analyzer the station had registered last before the entry's `finished_at` (`analysis_models.created_at`); where none was registered before it, because the clock was not set when the entry was written, the analyzer's first. The result is never empty for an analyzer that has a model; one without a model gets no coverage and has no model that could lead.

The views are SQL in a migration, the one definition of the schema that Python and Rust share ([ADR-0059](0059-station-services-to-rust.md) §2.2); the cases of §2.1 become case files both languages run. The name and the rule are two layers because they are two questions: choosing an analyzer or a model sets the rule aside, never the name. Python reaches the four views through one module, `silvasonic.core.database.leading`, and a gate test in the manner of `tests/unit/test_gate_table_writers.py` lists who may read `detection_rollups` or `detections` without it.

| Reader | Today | Then |
| --- | --- | --- |
| The five detection statistics (`routes/stats.py`) | `detection_rollups` | `counted_rollups`; with `analyzer` or `model_id`, the chosen model's own rows of `named_rollups` |
| Species list and page (`window_stats`, `first_ever` and `heard_by_analyzer` in `routes/species.py`) | `detections` | `counted_detections`; with `analyzer`, the chosen one's own of `named_detections` |
| Detection lists and export (`list_detections`, `export_detections` in `routes/detections.py`, `api/export.py`) | `detections` | `counted_detections`; with `analyzer`, the chosen one's own of `named_detections`. The export's fence reads `detections.rowid`, which a view does not have: both detection views carry it as a column, `detection_rowid` |
| One detection by its id (`get_detection`, `review_detection`, `get_detection_clip`, which share `statement` with the list) | `detections` | `named_detections`, without the rule: a non-leading detection is opened, played and reviewed like any other, and says `counted: false` |
| A recording's `detection_count` and the filter `has_detections` (`routes/recordings.py`) | `detections` | `counted_detections`, both, so the filter and the count agree; `analysis` keeps each analyzer's own count |
| Fleet agent (`fleet_agent/collect.py`) and fleet server | the Station API | the same call, now the leading counts; the `422` fallback and `_merge_timelines` go, since agent and Station API are one release |
| MCP ([ADR-0055](0055-agent-native-access-mcp.md)) | not built | a projection of the Station API, so it has no query of its own |
| Alerts (`api/alerts.py`) | none reads a detection | one that does reads `counted_detections` |
| The archive rule `release_silent` (`core/archive.py`) | the bat worker's own entry in `analysis_state` | unchanged: it asks what that worker found, not what counts |

**Why not stored.** A stored "leading" flag on a detection or a rollup row has to be rewritten by another analyzer whenever a special model finishes a recording later than BirdNET did. That is a write across analyzers, and it fails for audio whose detections retention has already deleted (`detection_max_age_days`), which is exactly the case of a special model switched on later.

**Why not from the switch history or from `recordings`.** `switches` says what was meant to run, not what ran. Reading the coverage from `recordings.analysis_state` costs a scan of 3,153,600 rows per microphone and year for each question.

**The cost, measured on a generated database** (x86_64 laptop, SQLite 3.53 of Python 3.14, warm cache; the generator is not committed, and these are its parameters): one year of two microphones, 785,375 rollup rows, 19,366 coverage rows, a bat worker on one microphone for seven months of nights with ten nights held, a change of bird build in May, one pair of names. The machine was shared with other work, which doubled single figures in some runs; each figure is the fastest of five medians of five. The rule costs between 1.1 and 2.7 times.

| Question | Rows read | Without the rule | With the rule |
| --- | --- | --- | --- |
| Timeline, one year, by hour and species | 785,375 rollup rows, each with one probe of `analysis_coverage` | 419 ms | 654 ms |
| Summary, one year: detections and species | the same | 126 ms | 344 ms |
| Summary: species new in the window, which reads all history (`first` in `get_stats_summary`) | every rollup row the station has | 215 ms | 432 ms |
| Categories, one year | 785,375 | 418 ms | 651 ms |
| Timeline, one week | 7,761 | 4.1 ms | 9.1 ms |
| Timeline, one year, of a chosen analyzer: the name without the rule (`named_rollups`) | 785,375 | 395 ms | 439 ms |
| Species list, 30 days | 487,304 detections | 197 ms | 403 ms |
| Backfill of `analysis_coverage`, once: the statement as stated above, with the look-up of the model, the split at the hour and the insert | 3,153,600 recordings with two `done` entries each, 600,000 detections | — | 19.4 s |

**Not known:** all of this on a Raspberry Pi 5 with an SD card, and the rollup rows a real station writes in a year. The backfill reads every `recordings` row once for each analyzer, about 1.3 GB for a microphone and year, so on a card it is minutes and not seconds. An update runs the migrations in a transient unit that the installer ends after 900 s (`_DB_MIGRATE_TIMEOUT_S` in `deploy/native/install.py`, of which its comment leaves 300 s for the backup copy and the migration), under `MemoryMax=256M` and `CPUQuota=50%` of `silvasonic-database-migrate.service`. mm3 times the backfill on a Pi 5 under those limits against a copy of a station's database; if it does not fit with room to spare, the migration makes the table only and the Indexer fills it by day, newest first, and a day not yet filled counts as today. To measure the rest: `SELECT count(*) FROM detection_rollups` and `FROM recordings` on the station, then the same statements against that copy with the views created in it (§2.8).

**The same answer next year.** Who led an hour follows from `analysis_coverage`, `lead_rank` and `led_species`, all stored when the analysis happened and independent of what is switched on today. The answer for a past hour changes in two events only, both on record: more of that hour's audio is analysed (the coverage row grows), or a migration corrects a rank or a name.

### 2.3 A range across a change of model

**It is answered.** Per recording and analyzer, the model that holds the recording's result counts (§1). Per hour, every model with a row in `analysis_coverage` counts; in the hour of a change that is two, for different recordings, and their sum is right. `refuse_mixed_models` and its `422` go.

**Audio analysed twice.** It does not exist today (§1), and two rules keep it so. *A reanalysis* replaces the recording's result in one transaction: the earlier detections of that recording and analyzer are marked superseded and taken out of the rollups and the coverage by their own count, the new ones enter. Where retention has already deleted the earlier detections their counts cannot be taken out, so such a recording is not reanalysed into the counting tables. *A comparison of builds* writes files of its own and never the station's `detections`. Neither is built now. The first package proves the starting point with one query, which must return 0: `SELECT count(*) FROM (SELECT 1 FROM detections GROUP BY recording_id, analyzer HAVING count(DISTINCT model_id) > 1)`.

**The contract (`docs/api/openapi.yaml`), every change additive:**

| Where | Change |
| --- | --- |
| `StatsSummary`, `CategoryStatsList`, `DetectionTimeline`, `DetectionHeatmap`, `DetectionConfidence` | new, optional `models`: for each model that finished recordings of the window or whose detections the figures count `{model_id, analyzer, name, version, detection_count, first_counted_at, last_counted_at}`; a model that heard nothing is named with `detection_count` 0 and without the two times. With §2.2 also `analysed`: the runs of hours in which the model finished recordings, for each microphone, `{microphone_id, from, to}`, read from `analysis_coverage` and not from the detections. A quiet night is a run without detections and a held night a gap; one microphone's hours never cover another's gap; a change of model is where one model's runs end and another's begin |
| `ModelFilter` (`model_id`), `AnalyzerFilter` (`analyzer`) | same parameters; the text changes: naming a model or an analyzer is the choice of its own results, without the leading rule. `422 not_supported` on `model_id` is no longer sent |
| `Detection` | new, optional `model_id`, `counted` (boolean) and `others`: the overlapping detections of other analyzers `{detection_id, analyzer, model_id, species_id, scientific_name, common_name, confidence}` |
| `AnalysisState` (in `Recording.analysis`) | new, optional `model_id` on `done`; the existing `model` keeps its meaning |
| `Species` | new, optional `also_known_as`: earlier scientific names (§2.4) |

**An old fleet server** reads the timeline with `DetectionTimeline` (`core/schemas/api.py`), which does not forbid unknown fields, keeps the days of the timeline (`central/fleet/src/silvasonic/fleet/reports.py`) and so stores the leading counts without a change; the protocol version stays. **The fleet agent** ships in the release of its Station API (`deploy/native/stage2/systemd/`), so no old agent meets a new API for longer than an update; one that does never gets the `422` its fallback waits for. **An old web app** ignores the new fields, never shows its `422` notice (`GroupsFallbackNotice.svelte`) and shows the leading counts without marks.

### 2.4 Names across versions

*   **Kept where:** `species_synonyms (species_id, same_as, scientific_name, source, reviewed_on)`, filled by migrations from one reviewed file in `packages/core`. A row says that the slug `species_id` is the species `same_as`, gives that species' scientific name, and names the taxonomy that says so.
*   **Applied when:** at reading, in `named_rollups` and `named_detections` (§2.2), which lie under every reader, also where an analyzer or a model is chosen. Writing does not change: a worker stores the slug of the name its model reported. Nothing is migrated into other rows.
*   **An old name never stands without its current row.** A `species` row is made when a class is first detected (`ensure_species` in both workers), so a station may hold `corvus-monedula` and never have heard `coloeus-monedula`, or hold BSG-BAT's `eptesicus-nilssonii` only. A view that then names a species without a row would lose it from every join to `species`: the lists, the categories, the species count. Two triggers of the same migration close this: when a pair is entered and when a `species` row with an old name is inserted, the current row is made if it is missing. It takes every column of the old row, its `analyzer` (in whose workspace the picture lies), the picture's attribution and the sources of the texts among them, except four: `id`, the pair's `scientific_name`, and `label_set` and `label`, which are the synonym table's own name and that scientific name, so `UNIQUE (label_set, label)` holds. Where both rows exist when the pair is entered, as on a station that ran two builds, the current row keeps what it has and takes what it lacks: `watched` if either was, the picture with its attribution and analyzer, names and texts in languages it has none in, the conservation status. A model that hears the species later finds the row (`on_conflict_do_nothing` in `ensure_species`). The first trigger also sets `led_species.species_id` (§2.2).
*   **What the Station API answers.** `GET /species` lists the current row and leaves the old one out, with `detected=false` too. `GET /species/<old slug>` and its picture answer for the current species. A `species_id` in a filter, old or current, is resolved to the stored names of that species before the query, so the index on `detections.species_id` serves it. `watched`, picture and texts are the current row's: taken over when the row is made, written to the current row afterwards. `PATCH /species/{species_id}` is planned and not built (`x-maturity` in `docs/api/openapi.yaml`); the package that builds it resolves an old slug the same way.
*   **Untouched:** `detections.label`, `detections.species_id`, `detections.model_id`, the rollup's `species_id` and the old `species` row. The current name is the one of the newest label set; the old one is shown as "also known as". A wrong pair is undone by deleting its row: a trigger gives `led_species` its own name back, and the current row that was made stays as a species never heard.
*   **From which source:** candidates are generated, never applied unseen: classes of two label sets with the same English name and another scientific name, and classes with the same epithet in another genus of the same group. The second rule finds `Cnephaeus`/`Eptesicus nilssonii`, which the first misses. A person checks each against a named taxonomy and enters the pair. The rule of ADR-0046 §5, the slug match, stays for names that did not change.
*   **How many are concerned:** not known. ADR-0046 §5 names seven among the species heard in Germany. V2.4's label list left the repository with V2.4 (`a6ed2d2b`), and the fixtures hold V3.0's non-birds only. To count: on a station, the pairs of `species` rows with equal `category`, different `id` and the same English name (`json_extract(common_names, '$.en')`) or epithet; for the whole tables, the generator above run over V2.4's label file, from its published model files, and V3.0's 12K table.

### 2.5 A new analyzer is one entry

**The entry** is one JSON file per analyzer, `config/analyzers/<id>.json`, shipped in the release beside `config/defaults.yml` and described by `AnalyzerEntry` in `packages/core/src/silvasonic/core/schemas/` with a contract in `contracts/analyzer/`. It is data: Python and Rust read the same file ([ADR-0059](0059-station-services-to-rust.md) §2.1). It holds:

`id` (module, unit `silvasonic-<id>.service`, workspace, settings section and log name follow from it, [ADR-0010](0010-naming-conventions.md)) · `names` by language · `enabled_by_default` · `unit`: `memory_high`/`memory_max` per memory class, CPU and IO weight, quota, `oom_score_adjust`, nice · `settings`: the section's schema with defaults, limits and units · `leads`: groups and rank, empty for the general model · `reads`: stream and sample rate · `needs_location` · `activity_key` · `models`: each build with name, version, label set, label table, licence, peak and limit of memory, and its files (name, SHA-256, size, URL, archive member).

**Who reads it:** the Controller, the Station API, the Processor, the fleet agent, the release build, the installer's acceptance and the budget test, each in place of a list of its own (below). The web reads none of it directly: it gets names and form fields from the Station API.

| Place that names an analyzer today | Becomes |
| --- | --- |
| `ANALYZER_MODULES` (`core/schemas/analysis.py`), used by the Janitor, both `clips.py`, `api/modules.py`, `routes/station.py`, `routes/recordings.py`, the fleet agent | the ids of the entries |
| `HealthComponent.BIRDNET`/`.BATS` (`core/schemas/status.py`), its copies in `contracts/service-status/schema.json` and `crates/silvasonic-recorder/src/contracts.rs` | no value per analyzer: a new one reports as `service`, which the skeleton already falls back to (`_health_component` in `packages/analysis`); the two values stay |
| `SETTINGS_SECTIONS`, `BirdnetSettings`, `BatsSettings`, `BirdnetModelKey` (`core/schemas/settings.py`, `bats.py`); `SERVED_SECTIONS` (`routes/settings.py`); `config/defaults.yml` | the entry's `settings` |
| `birdnet_models.py` (`BY_QUALITY`), `birdnet/models.py` (`PINNED`), `bats/model.py` (`MODEL_*`), `scripts/model_assets.py` | the entry's `models` |
| `DEFAULT_WORKER_MODULES` (`controller/seeder.py`), `WORKER_MODULES` (`worker_markers.py`), `SYSTEM_WORKERS` (`worker_registry.py`), the limits in `controller/birdnet_model.py`, and the check of BirdNET's build against its limit in `native_reconciler.py` (`_check_birdnet_model_budget`, the literal `"birdnet"`, `HealthComponent.BIRDNET`) | read from the entries; the check runs for every analyzer whose entry has more than one build |
| `CATEGORIES` (`api/modules.py`), the unit map in `api/logs_journald.py`, `LOCATION_ANALYZERS` (`api/station_status.py`), `ACTIVITY_KEYS` (`routes/recordings.py`) | read from the entries |
| `BAT_ANALYZER` (`core/archive.py`) with the upload gate (`processor/upload_worker.py`, `modules/work_poller.py`); `BIRDNET_DIR`, `BATS_DIR` and `for_analyzers([...])` in the Processor | the analyzer with an `activity_key`; the workspace from the id |
| The enums `Analyzer`, `ModuleId` and `SettingsSectionName` in `docs/api/openapi.yaml` | generated from the entries; `Module` gains `names` |
| Web: `ANALYZERS` in `lib/labels.ts` (which still says "BatDetect"), `WRITABLE_SECTIONS` and `SECTION_FIELDS` (`lib/settings/section-form.ts`), `SERVICES` (`station/LogsCard.svelte`), the `settings_field_*` messages, the build labels `BIRDNET_MODEL_LABELS` (`lib/settings/fields.ts`), the thresholds per analyzer in `discover/filters.ts` | names and form fields from the Station API at runtime |
| Web, the literal `bats`: the ultrasound mark (`timeline/RecordingRow.svelte`), the filter `activity=bats` (`timeline/filters.ts`, `routes/(station)/timeline/+page.svelte`), the detection preferred for time expansion (`audio/time-expansion.ts`) | the analyzer whose entry has an `activity_key`, and the one that `reads` the raw stream, both from the Station API |
| `silvasonic-birdnet.service`, `silvasonic-bats.service`, `silvasonic-memory-class.service`, `silvasonic.target`, `silvasonic-database-migrate.service`, the paths in the Processor's and the fleet agent's units, `tmpfiles/silvasonic.conf` | rendered at release build from one unit template and the entries; a unit keeps its name |
| `_MEMORY_CLASS_WORKERS` and `_STAGE2_IMPORT_CHECK_STMT` (`deploy/native/install.py`), `_IDLE_WORKERS` and the limit tables (`accept_station.py`), the sum in `tests/unit/test_native_units.py` and its check that every worker has `OOMScoreAdjust` 500 | read from the entries; the check follows §2.6 |
| `MANAGED_SERVICES` (`scripts/build.py`), `build_venv.py`, `build_release.py`, the refused services of `scripts/deploy_dev.py`, `workspace_dirs.txt`, `compose.yml`, `pyproject.toml` | the build lists from the entries; `compose.yml` and the workspace members stay by hand until the container lane ends |

A search for both ids outside the workers' own directories is part of mm6's test, so a place this table missed fails there.

**What stays code of its own:** the worker: loading its model, its signal path and inference, its `details` and what it adds to `analysis_state` (`BatsAnalysisState`), its self-test, and its measuring scripts. A new worker starts from the skeleton the bat worker uses (`AnalysisWorker` in `packages/analysis`); BirdNET keeps its own loop (`BirdNETService`). A label table stays a file of the model; the entry names it. Migrations that name a section are history and stay.

### 2.6 What may run together

*   **Memory is admitted by arithmetic.** A 4 GB station has a cap of 2720 MiB and ships exactly that (`_FOUR_GB_BUDGET_CAP_MIB` in `tests/unit/test_native_units.py`, [ADR-0042 §2.10](0042-native-units-rust-first.md)): BirdNET 768 MiB with BNL, bats 512 MiB. **A third model does not fit beside both; it can take the place of one.** Above 4 GB the limits are 1152 and 640 MiB (`silvasonic-memory-class.service`); no cap is written down for that class, and the package that builds this sets one by ADR-0020's rule (board memory less the reserve).
*   **How a station decides.** The Controller adds the `memory_max` of everything the station runs and of the analyzers switched on, in the order of the switch that last turned each on, against the cap of its memory class. That order is `switches.id`, the order of writing; `switched_on_at` is the station's clock, which may be unset or stepped back, so the view `switched_on` gains `switch_id`. The first that does not fit gets no marker file, so its unit never starts. The station switches nothing off by itself.
*   **What it tells its person.** The module answers `available: false` and `state: unavailable` with a `message` (all three exist in `Module`): what the model needs, what is free, and which model to switch off to make room. The settings page says it before the switch is flipped.
*   **Order of shedding.** The Recorder stays at `OOMScoreAdjust=-999` and the infrastructure at 300. The general model stays at 500; a special model gets 600, so it goes first. Today both workers have 500, and at equal values the kernel takes the process that holds more memory, which is BirdNET. The rule of §2.1 makes the other order the cheap one: hours a special model missed fall back to BirdNET and return to it when it catches up.
*   **Time.** The Recorder has the processor first (`CPUWeight=1000` against 50, `Nice=-10`), and each worker has one core at most (`CPUQuota=100%`). A worker that gets too little falls behind, which loses nothing and shows as waiting recordings (`Module.activity.pending_count`) and as hours not yet analysed (§2.3). A model is entered for a station size with a measured figure, seconds of one Pi 5 core per hour of its stream beside a running Recorder; the analyzers switched on must together stay under two of the four cores. **Not known:** that figure for any build; `Module.activity.average_duration_ms` times 360 recordings an hour gives it on a station.
*   **The Recorder is not touched.** No unit, limit or file of it changes, and it has no database access. The one new write is one more row in the transaction `finish` already opens.

### 2.7 What a person sees

A number is always one count of calls. The marks beside it are additions a person may ignore; none has to be understood to read the number, and there is no second mode.

```
Bats tonight                                    12 calls · 3 species
21:14  Parti-coloured bat    91 %  ▶   heard twice, both agree
21:16  Daubenton's bat       84 %  ▶   heard twice, the other says Pond bat
22:40  Common noctule        77 %  ▶
       ┌ Heard by ─────────────────────────────────────────────────┐
       │ Bat model (BSG-BAT 0.21)   Daubenton's bat   84 %  counts │
       │ BirdNET (V3.0)             Pond bat          31 %         │
       │ [ Show what BirdNET heard ]      [ Confirm ]  [ Reject ]  │
       └───────────────────────────────────────────────────────────┘
```

*   **Both report it:** one row, one count, the words "heard twice, both agree".
*   **They disagree:** one row, the leading model's species, and what the other says. Opened, both are listed with the review buttons.
*   **The choice of another model** is one switch in that panel and in the filter of a list. The page then says whose detections it shows until the choice is taken back.

```
Birds per week                    │ a newer bird model listens since 24 May
▂▃▅▆▇▇▆▅▆▇█▇▆▅▅▆▇▇▇█▇▆│▆▇▇█▇▆▅▆▇▇█▇▆▅▄▃▃▂▂▁    ░░ = not listened to yet
Jan      Mar      May      Jul      Sep      Nov
```

*   **A station that changed its model in May:** the series runs through, with one line at the change and the sentence "Counts before and after this day were made by different models." Hours a model has not analysed are hatched, never drawn as zero.

### 2.8 The way there

Six packages, in this order; the fourth and fifth can swap.

| Package | Builds | Files | Migration | Done when |
| --- | --- | --- | --- | --- |
| **mm2** A range across a change of model | `refuse_mixed_models` goes; `models` in the five answers; `Detection.model_id` | `routes/stats.py`, `routes/detections.py`, `core/schemas/api.py`, `docs/api/openapi.yaml`, `fleet_agent/collect.py` (the `422` fallback and `_merge_timelines` go) | none | A database with rollups of two models of one analyzer answers `200` on all five statistics over the whole range, the sum equals the two per-model sums, `models` names both; the query of §2.3 returns 0 on the fixture and is named for the first station |
| **mm3** Who analysed which hour | `analysis_coverage`, written by `finish` and moved by `clock_reanchor`; `model_id` in a `done` entry | `core/database/pull.py`, `core/schemas/analysis.py`, `packages/analysis/.../worker.py`, `birdnet/service.py`, `processor/indexer.py`, `routes/recordings.py`, `test_gate_table_writers.py` | `0010`: the table and its backfill (`estimated = 1`) | A rolled-back `finish` leaves no row; `failed` and `skipped` write none. A recording finished by two analyzers under an unset clock and then re-anchored across an hour has its coverage in the corrected hour and none in the old one. The backfill equals a recount from `recordings` on a fixture that holds a silent `done` entry finished before any model was registered and a recording that crosses an hour. The backfill is timed on a Pi 5 under the limits of the update (§2.2) against a copy of a station's database |
| **mm4** The leading rule | `lead_rank`, `led_species`, the counted views, `leading.py`; every reader of §2.2; `counted`, `others`, `analysed` and `models` from the coverage | `core/database/` (`analysis_models.py` among it), `core/schemas/analysis_models.py`, `bats/service.py` and `bats/model.py` (rank and led species at registration), `routes/stats.py`, `species.py`, `detections.py`, `recordings.py`, `api/export.py`, `docs/api/openapi.yaml`, case files | `0011`: column, table, views; rank and led species of the bat model where the station has registered it | Each case of §2.1 is a case file and green; the bat model leads its 21 species and *Vespertilio murinus* counts once on a database that had registered it before `0011`, on one where it is switched on only afterwards, and on a fresh one, and the worker starts on all three; the re-anchored recording of mm3 counts once; without a ranked model `counted_rollups` equals `detection_rollups` row for row; a window of 24 hours in which the bat model finished 8 without a detection names it in `models` with `detection_count` 0, no times and those 8 hours in `analysed`, for the right microphone of two; a non-leading detection is read, played and reviewed by its id; `has_detections` and `detection_count` agree; `EXPLAIN QUERY PLAN` shows `led_species` searched by `(model_id, species_id)`; the gate test on readers is green; the timings of §2.2 are taken on a Pi 5 |
| **mm5** Names across versions | `species_synonyms`, its triggers, the candidate generator, `also_known_as`, old slugs in addresses and filters | `core/database/`, one reviewed file in `packages/core`, `scripts/`, `routes/species.py`, `routes/detections.py`, `routes/stats.py` | `0012`: the table, its triggers, its first rows, the named views, the counted views over them | A database with `corvus-monedula` and `coloeus-monedula` shows one species with one series. A database that holds the old row only (`corvus-monedula`; and `eptesicus-nilssonii` from the bat worker) keeps the species and its counts in `/detections`, `/species`, `/stats/categories` and `/stats/summary`, under the current name, with the old row's `watched`, and its picture is served. A database that holds both rows, the old one watched, shows the species watched. With `analyzer=bats` the species list names `cnephaeus-nilssonii` and a filter by either slug finds the bat worker's detections; `analyzer=birdnet` over two builds counts the jackdaw as one species. The old slug answers as §2.4 says. A special model that reports the old name still leads it. `detections` is byte for byte the same before and after; deleting the pair splits them again |
| **mm6** One entry per analyzer | `config/analyzers/*.json`, `AnalyzerEntry`, the readers of §2.5, admission by memory, `OOMScoreAdjust=600` for special models | the places of §2.5 | `0013`: `switched_on` names `switch_id` | A third entry in a test makes the Controller seed its module, the API serve its section and its logs and the budget test count it, with no other file changed; a search finds neither id outside the workers' own directories and the entries; a 4 GB station refuses it with the message of §2.6; an analyzer switched on under a clock ahead of the true time stays before one switched on after the clock was set |
| **mm7** What a person sees | the marks, the choice, the line at a change, the hatching | `web/src`, its messages | none | Browser tests show the four views of §2.7 |

## 3. Options Considered

*   **One leading analyzer per group, by the switch:** Rejected in these two words (§2.1): it hides every species the special model cannot name and reads a backlog as silence.
*   **Leading stored on the detection or the rollup row:** Rejected (§2.2).
*   **Leading per recording:** Rejected. The statistics are hourly and outlive the detections; a second, finer rule for lists would give two answers to one question.
*   **Keep the `422` and let every client choose a model:** Rejected. Each client then builds its own rule, as the fleet agent did.
*   **Merge two detections of one call into one row:** Rejected by the owner's decision (ADR-0046 §6), and it would need a judgement no model made.
*   **Rewrite renamed species by a migration:** Rejected. It rewrites keys of `detection_rollups` and cannot be undone when a pair proves wrong.
*   **An entry per analyzer in Python only:** Rejected. The Controller moves to Rust ([ADR-0059](0059-station-services-to-rust.md) §2.4) and reads the same list.

## 4. Consequences

*   **Positive:** a long-term view is answered across every change of model and shows the change. A second analyzer changes no count it does not lead. A model switched on later, a held worker and a renamed species each have one defined result. A new analyzer is one file and its worker.
*   **Negative:** every statistic costs between 1.1 and 2.7 times what it costs today (§2.2, on x86_64), and the first update pays a backfill that reads every recording row. The schema gains three triggers and the Indexer one more table to keep in step when it corrects a clock. Leading is exact to the hour, not to the recording. A group total can count one call under two names where the general model names a species the special one cannot. Until the entry is built (mm6), the bat worker's rank and led species stand in its code, and in migration `0011` for stations that ran it before.
*   **On acceptance:** the glossary gains "leading model"; `services/database/README.md` gains the tables and views; [ADR-0046](0046-permissive-analysis-models.md) §5's "a synonym table is a later decision" is answered by §2.4.

## 5. Open Questions for the Owner

| Question | Recommended | Alternative |
| --- | --- | --- |
| 1. Does a species only BirdNET can name count inside a group a special model leads? | Yes, as §2.1 decides: otherwise switching on the bat worker removes 34 bats from every list, *Myotis dasycneme* among them | No: the group belongs to the special model, and BirdNET's other species of it are shown only when BirdNET is chosen |
| 2. Does a person's confirmation or rejection change the hourly statistics? | Not with this ADR: they stay what the models reported, and the species list already leaves rejected detections out. A package of its own if wanted, because it changes what every chart of today means | Yes, with mm4: rollups by review state, rebuilt from the detections that still exist |
| 3. Which worker goes first when memory runs out? | The special model (`OOMScoreAdjust=600`): its hours fall back to BirdNET | Leave both at 500: the kernel takes the larger, which is BirdNET |
