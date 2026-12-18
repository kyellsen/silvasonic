# Milestone v0.9.4 — Native Recorder

> **Target:** v0.9.4 — Interim release between two milestones: what `main` gained since v0.9.3, tagged so that a station and the fleet server can be rolled out and rolled back by name
>
> **Status:** ✅ **Released on 2026-12-18 as `v0.9.4`** on the commit of the third candidate `v0.9.4-rc.3`: the station without containers. The first candidate `v0.9.4-rc.1` (2026-12-13) was the container stack with the native Recorder; the second `v0.9.4-rc.2` had no bundle (its proof staged the installer wrongly). The station took the third candidate as its first update through the installer (exit 0, a Recorder stop of 0.24 s, acceptance 9 of 9); the owner released it on the clean night of the release before, without the two-hour run of the [Release Checklist](../release_checklist.md) §4.
>
> **References:** [ADR-0042](../../adr/0042-native-units-rust-first.md), [ADR-0051](../../adr/0051-rust-recorder-and-flac-first-storage.md), [ADR-0034](../../adr/0034-authentication-and-authorization.md), [ADR-0047](../../adr/0047-fleet-stage-1-status-reports.md), [ADR-0053](../../adr/0053-environmental-data-model-and-sources.md), [Milestone v0.9.3](milestone_0_9_3.md), [Milestone v0.10.0](milestone_0_10_0.md), [Milestone v0.11.0](milestone_0_11_0.md), [Milestone v0.13.0](milestone_0_13_0.md), [Milestone v1.2.0](milestone_1_2_0.md), [Milestone Fleet Stage 1](milestone_fleet_stage_1.md)
>
> **User Stories:** `n/a` (interim release; the stories belong to the milestones named under References)

---

## Overview

v0.9.3 was released on 2026-12-10. Since then the Recorder changed hands: the FFmpeg Recorder in a container is deleted, and the Rust Recorder runs as a native systemd unit. Around it, work of five milestones landed on `main` side by side: the native runtime and its release path (v0.13.0), the sign-in routes (v0.10.0), the app on the Station API (v0.11.0), the Fleet Console (Fleet Stage 1) and the environmental data model (v1.2.0). None of those milestones is closed by this release; it names the state so that a station and the fleet server can be rolled out to it by tag.

---

## Phase 1: The Recorder is native

**Goal:** Capture no longer depends on a container runtime or on FFmpeg.

### Tasks

- [x] The Rust Recorder captures, writes FLAC segments and keeps a segment journal ([ADR-0051](../../adr/0051-rust-recorder-and-flac-first-storage.md)); the FFmpeg Recorder and its image are deleted, with no fallback
- [x] udev starts one Recorder unit per enrolled microphone; the station play installs the release and proves the start path
- [x] The Processor reads the Recorder's segment journal instead of scanning directories
- [x] The Recorder gives up the page cache of segments it has synced, so that a long run does not crowd out the analysis workers
- [x] A Wi-Fi watchdog reconnects a station that lost its network, without touching the capture path

---

## Phase 2: The release path of the native stage

**Goal:** A station can be built from a release tarball instead of images.

### Tasks

- [x] The release builder packs a full station release (`--stage 2`): the Recorder binary, a Python environment built for the target with an ABI check and shipped bytecode, the app's static build, the model catalogue and the units
- [x] The native installer (`deploy/native/install.py`) installs, upgrades and rolls back such a release under a `silvasonic` system user, with its own preflight and a record of every host file it manages
- [x] The acceptance check (`deploy/native/accept_station.py`) judges an installed station read-only: units, Recorder state, database, status files
- [x] The Controller has a native mode, the services log to the journal, and the analysis workers idle without loading their numeric stack while their module is off
- [x] A process harness and native smoke suites test the services without containers

---

## Phase 3: Sign-in routes and the API the app needed

**Goal:** The routes of [ADR-0034](../../adr/0034-authentication-and-authorization.md) answer, before anything is locked behind them.

### Tasks

- [x] `POST /setup`, the `/auth/*` routes, users with roles and the audit log are served; migration `0005` adds the trusted devices
- [x] Downloads, filters and the reads the app lacked are served
- [x] `GET /environment/current` and `GET /environment/observations` are served behind the `weather` module, which no station has ([ADR-0053](../../adr/0053-environmental-data-model-and-sources.md))

---

## Phase 4: The app reaches what the API serves

**Goal:** What the backend can answer is reachable in the interface.

### Tasks

- [x] The Overview names the species new in the period and shows whether analysis keeps up
- [x] Statistics by microphone and by minimum confidence, on the statistics page and on each species page
- [x] A detection shows how it was made; a microphone profile's facts are readable; the station page filters by enrollment state; the logs card searches and looks back at a past window; upload attempts narrow by period
- [x] A custom window that falls into a clock change is refused with its reason instead of silently becoming another view

---

## Phase 5: The fleet

**Goal:** One Console for the stations that report.

### Tasks

- [x] The Fleet Console shows resolved alerts as history, the facts of a station's last report, a filter by station state and timeline buckets, and removes a station behind a typed confirmation
- [x] The fleet agent and the network helper are ready to run as native units

---

## Phase 6: Environmental data and how the repository is worked

### Tasks

