# Milestone v0.16.0 — Animal Groups and Sound Classes

> **Target:** v0.16.0 — Every class a model reports is shown as what it is: an animal of its group, a sound that is no species, or a human voice
>
> **Status:** 🔨 In Progress (planned on 2026-12-10; it comes before v1.0.0. Phase 1 is complete. Since 2026-12-28 Phases 1, 4 and 8 are a condition of v1.0.0 (owner). Where Phases 6 and 7 stand to v1.0.0 is open, see [Open: Kyell decides](#open-kyell-decides))
>
> **References:** [ADR-0045](../../adr/0045-rust-signal-kernels.md), [ADR-0046](../../adr/0046-permissive-analysis-models.md), [ADR-0053](../../adr/0053-environmental-data-model-and-sources.md) (*Proposed*), [ADR-0060](../../adr/0060-several-models-on-one-recording.md) (*Proposed*), [Milestone v0.15.0](milestone_0_15_0.md), [Prior-art survey](../research/prior_art_2026_11.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)
>
> **User Stories:** [Dashboard](../../user_stories/dashboard.md) (sound classes are kept apart from the species)

---

## Overview

**AS-IS (2026-12-10; the points on the interface, V3.0 and several models on 2026-12-28):**

*   **The data model and the Station API carry every group.** A Species has one of eleven categories and is a species or a sound class (`silvasonic.core.schemas.species`); `category` filters detections, species and statistics.
*   **The interface offers every group the station has heard,** each with its own sign, and keeps sound classes and human voices apart from the animals (since v0.9.3); the fleet's Console shows the same groups per station from its reported daily timeline.
*   **BirdNET+ V3.0 reports more than birds:** insects, amphibians and mammals, sound classes such as engines, sirens and gunshots, and human voices. A search on 2026-12-10 found a published accuracy for its birds only.
*   **A second model hears insects above BirdNET's range.** BirdNET hears up to 16 kHz. [EuroInsectNet](https://huggingface.co/HearTheSpecies/InsectNet) covers 80 European grasshoppers, crickets and cicadas from audio at 96 kHz, so up to 48 kHz; its card reports a macro F1 of 0.67 on the authors' test set (read on 2026-12-10). Its licence is CC BY-NC-SA 4.0 and it comes as PyTorch weights only. Nothing of it has run here.
*   **What V3.0 can name** (its 12K label list): 9,788 birds, 802 insects, 649 amphibians, 419 mammals (some thirty of them bats), 35 fish, 15 reptiles, one arachnid, and 16 sound classes. German names are missing for 667 of the insects and 403 of the amphibians.
*   **V3.0 is the only bird model on `main`** (2026-12-29, [v0.15.0](milestone_0_15_0.md)); the first station has run it since 2026-12-17.
*   **V3.0's bats and human voices are filed in their own groups** (Phase 4, 2026-12-29): Mammalia genera of the order Chiroptera (`CHIROPTERA_GENERA`) map to `bat`, *Homo sapiens* is stored as `sound_class` under `human`, unknown taxon groups raise `LabelTableError`, and migration `0009` corrects rows a station already holds.
*   **Two models on one recording are not thought through in the figures:** the statistics add up two analyzers and refuse a time range with two models of one analyzer (`refuse_mixed_models` in `services/api/src/silvasonic/api/routes/stats.py`). A range that reaches back before the change from V2.4 to V3.0 is therefore refused. [ADR-0060](../../adr/0060-several-models-on-one-recording.md) (*Proposed*, 2026-12-29) designs the rule; nothing of it is built.
*   **No rule says what a station does with audio in which a person speaks.**
*   **A recording does not say with which gain its samples were written,** and a microphone has no calibration on record. A sound level computed later from the archive needs both.

**TO-BE:** the eight phases below. They depend on little of each other:

| Phase | Needs | Can start |
| --- | --- | --- |
| 1 Groups in the interface | nothing | now |
| 2 The capture facts a level needs | the Rust Recorder on `main` ([ADR-0051](../../adr/0051-rust-recorder-and-flac-first-storage.md)) | after the Recorder has merged; done before 2027-01-01 |
| 3 Audio that holds speech | a decision | the design now; decided before a station runs outdoors for good |
| 4 V3.0 as the only bird model | the removal of V2.4 (v0.15.0) | next after v0.9.7 |
| 5 Noise | Phases 2 and 4, the environmental data model of ADR-0053 | in winter, after those |
| 6 Validation of the groups | recordings from the field | late winter 2027 (amphibians), early summer 2027 (grasshoppers and crickets) |
| 7 Insects above BirdNET's range | a yes to fetching the weights; for its validation, recordings of summer 2027 | the trial at the desk, at any time |
| 8 Several models on one recording | the design ([ADR-0060](../../adr/0060-several-models-on-one-recording.md), *Proposed*) accepted, then nothing | the first package now; built before the bat worker is switched on beside V3.0 |

---

## Phase 1: Groups in the Interface

**Goal:** A person sees which groups the station has heard, each as what it is.

### Tasks

- [x] The Station API gives the figures of each species category in a time window (species and detections), and says whether an accuracy is published for that group (`GET /stats/categories`; the export of detections names category and validation in every row)
- [x] Discover builds its group switch from those figures; a group the station has not heard is not offered (`3608371a`, `web/src/lib/discover/filters.test.ts`, `web/e2e/discover.spec.ts`)
- [x] Sound classes and human voices have a place of their own and never stand between the animals in a list, a count or an export (`filters.test.ts`, `export.test.ts`, `web/e2e/discover-tabs.spec.ts`)
- [x] A sign of its own for each group (`b7b4500c`, `web/src/lib/species/category-icon.ts`: a new category without a sign fails type-checking)
- [x] A class without a common name in the language of the interface shows its scientific name (`web/src/lib/species/name.test.ts`)
- [x] The figures of a group without a published accuracy carry the mark "unvalidated" in Discover, on the species page and in the statistics, and in every row of the export (`UnvalidatedNotice.svelte`, `services/api/src/silvasonic/api/export.py`)
- [x] The fleet's Console shows the same groups (`GET /stats/detections/timeline?include_categories=true`, `central/fleet/src/silvasonic/fleet/migrations/0006_daily_category_counts.sql`, `web/src/lib/fleet/FleetTimelineGroups.svelte`, `web/src/lib/fleet/FleetTimelineDays.svelte`, `web/src/lib/fleet/categories.test.ts`, `web/e2e/fleet-groups.spec.ts`)

---

## Phase 2: The Capture Facts a Level Needs

**Goal:** A sound level can be computed from the archive years later, because every recording says how its samples were made.

Species and levels can be computed again from archived audio. An unknown reference level or a gain that was changed without a record cannot be recovered, so this phase is done before continuous operation begins ([ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md), target 2027-01-01).

### Tasks

- [ ] Each recording states the gain its samples were written with
- [ ] A microphone's calibration (its sensitivity, how it was found, since when) is data with a history; a new value never overwrites an earlier one
- [ ] The hardware guide says how a microphone's gain is set and recorded

---

## Phase 3: Audio That Holds Speech

**Goal:** A station has one decided rule for audio in which a person speaks, before a model that names human voices runs on it outdoors.

### Tasks

- [ ] An ADR: what a station keeps, shows, plays, uploads and exports of such audio, and how speech is recognised. The [prior-art survey](../research/prior_art_2026_11.md) proposes a block that fails closed. The rule to record everything ([AGENTS.md](https://github.com/kyellsen/silvasonic/blob/main/AGENTS.md) §1) and this one pull in opposite directions; the ADR settles it
- [ ] Whatever recognises speech is measured on a station's own recordings before the ADR relies on it: one that takes birdsong for speech would block good audio, one that misses distant speech protects nobody
- [ ] Built as the ADR decides, with a test on recorded speech

---

## Phase 4: BirdNET+ V3.0 as the Only Bird Model

**Goal:** Every class V3.0 can report arrives in the group it belongs to, in the backend and in the interface.

The removal of V2.4 and the measurement of the builds are tasks of [v0.15.0](milestone_0_15_0.md) and are not repeated here.

### Tasks

- [ ] On a station that runs V3.0, its animal groups, sound classes and human voices arrive in the places Phase 1 built. Tests on the label tables, a migrated database, the API and the interface show it (`services/api/tests/integration/test_birdnet_v3_categories.py`, `web/src/lib/species/all-categories.test.ts`, `web/src/routes/(station)/discover/birdnet-v3-pages.test.ts`, `web/e2e/time-expansion.spec.ts`); open: seen on a station that runs a release with migration `0009`
- [x] A test walks through all classes of every V3.0 build a station may run: each has a category, a record type that agrees with it, a name to show and a place in the interface; a class or a taxon group a later build adds fails the test instead of ending up under `other` (`services/birdnet/tests/unit/test_v3_label_tables.py`, `services/birdnet/tests/fixtures/label_tables/`, `services/birdnet/src/silvasonic/birdnet/labels.py`)
- [x] Bats are bats: the species of the order Chiroptera get the category `bat`, from a list by order, not `mammal`; rows a station already has are corrected by a migration (`CHIROPTERA_GENERA` in `packages/core/src/silvasonic/core/schemas/species.py`, `packages/core/src/silvasonic/core/database/migrations/0009_species_bat_and_human.sql`, `packages/core/tests/integration/test_schema_upgrade.py`)
- [x] A stored class's record type agrees with its category: until Phase 4, V3.0 stored *Homo sapiens* as a species under the category `human`, and an animal of a taxon group without a category as a species under `other`, while both categories count as sound classes. Classes of `human` are stored as sound classes, and such an animal gets a category that counts as a species group — decided in Phase 4 (D3) as refusing any unknown taxon group with `LabelTableError` rather than filing it under `other` (`services/birdnet/src/silvasonic/birdnet/labels.py`, `services/birdnet/src/silvasonic/birdnet/species.py`, `packages/core/src/silvasonic/core/database/migrations/0009_species_bat_and_human.sql`)

---

## Phase 5: Noise

**Goal:** A station says how loud it was and what made the noise.

### Tasks

- [ ] Sound levels per interval from the recorded audio (equivalent level, percentiles, day and night), stored as series of the environmental data model ([ADR-0053](../../adr/0053-environmental-data-model-and-sources.md)); the language by the rule of [ADR-0045](../../adr/0045-rust-signal-kernels.md)
- [ ] The sources of noise from V3.0's sound classes, beside the levels
- [ ] Their operations in the contract and their place in the interface

---

## Phase 6: Validation of the Groups

**Goal:** The mark "unvalidated" falls for a group once its detections were checked against recordings from the field.

### Tasks

- [ ] Amphibians, from late winter 2027: a reviewed sample and a least confidence for the group
- [ ] Grasshoppers and crickets, from early summer 2027: the same
- [ ] Mammals, as a station hears them
- [ ] The sample is reviewed with the review of detections the interface has ([v0.11.0](milestone_0_11_0.md))

---

## Phase 7: Insects above BirdNET's Range

**Goal:** A station with an ultrasonic microphone reports the grasshoppers and crickets whose song BirdNET cannot hear, if a trial shows that the model holds on a station's recordings.

EuroInsectNet is under CC BY-NC-SA 4.0. By [ADR-0046](../../adr/0046-permissive-analysis-models.md) such a model is an option the operator fetches, never a default and never part of a release.

### Tasks

- [ ] A trial at the desk: the weights converted to a runtime the station has, the 384 kHz stream brought to the model's 96 kHz, the cost on the Raspberry Pi 5 beside a running Recorder, and the result on recordings whose species are known
- [ ] A decision from the trial: a worker as the operator's option, or nothing
- [ ] If a worker: built on the pattern of the bat worker, its detections in the groups of Phase 1 and marked "unvalidated" until Phase 6 has checked them with recordings of summer 2027

---

## Phase 8: Several Models on One Recording

**Goal:** One recording can be analysed by BirdNET and beside it by special models for single groups, and every figure still counts a call once.

Decided on 2026-12-28 ([ADR-0046 §6](../../adr/0046-permissive-analysis-models.md#6-amendment-2026-12-28-v24-goes-several-models-may-read-one-recording)). The base exists: a worker of its own per analyzer, a state per recording and analyzer, and the model on every detection.

### Tasks

- [ ] The design is accepted: [ADR-0060](../../adr/0060-several-models-on-one-recording.md) (*Proposed* on 2026-12-29; accepting it is the owner's, with its three open questions). It decides what counts when two models report the same species at the same time: a model leads the species it can name in the hours it has analysed, lists and counts take the leading one, the other's detections stay stored, can be chosen, and show as agreement or contradiction

The packages of [ADR-0060 §2.8](../../adr/0060-several-models-on-one-recording.md#28-the-way-there), in their order; each row there names its files, its migration and its test of success:

- [ ] **mm2:** a time range across a change of model is answered instead of refused, and the answer names the models that counted
- [ ] **mm3:** the station records which model analysed which hour of which microphone; the details of a recording name the model that analysed it
- [ ] **mm4:** the station's statistics, lists and exports follow the leading rule instead of adding two analyzers up; a detection names its model, whether it counts, and what the other models found at the same time
- [ ] **mm5:** a species renamed between versions of a model stays one species, by a reviewed table of names applied at reading
- [ ] **mm6:** a new analyzer is an entry in one place (its unit and limits, its settings, its groups, its models), not a change in the Controller, the API and the interface each; what each further model costs beside a running Recorder is part of its admission ([ADR-0020](../../adr/0020-resource-limits-qos.md)): a station with 4 GB takes only the models that fit, and says which do not
- [ ] **mm7:** the interface shows agreement and contradiction, the choice of another model, the change of a model in a chart, and hours a model has not analysed yet

Further special models, for example for birds, come after v1.0.0 (roadmap, v1.3.0).

---

## Open: Kyell decides

| Question | Recommended | Alternative |
| --- | --- | --- |
| Where Phases 6 and 7 stand to v1.0.0 | v1.0.0 shows these groups marked "unvalidated", and each validation is a release after its season; the trial of Phase 7 runs before v1.0.0, and a worker follows only if the trial holds | v1.0.0 after the summer of 2027; or the worker of Phase 7 as a condition of v1.0.0 |
| What a station does with audio that holds speech | decided with Phase 3's ADR | — |

---

## Out of Scope (Deferred)

| Item                                                                          | Target Version         |
| ----------------------------------------------------------------------------- | ---------------------- |
| A model of our own for insects, trained on permissively licensed recordings   | after v1.0.0, research |
| Rain, wind and thunder recognised from the audio                              | not planned            |

> **Note:** Every stream is archived in full, so a model that comes later can read the whole record.
