# Station A/B Conversion Runbook (Steps 0 to 12)

> **Status:** Implemented (AS-IS — Steps 0 to 5 in AB4a; Steps 6 to 12 in AB4b)
> **Specification:** [ADR-0044 §5](../adr/0044-rollout-and-updates.md#5-amendment-2026-12-22-the-first-station-on-ab-slots)

## Overview (AS-IS)

This runbook guides a single operator who has never run the conversion before through **Steps 0 to 12** of converting a running Raspberry Pi 5 station on an NVMe SSD from its single-root MBR layout to the six-partition GPT A/B slot layout of ADR-0044 §5.2 — on its own SSD, without inserting an SD card and without standing at the device.

Every command is provided by `deploy/convert/convert.py` (Python standard library only, run as `root` on Debian 13's system Python), reusing the switcher modules in `deploy/slot/`.

### Safety Rules Before You Begin

1. **Preview before every write.** Every command prints its exact plan first and makes **no changes** until you pass `--apply`. Always run the preview first and read its output.
2. **State file and disk fingerprint.** Conversion state is stored at the root of partition 2 in `/silvasonic-convert/state.json` on today's system (and accessed at `/data/silvasonic-convert` once booted into an A/B image slot; pass `--state-dir /data/silvasonic-convert` when running from slot B or slot A). Step 11 never moves `/data/silvasonic-convert` and Step 12 never touches it. Each step refuses to run if the previous step is not `proven`, if off-station copies have not been verified, or if the disk size, partition table, or filesystem identifiers differ from what Step 0 recorded.
3. **You may pause after any step.** Every step from 0 to 12 ends with a confirmed system running and recording. You can stop after any step for an hour, a day, or a month.
4. **Device placeholders.** Replace `<disk>`, `<boot-part>`, `<root-part>`, `<boot-a-part>`, `<boot-b-part>`, and `<root-b-part>` with the station's NVMe block devices (for example `/dev/nvme0n1`, `/dev/nvme0n1p1`, `/dev/nvme0n1p2`, `/dev/nvme0n1p3`, `/dev/nvme0n1p4`, `/dev/nvme0n1p6`).
5. **Operator window for Step 3 to Step 6, Step 8 (`no-root`), and Step 9.** Steps 3, 4, 5, 6, Step 8's final `no-root` watchdog trial, and Step 9 change the filesystem, boot command line, partition table, or `autoboot.txt`, or test hardware watchdog recovery. Run them only when a person could reach the station with a USB cable and workstation (or cycle power if the watchdog fails in `no-root`) within a day (ADR-0044 §5.6, §5.7, §5.9).
6. **Keep the recordings of 5 December (and any external archive directory).** Pass `--keep` (repeatable) in Step 0 (`step0` / `copies`) — either recording paths inside the recorder directory or an absolute top-level directory on the root filesystem outside the recorder directory (for example `/old-disk-20261205`). Step 0 records them in `state.json`; Steps 3 and 11 reuse that recorded list automatically when `--keep` is omitted, and refuse if an explicit `--keep` leaves out any recorded entry. Step 11 moves kept recording pairs (both `raw_path` and `processed_path`) and kept external directories into `/data/kept/`, which Step 12 never touches.
7. **Leftover temporary mounts after a hard kill.** If `convert.py` is killed by `SIGKILL` or a dropped SSH session while mounting `boot-a`, `boot-b`, `root-b`, or `bootsel`, the next run refuses with `currently mounted`. Unmount the leftover temporary mountpoint (`sudo umount /run/silvasonic-convert/mnt-*`) and re-run the command.

---

## Step 0 — Prepare, Read-Only Inventory, and Off-Station Copies

- **What stops recording:** Only the tarball release update beforehand (about 0.24 s per microphone); `step0`, `copies`, and `verify-copies` do **not** stop recording.
- **Expected duration:** 2 to 5 minutes for `step0` (dominated by the timed read-only filesystem check), plus network transfer time to copy the backup archive off the station.
- **The way back:** Nothing is changed on the disk or root filesystem.

### 1. Preview and run Step 0

First update the station on the tarball path to the target release (including ADR-0056 P3, P4, and P6b). That release carries `/etc/silvasonic/station-id`, the marker-gated `silvasonic-network-helper.service`, the identity commands (`init-identity`, `set-gateway-login`, `set-fleet`, `set-network-helper`), and the Janitor's `remove-paths` command, because Step 3 thins through it; check it with `/opt/silvasonic/current/venv/bin/python -m silvasonic.processor.janitor remove-paths --help`.

The conversion tool is no part of a release. Copy `deploy/convert/`, `deploy/slot/`, and `deploy/image/persistence.tsv` (alongside `deploy/convert/`) from a checkout of the repository at the tag of that release, and run Steps 0 to 7 from the directory you copied them into (Step 7 then stages a self-contained copy of the tool and its slot library into `/silvasonic-convert/` so Steps 8 to 12 need no checkout):

```bash
rsync -a --mkpath deploy/convert/ <station>:silvasonic/deploy/convert/
rsync -a --mkpath deploy/slot/ <station>:silvasonic/deploy/slot/
rsync -a --mkpath deploy/image/persistence.tsv <station>:silvasonic/deploy/convert/persistence.tsv
```

Then inspect the station read-only (passing repeatable `--keep` for any recordings of 5 December or external top-level archive directories such as `/old-disk-20261205`):

```bash
sudo python3 deploy/convert/convert.py \
  --disk <disk> --boot-part <boot-part> --root-part <root-part> \
  step0 --keep <path-to-5-december-recordings>
```

Read the printed plan, then write the Step 0 report and state under `/silvasonic-convert/`:

```bash
sudo python3 deploy/convert/convert.py \
  --disk <disk> --boot-part <boot-part> --root-part <root-part> \
  --apply step0 --keep <path-to-5-december-recordings>
```

**What must be seen before moving on:**

- Exit code `0` (no hard blockers). If Step 0 exits with code `4` (`HARD BLOCKERS FOUND`), stop immediately and resolve the named blocker (`uid_450_taken`, `ext4_unshrinkable_feature`, `memory_too_small`, `unrewritable_mbr_reference`, `wifi_interface_name_change`, or `unsupported_logical_sector_size` for non-512-byte 4Kn disks).
- Review any printed non-Debian top-level entries on the root filesystem (`unknown_top_level_entries` in `step0_report.json`): Step 11 will refuse to proceed unless each one is either named with `--keep /<name>` or removed beforehand.
- Note `fsck_ro_elapsed_s` in `/silvasonic-convert/step0_report.json`. Multiply the VM rehearsal's Step 3 shrink time by `(station fsck_ro_elapsed_s / vm fsck_ro_elapsed_s)` to set your **3x silence threshold** before Step 3 (ADR-0044 §5.6).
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

Because `/run/nextroot` lives in RAM, persist the proof into `/silvasonic-convert/state.json` once today's system is back online:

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

Because `/run/nextroot` lives in RAM, verify the shrunk block count and the clean **proof token** printed by `step3 --phase execute` to record Step 3 (and its measured duration) in `/silvasonic-convert/state.json` once today's system is back online. If `step3 --phase execute` did not print a proof token (because `resize2fs` or the post-shrink `e2fsck` failed), do **not** proceed — inspect the failure first. The memory system also leaves the token on the disk (`/silvasonic-convert/step3.proof`); where it did, `--proof` may be left out, for example after a lost connection:

```bash
sudo python3 deploy/convert/convert.py \
  --disk <disk> --root-part <root-part> \
  --apply step3 --phase confirm --proof <proof-token>
```

**What must be seen before moving on:**

- The station reboots back into today's system within your 3x scaled silence threshold and resumes recording.
- `dumpe2fs -h <root-part>` shows `Block count` equal to `target_layout.new_fs_blocks` in `/silvasonic-convert/state.json` (strictly smaller than partition 2's future GPT size).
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

## Steps 6 to 12 (AS-IS)

From Step 6 onwards, today's system becomes slot A (booting from partition 3 via `autoboot.txt`), slot B is staged and tested with controlled faults before committing, the switcher performs the first local A/B update into slot A, and finally today's old OS files are retired and removed after a 7-day soak.

---

## Step 6 — Today's System Becomes Slot A

- **What stops recording:** Two plain reboots (about 20 seconds each: once for the one-shot `test-boot` of partition 3, and once after writing `autoboot.txt`). Formatting and copying `boot-a` happen while recording continues.
- **Expected duration:** 2 to 4 minutes including both reboots.
- **The way back:** Run `step6-rollback --apply`, which deletes `autoboot.txt` from partition 1 so the firmware boots partition 1 directly again. Nothing else on partition 1 is ever modified in Step 6.

### 1. Format partition 3 (`boot-a`) and copy today's boot files

Before formatting, the tool compares the running kernel's partition list (`/sys/block/<disk>/`) against the GPT on disk and refuses if partition 3 is missing or at a different offset/size. It formats `boot-a` as FAT32 with a volume UUID distinct from partition 1 and verifies every copied file byte-for-byte (SHA-256).

```bash
sudo python3 deploy/convert/convert.py \
  --disk <disk> --boot-part <boot-part> \
  step6 --phase format --boot-a-part <boot-a-part>
sudo python3 deploy/convert/convert.py \
  --disk <disk> --boot-part <boot-part> --apply \
  step6 --phase format --boot-a-part <boot-a-part>
```

### 2. Boot partition 3 once by number (no `autoboot.txt` yet)

`test-boot` refuses a table whose `data` partition has the Linux type, because the firmware numbers only partitions of type basic data (ADR-0044 §5.2). Only a disk that an earlier version of Step 5 wrote has it. Correct it first; four sectors of the table change, no file system, and recording goes on:

```bash
sudo python3 deploy/convert/convert.py --disk <disk> step5-data-type
sudo python3 deploy/convert/convert.py --disk <disk> --apply step5-data-type
```

```bash
sudo python3 deploy/convert/convert.py \
  --disk <disk> --boot-part <boot-part> \
  step6 --phase test-boot
sudo python3 deploy/convert/convert.py \
  --disk <disk> --boot-part <boot-part> --apply \
  step6 --phase test-boot
```

### 3. Verify partition 3 in the device tree and write `autoboot.txt`

Once the station is back online, run `--phase autoboot`. The tool reads `/proc/device-tree/chosen/bootloader/partition` (or `/run/silvasonic-dt/...` in the VM) and refuses to write `autoboot.txt` unless the firmware proves it booted partition 3. It writes `autoboot.txt` on partition 1 through the switcher's own writer (`silvasonic_slot.autoboot`), leaving every other file on partition 1 untouched.

```bash
sudo python3 deploy/convert/convert.py \
  --disk <disk> --boot-part <boot-part> \
  step6 --phase autoboot
sudo python3 deploy/convert/convert.py \
  --disk <disk> --boot-part <boot-part> --apply \
  step6 --phase autoboot
sudo systemctl reboot
```

### 4. Confirm after a plain reboot

After the plain reboot completes, confirm Step 6:

```bash
sudo python3 deploy/convert/convert.py \
  --disk <disk> --boot-part <boot-part> --apply \
  step6 --phase confirm
```

**What must be seen before moving on:**

- `step6 --phase format` reports every boot file copied with matching SHA-256 and a distinct volume UUID on `boot-a`.
- `step6 --phase autoboot` confirms device-tree boot partition `3` (`tryboot=0`) and writes the 64-byte `autoboot.txt` pointing `[all]` at `boot_partition=3` and `[tryboot]` at `boot_partition=4`.
- After the plain reboot, `step6 --phase confirm` verifies device-tree partition `3` again, recording resumes, and `status` shows `Step 6 (step6): proven`.

### Way back from Step 6

```bash
sudo python3 deploy/convert/convert.py --disk <disk> --boot-part <boot-part> step6-rollback
sudo python3 deploy/convert/convert.py --disk <disk> --boot-part <boot-part> --apply step6-rollback
sudo systemctl reboot
```

---

## Step 7 — Stage the A/B Image into Slot B and Verify Readiness

- **What stops recording:** **Nothing.** Recording continues throughout Step 7; both slot images are streamed at low I/O weight (`IOWeight=50`, ADR-0044 §5.4).
- **Expected duration:** 3 to 8 minutes depending on bundle size and NVMe write speed.
- **The way back:** Run `step7-rollback --apply`, which removes the Step 7 symlinks (`silvasonic`, `identity`), `host/`, and `update/`. Slot B is never booted until Step 8.

> **Sign-in account change (R14):** Today's login account is `silvasonic` (UID 450 after Step 2). On the A/B image, `silvasonic` has no login shell and the operator signs in as **`station`** (UID 1000). Step 7 copies the authorized SSH keys into `host/ssh/authorized_keys/station` and creates an empty `host/home/station` owned by `1000:1000`. Nothing else from the old home directory is copied automatically; the preview and report list every other file in the old home by name and size only so you can decide what to carry over. Any file under `/etc/silvasonic` not covered by `deploy/image/persistence.tsv` is likewise listed by name only (never by content).

### 1. Preview and stage Slot B

```bash
sudo python3 deploy/convert/convert.py \
  --disk <disk> \
  step7 --bundle <bundle-file> --keyring <signing-keyring.pem> \
  --boot-b-part <boot-b-part> --root-b-part <root-b-part>
sudo python3 deploy/convert/convert.py \
  --disk <disk> --apply \
  step7 --bundle <bundle-file> --keyring <signing-keyring.pem> \
  --boot-b-part <boot-b-part> --root-b-part <root-b-part>
```

### 2. Re-run pre-activation readiness check (optional standalone check)

Step 7 runs pre-activation verification automatically before marking itself `proven`, and you can re-run it at any time:

```bash
sudo python3 deploy/convert/convert.py \
  --disk <disk> \
  verify-slot-b --root-b-part <root-b-part>
```

**What must be seen before moving on:**

- Bundle signature verified against the pinned keyring via `silvasonic_slot.bundle`.
- Both `boot-b` and `root-b` streamed and verified by read-back SHA-256; `machine-id` written into both `host/machine-id` and slot B's `/etc/machine-id`.
- `update/state.json` written with `slot A` as `kind: legacy` and `slot B` carrying full metadata (`release`, `platform`, `schema_head`, `boot_size`, `boot_sha256`, `root_size`, `root_sha256`, `bundle_name`, `bundle_sha256`).
- `verify-slot-b` reports zero findings (equal release, equal schema head, UID/GID 450 match, every unit credential present, models' SHA-256 hashes match, SSH host keys `0600 root:root`, login key for `station`, and switcher's 6 units intact).
- A complete self-contained copy of `convert.py` (with `_convert/`, `slot/`, and `persistence.tsv`) is staged at `/silvasonic-convert/convert.py` (accessed as `/data/silvasonic-convert/convert.py` from any A/B image slot where no checkout exists).
- Review the printed list of old-home files and any unreferenced `/etc/silvasonic` filenames.
- `status` shows `Step 7 (step7): proven`.

### Way back from Step 7

```bash
sudo python3 deploy/convert/convert.py --disk <disk> step7-rollback
sudo python3 deploy/convert/convert.py --disk <disk> --apply step7-rollback
```

---

## Step 8 — Firmware Trials on Slot B (Strict Order)

- **What stops recording:** Recording stops during each short trial reboot (30 seconds to 10 minutes depending on the trial) and resumes automatically when the station returns to today's system (slot A).
- **Expected duration:** 20 to 30 minutes across the control reboot and all four ordered trials (`plain`, `held`, `panic`, `no-root`).
- **The way back:** Every trial uses one-shot `tryboot` (`reboot '0 tryboot'`). For `plain`, `held`, and `panic`, a plain reboot or power cycle returns directly to slot A (today's system); run `no-root` last inside the operator's window so a person can cycle power if the hardware watchdog fails to reset (ADR-0044 §5.7). No trial commits slot B (both `held` and `panic` carry the confirmation hold marker).

Trials MUST run in strict order: **`plain` -> `held` -> `panic` -> `no-root`**, plus the **`control`** plain reboot proving that a plain reboot never enters a trial. If any trial ends differently than expected, the tool records it as `failed` and refuses to start the next trial until you investigate. After each reboot, `--phase record` waits up to 120 s for the first finished recording segment (without adding that wait to the reported return time).

From Step 8 onwards, invoke the staged tool at `/silvasonic-convert/convert.py` (on today's system) or `/data/silvasonic-convert/convert.py` (inside slot B or slot A).

### 0. Control: plain reboot stays on Slot A

```bash
sudo python3 /silvasonic-convert/convert.py --disk <disk> \
  step8 --trial control --phase arm --boot-b-part <boot-b-part> --root-b-part <root-b-part>
sudo python3 /silvasonic-convert/convert.py --disk <disk> --apply \
  step8 --trial control --phase arm --boot-b-part <boot-b-part> --root-b-part <root-b-part>
# After station returns to today's system:
sudo python3 /silvasonic-convert/convert.py --disk <disk> --apply \
  step8 --trial control --phase record
```

### 1. Trial `plain` (recorder disabled by drop-in -> confirmation fails -> returns to Slot A)

```bash
sudo python3 /silvasonic-convert/convert.py --disk <disk> \
  step8 --trial plain --phase arm --boot-b-part <boot-b-part> --root-b-part <root-b-part>
sudo python3 /silvasonic-convert/convert.py --disk <disk> --apply \
  step8 --trial plain --phase arm --boot-b-part <boot-b-part> --root-b-part <root-b-part>
# After station returns to today's system:
sudo python3 /silvasonic-convert/convert.py --disk <disk> --apply \
  step8 --trial plain --phase record
```

### 2. Trial `held` (confirmation held -> sign in as `station`, run `accept_station.py`, let deadline return to Slot A)

```bash
sudo python3 /silvasonic-convert/convert.py --disk <disk> \
  step8 --trial held --phase arm --boot-b-part <boot-b-part> --root-b-part <root-b-part>
sudo python3 /silvasonic-convert/convert.py --disk <disk> --apply \
  step8 --trial held --phase arm --boot-b-part <boot-b-part> --root-b-part <root-b-part>
```

While the station is booted in slot B during the held window, sign in as **`station`** (note the account name change from Step 7), verify SSH and Wi-Fi, recording, and run the acceptance check:

```bash
sudo python3 /data/silvasonic-convert/convert.py \
  --state-dir /data/silvasonic-convert --apply \
  step8 --trial held --phase check --data-dir /data
```

Wait for the confirmation deadline to reboot back to slot A, then record on today's system:

```bash
sudo python3 /silvasonic-convert/convert.py --disk <disk> --apply \
  step8 --trial held --phase record
```

### 3. Trial `panic` (kernel panic in Slot B -> `panic=10` resets to Slot A)

```bash
sudo python3 /silvasonic-convert/convert.py --disk <disk> \
  step8 --trial panic --phase arm --boot-b-part <boot-b-part> --root-b-part <root-b-part>
sudo python3 /silvasonic-convert/convert.py --disk <disk> --apply \
  step8 --trial panic --phase arm --boot-b-part <boot-b-part> --root-b-part <root-b-part>
# After station returns to today's system:
sudo python3 /silvasonic-convert/convert.py --disk <disk> --apply \
  step8 --trial panic --phase record
```

### 4. Trial `no-root` (missing root without `panic=` -> hardware watchdog resets to Slot A)

```bash
sudo python3 /silvasonic-convert/convert.py --disk <disk> \
  step8 --trial no-root --phase arm --boot-b-part <boot-b-part> --root-b-part <root-b-part>
sudo python3 /silvasonic-convert/convert.py --disk <disk> --apply \
  step8 --trial no-root --phase arm --boot-b-part <boot-b-part> --root-b-part <root-b-part>
# After hardware watchdog resets station back to today's system (takes ~watchdog.open_timeout):
sudo python3 /silvasonic-convert/convert.py --disk <disk> --apply \
  step8 --trial no-root --phase record
```

**What must be seen before moving on:**

- `control` stayed on partition 3 (`tryboot=0`).
- `plain`, `held`, `panic`, and `no-root` each recorded `trial_status: passed`, with partition 3 back, expected return reason/elapsed time (`no-root` elapsed time from arming within `[0.75 * open_timeout, open_timeout + 60 s + 2 * control_boot]`, and `panic` well below the 600 s deadline with no confirm/deadline audit entry), and recording active again.
- Inside `held`, SSH sign-in as `station` succeeded and `accept_station.py` passed.
- `status` shows `Step 8 (step8): proven`.

---

## Step 9 — Clean Rewrite of Slot B, Activate, and Commit

- **What stops recording:** One trial reboot into slot B (about 18 seconds on the first station). The clean rewrite of both `boot-b` and `root-b` happens while today's system keeps recording at `IOWeight=50`.
- **Expected duration:** 4 to 9 minutes (rewrite + verify + reboot + confirmation).
- **The way back:** One command (`step9-rollback --apply`), which overwrites `autoboot.txt` in place back to slot A (`boot_partition=3`) and reboots into today's system.

### 1. Rewrite both `boot-b` and `root-b` cleanly from the signed bundle and arm Slot B

Rewriting BOTH partitions from the signed bundle guarantees that no trial unit, drop-in, or modified `cmdline-b.txt` from Step 8 survives. The tool writes `machine-id`, updates `update/state.json` with full `SlotRecord` metadata, re-runs `verify-slot-b`, and activates slot B via `SlotSwitcher.activate()`.

```bash
sudo python3 /silvasonic-convert/convert.py \
  --disk <disk> \
  step9 --phase activate --bundle <bundle-file> --keyring <signing-keyring.pem> \
  --boot-b-part <boot-b-part> --root-b-part <root-b-part>
sudo python3 /silvasonic-convert/convert.py \
  --disk <disk> --apply \
  step9 --phase activate --bundle <bundle-file> --keyring <signing-keyring.pem> \
  --boot-b-part <boot-b-part> --root-b-part <root-b-part>
```

### 2. Sign in as `station` on Slot B and confirm commit

Wait for `silvasonic-slot-confirm.service` to pass acceptance and commit `autoboot.txt` in place to partition 4. Sign in as **`station`** and record Step 9:

```bash
sudo python3 /data/silvasonic-convert/convert.py \
  --state-dir /data/silvasonic-convert \
  --disk <disk> --apply \
  step9 --phase confirm --data-dir /data
```

**What must be seen before moving on:**

- Device tree reports partition `4` (`tryboot=0` after a plain reboot, or `silvasonic-slot status` shows `confirmed_slot: b`).
- SSH sign-in as `station`, `sudo`, and Recorders are working and writing FLAC files owned by `450:450`.
- `sudo python3 /data/silvasonic-convert/convert.py --state-dir /data/silvasonic-convert status` shows `Step 9 (step9): proven`.

### Way back from Step 9 (one command)

```bash
sudo python3 /data/silvasonic-convert/convert.py \
  --state-dir /data/silvasonic-convert \
  --disk <disk> --boot-part <boot-part> \
  step9-rollback --data-dir /data
sudo python3 /data/silvasonic-convert/convert.py \
  --state-dir /data/silvasonic-convert \
  --disk <disk> --boot-part <boot-part> --apply \
  step9-rollback --data-dir /data
```

---

## Step 10 — First Local Update into Slot A

- **What stops recording:** One A/B update reboot into slot A (about 18 seconds on the first station). Installing via `silvasonic-slot` happens while slot B keeps recording.
- **Expected duration:** 5 to 10 minutes.
- **The way back:** To return from slot A to slot B (the confirmed A/B image), run `sudo silvasonic-slot rollback` (ADR-0044 §5.6 row 10). Today's legacy system is also **still intact** on partition 1 and partition 2 even after slot A's boot partition (partition 3) is overwritten by the A/B update: run `step10-rollback --apply` to delete `autoboot.txt` on partition 1 so the firmware boots partition 1 directly (today's system).

### 1. Pre-update conversion check (on Slot B)

Verify that partition 1 still holds today's intact boot files (`cmdline.txt` with `root=UUID=...`, `config.txt`, kernel, and Step 6 file hashes) and that today's root tree is intact on `/data`:

```bash
sudo python3 /data/silvasonic-convert/convert.py \
  --state-dir /data/silvasonic-convert \
  --disk <disk> --boot-part <boot-part> --apply \
  step10 --phase pre --data-dir /data
```

### 2. Run the switcher's own update into Slot A

Use the switcher installed in the image (`silvasonic-slot`) to install and activate the release bundle into slot A. Place `<bundle-file>` under `/data/` (for example `/data/update/<bundle-file>`) because the legacy system's `/var/tmp` and old home directory are not mounted at those paths inside slot B. Pass global options such as `--keyring` or `--platform` before the subcommand when overriding defaults:

```bash
sudo silvasonic-slot install /data/update/<bundle-file>
sudo silvasonic-slot activate
```

### 3. Post-update conversion check (on Slot A)

After slot A boots, confirms, and commits `autoboot.txt` to partition 3 (check `sudo silvasonic-slot status` shows `confirmed_slot: a`), sign in as **`station`** and run the post-update check proving slot A is confirmed as an `image` slot AND partition 1 still boots today's system if `autoboot.txt` is deleted:

```bash
sudo python3 /data/silvasonic-convert/convert.py \
  --state-dir /data/silvasonic-convert \
  --disk <disk> --boot-part <boot-part> --apply \
  step10 --phase post --data-dir /data
```

**What must be seen before moving on:**

- `silvasonic-slot status` shows `confirmed_slot: a`, both slots `a` and `b` are `kind: image`, and both have `confirmed_once: true`.
- `step10 --phase post` confirms partition 1 still holds today's boot files unmodified (except `autoboot.txt`).
- Recorders are active and writing FLAC files owned by `450:450`.
- `sudo python3 /data/silvasonic-convert/convert.py --state-dir /data/silvasonic-convert status` shows `Step 10 (step10): proven`.

### Way back from Step 10 (return to today's system)

```bash
sudo python3 /data/silvasonic-convert/convert.py \
  --state-dir /data/silvasonic-convert \
  --disk <disk> --boot-part <boot-part> \
  step10-rollback --data-dir /data
sudo python3 /data/silvasonic-convert/convert.py \
  --state-dir /data/silvasonic-convert \
  --disk <disk> --boot-part <boot-part> --apply \
  step10-rollback --data-dir /data
sudo systemctl reboot
```

---

## Step 11 — Retire Today's System (Atomic `renameat2`)

- **What stops recording:** **Nothing** stops across the swap itself (`silvasonic` and `identity` are exchanged atomically via Linux `renameat2(RENAME_EXCHANGE)` with parent directory `fsync`s, so both paths resolve to the real data root and identity at every instant, even under a sudden power cut). Recording services keep running on the confirmed A/B image slot.
- **Expected duration:** Under 1 minute (all operations are renames on the same filesystem).
- **The way back:** Run `step11-rollback --apply`, which reverses the moves, restores any kept recordings back into `silvasonic/recorder/` with their database rows restored to live (`deleted_at = NULL`, `deletion_reason = NULL`), and atomically re-exchanges `silvasonic` and `identity` back into symlinks.

> **Kept recordings, external directories, and the SQLite database (R8, LF16–LF19):** Recordings named with `--keep` are moved by rename from `silvasonic/recorder/` into `/data/kept/` — always moving BOTH `raw_path` and `processed_path` of every matched row — so the Janitor never touches them, and their live rows in `recordings` are soft-deleted (`deleted_at = <utc-epoch-us>`, `deletion_reason = 'retention'`). `--keep` also accepts an absolute top-level directory on the root filesystem outside the recorder directory (for example `/old-disk-20261205`), moved as a whole by one rename to `/data/kept/<name>/` without touching the database. Any top-level entry outside Debian's standard directory list and `--keep` is refused before anything moves. If `--keep` was recorded in Step 0, Step 11 reuses it automatically when omitted and refuses an explicit `--keep` that leaves out any recorded entry. Rolling back Step 11 moves recordings and external directories back and clears `deleted_at` and `deletion_reason`.

### 1. Preview and apply Step 11

```bash
sudo python3 /data/silvasonic-convert/convert.py \
  --state-dir /data/silvasonic-convert \
  --disk <disk> --boot-part <boot-part> \
  step11 --data-dir /data --keep <path-to-5-december-recordings>
sudo python3 /data/silvasonic-convert/convert.py \
  --state-dir /data/silvasonic-convert \
  --disk <disk> --boot-part <boot-part> --apply \
  step11 --data-dir /data --keep <path-to-5-december-recordings>
```

**What must be seen before moving on:**

- `/data/silvasonic` and `/data/identity` are now real directories (not symlinks).
- `/data/silvasonic-convert` stays in place untouched (not moved into `legacy-root/`).
- Old OS directories (`bin`, `etc`, `usr`, `var`, `opt`, `home`, ...) and any unreferenced `/etc/silvasonic` files sit under `/data/legacy-root/`.
- Partition 1 top level holds only `autoboot.txt` and `legacy-boot/`.
- Kept recordings sit under `/data/kept/`.
- `sudo python3 /data/silvasonic-convert/convert.py --state-dir /data/silvasonic-convert status` shows `Step 11 (step11): proven` and records `completed_at` (which starts the 7-day soak timer for Step 12).

### Way back from Step 11

```bash
sudo python3 /data/silvasonic-convert/convert.py \
  --state-dir /data/silvasonic-convert \
  --disk <disk> --boot-part <boot-part> \
  step11-rollback --data-dir /data
sudo python3 /data/silvasonic-convert/convert.py \
  --state-dir /data/silvasonic-convert \
  --disk <disk> --boot-part <boot-part> --apply \
  step11-rollback --data-dir /data
```

---

## Step 12 — Remove Legacy Directories (After 7-Day Soak)

- **What stops recording:** **Nothing.**
- **Expected duration:** Under 1 minute.
- **The way back:** **None on the SSD** once confirmed; only your verified off-station copies from Step 0 remain. That is why Step 12 refuses until at least **7 days** have elapsed since Step 11, refuses while the running slot is not confirmed, and requires an exact confirmation string naming both directories and their byte sizes. `/data/kept/` and `/data/silvasonic-convert/` are **never** touched.

### 1. Preview Step 12 to read the exact confirmation string

```bash
sudo python3 /data/silvasonic-convert/convert.py \
  --state-dir /data/silvasonic-convert \
  --disk <disk> --boot-part <boot-part> \
  step12 --data-dir /data
```

### 2. Apply Step 12 with the exact printed confirmation string

Copy the exact `DELETE ...` string printed by the preview (naming both `legacy-root` and `legacy-boot` and their exact byte sizes):

```bash
sudo python3 /data/silvasonic-convert/convert.py \
  --state-dir /data/silvasonic-convert \
  --disk <disk> --boot-part <boot-part> --apply \
  step12 --data-dir /data \
  --confirm-delete "DELETE /data/legacy-root (<bytes> bytes) AND <bootsel>/legacy-boot (<bytes> bytes)"
```

**What must be seen before moving on:**

- `/data/legacy-root` and `<bootsel>/legacy-boot` are removed.
- `/data/kept` still holds the recordings of 5 December untouched.
- `sudo python3 /data/silvasonic-convert/convert.py --state-dir /data/silvasonic-convert status` shows `Step 12 (step12): proven` (conversion complete).

---

## Repairs at a Workstation (ADR-0044 §5.6)

If the station fails to come back after a step (signaled by the fleet silence alarm or after exceeding the 3x silence window in Step 3):

1. **First cycle power.** Until Step 3 (and after any failed trial in Steps 8–9), power-cycling boots today's system directly; after a failed trial in Step 10, power-cycling returns to slot B (the confirmed A/B image slot).
2. **If power-cycling does not recover the station**, connect the board to a workstation over USB in mass-storage mode (`rpiboot`, see `scripts/flash_station.py`) so the NVMe SSD appears as a block device `<usb-disk>` (with partitions `<usb-part1>`, `<usb-part2>`, ...) on the workstation, confirm the device with `lsblk -o NAME,SIZE,MODEL,PARTLABEL <usb-disk>`, and apply the exact matching repair below before considering a full reflash:

| What failed | Repair at a workstation | What makes it rare |
| --- | --- | --- |
| **Step 3:** filesystem damaged by a power cut during `resize2fs` | Run `sudo e2fsck -f -y <usb-part2>` from the workstation, then verify clean with `sudo e2fsck -f -n <usb-part2>`; if it cannot be repaired cleanly, flash the stock system and restore your verified copies (recordings of 5 December are preserved in the copies; the ring buffer is lost) | Minutes of exposure after thinning below 2 GiB |
| **Step 4:** new `cmdline.txt` does not find the root | Mount partition 1 on the workstation and copy the saved `boot/cmdline.txt` from your verified copies back into place: `sudo mount <usb-part1> /mnt/boot && sudo cp <copies-dir>/boot/cmdline.txt /mnt/boot/cmdline.txt && sync && sudo umount /mnt/boot` | Generated from `dumpe2fs` UUID, verified by readback, and exercised in the VM |
| **Step 5:** firmware does not boot a GPT from this SSD (A-1) | Confirm the USB block device holds the 6-partition GPT (`sudo sfdisk -d <usb-disk>`). Restore MBR LBA 0 first, then zero the primary GPT (LBA 1..33) and the backup GPT (last 33 sectors) using the exact commands below | Published Raspberry Pi 5 A/B setups use GPT on NVMe |
| **Step 6:** firmware does not follow `autoboot.txt` to partition 3 | Mount partition 1 on the workstation and delete `autoboot.txt`: `sudo mount <usb-part1> /mnt/bootsel && sudo rm -f /mnt/bootsel/autoboot.txt && sync && sudo umount /mnt/bootsel` | Partition 3 is booted once by number before `autoboot.txt` is written |
| **After Step 9:** a confirmed slot fails later | Mount partition 1 on the workstation and overwrite `autoboot.txt` in place to point `[all]` at the other slot (`boot_partition=3` for slot A, or `boot_partition=4` for slot B); the switcher's guard adopts it on the next boot | Local acceptance check before commit |

### Exact Workstation Repair Commands

#### Row 1 — Step 3: Repair damaged ext4 partition 2

```bash
sudo e2fsck -f -y <usb-part2>
sudo e2fsck -f -n <usb-part2>
```

#### Row 2 — Step 4: Restore saved `cmdline.txt` on partition 1

```bash
sudo mkdir -p /mnt/boot
sudo mount <usb-part1> /mnt/boot
sudo cp <copies-dir>/boot/cmdline.txt /mnt/boot/cmdline.txt
sync
sudo umount /mnt/boot
```

#### Row 3 — Step 5: Revert 6-partition GPT back to saved MBR

Write LBA 0 from `disk_first_1mib.bin` first and sync, **then** zero the primary GPT (sectors 1..33) and the backup GPT (last 33 sectors):

```bash
sudo sfdisk -d <usb-disk>
TOTAL_SECTORS=$(sudo blockdev --getsz <usb-disk>)
BACKUP_START=$((TOTAL_SECTORS - 33))
sudo dd if=<copies-dir>/disk/disk_first_1mib.bin of=<usb-disk> bs=512 count=1 conv=notrunc,fsync
sudo dd if=/dev/zero of=<usb-disk> bs=512 seek=1 count=33 conv=notrunc,fsync
sudo dd if=/dev/zero of=<usb-disk> bs=512 seek="${BACKUP_START}" count=33 conv=notrunc,fsync
sudo sfdisk -d <usb-disk>
```

#### Row 4 — Step 6: Delete `autoboot.txt` on partition 1 (boot today's system directly)

```bash
sudo mkdir -p /mnt/bootsel
sudo mount <usb-part1> /mnt/bootsel
sudo rm -f /mnt/bootsel/autoboot.txt
sync
sudo umount /mnt/bootsel
```

#### Row 5 — After Step 9: Point `autoboot.txt` at the other slot (`3` for slot A, `4` for slot B)

To switch back to slot A (`boot_partition=3`, tryboot `4`):

```bash
sudo mkdir -p /mnt/bootsel
sudo mount <usb-part1> /mnt/bootsel
printf '[all]\ntryboot_a_b=1\nboot_partition=3\n[tryboot]\nboot_partition=4\n' \
  | sudo dd of=/mnt/bootsel/autoboot.txt bs=64 count=1 conv=notrunc,fsync
sync
sudo umount /mnt/bootsel
```

(To point `[all]` at slot B instead, swap `3` and `4`: `boot_partition=4` under `[all]` and `boot_partition=3` under `[tryboot]`.)
