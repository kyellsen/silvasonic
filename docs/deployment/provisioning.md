# Provisioning New Stations

> **Status:** **AS-IS** for all seven workstation provisioning commands (`check`, `write`, `enrol`, `replace`, `status`, `deliver`, `retire`), fleet pre-registration, bound token minting, first-boot slot A/B and hardware acceptance (`silvasonic-hardware`), and Fleet Console lifecycle views (ND7); **TO-BE** for displaying hardware inventory and bench results in the Station API, fleet report, and Console.
> **Specification:** [ADR-0057: Provisioning New Stations](../adr/0057-provisioning-new-stations.md)

This page walks an operator from a blank SD card or NVMe SSD to a recording A/B station registered in the fleet and delivered to the field, using `deploy/provision/provision.py` on a Linux workstation (Python 3.12+, standard library only).

## Bench Flow at a Glance (AS-IS)

| Step | Command / Action | What it does |
| --- | --- | --- |
| 0 | `provision.py check <batch>` | Once per batch: validate TOML, verify signed slot bundle and models, validate ledger |
| 1 | Insert blank SD card / NVMe | One card per reader (or `--rpiboot` for NVMe on a Pi 5 HAT) |
| 2 | `provision.py write <batch>` | Pre-register station, mint bound token, write & read back both A/B slots and `data` |
| 3 | Label & power on Pi 5 | Stick printed label on enclosure, insert medium, attach microphone & network, power on |
| 4 | First boot (~5 min) | Slot A verifies recording, runs the active hardware bench check (`silvasonic-hardware bench`), runs one trial into slot B, commits slot B, reports as `prepared` |
| 5 | `provision.py status <batch>` | Read-only batch table vs. fleet server (written, token, lifecycle, last seen, recording, version, slot) |
| 6 | Power off, wait >= 5 min, `provision.py deliver <batch>` | Transition verified stations from `prepared` to `delivered`; field alarms arm on first field report |
| — | `provision.py enrol <batch> --station <name>` | Register an offline-written (`token: pending`) medium and install its token without mounting |
| — | `provision.py replace <batch> --station <name>` | Write a replacement medium keeping `station-id`, rotating tokens and SSH host keys |
| — | `provision.py retire <batch> --station <name>` | Permanently retire a station, revoking all tokens on the server and recording `retired` in the ledger |

---

## What You Need (AS-IS)

- **Workstation tools:** `python3` (3.12+), `mkfs.vfat`, `mcopy`, `mtype`, `mke2fs`, `e2fsck`, `debugfs`, `ssh-keygen`, `lsblk`, `openssl`, `zstd`, and `sudo`. For flashing an NVMe SSD inside a Raspberry Pi 5 over USB-C, also install `rpiboot` (with its `mass-storage-gadget64` boot image).
- **Signed slot bundle:** One `.slot.tar` release bundle for `rpi5-arm64` whose signing certificate is trusted by `deploy/image/keyring/slot-keyring.pem` and valid for at least 180 days.
- **No special host group required:** You do **not** need `disk` group membership or custom udev rules. Before asking for confirmation, `write` runs the root helper in read-only inspection mode (`sudo ... writer_child.py --inspect <dev>`), which reads the disk's identity, size, mounts, contents, and any existing station data without writing a single byte. After you confirm, a second `sudo` call runs the writing child (using `sudo`'s cached credentials so you enter your password once).
- **Storage medium:** Minimum **64 GB** SD card (for benching or one audible microphone); **256 GB endurance card** is the reference medium; **1 TB NVMe SSD** is recommended for ultrasonic stations. Every medium carries six partitions (`bootsel`, `data`, `boot-a`, `boot-b`, `root-a`, `root-b`), with 25.5 GiB reserved for both slots and `bootsel`, and at least 16 GiB required for `data`:

| Medium | Real size (approx.) | `data` | 1× 48 kHz mono (70 % / 90 %) | Ultrasonic + stereo (70 % / 90 %) |
| --- | --- | --- | --- | --- |
| 64 GB card | 59.6 GiB | 34.1 GiB | 2.5 / 3.4 days | 0.2 / 0.3 days |
| 128 GB card | 119.2 GiB | 93.7 GiB | 7.9 / 10.3 days | 0.7 / 0.9 days |
| 256 GB card | 238.4 GiB | 212.9 GiB | 18.6 / 24.1 days | 1.7 / 2.2 days |
| 1 TB NVMe | 931.3 GiB | 905.8 GiB | 81.1 / 104.4 days | 7.4 / 9.5 days |

The writer computes and prints these capacity and recording-day figures for the inserted disk's actual size before asking you to confirm.

---

## 1. Create the Batch File and Secret Helper (AS-IS)

Keep the batch file outside the repository. It holds **references** to secrets (`gateway_login`, `wifi`), never passwords, bcrypt hashes, Wi-Fi keys, fleet tokens, or SSH private keys. All domains and station names below are invented examples:

