# Milestone v0.14.0 — Rollout & Updates

> **Target:** v0.14.0 — A station is installed from one image and updates itself in place, with a way back
>
> **Status:** 🔨 In Progress — the first station's A/B slots before 2027-01-01 ([ADR-0044 §5](../../adr/0044-rollout-and-updates.md), proposed 2026-12-22; reached on 2026-12-24, the first update through a slot bundle is v0.9.7); since 2026-12-29 the hardware check, the channels, the offline root CA and the pull client come before a second station is rolled out (owner; Phase 1c); the update screens stay deferred until after the MVP
>
> **References:** [ADR-0044](../../adr/0044-rollout-and-updates.md), [ADR-0033](../../adr/0033-unified-naming-and-global-identifiers.md), [ADR-0037](../../adr/0037-sqlite-station-database.md), [ADR-0038](../../adr/0038-connection-classes-and-upload-path.md), [ADR-0039](../../adr/0039-schema-migrations.md), [ADR-0048](../../adr/0048-network-setup-wifi.md), [ADR-0049](../../adr/0049-reference-hardware-media-and-platforms.md), [Deployment](../../deployment/README.md), [Release Checklist](../release_checklist.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)
>
> **User Stories:** `n/a`

---

## Overview

**AS-IS:** Today a station is updated by `git pull`, `just build` and `just start` on the device, and the images are built there. That is fine for development and not for a station in the field.

**TO-BE:** This milestone executes **right after v0.13.0 and ahead of v0.12.0** (keeping its number so links stay stable) and implements [ADR-0044](../../adr/0044-rollout-and-updates.md): CI-built read-only A/B operating system images for Raspberry Pi 5, signed RAUC bundles published on `updates.silvasonic.de`, automatic outbound HTTPS pull updates (`auto` default, user opt-out), hardware-watchdog fallback and automatic pre-migration database restore.

Kyell decided on 2026-12-05 (formalised in [ADR-0044](../../adr/0044-rollout-and-updates.md), accepted 2026-12-09) that a Raspberry Pi 5 station runs a read-only A/B OS image from its first installation on. On the reference hardware ([ADR-0049](../../adr/0049-reference-hardware-media-and-platforms.md)) the image is written onto the endurance SD card; on the larger NVMe configuration it is written over USB (`rpiboot`). General Linux installations (Debian, Ubuntu, Mint, Fedora on `x86_64`/`arm64`, ADR-0049 §2.4) install the lockfile venv and native systemd units without A/B slots. One-level full `.raucb` bundles are the accepted baseline unless the v0.13.0 Phase 1 `udev`-Recorder reboot measurement reveals an unexpectedly large recording gap. The four-partition layout (`boot` + `slot-a` + `slot-b` + `data`) is drawn forward to before 2027-01-01 ([v0.13.0](milestone_0_13_0.md)).

**Changed on 2026-12-22 (owner; [ADR-0044 §5](../../adr/0044-rollout-and-updates.md), proposed):** the first station runs completely on A/B system slots before 2027-01-01. The amendment corrects the layout for the firmware of the Raspberry Pi 5, which switches slots at partition level and tries a slot once without counting: six partitions (`bootsel`, `data`, `boot-a`, `boot-b`, `root-a`, `root-b`). For this first step a switcher of the repository's own stands in RAUC's place, the image is built in the repository from pinned packages and the installer, and an update is started by the operator with a signed local file. Phase 1b below is that step. In Phases 2 to 4 every task that names the update server, a channel, the offline root CA, the automatic mode or a screen stays deferred (ADR-0044 §5.1); a task the first step changes carries a note.

