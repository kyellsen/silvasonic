# Milestone v0.9.5 — Clock Correction

> **Target:** v0.9.5 — Patch release: the start times of recordings made before the clock was synchronised, and the fleet agent's detection days
>
> **Status:** ✅ **Release commit of 2026-12-21**; the candidate `v0.9.5-rc.1` and the final tag share it. The final tag's message names the pipeline run and the station run.
>
> **References:** [ADR-0051](../../adr/0051-rust-recorder-and-flac-first-storage.md), [ADR-0056](../../adr/0056-station-state-layout-for-ab-updates.md), [Milestone v0.9.4](milestone_0_9_4.md), [Milestone Fleet Stage 1](milestone_fleet_stage_1.md)
>
> **User Stories:** `n/a` (patch release)

---

## Phase 1: Start times before the clock is synchronised

**Goal:** A station without a clock battery puts its recordings at the right time after a power cut.

### Tasks

- [x] The Recorder writes the offset it measured when the clock was synchronised into its segment journal (`clock_reanchor`, segment-journal 1.1.0); the audio path is unchanged
- [x] The Processor corrects the start times of that run's earlier recordings, shifts their detections and counts them in the right hour; the original time and the quality of the time are kept (migration `0007`, schema version 7)
- [x] Segments are ordered by run and sequence, so a clock that jumps backwards does not reorder them
- [x] `measure_station` accounts for the correction instead of reading it as a gap

---

## Phase 2: The fleet agent's detection days

**Goal:** A station that changed its BirdNET model still reports its days.

### Tasks

- [x] The agent asks for the timeline of each analyzer's active model when the window holds two models, which the Station API rightly refuses to add up
- [x] A refused read is logged once per cycle with its status and reason

---

## Phase 3: Tests and design

### Tasks

- [x] One logging configuration per test session, restored after each test, with a tripwire for tests that leak theirs
- [x] The state layout of a station for A/B updates is decided ([ADR-0056](../../adr/0056-station-state-layout-for-ab-updates.md)); none of it is built in this release

---

## Release Notes

> **AS-IS:** what a station can do with this release.

### Upgrading from v0.9.4

- **The schema goes from version 6 to version 7.** The installer migrates with a dated backup beside the database before it switches; a rollback restores that backup, and detections made in between are lost from the database (the recordings stay).
- The Recorder restarts once, as with every release.
- Recordings from before the update keep their times: the offset exists only in journals this release's Recorder writes.
- The report format of the fleet agent is unchanged; the fleet server needs no update for it.

### Known gaps

- A segment whose journal line reaches the Indexer in a later batch than the correction can raise a warning about a gap across runs; the times are right.
- A station whose time zone is not a whole number of hours from UTC reports no detection days to the fleet server yet.
- The known gaps of [v0.9.4](milestone_0_9_4.md) that this release does not name still stand: sign-in is not enforced, bat detection is off by default, no fresh station has been installed from the bundle alone.