- [x] Migration `0006` (schema version 6) replaces the unused weather table by the model of [ADR-0053](../../adr/0053-environmental-data-model-and-sources.md): sources, series, observations and fetches, a catalogue of quantities, one writer in core
- [x] `services/weather` exists as a package with its provider library pinned; it has no job yet and is not part of a station release
- [x] Pull requests run a fast tier of the pipeline when the full pipeline was attested locally on the same commit; tags always run the full tier
- [x] The gate of a work package calls the tests the way the pipeline does and runs the integration tier where a change can reach it

---

## Release Notes

> **AS-IS:** the first two sections describe the release commit of 2026-12-13 (candidate `v0.9.4-rc.1`); "Since the first candidate" describes what the second candidate `v0.9.4-rc.2` of 2026-12-18 adds. The version number is the same; a station tells the two apart by the release id (`0.9.4+<commit>`).

### Upgrading from v0.9.3

- **The Recorder container is gone.** A station of v0.9.3 records with the FFmpeg Recorder in a container; this release has none. The station play (`deploy/prototype/station.yml`) installs the native Recorder from the release tarball and starts it through udev; the other services stay in containers at this stage. Recording stops for the length of the rollout.
- **The schema goes from version 4 to version 6.** The migration step runs before the services start and writes a dated backup beside the database first. A station that followed `main` may already be at version 5.
- **Migration `0006` refuses a database whose `weather_observations` table holds a row**, and leaves it unchanged. No service ever wrote that table, so a station holds none; read the count before the rollout.
- **Nothing asks for sign-in.** The routes are served, enforcement is off, and the gateway's own login stays the station's only door, as before.
- **The fleet server** takes this release before its stations do. Its report format is unchanged since v0.9.3.

### Since the first candidate (`v0.9.4-rc.2`, 2026-12-18)

- **A station runs without containers.** On 2026-12-17 the test station moved from the container stack to the release bundle with `deploy/native/migrate_station.py`: thirteen of thirteen steps, a recording gap of about 15 s, the acceptance check nine of nine. Podman and Redis are gone from it; the Gateway is the distribution's Caddy (from 2.6.2) on port 80, no longer the container's port 8080.
- **The bundle is built by the pipeline.** The workflow `stage2-bundle.yml` builds `silvasonic-<version>+<commit>-linux-arm64.tar.zst`, proves it in a fresh Debian 13 container and publishes it as an artifact with its SHA-256; a tag builds one by itself. See [Native Station Deployment](https://github.com/kyellsen/silvasonic/blob/main/deploy/native/README.md).
- **The installer protects capture.** A release is synced to disk before `current` points at it; the automatic rollback triggers when a Recorder that recorded before the update does not record after it, or when a unit of the release fails; the acceptance check needs an explicit `ok` and the release's exact schema version.
- **The cut-over tool** fetches and verifies the models before it stops a Recorder, refuses without stopping anything when a Recorder appears in between, and checks the images its way back needs.
- **A reboot and a power cut** of the station were tried on 2026-12-17: both times every unit came back by itself (boot in about 20 s, the Recorder recording within seconds, started by udev). A power cut costs the segment that was being written.
- **Fleet:** a station whose enabled microphone is unplugged is `degraded` with a reason on the station and on the fleet server alike, no longer `error` on the server; the fleet agent gets its settings on every version of the compose tool; the server's access log is off by default.
- **Pipeline:** `just check` is the static gate and runs no test; a change runs the tiers its paths need (documentation and the web app narrow, everything else runs everything); `just push` is the local proof.
- **The fleet Console** has the Station app's header, theme and language switches and a phone head.

### Upgrading a native station to this candidate

- The station takes the bundle with `deploy/native/install.py install` (from inside the bundle), which keeps the Recorder's gap to its restart and rolls back by itself when recording does not resume. No migration of the database is part of it: the schema stays at version 6.
- A station still on containers moves with `migrate_station.py` as the guide describes; fill the model cache first.

### Known gaps

- **Sign-in is not enforced**, and `GET /info` reports no sign-in method. See [v0.10.0](milestone_0_10_0.md).
- **One station runs the native stage; no fresh station has been installed from the bundle alone.** The user, the Gateway login and the fleet token of a station come from the cut-over tool today. An architecture review of the installation package (2026-12-18) found it sound with changes; what it asks for before v1.0.0 — where a station's state lives for A/B updates, an update that does not restart an unchanged Recorder, a restore at boot after an interrupted update — is planned in the [Roadmap](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md). See [v0.13.0](milestone_0_13_0.md).
- **Environmental data is a model without a source.** Nothing fetches weather, the `weather` module is seeded nowhere, and the app has no page for it. See [v1.2.0](milestone_1_2_0.md).
- **A clock without a battery.** After a power cut a Raspberry Pi 5 without an RTC battery boots at its last saved time; segments recorded before the clock is synchronised are marked, and re-anchored once it is, but their start times in the database are not corrected yet.
- **Bat detection stays off by default.** See [v0.15.0](milestone_0_15_0.md).
- **The Fleet Console has no address of its own on a server that follows the deployment guide** until the tailnet serves it; alerts cannot be acknowledged.
- **Dated migration backups are not pruned yet.**
- **Not run for this release:** the hardware tests with a USB microphone on the workstation (`just test-hw-all`); the station run of the candidate stands in for them.