```toml
[batch]
id = "spring-2027"
bundle = "silvasonic-0.14.0+12345678-rpi5-arm64.slot.tar"
fleet_url = "https://fleet.example.invalid"
group = "field-north"
update_channel = "stable"
update_mode = "auto"
update_window = "11:00-14:00"

[defaults]
latitude = 54.0
longitude = 10.0
timezone = "Europe/Berlin"
language = "en"
microphone_profile = "generic_usb"
microphones_expected = 1
wifi = "bench-wifi"
wifi_country = "DE"
gateway_login = "bench-gateway"
ssh_keys = ["keys/operator.pub"]

[defaults.hardware]
ram_gib_min = 4
fan = true
medium = "any"
power = "supply"

[[stations]]
name = "Meadow North"

[[stations]]
name = "Brook West"
host = "silvasonic-brook-west"
latitude = 54.05
longitude = 10.12
microphones_expected = 2

[stations.hardware]
ram_gib_min = 8
medium = "nvme"
power = "poe"
```

- **Pull-update settings (`update_mode`, `update_window`, and `timezone`):**
  - `update_mode` (optional under `[batch]`, `[defaults]`, or `[[stations]]`; `"auto"`, `"notify"`, or `"manual"`): defaults to `"auto"` when `fleet_url` or an explicit `update_url` is set, and `"manual"` when neither is set; station entries override `[defaults]` which override `[batch]`.
  - `update_window` (optional under `[batch]`, `[defaults]`, or `[[stations]]`; `HH:MM-HH:MM`, default `"11:00-14:00"`): must be at least **30 minutes** wide (leaving at least 10 minutes of entry time before the client's 20-minute remaining margin; wider windows such as the 3-hour default are hit faster by the 6–7 h timer); supports midnight-crossing spans such as `"22:00-04:00"` and refuses malformed or overly narrow spans with the exact line number.
  - `write` writes `SILVASONIC_UPDATE_URL`, `SILVASONIC_UPDATE_CHANNEL`, `SILVASONIC_UPDATE_GROUP`, `SILVASONIC_UPDATE_MODE`, `SILVASONIC_UPDATE_WINDOW`, and `SILVASONIC_UPDATE_TIMEZONE` (from each station's resolved `timezone`) into `identity/update.env`.
  - **Bundle compatibility:** Because `deploy/image/persistence.tsv` now includes `/data/update-spool` owned by fixed account `silvasonic-update-fetch` (UID/GID `454`), provisioning or converting requires a `up2` or newer slot bundle whose `/etc/passwd` and `/etc/group` declare UID/GID `454` (older bundles are refused with `unknown owner 'silvasonic-update-fetch'`).
- **Hardware expectations (`[defaults.hardware]` and `[stations.hardware]`):** Optional tables declaring what the board's first-boot hardware bench check expects:
  - `ram_gib_min` (integer `1..64`, default `4`; compared against installed RAM with kernel/firmware tolerance, since a 4 GB board exposes slightly under 4 GiB to Linux).
  - `fan` (boolean, default `true`; set `false` on fanless boards to skip the fan ramp check).
  - `medium` (`"sd"`, `"nvme"`, or `"any"`, default `"any"`).
  - `network` (list of `"ethernet"` and/or `"wifi"`, default `["ethernet"]`, automatically adding `"wifi"` whenever the station configures `wifi` unless `network` is set explicitly).
  - `power` (`"supply"` or `"poe"`, default `"supply"`; below 5 A is a warning for `"supply"` and `ok` with the measured value for `"poe"`).
  - The expected microphone profile and count reuse the station's existing `microphone_profile` (`"generic_usb"` or omitted means any capture device) and `microphones_expected`. Unknown keys and wrong values are refused with their line number. `write` records the resolved expectations in `update/provisioned.json` (`hardware_expected`) and prints them in the pre-confirmation summary.

- **Secret resolution:** Set `SILVASONIC_PROVISION_SECRET_CMD` (or pass `--secret-cmd` to `write`) to a command invoked as `<command> <kind> <ref>` (`kind` is `gateway_login` or `wifi`) returning JSON on stdout (`{"user": "...", "password_hash": "$2b$..."}` or `{"ssid": "...", "psk": "..."}`). Without a command, `write` prompts interactively without echo.
- **Fleet administration listener:** `batch.fleet_url` is the public URL that stations report to. The fleet server's **administration listener** URL is never placed in the batch file; set `SILVASONIC_FLEET_ADMIN_URL` or pass `--fleet-admin-url <url>` when running `write`. The administration URL must use `https://`; plain `http://` is accepted only for a loopback host (`localhost`, `127.0.0.1`, or `[::1]`).

---

## 2. Check the Batch Once (`provision.py check`, AS-IS)

Run `check` once per batch before writing cards:

```bash
python3 deploy/provision/provision.py check path/to/spring-2027.toml
```

What `check` verifies:

1. Parses the TOML file, refuses unknown keys and anything that looks like an inline secret (including raw 64-hex WPA keys), and reports every error at once with its line number.
2. Verifies the bundle's CMS signature, platform (`rpi5-arm64`), optional SHA-256, and >= 180-day signing certificate validity, then unpacks `boot.img` and `root.img` into the workstation cache (`--cache-dir` or `$XDG_CACHE_HOME/silvasonic-provision`).
3. Reads the release's manifest, defaults, microphone profiles, and `/etc/passwd` + `/etc/group` directly from the verified `root.img` via `debugfs` (without mounting), cross-checks the model lists, and fetches/verifies all model assets (`--model-cache` supplies a local offline directory).
4. Validates `<batch>.ledger.jsonl` beside the batch file if present: a torn last line or a ledger belonging to a different `batch.id` is refused, while stations of the same `batch.id` that are already written are reported as `done` so an in-progress batch still passes `check`.

---

## 3. Write Each Card or NVMe SSD (`provision.py write`, AS-IS)

### SD card or USB NVMe enclosure

Run `write` and insert a blank medium when prompted — including inserting a card into a USB card reader that is already plugged in (if the card or USB drive is already inserted before `write` starts, pass `--device /dev/sdX` directly):

```bash
export SILVASONIC_FLEET_ADMIN_URL="https://fleet-admin.example.invalid"
python3 deploy/provision/provision.py write path/to/spring-2027.toml
```

### NVMe SSD mounted on a Raspberry Pi 5 HAT (`--rpiboot`)

```bash
python3 deploy/provision/provision.py write path/to/spring-2027.toml --rpiboot
```

Unplug the Pi's power (including PoE), hold its power button, connect its USB-C port to the workstation, and release. The tool runs `rpiboot` (`--gadget-dir` overrides `mass-storage-gadget64`), waits for the new USB disk, and then follows the exact same safety checks and write sequence.

### What `write` checks and does

- **Disk safety refusals (the medium is never modified if any check fails):**
  - Refuses partitions, loop devices, device-mapper nodes, media whose logical sector size is not 512 bytes, and symlinks whose target changes between check and open.
  - Refuses system disks (system mounts, active swap, LUKS/LVM/DM/RAID holders) and any mounted disk; desktop automounts of the target under `/run/media/` or `/media/` are unmounted by the writing child only after you confirm, in every mode (default wait-for-new-disk, `--device`, and `--rpiboot`).
  - Refuses fixed disks (non-USB/MMC and non-removable) unless `--device` names the disk and you type its serial number.
  - Refuses disks with an empty or duplicated serial unless `--device` names the disk and you type its size and model.
  - Refuses media where `data` would hold less than 16 GiB (such as 32 GB cards).
  - Refuses an existing Silvasonic station medium containing a `station-id`, recordings, or a damaged/unreadable `data` directory or reader probe error (inspected read-only via `--inspect` and `debugfs` without mounting, before confirmation) unless `--wipe` is passed and you type the disk serial. Whenever `--wipe` is passed, typing the exact disk serial is required on every target disk and any other answer aborts without modifying the medium. Because `--inspect` checks the medium before prompting, refusing an existing station medium never registers a station, mints a token, or appends a `started` line to the ledger.
- **Single confirmation:** Prints the target disk, what is currently on the medium (from read-only `--inspect`), station name/host/short ID, bundle release, resolved hardware bench expectations (`RAM`, `fan`, `medium`, `network`, `power`, `mic`), and computed recording-day figures, then asks once before registering on the fleet or touching the disk (requiring `y`/`yes`, or the typed serial or size and model when an override or `--wipe` applies).
- **Fleet registration and offline fallback:** The administration URL is resolved and validated before disk confirmation and before any secret is requested. After confirmation, `write` registers the station (`PUT /api/v1/stations/{station_id}` with `X-Silvasonic-Csrf: 1`) and mints a token bound to that `station_id`. Once the registration request may have reached the server, the station keeps its reserved `station_id` across Ctrl-C, `5xx`, or a lost answer so the next run resumes cleanly; only a `409` conflict releases a fresh reservation before a single byte is written. If the fleet server cannot be reached, its TLS certificate is refused (distinct from other TLS protocol/handshake errors), or it lacks station registration (`404`/`405`), `write` finishes the medium without `identity/fleet.env` or `identity/credentials/fleet-token`, prints the redacted reason, and records `token_status: "pending"` in the ledger. If registration succeeded and the subsequent token request failed without an answer, both the notice and the ledger record that a token may exist on the server (`token_may_exist_on_server: true`), naming the station, the `token: pending` state, and the command that resolves it: `provision.py enrol <batch> --station <name>` once written (or retrying `provision.py write` if the write is interrupted before completion).
- **Least privilege and read-back:** For SD cards and USB enclosures, the root helper (`sudo`) runs twice with no timeout on the `sudo` password prompt (one password prompt via `sudo`'s cache): first read-only (`--inspect`) before confirmation, then to write after confirmation. The writing child locks the disk with `flock`, attempts an exclusive open (`O_EXCL`), and re-reads the disk identity, kernel disk sequence number (`/sys/block/<disk>/diskseq`, where the kernel offers it), partitions (filesystem, label, size, and mount points), contents summary, and station probe before unmounting or writing anything, refusing if the medium changed since it was shown. On automounted media where the kernel answers `EBUSY` to `O_EXCL` while a partition is mounted, the child holds `flock` through the initial comparison, unmounts desktop automounts directly without a second `sudo`, then opens `O_EXCL` and re-compares `diskseq`, partitions (without their mount points), and the station probe before writing a single byte. (For `--rpiboot`, `rpiboot` itself also runs under `sudo` to put the Raspberry Pi 5 into USB mass-storage mode.) It clears sector 0 and both GPT copies, asks the kernel to drop old partitions (`BLKRRPART`), writes `bootsel` (starting at sector 2048), all four slot partitions (`boot-a`, `root-a`, `boot-b`, `root-b`), `/etc/machine-id` in both roots, and `data` (with numeric owners/groups/modes from the bundle's `/etc/passwd` and `/etc/group`) at byte offsets without mounting. Before every read-back — `bootsel`, every slot partition, `root-a`/`root-b` after `/etc/machine-id`, `data`, and both primary and backup GPT table areas — it flushes (`fsync`) and drops the page cache (`POSIX_FADV_DONTNEED`). It verifies every image hash, `e2fsck -fn`, every `data` inode's owner/group/mode, every identity file's bytes (including the SSH host keys and `authorized_keys`), and re-hashes all four slot partitions after `data`. The protective MBR at sector 0 is written **strictly last**, followed by `parse_gpt` verification.
- **Safe interrupt recovery:** Every failure before the first byte is changed on the medium — including staging or key-generation failures, Ctrl-C before the child starts, a cancelled second `sudo`, a reader timeout, a busy device, a failed desktop unmount, a write-protected card, or a medium that changed since it was shown — is a refusal: the medium is untouched, the ledger does not name that medium as interrupted, and any token just minted is revoked. Once step 1 clears the partition table, a kill at any step before the final protective-MBR write leaves the medium with no partition table (blank to the Pi 5 firmware); a kill after step 6 leaves a valid table that resumes cleanly without `--wipe`. In every case, re-running `provision.py write <batch>` automatically resumes that station with the same `station-id`, revokes any prior tokens on the fleet server for that station, and leaves exactly one token on the server. If a retry runs after one or more interrupted writes on other media (excluding refused attempts where no byte was written), `write` warns before confirmation naming every distinct interrupted medium serial that may still carry the station's identity; note that a USB card reader reports its own serial number, which does not name the SD card inserted in it. If a retry runs while the fleet server is unreachable, it warns naming any prior token ID (or possible server token) and instructs running `provision.py enrol <batch> --station <name>` once the server is reachable.
- **Writing several media at once:** Run multiple `provision.py write <batch> --device /dev/sdX` processes in parallel, passing a distinct `--device` to each process; each claims a distinct station under the ledger file lock and holds its own disk exclusively (if another process already holds a disk, it is refused as busy before any byte is written).
- **Physical label:** At the end, `write` prints the station label (`name | host | last 6 chars of station-id`) and the three SSH host key SHA-256 fingerprints recorded in `<batch>.ledger.jsonl`.

Useful flags for `write`: `--station <name>`, `--device <path>`, `--wipe`, `--rpiboot`, `--gadget-dir <dir>`, `--rpiboot-timeout <s>`, `--fleet-admin-url <url>`, `--secret-cmd <cmd>`, `--cache-dir <dir>`, `--model-cache <dir>`, `--keyring <pem>`, `--json`.

---

## 4. First Boot at the Bench (AS-IS)

1. Remove the medium, stick the printed label on the enclosure, insert the medium into the Raspberry Pi 5, attach a microphone and Ethernet, and power on. When Wi-Fi is configured in the batch file, the default hardware expectation requires **both Ethernet and Wi-Fi connected at the same time** so both interfaces are verified at the bench: connect the Ethernet cable at the bench, or set `network = ["wifi"]` under `[defaults.hardware]` or `[stations.hardware]` in the batch file. If a station fails first boot because the cable was unplugged, plug it in and run `silvasonic-slot activate` afterwards.
2. On first database creation, `ConfigSeeder` reads `identity/station-id` and `identity/station-seed.yml` (applying `name`, `latitude`, `longitude`, and `timezone` once without overwriting later changes).
3. At every boot (ordered after `NetworkManager.service` and `systemd-timesyncd.service`, and refreshed via `silvasonic-hardware-inventory.timer`), `silvasonic-hardware-inventory.service` runs read-only `silvasonic-hardware inventory` and writes `/run/silvasonic-hardware/status.json` (`0644`, non-fatal; never blocks boot, trial, commit, or recording).
4. Slot A boots plainly (`autoboot.txt` selects partition 3). `silvasonic-slot-first-boot.service` verifies that the expected number of microphones are recording (Check 1) and that station services are healthy (Check 2), then runs `silvasonic-hardware bench` as a bounded child process writing `/data/update/hardware-check.json`:
   - Checks bootloader build date (`>= 2025-03-10`), installed RAM and bounded memory pattern test, PWM fan ramp (`> 2000 rpm`, driving `cur_state` every 0.5 s without switching the thermal zone policy and restoring `cur_state` on exit, error, `SIGTERM`, `SIGINT`, or `SIGHUP`), 256 MiB write/`fdatasync`/page-cache-drop read-back on `/data` (`>= 10 MiB/s`, skipped below 2 GiB free), 30 s full-core load at lowest CPU/I/O weight (`< 80 °C`, polling undervoltage/throttling flags via sysfs `get_throttled` or rate-limited `vcgencmd get_throttled` throughout load with a fresh closing read, and passing the union to `power`), supply/PoE power (`<N> mA reported` for `poe`), expected NetworkManager interfaces (simultaneously when both Ethernet and Wi-Fi are expected; Ethernet `< 100 Mbit/s` fails, `< 1000 Mbit/s` warns), microphone count/profile match (matching the Controller's rules across all profiles: an ALSA-name-only match yields `warn` with the USB IDs found and does not block slot B only when no other profile claims the device's USB VID:PID; a device claimed by another profile fails) and promoted-segment signal quality across all active `recording` Recorder workspaces (decoded via the release's `soundfile` without opening the microphone; fails with a plain single-line error on decode failure/timeout or if any channel is constant/stuck, waits bounded for a fresh segment after an NTP clock step, and warns on clipping at peak `>= 0.999` across `>= 0.1 %` of samples), duplicate Silvasonic media, and zero lost frames or stalled segment promotion during the bench (within a shared `150 s` active budget plus up to `90 s` for network wait).
   - Any `fail` marks `/data/update/provisioned.json` `failed` (`failed_check: "hardware_<check>"`, or `"hardware_check"` on crash, timeout, unreadable/empty/inconsistent output, or unknown check status), leaves slot B unarmed without rebooting, and lets recording continue. `warn` never blocks.
   - `silvasonic-slot status` prints one plain-English line per `fail` and `warn` with what to do (`--json` emits the full `hardware_check` document). Once fixed, `silvasonic-slot activate` repeats slot-A acceptance including the bench check (wrapped in a transient `systemd-run` unit with `TimeoutStartSec=270` and the lowest CPU/I/O weights when invoked from SSH) and arms slot B. On an already accepted station (where `provisioned.json` has been removed), `silvasonic-hardware bench` can also be re-run by hand over SSH: it wraps itself in the same transient `systemd-run` limits and reuses the station's saved expectations from the previous `/data/update/hardware-check.json` without changing any mark or slot (an explicit `--expected-from <file>` that cannot be read exits with an error before running any check).
   - When slot A and the bench pass, `provisioned.json` records `slot_a_passed`, slot B is armed once (`reboot '0 tryboot'`), and slot B verifies, commits `autoboot.txt`, and removes `provisioned.json`.
   - **Measured on one real Pi 5 (8 GB, NVMe, NVMe + PoE HAT without ID EEPROM, running on PoE alone without a USB-C supply):** One standalone bench run of commit `b621bebd7` (before the `vcgencmd` fallback and before removing thermal policy switching) beside a recording Recorder finished in `43 s` with `overall: warn` (sysfs `get_throttled` absent before M1, and `power = "supply"` expected while the firmware reports `3000 mA` on PoE — with `power = "poe"` that `3000 mA` is `ok`; on its USB-C supply the same board negotiated `5 A`), `memory.peak = 290.7 MiB` inside the `384M` / `512M` limits, zero Recorder restarts/lost frames/gaps, temperature `56.8 °C` -> `74.4 °C` peak under 30 s load (fan at state 3 under normal `step_wise` control), fan `4077` -> `9861 rpm`, NVMe `218.8 MiB/s` write / `340.6 MiB/s` read (`18.3 ms` slowest 4 MiB chunk), fan state restored afterwards, and zero leftover files under `/data/update`. **Not yet proven on real hardware:** a 4 GB board, an SD card, a run with `power = "poe"` expected, the `vcgencmd` fallback and non-policy-switching fan path in a bench run on a Pi, first-boot acceptance itself, or a failing check on physical hardware.
5. If the fleet token was minted during `write`, the station reports to `batch.fleet_url` — including `software.slot` (`booted` + `accepted`) from `/run/silvasonic-slot/status.json` — while staying in the `prepared` lifecycle so bench shutdowns do not trigger silence alarms.

---

## 5. Enrolling Offline Media and Replacing Media (AS-IS)

### Enrol an offline-written medium (`provision.py enrol`, AS-IS)

When a medium was written while the fleet server could not be reached (`token_status: "pending"`), enrol it later once the administration listener is reachable:

```bash
export SILVASONIC_FLEET_ADMIN_URL="https://fleet-admin.example.invalid"
python3 deploy/provision/provision.py enrol path/to/spring-2027.toml --station "Meadow North"
```

What `enrol` checks and does:

- **Same disk discovery, inspection, and safety refusals as `write`:** Validates the batch file and `SILVASONIC_FLEET_ADMIN_URL` before confirmation, discovers the disk (wait-for-new-disk, `--device`, or `--rpiboot`), inspects it read-only via `--inspect`, holds the station claim under the ledger lock and the disk lock in the root child, and asks once showing the disk and station found on it.
- **Strict medium and ledger refusals (nothing written; pre-registration vs. post-registration on mounted media):**
  - On an **unmounted** medium, every ledger and medium check below runs in the parent before confirmation, so any refusal leaves the medium untouched and registers nothing on the fleet server.
  - On a **desktop-automounted** medium (mounted under `/run/media/` or `/media/`), only ledger eligibility and the GPT disk GUID check run before registration. Because a mounted read-write ext4 sets `needs_recovery` on disk, ext4 dirty-flag (`needs_recovery` / `e2fsck -fn`) and ext4 content checks (`station-id`, existing `fleet.env`, required directories) are deferred to the root child after unmounting and dropping the page cache — which runs **after the station has been registered (`prepared`)** and a token has been minted and immediately revoked. The medium still stays untouched and zero tokens remain live on the server.
  - Refuses a station that is `retired`, never written, already holds a `minted` token with no pending revocations, or has an unfinished (`started`) write in the ledger (naming `write`). After an unfinished `replace`, `enrol` still accepts the station's intact prior pending medium (matching the last completed ledger entry's GPT GUID) with a confirmation notice stating that the unfinished replacement is abandoned and its medium must not be used; once a `replace` completes, the old card stays refused.
  - Refuses a medium carrying another station's `identity/station-id`, a medium whose GPT disk GUID does not match the station's current ledger medium (blocking any old card after an online or offline `replace`, even if that card has no `fleet.env`), a medium without an identifier, an unreadable medium, an unfinished medium (missing the six Silvasonic partitions, `/update/state.json`, or `/identity/credentials`), or a medium that already has `identity/fleet.env` on it (unless the ledger still lists `token_status: "pending"` from an interrupted `enrol` or lists unrevoked older tokens from a previous `replace` whose revocation failed).
  - Refuses a `data` ext4 filesystem that was not cleanly unmounted (`needs_recovery` in superblock features, non-`clean` state, or failing read-only `e2fsck -fn`), printing the matching manual recovery remedy (`sudo e2fsck -E journal_only <data-partition>` or clean mount/unmount when only journal recovery is needed, or `sudo e2fsck -f <data-partition>` when the filesystem state is `not clean` or has errors) without modifying or repairing the medium behind your back, because the station may already hold recordings.
- **No-mount credential write and crash safety:** Registers the station (or verifies an already-registered/already-reported station, refusing `retired` or name conflicts). If the unmounted medium already carries its active minted token (still valid on the server) and only older tokens from a failed `replace` revocation remain in the ledger, `enrol` revokes those older tokens on the server without modifying the medium and appends `enrolled`. Otherwise it mints one fresh token **first** (keeping any older server token valid until the medium holds the new one), and invokes the root child (`--enrol-plan`) which repeats every medium check on the opened device (after unmounting any desktop automount and dropping page cache). The child removes any stale `identity/fleet.env` from a prior interrupted `enrol` in its own `debugfs` call, writes `identity/credentials/fleet-token` (`0:0`, `0600`) **first**, drops the page cache and reads it back, and only then writes `identity/fleet.env` (`0:<silvasonic-gid>`, `0640`), followed by a page-cache-dropped `e2fsck -fn` and full stat + byte read-back of both files. No other file, inode owner, or partition changes. Only after read-back succeeds does `enrol` revoke every older token on the server for that station. At no point can the medium hold `fleet.env` without a usable token; any failure before `fleet.env` is written revokes the freshly minted token (or warns naming station, token ID, and `enrol`, and records it in the ledger if revocation fails) while leaving any older token valid, and re-running `enrol` finishes cleanly (including after a stop or read-back mismatch post-`fleet.env`) with one token on the server.
- **Ledger update:** Appends `enrolled` to `<batch>.ledger.jsonl` only after read-back succeeds. The station then counts as written with a token for `check`, `write`, and `replace`.

Useful flags for `enrol`: `--station <name>` (required), `--device <path>`, `--rpiboot`, `--gadget-dir <dir>`, `--rpiboot-timeout <s>`, `--fleet-admin-url <url>`, `--json`.

### Replace a station's medium (`provision.py replace`, AS-IS)

When a station's card or SSD has failed or must be re-imaged while keeping the station's identity and fleet history, write a replacement medium:

```bash
export SILVASONIC_FLEET_ADMIN_URL="https://fleet-admin.example.invalid"
python3 deploy/provision/provision.py replace path/to/spring-2027.toml --station "Meadow North"
```

What `replace` checks and does:

- **Eligibility and identity:** Accepts a station whose ledger state is `written`, `enrolled`, `delivered`, or `replaced` (and resumes an interrupted replacement; a failed or refused `replace` never opens the station back up to a plain `write`), as well as a `started`-only station whose `written` line was lost if the fleet server confirms that identifier has already reported (`write` stays refused naming `replace`). Refuses `retired`, unknown, never-written, or unreported never-finished (`started`-only) stations. Keeps the station's `station-id`, `name`, and `host`; generates a new GPT, `machine-id`, `encryption-key`, SSH host keys, `update/state.json`, `update/provisioned.json`, and fleet token (ADR-0057 §2.5).
- **Target medium rules:** Follows all disk safety rules of `write` and holds the same station claim and exclusive disk lock. A medium carrying the named station's **own** `station-id` is accepted (with or without `--wipe`) only after you type the disk's serial number, after a prompt that states it is the old card, whether recordings were found on it, and that its recordings will be permanently lost. Another station's medium still requires `--wipe` and typing its serial.
- **Fleet server order and failure handling:** Recognises `PUT /stations/{station_id}` answering `409 station_already_reported` for stations in `prepared`, `delivered`, or `reporting` as already registered, while still refusing `409 station_retired` and `409 station_name_taken`. Mints the **new (second) token first**, writes and reads back the replacement medium, and revokes every older token of the station **only after read-back succeeds**. A failed write before read-back completes leaves the old medium's token valid and revokes the newly minted token (or warns naming station, token ID, and command if revocation fails); once read-back has succeeded, a later ledger error or interrupt keeps the newly minted token valid on the finished replacement medium and reports that the medium is finished and verified along with what remains open (best-effort recording any remaining unrevoked older token IDs in the ledger). If revoking an older token fails after the medium is written, `replace` warns naming the token ID and records it in the ledger so the next `replace` or `enrol` of that station revokes it. If the fleet server cannot be reached, `replace` finishes the medium with `token_status: "pending"`, warns that the old medium's token is still valid, and `provision.py enrol <batch> --station <name>` later revokes the old token and installs a fresh one.
- **SSH `known_hosts` and ledger:** Prints the `ssh-keygen -R <host>` command and the three new `<host> <type> <pubkey>` lines that replace the old SSH host keys in `~/.ssh/known_hosts` (and includes them in `--json` output), and appends a `replaced` event to `<batch>.ledger.jsonl` recording both `previous_medium` and the new `medium`.

Useful flags for `replace`: `--station <name>` (required), `--device <path>`, `--wipe`, `--rpiboot`, `--gadget-dir <dir>`, `--rpiboot-timeout <s>`, `--fleet-admin-url <url>`, `--secret-cmd <cmd>`, `--cache-dir <dir>`, `--model-cache <dir>`, `--keyring <pem>`, `--json`.

---

## 6. Check Batch Status (`provision.py status`, AS-IS)

Compare the batch file and `<batch>.ledger.jsonl` against the fleet server without modifying any disk, ledger, or server state (no `sudo`, strictly `GET` requests):

```bash
export SILVASONIC_FLEET_ADMIN_URL="https://fleet-admin.example.invalid"
python3 deploy/provision/provision.py status path/to/spring-2027.toml
```

What `status` shows and checks:

- **One line per batch station, in batch file order:** station name, written timestamp (or `not written` / `interrupted`), token (`on medium`, `pending`, `revoked`, or `-`), server lifecycle (`prepared`, `delivered`, `reporting`, `retired`), last seen (UTC RFC 3339 or `never`), recording (`yes (N/M)` or `no (N/M)`), reported software version, and active A/B slot (`b (accepted)`, `a (unaccepted)`, or `-` when a station does not report `software.slot`). Stations known to the ledger that were removed from the batch file appear after a separate heading (`Stations in ledger no longer in batch:`).
- **One action line per station needing a hand:** names an existing command for every open condition — unwritten (`write`), unfinished or interrupted write (`write`), unfinished replacement (`replace`), written without a token (`enrol`), open token revocation (`enrol`), written or replaced more than 10 minutes ago and not seen (names the **Raspberry Pi 5 bootloader** date >= 2025-03-10 first per ADR-0057 §2.6, then power, network, and microphone), seen but not recording, server/ledger lifecycle disagreement (`deliver`, `retire`, or `replace`), unaccepted slot, or an active `station.duplicate` alert.
- **Safe beside live writes:** `status` does not wait for the ledger write lock, leaves the ledger file untouched byte-for-byte, and tolerates a half-written last line in `<batch>.ledger.jsonl` (printing a warning while still reporting all earlier complete lines).
- **Server unreachable or login refused (`401`/`403`):** still prints the ledger columns and marks server columns `unavailable`; it never claims a station is "not seen" when it could not ask the server.
- **Exit codes and `--json`:**
  - `0`: every station is written, seen, recording, and needs no action.
  - `3`: one or more stations need attention (or the ledger has a half-written last line).
  - `4`: the fleet server could not be reached, refused login, or `SILVASONIC_FLEET_ADMIN_URL` is not configured.
  - `1`: local error (invalid batch file or interior ledger corruption).
  - `--json` emits the same facts with stable keys and all timestamps in UTC RFC 3339 (`Z`).

---

## 7. Deliver Benched Stations (`provision.py deliver`, AS-IS)

After stations have passed first-boot acceptance at the bench, switch them off, wait at least five minutes, and mark them `delivered`:

```bash
export SILVASONIC_FLEET_ADMIN_URL="https://fleet-admin.example.invalid"
python3 deploy/provision/provision.py deliver path/to/spring-2027.toml
```

What `deliver` checks and does:

- **Single confirmation with full plan:** Shows which `prepared` stations will transition to `delivered`, which are already `delivered`/`reporting`, and which stay behind with the exact reason, then asks once (`y`/`yes`) before sending any `PATCH` request.
- **Eligibility guards:** Stations that were never seen, did not record in their last report, have a `pending` token, have an unfinished write/replace or open revocation, or are `retired` stay behind. To deliver one named station whose current medium has not been seen (a station that has never reported, or a replacement medium not yet seen since it was replaced, with a minted token on the medium), pass `--station <name> --unseen`; `deliver` warns once that its first alarm will arm only after its first report from the field. `--unseen` applies only to a station that has never reported or whose replacement medium has not been seen; a station whose current medium already reported without recording stays behind until its microphone is attached and its next report shows it recording.
- **Five-minute quiet guard:** The server refuses any station that reported within the last five minutes (`409 station_recently_reported`). `deliver` prints `still switched on: switch it off, wait five minutes` for that station, continues delivering the remaining eligible stations, and returns exit code `3` (partial) so you know not all stations went. A station that ledger and server both call `retired` does not count as left behind; one that only one of them calls `retired` does, until `retire` has settled it.
- **Order, claims, and crash healing:** Sets `delivered` at the server first (`PATCH /api/v1/stations/{station_id}`), then appends one `delivered` line to `<batch>.ledger.jsonl` while holding the same per-station claims as `write`. Already `delivered` or `reporting` stations are no error (exit `0`), and a lost server answer or crash between server and ledger is healed on the next run with exactly one `delivered` line per delivery.

Useful flags for `deliver`: `--station <name>`, `--unseen` (requires `--station`), `--fleet-admin-url <url>`, `--json`.

---

## 8. Retire a Station (`provision.py retire`, AS-IS)

Permanently retire one station (for example, lost hardware or decommissioned unit) so its tokens are immediately revoked on the fleet server:

```bash
export SILVASONIC_FLEET_ADMIN_URL="https://fleet-admin.example.invalid"
python3 deploy/provision/provision.py retire path/to/spring-2027.toml --station "Meadow North"
```

What `retire` checks and does:

- **Final, one station at a time:** `--station <name>` is required and there is no option to skip confirmation. `retire` displays the station's name, identifier, server lifecycle, and last seen timestamp and asks you to type the station's exact name; any other input changes nothing.
- **Server first, then ledger:** Transitions the station to `retired` at the server (`PATCH /api/v1/stations/{station_id}`), which atomically revokes all of its tokens (`POST /reports` returns `401`, `PUT /stations/{id}` and `POST /station-tokens` return `409`), and then appends `retired` to `<batch>.ledger.jsonl` under the station claim. A lost server answer is healed by the next run with one `retired` line. Afterwards `write`, `enrol`, `replace`, and `deliver` each refuse the station with their own message.
- **Offline-written stations vs. unreachable server:** A station written offline and never enrolled (`404` on the server) can still be retired — `retire` records `retired` in the ledger and notes that nothing was at the server. If the fleet server cannot be reached or refuses login, `retire` refuses and writes nothing.
- **What `retire` does NOT do:**
  - It does **not** wipe the storage medium: the medium keeps its Wi-Fi key and recordings (wipe or destroy the medium and rotate exposed credentials if the card was lost).
  - It does **not** free the station name at the server: the station name stays taken until the station is explicitly deleted at the server (`DELETE /api/v1/stations/{station_id}`).

Useful flags for `retire`: `--station <name>` (required), `--fleet-admin-url <url>`, `--json`.

---

## 9. Fleet Console Views (AS-IS / TO-BE)

- **Fleet Console lifecycle views (AS-IS, ND7):** Filter `prepared` (bench, oldest-first without silence alarm colour), `delivered` (on-the-way), `reporting` (field default), and `retired` stations on `/stations`, filter by group, inspect lifecycle/registration/slot acceptance facts on `/stations/<id>`, and run admin-gated *Mark as delivered* (with the five-minute quiet refusal) and *Retire* (with typed-name confirmation).
- **Hardware inventory and bench display (TO-BE):** Surfacing `/run/silvasonic-hardware/status.json` and `/data/update/hardware-check.json` in the Station API, fleet report, and Fleet Console follows in a later package.
