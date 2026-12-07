# Milestone v0.13.0 — Supervisor

> **Target:** v0.13.0 — systemd supervises every service of a station as a native unit, without containers; recording starts and keeps running without the Controller and the database
>
> **Status:** ⏳ Planned (the recording path is drawn forward to before 2027-01-01)
>
> **References:** [ADR-0014](../../adr/0014-dual-deployment-strategy.md), [ADR-0013](../../adr/0013-tier2-container-management.md), [ADR-0029](../../adr/0029-system-worker-orchestration.md), [ADR-0007](../../adr/0007-rootless-os-compliance.md), [ADR-0020](../../adr/0020-resource-limits-qos.md), [ADR-0041](../../adr/0041-service-status-and-logs-without-redis.md), [ADR-0047](../../adr/0047-fleet-stage-1-status-reports.md), [ADR-0048](../../adr/0048-network-setup-wifi.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)
>
> **User Stories:** `n/a`

---

## Overview

**AS-IS:** Today the Controller starts Recorders and workers through the Podman socket, from a privileged container, and a user unit runs `podman-compose` at boot. If compose, migration, Redis, the Controller, the database or Podman is down, no new Recorder starts. Under rootless Podman, `oom_score_adj` is clamped to the user session's value ([ADR-0020 §2.3](../../adr/0020-resource-limits-qos.md)).

**TO-BE:** Decided on 2026-12-07: a station runs its services as native systemd units, without containers, replacing the Podman Quadlets planned earlier ([ADR-0014](../../adr/0014-dual-deployment-strategy.md)). The goal is robustness and decoupling of the recording path: real `OOMScoreAdjust=-999`, and recording starts after a power cut without the chain compose → migration → Redis → Controller → database → Podman. ADR-0042, to be written after a trial on the measuring station from its measurements, will record this architecture and supersede ADR-0013, ADR-0014 and ADR-0029 while amending the affected ADRs.

The migration runs in two stages:

- **Before 2027-01-01** (the start of the year of data): only the recording path and the disk layout move — the Recorder as a native host template unit started by udev, one configuration file per microphone written by the Controller, a switch in the Controller ("the host runs the Recorder"), segment name and workspace layout as one module of core, and workspace plus database on a data partition of their own. A trial with today's Python Recorder on the measuring station comes first. Cut-off is about 2026-12-28: what has not run cleanly by then does not start into the year, and the Recorder stays in its container.
- **After 2027-01-01**, during operation: every other station service moves to native systemd units in one virtual environment, the gate and CI start units, compose and the Podman half of the Controller and Redis are retired, and live logs leave Redis (ADR-0041, second stage). Until that switch-over day, development and the gate keep compose, and a station runs its Recorder under systemd and its other services in containers.

The Controller keeps hardware detection, profile matching, enrollment, seeding and writing per-microphone configuration; it loses the Podman client, container specifications and the log forwarder. The privilege gain only holds if the Controller does not start units itself, so udev starts Recorder units rather than the Controller.

A Recorder program in Rust beside FFmpeg is a later, decoupled change on which nothing waits (Phase 4). The fleet server is unaffected and stays a container run as a Podman Quadlet on its host ([ADR-0047](../../adr/0047-fleet-stage-1-status-reports.md)).

### Prerequisites

| Milestone   | Feature                                                   |
| ----------- | --------------------------------------------------------- |
| **v0.8.1**  | Hardware measurement (decides the resource budget)        |
| **v0.10.0** | Status without Redis (ADR-0041, first stage)              |

---

## Phase 1: Recording Path under systemd (Before 2027-01-01, TO-BE)

**Goal:** A Recorder runs as a native host systemd unit started by udev when its microphone appears, even with the Controller and database stopped, and station state lives on a data partition of its own before the year of data begins.

### Tasks

