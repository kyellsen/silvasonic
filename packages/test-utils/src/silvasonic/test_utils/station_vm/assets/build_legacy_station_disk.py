#!/usr/bin/env python3
"""Build a disk image shaped like today's station onto ``/dev/vdb`` inside the builder VM (R5).

Layout:
- MBR partition table with fixed 4-byte disk identifier ``--disk-id``
- Partition 1: FAT32 boot partition (``--boot-size-mib``, default 512 MiB) holding
  ``vmlinuz``, ``initrd.img``, ``config.txt``, and ``cmdline.txt`` (``PARTUUID=``;
  no ``autoboot.txt``)
- Partition 2: ext4 root filling the rest of the disk (``lazy_itable_init=1``,
  mounted ``noinit_itable`` so a 1 TiB sparse disk stays tiny on the host),
  holding Debian 13, fixed SSH host keys, NetworkManager enabled with a wired
  DHCP profile, and a loop-device-backed swap file (``/var/swap``).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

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
    """Partition, format, and populate the legacy-station disk at ``--disk``."""
    parser = argparse.ArgumentParser(description="Build legacy station MBR disk inside builder VM.")
    parser.add_argument("--disk", default="/dev/vdb")
    parser.add_argument("--disk-id", required=True, help="8-hex MBR disk identifier.")
    parser.add_argument("--boot-size-mib", type=int, default=512)
    parser.add_argument("--swap-file-mib", type=int, default=64)
    parser.add_argument("--config-dir", type=Path, required=True)
    args = parser.parse_args(argv)

    disk = args.disk
    if not Path(disk).exists():
        raise RuntimeError(f"target disk device not found: {disk}")
    if shutil.which("NetworkManager") is None:
        raise RuntimeError(
            "NetworkManager is missing from the base VM image. Re-run 'just build-vm' first."
        )

    cfg_dir: Path = args.config_dir
    sfdisk_script = (
        "label: dos\n"
        f"label-id: 0x{args.disk_id.lower()}\n"
        "unit: sectors\n"
        f"start=2048, size={args.boot_size_mib * 2048}, type=c, bootable\n"
        f"start={2048 + args.boot_size_mib * 2048}, type=83\n"
    )
    _run(["sfdisk", "--wipe", "always", disk], input_text=sfdisk_script)
    _run(["partprobe", disk])
    subprocess.run(["udevadm", "settle", "--timeout=15"], check=False)

    p1 = f"{disk}1"
    p2 = f"{disk}2"
    _run(["mkfs.vfat", "-F", "32", "-n", "BOOT", p1])
    _run(
        [
            "mkfs.ext4",
            "-q",
            "-F",
            "-E",
            "lazy_itable_init=1,lazy_journal_init=1,nodiscard",
            "-L",
            "rootfs",
            p2,
        ]
    )

    work = Path("/mnt/legacy-build")
    root_mnt = work / "root"
    boot_mnt = work / "boot"
    root_mnt.mkdir(parents=True, exist_ok=True)
    boot_mnt.mkdir(parents=True, exist_ok=True)

    mounted: list[Path] = []
    try:
        _run(["mount", "-o", "noinit_itable", p2, str(root_mnt)])
        mounted.append(root_mnt)
        _run(["mount", p1, str(boot_mnt)])
        mounted.append(boot_mnt)

        _run(["rsync", "-aAX", "--one-file-system", *_RSYNC_EXCLUDES, "/", f"{root_mnt}/"])
        for sub in ("dev", "proc", "sys", "run", "tmp", "boot/firmware"):
            (root_mnt / sub).mkdir(parents=True, exist_ok=True)
        os.chmod(root_mnt / "tmp", 0o1777)

        # Populate FAT32 boot partition (no autoboot.txt: today's station boots p1 via walk).
        kimg = _latest_boot_file("vmlinuz")
        initrd = _latest_boot_file("initrd.img")
        shutil.copyfile(kimg, boot_mnt / "vmlinuz")
        shutil.copyfile(initrd, boot_mnt / "initrd.img")
        shutil.copyfile(cfg_dir / "config.txt", boot_mnt / "config.txt")
        shutil.copyfile(cfg_dir / "cmdline.txt", boot_mnt / "cmdline.txt")

        # Install PARTUUID-based fstab.
        shutil.copyfile(cfg_dir / "fstab", root_mnt / "etc" / "fstab")
        os.chmod(root_mnt / "etc" / "fstab", 0o644)

        # Install fixed SSH host keys.
        ssh_dir = root_mnt / "etc" / "ssh"
        ssh_dir.mkdir(parents=True, exist_ok=True)
        for old_key in ssh_dir.glob("ssh_host_*"):
            old_key.unlink()
        keys_src = cfg_dir / "ssh-host-keys"
        for key_file in sorted(keys_src.iterdir()):
            dst = ssh_dir / key_file.name
            shutil.copyfile(key_file, dst)
            os.chmod(dst, 0o644 if key_file.name.endswith(".pub") else 0o600)

        # Configure NetworkManager for wired DHCP and disable systemd-networkd.
        nm_dir = root_mnt / "etc" / "NetworkManager" / "system-connections"
        nm_dir.mkdir(parents=True, exist_ok=True)
        nm_profile = nm_dir / "wired.nmconnection"
        shutil.copyfile(cfg_dir / "wired.nmconnection", nm_profile)
        os.chmod(nm_profile, 0o600)

        for net_link in (
            "etc/systemd/system/multi-user.target.wants/systemd-networkd.service",
            "etc/systemd/system/sockets.target.wants/systemd-networkd.socket",
            "etc/systemd/system/network-online.target.wants/systemd-networkd-wait-online.service",
        ):
            lp = root_mnt / net_link
            if lp.is_symlink() or lp.exists():
                lp.unlink()

        # The cloud image's netplan starts systemd-networkd by itself, link or no link, and
        # NetworkManager then leaves the interface alone, as it never does on a station.
        for netplan_file in (root_mnt / "etc" / "netplan").glob("*.yaml"):
            netplan_file.unlink()
        (root_mnt / "etc" / "cloud").mkdir(exist_ok=True)
        (root_mnt / "etc" / "cloud" / "cloud-init.disabled").touch()
        for networkd_unit in ("systemd-networkd.service", "systemd-networkd.socket"):
            mask = root_mnt / "etc" / "systemd" / "system" / networkd_unit
            mask.unlink(missing_ok=True)
            mask.symlink_to("/dev/null")

        nm_wants = root_mnt / "etc" / "systemd" / "system" / "multi-user.target.wants"
        nm_wants.mkdir(parents=True, exist_ok=True)
        nm_link = nm_wants / "NetworkManager.service"
        if nm_link.is_symlink() or nm_link.exists():
            nm_link.unlink()
        nm_link.symlink_to("/usr/lib/systemd/system/NetworkManager.service")

        # Create swap file formatted for loop-device activation at boot.
        swap_file = root_mnt / "var" / "swap"
        _run(["fallocate", "-l", f"{args.swap_file_mib}M", str(swap_file)])
        os.chmod(swap_file, 0o600)
        _run(["mkswap", str(swap_file)])
        swap_unit = root_mnt / "etc" / "systemd" / "system" / "silvasonic-vm-loop-swap.service"
        shutil.copyfile(cfg_dir / "silvasonic-vm-loop-swap.service", swap_unit)
        os.chmod(swap_unit, 0o644)
        swap_link = nm_wants / "silvasonic-vm-loop-swap.service"
        if swap_link.is_symlink() or swap_link.exists():
            swap_link.unlink()
        swap_link.symlink_to("/etc/systemd/system/silvasonic-vm-loop-swap.service")

        # Copy guest helper scripts into /usr/local/lib/silvasonic-vm/.
        vm_lib = root_mnt / "usr" / "local" / "lib" / "silvasonic-vm"
        vm_lib.mkdir(parents=True, exist_ok=True)
        for helper_name in ("vm_boot_channel.py", "vm_extent_fill.py", "vm_register_fill.py"):
            src_helper = cfg_dir / helper_name
            if src_helper.is_file():
                dst_helper = vm_lib / helper_name
                shutil.copyfile(src_helper, dst_helper)
                os.chmod(dst_helper, 0o755)

        os.sync()
    finally:
        for mp in reversed(mounted):
            subprocess.run(["umount", str(mp)], check=False)

    print(json.dumps({"ok": True, "disk": disk, "disk_id": args.disk_id.lower()}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
