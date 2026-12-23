"""Trivial two-slot ADR-0044 §5.2 GPT disk builder for standalone rig rehearsal (R7).

Builds a 6-partition GPT disk (``bootsel``, ``data``, ``boot-a``, ``boot-b``,
``root-a``, ``root-b``) directly from the prepared Debian 13 VM base image with
zero downloads, without AB1's read-only image or AB2's switcher.
"""

from __future__ import annotations

import dataclasses
import shutil
from pathlib import Path
from typing import Literal

from silvasonic.test_utils.station_vm.errors import VM_ASSETS_DIR
from silvasonic.test_utils.station_vm.firmware import render_autoboot_txt
from silvasonic.test_utils.station_vm.slot import arch_serial_console
from silvasonic.test_utils.station_vm.vm import StationVm


@dataclasses.dataclass(frozen=True)
class AbPartitionSpec:
    """Declarative GPT partition specification matching ADR-0044 §5.2."""

    index: int
    label: str
    filesystem: str
    size_mib: int | None
    role: str


def build_ab_gpt_layout() -> tuple[AbPartitionSpec, ...]:
    """Return the six-partition GPT layout of ADR-0044 §5.2."""
    return (
        AbPartitionSpec(1, "bootsel", "vfat", 512, "autoboot.txt only"),
        AbPartitionSpec(2, "data", "ext4", None, "Shared /data partition"),
        AbPartitionSpec(3, "boot-a", "vfat", 512, "Slot A boot partition"),
        AbPartitionSpec(4, "boot-b", "vfat", 512, "Slot B boot partition (identical bytes)"),
        AbPartitionSpec(5, "root-a", "ext4", 2560, "Root filesystem slot A"),
        AbPartitionSpec(6, "root-b", "ext4", 2560, "Root filesystem slot B"),
    )


def render_trivial_config_txt(*, kernel_watchdog_timeout_s: int = 15) -> str:
    """Render shared ``config.txt`` selecting ``cmdline-a.txt`` / ``cmdline-b.txt`` by partition."""
    return (
        "[all]\n"
        "kernel=vmlinuz\n"
        "initramfs initrd.img followkernel\n"
        f"kernel_watchdog_timeout={kernel_watchdog_timeout_s}\n"
        "[boot_partition=3]\n"
        "cmdline=cmdline-a.txt\n"
        "[boot_partition=4]\n"
        "cmdline=cmdline-b.txt\n"
    )


def render_trivial_slot_cmdline(
    *,
    slot: Literal["a", "b"],
    arch: str,
    panic_s: int = 2,
    open_timeout_s: int = 60,
) -> str:
    """Render ``cmdline-a.txt`` or ``cmdline-b.txt`` for the trivial two-slot disk."""
    console = arch_serial_console(arch)
    return (
        f"root=PARTLABEL=root-{slot} rootfstype=ext4 rw rootwait fsck.repair=yes "
        f"panic={panic_s} watchdog.open_timeout={open_timeout_s} cgroup_enable=memory "
        f"silvasonic.slot={slot} console={console}\n"
    )


def render_trivial_slot_fstab(*, slot: Literal["a", "b"]) -> str:
    """Render ``/etc/fstab`` for trivial slot ``a`` or ``b``."""
    return (
        f"PARTLABEL=root-{slot} / ext4 defaults,noatime 0 1\n"
        "PARTLABEL=data /data ext4 defaults,noatime,nofail,x-systemd.before=local-fs.target 0 2\n"
    )


def render_trivial_watchdog_conf(*, runtime_watchdog_s: int = 15) -> str:
    """Render systemd drop-in enabling ``RuntimeWatchdogSec`` on trivial slots (H1)."""
    return f"[Manager]\nRuntimeWatchdogSec={runtime_watchdog_s}s\n"


def build_trivial_slots_disk(
    output_path: Path,
    *,
    base_image: Path,
    ssh_key: Path,
    work_dir: Path,
    arch: str,
    panic_s: int = 2,
    open_timeout_s: int = 60,
    assets_dir: Path = VM_ASSETS_DIR,
) -> Path:
    """Build a sparse 8 GiB 6-partition GPT disk with two trivial Debian 13 slots (R7)."""
    work_dir.mkdir(parents=True, exist_ok=True)
    cfg_stage = work_dir / "trivial-cfg"
    if cfg_stage.exists():
        shutil.rmtree(cfg_stage)
    cfg_stage.mkdir(parents=True)

    (cfg_stage / "autoboot.txt").write_bytes(render_autoboot_txt(3, 4))
    (cfg_stage / "config.txt").write_text(render_trivial_config_txt(), encoding="utf-8")
    (cfg_stage / "cmdline-a.txt").write_text(
        render_trivial_slot_cmdline(
            slot="a", arch=arch, panic_s=panic_s, open_timeout_s=open_timeout_s
        ),
        encoding="utf-8",
    )
    (cfg_stage / "cmdline-b.txt").write_text(
        render_trivial_slot_cmdline(
            slot="b", arch=arch, panic_s=panic_s, open_timeout_s=open_timeout_s
        ),
        encoding="utf-8",
    )
    (cfg_stage / "fstab-a").write_text(render_trivial_slot_fstab(slot="a"), encoding="utf-8")
    (cfg_stage / "fstab-b").write_text(render_trivial_slot_fstab(slot="b"), encoding="utf-8")
    (cfg_stage / "10-watchdog.conf").write_text(
        render_trivial_watchdog_conf(runtime_watchdog_s=15), encoding="utf-8"
    )
    shutil.copyfile(assets_dir / "vm_boot_channel.py", cfg_stage / "vm_boot_channel.py")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        output_path.unlink()
    with output_path.open("wb") as fh:
        fh.truncate(8 * 1024 * 1024 * 1024)

    builder_vm = StationVm(
        base_image,
        work_dir=work_dir / "builder-vm",
        ssh_key=ssh_key,
        arch=arch,
        case_name="build-trivial-slots",
        restrict_network=True,
        disk_cache="unsafe",
        extra_disk=output_path,
        use_overlay=True,
    )
    try:
        builder_vm.start(boot_timeout=240.0, wait_systemd=True)
        builder_vm.copy_in(
            assets_dir / "build_trivial_slots_disk.py",
            "/usr/local/lib/silvasonic-vm/build_trivial_slots_disk.py",
        )
        builder_vm.exec(
            ["chmod", "0755", "/usr/local/lib/silvasonic-vm/build_trivial_slots_disk.py"],
            check=True,
        )
        builder_vm.exec(["rm", "-rf", "/root/trivial-cfg"], check=True)
        builder_vm.copy_in(cfg_stage, "/root/trivial-cfg", recursive=True)
        builder_vm.exec(
            [
                "python3",
                "-I",
                "-B",
                "/usr/local/lib/silvasonic-vm/build_trivial_slots_disk.py",
                "--disk",
                "/dev/vdb",
                "--config-dir",
                "/root/trivial-cfg",
            ],
            timeout=300.0,
            check=True,
        )
        builder_vm.shutdown(timeout=60.0)
    finally:
        builder_vm.close()

    return output_path


__all__ = [
    "AbPartitionSpec",
    "build_ab_gpt_layout",
    "build_trivial_slots_disk",
    "render_trivial_config_txt",
    "render_trivial_slot_cmdline",
    "render_trivial_slot_fstab",
    "render_trivial_watchdog_conf",
]
