# Milestone v0.9.7 — Stations from Blank Media

> **Target:** v0.9.7 — Interim release: a blank card or SSD becomes a finished A/B station, and start times are exact
>
> **Status:** ✅ **Release commit of 2026-12-28**; the candidate `v0.9.7-rc.1` and the final tag share it. The final tag's message names the pipeline run and the station run.
>
> **References:** [ADR-0044](../../adr/0044-rollout-and-updates.md), [ADR-0057](../../adr/0057-provisioning-new-stations.md), [ADR-0058](../../adr/0058-central-applications.md), [ADR-0059](../../adr/0059-station-services-to-rust.md), [Milestone v0.9.6](milestone_0_9_6.md), [Milestone v0.14.0](milestone_0_14_0.md)
>
> **User Stories:** `n/a` (interim release)

---

## Phase 1: Slots on a real station (ADR-0044 §5)

**Goal:** A running station is converted to A/B slots, and the next release reaches it as a slot update.

### Tasks

- [x] The slot image for the Raspberry Pi 5, built from locked packages with committed trust anchors
- [x] The conversion, steps 6 to 11: the first station runs on slots since 2026-12-24, and both slots have run
- [ ] Step 12, retiring the old system: [v0.14.0](milestone_0_14_0.md), after some days on slots

---

## Phase 2: New stations (ADR-0057)

**Goal:** Up to a hundred stations are written, registered and delivered with one tool and one batch file.

### Tasks

- [x] `provision.py write`, `enrol`, `replace`, `status`, `deliver` and `retire`
- [x] The first boot accepts slot A, tries slot B and confirms it
- [x] The fleet server and the Console know a station's lifecycle: on the bench, on the way, in the field, retired
- [ ] A real card and a real SSD written, `rpiboot` against a real board: with the next hardware at hand

---

## Phase 3: Boundaries and Rust (ADR-0058, ADR-0059)

### Tasks

- [x] The fleet server and the Console live under `central/`, apart from the station's services
- [x] Tests hold the boundaries between the services: imports, files, units, the typed web client
- [x] Status words are typed, and a contract cannot break unnoticed between two releases
- [x] The network helper is a Rust program; it is off until a station's owner enables it

---

## Phase 4: Exact start times

### Tasks

- [x] A segment's start follows the microphone's measured rate instead of the nominal one

---

## Release Notes

> **AS-IS:** what a station can do with this release.

### Upgrading from v0.9.6

- **The station's schema stays at version 7.** Nothing is migrated.
- **The fleet server goes first.** It migrates its own database to version 5 and accepts reports of v0.9.6 stations.
- A station on slots takes this release as a signed slot bundle: one reboot, then a trial that confirms itself or returns to the slot before.
- The start time of a segment is no longer up to 2 s late. Recordings already stored keep their start times.
- The Wi-Fi watchdog is gone; NetworkManager alone keeps the connection.

### Known gaps

- No real card or SSD has been written by `provision.py`, and `rpiboot` has not run against a real board. A virtual machine boots what the tool writes.
- The start times are proven in simulation; the figures on a station are measured with the candidate.
- The Rust network helper has not run on the Raspberry Pi's own Wi-Fi chip.
- An update is brought to the station by hand; there is no update server.
