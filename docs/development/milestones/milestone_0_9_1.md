# Milestone v0.9.1 — Station Fixes

> **Target:** v0.9.1 — Patch release: what the first station runs of v0.9.0 showed, fixed or bounded
>
> **Status:** ✅ Released as v0.9.1 (release commit of 2026-12-06, candidate `v0.9.1-rc.1`; the final tag follows the candidate's station run, [Release Checklist](../release_checklist.md) §4). See the [release notes](#release-notes)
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
- [ ] The whole path on a station, from the Controller in its container to a Recorder with a real microphone: shown by this release's station run ([deploy/prototype](https://github.com/kyellsen/silvasonic/blob/main/deploy/prototype/README.md))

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

### Gates of the Release Checklist

The gates of a patch release ([Release Checklist](../release_checklist.md) §0).

| Gate | Result |
| --- | --- |
| `just ci` | Passed in the local gate on the tree of this commit, together with the web gate and the Playwright suite in its container. The final tag names the CI run of the release commit |
| Regression tests | Each fix of Phase 1 has its tests; the limits are held by `tests/unit/test_compose_limits.py`, the memory override by the Controller's unit tests |
| Station run | The final tag records the run of the candidate it is set on |
