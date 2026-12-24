#!/usr/bin/env python3
"""Build a 6-partition ADR-0044 §5.2 GPT disk with two trivial Debian 13 slots (R7).

Layout (exact partition numbers and labels of ADR-0044 §5.2):
  1  bootsel  FAT32 (basic data)  512 MiB   autoboot.txt only
  2  data     ext4  (Linux fs)    256 MiB   shared /data
  3  boot-a   FAT32 (basic data)  512 MiB   vmlinuz, initrd.img, config.txt, cmdline-{a,b}.txt
  4  boot-b   FAT32 (basic data)  512 MiB   byte-identical copy of boot-a
  5  root-a   ext4  (Linux fs)   2560 MiB   Debian 13 slot a
  6  root-b   ext4  (Linux fs)   2560 MiB   Debian 13 slot b
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

_BASIC_DATA_GUID = "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7"
_LINUX_FS_GUID = "0FC63DAF-8483-4772-8E79-3D69D8477DE4"

_RSYNC_EXCLUDES: tuple[str, ...] = (
    "--exclude=/dev/*",
    "--exclude=/proc/*",
    "--exclude=/sys/*",
    "--exclude=/tmp/*",
    "--exclude=/run/*",
    "--exclude=/mnt/*",
    "--exclude=/media/*",
    "--exclude=/lost+found",
    "--exclude=/boot/efi/*",
    "--exclude=/boot/firmware/*",
)


def _run(cmd: list[str], *, input_text: str | None = None) -> None:
    proc = subprocess.run(cmd, input=input_text, text=True, capture_output=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"command failed (exit {proc.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )


def _latest_boot_file(prefix: str) -> Path:
    candidates = sorted(Path("/boot").glob(f"{prefix}-*"))
    if not candidates:
        raise RuntimeError(f"no /boot/{prefix}-* found in builder VM")
    return candidates[-1]


def main(argv: list[str] | None = None) -> int:
    """Partition, format, and populate the 6-partition trivial A/B GPT disk."""
    parser = argparse.ArgumentParser(description="Build 6-partition ADR-0044 §5.2 trivial disk.")
    parser.add_argument("--disk", default="/dev/vdb")
    parser.add_argument("--config-dir", type=Path, required=True)
    args = parser.parse_args(argv)

    disk = args.disk
    cfg_dir: Path = args.config_dir

    # Exact ADR-0044 §5.2 partition numbers and GPT labels.
    # Total ~6.9 GiB (fits comfortably inside an 8 GiB sparse disk).
    sfdisk_script = (
        "label: gpt\n"
        "unit: sectors\n"
        f'start=2048,    size={512 * 2048},  type={_BASIC_DATA_GUID}, name="bootsel"\n'
        f'               size={256 * 2048},  type={_BASIC_DATA_GUID}, name="data"\n'
        f'               size={512 * 2048},  type={_BASIC_DATA_GUID}, name="boot-a"\n'
        f'               size={512 * 2048},  type={_BASIC_DATA_GUID}, name="boot-b"\n'
        f'               size={2560 * 2048}, type={_LINUX_FS_GUID},   name="root-a"\n'
        f'               size={2560 * 2048}, type={_LINUX_FS_GUID},   name="root-b"\n'
    )
    _run(["sfdisk", "--wipe", "always", disk], input_text=sfdisk_script)
    _run(["partprobe", disk])
    subprocess.run(["udevadm", "settle", "--timeout=15"], check=False)

    _run(["mkfs.vfat", "-F", "32", "-n", "BOOTSEL", f"{disk}1"])
    _run(["mkfs.ext4", "-q", "-F", "-L", "data", f"{disk}2"])
    _run(["mkfs.vfat", "-F", "32", "-n", "BOOT_A", f"{disk}3"])
    _run(["mkfs.vfat", "-F", "32", "-n", "BOOT_B", f"{disk}4"])
    _run(["mkfs.ext4", "-q", "-F", "-L", "root-a", f"{disk}5"])
    _run(["mkfs.ext4", "-q", "-F", "-L", "root-b", f"{disk}6"])

    work = Path("/mnt/trivial-ab-build")
    dirs = {
        name: work / name for name in ("bootsel", "data", "boot_a", "boot_b", "root_a", "root_b")
    }
    for d in dirs.values():
        d.mkdir(parents=True, exist_ok=True)

    mounted: list[Path] = []
    try:
        for dev, mp in (
            (f"{disk}1", dirs["bootsel"]),
            (f"{disk}2", dirs["data"]),
            (f"{disk}3", dirs["boot_a"]),
            (f"{disk}4", dirs["boot_b"]),
            (f"{disk}5", dirs["root_a"]),
            (f"{disk}6", dirs["root_b"]),
        ):
            _run(["mount", dev, str(mp)])
            mounted.append(mp)

        # Partition 1 (bootsel): autoboot.txt ONLY (nothing the firmware could boot directly).
        shutil.copyfile(cfg_dir / "autoboot.txt", dirs["bootsel"] / "autoboot.txt")

        # Partitions 3 and 4 (boot-a, boot-b): byte-identical files, no cmdline.txt.
        kimg = _latest_boot_file("vmlinuz")
        initrd = _latest_boot_file("initrd.img")
        for boot_mp in (dirs["boot_a"], dirs["boot_b"]):
            shutil.copyfile(kimg, boot_mp / "vmlinuz")
            shutil.copyfile(initrd, boot_mp / "initrd.img")
            shutil.copyfile(cfg_dir / "config.txt", boot_mp / "config.txt")
            shutil.copyfile(cfg_dir / "cmdline-a.txt", boot_mp / "cmdline-a.txt")
            shutil.copyfile(cfg_dir / "cmdline-b.txt", boot_mp / "cmdline-b.txt")

        # Partitions 5 and 6 (root-a, root-b): copy base Debian 13 root and tag each slot.
        for slot, root_mp in (("a", dirs["root_a"]), ("b", dirs["root_b"])):
            _run(["rsync", "-aAX", "--one-file-system", *_RSYNC_EXCLUDES, "/", f"{root_mp}/"])
            for sub in ("dev", "proc", "sys", "run", "tmp", "data", "mnt/bootsel"):
                (root_mp / sub).mkdir(parents=True, exist_ok=True)
            os.chmod(root_mp / "tmp", 0o1777)
            (root_mp / "etc" / "silvasonic-slot").write_text(f"{slot}\n", encoding="utf-8")
            os.chmod(root_mp / "etc" / "silvasonic-slot", 0o644)
            shutil.copyfile(cfg_dir / f"fstab-{slot}", root_mp / "etc" / "fstab")
            os.chmod(root_mp / "etc" / "fstab", 0o644)

            # Preload i6300esb and configure systemd RuntimeWatchdogSec so systemd opens
            # /dev/watchdog at boot and disarms the host open-timeout monitor (H1).
            mod_load = root_mp / "etc" / "modules-load.d"
            mod_load.mkdir(parents=True, exist_ok=True)
            (mod_load / "i6300esb.conf").write_text("i6300esb\n", encoding="utf-8")
            os.chmod(mod_load / "i6300esb.conf", 0o644)

            wd_dir = root_mp / "etc" / "systemd" / "system.conf.d"
            wd_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(cfg_dir / "10-watchdog.conf", wd_dir / "10-watchdog.conf")
            os.chmod(wd_dir / "10-watchdog.conf", 0o644)

            vm_lib = root_mp / "usr" / "local" / "lib" / "silvasonic-vm"
            vm_lib.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(cfg_dir / "vm_boot_channel.py", vm_lib / "vm_boot_channel.py")
            os.chmod(vm_lib / "vm_boot_channel.py", 0o755)

        os.sync()
    finally:
        for mp in reversed(mounted):
            subprocess.run(["umount", str(mp)], check=False)

    print(json.dumps({"ok": True, "disk": disk}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
