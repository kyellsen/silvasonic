# Milestone v0.9.2 — Pictures and Names

> **Target:** v0.9.2 — Patch release: species pictures and common names as the first night outdoors showed them missing, and the development mock retired
>
> **Status:** ✅ Released as v0.9.2 (release commit of 2026-12-07, candidate `v0.9.2-rc.1`; the final tag follows the candidate's station run, [Release Checklist](../release_checklist.md) §4). See the [release notes](#release-notes)
>
> **References:** [ADR-0020](../../adr/0020-resource-limits-qos.md), [ADR-0046](../../adr/0046-permissive-analysis-models.md), [Milestone v0.9.1](milestone_0_9_1.md), [Milestone v0.11.0](milestone_0_11_0.md), [Release Checklist](../release_checklist.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)
>
> **User Stories:** `n/a` (stabilization)

---

## Overview

v0.9.1 ran for a night outdoors on the measurement device ([station run of v0.9.1](milestone_0_9_1.md#station-run)). The station heard 24 species and showed none of them with a picture, and its German interface named them in English. This release fixes both, takes the first app changes that followed from looking at that night's detections, and removes `web-mock` from every station. It changes no schema.

---

## Phase 1: Pictures and names

**Goal:** A species the station detects is shown with its picture and in the language of the interface.

### Tasks

- [x] The enrichment reads the addresses Wikipedia names its pictures by today: a query string, a second Wikimedia host, thumbnails in standard widths only. A rendering that is refused for now gives way to the article's own thumbnail, and a full queue pauses between two species
- [x] The app shows a species' picture in every list of detections and species, with a placeholder where the station has none; a picture that failed is asked for again after a few minutes
- [x] BirdNET V2.4 has its common names in 37 languages: the image fetches the label files of BirdNET-Analyzer v2.4.0 against pinned checksums, and the worker gives each species row the languages it lacks without touching a name the row has
- [x] The detection list's minimum confidence is a slider in steps of 5 %, whose lower end is the station's own analysis threshold

---

## Phase 2: Retired and bounded

**Goal:** A station runs nothing it does not need, and the follow-ups of v0.9.1's reviews are in.

### Tasks

- [x] `web-mock` is retired (refactoring R11): out of the stack, the workspace, the build and the tests; the station play removes its container. The budget of a default station holds without an exception
- [x] An invalid `SILVASONIC_RECORDER_MEMORY_LIMIT` is logged once, not at every reconcile, and the value is bounded
- [x] The write-stall tests hold under parallel load: on btrfs one container's stall can hold another's `fsync`, so the two never stall at once and the buffered write is timed inside the container

---

## Release Notes

> **AS-IS:** the state of the release commit of v0.9.2, 2026-12-07, the commit of the candidate `v0.9.2-rc.1`.

### Upgrading from v0.9.1

- No migration: the schema stays at version 2.
- **Building the BirdNET image needs GitHub** beside the registries it needed before: the label files come from a pinned commit there, and a file that differs or cannot be fetched fails the build.
- A station gains its pictures and names by itself. At its first start the BirdNET worker asks Wikipedia again for every species without a picture, and gives every species row its names.
- `web-mock` is gone. The station play removes its container; a host updated without the play removes it once by hand ([deploy/prototype](https://github.com/kyellsen/silvasonic/blob/main/deploy/prototype/README.md)). `/web-mock` no longer answers.

### Known gaps

- **Pictures are fetched at 960 px and shown at that size in every list.** A small rendering for lists is in work.
- **A picture's author and licence are shown on the species' page and its card,** one step from a list of species and two from a row of detections, not beside every picture. The rule is decided in the licensing review of [v1.0.0](milestone_1_0_0.md).
- **Detections stored before a station's location was entered are unfiltered** and may name species that do not occur at the site.
- **BirdNET V2.4 is still the bird model.** BirdNET+ V3.0 follows once it is measured on the station ([v0.15.0](milestone_0_15_0.md)).
- The gaps of [v0.9.1](milestone_0_9_1.md#known-gaps) stand.

### Gates of the Release Checklist

The gates of a patch release ([Release Checklist](../release_checklist.md) §0).

| Gate | Result |
| --- | --- |
| `just ci` | Passed in the local gate on the tree of this commit, together with the web gate and the Playwright suite in its container. The final tag names the CI run of the release commit |
| Regression tests | Each fix has its tests: the enrichment's addresses and fallbacks in `packages/core/tests/unit/test_wiki_enricher.py`, the names in the BirdNET worker's unit and integration tests, pictures and slider in the app's unit and Playwright tests |
| Station run | The final tag records the run of the candidate it is set on |
