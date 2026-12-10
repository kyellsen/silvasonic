# Milestone v0.9.3 — Review and Groups

> **Target:** v0.9.3 — Interim release between two milestones: what `main` gained since v0.9.2, tagged so that a station can be rolled out and rolled back by name
>
> **Status:** ✅ Released as v0.9.3 (release commit of 2026-12-10, candidate `v0.9.3-rc.1`; the final tag follows the candidate's station run, [Release Checklist](../release_checklist.md) §4). See the [release notes](#release-notes)
>
> **References:** [ADR-0032](../../adr/0032-api-first-station-contract.md), [ADR-0034](../../adr/0034-authentication-and-authorization.md), [ADR-0042](../../adr/0042-native-units-rust-first.md), [Milestone v0.9.2](milestone_0_9_2.md), [Milestone v0.10.0](milestone_0_10_0.md), [Milestone v0.11.0](milestone_0_11_0.md), [Milestone v0.16.0](milestone_0_16_0.md), [Fleet Stage 1](milestone_fleet_stage_1.md), [Release Checklist](../release_checklist.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)
>
> **User Stories:** `n/a` (interim release; the stories belong to the milestones named under References)

---

## Overview

v0.9.2 was tagged on 2026-12-07. Since then the repository moved to one branch with pull requests, and work of four milestones landed on it side by side: the Station API and the app on it (v0.10.0, v0.11.0), the fleet server's alerts (Fleet Stage 1), the first step of the animal groups (v0.16.0) and the sign-in core (v0.10.0). None of these milestones is complete. This release closes none of them: it names the state that the measurement device runs, so that the next releases have a tag to upgrade from and a schema version to test against. What each milestone still lacks stays in its own document.

---

## Phase 1: The app reviews detections and shows groups

**Goal:** A person at the station's address can check what the station heard.

### Tasks

- [x] A detection can be confirmed, rejected or corrected (`PATCH /detections/{detection_id}`), one at a time or as a run over a filtered list; the detection retention spares what a person reviewed
- [x] The overview opens with the operational tiles (recording, storage, upload), a strip of open alerts and a bell for critical ones, and fits a phone
- [x] Discover offers the groups the station has heard: the animal groups with detections and the sound classes (engines, voices, …) as a group of their own, from `GET /stats/categories`; lists, statistics, species pages and the export follow the group, and the export names category and validation in every row
- [x] Station settings and a microphone's settings are forms; a change that stops a recording asks first
- [x] The recorded browser specs run in the gate, in a pinned Playwright image

---

## Phase 2: The fleet server alerts

**Goal:** A station that stops recording or reporting is noticed without anyone looking.

### Tasks

- [x] Critical alerts per station with a hold before an alert resolves, limits on pushes per station and code, and resolved alerts kept
- [x] The fleet console shows station cards and a station's detail page; station tokens are listed to the end and copied once

---

## Phase 3: Analysis

**Goal:** The workers share one skeleton, and the models a station can run are in its image.

### Tasks

- [x] BirdNET+ V3.0 ships in the BirdNET image beside V2.4; the Controller chooses the model together with its memory limit. V2.4 stays the default
- [x] The analysis workers run on one shared skeleton; shutdown and backlog behave the same in each
- [x] The bat trigger's lower edge is 15 kHz and its threshold 23 dB; migration `0003` raises a station's stored old defaults and leaves an operator's own values alone
- [x] Microphone profiles: `ultramic_250k`, and AudioMoth and Pettersson M500 matched by their USB identifiers

---

## Phase 4: Sign-in is built and not yet enforced

**Goal:** The tables and rules of [ADR-0034](../../adr/0034-authentication-and-authorization.md) are in the station database before any route asks for them.

### Tasks

- [x] Migration `0004` (schema version 4): users with three roles, sessions, API tokens, the sign-in throttle and the audit log; it removes the administrator that v0.9.2 seeded with a legacy hash, so that an upgraded station is claimed by its owner
- [x] The Controller seeds no user any more
- [x] The contract names the bounds and codes the sign-in routes will answer with, and the app's types follow it
- [x] The fleet agent can read a Station API token from a file

---

## Phase 5: How the repository is worked

### Tasks

- [x] One long-lived branch, `main`, behind pull requests with required checks; arm64 images are built on GitHub for every commit on `main` and every tag, and a station can pull them instead of receiving them from the workstation (`silvasonic_image_source=ghcr`)
- [x] The pipeline pulls every external image with repeated attempts and a time limit, and the stack test prints its diagnostics when it fails
- [x] The network helper of ADR-0048 is in the tree and off by default ([status: partial](https://github.com/kyellsen/silvasonic/blob/main/services/network-helper/README.md))
- [x] `db-viewer` opens the database strictly read-only
- [x] First parts of the native runtime of [ADR-0042](../../adr/0042-native-units-rust-first.md), unused by a station in containers: one data root for every path (`SILVASONIC_DATA_ROOT`), readiness and watchdog messages to systemd, a health server that can be switched off, and analysis workers that load no model while their module is off
- [x] The migration step keeps one dated backup per run (`silvasonic.db.pre-migration-<UTC time>`) instead of replacing the last one
- [x] [ADR-0042](../../adr/0042-native-units-rust-first.md) and its contracts (`recorder-config`, `service-status`, `segment-journal`, `release-manifest`, `fleet-report`) are accepted as documents and schemas; no station service changes behaviour with them

---

## Release Notes

> **AS-IS:** the state of the release commit of v0.9.3, 2026-12-10, the commit of the candidate `v0.9.3-rc.1`.

### Upgrading from v0.9.2

- **The schema goes from version 2 to version 4.** The migration step runs before the services start and writes a dated backup beside the database first. A station that followed `main` is already at version 4 and has nothing to migrate.
- **The administrator v0.9.2 seeded is removed** by migration `0004`. Nothing in this release asks for sign-in, so nothing is locked: the gateway's own login stays the station's only door, as before.
- A station's stored bat trigger defaults are raised by migration `0003`; values an operator set are kept.
- A backup of an earlier release, `silvasonic.db.pre-migration` without a date, stays where it is.

### Known gaps

- **Sign-in is not enforced.** The routes of `/setup` and `/auth` are not served, `GET /info` reports no sign-in method, and the app's sign-in pages stay unused. See [v0.10.0](milestone_0_10_0.md).
- **The Recorder is still the FFmpeg Recorder in a container.** The Rust Recorder and the native units of [ADR-0042](../../adr/0042-native-units-rust-first.md) are on branches, not in this release. See [v0.13.0](milestone_0_13_0.md).
- **Dated migration backups are not pruned yet.** Each is a full copy of the database; a station gains one per release that changes the schema.
- **The eight network operations answer `503`**: the network helper has not run against a real NetworkManager.
- **Bat detection stays off by default.** The trigger still sends too much that is no bat to the model. See [v0.15.0](milestone_0_15_0.md).
- **BirdNET V2.4 is still the bird model.**
- **Discover's groups have rough edges:** a sound class can appear in italics like a scientific name, and a request the station refused still offers a retry. The follow-ups are in review.
- **Not run for this release:** the hardware tests with a USB microphone on the workstation (`just test-hw-all`); the station run of the candidate stands in for them. The full pipeline ran on GitHub's runner on the release commit, not on the workstation.
