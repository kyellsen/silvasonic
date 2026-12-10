# Milestone v0.16.0 — Animal Groups and Sound Classes

> **Target:** v0.16.0 — Every class a model reports is shown as what it is: an animal of its group, a sound that is no species, or a human voice
>
> **Status:** ⏳ Planned (planned on 2026-12-10; it comes before v1.0.0. Phase 1 is ordered. Where Phase 6 stands to v1.0.0 is open, see [Open: Kyell decides](#open-kyell-decides))
>
> **References:** [ADR-0045](../../adr/0045-rust-signal-kernels.md), [ADR-0046](../../adr/0046-permissive-analysis-models.md), [ADR-0053](../../adr/0053-environmental-data-model-and-sources.md) (*Proposed*), [Milestone v0.15.0](milestone_0_15_0.md), [Prior-art survey](../research/prior_art_2026_11.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)
>
> **User Stories:** [Dashboard](../../user_stories/dashboard.md) (sound classes are kept apart from the species)

---

## Overview

**AS-IS (2026-12-10):**

*   **The data model and the Station API carry every group.** A Species has one of eleven categories and is a species or a sound class (`silvasonic.core.schemas.species`); `category` filters detections, species and statistics.
*   **The interface knows three groups:** all, birds and bats. At "all" the list of detections holds sound classes and human voices between the animals, and every class that is neither bird nor bat gets the same sign.
*   **BirdNET+ V3.0 reports more than birds:** insects, amphibians and mammals, sound classes such as engines, sirens and gunshots, and human voices. A search on 2026-12-10 found a published accuracy for its birds only.
*   **V3.0 is not the default model.** Its measurement on the Raspberry Pi is a task of [v0.15.0](milestone_0_15_0.md).
*   **No rule says what a station does with audio in which a person speaks.**
*   **A recording does not say with which gain its samples were written,** and a microphone has no calibration on record. A sound level computed later from the archive needs both.

**TO-BE:** the six phases below. They depend on little of each other:

| Phase | Needs | Can start |
| --- | --- | --- |
| 1 Groups in the interface | nothing | now |
| 2 The capture facts a level needs | the Rust Recorder on `main` ([ADR-0051](../../adr/0051-rust-recorder-and-flac-first-storage.md)) | after the Recorder has merged; done before 2027-01-01 |
| 3 Audio that holds speech | a decision | the design now; decided before V3.0 is the default on a station outdoors |
| 4 V3.0 as the default | v0.15.0's measurement on native units | with v0.15.0 |
| 5 Noise | Phases 2 and 4, the environmental data model of ADR-0053 | in winter, after those |
| 6 Validation of the groups | recordings from the field | late winter 2027 (amphibians), early summer 2027 (grasshoppers and crickets) |

---

## Phase 1: Groups in the Interface

**Goal:** A person sees which groups the station has heard, each as what it is.

### Tasks

- [ ] The Station API gives the figures of each species category in a time window (species and detections), and says whether an accuracy is published for that group
- [ ] Discover builds its group switch from those figures; a group the station has not heard is not offered
- [ ] Sound classes and human voices have a place of their own and never stand between the animals in a list, a count or an export
- [ ] A sign of its own for each group
- [ ] A class without a common name in the language of the interface shows its scientific name
- [ ] The figures of a group without a published accuracy carry the mark "unvalidated" wherever they are shown, the export included
- [ ] The fleet's Console shows the same groups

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
- [ ] Built as the ADR decides, with a test on recorded speech

---

## Phase 4: BirdNET+ V3.0 as the Default

**Goal:** A station reports the groups of Phase 1 by itself.

The measurement and the change of the default are tasks of [v0.15.0](milestone_0_15_0.md) and are not repeated here.

### Tasks

- [ ] On a station that runs V3.0, its animal groups, sound classes and human voices arrive in the places Phase 1 built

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

## Open: Kyell decides

| Question | Recommended | Alternative |
| --- | --- | --- |
| Where Phase 6 stands to v1.0.0 | v1.0.0 shows these groups marked "unvalidated"; each validation is a release after its season | v1.0.0 after the summer of 2027 |
| What a station does with audio that holds speech | decided with Phase 3's ADR | — |

---

## Out of Scope (Deferred)

| Item                                                                             | Target Version         |
| -------------------------------------------------------------------------------- | ---------------------- |
| Bush-crickets that call in ultrasound: a model of their own on the 384 kHz stream | after v1.0.0, research |
| Rain, wind and thunder recognised from the audio                                 | not planned            |

> **Note:** BirdNET hears up to 16 kHz. A search on 2026-12-10 found no free model for ultrasonic bush-crickets; the audio they are in is archived, so a later model can read the whole record.
