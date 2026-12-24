# Milestone v0.9.6 — Slot Groundwork

> **Target:** v0.9.6 — Patch release: what a station needs before it can run on A/B slots
>
> **Status:** ✅ **Release commit of 2026-12-24**; the candidate `v0.9.6-rc.1` and the final tag share it. The final tag's message names the pipeline run and the station run.
>
> **References:** [ADR-0044](../../adr/0044-rollout-and-updates.md), [ADR-0056](../../adr/0056-station-state-layout-for-ab-updates.md), [Milestone v0.9.5](milestone_0_9_5.md), [Milestone v0.14.0](milestone_0_14_0.md)
>
> **User Stories:** `n/a` (patch release)

---

## Phase 1: The state of a station (ADR-0056)

**Goal:** What a station has to keep lies where two systems can share it.

### Tasks

- [x] A migration writes a journal, and a unit at boot restores the backup of a migration that was not confirmed
- [x] The installer's records lie in `/var/lib/silvasonic-install`, outside `/opt`; there is one way back
- [x] The station's user, directories and mounts are declared to systemd; the workers' memory class is set at every boot

---

## Phase 2: Slots (ADR-0044 §5)

**Goal:** Two systems on one disk, an update that is tried once and falls back by itself.

### Tasks

- [x] The slot image is built from a release and locked, verified packages
- [x] The switcher installs a signed bundle, tries it once, confirms it after an acceptance or falls back
- [x] The switcher is proven on the real amd64 image in a VM that boots by the Pi 5 firmware's rules: seven cases with their controls
- [x] The conversion of a running station, steps 0 to 5 (inventory, copies, number, shrink, partition table), each with its way back, rehearsed on a stand-in with power cuts
- [ ] The conversion, steps 6 to 12, and the first station on slots: [v0.14.0](milestone_0_14_0.md)

---

## Phase 3: Containers leave

### Tasks

- [x] The Controller's container mode and the database viewer are removed; their proofs run on native processes
- [x] A station in a box: the real bundle, installed by the installer, in a Debian container with systemd

---

## Release Notes

> **AS-IS:** what a station can do with this release.

### Upgrading from v0.9.5

- **The schema stays at version 7.** Nothing is migrated.
- The Recorder restarts once, as with every release.
- The installer moves its records from `/opt` to `/var/lib/silvasonic-install`.
- A bat call can be played ten times slower in the app.

### Known gaps

- No station runs on slots yet; the slot image for the Raspberry Pi is not built.
- The known gaps of [v0.9.5](milestone_0_9_5.md) still stand, except that an installation from the bundle alone is now tested in a container.
