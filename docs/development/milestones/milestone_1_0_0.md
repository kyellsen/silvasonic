# Milestone v1.0.0 — MVP

> **Target:** v1.0.0 — A complete station that runs locally and autonomously, is reachable on site and through Tailscale, and is updated safely
>
> **Status:** ⏳ Planned
>
> **References:** [VISION.md](https://github.com/kyellsen/silvasonic/blob/main/VISION.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md), [AGENTS.md](https://github.com/kyellsen/silvasonic/blob/main/AGENTS.md), [Release Checklist](../release_checklist.md)
>
> **User Stories:** `n/a` (cross-cutting stabilization)

---

## Overview

v1.0.0 is the functional MVP: a station on the reference hardware ([ADR-0049](../../adr/0049-reference-hardware-media-and-platforms.md)) that records, analyses birds and bats and shows its data without a cloud, runs unattended for months as native systemd units, is operated through its interface on site or optionally remotely through Tailscale, and updates itself safely via signed RAUC A/B images ([ADR-0044](../../adr/0044-rollout-and-updates.md)). Every feature it needs lands in v0.9.0 to v0.17.0; this milestone adds no feature. It proves the station on real hardware and documents it.

### Prerequisites (must be completed first)

| Milestone   | Feature                                                          |
| ----------- | ---------------------------------------------------------------- |
| **v0.9.0**  | Station Data Foundation (schema, SQLite, migrations)             |
| **v0.10.0** | Station API with authentication and three extensible roles       |
| **v0.11.0** | Web-Interface (Svelte)                                           |
| **v0.13.0** | Supervisor (native systemd units, Redis and containers retired)  |
| **v0.14.0** | Rollout & Updates (RAUC A/B OS image, ADR-0044)                  |
| **v0.12.0** | Secure Access (native HTTPS, optional Tailscale)                 |
| **v0.15.0** | Bats; BirdNET+ V3.0 as the only bird model (ADR-0046 §6)         |
| **v0.16.0** | Every group of animals and sounds BirdNET+ V3.0 recognises, in the backend and the interface; the rule for several models on one recording (Phases 1, 4 and 8; owner, 2026-12-28) |

---

## Phase 1: Hardening & Reliability

**Goal:** The station survives extended unattended operation.

### Tasks

- [ ] Watchdog for all Tier 1 services (not just the Recorder)
- [ ] Log rotation and size bounds for every station service (journald)
- [ ] Storage health monitoring per storage class (ADR-0040): SMART for SSD, wear and error counters for SD cards where available
- [ ] Power-loss recovery: unclean shutdown → clean restart, no corrupt database or segment
- [ ] 72-hour soak test for memory leaks
- [ ] Every service recovers from a database lock timeout (ADR-0030)
- [ ] Dead-letter queue for failed uploads
- [ ] Measure the OOM order on the Pi: the Recorder is the last service killed (ADR-0020 §2.3)

---

## Phase 2: Security & Licensing Review

**Goal:** What v0.8.1, v0.10.0, v0.12.0 and v0.13.0 built holds up under review, and a station may be given or sold with what it ships.

### Tasks

- [ ] Review all environment variables for secrets exposure
- [ ] Scan shipped images and packages for known vulnerabilities (Trivy or Grype) in CI
- [ ] Review the Recorder's device access (ADR-0007) against fewer rights; no change that risks recording. The Controller is no longer privileged after v0.13.0
- [x] Decide on the BirdNET model licence (CC BY-NC-SA 4.0) for stations that are sold: licence, alternative model, or user-installed model. Decided on 2026-12-02 in ADR-0046: BirdNET+ V3.0 (Apache-2.0) and BSG-BAT (CC BY 4.0) by default, non-commercial models only as an operator's download
- [ ] Silvasonic's own licence reconciled across `LICENCE`, `README.md` (currently cites Apache-2.0) and ADR-0046 (permissive by default) before shipping devices to external or commercial users. Check every incorporated component `LICENCE` lists: on 2026-12-02 no code from BirdNET-Pi was found in the repository, and BirdNET V2.4 leaves Silvasonic altogether (v0.15.0, ADR-0046 §6)
- [ ] Image licences of the species enrichment (Wikipedia, CC BY-SA): attribution shown wherever an image is shown
- [ ] Licences of the shipped binaries, FFmpeg builds included

---

## Phase 3: Field Trial

**Goal:** The release candidate runs on the reference hardware (decided in v0.9.0, [hardware](../../hardware.md)) under real conditions.

### Tasks

- [ ] Install a station from scratch with the v0.14.0 procedure
- [ ] At least two weeks of unattended operation with the supported microphones, including one update and one rollback
- [ ] `just test-hw-all` passes on the trial hardware

---

## Phase 4: Documentation & Release

**Goal:** Complete documentation for operators and contributors.

### Tasks

- [ ] Operator guide: installation, configuration, remote access, updates, monitoring, troubleshooting
- [ ] Contributor guide: development setup, testing, code style
- [ ] All service READMEs at `Status: implemented`
- [ ] All ADRs reflect the implementation; no ADR left *Proposed*
- [ ] Release Checklist (Feature Release), GitHub release with changelog

---

## Out of Scope (Deferred)

| Item                                   | Target Version |
| -------------------------------------- | -------------- |
| Icecast live streaming                 | v1.1.0         |
| Weather service                        | v1.2.0         |
| Further special models beside BirdNET (ADR-0046 §6) | v1.3.0 |
| Metadata export                        | v1.4.0         |
| Metered uplinks (ADR-0038)             | v1.5.0         |
| Fleet Stage 2: public Hetzner VM, OIDC ("Arbo-ID"), multi-org tenancy | post-v1.0.0 ([ADR-0050](../../adr/0050-fleet-platform-identity-and-tenancy.md)) |

> **Note:** The former Phase 2, "Configuration Architecture Review", is resolved: `config/` sits at the repository root. Per-station configuration moved to v0.13.0 and settings schema evolution to v0.9.0. Supervision moved to v0.13.0, installation and updates to v0.14.0; forced password change and roles to v0.10.0; HTTPS to v0.12.0.
