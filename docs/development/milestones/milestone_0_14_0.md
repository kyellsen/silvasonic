# Milestone v0.14.0 — Rollout & Updates

> **Target:** v0.14.0 — A station is installed from one image and updates itself in place, with a way back
>
> **Status:** ⏳ Planned
>
> **References:** [ADR-0014](../../adr/0014-dual-deployment-strategy.md), [ADR-0033](../../adr/0033-unified-naming-and-global-identifiers.md), [ADR-0037](../../adr/0037-sqlite-station-database.md), [Deployment](../../deployment/README.md), [Release Checklist](../release_checklist.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)
>
> **User Stories:** `n/a`

---

## Overview

**AS-IS:** Today a station is updated by `git pull`, `just build` and `just start` on the device, and the images are built there. That is fine for development and not for a station in the field.

**TO-BE:** This milestone takes over the deployment phase the former v1.0.0 plan held, and adds what a safe update needs: versioned images from CI, a backup before the update, the migrations of v0.9.0, and a rollback. The station pulls its update; nobody needs to reach it.

Kyell decided on 2026-12-05 that a station runs a read-only operating system image with A/B slots from its first installation on, not from the first fleet rollout on. No station is installed by an installer on a hand-made operating system, so none has to be reflashed later. The image is written to the NVMe over USB (`rpiboot`); no SD card is involved. That holds for the NVMe of the larger configuration: the reference station boots from its card ([ADR-0049](../../adr/0049-reference-hardware-media-and-platforms.md)), so its image goes onto the card. Whether an update has one level (the operating system image alone) or two (application and operating system slot) is open until the recording gap of a reboot with udev start is measured ([v0.13.0](milestone_0_13_0.md)). The data partition (workspace and database on a partition of their own, with room for two system slots before it) is drawn forward to before 2027-01-01 ([v0.13.0](milestone_0_13_0.md)).

Until this milestone builds the image, the measurement device runs a stock Raspberry Pi OS, flashed the same way ([Prototype Station](https://github.com/kyellsen/silvasonic/blob/main/deploy/prototype/README.md)). It is reflashed with the first image.

### Prerequisites

| Milestone   | Feature                                        |
| ----------- | ---------------------------------------------- |
| **v0.9.0**  | Versioned migrations                           |
| **v0.12.0** | Remote access (to watch and repair an update)  |
| **v0.13.0** | Services as systemd units                      |

---

## Phase 1: Decisions (TO-BE)

### Tasks

- [ ] ADR-0044: rollout and updates. It states at least:
  - The station pulls updates; an operator does not push them
  - Whether an update has one level (the operating system image alone) or two, decided from the measured recording gap of a reboot when udev starts the Recorder ([v0.13.0](milestone_0_13_0.md))
  - Where images come from and how a release is selected
  - What a rollback restores, and what happens to a database already migrated
  - The A/B mechanism. Candidates from the research notes: RAUC on the firmware's `tryboot`, the firmware's own `tryboot` slots without an update framework, Mender
  - The disk layout: two system slots and one data partition. All station state lives on the data partition, under one data root (drawn forward to before 2027-01-01; see [v0.13.0](milestone_0_13_0.md))
  - How a freshly booted slot is confirmed as good, and what sends the station back to the previous slot
  - When a station may reboot into a new slot. A reboot interrupts recording, so the operating system changes only through a slot, never through a package manager on the running station
  - What makes a station this station on first boot (name, keys, Tailscale join), kept out of the image
  - How the image is built: one build that CI runs, containing the operating system, the native systemd units and the release's services (no station containers; see [v0.13.0](milestone_0_13_0.md))
- [x] The A/B operating system image belongs in v1.0.0, from the first installed station on (Kyell, 2026-12-05)
- [x] A station is installed over USB with `rpiboot`; an SD card is not part of the procedure (Kyell, 2026-12-05)

---

## Phase 2: Versioned Images (TO-BE)

**Goal:** A station runs exactly the release image CI built and tested for a release.

### Tasks

- [ ] CI builds the versioned `arm64` station image (and the fleet server container image, ADR-0047) and publishes them with the release version
- [ ] Release tags drive image publishing (Release Checklist)
- [ ] Station services and packages are pinned to the release version, not `latest`
- [ ] The station virtual environment installs from the lockfile (`uv sync --frozen`); BirdNET still installs with `uv pip install -e`, past the lockfile

---

## Phase 3: Installation (TO-BE)

**Goal:** A fresh device becomes a running station by writing one image to its NVMe.

### Tasks

- [ ] Image build: operating system, native systemd units and the release's services in the system slot (no Podman or station containers); the data partition is created on first boot (drawn forward to before 2027-01-01 for the first stations; see [v0.13.0](milestone_0_13_0.md))
- [ ] One command writes the image over USB (`rpiboot`) and sets the bootloader's boot order; the prototype's `scripts/flash_station.py` is its starting point
- [ ] First boot: station identity, Gateway login, Tailscale join
- [ ] Per-station configuration (name, coordinates) separated from shared defaults (carried over from the former v1.0.0 Phase 2)
- [ ] `docs/deployment/` describes installation, replacing its placeholder

---

## Phase 4: Update & Rollback (TO-BE)

**Goal:** An update either completes or leaves the station on its previous version, still recording. This holds for the operating system slot and, if ADR-0044 chooses two update levels, for the application level.

### Tasks

- [ ] Backup before every update (`VACUUM INTO`, ADR-0037)
- [ ] Update (if two levels are chosen): fetch the release → migrate the database → restart services → health check
- [ ] Rollback on a failed health check: previous version, database from the backup
- [ ] The Recorder is restarted last and only once its new release is present (Data Capture Integrity)
- [ ] Operating system update: write the inactive slot, reboot into it inside the window ADR-0044 allows, confirm it or fall back
- [ ] Test of the full lifecycle on the reference hardware: install → configure → update → rollback, for a slot (and for the application level if ADR-0044 chooses two levels), including a power cut during the slot write

---

## Network Setup: Wi-Fi (ADR-0048)

> **TO-BE.** Added on 2026-12-06 with the acceptance of [ADR-0048](../../adr/0048-network-setup-wifi.md).

- [ ] A/B image: NetworkManager's profiles and the Wi-Fi country live on the persistent partition (ADR-0044)
- [ ] The installer asks for the Wi-Fi country and, optionally, the first network
- [ ] Each unit gets the password of its setup access point, printed on the unit

---

## Carried over from v0.9.0

Tasks that [v0.9.0](milestone_0_9_0.md#moved-to-later-milestones) left open and that this milestone carries.

- [ ] Reference hardware for v1.0.0 decided (Raspberry Pi 4 or 5, RAM), based on a measurement. Measured since 2026-12-05 on a Raspberry Pi 5, 8 GB, 1 TB NVMe ([hardware](../../hardware.md#measurement-device)): from the NVMe, from an endurance SD card, and five minutes at `mem=2G`. Not measured: 4 GB, a run of hours, BirdNET+ V3.0
- [ ] ADR-0040 §2.6: the SD card and the smallest RAM a station runs on; with it ADR-0040 supersedes ADR-0015

---

## Out of Scope (Deferred)

| Item                                     | Target Version |
| ---------------------------------------- | -------------- |
| Fleet-wide rollout of many stations      | post-v1.0.0    |
| Updates over metered uplinks             | v1.5.0         |
