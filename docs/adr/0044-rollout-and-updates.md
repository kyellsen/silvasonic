# ADR-0044: Rollout, Read-Only A/B OS Images and Pull Updates

> **Status:** Deferred until after MVP (amended 2026-12-10 by [ADR-0042](0042-native-units-rust-first.md), B-12) • **Date:** 2026-12-09
>
> **Amended 2026-12-10 ([ADR-0042](0042-native-units-rust-first.md), B-12):** Read-only A/B OS images (RAUC + Pi 5 `tryboot`) are deferred until after the MVP to be decided again with operating experience; for the MVP, the `/opt/silvasonic/releases/<version>+<sha>/` release tarball switched via `/opt/silvasonic/current` is the station update path ([ADR-0042 §2.8](0042-native-units-rust-first.md#28-releases-installer-and-acceptance-d-9-d-10-b-1-b-8-b-10-b-12)).
>
> **Fact note 2026-12-18 ([ADR-0056](0056-station-state-layout-for-ab-updates.md), accepted):** The first native station, on the tarball path of ADR-0042 §2.8, measured a recording gap of about 17 s for a reboot and a Recorder stop of 0.24 s for an update through the installer; its operating system and its data share one file system. The early one-shot boot unit of §2.3 step 6 does not exist yet: after a rollback across a schema change the previous release's migration step exits 4 and the database clients stay down, while the Recorder records. ADR-0056 decides the state layout that the partitions of §2.1 need, and that unit for tarball releases. With it the owner confirmed the one-level bundle of §2.2 at the measured gap and placed the station's identity in a directory of the `data` partition; this ADR's decisions and its deferral are unchanged.
>
> **Related:** [ADR-0011](0011-audio-recording-strategy.md), [ADR-0037](0037-sqlite-station-database.md), [ADR-0038](0038-connection-classes-and-upload-path.md), [ADR-0039](0039-schema-migrations.md), [ADR-0042](0042-native-units-rust-first.md), [ADR-0047](0047-fleet-stage-1-status-reports.md), [ADR-0048](0048-network-setup-wifi.md), [ADR-0049](0049-reference-hardware-media-and-platforms.md)

## 1. Context & Problem

Silvasonic stations operate unattended for years behind residential routers, carrier-grade NAT or mobile uplinks. Updating a prototype over SSH with Ansible and locally built container images does not scale to field devices or external users, and leaves no atomic way back if an OS or application update fails.

Three constraints shape the design:

1. **Data Capture Integrity (AGENTS.md §1):** downloading and staging an update must never interrupt audio recording, and a failed update must leave the station recording on its previous working release.
2. **Native systemd units without station containers:** decided on 2026-12-07 (ADR-0042, to be written from the v0.13.0 Phase 1 trial). Building container registries or Podman auto-update machinery for station services would be throwaway work.
3. **10+ year maintainability and EU Cyber Resilience Act (CRA) readiness:** automatic security updates must be enabled by default while staying opt-out for users, cryptographically verified end-to-end, independent of any single hosting vendor or VPN (including Tailscale), and capable of clean rollback across schema migrations ([ADR-0039](0039-schema-migrations.md)).

## 2. Decision

**We chose:** Raspberry Pi 5 stations run a **read-only A/B operating system image** built by CI, updated via **outbound HTTPS pull** using **RAUC** and the Pi 5 firmware's **`tryboot`** mechanism with hardware watchdog rollback and automatic pre-migration database restore. Automatic updates are **enabled by default** and always user-configurable (`auto` / `notify` / `manual`).

### 2.1 Disk Layout & Read-Only Separation

Every Raspberry Pi 5 station image — on an endurance SD card (reference default, [ADR-0049](0049-reference-hardware-media-and-platforms.md)) or an NVMe SSD (flashed via `rpiboot` over USB) — uses four partitions:

| Partition | Role | Writability |
| --- | --- | --- |
| `boot` | Pi 5 firmware, kernels, `tryboot` configuration | Updated atomically by RAUC only |
| `slot-a` | System slot A (10–12 GB): OS, native systemd units, Python venv, Station app | Read-only |
| `slot-b` | System slot B (10–12 GB): inactive mirror slot | Unmounted & read-only until RAUC writes an update |
| `data` | Remainder of medium: single writable data root | Read-write |

*   **Strict code/state separation:** every mutable file lives under the single data root on `data` — SQLite station database, audio workspace, station UUID/keys, configuration and setup code, NetworkManager Wi-Fi profiles and country ([ADR-0048](0048-network-setup-wifi.md)), Tailscale state ([ADR-0035](0035-https-and-certificates.md)), downloaded ML models ([ADR-0046](0046-permissive-analysis-models.md)) and the update audit log. No service writes into its installation directory.
*   **MVP update path (2026-12-10, B-12):** The `/opt/silvasonic/releases/<version>+<sha>/` tarball with `/opt/silvasonic/current` and automatic rollback ([ADR-0042 §2.8](0042-native-units-rust-first.md#28-releases-installer-and-acceptance-d-9-d-10-b-1-b-8-b-10-b-12)) is the MVP's update path; this A/B partition layout is deferred until after the MVP to be decided again with operating experience.
*   **General Linux installations ([ADR-0049 §2.4](0049-reference-hardware-media-and-platforms.md)):** Debian, Ubuntu, Mint and Fedora hosts on `x86_64` and `arm64` install the pinned virtual environment and native systemd units without A/B slots; the A/B appliance image targets the Raspberry Pi 5 reference hardware.

### 2.2 Update Mechanism: One-Level RAUC Bundle + Pi 5 `tryboot`

*   **One-level full signed bundle (`.raucb`):** one CI-tested artifact contains the OS, native systemd units, Silvasonic services (installed via `uv sync --frozen` from `uv.lock`, including BirdNET) and static Station app. ML models and user configuration remain on `data`.
    *   *Condition:* if the native `udev`-Recorder reboot measurement in v0.13.0 Phase 1 reveals an unexpectedly large recording gap (far above ~15–20 s), a two-level split may be reconsidered; otherwise the simpler, drift-free one-level model stands.
    *   *Delta updates deferred:* full bundles keep the MVP stateless and simple (updates wait for unmetered Ethernet/Wi-Fi per [ADR-0038](0038-connection-classes-and-upload-path.md)); RAUC adaptive/casync block deltas can be added later without changing the slot layout.
*   **Dedicated, isolated updater:** updates run via a minimal `silvasonic-updater.timer` + `rauc` systemd service, strictly decoupled from the Station API and Controller. Even if an application bug breaks the API or UI, the station can still pull a hotfix.
*   **Offline / USB / GUI update uses the same path:** an offline station in the field accepts the exact same signed `.raucb` bundle via local GUI upload or USB stick and hands it to RAUC — same signature verification, same A/B rollback, no second updater implementation.

### 2.3 Closed A/B + Database Rollback Chain

An A/B bootloader reverts only the OS/code slot, **not** the SQLite database on `data`. To close the rollback gap left open in [ADR-0039](0039-schema-migrations.md) (where slot A would refuse a newer schema with exit code 4):

1. While slot A records normally, RAUC verifies the bundle signature and streams the update into the inactive slot B.
2. Inside the permitted reboot window — and only if disk space is healthy — the updater takes a consistent pre-migration database backup (`VACUUM INTO`, [ADR-0037](0037-sqlite-station-database.md)) on `data` and writes an atomic upgrade marker (`pending_upgrade.json`: target slot, previous version, pre-migration schema version, backup path).
3. Hardware watchdog is armed; Pi 5 firmware boots once into slot B via `tryboot`.
4. Slot B runs schema migrations and performs a **strictly local health check**: OS boot completed, migration succeeded, Recorder writes genuine audio samples, local Station API responds healthy. **The health check never depends on internet or fleet connectivity**, so a station in a dead zone never rolls back erroneously.
5. On pass: RAUC marks slot B permanent (`rauc status mark-good`), clears `pending_upgrade.json`, and appends the success to the update audit log.
6. **On failure, hang or watchdog reset back into slot A:** an early one-shot boot unit in slot A detects the open `pending_upgrade.json` marker indicating slot B did not confirm, automatically restores the pre-migration SQLite backup before any database client starts, logs the rollback reason, and clears the marker. Recording resumes cleanly on slot A.
7. Schema migrations follow expand-and-contract / additive evolution wherever practical to minimize risk across long offline version jumps.

### 2.4 Update Domain, Release Funnel & Cryptography (10+ Years)

*   **Own update domain (`updates.silvasonic.de`):** a small, stateless HTTPS endpoint (e.g., Hetzner Object Storage behind Caddy) serves signed release manifests per hardware line (`platform: rpi5-arm64`, open for future Pi generations) and `.raucb` bundles. Stations never hard-code `github.com`, so storage providers can change over 10+ years without touching field units. The update base URL is configurable in station settings so organisations can run a private mirror.
*   **Build once, promote everywhere (GitHub Actions on `ubuntu-24.04-arm`):**
    1. **Development (`nightly` / local dev):** desk test Pi uses temporary `systemd-sysext` overlays (gone on reboot) or the `nightly` channel.
    2. **Canary (`beta`):** tagging `vX.Y.Z-rc.1` on a green `main` commit builds (`rpi-image-gen`) and signs the `.raucb` bundle once and publishes it to `beta.json` for Kyell's continuous-operation stations (48–72 h soak with real microphones: zero audio loss, clean migration, stable RAM/disk).
    3. **Staged rollout (`stable`):** tagging `vX.Y.Z` on the **same commit** promotes the **exact same signed bundle** to `stable.json` (no rebuild), with `rollout_percent` stepped from `10` to `100` (and immediately haltable via `rollout_percent: 0`). Autonomous stations evaluate the wave locally without tracking via `hash(station_id + version) % 100 < rollout_percent`.
*   **Bundle cryptography & key rotation:** RAUC verifies bundles against a long-lived **offline Root CA** (15–20 year lifetime, stored offline — never on GitHub or the update host) with rotatable intermediate signing certificates. Transport uses standard public TLS (Let's Encrypt + current `ca-certificates` in the OS slot).
*   **Software anti-rollback & slot protection:** the inactive slot stays unmounted and read-only outside RAUC installs. In automatic mode, network updates accept only versions ≥ currently installed, preventing silent downgrade attacks from a compromised mirror; rollbacks occur only to the local previous slot or via explicit admin action.
*   **Local update audit log:** stored on `data` (timestamp, old → new version, channel/source, outcome and rollback reason), displayed in the Station UI and optionally summarized in fleet reports.

### 2.5 User Control & Capture Protection

*   **Update mode setting:**
    *   `auto` *(default)* — checks daily with random jitter, downloads into slot B in the background, reboots only inside the permitted window.
    *   `notify` — shows the available version and changelog in the UI; installs only after admin confirmation.
    *   `manual` — no automatic checks; updates only via uploaded `.raucb` bundle or CLI.
*   **Capture-protection defaults:** no automatic updates over metered links ([ADR-0038 §2.5](0038-connection-classes-and-upload-path.md)); configurable reboot window (e.g., midday rather than nocturnal bat activity or dawn chorus); no reboot under critical disk pressure or failed DB backup; one-click "Boot previous version" rollback in the UI.
*   **Remote configuration safety (for Fleet Stage 2):** remote config or profile changes pushed/pulled via a fleet must pass strict schema validation, roll out to canary first, and keep the Recorder's last-known-good configuration as automatic fallback.

## 3. Options Considered

*   **Hardware Secure Boot / OTP eFuses / TPM:** Rejected. Physical tampering with an outdoor Pi's SD card is outside Silvasonic's threat model, and permanent eFuses complicate repair, data recovery and hardware reuse.
*   **Custom TLS Server PKI / ignoring TLS validation:** Rejected. Stations reach public HTTPS (`updates.silvasonic.de`), not air-gapped factory networks; standard public TLS plus independent RAUC bundle signatures cover both transport and artifact integrity.
*   **Push updates via MQTT / WebSockets or Ansible Pull over Tailscale:** Rejected. Adds persistent brokers or VPN lock-in ([ADR-0047](0047-fleet-stage-1-status-reports.md)); outbound HTTPS pull works behind every residential router and CGNAT for 10+ years, and Tailscale stays optional owner remote access ([ADR-0035](0035-https-and-certificates.md)).
*   **Container registry (`ghcr.io`) + `podman auto-update` for station services:** Rejected. Station services leave containers in v0.13.0; `ghcr.io` remains solely for the fleet server image ([ADR-0047](0047-fleet-stage-1-status-reports.md)).
*   **Separate OS and application update ecosystems:** Rejected for the Pi 5 appliance. Untested version combinations between OS, native audio libraries, Python and Silvasonic are a major failure source over a 10-year lifetime.
*   **Hardware anti-rollback counters:** Rejected. Prevents local debugging/recovery on standard Pi 5 hardware; software anti-rollback plus unmounted inactive slot is proportionate.
*   **Mender:** Rejected as primary choice. Heavier server-side management footprint than RAUC; RAUC is pure LGPL-2.1 on-device tooling that pairs cleanly with a stateless static mirror and Silvasonic's own fleet server.

## 4. Consequences

*   **Positive:**
    *   Every Pi 5 station is flashed from one CI-built image and updates itself safely behind any NAT without operator SSH access or VPN lock-in.
    *   Bit-identical promotion from `beta` to `stable` ensures field devices run the exact bytes soaked on Kyell's hardware.
    *   Automatic pre-migration backup restore closes the SQLite schema-mismatch gap on watchdog fallback.
    *   CRA-aligned auto-update default while preserving full user sovereignty (`notify` / `manual`, configurable mirror URL, offline `.raucb`).
*   **Negative:**
    *   Requires maintaining an offline Root CA and certificate rotation procedure.
    *   Full bundles transfer more bytes than deltas until RAUC adaptive/casync is enabled (mitigated by waiting for unmetered connections).
    *   `silvasonic-birdnet` must install cleanly from `uv.lock` (no `uv pip install -e`) before CI image builds are reproducible.
*   **Documents affected:** [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md), [VISION.md](https://github.com/kyellsen/silvasonic/blob/main/VISION.md), [Milestone v0.13.0](../development/milestones/milestone_0_13_0.md), [Milestone v0.14.0](../development/milestones/milestone_0_14_0.md), [Milestone v0.11.0](../development/milestones/milestone_0_11_0.md) (update settings UI).
