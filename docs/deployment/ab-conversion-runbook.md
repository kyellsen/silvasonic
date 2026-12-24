# Station A/B Conversion Runbook (Steps 0 to 5)

> **Status:** Partial (Steps 0 to 5 implemented in package AB4a; Steps 6 to 12 follow in package AB4b)
> **Specification:** [ADR-0044 §5](../adr/0044-rollout-and-updates.md#5-amendment-2026-12-22-the-first-station-on-ab-slots)

## Overview (AS-IS)

This runbook guides a single operator who has never run the conversion before through **Steps 0 to 5** of converting a running Raspberry Pi 5 station on an NVMe SSD from its single-root MBR layout to the six-partition GPT layout of ADR-0044 §5.2 — on its own SSD, without inserting an SD card and without standing at the device.

Every command is provided by `deploy/convert/convert.py` (Python standard library only, run as `root` on Debian 13's system Python).

### Safety Rules Before You Begin

1. **Preview before every write.** Every command prints its exact plan first and makes **no changes** until you pass `--apply`. Always run the preview first and read its output.
2. **State file and disk fingerprint.** Conversion state is stored outside the converted directories in `/var/lib/silvasonic-convert/state.json`. Each step refuses to run if the previous step is not `proven`, if off-station copies have not been verified, or if the disk size, partition table, or filesystem identifiers differ from what Step 0 recorded.
3. **You may pause after any step.** Every step from 0 to 5 ends with today's system running and recording. You can stop after any step for an hour, a day, or a month.
4. **Device placeholders.** Replace `<disk>`, `<boot-part>`, and `<root-part>` with the station's NVMe block devices (for example `/dev/nvme0n1`, `/dev/nvme0n1p1`, `/dev/nvme0n1p2`).
5. **Operator window for Step 3 to Step 5.** Steps 3, 4, and 5 modify the filesystem, boot command line, or partition table. Run them only when a person could reach the station with a USB cable and workstation within a day if a rare power cut or firmware issue occurs (ADR-0044 §5.9, question 1).
6. **Keep the recordings of 5 December.** Whenever a command accepts `--keep` (repeatable), pass the path(s) to the recordings of 5 December so they are included in the off-station copies and never removed during Step 3 thinning.

---

## Step 0 — Prepare, Read-Only Inventory, and Off-Station Copies

- **What stops recording:** Only the tarball release update beforehand (about 0.24 s per microphone); `step0`, `copies`, and `verify-copies` do **not** stop recording.
- **Expected duration:** 2 to 5 minutes for `step0` (dominated by the timed read-only filesystem check), plus network transfer time to copy the backup archive off the station.
- **The way back:** Nothing is changed on the disk or root filesystem.

### 1. Preview and run Step 0

First update the station on the tarball path to the target release (including ADR-0056 P3, P4, and P6b). That release carries `/etc/silvasonic/station-id`, the marker-gated `silvasonic-network-helper.service`, the identity commands (`init-identity`, `set-gateway-login`, `set-fleet`, `set-network-helper`), and the Janitor's `remove-paths` command, because Step 3 thins through it; check it with `/opt/silvasonic/current/venv/bin/python -m silvasonic.processor.janitor remove-paths --help`.

The conversion tool is no part of a release. Copy it from a checkout of the repository at the tag of that release, and run every command below from the directory you copied it into:

```bash
rsync -a --mkpath deploy/convert/ <station>:silvasonic/deploy/convert/
```

Then inspect the station read-only:

```bash
sudo python3 deploy/convert/convert.py \
  --disk <disk> --boot-part <boot-part> --root-part <root-part> \
  step0
```

Read the printed plan, then write the Step 0 report and state under `/var/lib/silvasonic-convert/`:

```bash
sudo python3 deploy/convert/convert.py \
  --disk <disk> --boot-part <boot-part> --root-part <root-part> \
  --apply step0
```

**What must be seen before moving on:**

- Exit code `0` (no hard blockers). If Step 0 exits with code `4` (`HARD BLOCKERS FOUND`), stop immediately and resolve the named blocker (`uid_450_taken`, `ext4_unshrinkable_feature`, `memory_too_small`, `unrewritable_mbr_reference`, `wifi_interface_name_change`, or `unsupported_logical_sector_size` for non-512-byte 4Kn disks).
- Note `fsck_ro_elapsed_s` in `/var/lib/silvasonic-convert/step0_report.json`. Multiply the VM rehearsal's Step 3 shrink time by `(station fsck_ro_elapsed_s / vm fsck_ro_elapsed_s)` to set your **3x silence threshold** before Step 3 (ADR-0044 §5.6).
- Review `crontabs`, `changed_package_files`, `services` (`rpi-connect`, `silvasonic-network-helper`), and `kernel_watchdog` in the report.

### 2. Take copies and verify them on another machine

Stage copies in a directory off the converted disk (or pass `--fetch-from-here` if staging temporarily on the station before transferring them to your workstation with `rsync`/`scp`). Include the recordings of 5 December with repeatable `--keep`:

```bash
sudo python3 deploy/convert/convert.py \
  --disk <disk> \
  copies --dest <copies-dir> \
  --keep <path-to-5-december-recordings> \
  --fetch-from-here
```

Then run with `--apply`:

```bash
sudo python3 deploy/convert/convert.py \
  --disk <disk> --apply \
  copies --dest <copies-dir> \
  --keep <path-to-5-december-recordings> \
  --fetch-from-here
```

Transfer `<copies-dir>` off the station to your workstation (and remove any temporary staging directory on the station once verified). On the **workstation**, run:

```bash
python3 deploy/convert/convert.py --allow-non-root \
  verify-copies --copies-dir <fetched-copies-dir>
```

**What must be seen before moving on:**

- `Verified <N> file(s) ... (SQLite integrity_check=ok).`
- A 64-character `Verification receipt: <receipt-sha256>`.

Record that receipt back on the station (Step 1 onwards refuses until this succeeds):

```bash
sudo python3 deploy/convert/convert.py --apply \
  verify-copies --record-receipt <receipt-sha256>
```

Confirm with `sudo python3 deploy/convert/convert.py --disk <disk> status` that `Copies verified: True` and `Step 0 (step0): proven`.

---

## Step 1 — Dry Run of the Memory System

- **What stops recording:** Recording stops for the entire memory-system session.
- **Expected duration:** 3 to 5 minutes (20 minutes maximum, enforced automatically by the dead-man timer).
- **The way back:** Nothing to undo. A plain reboot (or the 20-minute dead-man timer if SSH/Wi-Fi does not come up) returns directly to today's system.

The memory system is made of whole Debian packages, taken from today's system by its own package database, on a tmpfs of its own (about 170 MiB). Two nets catch a session that goes wrong: the dead-man timer inside it, and the hardware watchdog, which resets the board after 60 seconds when the memory system does not start at all.

### 1. Build `/run/nextroot` and enter it via `systemctl soft-reboot`

Preview first:

```bash
sudo python3 deploy/convert/convert.py \
  --disk <disk> --root-part <root-part> \
  step1 --phase prepare
```

Apply (builds `/run/nextroot`, verifies the derived ELF library closure, enables the 20-minute dead-man timer, turns off swap, and executes `systemctl soft-reboot`):

```bash
sudo python3 deploy/convert/convert.py \
  --disk <disk> --root-part <root-part> \
  --apply step1 --phase prepare
```

### 2. Reconnect over SSH and verify read-only

Reconnect to the station over SSH. Your SSH client **must accept the pinned host keys without a warning**. Inside the memory system, run the strictly read-only verification (state is staged at `/etc/silvasonic-convert` so `/run` carried across `soft-reboot` cannot shadow it; this **never stops** the dead-man timer and passes `-n` to `e2fsck`):

```bash
sudo python3 /opt/silvasonic-convert/convert.py \
  --state-dir /etc/silvasonic-convert \
  --disk <disk> --root-part <root-part> \
  step1 --phase verify
```

Then run with `--apply` and note the printed **proof token**; the station reboots 10 seconds after it. Before the check the tool releases what still holds the old root: a swap file on it backs a loop device, and that one a zram device, which `swapoff` leaves in place. When the partition stays in use the tool says so and writes nothing, and step 3 must not be started:

```bash
sudo python3 /opt/silvasonic-convert/convert.py \
  --state-dir /etc/silvasonic-convert \
  --disk <disk> --root-part <root-part> \
  --apply step1 --phase verify
```

### 3. Confirm Step 1 on the host after reboot

Because `/run/nextroot` lives in RAM, persist the proof into `/var/lib/silvasonic-convert/state.json` once today's system is back online:

```bash
sudo python3 deploy/convert/convert.py \
  --apply step1 --phase confirm --proof <proof-token>
```

**What must be seen before moving on:**

- SSH connected cleanly with the pinned host keys.
- `step1 --phase verify` confirmed `<root-part>` was completely unmounted (checked via `/proc/mounts`, A-25) and strictly read-only `e2fsck -f -n` reported `clean` (exit `0`, no writes).
- The station rebooted back into today's system and resumed recording.
- `status` shows `Step 1 (step1): proven` after running `step1 --phase confirm`.
- Note the measured dry-run duration.

---

## Step 2 — Migrate the Station User and Group to 450

- **What stops recording:** Station services (`silvasonic.target` and Recorders) are stopped during the ownership walk and restarted automatically when finished.
- **Expected duration:** 1 to 2 minutes (estimated; verify against the VM measurement).
- **The way back:** Run `step2-rollback` (uses the exact same engine with `450` and the original UID/GID exchanged). If interrupted by a power cut mid-walk, simply re-run `step2 --apply` to complete it.

- **Your session ends.** Where you sign in with the station's own account, its sessions carry the old number and have to go. The tool says so, waits ten seconds, ends them and goes on by itself as `silvasonic-convert-step2-run.service`. Sign in again and follow its journal. During the step sshd also reads a copy of your keys that belongs to root (`/etc/ssh/silvasonic-convert-keys`), so that you can sign in at every moment, also after a power cut in the middle; the finished step removes it.
- **After a power cut in the middle nothing records** until the step is run again: half of the files belong to the old number. Sign in and run it again at once; it goes on where it stopped.

### 1. Preview and apply Step 2

```bash
sudo python3 deploy/convert/convert.py --disk <disk> step2
sudo python3 deploy/convert/convert.py --disk <disk> --apply step2
```

**What must be seen before moving on:**

- `status` shows `Step 2 (step2): proven`.
- `sudo journalctl -u silvasonic-convert-step2-run` ends without an error, if the step ran detached.
- `id silvasonic` reports `uid=450(silvasonic) gid=450(silvasonic)`.
- `stat -c '%u:%g %a' /var/lib/silvasonic/network-helper` reports `0:0 700` (stayed root-owned).
- Station services and the Recorders that ran before are active and writing new segments. The tool starts the Recorders by name, since udev starts them only when a microphone appears; a `WARNING: not recording after the restart` names one that did not come up.

### Way back from Step 2

```bash
sudo python3 deploy/convert/convert.py --disk <disk> step2-rollback
sudo python3 deploy/convert/convert.py --disk <disk> --apply step2-rollback
```

---

## Step 3 — Thin the Tail and Shrink the ext4 Filesystem

- **What stops recording:** Thinning runs while the station records. Recording stops once you enter the memory system until the station reboots after `resize2fs`.
- **Expected duration:** 5 to 15 minutes inside the memory system (compute your exact 3x silence limit from Step 0's `fsck_ro_elapsed_s` and the VM's Step 3 timing).
- **The way back:** None needed before Step 5 — the partition table is untouched and today's system boots cleanly on the smaller filesystem. If you wish to grow ext4 back to fill partition 2 before Step 5, run `step3-rollback --apply`.

> **Critical risk note:** A power cut *during* `resize2fs` is the one window where the filesystem can be damaged. In the rehearsal, a cut before the last few percent of the writes left the old filesystem intact, and a cut within them left one that does not mount until it is repaired. The initramfs of today's system runs `e2fsck -y` on the root at every boot, and the same command repaired the rehearsal's damaged filesystem completely. Give the station the time of a full check (three times Step 0's `fsck_ro_elapsed_s`) before you touch it. Only if that fails is a repair at a workstation or a reflash from your verified copies needed. Keep the tail below 2 GiB so this window stays short.
>
> **After such a cut**, sign in to today's system and start Step 3 again with `--phase prepare`, also where the filesystem already has its new size: without a proof token the step is not done.

### 1. Thin the tail and enter the memory system

Always pass `--keep` for the recordings of 5 December (repeatable for multiple paths):

```bash
sudo python3 deploy/convert/convert.py \
  --disk <disk> --root-part <root-part> \
  step3 --phase prepare \
  --keep <path-to-5-december-recordings>
```

Preview the thinning and memory-system plan first (before thinning runs, the preview reports the current tail size even if it is above 2 GiB). Then run with `--apply` to thin through the Janitor, verify the post-thinning remaining tail is **at or below 2 GiB** (the tool refuses to proceed above 2 GiB), build `/run/nextroot`, and soft-reboot. Only recordings are removed: other files behind the new end are listed by name and size in the plan when the tail is above the limit:

```bash
sudo python3 deploy/convert/convert.py \
  --disk <disk> --root-part <root-part> \
  --apply step3 --phase prepare \
  --keep <path-to-5-december-recordings>
```

### 2. Confirm inside the memory system and run the shrink

Reconnect over SSH into the memory system. Preview the shrink plan:

```bash
sudo python3 /opt/silvasonic-convert/convert.py \
  --state-dir /etc/silvasonic-convert \
  --disk <disk> --root-part <root-part> \
  step3 --phase execute
```

Start the shrink with explicit `--confirm-memroot` and `--apply`. Before touching the disk, the tool arms an independent PID 1 fallback reboot timer (`systemd-run`, timeout scaled from Step 0's `fsck_ro_elapsed_s`, 30 to 360 minutes), then as its **last act before the first write** stops the 20-minute dead-man timer and verifies it is inactive. It ignores `SIGHUP` and `SIGINT`, spawns `e2fsck -f -p` and `resize2fs` in a detached session (`start_new_session=True`), runs `e2fsck -f -p` -> `resize2fs` -> `e2fsck -f -p`, prints a **Step 3 proof token** only if the post-shrink check passed, and reboots automatically whether it succeeded or failed:

```bash
sudo python3 /opt/silvasonic-convert/convert.py \
  --state-dir /etc/silvasonic-convert \
  --disk <disk> --root-part <root-part> \
  --apply step3 --phase execute --confirm-memroot
```

### 3. Confirm Step 3 on the host after reboot

Because `/run/nextroot` lives in RAM, verify the shrunk block count and the clean **proof token** printed by `step3 --phase execute` to record Step 3 (and its measured duration) in `/var/lib/silvasonic-convert/state.json` once today's system is back online. If `step3 --phase execute` did not print a proof token (because `resize2fs` or the post-shrink `e2fsck` failed), do **not** proceed — inspect the failure first. The memory system also leaves the token on the disk (`/var/lib/silvasonic-convert/step3.proof`); where it did, `--proof` may be left out, for example after a lost connection:

```bash
sudo python3 deploy/convert/convert.py \
  --disk <disk> --root-part <root-part> \
  --apply step3 --phase confirm --proof <proof-token>
```

**What must be seen before moving on:**

- The station reboots back into today's system within your 3x scaled silence threshold and resumes recording.
- `dumpe2fs -h <root-part>` shows `Block count` equal to `target_layout.new_fs_blocks` in `/var/lib/silvasonic-convert/state.json` (strictly smaller than partition 2's future GPT size).
- `step3 --phase confirm` succeeds and `status` shows `Step 3 (step3): proven` and `Disk fingerprint: MATCH`.

### Optional way back from Step 3 (before Step 5)

```bash
sudo python3 deploy/convert/convert.py --disk <disk> --root-part <root-part> step3-rollback
sudo python3 deploy/convert/convert.py --disk <disk> --root-part <root-part> --apply step3-rollback
```

---

## Step 4 — Leave the MBR Identifier (UUID Root and `/etc/fstab`)

- **What stops recording:** One plain reboot (about 20 seconds).
- **Expected duration:** Under 1 minute including the reboot.
- **The way back:** Run `step4-rollback --apply` to write the saved `cmdline.txt`, `/etc/fstab`, and any other Step 0 files back in safe order.

The tool refuses this step when today's system booted without an initramfs: the kernel alone finds a root by `PARTUUID=`, never by `UUID=`.

It also switches `cloud-init` off (`/etc/cloud/cloud-init.disabled`). Its seed lies on the boot partition; where it no longer finds it, it treats the station as a new machine and gives it new SSH host keys. The way back removes the file again, unless it was there before.

### 1. Unmount `/boot/firmware`, preview, and apply Step 4

Because Step 4 writes `cmdline.txt` in place on the FAT32 boot partition (data sector first, directory entry second, leaving `root=` intact even on a power cut between the two writes), unmount `/boot/firmware` first so the kernel FAT cache does not conflict with raw sector writes:

```bash
sudo umount /boot/firmware
sudo python3 deploy/convert/convert.py \
  --disk <disk> --boot-part <boot-part> --root-part <root-part> \
  step4
```

Apply and remount `/boot/firmware`:

```bash
sudo python3 deploy/convert/convert.py \
  --disk <disk> --boot-part <boot-part> --root-part <root-part> \
  --apply step4
sudo mount /boot/firmware
```

Reboot once to prove today's initramfs boots from `root=UUID=...` while the disk still carries its MBR:

```bash
sudo systemctl reboot
```

**What must be seen before moving on:**

- The station comes back online and records normally.
- `cat /proc/cmdline` shows `root=UUID=<root-fs-uuid>` and no `PARTUUID=<mbr-id>`.
- `cat /etc/fstab` uses `UUID=` for both `/` and `/boot/firmware`.
- `status` shows `Step 4 (step4): proven`.

### Way back from Step 4

```bash
sudo umount /boot/firmware
sudo python3 deploy/convert/convert.py \
  --disk <disk> --boot-part <boot-part> \
  --apply step4-rollback
sudo mount /boot/firmware
sudo systemctl reboot
```

---

## Step 5 — Write the Six-Partition GPT

- **What stops recording:** One plain reboot (about 20 seconds).
- **Expected duration:** Under 1 minute including the reboot.
- **The way back:** Run `step5-rollback --apply`, which writes the saved original sector 0 back first (synced), then clears both primary and backup GPT copies.

### 1. Preview and apply Step 5

Step 5 writes **only** the partition table in ADR-0044 §5.6 order (backup GPT entries -> backup GPT header -> primary GPT entries -> primary GPT header -> protective MBR at sector 0 last). Partitions 3 to 6 are created as table entries only; nothing in the freed room is formatted yet.

```bash
sudo python3 deploy/convert/convert.py --disk <disk> --root-part <root-part> step5
sudo python3 deploy/convert/convert.py --disk <disk> --root-part <root-part> --apply step5
```

Reboot once so the Raspberry Pi 5 firmware boots from the GPT and the kernel discovers partitions 3 to 6:

```bash
sudo systemctl reboot
```

**What must be seen before moving on:**

- The station boots cleanly from the GPT and resumes recording.
- `sudo sfdisk -d <disk>` shows `label: gpt` with 6 partitions in exact order:
  1. `bootsel` (512 MiB, Basic Data, same start as old partition 1)
  2. `data` (Linux filesystem, same start as old partition 2)
  3. `boot-a` (512 MiB, Basic Data)
  4. `boot-b` (512 MiB, Basic Data)
  5. `root-a` (12 GiB, Linux filesystem)
  6. `root-b` (12 GiB, Linux filesystem)
- `status` shows `Step 5 (step5): proven` and `Disk fingerprint: MATCH`.

### Way back from Step 5

```bash
sudo python3 deploy/convert/convert.py --disk <disk> --root-part <root-part> step5-rollback
sudo python3 deploy/convert/convert.py --disk <disk> --root-part <root-part> --apply step5-rollback
sudo systemctl reboot
```

---

## Steps 6 to 12 (TO-BE — Package AB4b)

Steps 6 to 12 (formatting `boot-a` as slot A, staging the A/B image into slot B, firmware trials, committing slot B, first local update, and retiring today's system) are added to the same tool and runbook by package **AB4b** (ADR-0044 §5.8).

---

## Repairs at a Workstation (ADR-0044 §5.6)

If the station fails to come back after a step (signaled by the fleet silence alarm or after exceeding the 3x silence window in Step 3):

1. **First cycle power.** Until Step 3 (and after any failed trial in Steps 8–10), power-cycling boots today's system directly.
2. **If power-cycling does not recover the station**, connect the board to a workstation over USB in mass-storage mode (`rpiboot`, see `scripts/flash_station.py`) so the NVMe SSD appears as a block device on the workstation, and apply the matching repair below before considering a full reflash:

| What failed | Repair at a workstation | What makes it rare |
| --- | --- | --- |
| **Step 3:** filesystem damaged by a power cut during `resize2fs` | Run `e2fsck -f` on partition 2 from the workstation; if it cannot be repaired cleanly, flash the stock system and restore your verified copies (recordings of 5 December are preserved in the copies; the ring buffer is lost) | Minutes of exposure after thinning below 2 GiB |
| **Step 4:** new `cmdline.txt` does not find the root | Mount partition 1 on the workstation and write the saved `boot/cmdline.txt` from your verified copies back into place | Generated from `dumpe2fs` UUID, verified by readback, and exercised in the VM |
| **Step 5:** firmware does not boot a GPT from this SSD (A-1) | Confirm the USB block device is the station's SSD and currently holds the GPT (`sfdisk -d <usb-disk>`). From your verified off-station copies, write the first 512 bytes of `disk/disk_first_1mib.bin` back to LBA 0 and sync (`dd if=disk/disk_first_1mib.bin of=<usb-disk> bs=512 count=1 conv=fsync`), **then** zero the primary GPT (LBA 1..33: `dd if=/dev/zero of=<usb-disk> bs=512 seek=1 count=33 conv=fsync`) and the backup GPT (last 33 sectors) | Published Raspberry Pi 5 A/B setups use GPT on NVMe |
| **Step 6 (AB4b):** firmware does not follow `autoboot.txt` to partition 3 | Mount partition 1 on the workstation and delete `autoboot.txt` | Partition 3 is booted once by number before `autoboot.txt` is written |
| **After Step 9 (AB4b):** a confirmed slot fails later | Mount partition 1 on the workstation and point `[all]` in `autoboot.txt` at the other slot (`3` or `4`); the switcher's guard adopts it on next boot | Local acceptance check before commit |
