# Milestone v0.9.1 — Station Fixes

> **Target:** v0.9.1 — Patch release: what the first station runs of v0.9.0 showed, fixed or bounded
>
> **Status:** ✅ Released as v0.9.1 (release commit of 2026-12-06, candidate `v0.9.1-rc.1`, which passed its [station run](#station-run) and carries the final tag). See the [release notes](#release-notes)
>
> **References:** [ADR-0020](../../adr/0020-resource-limits-qos.md), [ADR-0041](../../adr/0041-service-status-and-logs-without-redis.md), [ADR-0040](../../adr/0040-storage-classes.md), [Milestone v0.9.0](milestone_0_9_0.md), [Release Checklist](../release_checklist.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)
>
> **User Stories:** `n/a` (stabilization)

---

## Overview

v0.9.0 ran on the measurement device for a day: a Raspberry Pi 5 on an SD card with one ultrasonic microphone at 384 kHz ([station run of v0.9.0](milestone_0_9_0.md#station-run)). This release holds what `dev` gained since, a day's work on the Recorder, the Controller, the limits of every service and the tests around them. It changes no schema and adds nothing a person operates.

---

## Phase 1: Fixes

**Goal:** A station rolled out from this release behaves as v0.9.0 does, with the faults below fixed or bounded.

### Tasks

- [x] Recorder: `segment.sync_late` tells a sluggish card from a clean stop; a file not synced within its own move counts as slow, and only a stop's final pass and the rescue defer
- [x] Recorder: FFmpeg 7.1's `Guessed Channel Layout` line is logged as `ffmpeg.known_warning` and no longer counts, so a Recorder does not start with `warnings=1`; a line of FFmpeg's stderr is kept with at most 400 characters
- [x] Recorder: the capture device's buffer is read until the device is open
- [x] Controller: a hold is keyed on its reason and its microphone, so a profile changed again while the microphone waits raises no false release; a workspace name that runs out of numbers is logged once
- [x] Controller: a container that has started is no longer removed when a second start request finds it running
- [x] Every Compose service has a memory and a CPU limit, each stated in one place, and a test holds their sum against the budget of a Pi 5 with 4 GB (ADR-0020 §2.1)
- [x] `SILVASONIC_RECORDER_MEMORY_LIMIT` is checked: an invalid value is logged and falls back to the default instead of failing a Recorder's start
- [x] The Gateway no longer publishes an HTTPS port that Caddy does not serve; HTTPS arrives with [v0.12.0](milestone_0_12_0.md)

---

## Phase 2: Status files

**Goal:** The first step of ADR-0041's first stage: a service's status can be read without Redis.

### Tasks

- [x] Every heartbeat also goes to a status file per service instance in a runtime directory, beside the Redis key, with a typed schema in `silvasonic.core`
- [x] `compose.yml` and the Controller's container specifications mount the directory; the Station API reads the status of the station, the modules and each microphone from the files
- [x] No status file and no runtime directory can stop, delay or recreate a running Recorder: a mount that cannot be made is left out and the container labelled
- [x] The whole path on a station, from the Controller in its container to a Recorder with a real microphone: in the [station run](#station-run) the Controller, the Processor, BirdNET, the Station API and the Recorder each wrote their file into the runtime directory of the station's user, the Recorder's container had the mount, and the API reported the microphone as recording from it

---

## Phase 3: Tests and gate

**Goal:** The faults of this release's own development do not come back unseen.

### Tasks

- [x] The Recorder's integration tests run in the Recorder's image, with the FFmpeg a station records with, as a stage of `just ci`
- [x] A test helper holds the writes of one rootless container (`io.max`), and the write-stall tests use it in the gate and in CI
- [x] An integration test that leaves a database connection open fails, naming the line that opened it
- [x] The Controller's integration tests make their mount directories under the test's temporary directory only; a guard fails a test that asks for one elsewhere
- [x] Unit and integration tests do not take the runtime directory from the environment; a system test owns the `modules` rows it adds

---

## Release Notes

> **AS-IS:** the state of the release commit of v0.9.1, 2026-12-06, the commit of the candidate `v0.9.1-rc.1`.

### Upgrading from v0.9.0

- No migration: the schema stays at version 2.
- **The Recorder's default memory limit is 256 MiB**, derived and measured in the gate; its proof on a station is still open (ADR-0020 §2.1). A station keeps 512 MiB with `SILVASONIC_RECORDER_MEMORY_LIMIT=512m` in its `.env`. Where the limit changes, each running Recorder is recreated once.
- The limits of the Tier 1 services take effect when the stack is stopped and started, as the prototype playbook does for a new ref.
- Port 8443 is no longer published. Nothing answered there.
- Upgrading from `v0.9.0-rc.1` or earlier: the Janitor deletes once after the change of the disk measure ([Processor](https://github.com/kyellsen/silvasonic/blob/main/services/processor/README.md#janitor-retention-enforcement)).

### Known gaps

- **The CPU limit of a Recorder or an analysis worker is not in force** on a station with Podman 5.4: the Controller passes a quota without a period, which is dropped ([station run of v0.9.0](milestone_0_9_0.md#station-run)). The fix, with the Recorder's CPU share, is in work on `dev`.
- **A Recorder that starts before the clock is set** cuts its first minute wrongly. Seen on the measurement device on 2026-12-06 after a power cut, on a Pi without a clock battery: when the time was set, the Recorder wrote 45 segments of 10 ms and one of 66 s, until its watchdog restarted the pipeline after about a minute. The audio of that minute is largely there, cut at the wrong places. Open.
- Swap limits differ between containers; no container used swap on the measurement device. Open, with the CPU fix.
- An unreadable recording, as a power cut leaves it, is reported again at every start of the Processor.
- The gaps of [v0.9.0](milestone_0_9_0.md#known-gaps) stand, but for the CPU limit named above.

### Station run

`v0.9.1-rc.1` ran on the measurement device from 2026-12-06 21:08:31 to 2026-12-07 09:13 UTC, 12.1 h: a Raspberry Pi 5 on an SD card of 125 GB with one ultrasonic microphone at 384 kHz, outdoors for the night, rolled out by the candidate's tag with a stop gap of 24.5 s. It met the four criteria of the [Release Checklist](../release_checklist.md) §4; the message of the tag `v0.9.1` carries the same figures.

- **Migration:** schema version 2 as expected, nothing pending.
- **Services:** nine containers on the candidate's images, none restarted. Four health checks failed within one second while the card stalled at 08:30 UTC, and passed at the next check.
- **Recorder:** one run, 4,351 segments with no gap in their indices, 43,517 s of audio over 43,510 s, no overrun, no FFmpeg error and no watchdog restart. Writes to the card waited up to 4.4 s, and the input queue carried them.
- **Analysis:** the backlog was 0, and no service logged a locked database.
- **Limits:** every Tier 1 limit was in force and no container had an OOM event.

What the run showed beside the criteria:

- **The Recorder ran at its memory limit on page cache alone.** The device kept 512 MiB; the Recorder's own memory was 64 MiB and the rest was the cache of the files it writes, reclaimed several thousand times an hour without a loss. The proof of the 256 MiB default has to hold under the same reclaim.
- **The Janitor held the card at its threshold:** 144 passes, 7,200 recordings and 37.8 GB deleted, each analysed before, no error.
- **The Controller logs about one line a second** while nothing changes, and the journal grew by about 125 MB in the run. Open.
- **No species picture was stored.** Wikipedia names its pictures by other addresses than the enrichment read, so every picture was refused. Fixed in v0.9.2.
- **Common names are English only** with BirdNET V2.4, whose label file the worker reads in English; the app shows them in a German interface too. Fixed in v0.9.2.
- **The station's Wi-Fi link dropped at 06:07 UTC and did not come back;** the wired link carried on. The cause is the network profile of the measurement device, not the release.
- **The location filter took effect during the run.** With the station's location entered at 22:59 UTC, BirdNET reported 258 detections of 24 species until the end of the run. What it reported before that is unfiltered and holds species that do not occur at the site.

### Gates of the Release Checklist

The gates of a patch release ([Release Checklist](../release_checklist.md) §0).

| Gate | Result |
| --- | --- |
| `just ci` | Passed in the local gate on the tree of this commit (gate run 44 of 2026-12-06), together with the web gate and the Playwright suite in its container. On GitHub the release commit passed run 47698041751 of "Silvasonic CI" and the arm64 image build 47698041748 |
| Regression tests | Each fix of Phase 1 has its tests; the limits are held by `tests/unit/test_compose_limits.py`, the memory override by the Controller's unit tests |
| Station run | `v0.9.1-rc.1` passed it ([Station run](#station-run)) |
