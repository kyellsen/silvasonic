# ADR-0044: Rollout, Read-Only A/B OS Images and Pull Updates

> **Status:** Accepted 2026-12-09 • deferred until after the MVP on 2026-12-10 ([ADR-0042](0042-native-units-rust-first.md), B-12) • the deferral ended for the first station on 2026-12-22 (owner) • §5 proposed, five questions open (§5.9) • **Date:** 2026-12-09
>
> **Amended 2026-12-10 ([ADR-0042](0042-native-units-rust-first.md), B-12):** Read-only A/B OS images (RAUC + Pi 5 `tryboot`) are deferred until after the MVP to be decided again with operating experience; for the MVP, the `/opt/silvasonic/releases/<version>+<sha>/` release tarball switched via `/opt/silvasonic/current` is the station update path ([ADR-0042 §2.8](0042-native-units-rust-first.md#28-releases-installer-and-acceptance-d-9-d-10-b-1-b-8-b-10-b-12)).
>
> **Fact note 2026-12-18 ([ADR-0056](0056-station-state-layout-for-ab-updates.md), accepted):** The first native station, on the tarball path of ADR-0042 §2.8, measured a recording gap of about 17 s for a reboot and a Recorder stop of 0.24 s for an update through the installer; its operating system and its data share one file system. The early one-shot boot unit of §2.3 step 6 does not exist yet: after a rollback across a schema change the previous release's migration step exits 4 and the database clients stay down, while the Recorder records. ADR-0056 decides the state layout that the partitions of §2.1 need, and that unit for tarball releases. With it the owner confirmed the one-level bundle of §2.2 at the measured gap and placed the station's identity in a directory of the `data` partition; this ADR's decisions and its deferral are unchanged.
>
> **Amended 2026-12-22 (§5):** The owner decided on 2026-12-22 that the first station runs completely on A/B system slots before 2027-01-01. §5 designs the smallest complete A/B for that station and corrects §2.1 to §2.3 for what the firmware of the Raspberry Pi 5 does: one boot partition per slot, and one trial boot without a counter. For this step a small switcher of the repository's own stands in RAUC's place (§5.4). The update server, the channels, the staged rollout, the offline root CA, the automatic mode and the update screens of §2.4 and §2.5 stay deferred, each with its reason (§5.1). A general Linux host stays on the tarball path. The station is converted on its own SSD, without a second medium and with nobody at the device (owner, 2026-12-22; §5.6).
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

*Corrected 2026-12-22 (§5.2):* the firmware switches slots at partition level, so one `boot` partition cannot serve two slots, and the kernel belongs to the slot. The table of §5.2 replaces this one: six partitions.

*   **Strict code/state separation:** every mutable file lives under the single data root on `data` — SQLite station database, audio workspace, station UUID/keys, configuration and setup code, NetworkManager Wi-Fi profiles and country ([ADR-0048](0048-network-setup-wifi.md)), Tailscale state ([ADR-0035](0035-https-and-certificates.md)), downloaded ML models ([ADR-0046](0046-permissive-analysis-models.md)) and the update audit log. No service writes into its installation directory.
*   **MVP update path (2026-12-10, B-12):** The `/opt/silvasonic/releases/<version>+<sha>/` tarball with `/opt/silvasonic/current` and automatic rollback ([ADR-0042 §2.8](0042-native-units-rust-first.md#28-releases-installer-and-acceptance-d-9-d-10-b-1-b-8-b-10-b-12)) is the MVP's update path; this A/B partition layout is deferred until after the MVP to be decided again with operating experience. *2026-12-22:* the deferral ended for the first station (§5); the tarball stays the path of a general Linux host and of a station that is not converted yet.
*   **General Linux installations ([ADR-0049 §2.4](0049-reference-hardware-media-and-platforms.md)):** Debian, Ubuntu, Mint and Fedora hosts on `x86_64` and `arm64` install the pinned virtual environment and native systemd units without A/B slots; the A/B appliance image targets the Raspberry Pi 5 reference hardware.

### 2.2 Update Mechanism: One-Level RAUC Bundle + Pi 5 `tryboot`

*   **One-level full signed bundle (`.raucb`):** one CI-tested artifact contains the OS, native systemd units, Silvasonic services (installed via `uv sync --frozen` from `uv.lock`, including BirdNET) and static Station app. ML models and user configuration remain on `data`.
    *   *Condition:* if the native `udev`-Recorder reboot measurement in v0.13.0 Phase 1 reveals an unexpectedly large recording gap (far above ~15–20 s), a two-level split may be reconsidered; otherwise the simpler, drift-free one-level model stands.
    *   *Delta updates deferred:* full bundles keep the MVP stateless and simple (updates wait for unmetered Ethernet/Wi-Fi per [ADR-0038](0038-connection-classes-and-upload-path.md)); RAUC adaptive/casync block deltas can be added later without changing the slot layout.
*   **Dedicated, isolated updater:** updates run via a minimal `silvasonic-updater.timer` + `rauc` systemd service, strictly decoupled from the Station API and Controller. Even if an application bug breaks the API or UI, the station can still pull a hotfix.
*   **Offline / USB / GUI update uses the same path:** an offline station in the field accepts the exact same signed `.raucb` bundle via local GUI upload or USB stick and hands it to RAUC — same signature verification, same A/B rollback, no second updater implementation.

*Amended 2026-12-22 (§5.4):* in the first step the artifact is a signed slot bundle that the repository's own switcher installs, not a `.raucb`, and the update is started by the operator with a local file. RAUC is decided again with the update server.

### 2.3 Closed A/B + Database Rollback Chain

An A/B bootloader reverts only the OS/code slot, **not** the SQLite database on `data`. To close the rollback gap left open in [ADR-0039](0039-schema-migrations.md) (where slot A would refuse a newer schema with exit code 4):

1. While slot A records normally, RAUC verifies the bundle signature and streams the update into the inactive slot B.
2. Inside the permitted reboot window — and only if disk space is healthy — the updater takes a consistent pre-migration database backup (`VACUUM INTO`, [ADR-0037](0037-sqlite-station-database.md)) on `data` and writes an atomic upgrade marker (`pending_upgrade.json`: target slot, previous version, pre-migration schema version, backup path).
3. Hardware watchdog is armed; Pi 5 firmware boots once into slot B via `tryboot`.
4. Slot B runs schema migrations and performs a **strictly local health check**: OS boot completed, migration succeeded, Recorder writes genuine audio samples, local Station API responds healthy. **The health check never depends on internet or fleet connectivity**, so a station in a dead zone never rolls back erroneously.
5. On pass: RAUC marks slot B permanent (`rauc status mark-good`), clears `pending_upgrade.json`, and appends the success to the update audit log.
6. **On failure, hang or watchdog reset back into slot A:** an early one-shot boot unit in slot A detects the open `pending_upgrade.json` marker indicating slot B did not confirm, automatically restores the pre-migration SQLite backup before any database client starts, logs the rollback reason, and clears the marker. Recording resumes cleanly on slot A.
7. Schema migrations follow expand-and-contract / additive evolution wherever practical to minimize risk across long offline version jumps.

*Corrected 2026-12-22 (§5.4, §5.5):* the firmware tries the other slot exactly once and counts nothing. A slot becomes permanent by one write to `autoboot.txt`, not by `rauc status mark-good`. The backup of step 2 and its record are the migration step's own journal ([ADR-0056 §2.3](0056-station-state-layout-for-ab-updates.md)), and the unit of step 6 is `silvasonic-database-recover.service` ([ADR-0056 §2.4](0056-station-state-layout-for-ab-updates.md)): it decides from the database version and the journal and reads no `pending_upgrade.json`.

### 2.4 Update Domain, Release Funnel & Cryptography (10+ Years)

*2026-12-22:* everything in this section waits (§5.1), except that a bundle is signed and verified from the first update on.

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
*   **Documents affected by the amendment of 2026-12-22:** [ADR-0056](0056-station-state-layout-for-ab-updates.md) (fact note, §2.11, §6.3), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md) (Stage 2a-AB, Stage 2b, Post-MVP), [Milestone v0.14.0](../development/milestones/milestone_0_14_0.md). These still state the deferral and change with the first package of §5.8: [ADR-0042](0042-native-units-rust-first.md) §2.8 and its tables, [VISION.md](https://github.com/kyellsen/silvasonic/blob/main/VISION.md), `docs/index.md`; [ADR-0048](0048-network-setup-wifi.md) gets the place of the network profiles from §5.3, and [ADR-0049](0049-reference-hardware-media-and-platforms.md) §2.2 its ring-buffer figures from the first image on a card station.
*   **Documents affected:** [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md), [VISION.md](https://github.com/kyellsen/silvasonic/blob/main/VISION.md), [Milestone v0.13.0](../development/milestones/milestone_0_13_0.md), [Milestone v0.14.0](../development/milestones/milestone_0_14_0.md), [Milestone v0.11.0](../development/milestones/milestone_0_11_0.md) (update settings UI).

## 5. Amendment 2026-12-22: The First Station on A/B Slots

**TO-BE.** This is a design. It changes no code, no test and no unit file. The owner's decisions of [ADR-0056 §5](0056-station-state-layout-for-ab-updates.md) stand: one image per slot, a reboot for every update, the backup restored on a rollback, identity in a directory of the data partition.

**Sources and marks.** **[F]** is what the Raspberry Pi documentation (`config_txt/autoboot.adoc`), the notes of the bootloader releases, `raspberrypi/rpi-eeprom` issue 499, the pages of `rpi-image-gen` and two published reports of RAUC on a Raspberry Pi 5 say, read on 2026-12-22 and run on no hardware of ours. **[S]** is a read-only inventory of the first station, taken on the same day. A path names a file of this repository. **A-n** is an assumption, and §5.10 names the check that settles it. Nothing else is stated as a fact.

**AS-IS (2026-12-22).**

- **The station [S]:** a Raspberry Pi 5 on Debian 13 (arm64) with the kernel of the Raspberry Pi archive. One NVMe SSD of 931.5 GiB with an MBR table: `p1`, 512 MiB FAT with 76 MiB in use, and `p2`, ext4 over the whole rest with no free space behind it. Root and data share `p2`: 616 GiB in use and 264 GiB free, held at 70 % by the Janitor; 595 GiB of it are recordings (about 32 GiB a day), the database is 128 MiB, the models 757 MiB. No SD card is inserted, and USB holds the microphone only.
- **Its boot [S]:** bootloader of 2026-12-02 with `BOOT_ORDER=0xf461`, which tries an SD card before the NVMe. No `autoboot.txt`, no watchdog line in the bootloader's configuration. systemd feeds the hardware watchdog with a limit of one minute. `tryboot` is in the bootloader and was never exercised.
- **The repository:** P1 and P2 of ADR-0056 are merged (`deploy/native/stage2/systemd/silvasonic-database-recover.service`, `contracts/migration-journal/`); P3 to P7 are not (no `deploy/native/sysusers/`). The station in a box runs (`tests/box/test_station_box.py`); the station VM does not exist (ROADMAP, Stage 2b (3)). Nothing builds an image, and `scripts/flash_station.py` writes the stock operating system.

### 5.1 The smallest complete A/B

**In, before 2027-01-01:**

| Part | Why it cannot wait | Section |
| --- | --- | --- |
| The partition table: a boot partition and a root per slot, one data partition | It is fixed for the life of a medium, and the conversion writes it once | §5.2 |
| One slot image: a read-only root and its boot tree, built in the repository | Without a second image nothing can be updated or fall back | §5.3 |
| A signed slot bundle and a switcher: write the inactive slot, arm one trial boot, commit | This is the update | §5.4 |
| Confirmation after a local acceptance, with a deadline; the watchdogs; the fallback; the database restore by the recover unit | An update without them can end in a station that does not record | §5.5 |
| An update, and a rollback, that the operator starts with a local file | The one way in that needs no server | §5.4 |
| A log of every update on `data` | A fallback has nobody to tell while it happens ([ADR-0056 §2.5](0056-station-state-layout-for-ab-updates.md)) | §5.4 |
| The conversion of the running station, with a way back | The station records today from one root file system | §5.6 |

**Waits:**

| Part | Decision | Reason |
| --- | --- | --- |
| The update server, its manifests and the pull timer (§2.2, §2.4) | waits | There is one station, and its operator reaches it. Nothing a server does protects a recording, and a public endpoint is a service to run and to secure. A local file takes the path a pulled file will take: signature, inactive slot, trial, confirmation (§2.2). |
| Channels, `beta` to `stable`, `rollout_percent` (§2.4) | waits | A staged rollout needs a population. One station is its own canary. |
| The offline root CA and its intermediates (§2.4) | waits. **The signature does not** | The switcher verifies every bundle against a keyring in the running slot, from the first update on. The first signing certificate is self-signed and short-lived; where its key lives is the owner's question (§5.9, 2). The check is X.509 already, so the root CA arrives later as a new keyring, in an update signed by the first key, without a change of format or code. |
| The modes `auto` and `notify`, the reboot window, the rule against downgrades from the network (§2.4, §2.5) | waits | They decide when a pulled update is applied. Without pulling, the operator decides: `manual` is the only mode. A bundle older than the running release is refused unless the operator asks for it. |
| The update screens and "Boot previous version" in the app (§2.5) | waits | The switcher's commands are the control. Its state file and its log are what a screen will read. |
| RAUC (§2.2) | replaced for this step | §5.4. Decided again with the update server, where its streaming and its deltas count. |
| A rollback by the operator to a slot whose schema head is below the database's version | waits; the switcher refuses it | A trial that restores an older database and is then not confirmed would leave the newer slot on that older database (§5.4). The automatic fallback of an update does not wait: it is the recover unit's case. |
| The image build in CI on a tag (§2.4) | waits | The board's image is built by a manual workflow on an arm64 runner, the VM's by a recipe on the workstation (§5.3). The pipeline on a tag is not on the critical path. |
| `BOOT_WATCHDOG_TIMEOUT` in the bootloader's configuration | the owner's (§5.9, 3) | Its only test bench is the station's own bootloader. |
| Flashing a fresh medium with the six partitions (`scripts/flash_station.py`) | waits | The first station is converted where it stands (§5.6) and the VM's disk is made by its rig. A station is flashed fresh once P4 has given it its identity. |
| ADR-0056 P4, P5, the links of P6, P7 | wait | §5.8 says under which condition each may. |

### 5.2 The partition table

A GPT (A-1) with six partitions, the same on an NVMe SSD and on an SD card, in the order of their numbers on every medium. Every partition is found by its label and never by a device name, so `nvme0n1pN` and `mmcblk0pN` read alike.

| # | Label | Type | Size | File system | Mount point and options |
| --- | --- | --- | --- | --- | --- |
| 1 | `bootsel` | basic data (A-2) | 512 MiB | FAT32 | Holds `autoboot.txt` and nothing the firmware could boot. Not mounted; the switcher mounts it for one write (§5.4) |
| 2 | `data` | Linux file system | the rest | ext4 | `/data`, `rw,noatime,nodev,nosuid`, wanted and not required (below), checked with repair before it is mounted |
| 3 | `boot-a` | basic data (A-2) | 512 MiB | FAT32 | Firmware files, device trees, kernel, initramfs, `config.txt` and two command-line files. Not mounted while its slot runs; written only as part of the inactive slot |
| 4 | `boot-b` | basic data (A-2) | 512 MiB | FAT32 | as `boot-a` |
| 5 | `root-a` | Linux file system | 12 GiB | ext4 | `/`, `ro,noatime` |
| 6 | `root-b` | Linux file system | 12 GiB | ext4 | as `root-a` |

- **Why six.** The firmware switches slots at partition level: a small first FAT partition with `autoboot.txt`, which is at most 512 bytes, and one FAT boot partition per slot [F]. A kernel that is not part of its slot cannot be rolled back [F].
- **Sizes and order.** They are fixed for the life of a medium. The four slot partitions take 25 GiB at its end; with the backup table and the alignment, `data` gives up 25.5 GiB. Partition 1 keeps the 512 MiB of today's boot partition and `data` begins where today's root begins [S]: the first station's two partitions keep their numbers and their places (§5.6), and a station converted where it stands and a station flashed fresh have the same table, in number, label, size and order. On the converted station partition 1 also holds today's boot files until they are retired (§5.6, step 11). A boot partition holds 76 MiB today, with two kernels [S]. A root of 12 GiB is the upper end of §2.1; how large the operating system is without the data was not measured (A-3). On a 256 GB card the 25.5 GiB are about a tenth of the medium, where [ADR-0049 §2.2](0049-reference-hardware-media-and-platforms.md) counted 20 GB of system inside one file system; its ring-buffer figures are computed again with the first image on a card.
- **The root follows the boot partition by construction.** Both boot partitions hold the same bytes. `config.txt` chooses the kernel command line by the partition the firmware booted: `[boot_partition=3]` names `cmdline-a.txt` with `root=PARTLABEL=root-a`, `[boot_partition=4]` names `cmdline-b.txt` with `root=PARTLABEL=root-b`. The firmware has this filter from the release of 2025-03-10 on [F], and the station's bootloader is of 2026-12-02 [S]. There is no `cmdline.txt`. Nothing on the device ever writes a command line, so the known way to brick such a device, a command line that names the wrong root [F], needs a wrong image, and an image reaches a station only after it has booted in the VM, and is committed there only after a trial (§5.7). Both command lines carry `ro rootwait fsck.repair=yes panic=10 cgroup_enable=memory`, `silvasonic.slot=a` or `b`, and the console entries of today [S]. `panic=` because a panic reboots only with it [F]. `cgroup_enable=memory` because the Raspberry Pi system boots with the memory controller switched off and the firmware leaves it on only when the command line asks for it (`deploy/prototype/station.yml:331-333`); the station's line has it today [S], and without it no memory limit of [ADR-0020](0020-resource-limits-qos.md) holds and the resource check of the acceptance fails (`deploy/native/accept_station.py:1436-1443`).
- **The directories of `data`.** Its top directory belongs to root.

    | Directory | Owner | Seen at | Holds |
    | --- | --- | --- | --- |
    | `silvasonic/` | the station user, number 450 | `/var/lib/silvasonic` | the data root ([ADR-0056 §2.2](0056-station-state-layout-for-ab-updates.md)) |
    | `identity/` | root, with the modes its files have today | `/etc/silvasonic` | identity and operator settings (ADR-0056 §2.1; §5, decision 4) |
    | `host/` | root | the paths of §5.3 | what the operating system must keep across a slot |
    | `update/` | root, `0700` | not bound | the switcher's state, its log, bundles handed in |

    **Wanted, not required, and still in their place.** `data` and every bind are lines of the image's `fstab` with `nofail,x-systemd.before=local-fs.target`; a bind also has `x-systemd.requires-mounts-for=/data`, and `data` has `x-systemd.device-timeout=30s`. Without `nofail` the generator makes `local-fs.target` require the mount, and a `data` that does not mount ends the boot in the emergency shell. With `nofail` alone the mount also loses its order before `local-fs.target`, and on a boot in which the check of `data` takes long, the SSH server, NetworkManager, the journal's flush and Caddy would start on the empty directories of the slot. `x-systemd.before=` gives the order back; it exists from systemd 257 on, which is Debian 13's (tried for the binds with the generator of systemd 262 on the workstation: the unit is in `local-fs.target.wants` and carries `Before=local-fs.target`; A-22). The device timeout bounds the wait for a `data` that is not there. The `RequiresMountsFor=` lines of ADR-0056 §2.6 (P3) make the station's units wait for the binds; the Recorder waits for the data root and for nothing else (ADR-0056, rule 3).
- **NVMe and SD card.** A station has one medium, and it carries the whole table: the card on the reference station, the SSD on the larger one (ADR-0049 §2.1). Identity lies on that medium (ADR-0056 §5, decision 4). A second medium with the same labels must not be in the device: the guard of §5.4 refuses to confirm a boot in which a label of the table exists twice or in which the root and `data` lie on different media.
- **If `data` does not mount.** It is checked with repair first, and the boot waits for that check, however long it takes, and for the device at most 30 s. Then the boot goes on without it, where it would otherwise stop in an emergency shell nobody can reach (A-22). The station does not record: there is nowhere to write, and the Recorder's configuration lies on `data` (ADR-0056 §2.2). Every unit with `RequiresMountsFor=` fails with a dependency that names the mount. Nothing writes recordings into a slot or into memory, and nothing formats: nothing is deleted without the owner. A trial is not confirmed and falls back (§5.5): the guard, the confirming unit and the timer of §5.4 and §5.5 are ordered after `data`'s mount and do not require it, and they read from the device tree, not from a file on `data`, that the boot is a trial. The station cannot be reached either, because its Wi-Fi profile, its host keys and the operator's key lie on `data` (§5.3); it is silent to the fleet, whose silence alarm ([ADR-0047](0047-fleet-stage-1-status-reports.md)) tells a person, and it is repaired by a person at the device (§5.6). That is no worse than today, where root and data are one file system [S] and one that does not mount means that nothing boots, and no better: a rescue that stays reachable waits.

### 5.3 Where the slot image comes from

| Option | For it | Against it |
| --- | --- | --- |
| **A. `rpi-image-gen` with its layout `image-rota`** | Made for this board. Its layout is the table of §5.2: GPT, a common boot partition, boot A/B, system A/B, a persistent partition [F]. §2.4 names it. | `/etc` is an overlay on memory and `/var` is per slot and reset from the image after an update [F]: a second model of what persists beside the classes of ADR-0056, and an overlay, which ADR-0056 §3 rejected. Its pages name neither the Debian suite nor RAUC [F]. It was never run in this repository, so its first run would be on the critical path. |
| **B. A root built from pinned Debian and Raspberry Pi packages, then the installer into that empty root** | It is what the station in a box does today: Debian 13, the distribution's Caddy, the real bundle installed by `install.py` (`tests/box/`), and `install.py --root` already runs in the bundle workflow (`deploy/native/README.md`). The package list and its lock are files of this repository. No overlay: every path that persists is one line. | The boot chain of the board is ours to assemble: firmware files, device trees, kernel, initramfs, `config.txt` ([S] lists what a boot partition holds). That such a root boots the board is unproven (A-4). The bundle cannot provision an empty root before P3 (`tests/box/test_station_box.py`, the case for F11). |
| C. The stock Raspberry Pi OS image, changed | It is what the station was flashed with and boots from (`scripts/flash_station.py`). | It brings cloud-init, first-boot units and a package set nobody chose (244 packages marked manual [S]); "latest" is pinned by the day of the download only. |
| D. A copy of the running station's root | It boots. | It is not made by a release build, so the second image an update needs cannot be made the same way; it carries tools installed by hand and what is left of Podman [S]. |

**Decided: B.** It is the only option whose parts are exercised in this repository already, and its one unknown, the boot chain, shows at the image's first trial on the station, which ends in today's system whatever happens (§5.6, step 8). If A-4 fails, the builder takes its root file system from the image of C and keeps everything else; that costs the precision of the lock, not the design. `rpi-image-gen` is decided again with the build in CI (§2.4): the slot image is a root file system and a boot tree behind the table of §5.2, and its builder can change without a station noticing.

**The build.**

- **Packages** come from Debian 13 and the Raspberry Pi archive, the suites the station uses [S]. `deploy/image/packages.txt` names them. `deploy/image/packages.lock` records the name, version and SHA-256 of every package a build installed, and a build that differs from the lock fails until a commit changes the lock. The lock makes a change of the operating system a reviewed change. It does not promise that an old image can be built again (A-5).
- **In:** the Pi 5 kernel and `raspi-firmware`; `rpi-eeprom` to read the bootloader's state, with its update service masked, because an EEPROM update from an A/B boot partition made a Pi 4 refuse to boot [F] and a slot therefore never updates the bootloader; systemd, NetworkManager, the SSH server, Caddy; the Recorder's libraries and `zstd` (`deploy/prototype/station.yml:310-320`) and the other packages ADR-0056 §2.9 lists for the manifest's host part; `openssl`, `iw`; a short list of operator tools. **Out:** cloud-init, Podman and what came with it, which the station no longer uses [S], compilers, `rpi-update`, `raspi-config`, `rpi-connect-lite` (A-6).
- **The release** is installed by `install.py --root` from one bundle; `/opt/silvasonic/current` is a fixed link ([ADR-0056 §2.11](0056-station-state-layout-for-ab-updates.md)). The user `silvasonic` with the number 450 comes from the release's `sysusers.d` file (P3), the `Caddyfile` is rendered at the build (ADR-0056 §2.2), the workers' memory class is set at every boot (§5.8).
- **What the installer leaves behind is taken out.** `install.py --root` writes its records into `<root>/var/lib/silvasonic-install/` (`deploy/native/README.md`, the installer). An image station has no installer and none of its records (ADR-0056 §2.1), so the build removes that directory and fails if it or a `previous` link is left in the root. The installer also makes an encryption key in `<root>/etc/silvasonic/credentials/` (`install.py:4753`) and writes below `<root>/var/lib/silvasonic`. Both directories are mount points in an image, and what lies under a mount point nobody sees: a key built into an image would be a secret in an artifact every station gets. The build empties both and fails if either holds an entry. The installer enables the target through the running service manager, not in a root (`install.py:8195`, `:8240`); the build makes the enablement links inside the root and checks that they are there.
- **Accounts keep their numbers.** A file on `data` is owned by a number, and both slots must mean the same account by it. A `sysusers.d` file of the image, applied before any package is installed, fixes the number of every user and group that owns a path of the table below: `station`, `caddy`, `systemd-timesync` and the group `systemd-journal`, beside `silvasonic` with 450 from the release (A-24). The build fails when such a path would belong to a number that is not fixed.
- **Where it is built.** `install.py --root` runs programs of the target from inside the root: the Recorder, the interpreter of the release and Caddy (`.github/workflows/stage2-bundle.yml`, its proof 4). The board's image is therefore built on an arm64 machine, as the bundle is (`runs-on: ubuntu-24.04-arm`), by a manual workflow; the VM's image is built on the workstation for its own architecture. An arm64 build on the workstation would need emulation, and none is assumed.
- **The keyring** of §5.1, a public certificate, is a file of the image (`deploy/image/`).
- **The output** is `boot.img` (FAT32), `root.img` (ext4) and a manifest. The same two files go into a slot bundle (§5.4), onto a flashed medium and into the conversion (§5.6). An image is built once per architecture: the bytes a station tried are the bytes it commits.

**Read-only from the first step.** Under a writable root a path that was forgotten differs between the slots without a sign and shows after an update, weeks later; a change made by hand is lost with the next update. Under a read-only root the same omission fails at the first boot in the VM, where it costs an hour. The root is therefore mounted `ro`. It is also the first thing dropped if the plan slips (§5.8): the binds stay, the root is mounted `rw`, and a later image turns it back.

A read-only root has three kinds of writable place: a directory of `data/host` bound at its path, which persists; memory (`/tmp`, `/var/tmp`, `/var/log` beside the journal, `/var/cache`, `/var/spool`), which does not; and one seeded file. The VM boots the image and fails on any failed unit and on any `Read-only file system` line of the journal. The list of memory mounts is completed by that check. The list of what persists is the table below, and it is closed: a path that is not in it is volatile.

| Item | On the station today [S] | On an image station |
| --- | --- | --- |
| Kernel command line | console entries, the root by its partition identifier, `rootfstype`, `fsck.repair=yes`, `rootwait`, `cgroup_enable=memory`, the Wi-Fi country | the two command-line files of the image (§5.2): the consoles, `fsck.repair=yes`, `rootwait` and `cgroup_enable=memory` are kept, the root is named by label, `ro`, `panic=` and the slot's name are added. The country leaves the command line (the row below) |
| Wi-Fi profile with its key | one file in `/etc/NetworkManager/system-connections` | `host/NetworkManager/system-connections`, bound at that path |
| NetworkManager's state and the radio's switch | `/var/lib/NetworkManager`, `/var/lib/systemd/rfkill` (`deploy/prototype/station.yml:548-575`) | `host/NetworkManager/state` and `host/rfkill`, bound |
| Wired connection, loopback | NetworkManager's automatic profile | the image's default; no file |
| Wi-Fi country | on the kernel command line of the one boot partition | `host/wifi-country`; a oneshot of the image sets it with `iw reg set` before NetworkManager starts (A-7). Not the command line: it is the same bytes on every station |
| SSH host keys | three pairs in `/etc/ssh`; the clients pin them | `host/ssh/`, named by `HostKey` lines in a file of the image; copied by the conversion |
| SSH server settings | a changed `sshd_config`, `50-cloud-init.conf` | one file of the image, the same on every station: keys only, no login as root |
| Login account, its key, `sudo` | the user cloud-init made, one key, `sudo` without a password | one login account of the image, `station`, with the same rule; its keys in `host/ssh/authorized_keys/`, named by `AuthorizedKeysFile`; its home in `host/home`, bound at `/home`. Today's login name is not in [S]: if it is another one, the operator's SSH configuration changes once |
| Host name | a static name | `host/hostname`, set by a oneshot of the image before the network starts; the image itself carries a generic name |
| Time zone and locale | a zone that is not UTC, a locale, no keymap | UTC and `C.UTF-8` on every image station. The services log in UTC [S]; the zone a person sees is the app's. The conversion writes today's zone to `host/timezone`, and no unit reads it (A-8) |
| `machine-id` | `/etc/machine-id` | `host/machine-id` is the source. The switcher writes it into a slot when it installs one: the only file ever written into a slot, because it is read before `data` can be bound (A-23) |
| Journal | persistent, 0.5 GiB | `host/journal`, bound at `/var/log/journal`; both slots write one journal under the cap of today (`deploy/native/stage2/journald/50-silvasonic.conf`) |
| Saved clock | the time-sync daemon's file | `host/timesync`, bound at `/var/lib/systemd/timesync`; without it a slot boots at its build time (ADR-0056 §2.2) |
| Caddy's state | `/var/lib/caddy` | `host/caddy`, bound |
| `/etc/silvasonic/**` | identity, operator settings, files per microphone under `recorder/`, and the state of the cut-over | `identity/` (§5.2), for what is identity or an operator setting (ADR-0056, rule 2). A file no unit of the image reads is not carried, and the conversion names each one. The cut-over's state is not carried: its way back closed with the next installed release (`deploy/native/README.md`, the fallback window) |
| Units, drop-ins, udev rule, `tmpfiles.d`, journald and Caddy drop-ins, `Caddyfile` | copies in `/etc`, and one backup copy of the udev rule | part of the image, from the bundle; a standard station has no `10-silvasonic-station.conf` (ADR-0056 §2.2). The backup copy is not carried |
| Wi-Fi watchdog | script, service and timer from the prototype playbook | installed by the image build as the playbook installs it, until P4's proof retires it: the station keeps its timer until then, and it is no part of the bundle (ADR-0056 §5, decision 6) |
| cloud-init and its seed | enabled; the seed with the Wi-Fi set-up lies on the boot partition | not in the image. What it produced is carried as the files above. The seed stays in the backup off the device and nowhere on the new medium |
| Remote access | Tailscale is not installed; `rpi-connect-lite` is, and whether it is signed in was not read | none in the first image (A-6); `host/` gets a directory when v0.12.0 installs one |
| Files of the stock image's set-up (a udev rule for the keyboard, `userconfig.service`, the override of `sshd.service`, the users' socket links, `passwd` and `group`), changed package files (`avahi-daemon.conf`, `login.defs`, `useradd`, `.bashrc`, `initramfs.conf`), package sources, `fstab`, `hosts` | `/etc` | the image's own; not carried. The conversion prints the difference of every changed package file for a person to read first |
| `73-usb-net-by-mac.link` | `/etc/systemd/network` | not carried: by its name a naming rule for USB network adapters, and USB holds the microphone only [S]; the names of the built-in interfaces are checked (A-20) |
| cron | one system entry; the users' tables were not read | none in the image; the conversion lists every user's table first |
| `/opt/silvasonic` and the installer's records | releases, `current`, `previous`, records | the image holds one release. An image station has no installer and none of its records (ADR-0056 §2.1) |
| Staged bundles and the model cache in root's home | 1.2 GiB | not carried; the models themselves lie on `data` |
| Swap | 2 GiB in compressed memory and a swap file of 2 G | compressed memory as today. The file is not carried, it would lie in the slot (A-9) |
| Packages added by hand | Podman, compilers, tools | not in the image. On an image station a package is a change of the image |

### 5.4 Switching

| | RAUC 1.13 with a custom backend | A switcher of our own |
| --- | --- | --- |
| Exists | In Debian 13, installable on the station [F][S] | To write: one tool on the standard library, built like `install.py`, expected below 1,000 lines |
| Boot switching on the Pi 5 | Not in RAUC: no native backend is confirmed, and projects write a script for `bootloader=custom` [F] | The same logic, as its own code |
| The part nobody tested | The fallback: no project reports one that was tested [F] | The same part |
| What it saves now | The bundle format, the signature check, writing a slot | `openssl cms` for the check (A-22); a raw image, written and read back |
| What it adds now | A service of its own (§2.2), its slot configuration, its tooling in the build, and its model of a primary slot. RAUC names the new slot primary at install (A-18); the rule of this firmware is the opposite, `[all]` never names a slot that has not booted and passed [F], so the script must translate one into the other | Nothing between our tests and the firmware |
| Tested in the time | Two things to learn in the VM and on the station | The repository's pattern: fabricated trees, fakes, a kill hook at every write |
| Kept for ten years | Its maintainers keep RAUC; the script stays ours. Its strengths, streaming and deltas, belong to the update server | Ours, and small. The hard half is ours on either side |

**Decided: a switcher of our own for this step.** What RAUC would save is the part that waits; what is needed now, RAUC does not have. The switcher's boot interface has the four verbs of a custom backend (which slot is the default, which one booted, arm a trial, commit), so RAUC can call it when the update server is built, and the decision is taken again there.

**The switcher** is `silvasonic-slot`, part of the image. It runs as root: it is what the installer is on a tarball station, and with the network helper the only root code ([ADR-0042](0042-native-units-rust-first.md)). Its state is one file, `data/update/state.json`, written to a temporary file, synced, renamed, the directory synced. It appends every outcome to `data/update/update-log.jsonl`: time, from, to, the bundle's name and hash, the result and its reason. This is the audit log of §2.4. The operator's commands are `status`, `install <file>`, `activate`, `rollback` and `log`; the file is a bundle the operator copied onto `data`. At every boot its **guard**, a oneshot, reads from the device tree which partition booted and whether as a trial [F], compares that with the state and with `autoboot.txt`, and records what it found; it is ordered before the recover unit and after `data`'s mount, which it does not require. The guard, the confirming unit and the timer of §5.5 never run while the mount of `data` is still undecided, and none of them needs it: that a boot is a trial they read from the device tree. Without `data` there is no state to read and none to write; the confirming unit then ends the trial as soon as the mount has failed, and the timer ends it if that unit does not. No unit of the switcher is ordered before a Recorder (ADR-0056, rule 3).

**A slot bundle** is one file: a manifest (a new contract, `slot-bundle`: release, platform `rpi5-arm64`, schema head, the list of models, size and SHA-256 of both images), the CMS signature of the manifest, `boot.img` and `root.img`, compressed.

**`autoboot.txt`** always has one of two contents of equal length, this one and the one with `3` and `4` exchanged (A-10):

```
[all]
tryboot_a_b=1
boot_partition=3
[tryboot]
boot_partition=4
```

`[all]` names the confirmed slot and `[tryboot]` the other.

| # | Step | A power cut here leaves |
| --- | --- | --- |
| 1 | **Check,** in the running, confirmed slot: the signature against the keyring of this slot; the platform; not older than what runs; a schema head not below the database's version; every model the bundle names on `data` at its pinned hash (§5.8); room for the migration's backup; the Recorders recording; the other slot not mounted | nothing changed |
| 2 | State: the other slot is `writing` | the default as before; the other slot marked unusable |
| 3 | Write both images into the other slot's partitions, at the I/O weight of the analysis workers, a twentieth of capture's ([ADR-0056 §2.8](0056-station-state-layout-for-ab-updates.md)); sync; read both back and compare them with the manifest | a half-written slot nothing points to. A plain boot never tries the other slot [F] |
| 4 | Write the `machine-id` into the new root (§5.3) and unmount it | as step 3 |
| 5 | State: `written`, with the image's identifier | a complete slot that is not armed |
| 6 | **`activate`:** hash the new boot partition once more; record the trial in the state (from, to, which Recorders record now); reboot with `reboot '0 tryboot'` [F] | before the flag is set, the old slot boots and the update was never tried [F]. Its guard finds a trial that was recorded and never started, and marks it failed. The firmware does not count attempts [F], and neither does the station: nothing tries a second time by itself |
| 7 | **The trial boot.** The firmware clears the flag before it starts the new slot [F] | from here to step 9 every reset, a power cut, a watchdog, a panic with its reboot or a plain reboot, boots the old slot [F] |
| 8 | In the new slot: the guard reads the trial from the device tree (`chosen/bootloader/tryboot` and `partition` [F]) and marks it started; then the recover unit, the migration unit with backup and journal, the services ([ADR-0056 §2.3, §2.4](0056-station-state-layout-for-ab-updates.md)); then the acceptance of §5.5 | during the migration: the old slot boots next, and its recover unit restores the backup or finds nothing to do (ADR-0056 §2.4) |
| 9 | **Commit:** one write to `bootsel`, the other content of `autoboot.txt` | the old content or the new one; see below |
| 10 | State: `confirmed`; the log; the older set-aside databases are removed (ADR-0056 §2.3) | the new slot is the default. If the state was not written, the guard of the next boot finds itself booted plainly from the slot the trial named and completes it: the file on `bootsel` is the truth, the state follows it |

**How `autoboot.txt` is written.** Nobody claims that a write on FAT survives a power cut, and if the file is lost the firmware's walk over the partitions may start either slot [F]. Three measures:

1. The commit overwrites the bytes of the file in place. Both contents have the same length and fit one sector [F], so no file is created, none is renamed and the allocation table does not change (A-11). Whichever content the sector holds afterwards is valid: the old one is a fallback, the new one a commit.
2. `bootsel` is mounted for this write only, and synced and unmounted before step 10. Outside a commit and the guard's repair, no FAT file system of the station is mounted writable.
3. At every boot the guard reads the file, read-only. If it is missing or is neither content, the guard writes it again, naming the slot the state calls confirmed. If the slot that booted is not that slot and no trial is recorded, the boot came from the partition walk: the guard rewrites the file and reboots before a database client starts, while the Recorder records (rule 3). If it cannot repair the file, the station stays on the slot it booted, reports it, and the recover unit decides as on any older slot (ADR-0056 §2.4).

Whether a given SD card keeps its other sectors intact when its power fails during a write is not known, and no software excludes it. Measure 3 is the answer to it, and a commit happens once per update.

**A rollback the operator asks for** is a trial of the other slot, if that slot was confirmed once: steps 6 to 10. After a commit there is no automatic way back from the slot [F]: a slot that fails after its confirmation is left by this command, or it stays.

**In this step the switcher refuses a rollback to a slot whose schema head is below the database's version,** before anything changes, and says so: it is the check of step 1, applied to the slot that is there. Decision 2 of ADR-0056 §5 stands, a rollback across a schema change restores the backup; the fallback of an update does so from the first step, and the operator's command across a schema change waits. The reason is a trial that fails. The older slot's recover unit would restore the backup and set the newer database aside (ADR-0056 §2.4). If that trial were then not confirmed, the newer slot would boot again, find a database older than its code, and migrate it forward: it would run on the state of the backup, and everything written since the first update would lie in the set-aside file only, without a word. An update's trial has no such case, because there the unconfirmed trial is the one that migrated and the fallback restores. Until then an update that raises the schema head has no way back by command once it is confirmed, only a newer bundle, and `activate` says so before it arms such an update.

What is missing is the reverse of the restore: when a trial that restored is not confirmed, the slot that boots next puts the set-aside database back before its migration unit runs. The journal's `restore` entry names what was used and what was set aside (ADR-0056 §2.4), so nothing has to be searched. It is an entry point of the migration module and a change of the `migration-journal` contract, package AB6 (§5.8), and the refusal falls with it. A rollback to a slot with the same schema head touches no database and is in this step. A slot that holds today's system (§5.6) is no target of a rollback: nothing there could confirm a trial, and the way back to it is the conversion tool's.

**ADR-0056 is corrected** where it speaks of a count of boot attempts (its fact note of 2026-12-22, §2.11, §6.3): there is one attempt, and what ends it is §5.5.

### 5.5 Confirmation and fallback

**The local acceptance** is run by units of the trial slot and needs no network. Two limits count from the moment the local file systems are settled (`local-fs.target`): `data` is mounted, or its mount has failed or timed out. A check of `data` that takes long, after a power cut for one, therefore ends no trial: the boot waits for it (§5.2), and the limits start behind it. A third, outer limit of one hour from the start of the kernel ends a trial whose check never ends.

1. **Recording again, within 120 s,** or within the Recorder's own wait plus 60 s where its configuration makes that longer: every Recorder that recorded before the reboot records again by the one definition of `deploy/native/recorder_check.py` (the unit active, its binary from this slot, a segment promoted after the boot); a Recorder that stood by with a reason keeps that reason.
2. **Everything else, within 600 s:** `data` and identity mounted, from the medium the root lies on; the recover and the migration unit succeeded; the database at the image's schema head; `silvasonic.target` active and no unit of the release failed; the kernel offers the memory controller ([ADR-0020](0020-resource-limits-qos.md)); `GET /api/v1/health` answers on the loopback address; the Gateway answers.

The commit runs when both have passed. The limits are part of the image: a release whose migration takes longer ships a longer second limit, and the slot under trial enforces its own. The migration unit has no time limit of its own at boot (`silvasonic-database-migrate.service`); the 960 s of the installer's transient unit (`install.py:6037-6038`) do not apply to an image.

**If the confirmation does not come.** A check that fails ends the trial at once with a plain reboot, and the firmware boots `[all]`, the old slot [F]. Two triggers in the trial slot are independent of each other: the confirming unit's own failure or timeout, and a separate timer that reboots at the second limit, and at the outer one, unless the confirmation is marked in `/run` (A-22). If the reboot hangs, the reboot watchdog ends it.

| Phase | Mechanism | Where it is set | What it ends | In the first step |
| --- | --- | --- | --- | --- |
| Bootloader | `BOOT_WATCHDOG_TIMEOUT` [F]; unset today [S] | the bootloader's configuration in the EEPROM | a firmware that cannot load the files of the trial slot | the owner's question (§5.9, 3). Until then step 6 hashes the boot partition right before it arms |
| Kernel | `kernel_watchdog_timeout` in `config.txt`, until the operating system services the watchdog [F] | the slot's boot partition | a kernel that hangs, also while it waits for a root that never appears | yes. The value is fixed in step 8 of §5.6 (A-12), at most the hardware's limit of about 15 s [F] |
| Operating system | systemd's runtime watchdog, 1 min, and reboot watchdog, 2 min, as today [S] | the image | a user space that hangs, a reboot that hangs | yes, with today's values |

Above the three stands the deadline, for a system in which everything is alive and a unit has failed.

| In the trial | Ended by | After at most | The station then |
| --- | --- | --- | --- |
| The kernel hangs | the kernel watchdog | its timeout | boots the old slot. No migration ran, the recover unit does nothing |
| The kernel panics | `panic=10` and the reboot it causes [F] | 10 s | the same |
| The migration fails | the failed migration unit, through check 2 | the time it took to fail | boots the old slot; the Recorder recorded during the trial. The recover unit does nothing if the migration did not commit, and restores if it did ([ADR-0056 §2.4](0056-station-state-layout-for-ab-updates.md)) |
| A Recorder is silent | check 1 | 120 s | boots the old slot and records there: about three minutes without recording with both boots (A-13) |
| The power is cut | the firmware: the flag is gone [F] | — | boots the old slot when power returns; in the middle of a migration the journal decides (ADR-0056 §2.3, §2.4) |
| User space hangs | the runtime watchdog | 1 min | boots the old slot |
| The confirmation never comes | the timer | 600 s | boots the old slot |
| `data` does not mount | the confirming unit, which finds a trial in the device tree and no `data`: the boot goes on because `data` and every bind are wanted and not required (§5.2, §5.4) | the device timeout, 30 s, and the unit's start | boots the old slot, with the same fault (§5.2) |

**On the older slot** the guard writes the fallback and its reason to the log. Then the recover unit of ADR-0056 §2.4 runs, as at every boot, before the migration unit and before any database client: a database newer than this slot's code, and the journal's candidate, are restored, and the newer database is set aside; anything else is refused, the database clients stay down and the Recorder records. What the services of the trial slot wrote into the data root before the fallback is read by the older release under the tolerant-reading rule of [ADR-0042 §2.7](0042-native-units-rust-first.md), as after a tarball rollback today. The rows the database took in during the trial are in the set-aside file only (ADR-0056 §2.5).

**Not covered, and said here:** a trial image in which both triggers are missing or broken and which neither hangs nor confirms stays up, unconfirmed, until its next reset, which returns the old slot. The switcher refuses to arm a slot whose root lacks the two units, and a case in the VM shows the state.

### 5.6 Converting the running station

The station records today from one ext4 file system that fills its disk, on an MBR table [S]. **The owner decided on 2026-12-22: it is converted on its own SSD. No card is inserted and nobody stands at the device,** for the conversion or for a rehearsal. A second medium, a system on a card and flashing over USB are therefore not methods any more. The USB cable is what a person uses if the station does not come back (`scripts/flash_station.py:14-17` describes how the board shows its SSD to a workstation as a USB disk).

**How the file system shrinks.** A mounted ext4 cannot be made smaller, and today's root is the file system that gives up 25.5 GiB. Two ways need no second medium and nobody at the device:

| | **A. In the initramfs of today's system,** at one reboot, before the root is mounted | **B. From a small system in memory,** entered by a soft reboot (`systemctl soft-reboot` into `/run/nextroot`) |
| --- | --- | --- |
| What holds the root busy | nothing: it is not mounted yet | every process of today's system and the swap file on a loop device [S]. A soft reboot ends all processes and runs the service manager again from the new root; that the old root is free afterwards is A-25. `e2fsck` refuses a device that is in use, so a root that stayed busy means that nothing is changed |
| Memory | the initramfs, 16.5 MB today [S], and two programs | a root in memory with the service manager, NetworkManager, the Wi-Fi firmware, the SSH server and `e2fsprogs`, copied from today's own files: some hundred MiB (A-26) |
| The hardware watchdog | nothing arms it and nobody feeds it: neither the bootloader nor `config.txt` has a watchdog line [S]. A hang lasts until a person cycles the power | the service manager goes on feeding it, with the limit of 1 min [S]. A user space that hangs is reset, and the plain boot that follows is today's system |
| The operator's view | none: an initramfs has no network. The station is silent until it is back | SSH into the memory system, with the Wi-Fi profile and the host keys of today: the output of the check, the progress, a stop before the shrink |
| A power cut or a hang during the check | today's system boots, nothing changed | the same |
| A power cut during `resize2fs` | the file system can be damaged (below) | the same |
| What changes on the boot partition | the initramfs today's system boots from is rebuilt, or a second one is chosen for one boot: a write among the files the station needs to boot | nothing |
| Rehearsal on the station | none short of doing it | a dry run: enter the memory system, see that it can be reached and that the SSD is free, check the file system read-only, reboot. Nothing is written |
| What the VM can prove | the script; not that the firmware loads the changed initramfs | everything but the board's Wi-Fi in the memory system: a soft reboot passes no firmware and no boot loader |

**Recommended: B.** It can be tried on the station without a write, it leaves the boot files alone, the operator sees it, and a hang ends by itself. Its unknowns, A-25 and A-26, fail without damage: a busy root or a memory system that cannot be reached ends in a reboot of today's system. A is what is built if A-25 fails in the VM. Not followed: a rescue system from the network, because the boot order has no network entry [S] and the bootloader's configuration is the one thing no step should touch (§5.9, 3).

**The table becomes a GPT.** Six partitions fit an MBR only as two primary and four logical ones, and it could stay that way: adding entries leaves the two that exist untouched. Against it: both sources that built the firmware's A/B used a GPT, and [F] says nothing about a logical partition as a boot partition; an MBR has no partition labels, so a root would be named by the disk's identifier, which differs per station, in a command line written on the device, the known way to brick one [F]; and a station flashed fresh would differ from the first one, or leave the documented path with it. The conversion is made safe instead, in two steps of their own:

- **Step 4 frees today's system from the MBR.** Its kernel command line names the root by the MBR's identifier [S], which a GPT does not have. The root is named by the file system's UUID instead, which both tables leave alone (A-33), and a plain reboot proves it while the table is still the old one.
- **Step 5 writes the GPT in an order in which one sector decides.** First the backup table at the end of the disk, in room the shrink has freed; then the entries and the header behind sector 0; last sector 0 itself, the protective MBR. Until that last write the disk is an MBR disk with some unused sectors written, after it a GPT disk, and both tables put the two partitions where they are (A-27). They keep their numbers, 1 and 2, which is why `data` is partition 2 (§5.2).

**Today's system is the first slot until the second has passed.** Its boot files are copied to `boot-a`, and `autoboot.txt` names partition 3 as the committed one: slot A is today's kernel with the old tree on `data` as its root. The image goes into slot B and is tried from there. A trial that fails ends in today's system, which was not changed. The first trial changes the operating system and nothing else: the station is first updated, on the tarball path, to the release the image holds, and its user gets the number 450 (step 2), so both systems run one release on one database and own the data root alike. On `data`, `silvasonic` and `identity` are links to where the two directories lie in the old tree until today's system is retired (A-32), so no file of today's system moves before.

| # | Step | Recording stops for | A power cut here leaves | The way back |
| --- | --- | --- | --- | --- |
| 0 | **Prepare,** while the station records. Update it on the tarball path to the release of the image (with P3 and P6b). Read it: the used blocks behind the new end; every file that names the MBR's identifier; the station user, its number, its sessions, and whether another account has 450 (A-31); the memory; every user's cron table, changed package files, the state of `rpi-connect` and of the network helper, the interface the Wi-Fi profile names (A-20). Take the copies (below). Time a read-only check of the mounted file system | the update's Recorder restart, 0.24 s per microphone (fact note of 2026-12-18) | nothing changed | — |
| 1 | **Dry run of the memory system:** build it in memory, soft reboot, see that it answers over SSH with the pinned host keys, that the SSD is free and that a read-only check passes; plain reboot | the session, measured here; expected 3 to 5 min (A-16) | today's system boots | nothing to undo |
| 2 | **The number.** The station user and its group become 450 ([ADR-0056 §2.6](0056-station-state-layout-for-ab-updates.md): this is the reflash until which the first station kept its own number). The station's units are stopped, the step runs detached from the operator's session, and what the old number owned changes its owner. `network-helper/` stays root's with its mode (ADR-0056 §2.2) | 1 to 2 min, estimated; measured in the VM | files of both numbers; today's system boots, the step is run again and completes | the same step with the old number |
| 3 | **The shrink.** Thin the tail (below). Enter the memory system; `e2fsck -f`; `resize2fs` to the new size; `e2fsck -f`; plain reboot. The table is not touched: the file system is then smaller than its partition | expected 5 to 15 min (A-16); measured beforehand (below) | before `resize2fs`: nothing changed. During it: a file system that can be damaged (below). After it: today's system on a smaller file system | none needed. A mounted ext4 can be grown back |
| 4 | **Leave the MBR's identifier.** `cmdline.txt` on partition 1 names the root by UUID, written in place (below); the lines of `/etc/fstab` and every other file step 0 found likewise. A plain reboot proves it | one reboot, about 20 s (A-13) | the old line or the new one; each names the root (A-30) | write the saved `cmdline.txt` and `fstab` back |
| 5 | **The GPT,** in the order above. Entries 3 to 6 are created in the freed room and `boot-a` is formatted. A plain reboot proves that the firmware boots a GPT from this SSD (A-1) | one reboot | an MBR disk before the last write, a GPT disk after it; today's system boots from both | clear both copies of the GPT, at the start and at the end of the disk, and write the saved sector 0 back |
| 6 | **Today's system becomes slot A.** Its boot files are copied to `boot-a` and compared. Partition 3 is booted once by its number, without `autoboot.txt` (A-28). Then `autoboot.txt` is written to partition 1, with `[all]` 3 and `[tryboot]` 4, and a plain reboot proves that the firmware follows it | two reboots | without the file, partition 1 boots as today [S]; with it, partition 3, the same system | delete `autoboot.txt` |
| 7 | **The image as the second slot,** while the station records: the bundle's signature; both images into `boot-b` and `root-b` at the I/O weight of §5.4, read back; the `machine-id`; on `data` the two links, `host/` with the copies of §5.3, each owned by the account's number in the image, and `update/` with a state that names slot A as today's system | nothing | as steps 2 to 5 of §5.4 | remove the links and the new directories; the slot is unused |
| 8 | **The firmware on this SSD:** trials that are not meant to be confirmed (§5.7). Each ends in today's system | per trial two boots and the time to its end, three minutes at most; about five trials | today's system boots [F] | none needed |
| 9 | **The trial that counts.** Slot B is written again from the bundle and compared; `activate`; the acceptance of §5.5; the commit, `[all]` 4 | one boot; recording again within the first limit | as steps 6 to 10 of §5.4: before the commit, today's system | by one command of the tool: `autoboot.txt` back to `[all]` 3. Today's system is untouched |
| 10 | **The first update,** from a local file: a second build into slot A, its trial, its commit. The copy of today's boot files in `boot-a` is overwritten; the originals on partition 1 stay | one boot | §5.4 | to slot B by the rollback of §5.4. To today's system: delete `autoboot.txt`, and partition 1 boots it |
| 11 | **Retire today's system,** by renames only, after step 10 has passed. On `data`: the data root changes places with its link and is `silvasonic/`; `etc/silvasonic` likewise and is `identity/`, without what §5.3 does not carry, the state of the cut-over; that and the rest of the old tree go to `legacy-root/`, the recordings of 5 December to `kept/`. On partition 1: everything but `autoboot.txt` goes to `legacy-boot/`. From here on today's system does not boot | nothing | each rename happened or did not; the step is run again | rename and move everything back, then as step 10 |
| 12 | **Only by the owner's command:** remove `legacy-root/` and `legacy-boot/`. The recordings of 5 December stay in `kept/` until the owner decides on them | nothing | — | none after it |

Every step but 11 and 12 ends in today's system or, from step 9 on, in a slot that passed its acceptance, and in a station that records. The conversion can stop after any step, for a day or for a month.

**What today's system needs to boot, file by file,** and what the conversion does to it. Sector 0, and after step 5 the GPT's header and entries: written once, in step 5. On partition 1 `config.txt`, `cmdline.txt`, both kernels (`kernel_2712.img`, `kernel8.img`), both initramfs files and the device trees [S]: `cmdline.txt` is written once, in step 4; `autoboot.txt` is added in step 6; nothing else on partition 1 is written, and nothing is moved before step 11, which moves everything. On the root `/etc/fstab`: written once, in step 4. Each of them is saved outside the station before step 1.

**`cmdline.txt` is written in place.** It is 153 bytes in one sector [S] and grows by some twenty. The data sector is written first, then the directory entry with the new length. `root=` stands where it stood, before the end of the old length, so the line a power cut between the two writes leaves is cut in its last word, the Wi-Fi country, and still names the root (A-30).

**Copies outside the station before step 1,** each compared with its source by SHA-256: the database, taken as a backup and not as a copy of an open file; identity, with its credentials (`/etc/silvasonic/**`); the configuration of the data root; the Wi-Fi profile, the SSH host keys and the operator's key; the first MiB of the disk with sector 0, and the table as text; all of partition 1; `/etc/fstab`; the recordings of 5 December, 5.7 GiB [S]. The recordings of the ring buffer are not copied: the owner allowed their loss on this test station.

**How large the shrink is, and the thinning.** The file system gives up its last 25.5 GiB, 2.7 % of it. `resize2fs` has to move every used block from there, and the time it moves blocks is the time in which a power cut can damage the file system. Step 0 counts those blocks from the block bitmaps. Right before the session of step 3 the tool lists the files with an extent behind the new end and removes the recordings among them through the Janitor's own removal (`services/processor/src/silvasonic/processor/janitor.py`, A-29), so that no row points at a missing file. At an even fill that is about 18 GiB, a little more than half a day of recording (A-16). The recordings of 5 December are never removed: where they lie in the tail, `resize2fs` moves them. What is left to move is what was written in the minutes between and files of the old system; the session does not start above 2 GiB. Lowering the Janitor's limits beforehand does not help: it removes the oldest recordings wherever they lie, and the shrink needs the tail.

**A power cut during `resize2fs`** is the one case of this conversion whose worst outcome is a station that needs a person. The move is not journalled as a whole: what the check at the next boot finds (`fsck.repair=yes` [S]) it repairs, or it does not, and today's system lies on the same file system. Then the SSD is reflashed over USB and the station is set up again from the copies; the ring buffer is lost, the recordings of 5 December are not. What bounds it: a forced check before, so no known damage goes in; few blocks, so the window is minutes; and the copies.

**The downtime is measured before, twice.** In the VM, on a disk image of the station's size and table, with an ext4 made with the options step 0 read, filled to the station's number of files and its fill with extents that hold no data, and with a tail as full as step 0 counted: the session of step 3 runs there, is killed in each of its phases, and is timed. On the station: the read-only check of step 0 and the dry run of step 1. The VM's processor and disk are not the board's, so the VM's figures are scaled by the ratio of the two read-only checks. The operator's rule is fixed with them: a session silent for three times its scaled figure has failed.

**If the station does not come back.** There is no medium in the device to boot from and no way in from outside: the memory system is reached over the network only while it runs, and a board that does not boot is silent. The fleet's silence alarm tells a person ([ADR-0047](0047-fleet-stage-1-status-reports.md)). That person first cycles the power: until step 3 and after any failed trial this boots today's system. If that does not help, the board is put into its USB mode and the SSD is repaired from a workstation, without a reflash wherever one file or one sector is the cause:

| What failed | The repair, at a workstation | What makes it rare |
| --- | --- | --- |
| Step 3: the file system was damaged by a power cut during the move | check it there; if it cannot be repaired, flash the stock system and restore the copies | minutes of exposure after the thinning |
| Step 4: the new command line does not find the root | write the saved `cmdline.txt` back | the line is made from what the file system reports and read back; the same code changed the VM's disk |
| Step 5: the firmware does not boot a GPT from this SSD (A-1) | clear the GPT, write the saved sector 0 back | [F]: both published set-ups used a GPT on this board family |
| Step 6: the firmware does not follow `autoboot.txt` to partition 3 | delete the file | the mechanism [F] documents; partition 3 was booted once by its number before the file was written |
| After step 9: a confirmed slot that fails later | change `autoboot.txt` back | the acceptance; this is the residual risk of every A/B station, since the firmware has no way back after a commit [F] |

No failure of a trial needs a person: a trial that hangs, panics or is not confirmed ends in today's system (§5.5).

**The Janitor afterwards.** The writable space is 25.5 GiB smaller; 70 % of it are about 599 GiB, and the station held 616 GiB before the thinning [S]. The thinning removed about as much as the difference, and the Janitor removes the rest by itself (A-14).

### 5.7 Proof before the station

Three tiers: unit tests; the **station VM** with a stand-in boot loader; the **station's own SSD**, with today's system as the committed boot. There is no card and no second board.

**The VM** is the station VM of ROADMAP Stage 2b (3), which does not exist yet. It boots the image, built for the VM's architecture from the same lists, with a boot loader that stands outside the guest and follows the firmware's rules: it reads the table of the disk image, an MBR or a GPT, and `autoboot.txt`; it takes `[tryboot]` once when the guest asked for a trial and `[all]` after every other exit of the guest; and it tells the guest which partition it booted. A timer on the host stands in for the kernel watchdog, and a power cut is the guest killed (A-21). The stand-in differs from the firmware in how the flag is set and in nothing a case below depends on; what it cannot show is the firmware itself. For the conversion the VM also boots a stand-in for today's system: Debian 13 with the bundle put there by the installer, on a disk with the station's table, booted through an initramfs by the MBR's identifier as the station is [S].

**The firmware is rehearsed on the SSD itself,** in step 8 of §5.6, between today's system as slot A and the image in slot B. The owner's decision leaves no other place, and it has four limits. (1) Every trial is a gap in the recording, of three minutes at most. (2) The bootloader's configuration is not changed (§5.9, 3). (3) Nobody is at the device, so the pulled plug is not shown on the board: the VM shows the power cut, [F] states the firmware's part of it, and a watchdog reset during a trial is the nearest the board shows. (4) Nothing shows the firmware beforehand. Steps 5 and 6 are the first time this bootloader boots a GPT and follows an `autoboot.txt`, and the image's first boot on the board is the first trial of step 8. That trial is run as soon as step 6 is done and an image exists, also an image without a release in it: it is not meant to be confirmed, and it is the first evidence for A-4. The trials of step 8:

- **plain:** the trial boots, the device tree shows the trial and the partition, the command line is the one of slot B; the Recorder's unit is masked in the slot's copy, so the acceptance fails and the first limit ends it;
- **held:** the confirmation is withheld by a marker; the operator signs in to the trial slot over the network, with the Wi-Fi profile, the country, the host keys and the login of §5.3, runs the station's acceptance check there (`accept_station.py`, with its resource check), and the second limit ends it;
- **a root that never appears:** the slot's command line names a root that does not exist, and the kernel watchdog ends it (A-12);
- **a panic** in the trial slot, ended by `panic=10`;
- **the control:** a plain reboot does not enter the trial [F].

The faults are written into slot B's copy by the tool. Before step 9 the slot is written again from the bundle and compared with its manifest.

**Can the firmware be shown the trial without a GPT?** In part. An MBR has two free primary entries [S], enough for one boot partition and one root, so `autoboot.txt`, the single trial, the device tree and the watchdogs could be shown on today's table, with a way back of one file and two entries. It would need a command line of its own, because the image names its root by a GPT label, and so a build that no station gets. And it would leave the unknown of step 5 where it is: whether the firmware boots a GPT from this SSD. It is not planned. It is the first thing to do if the owner wants the trial seen before the table changes.

| # | Case | VM | On the SSD | Seen to fail by |
| --- | --- | --- | --- | --- |
| 1 | The image boots read-only: no failed unit, no `Read-only file system` line. The kernel offers the memory controller, and the resource check of the acceptance passes. The root holds no record of the installer, nothing below `/etc/silvasonic` and `/var/lib/silvasonic`, and the enablement links; every account of §5.3 has its fixed number | yes | steps 8 and 9 | a unit that writes into `/etc`; the clean-up of the build skipped; in the VM, whose kernel has the controller on by itself, `cgroup_disable=memory` put into a command line; on the SSD the plain trial of step 8, whose masked unit is a failed unit |
| 2 | Every row of §5.3 survives a slot switch; both slots sign in with one login and report one station identifier (ADR-0056 §6.3) | yes | the held trial of step 8: Wi-Fi profile and country, host keys, the login | one bind line taken out |
| 3 | An update from a local file: steps 1 to 10 of §5.4, the older set-aside databases gone | yes | step 10 | the commit taken out: the next boot is the old slot |
| 4 | The power is cut at each of the steps 2 to 10 of §5.4 | yes, by a kill at each write | — | the state of step 2 not written: a half-written slot can be armed |
| 5 | The cases of [ADR-0056 §6.3](0056-station-state-layout-for-ab-updates.md): the trial never reaches its target; its acceptance fails after the migration; the power is cut in the migration; the journal's backup is missing | yes | — | the recover unit or the journal's write taken out, as ADR-0056 §6.3 asks |
| 6 | Every row of §5.5's second table | yes, the firmware's resets by the stand-in | step 8: a root that never appears, a panic, an acceptance that fails, a confirmation that never comes | the kernel watchdog's line taken out, in the VM: the guest hangs until the host ends it. The timer taken out: the trial stays up |
| 7 | A bundle without a signature, with a foreign one, with a changed image: refused, nothing written | yes | — | the check skipped |
| 8 | `autoboot.txt`: both contents; missing; garbage; a boot from the partition walk; the block-level difference of one commit | yes | — | the guard taken out |
| 9 | The firmware as [F] describes it: a GPT with `autoboot.txt` on its first partition boots the slot it names; `reboot '0 tryboot'` boots the other one once; the device tree shows it; the command line follows the boot partition | — | steps 5, 6, 8 and 9 | two controls: a plain `reboot` does not enter the trial [F], and a reset after the commit of step 9 stays on the new slot |
| 10 | `data` mounts late, after a check that takes minutes: the SSH server, NetworkManager, the journal's flush, Caddy, the guard and the station's units all start after it, and a trial is not ended by the wait. `data` does not mount: the boot goes on after the device timeout, nothing records, nothing is written elsewhere, and a trial ends in the old slot. The units generated from the image's `fstab` have `data` and every bind among what `local-fs.target` wants, not requires, and ordered before it | yes | — | one `RequiresMountsFor=` line taken out; `nofail` taken out of one bind: the boot ends in the emergency shell; `x-systemd.before=` taken out: the SSH server starts without its keys |
| 11 | The Recorder's start and the gap of a reboot on this layout, over ten boots; its start chain names no unit of the switcher (ADR-0056, P3) | yes | the gaps of steps 4 to 9, measured | the guard ordered before the Recorder: the check of the chain names it |
| 12 | The conversion, steps 1 to 11 of §5.6, on a disk image shaped like the station's (MBR, two partitions, 70 % full, the tail as full as the station's), with a kill in every step and in every phase of the shrink, the way back from every step, and the downtime measured | yes | it is the conversion | the saved sector 0 withheld: the way back from step 5 fails. The thinning skipped: the session refuses to start. The root left busy: `e2fsck` refuses and nothing is changed |
| 13 | A rollback to a slot with the same schema head: confirmed; and made to fail: the newer slot boots again and its database is byte for byte what it was. A rollback to a slot with a lower schema head, and one to today's system as slot A: refused, nothing changed | yes | — | the refusal taken out, with a marked row written before the rollback and a fault in the older slot's acceptance: the row is gone from the live database |

No step of §5.6 is run on the station before the part of case 12 that covers it has been green and has been seen to fail once, and step 9 is not run before every case of the VM has.

### 5.8 The packages

"Box" is the station in a box (`tests/box/`), "VM" is the tier of §5.7, "SSD" the steps of §5.6 on the station. The profile is the one AGENTS.md §9 gives.

| # | Package | Files | Proves | Tier | Profile | Depends on |
| --- | --- | --- | --- | --- | --- | --- |
| P3 | **User, directories, mounts** (ADR-0056 §6.1, unchanged) | as there | as there; its slot proofs are cases 2, 10 and 11 | unit, box, VM | default | P2, merged |
| P6b | **The workers' memory class at boot:** the second half of ADR-0056's P6 | `deploy/native/stage2/systemd/` (the oneshot), `deploy/native/ram_dropin.py`, `deploy/native/install.py` (its reads of `<root>/proc/meminfo` and its rendering of `20-silvasonic-ram.conf` go, the oneshot is registered), `scripts/build_release.py` | both classes get their limits at boot; without the oneshot a worker runs with the 4 GB values; `install.py --root` installs into a root without `proc/meminfo` and writes no `20-silvasonic-ram.conf` | unit, box, VM | default | P3 (the same files) |
| AB1 | **The image build** | `scripts/build_image.py`, `deploy/image/**` (package list and lock, `fstab`, `config.txt`, the two command lines, the image's own files), a recipe for the VM's image, a manual workflow on an arm64 runner for the board's (§5.3) | cases 1 and 2; a build that differs from the lock fails; both images within their partitions; fixed account numbers; no installer record, no key and no entry below `/etc/silvasonic` and `/var/lib/silvasonic` in the root; the enablement links in the root; `data` and every bind wanted, not required, and ordered before `local-fs.target` (the generator run on the image's `fstab`) | unit, VM, SSD (the first trial of step 8) | default | none to merge. The image the cases run on needs what is not AB1's: P3 and P6b in the bundle (`install.py --root` refuses a root without `proc/meminfo` until P6b), and AB2's line |
| AB2 | **Slot bundle and switcher** | `deploy/slot/**` (the tool, guard, confirmation, timer, laid out as the paths they have in a root), `contracts/slot-bundle/`, `packages/core/src/silvasonic/core/schemas/`, `scripts/export_contracts.py`, `scripts/build_slot_bundle.py`; and one line in AB1's list of trees that go into the root, which is how the switcher gets into `root.img`: AB2 owns that line and adds it as its last commit | cases 3, 4, 7, 8 and 13; the guard's decision table, with a slot A that is today's system; the commit changes one sector | unit (fabricated trees, a fake boot backend, a kill hook at every write), VM | `deep`: a contract; it decides which code may come onto a station and which system boots | none to build and to pass its unit tier; AB1 merged for the line that puts it into the image |
| AB3 | **Station VM, stand-in boot loader, the slot rehearsal** | `tests/vm/**`, `packages/test-utils/src/silvasonic/test_utils/station_vm/` (the stand-in reads an MBR and a GPT; a guest shaped like today's station), the tier's entry in `pyproject.toml`, a recipe; its workflow after the first green run | the cases of §5.7 marked VM, each with its seeded fault; the slot proofs of ADR-0056's P1 and P3. Case 12 is AB4a's and AB4b's and runs on this rig | VM | default: tests only, but every slot proof stands on this rig, and a rig that passes wrongly would not show | the rig: none. The cases: AB1, AB2 |
| AB4a | **Shrink and table:** steps 0 to 5 of §5.6 | `deploy/convert/**` (the reading, the copies, the memory system, the number, the thinning, the shrink, the command line, the GPT, each with its way back), a runbook under `docs/deployment/` | case 12 for steps 1 to 5, with a kill in every phase and the way back from every step; one table on the disk after the way back from step 5; `network-helper/` still root's after step 2; the downtime of step 3 on a disk of the station's layout | unit, VM, SSD | `deep`: it shrinks the file system that holds a station's recordings and rewrites its partition table | the rig of AB3 for its VM tier. No image |
| AB4b | **Today's system as slot A, the first trial, retiring:** steps 6 to 12 | `deploy/convert/**`, the runbook | case 12 for steps 6 to 11; the seeded trials of step 8 in the VM; the way back to today's system after step 9, after step 10 and after step 11 | unit, VM, SSD | `deep`: it decides which system the station boots and moves the old system away | AB4a (the same files), AB1, AB2, the rig of AB3 |
| AB5 | **Acceptance on an image station** | `deploy/native/accept_station.py`, `deploy/native/README.md` | the acceptance passes on an image station and unchanged on a tarball station; the confirmation and the acceptance use one definition of "recording again" | unit, box, VM | default | P6b (the same files), AB2 |

**In series:** `deploy/native/**` and `scripts/build_release.py` carry P3, then P6b, then AB5. `deploy/convert/**` carries AB4a, then AB4b. AB1, AB2 and AB3 touch files of their own and run beside both; AB1 and AB3 each add one recipe, and the second to merge rebases over the first. The image the cases run on is one more step in series, after the lanes: AB1 merged, P3 and P6b in the bundle it installs, AB2's line added. Nothing else puts the switcher into a root, and no case from 3 on can run before it.

**Which of ADR-0056's P4 to P7 come first.** P3 is not among them and comes first, whole: without its mount dependencies a unit starts before its bind and the Recorder gets a data root it cannot write.

| Package | Decision | Why, and the condition |
| --- | --- | --- |
| P4, identity and the fresh station | waits | The converted station brings its identity; the commands of P4 are needed before a station is flashed fresh. Its marker for the network helper is needed first only if the helper is on today (A-19): a read-only image cannot hold a link that one station has and another has not. Its retirement of the Wi-Fi watchdog is not anticipated: the image build carries the watchdog (§5.3) |
| P5, manifest 1.2.0 | waits | The image build uses `install.py --root`; it reads the manifest's host part once that exists (ADR-0056 §2.9) |
| P6, links through `current` | waits, and no image needs it | The links are for the tarball path (ADR-0056 §2.7) |
| P6, the memory class at boot | **first,** as P6b | `install.py --root` reads `<root>/proc/meminfo` and refuses without it (`install.py:3360-3371`); a class rendered at the build would be the build machine's. The station runs the larger class (`deploy/native/README.md`, the memory readings) |
| P7, models by content | waits, on one condition | The switcher refuses a bundle whose models are not on `data` at their pinned hashes (§5.4, step 1). P7 comes before the first update that changes a model |

**After the first step: AB6, the reverse of a trial's restore** (§5.4). Files: `packages/core/src/silvasonic/core/database/`, `contracts/migration-journal/` and its model, an image-only unit under `deploy/slot/`. It proves case 13 with the refusal gone: after a rollback trial across a schema change that is not confirmed, the newer slot runs on the database it had, and the journal says what happened. Tiers: unit, integration, VM. Profile `deep`: a contract, and it restores stored data. It depends on AB2 and AB3 and is not on the path to 31 December; until it is merged the switcher refuses that rollback (§5.9, 4).

**The critical path.** Three packages of this size, P1, the station in a box and P2, were merged by 2026-12-22, four days after ADR-0056 was accepted. A package with its reviews is therefore counted as one and a half to two and a half days. Five lanes run side by side on the first three days, one more than those four days have shown.

| Days | Builders | At the station, which records between the steps |
| --- | --- | --- |
| 23 to 25 December | P3, then P6b; AB1; AB2; the rig of AB3; AB4a | on the 25th step 0: the reading and the copies |
| 26 December | the image the cases run on (the release with P3 and P6b, the switcher's tree); AB4a's part of case 12 in the VM, with the downtime; AB5; AB4b begins | the station is updated to the release of the image, on the tarball path |
| 27 December | AB4b; the cases of AB3 green and each seen to fail | steps 1 to 3: the dry run, the number, the shrink |
| 28 December | AB4b's part of case 12 in the VM; fixes | steps 4 to 6: the command line, the GPT, slot A; then step 7 with whatever image exists and the first trial of step 8 (A-4) |
| 29 December | fixes | steps 7 to 9: the image the cases ran on, the firmware's trials, the trial that counts |
| 30 December | — | one night on slot B; step 10, the first update, from a signed bundle of a second build |
| 31 December | — | reserve. Only a way back is started |

The longest chain takes seven and a half days, to 30 December: AB2 two and a half, AB4b with its part of case 12 three, the trial that counts one, the night and the first update one. Nine days are left, so the reserve is one day, the last of the year. The estimate is counted from three packages and is not a measurement.

**Whether the date holds.** It is tighter than the plan it replaces. The day the card's rehearsal took is free, and the conversion, which was one package, is two `deep` ones. The date holds if each of the three `deep` packages (AB2, AB4a, AB4b) is merged within two and a half days of its start. At three and a half days each, which a fourth review round costs, the trial that counts falls on **2 January 2027** and the first update on 3 January, with every proof in place. What the new way gives in return: a slip costs no recording and leaves no half-converted station. Steps 1 to 6 each end in today's system recording, and the station can enter the year after any of them.

**What gives way first** is the first update, step 10: it moves into January, and the station enters the year on slot B, confirmed, with today's system as the way back. The second is the read-only root (§5.3): the root is mounted `rw` and everything else stays. The third is P6b: the image is built for the station's memory class by a flag, and P6b follows in January. Never dropped: the signature, every case of the VM, the firmware's trials of step 8, the copies outside the station, the way back from every step. If that is not enough, step 9 moves into January and the station enters the year on today's system, shrunk and on its GPT, on the tarball path, which P1 and P2 made safe against a power cut; no part of this plan is worth a station that does not record on 1 January.

**The last day.** Steps 1 to 6 may run on any day, in January as well: each ends in today's system. Whether steps 3 to 6 wait for a day on which a person could reach the device is the owner's (§5.9, 1). The trial that counts, step 9, is not started after 30 December: one night on the new slot should lie before the year begins. On 31 December only a way back is started.

### 5.9 Open questions for the owner

Not decided here. Each has its options, a recommendation and what the recommendation costs.

**Answered since the first version of this section.** How the station is converted, and with whose hands: on its own SSD, without a card and with nobody at the device (owner, 2026-12-22; §5.6). What gives way until 31 December: A/B comes first; the removal of the old container parts goes on beside it, outside `deploy/native/**`, and everything else moves behind A/B (owner, 2026-12-22; [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)).

1. **A person within reach.** The conversion needs nobody at the device unless a step fails in one of the ways the table of §5.6 names. Then nothing but a person with a USB cable and a workstation brings the station back.
    * *Options:* (a) steps 3 to 6 run only on days on which such a person could be at the device within a day. (b) They run on the planned days, whoever is near; a failure then means a silent station until somebody gets there.
    * *Recommended: (a).* *Cost:* the dates of §5.8 hang on a person's days as well as on the builders'. (b) costs nothing if nothing fails, and days without recording if step 3 or step 5 does.
2. **Where the first signing key lives.**
    * *Options:* (a) a key made on the owner's workstation and kept in the owner's password store, with a self-signed certificate valid for two years; each bundle is signed there by hand. (b) The offline root CA of §2.4 now, on a medium kept offline, with a first intermediate. (c) The key as a secret of the CI, so that a build signs its own bundle.
    * *Recommended: (a).* *Cost:* one key to guard, and a station that trusts it until an update brings the root CA's keyring. (b) costs a day of careful work before 31 December and a written procedure. (c) puts the key on a host that is always online, which §2.4 excludes for the root.
3. **The bootloader's own watchdog.**
    * *Options:* (a) leave `BOOT_WATCHDOG_TIMEOUT` unset in this step. (b) Set it on today's system before the conversion, with one reboot. (c) Set it once a second board has shown the value.
    * *Recommended: (a) now and (c) later.* *Cost:* a trial whose boot files the firmware cannot load leaves the station dark until its power is cycled; the switcher hashes them right before it arms. (b) changes the bootloader's configuration of the only station, which nothing can try first: a wrong value can keep the board from booting at all until a person recovers the bootloader at the device.
4. **The operator's rollback across a schema change.** Decision 2 of ADR-0056 §5 says such a rollback restores the backup. In this step the switcher refuses it, because a trial of it that fails would leave the newer slot on the restored backup (§5.4); the automatic fallback of an update restores from the first step on.
    * *Options:* (a) AB6 is built before the first update that raises the schema head. (b) That one update is accepted without a way back by command; its way out is a newer bundle. (c) AB6 before 31 December.
    * *Recommended: (a).* *Cost:* the first schema change after the conversion waits for one `deep` package. (b) costs nothing until a confirmed update turns out wrong. (c) costs the date: the plan has one day of reserve.
5. **If a day is lost.**
    * *Options:* (a) the first update, step 10, moves into January, and the station enters the year on slot B with today's system as its way back. (b) The trial that counts moves into January as well, and the station enters the year on today's system, shrunk and on its GPT. (c) Step 9 is run on 31 December.
    * *Recommended: (a), then (b); not (c).* *Cost:* under (a) the station runs on A/B at the turn of the year with one image slot, not two; under (b) it does not run on A/B on 1 January. (c) costs the night between the commit and the year.

### 5.10 Assumptions, and what was not verified

One thing was executed for this amendment: the `fstab` generator of systemd 262, on the workstation, on the bind lines of §5.2 (A-22). Nothing was run on a Raspberry Pi and no test of the repository covers this text. Every [F] is reading; every [S] is what the inventory reports. The numbers of assumptions that fell away with the card, A-15 and A-17, are not used again.

| # | Assumption | The check that settles it |
| --- | --- | --- |
| A-1 | The station's bootloader boots a GPT from this NVMe SSD and follows an `autoboot.txt` on its first partition. `image-rota` uses a GPT with this layout [F] | step 5 of §5.6 for the GPT, step 6 for the file. Nothing shows it before, and the net under both is a person with a cable |
| A-2 | The firmware accepts the basic-data type on the FAT partitions of a GPT | step 5, where partition 1 gets that type; the table `image-rota` writes, read in AB4a |
| A-3 | The root fits 12 GiB with room to grow | AB1 prints the image's size and fails above 6 GiB |
| A-4 | A root assembled from packages boots the board, and the kernel finds it by `root=PARTLABEL=` | the first trial of step 8, which ends in today's system |
| A-5 | The Raspberry Pi archive does not keep old versions of a package | a version from the station's package log is asked for, in AB1 |
| A-6 | `rpi-connect-lite` is not the operator's way into the station | step 0 of §5.6; if it is, that is settled before the conversion |
| A-7 | `iw reg set` before NetworkManager starts is enough for the board's radio, where today the kernel command line sets the country [S] | the held trial of step 8: the station joins its Wi-Fi |
| A-8 | No service derives a result from the operating system's time zone | a search of the services in AB1; the VM runs in UTC |
| A-9 | The station's memory budget holds without the swap file | the resource check of the acceptance, in the held trial of step 8 |
| A-10 | The exact text of `autoboot.txt`, with `[tryboot]` as the section of the other slot | steps 6 and 8 |
| A-11 | Overwriting a file in place with the same length changes, through the kernel's FAT driver, one data sector and the file's time stamp, and nothing else | case 8: the block-level difference of `bootsel` before and after a commit |
| A-12 | The unit and the usable range of `kernel_watchdog_timeout`, and that it is armed before the kernel starts | step 8: a root that never appears |
| A-13 | A boot on this layout takes about the 20 s of today ([ADR-0056 §1](0056-station-state-layout-for-ab-updates.md)) | case 11; the gaps of steps 4 to 9 |
| A-14 | The Janitor's rate: 50 recordings a cycle of 60 s, a recording being one 10 s segment of one or of both streams; hence 4 to 10 GiB an hour beyond what is written | the hours after the shrink show it; nothing waits for it |
| A-16 | A forced check of the station's file system takes minutes; the session of step 3 takes 5 to 15 minutes and the dry run 3 to 5; the file system is filled evenly enough that about 18 GiB lie behind the new end | step 0 counts the blocks and times a read-only check; step 1 times the dry run; the VM times the session on a disk of the same layout (§5.6) |
| A-18 | RAUC brings its own slot configuration and makes the installed slot the primary one at install | its documentation, read when RAUC is decided again |
| A-19 | The network helper is not enabled on the station today | step 0 of §5.6; if it is, P4's marker comes first |
| A-20 | The image names the network interfaces as today's system does, where the Wi-Fi profile names one | step 0 reads the profile; the held trial of step 8 |
| A-21 | The VM can boot a kernel and a command line chosen from outside, and carry a USB sound card for the real Recorder | the rig of AB3; without the sound card the box's stand-in Recorder is used (`tests/box/`) |
| A-22 | `openssl cms -verify`, a unit's `FailureAction=reboot`, a timer that counts from a target, and `nofail`, `x-systemd.before=` and `x-systemd.device-timeout=` in `fstab` behave on Debian 13 as documented. The generator's treatment of a bind was tried with systemd 262, not with Debian 13's 257, and the line of `data` was not tried at all: the generator skips a device where it runs in a sandbox | the first proofs of AB2; the generator of the image's own systemd run on the image's `fstab` in AB1; case 10 |
| A-23 | The service manager reads `/etc/machine-id` before a bind from `data` can supply it, so the file has to be in the slot | case 2: both slots report the identifier of `host/machine-id`, and the journal stays one directory |
| A-24 | A package that needs an account takes the one that exists, with its number, and creates none of its own | case 1: the numbers of the accounts of §5.3 in two images whose packages were installed in another order |
| A-25 | After a soft reboot into `/run/nextroot` nothing holds the old root, the swap file's loop device included, and the file system can be checked and made smaller | case 12 in the VM; the dry run of step 1 on the station. `e2fsck` refuses a device in use, so a failure changes nothing |
| A-26 | The memory system fits the board's memory, which is not in [S], and brings up the Wi-Fi and the SSH server with today's profile, firmware and host keys | AB4a prints its size; step 0 reads the memory; the dry run of step 1 |
| A-27 | On this SSD one sector is written whole or not at all when the power fails. The firmware and the kernel take the table sector 0 names: the MBR as long as it holds one, the GPT once it holds the protective entry | the atomic write unit the controller states, read in step 0; case 12 with a kill before and after the last write. The firmware's part cannot be shown before step 5 |
| A-28 | The reboot argument carries a partition number [F]. That `reboot 3` boots partition 3 once, without an `autoboot.txt`, and that the next boot is the default again, is not in [F] | step 6: the device tree shows which partition booted [F]. If the argument is ignored, partition 1 booted as on any day; the tool then stops, and the owner decides whether the file is written without that evidence |
| A-29 | The Janitor's removal can be called for a given list of recordings | `janitor.py`, read when AB4a is briefed; otherwise AB4a removes file and row by the same statements |
| A-30 | The FAT driver writes the data sector of a file that grows inside its cluster before the directory entry, and the Wi-Fi country is the last word of today's command line [S] | case 12: the block-level difference of partition 1 across step 4, and a kill between the two writes |
| A-31 | The station user can be given the number 450: no other account has it, and every process of that user belongs to a unit the step stops or to the operator's session | step 0 reads both; case 12 |
| A-32 | A bind whose source is a symbolic link is made on the link's target, so `silvasonic` and `identity` on `data` can be links into the old tree until step 11, and the directories can change places with their links while they are bound | case 12 |
| A-33 | Today's initramfs finds a root that is named by its file system's UUID | case 12, whose guest boots as the station does; the reboot of step 4 |

**Not read:** RAUC's documentation beyond [F]; the source of `rpi-image-gen`; the documentation of the firmware beyond [F], in particular on a boot partition named by the reboot argument and on a table that changes from MBR to GPT; `scripts/build_release.py` beyond its constants and the start of `package_release`; `install.py` beyond the lines cited here and in ADR-0056; `janitor.py` beyond the names of its functions. The size of the operating system on the station, the time a check or a shrink of its file system takes, how its file system is filled towards its end, and the board's memory size are not in [S]; the memory class is taken from `deploy/native/README.md`.