- [ ] Trial on the measuring station with today's Python Recorder as a native host template unit (`silvasonic-recorder@<hardware_id>.service`), started by a udev rule, with real `OOMScoreAdjust=-999`
- [ ] ADR-0042 (written after the trial, from its measurements): systemd as supervisor of native station units without containers. Covers unit ownership (udev for Recorders, never the Controller), per-microphone configuration contract, `WatchdogSec` / `sd_notify` instead of heartbeat eviction (for a Recorder only on new audio written, never on bare liveness: it rides out write stalls of up to 20 s), and journald as log source; supersedes ADR-0013, ADR-0014 and ADR-0029 and amends the affected ADRs
- [ ] Segment name and workspace layout as one module of core
- [ ] Host template unit per microphone (`silvasonic-recorder@<hardware_id>.service`) and udev rule starting it at boot and on hot-plug
- [ ] One configuration file per microphone written by the Controller; the Recorder unit reads it at start
- [ ] Switch in the Controller ("the host runs the Recorder") so the Controller stops launching Recorder containers while keeping container management for the other services until the switch-over day
- [ ] Workspace and station database on a data partition of their own, with room for two system slots before it (drawn forward from [v0.14.0](milestone_0_14_0.md))
- [ ] Verification against the host unit before switching over; the container path stays startable until the cut-off (about 2026-12-28)

---

## Phase 2: Remaining Services as Native Units (After 2027-01-01, TO-BE)

**Goal:** Every other service of a station runs as a native systemd unit in one virtual environment; compose, the Podman half of the Controller and Redis are retired; the gate and CI start units.

### Tasks

- [ ] Native systemd unit files for every remaining station service in one virtual environment, with the resource limits and OOM order of ADR-0020 (`OOMScoreAdjust=` and systemd resource controls, replacing compose and Podman limits)
- [ ] Boot order and restart policy in the units instead of compose dependencies
- [ ] `WatchdogSec` with `sd_notify` from the services replaces the Controller's heartbeat eviction; a Recorder notifies only after new audio was written
- [ ] Live logs leave Redis (ADR-0041, second stage) with journald as their source. Whether the API reads the journal itself or the log files of the runtime directory that ADR-0041 describes is decided in ADR-0042. The Controller's log forwarder is removed, and the `redis` service, its port and the `SILVASONIC_REDIS_*` variables leave the station
- [ ] The Controller loses the Podman client, container specifications and privileged access; the Podman half of the Controller and `compose.yml` are retired on the switch-over day
- [ ] Gate and CI start native systemd units (in a test environment with systemd); system tests for hot-plug, crash recovery and the watchdog run against units instead of the Podman API
- [ ] Development and the gate keep compose until the switch-over day

---

## Phase 3: Network Setup — Wi-Fi (ADR-0048, TO-BE)

> **TO-BE.** Added on 2026-12-06 with the acceptance of [ADR-0048](../../adr/0048-network-setup-wifi.md).

- [ ] The network helper runs as its own native host unit (ADR-0048), separate from the Recorder start, with the same socket interface
- [ ] Setup access point: after 10 minutes without Ethernet and without a known network the station opens `Silvasonic-<short id>`, WPA2 with a password unique to the unit; it closes when a known network is joined, steps aside every 15 minutes for a scan, and `admin` can switch it off
- [ ] The connection type of ADR-0038 is read through the helper; no unprivileged station service needs the system D-Bus

---

## Phase 4: Rust Recorder (Later, Decoupled Change, TO-BE)

**Goal:** Replace the Python Recorder program inside the host unit with a Rust program beside FFmpeg, scheduled after the host unit, data partition and the main MVP features. Nothing waits for it.

### Conditions & Tasks

- [ ] FFmpeg stays the audio engine; its arguments are taken over unchanged
- [ ] Proof from outside: one test series that starts either Recorder as a program and compares written files, status file and log
- [ ] The Python Recorder serves as the reference and is retired once the Rust Recorder replaces it
- [ ] Never two changes at once: the unit and file contract stay unchanged while swapping the program behind them
- [ ] Soak run on a device that is not collecting the year's data

---

## Carried over from v0.9.0 (TO-BE)

A task that [v0.9.0](milestone_0_9_0.md#moved-to-later-milestones) left open and that this milestone carries.

- [ ] The one-shot migration step as a unit, ordered before the database clients (ADR-0039 §5, question 3). Until the switch-over day, `compose.yml` orders it before every client (`service_completed_successfully`), and the prototype playbook runs it before it swaps the stacks

---

## Out of Scope (Deferred)

| Item                                  | Target Version |
| ------------------------------------- | -------------- |
| Installation and updates on a station | v0.14.0        |
