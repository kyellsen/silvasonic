# ADR-0044: Rollout, Read-Only A/B OS Images and Pull Updates

> **Status:** Accepted 2026-12-09 • deferred until after the MVP on 2026-12-10 ([ADR-0042](0042-native-units-rust-first.md), B-12) • the deferral ended for the first station on 2026-12-22 (owner) • §5 proposed, five questions open (§5.9) • **Date:** 2026-12-09
>
> **Amended 2026-12-10 ([ADR-0042](0042-native-units-rust-first.md), B-12):** Read-only A/B OS images (RAUC + Pi 5 `tryboot`) are deferred until after the MVP to be decided again with operating experience; for the MVP, the `/opt/silvasonic/releases/<version>+<sha>/` release tarball switched via `/opt/silvasonic/current` is the station update path ([ADR-0042 §2.8](0042-native-units-rust-first.md#28-releases-installer-and-acceptance-d-9-d-10-b-1-b-8-b-10-b-12)).
>
> **Fact note 2026-12-18 ([ADR-0056](0056-station-state-layout-for-ab-updates.md), accepted):** The first native station, on the tarball path of ADR-0042 §2.8, measured a recording gap of about 17 s for a reboot and a Recorder stop of 0.24 s for an update through the installer; its operating system and its data share one file system. The early one-shot boot unit of §2.3 step 6 does not exist yet: after a rollback across a schema change the previous release's migration step exits 4 and the database clients stay down, while the Recorder records. ADR-0056 decides the state layout that the partitions of §2.1 need, and that unit for tarball releases. With it the owner confirmed the one-level bundle of §2.2 at the measured gap and placed the station's identity in a directory of the `data` partition; this ADR's decisions and its deferral are unchanged.
>
> **Amended 2026-12-22 (§5):** The owner decided on 2026-12-22 that the first station runs completely on A/B system slots before 2027-01-01. §5 designs the smallest complete A/B for that station and corrects §2.1 to §2.3 for what the firmware of the Raspberry Pi 5 does: one boot partition per slot, and one trial boot without a counter. For this step a small switcher of the repository's own stands in RAUC's place (§5.4). The update server, the channels, the staged rollout, the offline root CA, the automatic mode and the update screens of §2.4 and §2.5 stay deferred, each with its reason (§5.1). A general Linux host stays on the tarball path.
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
*   **Documents affected by the amendment of 2026-12-22:** [ADR-0056](0056-station-state-layout-for-ab-updates.md) (fact note, §2.11, §6.3), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md) (Stage 2a-AB, Stage 2b, Post-MVP), [Milestone v0.14.0](../development/milestones/milestone_0_14_0.md). These still state the deferral and change with the first package of §5.8: [ADR-0042](0042-native-units-rust-first.md) §2.8 and its tables, [VISION.md](https://github.com/kyellsen/silvasonic/blob/main/VISION.md), `docs/index.md`; [ADR-0048](0048-network-setup-wifi.md) gets the place of the network profiles from §5.3, and [ADR-0049](0049-reference-hardware-media-and-platforms.md) §2.2 its ring-buffer figures from the first image on a card.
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
| The offline root CA and its intermediates (§2.4) | waits. **The signature does not** | The switcher verifies every bundle against a keyring in the running slot, from the first update on. The first signing certificate is self-signed and short-lived; where its key lives is the owner's question (§5.9, 3). The check is X.509 already, so the root CA arrives later as a new keyring, in an update signed by the first key, without a change of format or code. |
| The modes `auto` and `notify`, the reboot window, the rule against downgrades from the network (§2.4, §2.5) | waits | They decide when a pulled update is applied. Without pulling, the operator decides: `manual` is the only mode. A bundle older than the running release is refused unless the operator asks for it. |
| The update screens and "Boot previous version" in the app (§2.5) | waits | The switcher's commands are the control. Its state file and its log are what a screen will read. |
| RAUC (§2.2) | replaced for this step | §5.4. Decided again with the update server, where its streaming and its deltas count. |
| A rollback by the operator to a slot whose schema head is below the database's version | waits; the switcher refuses it | A trial that restores an older database and is then not confirmed would leave the newer slot on that older database (§5.4). The automatic fallback of an update does not wait: it is the recover unit's case. |
| The image build in CI on a tag (§2.4) | waits | The board's image is built by a manual workflow on an arm64 runner, the VM's by a recipe on the workstation (§5.3). The pipeline on a tag is not on the critical path. |
| `BOOT_WATCHDOG_TIMEOUT` in the bootloader's configuration | the owner's (§5.9, 5) | Its only test bench is the station's own bootloader. |
| ADR-0056 P4, P5, the links of P6, P7 | wait | §5.8 says under which condition each may. |

### 5.2 The partition table

A GPT (A-1) with six partitions, the same on an NVMe SSD and on an SD card. On a flashed medium they lie in the order of their numbers. Every partition is found by its label and never by a device name, so `nvme0n1pN` and `mmcblk0pN` read alike.

| # | Label | Type | Size | File system | Mount point and options |
| --- | --- | --- | --- | --- | --- |
| 1 | `bootsel` | basic data (A-2) | 512 MiB | FAT32 | Holds `autoboot.txt` and nothing the firmware could boot. Not mounted; the switcher mounts it for one write (§5.4) |
| 2 | `boot-a` | basic data (A-2) | 512 MiB | FAT32 | Firmware files, device trees, kernel, initramfs, `config.txt` and two command-line files. Not mounted while its slot runs; written only as part of the inactive slot |
| 3 | `boot-b` | basic data (A-2) | 512 MiB | FAT32 | as `boot-a` |
| 4 | `root-a` | Linux file system | 12 GiB | ext4 | `/`, `ro,noatime` |
| 5 | `root-b` | Linux file system | 12 GiB | ext4 | as `root-a` |
| 6 | `data` | Linux file system | the rest | ext4 | `/data`, `rw,noatime,nodev,nosuid,nofail`, checked with repair before it is mounted |

- **Why six.** The firmware switches slots at partition level: a small first FAT partition with `autoboot.txt`, which is at most 512 bytes, and one FAT boot partition per slot [F]. A kernel that is not part of its slot cannot be rolled back [F].
- **Sizes.** They are fixed for the life of a medium: 25.5 GiB lie before `data`. Partition 1 keeps the 512 MiB of today's boot partition [S], so a station converted in place and a station flashed fresh have the same table by number, label and size. Only the physical order differs (§5.6), and nothing reads it (A-1). A boot partition holds 76 MiB today, with two kernels [S]. A root of 12 GiB is the upper end of §2.1; how large the operating system is without the data was not measured (A-3). On a 256 GB card the 25.5 GiB are about a tenth of the medium, where [ADR-0049 §2.2](0049-reference-hardware-media-and-platforms.md) counted 20 GB of system inside one file system; its ring-buffer figures are computed again with the first image on a card.
- **The root follows the boot partition by construction.** Both boot partitions hold the same bytes. `config.txt` chooses the kernel command line by the partition the firmware booted: `[boot_partition=2]` names `cmdline-a.txt` with `root=PARTLABEL=root-a`, `[boot_partition=3]` names `cmdline-b.txt` with `root=PARTLABEL=root-b`. The firmware has this filter from the release of 2025-03-10 on [F], and the station's bootloader is of 2026-12-02 [S]. There is no `cmdline.txt`. Nothing on the device ever writes a command line, so the known way to brick such a device, a command line that names the wrong root [F], needs a wrong image, and an image reaches a station only after it has booted in the VM and from a card (§5.7). Both command lines carry `ro rootwait fsck.repair=yes panic=10 cgroup_enable=memory`, `silvasonic.slot=a` or `b`, and the console entries of today [S]. `panic=` because a panic reboots only with it [F]. `cgroup_enable=memory` because the Raspberry Pi system boots with the memory controller switched off and the firmware leaves it on only when the command line asks for it (`deploy/prototype/station.yml:331-333`); the station's line has it today [S], and without it no memory limit of [ADR-0020](0020-resource-limits-qos.md) holds and the resource check of the acceptance fails (`deploy/native/accept_station.py:1436-1443`).
- **The directories of `data`.** Its top directory belongs to root.

    | Directory | Owner | Seen at | Holds |
    | --- | --- | --- | --- |
    | `silvasonic/` | the station user, number 450 | `/var/lib/silvasonic` | the data root ([ADR-0056 §2.2](0056-station-state-layout-for-ab-updates.md)) |
    | `identity/` | root, with the modes its files have today | `/etc/silvasonic` | identity and operator settings (ADR-0056 §2.1; §5, decision 4) |
    | `host/` | root | the paths of §5.3 | what the operating system must keep across a slot |
    | `update/` | root, `0700` | not bound | the switcher's state, its log, bundles handed in |

    Each bind is one line of the image's `fstab` with `nofail` and `x-systemd.requires-mounts-for=/data`. `nofail` is needed on every bind and not only on `data`: without it the generator puts the bind among what `local-fs.target` requires, and a `data` that does not mount would then fail that target and end the boot in the emergency shell (tried with the generator of systemd 262 on the workstation: the bind moves from `local-fs.target.requires` to `local-fs.target.wants`; Debian 13 has 257, A-22). The `RequiresMountsFor=` lines of ADR-0056 §2.6 (P3) make the units wait for the binds; the Recorder waits for the data root and for nothing else (ADR-0056, rule 3).
- **NVMe and SD card.** A station has one medium, and it carries the whole table: the card on the reference station, the SSD on the larger one (ADR-0049 §2.1). Identity lies on that medium (ADR-0056 §5, decision 4). A second medium with the same labels must not be in the device: the guard of §5.4 refuses to confirm a boot in which a label of the table exists twice or in which the root and `data` lie on different media, and the rehearsal card is written over before the conversion (§5.7).
- **If `data` does not mount.** It is checked with repair first. Then `nofail`, on `data` and on every bind, lets the boot reach its target without it, where it would otherwise stop in an emergency shell nobody can reach (A-22). The station does not record: there is nowhere to write, and the Recorder's configuration lies on `data` (ADR-0056 §2.2). Every unit with `RequiresMountsFor=` fails with a dependency that names the mount. Nothing writes recordings into a slot or into memory, and nothing formats: nothing is deleted without the owner. A trial is not confirmed and falls back (§5.5): the guard, the confirming unit and the timer of §5.4 and §5.5 carry no dependency on `data` and read from the device tree, not from a file on `data`, that the boot is a trial. The station cannot be reached either, because its Wi-Fi profile, its host keys and the operator's key lie on `data` (§5.3); it is silent to the fleet, whose silence alarm ([ADR-0047](0047-fleet-stage-1-status-reports.md)) tells a person, and it is repaired at the device from a card. That is no worse than today, where root and data are one file system [S] and one that does not mount means that nothing boots, and no better: a rescue that stays reachable waits.

### 5.3 Where the slot image comes from

| Option | For it | Against it |
| --- | --- | --- |
| **A. `rpi-image-gen` with its layout `image-rota`** | Made for this board. Its layout is the table of §5.2: GPT, a common boot partition, boot A/B, system A/B, a persistent partition [F]. §2.4 names it. | `/etc` is an overlay on memory and `/var` is per slot and reset from the image after an update [F]: a second model of what persists beside the classes of ADR-0056, and an overlay, which ADR-0056 §3 rejected. Its pages name neither the Debian suite nor RAUC [F]. It was never run in this repository, so its first run would be on the critical path. |
| **B. A root built from pinned Debian and Raspberry Pi packages, then the installer into that empty root** | It is what the station in a box does today: Debian 13, the distribution's Caddy, the real bundle installed by `install.py` (`tests/box/`), and `install.py --root` already runs in the bundle workflow (`deploy/native/README.md`). The package list and its lock are files of this repository. No overlay: every path that persists is one line. | The boot chain of the board is ours to assemble: firmware files, device trees, kernel, initramfs, `config.txt` ([S] lists what a boot partition holds). That such a root boots the board is unproven (A-4). The bundle cannot provision an empty root before P3 (`tests/box/test_station_box.py`, the case for F11). |
| C. The stock Raspberry Pi OS image, changed | It is what the station was flashed with and boots from (`scripts/flash_station.py`). | It brings cloud-init, first-boot units and a package set nobody chose (244 packages marked manual [S]); "latest" is pinned by the day of the download only. |
| D. A copy of the running station's root | It boots. | It is not made by a release build, so the second image an update needs cannot be made the same way; it carries tools installed by hand and what is left of Podman [S]. |

**Decided: B.** It is the only option whose parts are exercised in this repository already, and its one unknown, the boot chain, shows on the first boot from a card, on the third day (§5.8). If A-4 fails, the builder takes its root file system from the image of C and keeps everything else; that costs the precision of the lock, not the design. `rpi-image-gen` is decided again with the build in CI (§2.4): the slot image is a root file system and a boot tree behind the table of §5.2, and its builder can change without a station noticing.

**The build.**

- **Packages** come from Debian 13 and the Raspberry Pi archive, the suites the station uses [S]. `deploy/image/packages.txt` names them. `deploy/image/packages.lock` records the name, version and SHA-256 of every package a build installed, and a build that differs from the lock fails until a commit changes the lock. The lock makes a change of the operating system a reviewed change. It does not promise that an old image can be built again (A-5).
- **In:** the Pi 5 kernel and `raspi-firmware`; `rpi-eeprom` to read the bootloader's state, with its update service masked, because an EEPROM update from an A/B boot partition made a Pi 4 refuse to boot [F] and a slot therefore never updates the bootloader; systemd, NetworkManager, the SSH server, Caddy; the Recorder's libraries and `zstd` (`deploy/prototype/station.yml:310-320`) and the other packages ADR-0056 §2.9 lists for the manifest's host part; `openssl`, `iw`; a short list of operator tools. **Out:** cloud-init, Podman and what came with it, which the station no longer uses [S], compilers, `rpi-update`, `raspi-config`, `rpi-connect-lite` (A-6).
- **The release** is installed by `install.py --root` from one bundle; `/opt/silvasonic/current` is a fixed link ([ADR-0056 §2.11](0056-station-state-layout-for-ab-updates.md)). The user `silvasonic` with the number 450 comes from the release's `sysusers.d` file (P3), the `Caddyfile` is rendered at the build (ADR-0056 §2.2), the workers' memory class is set at every boot (§5.8).
- **What the installer leaves behind is taken out.** `install.py --root` writes its records into `<root>/var/lib/silvasonic-install/` (`deploy/native/README.md`, the installer). An image station has no installer and none of its records (ADR-0056 §2.1), so the build removes that directory and fails if it or a `previous` link is left in the root.
- **Accounts keep their numbers.** A file on `data` is owned by a number, and both slots must mean the same account by it. A `sysusers.d` file of the image, applied before any package is installed, fixes the number of every user and group that owns a path of the table below: `station`, `caddy`, `systemd-timesync` and the group `systemd-journal`, beside `silvasonic` with 450 from the release (A-24). The build fails when such a path would belong to a number that is not fixed.
- **Where it is built.** `install.py --root` runs programs of the target from inside the root: the Recorder, the interpreter of the release and Caddy (`.github/workflows/stage2-bundle.yml`, its proof 4). The board's image is therefore built on an arm64 machine, as the bundle is (`runs-on: ubuntu-24.04-arm`), by a manual workflow; the VM's image is built on the workstation for its own architecture. An arm64 build on the workstation would need emulation, and none is assumed.
- **The keyring** of §5.1, a public certificate, is a file of the image (`deploy/image/`).
- **The output** is `boot.img` (FAT32), `root.img` (ext4) and a manifest. The same two files go into a slot bundle (§5.4), onto a flashed medium and into the conversion (§5.6). An image is built once: the bytes that booted in the VM and from the card are the bytes a station gets.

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
| Tested in the time | Two things to learn in the VM and on a card | The repository's pattern: fabricated trees, fakes, a kill hook at every write |
| Kept for ten years | Its maintainers keep RAUC; the script stays ours. Its strengths, streaming and deltas, belong to the update server | Ours, and small. The hard half is ours on either side |

**Decided: a switcher of our own for this step.** What RAUC would save is the part that waits; what is needed now, RAUC does not have. The switcher's boot interface has the four verbs of a custom backend (which slot is the default, which one booted, arm a trial, commit), so RAUC can call it when the update server is built, and the decision is taken again there.

**The switcher** is `silvasonic-slot`, part of the image. It runs as root: it is what the installer is on a tarball station, and with the network helper the only root code ([ADR-0042](0042-native-units-rust-first.md)). Its state is one file, `data/update/state.json`, written to a temporary file, synced, renamed, the directory synced. It appends every outcome to `data/update/update-log.jsonl`: time, from, to, the bundle's name and hash, the result and its reason. This is the audit log of §2.4. The operator's commands are `status`, `install <file>`, `activate`, `rollback` and `log`; the file is a bundle the operator copied onto `data`. At every boot its **guard**, a oneshot, reads from the device tree which partition booted and whether as a trial [F], compares that with the state and with `autoboot.txt`, and records what it found; it is ordered before the recover unit. The guard, the confirming unit and the timer of §5.5 do not depend on `data`: that a boot is a trial they read from the device tree. Without `data` there is no state to read and none to write; the confirming unit then ends the trial as soon as the mount has failed, and the timer ends it if that unit does not. No unit of the switcher is ordered before a Recorder (ADR-0056, rule 3).

**A slot bundle** is one file: a manifest (a new contract, `slot-bundle`: release, platform `rpi5-arm64`, schema head, the list of models, size and SHA-256 of both images), the CMS signature of the manifest, `boot.img` and `root.img`, compressed.

**`autoboot.txt`** always has one of two contents of equal length, this one and the one with `2` and `3` exchanged (A-10):

```
[all]
tryboot_a_b=1
boot_partition=2
[tryboot]
boot_partition=3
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

What is missing is the reverse of the restore: when a trial that restored is not confirmed, the slot that boots next puts the set-aside database back before its migration unit runs. The journal's `restore` entry names what was used and what was set aside (ADR-0056 §2.4), so nothing has to be searched. It is an entry point of the migration module and a change of the `migration-journal` contract, package AB6 (§5.8), and the refusal falls with it. A rollback to a slot with the same schema head touches no database and is in this step.

**ADR-0056 is corrected** where it speaks of a count of boot attempts (its fact note of 2026-12-22, §2.11, §6.3): there is one attempt, and what ends it is §5.5.

### 5.5 Confirmation and fallback

**The local acceptance** is run by units of the trial slot and needs no network. Two limits count from the start of the kernel:

1. **Recording again, within 120 s,** or within the Recorder's own wait plus 60 s where its configuration makes that longer: every Recorder that recorded before the reboot records again by the one definition of `deploy/native/recorder_check.py` (the unit active, its binary from this slot, a segment promoted after the boot); a Recorder that stood by with a reason keeps that reason.
2. **Everything else, within 600 s:** `data` and identity mounted, from the medium the root lies on; the recover and the migration unit succeeded; the database at the image's schema head; `silvasonic.target` active and no unit of the release failed; `GET /api/v1/health` answers on the loopback address; the Gateway answers.

The commit runs when both have passed. The limits are part of the image: a release whose migration takes longer ships a longer second limit, and the slot under trial enforces its own. The migration unit has no time limit of its own at boot (`silvasonic-database-migrate.service`); the 960 s of the installer's transient unit (`install.py:6037-6038`) do not apply to an image.

**If the confirmation does not come.** A check that fails ends the trial at once with a plain reboot, and the firmware boots `[all]`, the old slot [F]. Two triggers in the trial slot are independent of each other: the confirming unit's own failure or timeout, and a separate timer at the second limit that reboots unless the confirmation is marked in `/run` (A-22). If the reboot hangs, the reboot watchdog ends it.

| Phase | Mechanism | Where it is set | What it ends | In the first step |
| --- | --- | --- | --- | --- |
| Bootloader | `BOOT_WATCHDOG_TIMEOUT` [F]; unset today [S] | the bootloader's configuration in the EEPROM | a firmware that cannot load the files of the trial slot | the owner's question (§5.9, 5). Until then step 6 hashes the boot partition right before it arms |
| Kernel | `kernel_watchdog_timeout` in `config.txt`, until the operating system services the watchdog [F] | the slot's boot partition | a kernel that hangs, also while it waits for a root that never appears | yes. The value is fixed in the rehearsal (A-12), at most the hardware's limit of about 15 s [F] |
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
| `data` does not mount | the confirming unit, which finds a trial in the device tree and no `data`: the target is reached because every bind is `nofail`, and the trial's units do not wait for `data` (§5.2, §5.4) | the first limit, 120 s | boots the old slot, with the same fault (§5.2) |

**On the older slot** the guard writes the fallback and its reason to the log. Then the recover unit of ADR-0056 §2.4 runs, as at every boot, before the migration unit and before any database client: a database newer than this slot's code, and the journal's candidate, are restored, and the newer database is set aside; anything else is refused, the database clients stay down and the Recorder records. What the services of the trial slot wrote into the data root before the fallback is read by the older release under the tolerant-reading rule of [ADR-0042 §2.7](0042-native-units-rust-first.md), as after a tarball rollback today. The rows the database took in during the trial are in the set-aside file only (ADR-0056 §2.5).

**Not covered, and said here:** a trial image in which both triggers are missing or broken and which neither hangs nor confirms stays up, unconfirmed, until its next reset, which returns the old slot. The switcher refuses to arm a slot whose root lacks the two units, and a case in the VM shows the state.

### 5.6 Converting the running station

The station records today from one ext4 file system that fills its disk, on an MBR table, with no second medium attached [S].

| Method | Recording stops for | What can be lost | The way back to today's system | Hands at the device |
| --- | --- | --- | --- | --- |
| **A. A second medium:** the new layout is written to a second SSD in a USB enclosure, the data is copied while the station records, then the SSDs change places | the last sync and the exchange: about a quarter of an hour (A-15) | nothing. The old SSD stays as it was | put the old SSD back: exact, in minutes | attach the enclosure; later open the case and exchange the SSDs. Needs an SSD and an enclosure, which are not at the station [S], in the last week of the year |
| **B. Shrinking in place,** from a system on an SD card | 30 to 60 minutes, estimated (A-16): boot the card, check and shrink the file system by 25.5 GiB, write the table and the slots, rename, boot | nothing by design. If the shrink is interrupted, by a power cut, the file system can be damaged, and then every recording on the disk is at risk; identity, database, configuration, clips and the recordings of 5 December, under 20 GiB [S], are therefore copied off the device first | from the card: clear the GPT and write the saved MBR back, rename the directories back, move the old boot files back. The old system boots with every recording, on a file system 25.5 GiB smaller, in about a quarter of an hour. It stays open until the owner removes the old tree | insert the card; remove it afterwards. No cable, the case stays closed |
| **C. Flashing over USB after a backup** (`rpiboot`, `scripts/flash_station.py`) | one to two hours and more: the backup has to be complete before, the restore comes after | whatever the backup does not hold: the 595 GiB of recordings, unless they are copied off first, which takes hours over the network. The owner allowed their loss if the conversion needs it | flash the stock system and restore a full backup of the old root: hours, and never rehearsed | the station at the workstation on a USB cable for the whole procedure |

**Recommended: B.** Nothing is deleted and nothing is bought, the way back keeps the recordings, and the card is needed for the rehearsal in any case (§5.7). A is the safer method, its way back is exact, and it is the better one if the owner buys the hardware. C is what is left if the shrink of B fails: its restore is then the path. The choice is the owner's (§5.9, 1).

**B, step by step.** One tool does it (§5.8, AB4). Every step can be repeated, its progress is kept on the card, and the card stays in the slot until step 7, so a power cut in any step boots the card again and the tool goes on.

| # | Step | The way back from here |
| --- | --- | --- |
| 0 | While the station records: read the station (room for the shrink, how many used blocks lie behind the new end, every user's cron table, changed package files, the state of `rpi-connect` and of the network helper, the interface the Wi-Fi profile names (A-20)). Copy the backup off the device and compare it by hash. Save the MBR and the old boot partition off the device and on the card | nothing changed |
| 1 | Insert the card, which holds the stock system, the tool and a signed slot bundle. Reboot: the card is tried first [S]. Recording stops | remove the card |
| 2 | Check the file system and shrink it by 25.5 GiB | remove the card: the old system boots on a smaller file system |
| 3 | Turn the table into a GPT that keeps both partitions where they are. The old `p2` becomes number 6, `data`; numbers 2 to 5 are created behind it; `p1` becomes `bootsel` | clear both copies of the GPT, at the start and at the end of the disk, then write the saved MBR back: an MBR written over a GPT alone leaves two tables on the disk |
| 4 | Check the bundle's signature, write its two images into both slots, read them back, write the `machine-id` | as step 3 |
| 5 | On `data`, by renames only: the data root becomes `silvasonic/`, the recordings of 5 December go to `kept/`, everything else of the old root goes to `legacy-root/`. Identity and the items of §5.3 are copied from there into `identity/` and `host/`, each owned by the account's number in the image, not by the number it had. In the data root, what the station user owned becomes number 450, and only that: `network-helper/` stays root's with its mode (ADR-0056 §2.2). This is the reflash until which the first station kept its own number ([ADR-0056 §2.6](0056-station-state-layout-for-ab-updates.md)) | rename back, give the station user's files their old number back, then as step 3 |
| 6 | On `bootsel`: move the old boot files into `legacy-boot/`, write `autoboot.txt` | move them back, then as step 5 |
| 7 | The card makes itself unbootable by renaming one file on its boot partition (A-17). Reboot: the SSD boots slot A. Recording starts | rename that file back, from the running slot where it still answers, otherwise with the card taken out and at a workstation; reboot into the card; then as step 6. From here on the way back can need a hand at the device |
| 8 | Acceptance on the SSD: `accept_station.py`; one trial into slot B with its confirmation; one trial that is made to fail and falls back. These are the first trials on an NVMe medium (A-1) | as step 7 |
| 9 | Later, and only by the owner's command: remove `legacy-root/` and `legacy-boot/`. The recordings of 5 December stay in `kept/` until the owner decides on them | none after it |

**The Janitor's limits.** No method needs them lowered beforehand. B needs free room for the shrink, and 264 GiB are free [S]. Afterwards the writable space is about 25 GiB smaller, 70 % of it are about 599 GiB, and the station holds 616 GiB: the Janitor removes about 17 GiB of the oldest recordings by itself, in two to four hours (A-14). Lowering a limit to make a copy smaller (A, C) does not pay: one percentage point is 8.8 GiB and takes one to two hours in Housekeeping, at 50 recordings a minute (`config/defaults.yml`), which is slower than copying the same bytes.

### 5.7 Proof before the station

Four tiers: unit tests; the **station VM** with a stand-in boot loader; a **card** in the station's own Raspberry Pi; the **station**.

**The VM** is the station VM of ROADMAP Stage 2b (3), which does not exist yet. It boots the image, built for the VM's architecture from the same lists, with a boot loader that stands outside the guest and follows the firmware's rules: it reads `autoboot.txt` from the disk image, takes `[tryboot]` once when the guest asked for a trial and `[all]` after every other exit of the guest, and tells the guest which partition it booted. A timer on the host stands in for the kernel watchdog, and a power cut is the guest killed (A-21). The stand-in differs from the firmware in how the flag is set and in nothing a case below depends on; what it cannot show is the firmware itself.

**A card can rehearse the real `tryboot` without touching the station's disk,** with four limits. (1) The bootloader tries a card first [S], so the board boots the card, and the card's image mounts by label: the station's disk has no GPT labels before its conversion [S], and the guard refuses a boot whose partitions lie on two media (§5.2). (2) While the card runs, the station does not record onto its disk: a rehearsal is a gap, planned as one session of about two hours. (3) The bootloader's configuration belongs to the board and is shared by the card and the disk, so the rehearsal does not change it; this is why the bootloader's own watchdog cannot be rehearsed without touching the station (§5.9, 5). (4) The medium differs: the first trial on NVMe is step 8 of §5.6. If the card does not boot, the firmware goes on to the SSD (A-17), and the station is back. The card is written in the converted order of §5.6, `data` physically before the slots, on purpose. One card serves twice: the rehearsal, then, written again with the stock system, the conversion.

| # | Case | VM | Card | Seen to fail by |
| --- | --- | --- | --- | --- |
| 1 | The image boots read-only: no failed unit, no `Read-only file system` line. The kernel offers the memory controller, and the resource check of the acceptance passes. The root holds no record of the installer, and every account of §5.3 has its fixed number | yes | yes | a unit that writes into `/etc`; on the card `cgroup_enable=memory` taken out of a command line, in the VM, whose kernel has the controller on by itself, `cgroup_disable=memory` put into one |
| 2 | Every row of §5.3 survives a slot switch; both slots sign in with one login and report one station identifier (ADR-0056 §6.3) | yes | Wi-Fi profile and country, host keys, the login | one bind line taken out |
| 3 | An update from a local file: steps 1 to 10, the older set-aside databases gone | yes | yes | the commit taken out: the next boot is the old slot |
| 4 | The power is cut at each of the steps 2 to 10 | yes, by a kill at each write | by the plug, in steps 7 and 8 | the state of step 2 not written: a half-written slot can be armed |
| 5 | The cases of [ADR-0056 §6.3](0056-station-state-layout-for-ab-updates.md): the trial never reaches its target; its acceptance fails after the migration; the power is cut in the migration; the journal's backup is missing | yes | the second one | the recover unit or the journal's write taken out, as ADR-0056 §6.3 asks |
| 6 | Every row of §5.5's second table | yes, the firmware's resets by the stand-in | a root that never appears, a panic, a microphone unplugged after the trial is armed, the plug | the kernel watchdog's line taken out: the board hangs until its power is cycled. The timer taken out: the trial stays up |
| 7 | A bundle without a signature, with a foreign one, with a changed image: refused, nothing written | yes | — | the check skipped |
| 8 | `autoboot.txt`: both contents; missing; garbage; a boot from the partition walk; the block-level difference of one commit | yes | the file deleted: what the firmware boots is observed, the guard repairs it | the guard taken out |
| 9 | The firmware as [F] describes it: a GPT with `bootsel` boots the slot it names; `reboot '0 tryboot'` boots the other one once; the device tree shows it; the command line follows the boot partition; partition numbers out of physical order | — | only here | two controls: a plain `reboot` does not enter the trial [F], and a reset after the commit stays on the new slot |
| 10 | `data` mounts late: the units wait for it and start with what they read there. `data` does not mount: the target is reached, nothing records, nothing is written elsewhere; in a trial the old slot boots within the first limit. The units generated from the image's `fstab` put no bind among what `local-fs.target` requires | yes | — | one `RequiresMountsFor=` line taken out; `nofail` taken out of one bind: the boot ends in the emergency shell and the trial never falls back |
| 11 | The Recorder's start and the gap of a reboot on this layout, over ten boots; its start chain names no unit of the switcher (ADR-0056, P3) | yes | the gap, measured | the guard ordered before the Recorder: the check of the chain names it |
| 12 | The conversion, on a disk image shaped like the station's (MBR, two partitions, 70 % full), with a kill in every step and the way back from every step | yes | its own layout, written in the converted order | the saved MBR withheld: the way back from step 3 fails |
| 13 | A rollback to a slot with the same schema head: confirmed; and made to fail: the newer slot boots again and its database is byte for byte what it was. A rollback to a slot with a lower schema head: refused, nothing changed | yes | — | the refusal taken out, with a marked row written before the rollback and a fault in the older slot's acceptance: the row is gone from the live database |
| 14 | On the station's own SSD, after its conversion: the acceptance, a confirmed trial, a trial made to fail (step 8 of §5.6) | — | — | the trial made to fail is the control |

No station is converted before every case of the VM and of the card (1 to 13) has been green and has been seen to fail once.

### 5.8 The packages

"Box" is the station in a box (`tests/box/`), "VM" and "card" are the tiers of §5.7. The profile is the one AGENTS.md §9 gives.

| # | Package | Files | Proves | Tier | Profile | Depends on |
| --- | --- | --- | --- | --- | --- | --- |
| P3 | **User, directories, mounts** (ADR-0056 §6.1, unchanged) | as there | as there; its slot proofs are cases 2, 10 and 11 | unit, box, VM | default | P2, merged |
| P6b | **The workers' memory class at boot:** the second half of ADR-0056's P6 | `deploy/native/stage2/systemd/` (the oneshot), `deploy/native/ram_dropin.py`, `scripts/build_release.py` | both classes get their limits at boot; without the oneshot a worker runs with the 4 GB values | unit, box, VM | default | P3 (the same files) |
| AB1 | **The image build** | `scripts/build_image.py`, `deploy/image/**` (package list and lock, `fstab`, `config.txt`, the two command lines, the image's own files), a recipe for the VM's image, a manual workflow on an arm64 runner for the board's (§5.3) | cases 1 and 2; a build that differs from the lock fails; both images within their partitions; fixed account numbers; no installer record in the root; no bind among what `local-fs.target` requires (the generator run on the image's `fstab`) | unit, VM, card (the first boot) | default | none to merge, and none for the first boot from a card, which needs no release in the root. The image the cases run on needs what is not AB1's: P3 and P6b in the bundle (`install.py --root` refuses a root without `proc/meminfo` until P6b), and AB2's line |
| AB2 | **Slot bundle and switcher** | `deploy/slot/**` (the tool, guard, confirmation, timer, laid out as the paths they have in a root), `contracts/slot-bundle/`, `packages/core/src/silvasonic/core/schemas/`, `scripts/export_contracts.py`, `scripts/build_slot_bundle.py`; and one line in AB1's list of trees that go into the root, which is how the switcher gets into `root.img`: AB2 owns that line and adds it as its last commit | cases 3, 4, 7 and 8; the guard's decision table; the commit changes one sector | unit (fabricated trees, a fake boot backend, a kill hook at every write), VM | `deep`: a contract; it decides which code may come onto a station and which system boots | none to build and to pass its unit tier; AB1 merged for the line that puts it into the image |
| AB3 | **Station VM, stand-in boot loader, the slot rehearsal** | `tests/vm/**`, `packages/test-utils/src/silvasonic/test_utils/station_vm/`, the tier's entry in `pyproject.toml`, a recipe; its workflow after the first green run | the cases of §5.7 marked VM, each with its seeded fault; the slot proofs of ADR-0056's P1 and P3. Case 12 is AB4's and runs on this rig | VM | default: tests only, but every slot proof stands on this rig, and a rig that passes wrongly would not show | the rig: none. The cases: AB1, AB2 |
| AB4 | **Flash and convert** | `scripts/flash_station.py` (a card or a disk with the table of §5.2; the stock system for the conversion), `deploy/slot/convert_station.py`, a runbook under `docs/deployment/` | case 12, with one table on the disk after the way back from step 3 and `network-helper/` still root's after step 5; a flashed card boots | unit, VM, card | `deep`: it rewrites the partition table of a disk that holds a station's data | AB1, AB2, and the rig of AB3 for its VM tier |
| AB5 | **Acceptance on an image station** | `deploy/native/accept_station.py`, `deploy/native/README.md` | the acceptance passes on an image station and unchanged on a tarball station; the confirmation and the acceptance use one definition of "recording again" | unit, box, VM | default | P6b (the same files), AB2 |

**In series:** `deploy/native/**` and `scripts/build_release.py` carry P3, then P6b, then AB5. `deploy/slot/**` carries AB2, then AB4. AB1 and AB3 touch files of their own and run beside both; each adds one recipe, and the second to merge rebases over the first. The image the cases run on is one more step in series, after the lanes: AB1 merged, P3 and P6b in the bundle it installs, AB2's line added. Nothing else puts the switcher into a root, and no case from 3 on can run before it.

**Which of ADR-0056's P4 to P7 come first.** P3 is not among them and comes first, whole: without its mount dependencies a unit starts before its bind and the Recorder gets a data root it cannot write.

| Package | Decision | Why, and the condition |
| --- | --- | --- |
| P4, identity and the fresh station | waits | The converted station brings its identity; the commands of P4 are needed before a station is flashed fresh. Its marker for the network helper is needed first only if the helper is on today (A-19): a read-only image cannot hold a link that one station has and another has not. Its retirement of the Wi-Fi watchdog is not anticipated: the image build carries the watchdog (§5.3) |
| P5, manifest 1.2.0 | waits | The image build uses `install.py --root`; it reads the manifest's host part once that exists (ADR-0056 §2.9) |
| P6, links through `current` | waits, and no image needs it | The links are for the tarball path (ADR-0056 §2.7) |
| P6, the memory class at boot | **first,** as P6b | `install.py --root` reads `<root>/proc/meminfo` and refuses without it (`install.py:3360-3371`); a class rendered at the build would be the build machine's. The station runs the larger class (`deploy/native/README.md`, the memory readings) |
| P7, models by content | waits, on one condition | The switcher refuses a bundle whose models are not on `data` at their pinned hashes (§5.4, step 1). P7 comes before the first update that changes a model |

**After the first step: AB6, the reverse of a trial's restore** (§5.4). Files: `packages/core/src/silvasonic/core/database/`, `contracts/migration-journal/` and its model, an image-only unit under `deploy/slot/`. It proves case 13 with the refusal gone: after a rollback trial across a schema change that is not confirmed, the newer slot runs on the database it had, and the journal says what happened. Tiers: unit, integration, VM. Profile `deep`: a contract, and it restores stored data. It depends on AB2 and AB3 and is not on the path to 31 December; until it is merged the switcher refuses that rollback. It is due before the first update that raises the schema head, unless the owner accepts that one update without a way back by command.

**The critical path.** Three packages of this size, P1, the station in a box and P2, were merged by 2026-12-22, four days after ADR-0056 was accepted. A package with its reviews is therefore counted as one and a half to two and a half days, and four lanes run side by side.

| Days | Builders | At the device |
| --- | --- | --- |
| 23 to 25 December | P3, then P6b; AB1; AB2; the rig of AB3 | on the 25th the first boot of AB1's image from a card: ten minutes, and the first evidence for A-1, A-2 and A-4 |
| 26 and 27 December | on the 26th the image the cases run on (the release with P3 and P6b, the switcher's tree); AB5; AB4; the cases of AB3 green and each seen to fail | — |
| 28 December | fixes | the rehearsal on the card: about two hours |
| 29 December | fixes | the conversion, with step 8 |
| 30 December | — | the first update of the station from a local file, a signed bundle of a second build; one night of operation |
| 31 December | — | reserve |

The longest chain is eight days: AB1 and AB2 two and a half, AB4 one and a half, the cases of AB3 one, the rehearsal one, the conversion one, the first update one. A second chain is as long: P3 and P6b take the three days to the 25th, the image with them and with the switcher follows on the 26th, the cases on the 27th. A day lost in either chain takes the reserve. Nine days are left, so the reserve is one day, the last of the year. The estimate is counted from three packages and is not a measurement.

**The first thing to drop** is the read-only root (§5.3): the root is mounted `rw` and everything else stays. The second is P6b: the image is built for the station's memory class by a flag, and P6b follows in January. Never dropped: the signature, the rehearsal on a card, the cases of ADR-0056 §6.3, the backup off the device, the way back. If that is not enough, the conversion moves into January and the station enters the year on the tarball path, which P1 and P2 made safe against a power cut; no part of this plan is worth a station that does not record on 1 January.

**The last day on which the conversion may start is 30 December.** It needs half a day with the operator within reach, its way back needs the card and a quarter of an hour, and one night on the new layout should lie before the year begins. On 31 December only a way back is started.

### 5.9 Open questions for the owner

Not decided here. Each has its options, a recommendation and what the recommendation costs.

1. **How the station is converted.**
    * *Options:* (a) in place, from a card (§5.6, B). (b) A second SSD in a USB enclosure (A). (c) Flashing over USB after a backup (C).
    * *Recommended: (a).* *Cost:* 30 to 60 minutes without recording, and a risk to the recordings on the disk while the file system shrinks, covered for everything but the ring buffer by the backup off the device. (b) costs an SSD and an enclosure, bought in the last week of the year, and an opened case; it has no such risk. (c) costs the ring buffer or hours of copying, and a way back of hours.
2. **When, and with whose hands.** The rehearsal and the conversion each stop the recording and each need a card inserted and removed.
    * *Options:* (a) the rehearsal on 28 December and the conversion on 29 December, both on the station's own board. (b) The rehearsal on another Raspberry Pi 5, if one is at hand: no gap for it. (c) The conversion in January.
    * *Recommended: (a),* with 30 December as the last day (§5.8). *Cost:* two gaps before the year begins, of about two hours and of up to one hour, and an SD card of 32 GB or more. (c) costs the date the owner set, and puts the conversion's gap into the continuous year.
3. **Where the first signing key lives.**
    * *Options:* (a) a key made on the owner's workstation and kept in the owner's password store, with a self-signed certificate valid for two years; each bundle is signed there by hand. (b) The offline root CA of §2.4 now, on a medium kept offline, with a first intermediate. (c) The key as a secret of the CI, so that a build signs its own bundle.
    * *Recommended: (a).* *Cost:* one key to guard, and a station that trusts it until an update brings the root CA's keyring. (b) costs a day of careful work before 31 December and a written procedure. (c) puts the key on a host that is always online, which §2.4 excludes for the root.
4. **What gives way until 31 December.** The four lanes of §5.8 take the builders and the reviews.
    * *Options:* (a) A/B first: Stage 3c, the removals of Stage 2b (4) to (6), the fresh provisioning of Stage 4, which needs P4, and ADR-0056's P4, P5 and P7 move into January; of Stage 2b only the VM is built now, because A/B needs it. (b) Every stage keeps its date and A/B takes what is left. (c) A/B without the read-only root and with the card's cases cut to case 9.
    * *Recommended: (a).* *Cost:* four target dates of the ROADMAP move by one to three weeks. (b) most likely costs the date of 1 January for A/B; (c) costs the proofs the owner's bar asks for (ADR-0056 §5).
5. **The bootloader's own watchdog.**
    * *Options:* (a) leave `BOOT_WATCHDOG_TIMEOUT` unset in this step. (b) Set it on today's system before the conversion, with one reboot. (c) Set it once a second board has shown the value.
    * *Recommended: (a) now and (c) later.* *Cost:* a trial whose boot files the firmware cannot load leaves the station dark until its power is cycled; the switcher hashes them right before it arms. (b) changes the bootloader's configuration of the only station, which no rehearsal on another medium can try first: a wrong value can keep the board from booting from any medium until the bootloader is recovered from a card.

### 5.10 Assumptions, and what was not verified

Nothing was executed for this amendment. Every [F] is reading, not a run on a Raspberry Pi; every [S] is what the inventory reports.

| # | Assumption | The check that settles it |
| --- | --- | --- |
| A-1 | The station's bootloader boots a GPT medium whose first partition holds `autoboot.txt`, from a card and from NVMe, also when partition numbers are not in physical order. `image-rota` uses a GPT with this layout [F] | case 9 on the card; for NVMe step 8 of §5.6, with its way back |
| A-2 | The firmware accepts the basic-data type on the FAT partitions of a GPT | case 9; the table `image-rota` writes, read in AB1 |
| A-3 | The root fits 12 GiB with room to grow | AB1 prints the image's size and fails above 6 GiB |
| A-4 | A root assembled from packages boots the board, and the kernel finds it by `root=PARTLABEL=` | the first boot from a card, on the third day |
| A-5 | The Raspberry Pi archive does not keep old versions of a package | a version from the station's package log is asked for, in AB1 |
| A-6 | `rpi-connect-lite` is not the operator's way into the station | step 0 of §5.6; if it is, that is settled before the conversion |
| A-7 | `iw reg set` before NetworkManager starts is enough for the board's radio, where today the kernel command line sets the country [S] | case 2 on the card: the station joins its Wi-Fi |
| A-8 | No service derives a result from the operating system's time zone | a search of the services in AB1; the VM runs in UTC |
| A-9 | The station's memory budget holds without the swap file | the resource check of the acceptance on the card |
| A-10 | The exact text of `autoboot.txt`, with `[tryboot]` as the section of the other slot | case 9 |
| A-11 | Overwriting a file in place with the same length changes, through the kernel's FAT driver, one data sector and the file's time stamp, and nothing else | case 8: the block-level difference of `bootsel` before and after a commit |
| A-12 | The unit and the usable range of `kernel_watchdog_timeout`, and that it is armed before the kernel starts | case 6 on the card: a root that never appears |
| A-13 | A boot on this layout takes about the 20 s of today ([ADR-0056 §1](0056-station-state-layout-for-ab-updates.md)) | case 11 |
| A-14 | The Janitor's rate: 50 recordings a cycle of 60 s, a recording being one 10 s segment of one or of both streams; hence 4 to 10 GiB an hour beyond what is written | the hours after the conversion show it; nothing waits for it |
| A-15 | Method A: the copy runs at the speed of USB 3, and the exchange takes a quarter of an hour | only if the owner chooses A |
| A-16 | Method B: checking 931 GiB and moving the blocks behind the new end take minutes, not hours; the MBR can be turned into a GPT without moving a partition, once the shrink has made room behind the last one | case 12 for the table; step 0 counts the blocks; the durations show on the day, and the window is planned as two hours |
| A-17 | A card without bootable files lets the firmware go on to the NVMe, by the boot order [S] | at the end of the rehearsal |
| A-18 | RAUC brings its own slot configuration and makes the installed slot the primary one at install | its documentation, read when RAUC is decided again |
| A-19 | The network helper is not enabled on the station today | step 0 of §5.6; if it is, P4's marker comes first |
| A-20 | The image names the network interfaces as today's system does, where the Wi-Fi profile names one | step 0 reads the profile; case 2 on the card |
| A-21 | The VM can boot a kernel and a command line chosen from outside, and carry a USB sound card for the real Recorder | the rig of AB3; without the sound card the box's stand-in Recorder is used (`tests/box/`) |
| A-22 | `openssl cms -verify`, a unit's `FailureAction=reboot`, a timer's `OnBootSec=` and `nofail` in `fstab`, on `data` and on a bind, behave on Debian 13 as documented. The generator's treatment of a bind with and without `nofail` was tried with systemd 262, not with Debian 13's 257 | the first proofs of AB2; the generator run on the image's `fstab` in AB1; case 10 |
| A-23 | The service manager reads `/etc/machine-id` before a bind from `data` can supply it, so the file has to be in the slot | case 2: both slots report the identifier of `host/machine-id`, and the journal stays one directory |
| A-24 | A package that needs an account takes the one that exists, with its number, and creates none of its own | case 1: the numbers of the accounts of §5.3 in two images whose packages were installed in another order |

**Not read:** RAUC's documentation beyond [F]; the source of `rpi-image-gen`; `scripts/build_release.py` beyond its constants and the start of `package_release`; `install.py` beyond the lines cited here and in ADR-0056. The size of the operating system on the station, the time a check or a shrink of its file system takes, and the board's memory size are not in [S]; the memory class is taken from `deploy/native/README.md`.
