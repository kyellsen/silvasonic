# Provisioning New Stations

> **Status:** Partial — **AS-IS** for batch validation (`check`), writing and verifying SD cards and NVMe SSDs (`write`), fleet pre-registration and bound token minting, and first-boot slot A/B acceptance; **TO-BE** for batch lifecycle commands (`status`, `deliver`, `enrol`, `replace`, `retire`) and Fleet Console lifecycle views.
> **Specification:** [ADR-0057: Provisioning New Stations](../adr/0057-provisioning-new-stations.md)

This page walks an operator from a blank SD card or NVMe SSD to a recording A/B station registered in the fleet, using `deploy/provision/provision.py` on a Linux workstation (Python 3.12+, standard library only).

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

[[stations]]
name = "Meadow North"

[[stations]]
name = "Brook West"
host = "silvasonic-brook-west"
latitude = 54.05
longitude = 10.12
microphones_expected = 2
```

- **Secret resolution:** Set `SILVASONIC_PROVISION_SECRET_CMD` (or pass `--secret-cmd` to `write`) to a command invoked as `<command> <kind> <ref>` (`kind` is `gateway_login` or `wifi`) returning JSON on stdout (`{"user": "...", "password_hash": "$2b$..."}` or `{"ssid": "...", "psk": "..."}`). Without a command, `write` prompts interactively without echo.
- **Fleet administration listener:** `batch.fleet_url` is the public URL that stations report to. The fleet server's **administration listener** URL is never placed in the batch file; set `SILVASONIC_FLEET_ADMIN_URL` or pass `--fleet-admin-url <url>` when running `write`.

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
  - Refuses an existing Silvasonic station medium containing a `station-id` or recordings (inspected read-only via `--inspect` and `debugfs` without mounting, before confirmation) unless `--wipe` is passed and you type the disk serial. Whenever `--wipe` is passed, typing the exact disk serial is required on every target disk and any other answer aborts without modifying the medium. Because `--inspect` checks the medium before prompting, refusing an existing station medium never registers a station, mints a token, or appends a `started` line to the ledger.
- **Single confirmation:** Prints the target disk, what is currently on the medium (from read-only `--inspect`), station name/host/short ID, bundle release, and computed recording-day figures, then asks once before registering on the fleet or touching the disk (requiring `y`/`yes`, or the typed serial or size and model when an override or `--wipe` applies).
- **Fleet registration and offline fallback:** Registers the station (`PUT /api/v1/stations/{station_id}` with `X-Silvasonic-Csrf: 1`) and mints a token bound to that `station_id`. A `409` conflict stops before a single byte is written. If the fleet server cannot be reached (or is too old and answers `404`/`405`), `write` finishes the medium without `identity/fleet.env` or `identity/credentials/fleet-token`, prints a one-sentence notice, and records `token_status: "pending"` in the ledger.
- **Least privilege and read-back:** For SD cards and USB enclosures, the root helper (`sudo`) runs twice (one password prompt via `sudo`'s cache): first read-only (`--inspect`) before confirmation, then to write after confirmation. The writing child re-reads the disk facts itself, refuses if identity, size, mounts, or inspected contents changed since confirmation, unmounts any desktop automounts inside that same child, and opens the disk exclusively (`O_EXCL` + `flock`). (For `--rpiboot`, `rpiboot` itself also runs under `sudo` to put the Raspberry Pi 5 into USB mass-storage mode.) It clears sector 0 and both GPT copies, asks the kernel to drop old partitions (`BLKRRPART`), writes `bootsel` (starting at sector 2048), all four slot partitions (`boot-a`, `root-a`, `boot-b`, `root-b`), `/etc/machine-id` in both roots, and `data` (with numeric owners/groups/modes from the bundle's `/etc/passwd` and `/etc/group`) at byte offsets without mounting. It verifies every image hash (with page cache dropped), `e2fsck -fn`, every `data` inode's owner/group/mode, every identity file's bytes, and re-hashes all four slot partitions after `data`. The protective MBR at sector 0 is written **strictly last**, followed by `parse_gpt` verification.
- **Safe interrupt recovery:** If `write` stops or is killed after `started` is recorded (such as right after fleet registration, token minting, or while staging files) and before the writing child clears the partition table, the medium is left as it was. Once step 1 clears the partition table, a kill at any step before the final protective-MBR write leaves the medium with no partition table (blank to the Pi 5 firmware); a kill after step 6 leaves a valid table that resumes cleanly without `--wipe`. In every case, re-running `provision.py write <batch>` automatically resumes that station with the same `station-id`, revokes any prior tokens on the fleet server for that station, and leaves exactly one token on the server. If a retry targets a medium with a different serial than an interrupted run (excluding refused or busy attempts where no byte was written), `write` warns before confirmation; if a retry runs while the fleet server is unreachable, it warns naming any prior token ID that still needs revocation.
- **Writing several media at once:** Run multiple `provision.py write <batch> --device /dev/sdX` processes in parallel, passing a distinct `--device` to each process; each claims a distinct station under the ledger file lock and holds its own disk exclusively (if another process already holds a disk, it is refused as busy before any byte is written).
- **Physical label:** At the end, `write` prints the station label (`name | host | last 6 chars of station-id`) and the three SSH host key SHA-256 fingerprints recorded in `<batch>.ledger.jsonl`.

Useful flags for `write`: `--station <name>`, `--device <path>`, `--wipe`, `--rpiboot`, `--gadget-dir <dir>`, `--rpiboot-timeout <s>`, `--fleet-admin-url <url>`, `--secret-cmd <cmd>`, `--cache-dir <dir>`, `--model-cache <dir>`, `--keyring <pem>`, `--json`.

---

## 4. First Boot at the Bench (AS-IS / TO-BE)

1. Remove the medium, stick the printed label on the enclosure, insert the medium into the Raspberry Pi 5, attach a microphone and Ethernet (or rely on the configured Wi-Fi), and power on (**AS-IS**).
2. Slot A boots plainly (`autoboot.txt` selects partition 3). `silvasonic-slot-first-boot.service` verifies that the expected number of microphones are recording, records slot A as passed in `/data/update/provisioned.json`, arms slot B once (`reboot '0 tryboot'`), and verifies and commits slot B before removing the mark (**AS-IS**).
3. If the fleet token was minted during `write`, the station reports to `batch.fleet_url` while staying in the `prepared` lifecycle so bench shutdowns do not trigger silence alarms (**AS-IS**).
4. Surfacing `software.slot` (`booted_slot` + `accepted`) in the Station API and applying `identity/station-seed.yml` on first database creation arrive in the next package (**TO-BE**, ND6).

---

## 5. Batch Tracking and Lifecycle (TO-BE)

The following commands and views are planned in upcoming packages (ADR-0057 §2.1, §2.7, §6):

- **`provision.py status <batch>` (TO-BE, ND4):** Compare the batch ledger against the fleet server (written, first seen, recording count, release, active slot).
- **`provision.py deliver <batch>` (TO-BE, ND4):** Mark benched stations as `delivered` once powered off for at least five minutes so field silence alarms arm on the first field report.
- **`provision.py enrol <name>` (TO-BE, ND4):** Register an offline-written medium (`token_status: "pending"`) later and write `fleet.env` and `fleet-token` via `debugfs -w` without mounting.
- **`provision.py replace <name>` and `retire <name>` (TO-BE, ND4):** Write a replacement card keeping the same `station-id` while revoking the dead medium's token, or permanently retire a station.
- **Fleet Console lifecycle views (TO-BE, ND7):** Filter prepared, delivered, reporting, and retired stations and show bench acceptance status.