Until this milestone builds the image, the measurement device runs a stock Raspberry Pi OS, flashed the same way ([Prototype Station](https://github.com/kyellsen/silvasonic/blob/main/deploy/prototype/README.md)), and later receives the first A/B image onto its system slots without touching `data`. *2026-12-22:* how the running station is converted, with its way back, is [ADR-0044 §5.6](../../adr/0044-rollout-and-updates.md): on its own SSD, without a card and with nobody at the device (owner, 2026-12-22).

### Prerequisites

| Milestone   | Feature                                                  |
| ----------- | -------------------------------------------------------- |
| **v0.9.0**  | Versioned migrations (ADR-0039)                          |
| **v0.13.0** | All station services as native systemd units (no containers) |

---

## Phase 1: Decisions (TO-BE)

### Tasks

- [x] [ADR-0044](../../adr/0044-rollout-and-updates.md): rollout, read-only A/B OS images and pull updates (accepted by Kyell on 2026-12-09: RAUC + Pi 5 `tryboot`, one-level signed `.raucb` baseline, `updates.silvasonic.de`, offline Root CA + rotatable signing cert, decoupled `silvasonic-updater`, strictly local health check, automatic pre-migration DB rollback on slot-A fallback, `beta` → `stable` bit-identical promotion with `rollout_percent`, `auto` default with `notify`/`manual` opt-out, offline/USB `.raucb` path and local update audit log)
- [x] The A/B operating system image belongs in v1.0.0, from the first installed station on (Kyell, 2026-12-05)
- [x] Reference station flashes its endurance SD card; the NVMe configuration flashes over USB with `rpiboot` ([ADR-0049](../../adr/0049-reference-hardware-media-and-platforms.md), reconciling the 2026-12-05 NVMe-only note)
- [x] The one-level bundle confirmed against the measured reboot gap of about 17 s (owner, 2026-12-18; [ADR-0056 §5](../../adr/0056-station-state-layout-for-ab-updates.md), decision 1)
- [x] The first station runs completely on A/B system slots before 2027-01-01 (owner, 2026-12-22)
- [ ] [ADR-0044 §5](../../adr/0044-rollout-and-updates.md), the amendment for that step, decided by the owner with the five questions of its §5.9

---

## Phase 1b: The First Station on A/B Slots (TO-BE, before 2027-01-01)

**Goal:** The first station records from a read-only slot, takes an update from a signed local file, and returns to its older slot with its database restored when a trial is not confirmed.

The packages, their files, proofs, tiers and order are [ADR-0044 §5.8](../../adr/0044-rollout-and-updates.md); dates are targets, not commitments.

### Tasks

- [x] ADR-0056 P3 (user 450, directories, mount dependencies), merged 2026-12-23
- [ ] ADR-0056 P6b (the workers' memory class at boot)
- [ ] AB1: the image build — a root from pinned Debian and Raspberry Pi packages plus the installer into that root, read-only, with its boot tree (ADR-0044 §5.3)
- [ ] AB2: the slot bundle (contract `slot-bundle`, signed) and the switcher `silvasonic-slot` with its guard, confirmation and deadline (ADR-0044 §5.4, §5.5)
- [ ] AB3: the station VM with a stand-in boot loader, and the slot rehearsal in it (ADR-0044 §5.7; ADR-0056 §6.3)
- [ ] AB4a: shrink and table — the reading and the copies, the system in memory, the station user's number, the thinning and the shrink, the command line, the GPT, each with its way back (ADR-0044 §5.6, steps 0 to 5)
- [ ] AB4b: today's system as the first slot, the image as the second, the first trial, retiring today's system (ADR-0044 §5.6, steps 6 to 12)
- [ ] AB5: the acceptance check on an image station
- [ ] The conversion of the first station, step by step, each step after its case in the VM was green and seen to fail once (ADR-0044 §5.6, §5.7)
- [ ] The real `tryboot` rehearsed on the station's SSD, in trials that end in today's system (ADR-0044 §5.6, step 8)
- [ ] The trial that counts, not started after 2026-12-30, and the first update from a local file

- [ ] AB6, after the first step: a rollback by the operator across a schema change — the reverse of a trial's restore when that trial is not confirmed (ADR-0044 §5.4). Until it is merged the switcher refuses that rollback; when it is due is the owner's question (ADR-0044 §5.9, 4)

**Not in this step** (ADR-0044 §5.1): a rollback by the operator to a slot with a lower schema head (AB6), flashing a fresh medium, the update server and pulling, channels and the staged rollout, the offline root CA (a bundle is signed all the same), the modes `auto` and `notify`, the update screens, RAUC, the image build in CI on a tag.

---

## Phase 1c: Hardware Check and Remote Updates (TO-BE, before a second station)

> **Changed on 2026-12-29 (owner):** both come before the second station is rolled out, and the way has to hold for several hundred devices. This ends the deferral of [ADR-0044 §5.1](../../adr/0044-rollout-and-updates.md) for the tasks of Phases 2 and 4 that name the manifests, the channels, the staged rollout, the offline root CA and the pull client, and answers question 2 of [ADR-0057 §5](../../adr/0057-provisioning-new-stations.md).

**Goal:** A device is prepared by writing one card or SSD once, shows at its first start that its hardware works, and takes every later update by itself.

### Tasks

- [ ] The amendment to ADR-0044: the repository's own switcher and slot bundle stay in RAUC's place, and what the manifest, the staged rollout and the pull client guarantee
- [ ] hw1: a hardware check in the image, part of the first acceptance: what the device has, against what its batch expects of it (a fan, an SSD or power over Ethernet is missed only where it is expected). It never delays or prevents a recording
- [ ] up1: a contract for the signed channel manifest (platform, channel, version, size and SHA-256 of the bundle, a serial that only rises, an end date, the share of the staged rollout with test vectors), the publishing tool, and the tool that makes the offline root CA and its signing certificates
- [ ] The change of trust: a bundle signed with today's certificate brings the root CA onto a station, and a bundle signed by an intermediate certificate is accepted afterwards
- [ ] up2: the pull client on the station, with its own timer, independent of the Station API and the Controller; no version older than the installed one, no restart outside the permitted window, and no load that the Recorder could feel
- [ ] hw2, up3: the hardware and update state in the Station API, the fleet report and the Console
- [ ] The real root CA is made and kept offline (owner)
- [ ] `updates.silvasonic.de` exists (the owner decides where it is hosted)
- [ ] The second station is written, passes its hardware check and takes one update without a hand on it

---

## Phase 2: Versioned Images & Update Endpoint (TO-BE)

> *2026-12-22:* deferred with the update server (ADR-0044 §5.1), except that every bundle is signed from the first update on; the first key is the owner's question (ADR-0044 §5.9, 2). *2026-12-29:* the manifests, the root CA and the staged rollout are built in Phase 1c, with the slot bundle in place of a `.raucb`; the build in CI on a tag still waits.

**Goal:** A station runs the exact bit-identical signed artifact CI built and soaked on `beta`.

### Tasks

- [ ] Reproducible lockfile install verified across every station package (`uv sync --frozen`; BirdNET no longer installs past `uv.lock`)
- [ ] Offline Root CA (15–20 year lifetime) + rotatable intermediate signing certificate workflow for RAUC `.raucb` bundles
- [ ] CI workflow on `ubuntu-24.04-arm`: `rpi-image-gen` builds the Pi 5 A/B OS image and signed `.raucb` bundle on `vX.Y.Z-rc.N` and publishes it to `beta` (alongside the multi-arch fleet server container image on `ghcr.io`, ADR-0047)
- [ ] Final tag `vX.Y.Z` on the same commit promotes the exact signed `beta` bundle to `stable` (no rebuild) with configurable `rollout_percent` (`10` → `100`, haltable at `0`)
- [ ] Stateless HTTPS update endpoint `updates.silvasonic.de` (Hetzner Object Storage / Caddy) serving `v1/<platform>/<channel>.json` manifests (`rpi5-arm64`) and `.raucb` bundles; configurable mirror URL in station settings

---

## Phase 3: Installation (TO-BE)

**Goal:** A fresh Raspberry Pi 5 becomes a running station by writing one image to its SD card or NVMe.

### Tasks

- [ ] Image build (`rpi-image-gen`): read-only OS slot, native systemd units, lockfile venv and static Station app (no Podman or station containers); `boot` + `slot-a` (10–12 GB) + `slot-b` (10–12 GB) + `data` partition (created/expanded on first boot, or preserving an existing `data` partition from the 2027-01-01 rollout) — *2026-12-22:* the table is the six partitions of ADR-0044 §5.2, with roots of 12 GiB; the first images are built by AB1 of Phase 1b, and `rpi-image-gen` is decided again with the build in CI (ADR-0044 §5.3)
- [ ] One command writes the image to SD card or over USB (`rpiboot`) for NVMe and sets bootloader boot order; `scripts/flash_station.py` is its starting point — *2026-12-22:* writing a fresh medium with the six partitions waits for the first station that is flashed fresh (ADR-0044 §5.1); the first station is converted where it stands
- [ ] First boot on `data`: station UUID, per-unit `setup_code` (ADR-0034), per-unit setup AP password (ADR-0048)
- [ ] Per-station configuration (name, coordinates) separated from shared defaults (carried over from former v1.0.0 Phase 2)
- [ ] `docs/deployment/` describes Pi 5 appliance flashing and general Linux installation, replacing its placeholder

---

## Phase 4: Update, Rollback & User Controls (TO-BE)

**Goal:** An update either confirms locally healthy on the new slot or returns automatically to the previous slot with its pre-migration database intact and recording continuing.

### Tasks

- [ ] Decoupled pull updater (`silvasonic-updater.timer` + `rauc`), independent of Station API and Controller; verifies bundle signature and enforces software anti-rollback (`version >= installed` in `auto` mode)
- [ ] Pre-switch safety: `VACUUM INTO` pre-migration backup on `data` (ADR-0037) + atomic `pending_upgrade.json` marker; refuse switch on critical disk pressure, failed backup or metered uplink (ADR-0038) — *2026-12-22:* the backup and its record are the migration step's journal, built (ADR-0056 P1); no `pending_upgrade.json` is built; the refusals before a switch are step 1 of ADR-0044 §5.4
- [ ] Strictly local slot confirmation (`rauc status mark-good`): OS boot + DB migration + Recorder writes real audio samples + local Station API healthy (never depends on internet connectivity) — *2026-12-22:* in the first step the confirmation is one write to `autoboot.txt` by the switcher, after the two limits of ADR-0044 §5.5 (AB2, AB5)
- [ ] Automatic slot-A fallback restore: early one-shot boot unit on slot A detects an unfinished `pending_upgrade.json` after a watchdog reset and restores the pre-migration SQLite backup before any database client starts (closes the ADR-0039 exit-code-4 gap) — *2026-12-22:* the unit is `silvasonic-database-recover.service`, built for the tarball path (ADR-0056 P1); it decides from the database version and the journal, and its proof on two slots is the slot rehearsal (AB3)
- [ ] Offline / USB / GUI update feeds the exact same signed `.raucb` bundle into RAUC — *2026-12-22:* the first step has this path only, with a signed slot bundle and the switcher's command line (ADR-0044 §5.4)
- [ ] User controls & visibility: `auto` (default) / `notify` / `manual` setting, configurable reboot window, local update audit log on `data` (shown in UI and fleet report), one-click "Boot previous version" rollback in UI
- [ ] Hardware acceptance test on reference Pi 5: install → configure → update → forced failure + automatic watchdog fallback to slot A with DB restore → power cut mid-slot-write → offline `.raucb` update — *2026-12-22:* for the first station this is steps 8 to 10 of the conversion, on its own SSD; the power cut is shown in the VM only (ADR-0044 §5.6, §5.7)

---

## Network Setup: Wi-Fi (ADR-0048)

> **TO-BE.** Added on 2026-12-06 with the acceptance of [ADR-0048](../../adr/0048-network-setup-wifi.md).

- [ ] A/B image: NetworkManager's profiles and the Wi-Fi country live on the persistent `data` partition (ADR-0044) — *2026-12-22:* under `host/` on `data`, the profiles bound at NetworkManager's path and the country set at boot (ADR-0044 §5.3)
- [ ] The installer asks for the Wi-Fi country and, optionally, the first network
- [ ] Each unit gets the password of its setup access point, printed on the unit

---

## Carried over from v0.9.0

Tasks that [v0.9.0](milestone_0_9_0.md#moved-to-later-milestones) left open and that this milestone carried.

- [x] Reference hardware for v1.0.0 decided: Raspberry Pi 5 with 4 GB RAM and 256 GB endurance SD card by default, 8 GB + NVMe for testing and high write load ([ADR-0049](../../adr/0049-reference-hardware-media-and-platforms.md), accepted 2026-12-06; long soak on 4 GB and BirdNET+ V3.0 measurements stay tracked in v0.15.0 / v1.0.0)
- [x] ADR-0040 §2.6: the SD card and the smallest RAM a station runs on; superseded ADR-0015 ([ADR-0049](../../adr/0049-reference-hardware-media-and-platforms.md), accepted 2026-12-06)

---

## Out of Scope (Deferred)

| Item                                                  | Target Version |
| ----------------------------------------------------- | -------------- |
| Fleet-controlled rollout channels & remote config     | post-v1.0.0 (Fleet Stage 2, [ADR-0050](../../adr/0050-fleet-platform-identity-and-tenancy.md)) |
| RAUC adaptive / casync delta updates                  | post-v1.0.0    |
| Updates over metered uplinks                          | v1.5.0         |
