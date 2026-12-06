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

Today a station is updated by `git pull`, `just build` and `just start` on the device, and the images are built there. That is fine for development and not for a station in the field. This milestone takes over the deployment phase the former v1.0.0 plan held, and adds what a safe update needs: versioned images from CI, a backup before the update, the migrations of v0.9.0, and a rollback. The station pulls its update; nobody needs to reach it.

Kyell decided on 2026-12-05 that a station runs a read-only operating system image with A/B slots from its first installation on, not from the first fleet rollout on. No station is installed by an installer on a hand-made operating system, so none has to be reflashed later. The image is written to the NVMe over USB (`rpiboot`); no SD card is involved. An update then has two levels: the application (images, database, configuration) and the operating system slot.

Until this milestone builds the image, the measurement device runs a stock Raspberry Pi OS, flashed the same way ([Prototype Station](https://github.com/kyellsen/silvasonic/blob/main/deploy/prototype/README.md)). It is reflashed with the first image.

### Prerequisites

| Milestone   | Feature                                        |
| ----------- | ---------------------------------------------- |
| **v0.9.0**  | Versioned migrations                           |
| **v0.12.0** | Remote access (to watch and repair an update)  |
| **v0.13.0** | Services as systemd units                      |

---

## Phase 1: Decisions

### Tasks

- [ ] ADR-0044: rollout and updates. It states at least:
  - The station pulls updates; an operator does not push them
  - Where images come from and how a release is selected
  - What a rollback restores, and what happens to a database already migrated
  - The A/B mechanism. Candidates from the research notes: RAUC on the firmware's `tryboot`, the firmware's own `tryboot` slots without an update framework, Mender
  - The disk layout: two system slots and one data partition. All station state lives on the data partition, under one data root
  - How a freshly booted slot is confirmed as good, and what sends the station back to the previous slot
  - When a station may reboot into a new slot. A reboot interrupts recording, so the operating system changes only through a slot, never through a package manager on the running station
  - What makes a station this station on first boot (name, keys, Tailscale join), kept out of the image
  - How the image is built: one build that CI runs, containing the operating system, the units and the release's container images
- [x] The A/B operating system image belongs in v1.0.0, from the first installed station on (Kyell, 2026-12-05)
- [x] A station is installed over USB with `rpiboot`; an SD card is not part of the procedure (Kyell, 2026-12-05)

---

## Phase 2: Versioned Images

**Goal:** A station runs exactly the images CI built and tested for a release.

### Tasks

- [ ] CI builds every image for `arm64` and publishes it with the release version
- [ ] Release tags drive image publishing (Release Checklist)
- [ ] Recorder and worker images are referenced by version, not `latest`
- [ ] Every image installs from the lockfile (`uv sync --frozen`); the BirdNET image still installs with `uv pip install -e`, past the lockfile

---

## Phase 3: Installation

**Goal:** A fresh device becomes a running station by writing one image to its NVMe.

### Tasks

- [ ] Image build: operating system, Podman, linger, units and the release's container images in the system slot; the data partition is created on first boot
- [ ] One command writes the image over USB (`rpiboot`) and sets the bootloader's boot order; the prototype's `scripts/flash_station.py` is its starting point
- [ ] First boot: station identity, Gateway login, Tailscale join
- [ ] Per-station configuration (name, coordinates) separated from shared defaults (carried over from the former v1.0.0 Phase 2)
- [ ] `docs/deployment/` describes installation, replacing its placeholder

---

## Phase 4: Update & Rollback

**Goal:** An update either completes or leaves the station on its previous version, still recording. This holds for the application and for the operating system slot.

### Tasks

- [ ] Backup before every update (`VACUUM INTO`, ADR-0037)
- [ ] Update: fetch images → migrate the database → restart services → health check
- [ ] Rollback on a failed health check: previous images, database from the backup
- [ ] The Recorder is restarted last and only once its new image is present (Data Capture Integrity)
- [ ] Operating system update: write the inactive slot, reboot into it inside the window ADR-0044 allows, confirm it or fall back
- [ ] Test of the full lifecycle on the reference hardware: install → configure → update → rollback, for the application and for a slot, including a power cut during the slot write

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
