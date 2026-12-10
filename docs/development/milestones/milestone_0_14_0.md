# Milestone v0.14.0 — Rollout & Updates

> **Target:** v0.14.0 — A station is installed from one image and updates itself in place, with a way back
>
> **Status:** ⏳ Planned
>
> **References:** [ADR-0044](../../adr/0044-rollout-and-updates.md), [ADR-0033](../../adr/0033-unified-naming-and-global-identifiers.md), [ADR-0037](../../adr/0037-sqlite-station-database.md), [ADR-0038](../../adr/0038-connection-classes-and-upload-path.md), [ADR-0039](../../adr/0039-schema-migrations.md), [ADR-0048](../../adr/0048-network-setup-wifi.md), [ADR-0049](../../adr/0049-reference-hardware-media-and-platforms.md), [Deployment](../../deployment/README.md), [Release Checklist](../release_checklist.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)
>
> **User Stories:** `n/a`

---

## Overview

**AS-IS:** Today a station is updated by `git pull`, `just build` and `just start` on the device, and the images are built there. That is fine for development and not for a station in the field.

**TO-BE:** This milestone executes **right after v0.13.0 and ahead of v0.12.0** (keeping its number so links stay stable) and implements [ADR-0044](../../adr/0044-rollout-and-updates.md): CI-built read-only A/B operating system images for Raspberry Pi 5, signed RAUC bundles published on `updates.silvasonic.de`, automatic outbound HTTPS pull updates (`auto` default, user opt-out), hardware-watchdog fallback and automatic pre-migration database restore.

Kyell decided on 2026-12-05 (formalised in [ADR-0044](../../adr/0044-rollout-and-updates.md), accepted 2026-12-09) that a Raspberry Pi 5 station runs a read-only A/B OS image from its first installation on. On the reference hardware ([ADR-0049](../../adr/0049-reference-hardware-media-and-platforms.md)) the image is written onto the endurance SD card; on the larger NVMe configuration it is written over USB (`rpiboot`). General Linux installations (Debian, Ubuntu, Mint, Fedora on `x86_64`/`arm64`, ADR-0049 §2.4) install the lockfile venv and native systemd units without A/B slots. One-level full `.raucb` bundles are the accepted baseline unless the v0.13.0 Phase 1 `udev`-Recorder reboot measurement reveals an unexpectedly large recording gap. The four-partition layout (`boot` + `slot-a` + `slot-b` + `data`) is drawn forward to before 2027-01-01 ([v0.13.0](milestone_0_13_0.md)).

Until this milestone builds the image, the measurement device runs a stock Raspberry Pi OS, flashed the same way ([Prototype Station](https://github.com/kyellsen/silvasonic/blob/main/deploy/prototype/README.md)), and later receives the first A/B image onto its system slots without touching `data`.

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
- [ ] Confirm the one-level RAUC baseline against the measured reboot recording gap from [v0.13.0](milestone_0_13_0.md) Phase 1

---

## Phase 2: Versioned Images & Update Endpoint (TO-BE)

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

- [ ] Image build (`rpi-image-gen`): read-only OS slot, native systemd units, lockfile venv and static Station app (no Podman or station containers); `boot` + `slot-a` (10–12 GB) + `slot-b` (10–12 GB) + `data` partition (created/expanded on first boot, or preserving an existing `data` partition from the 2027-01-01 rollout)
- [ ] One command writes the image to SD card or over USB (`rpiboot`) for NVMe and sets bootloader boot order; `scripts/flash_station.py` is its starting point
- [ ] First boot on `data`: station UUID, per-unit `setup_code` (ADR-0034), per-unit setup AP password (ADR-0048)
- [ ] Per-station configuration (name, coordinates) separated from shared defaults (carried over from former v1.0.0 Phase 2)
- [ ] `docs/deployment/` describes Pi 5 appliance flashing and general Linux installation, replacing its placeholder

---

## Phase 4: Update, Rollback & User Controls (TO-BE)

**Goal:** An update either confirms locally healthy on the new slot or returns automatically to the previous slot with its pre-migration database intact and recording continuing.

### Tasks

- [ ] Decoupled pull updater (`silvasonic-updater.timer` + `rauc`), independent of Station API and Controller; verifies bundle signature and enforces software anti-rollback (`version >= installed` in `auto` mode)
- [ ] Pre-switch safety: `VACUUM INTO` pre-migration backup on `data` (ADR-0037) + atomic `pending_upgrade.json` marker; refuse switch on critical disk pressure, failed backup or metered uplink (ADR-0038)
- [ ] Strictly local slot confirmation (`rauc status mark-good`): OS boot + DB migration + Recorder writes real audio samples + local Station API healthy (never depends on internet connectivity)
- [ ] Automatic slot-A fallback restore: early one-shot boot unit on slot A detects an unfinished `pending_upgrade.json` after a watchdog reset and restores the pre-migration SQLite backup before any database client starts (closes the ADR-0039 exit-code-4 gap)
- [ ] Offline / USB / GUI update feeds the exact same signed `.raucb` bundle into RAUC
- [ ] User controls & visibility: `auto` (default) / `notify` / `manual` setting, configurable reboot window, local update audit log on `data` (shown in UI and fleet report), one-click "Boot previous version" rollback in UI
- [ ] Hardware acceptance test on reference Pi 5: install → configure → update → forced failure + automatic watchdog fallback to slot A with DB restore → power cut mid-slot-write → offline `.raucb` update

---

## Network Setup: Wi-Fi (ADR-0048)

> **TO-BE.** Added on 2026-12-06 with the acceptance of [ADR-0048](../../adr/0048-network-setup-wifi.md).

- [ ] A/B image: NetworkManager's profiles and the Wi-Fi country live on the persistent `data` partition (ADR-0044)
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
