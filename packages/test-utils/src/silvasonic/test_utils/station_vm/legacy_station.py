"""Builder for a VM disk image shaped like today's station (ADR-0044 §5.6, R5).

Produces an MBR disk image with:
- Partition 1: 512 MiB FAT32 boot partition (kernel, initramfs, ``config.txt``,
  ``cmdline.txt`` naming the root by ``PARTUUID=<mbr_id>-02``; no ``autoboot.txt``).
- Partition 2: ext4 root filling the rest of the disk (up to 2 TiB MBR limit;
  1 TiB costs only a few hundred MiB on the host via sparse allocation,
  ``noinit_itable``, and unwritten ``fallocate(2)`` extents).
- Debian 13 with a Stage 2 release installed by ``install.py``, a swap file on a
  loop device (``/var/swap``), NetworkManager enabled with a wired DHCP profile,
  and fixed SSH host keys.
- Boots directly through the R1 stand-in firmware bootloader (:class:`FirmwareStationVm`).
"""

from __future__ import annotations

import dataclasses
import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from silvasonic.test_utils.station_box.box import parse_json_stdout
from silvasonic.test_utils.station_box.guest_ops import (
    STAGED_RELEASE_DIR,
    build_extract_operator_scripts_py,
    build_gateway_env_content,
    build_installer_argv,
)
from silvasonic.test_utils.station_vm.bundles import VmBundleSet
from silvasonic.test_utils.station_vm.errors import VM_ASSETS_DIR, VmError
from silvasonic.test_utils.station_vm.firmware_vm import FirmwareStationVm
from silvasonic.test_utils.station_vm.slot import arch_serial_console
from silvasonic.test_utils.station_vm.vm import StationVm

#: Default 4-byte MBR disk signature for the legacy station disk.
DEFAULT_LEGACY_MBR_DISK_ID: int = 0x51A71001
#: Default tail region size matching ADR-0044 §5.2/§5.6 (25.5 GiB = 26112 MiB).
DEFAULT_TAIL_SIZE_MIB: int = 26112
_MBR_MAX_GIB: float = 2047.0


@dataclasses.dataclass(frozen=True)
class LegacyStationSpec:
    """Parameters defining a disk image shaped like today's station (R5)."""

    disk_size_gib: float = 16.0
    boot_size_mib: int = 512
    fill_fraction: float = 0.0
    tail_fill_fraction: float = 0.0
    #: Make the filler finished recordings with rows in the database, as the Janitor knows them.
    fill_as_recordings: bool = False
    tail_size_mib: int = DEFAULT_TAIL_SIZE_MIB
    mbr_disk_id: int = DEFAULT_LEGACY_MBR_DISK_ID
    swap_file_mib: int = 64
    disk_format: Literal["raw", "qcow2"] = "raw"

    def __post_init__(self) -> None:
        """Validate geometry, MBR 32-bit LBA bounds, and fill fractions."""
        if self.disk_size_gib < 6.0:
            raise VmError(f"disk_size_gib must be >= 6.0 GiB, got {self.disk_size_gib}")
        if self.disk_size_gib > _MBR_MAX_GIB:
            raise VmError(
                f"disk_size_gib={self.disk_size_gib} exceeds MBR 32-bit LBA limit "
                f"({_MBR_MAX_GIB} GiB)"
            )
        if self.boot_size_mib < 64:
            raise VmError(f"boot_size_mib must be >= 64, got {self.boot_size_mib}")
        if not (0.0 <= self.fill_fraction <= 0.92):
            raise VmError(f"fill_fraction must be in [0.0, 0.92], got {self.fill_fraction}")
        if not (0.0 <= self.tail_fill_fraction <= 0.95):
            raise VmError(
                f"tail_fill_fraction must be in [0.0, 0.95], got {self.tail_fill_fraction}"
            )
        if not (1 <= self.mbr_disk_id <= 0xFFFFFFFF):
            raise VmError(f"mbr_disk_id must be a non-zero uint32, got {self.mbr_disk_id:#x}")
        if self.swap_file_mib < 16:
            raise VmError(f"swap_file_mib must be >= 16, got {self.swap_file_mib}")
        root_mib = int(self.disk_size_gib * 1024) - self.boot_size_mib - 2
        if self.tail_fill_fraction > 0.0 and self.tail_size_mib >= root_mib:
            raise VmError(
                f"tail_size_mib ({self.tail_size_mib}) must be smaller than root size "
                f"({root_mib} MiB)"
            )

    @property
    def disk_size_bytes(self) -> int:
        """Total virtual disk size in bytes (512-byte sector aligned)."""
        raw = int(self.disk_size_gib * 1024 * 1024 * 1024)
        return (raw // 512) * 512

    @property
    def mbr_disk_id_hex(self) -> str:
        """8-character lowercase hex MBR disk identifier."""
        return f"{self.mbr_disk_id:08x}"

    @property
    def boot_partuuid(self) -> str:
        """Linux ``PARTUUID`` of MBR partition 1."""
        return f"{self.mbr_disk_id_hex}-01"

    @property
    def root_partuuid(self) -> str:
        """Linux ``PARTUUID`` of MBR partition 2."""
        return f"{self.mbr_disk_id_hex}-02"


@dataclasses.dataclass(frozen=True)
class LegacyStationDisk:
    """Built disk image shaped like today's station and its verifiable metadata."""

    disk_path: Path
    spec: LegacyStationSpec
    ssh_host_public_keys: dict[str, str]
    release_id: str
    fill_report: dict[str, Any]


def render_legacy_cmdline(
    *,
    mbr_disk_id: int,
    arch: str,
    noinit_itable: bool = False,
) -> str:
    """Render ``cmdline.txt`` booting the ext4 root by MBR ``PARTUUID=``."""
    console = arch_serial_console(arch)
    partuuid = f"{mbr_disk_id:08x}-02"
    parts = [
        f"root=PARTUUID={partuuid}",
        "rootfstype=ext4",
        "rw",
        "fsck.repair=yes",
        "rootwait",
        "cgroup_enable=memory",
        f"console={console}",
    ]
    if noinit_itable:
        parts.append("rootflags=noinit_itable")
    return " ".join(parts) + "\n"


def render_legacy_config_txt() -> str:
    """Render ``config.txt`` for partition 1 of today's station."""
    return "[all]\nkernel=vmlinuz\ninitramfs initrd.img followkernel\ncmdline=cmdline.txt\n"


def render_legacy_fstab(*, mbr_disk_id: int, noinit_itable: bool = False) -> str:
    """Render ``/etc/fstab`` naming both partitions by MBR ``PARTUUID=``."""
    root_opts = "defaults,noatime,noinit_itable" if noinit_itable else "defaults,noatime"
    return (
        f"PARTUUID={mbr_disk_id:08x}-02 / ext4 {root_opts} 0 1\n"
        f"PARTUUID={mbr_disk_id:08x}-01 /boot/firmware vfat defaults 0 2\n"
    )


#: The station's account as its first set-up made it: user and group 1000, administrator.
_OPERATOR_ACCOUNT_SH = """
old="$(getent passwd 1000 | cut -d: -f1)"
[ -z "$old" ] || userdel -r "$old" 2>/dev/null || true
getent group 1000 >/dev/null && groupdel "$(getent group 1000 | cut -d: -f1)"
groupadd --gid 1000 silvasonic
useradd --uid 1000 --gid 1000 --groups adm,sudo,audio,users --create-home \\
  --shell /bin/bash silvasonic
install -d -o silvasonic -g silvasonic -m 0700 /home/silvasonic/.ssh
install -o silvasonic -g silvasonic -m 0600 /root/.ssh/authorized_keys \\
  /home/silvasonic/.ssh/authorized_keys
printf 'silvasonic ALL=(ALL) NOPASSWD:ALL\\n' > /etc/sudoers.d/010-operator
chmod 0440 /etc/sudoers.d/010-operator
"""


def render_loop_swap_service(swap_path: str = "/var/swap") -> str:
    """Render the systemd unit activating a swap file on a loop device (ADR-0044 §5.6 A-25)."""
    return (
        "[Unit]\n"
        "Description=Silvasonic VM loop-backed swap file\n"
        "After=local-fs.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "RemainAfterExit=yes\n"
        f"ExecStart=/bin/sh -eu -c 'dev=$(losetup --find --show {swap_path}) && swapon \"$dev\"'\n"
        f"ExecStop=/bin/sh -eu -c 'dev=$(losetup -j {swap_path} | cut -d: -f1); "
        '[ -n "$dev" ] && swapoff "$dev" && losetup -d "$dev" || true\'\n'
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def render_nm_wired_connection() -> str:
    """Render a NetworkManager keyfile for automatic wired DHCP inside QEMU usernet."""
    return (
        "[connection]\n"
        "id=vm-wired\n"
        "uuid=7c0e5d2a-0000-4000-8000-000000000001\n"
        "type=ethernet\n"
        "autoconnect=true\n"
        "\n"
        "[ipv4]\n"
        "method=auto\n"
        "\n"
        "[ipv6]\n"
        "method=ignore\n"
    )


def ensure_fixed_ssh_host_keys(key_dir: Path) -> dict[str, tuple[str, str]]:
    """Generate (or reuse) fixed ed25519/ecdsa/rsa SSH host key pairs inside ``key_dir``."""
    ssh_keygen = shutil.which("ssh-keygen")
    if ssh_keygen is None:
        raise VmError("ssh-keygen is required to create fixed SSH host keys")
    key_dir.mkdir(parents=True, exist_ok=True)
    pairs: dict[str, tuple[str, str]] = {}
    for algo in ("ed25519", "ecdsa", "rsa"):
        priv = key_dir / f"ssh_host_{algo}_key"
        pub = key_dir / f"ssh_host_{algo}_key.pub"
        if not (priv.is_file() and pub.is_file()):
            priv.unlink(missing_ok=True)
            pub.unlink(missing_ok=True)
            proc = subprocess.run(
                [
                    ssh_keygen,
                    "-q",
                    "-t",
                    algo,
                    "-N",
                    "",
                    "-C",
                    f"silvasonic-legacy-{algo}",
                    "-f",
                    str(priv),
                ],
                capture_output=True,
                text=True,
                timeout=30.0,
                check=False,
            )
            if proc.returncode != 0:
                raise VmError(f"ssh-keygen ({algo}) failed: {proc.stderr.strip()}")
            os.chmod(priv, 0o600)
        pairs[algo] = (
            priv.read_text(encoding="utf-8"),
            pub.read_text(encoding="utf-8").strip(),
        )
    return pairs


def _create_sparse_target_disk(path: Path, *, size_bytes: int, disk_format: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    if disk_format == "raw":
        with path.open("wb") as fh:
            fh.truncate(size_bytes)
        return
    qemu_img = shutil.which("qemu-img")
    if qemu_img is None:
        raise VmError("qemu-img is required for qcow2 legacy station images")
    proc = subprocess.run(
        [qemu_img, "create", "-q", "-f", "qcow2", str(path), str(size_bytes)],
        capture_output=True,
        text=True,
        timeout=60.0,
        check=False,
    )
    if proc.returncode != 0:
        raise VmError(f"qemu-img create failed: {proc.stderr.strip()}")


def build_legacy_station_disk(
    output_path: Path,
    *,
    base_image: Path,
    ssh_key: Path,
    bundles: VmBundleSet,
    work_dir: Path,
    arch: str,
    spec: LegacyStationSpec = LegacyStationSpec(),
    ssh_host_keys: Mapping[str, tuple[str, str]] | None = None,
    assets_dir: Path = VM_ASSETS_DIR,
) -> LegacyStationDisk:
    """Build a complete MBR Debian 13 disk image shaped like today's station (R5).

    Uses only the already-prepared VM base image and Stage 2 bundle (zero
    downloads). Boots the finished MBR disk once through :class:`FirmwareStationVm`
    (R1) to install the Stage 2 release with ``install.py`` and allocate
    unwritten extents for ``spec.fill_fraction`` and ``spec.tail_fill_fraction``.
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    keys = (
        dict(ssh_host_keys)
        if ssh_host_keys is not None
        else ensure_fixed_ssh_host_keys(work_dir / "fixed-ssh-host-keys")
    )
    noinit_itable = spec.disk_size_gib > 32.0

    # Stage config files for the in-VM disk builder.
    cfg_stage = work_dir / "legacy-cfg"
    if cfg_stage.exists():
        shutil.rmtree(cfg_stage)
    (cfg_stage / "ssh-host-keys").mkdir(parents=True)
    (cfg_stage / "config.txt").write_text(render_legacy_config_txt(), encoding="utf-8")
    (cfg_stage / "cmdline.txt").write_text(
        render_legacy_cmdline(mbr_disk_id=spec.mbr_disk_id, arch=arch, noinit_itable=noinit_itable),
        encoding="utf-8",
    )
    (cfg_stage / "fstab").write_text(
        render_legacy_fstab(mbr_disk_id=spec.mbr_disk_id, noinit_itable=noinit_itable),
        encoding="utf-8",
    )
    (cfg_stage / "wired.nmconnection").write_text(render_nm_wired_connection(), encoding="utf-8")
    (cfg_stage / "silvasonic-vm-loop-swap.service").write_text(
        render_loop_swap_service("/var/swap"), encoding="utf-8"
    )
    for algo, (priv_pem, pub_line) in keys.items():
        (cfg_stage / "ssh-host-keys" / f"ssh_host_{algo}_key").write_text(
            priv_pem, encoding="utf-8"
        )
        (cfg_stage / "ssh-host-keys" / f"ssh_host_{algo}_key.pub").write_text(
            pub_line.rstrip("\n") + "\n", encoding="utf-8"
        )
    for helper in ("vm_boot_channel.py", "vm_extent_fill.py", "vm_register_fill.py"):
        shutil.copyfile(assets_dir / helper, cfg_stage / helper)

    _create_sparse_target_disk(
        output_path, size_bytes=spec.disk_size_bytes, disk_format=spec.disk_format
    )

    # Phase 1: partition, format, and populate the MBR disk inside a short-lived builder VM.
    builder_vm = StationVm(
        base_image,
        work_dir=work_dir / "builder-vm",
        ssh_key=ssh_key,
        arch=arch,
        case_name="build-legacy-station",
        restrict_network=True,
        disk_cache="unsafe",
        extra_disk=output_path,
        use_overlay=True,
    )
    try:
        builder_vm.start(boot_timeout=240.0, wait_systemd=True)
        builder_vm.copy_in(
            assets_dir / "build_legacy_station_disk.py",
            "/usr/local/lib/silvasonic-vm/build_legacy_station_disk.py",
        )
        builder_vm.exec(
            ["chmod", "0755", "/usr/local/lib/silvasonic-vm/build_legacy_station_disk.py"],
            check=True,
        )
        builder_vm.exec(["rm", "-rf", "/root/legacy-cfg"], check=True)
        builder_vm.copy_in(cfg_stage, "/root/legacy-cfg", recursive=True)
        builder_vm.exec(
            [
                "python3",
                "-I",
                "-B",
                "/usr/local/lib/silvasonic-vm/build_legacy_station_disk.py",
                "--disk",
                "/dev/vdb",
                "--disk-id",
                spec.mbr_disk_id_hex,
                "--boot-size-mib",
                str(spec.boot_size_mib),
                "--swap-file-mib",
                str(spec.swap_file_mib),
                "--config-dir",
                "/root/legacy-cfg",
            ],
            timeout=300.0,
            check=True,
        )
        builder_vm.shutdown(timeout=60.0)
    finally:
        builder_vm.close()

    # Phase 2: boot the MBR disk via R1, install Stage 2 via install.py, and fill extents.
    fill_report: dict[str, Any] = {}
    install_vm = FirmwareStationVm(
        output_path,
        work_dir=work_dir / "install-vm",
        ssh_key=ssh_key,
        arch=arch,
        case_name="install-legacy-station",
        restrict_network=True,
        disk_cache="unsafe",
        watchdog_enabled=False,
    )
    try:
        install_vm.start(boot_timeout=240.0, wait_systemd=True)
        hash_res = install_vm.exec(
            ["/usr/bin/caddy", "hash-password", "--plaintext", "vm-test-password"],
            check=True,
        )
        pw_hash = hash_res.stdout.strip().splitlines()[-1].strip()
        install_vm.write_file(
            "/etc/silvasonic/gateway.env",
            build_gateway_env_content(pw_hash),
            mode=0o600,
            owner="root:root",
        )
        # Today's station was installed before the fixed number 450 (ADR-0056 P3). Its station
        # user is the first account of the system, the one the operator signs in with: a key,
        # sudo without a password, a home of its own. Step 2 changes the number below them.
        install_vm.exec(["rm", "-rf", "/root/legacy-cfg"], check=True)
        install_vm.exec(["sh", "-eu", "-c", _OPERATOR_ACCOUNT_SH], check=True)
        install_vm.exec(["install", "-d", "-m", "0700", STAGED_RELEASE_DIR], check=True)
        tarball = bundles.box_bundles.release_a.tarball_path
        remote_tar = f"{STAGED_RELEASE_DIR}/{tarball.name}"
        install_vm.copy_in(tarball, remote_tar)
        install_vm.exec(["chmod", "0644", remote_tar], check=True)
        install_vm.exec(
            ["python3", "-I", "-B", "-c", build_extract_operator_scripts_py(remote_tar)],
            check=True,
        )
        remote_cache = "/root/silvasonic-models-cache"
        install_vm.exec(["rm", "-rf", remote_cache], check=True)
        install_vm.copy_in(bundles.box_bundles.models_cache, remote_cache, recursive=True)
        install_vm.exec(["chmod", "0700", remote_cache], check=True)

        inst_res = install_vm.exec(
            build_installer_argv(
                ["install", "--offline-models", "--models-cache", remote_cache, remote_tar]
            ),
            timeout=240.0,
            check=False,
        )
        inst_doc: dict[str, Any] = parse_json_stdout(inst_res.stdout, context="install.py install")
        if (
            inst_res.returncode != 0
            or inst_doc.get("ok") is not True
            or inst_doc.get("release_id") != bundles.box_bundles.release_a.release_id
        ):
            raise VmError(
                f"legacy station install.py failed (exit {inst_res.returncode}): "
                f"{inst_res.stdout}\n{inst_res.stderr}"
            )

        if spec.fill_fraction > 0.0 or spec.tail_fill_fraction > 0.0:
            fill_res = install_vm.exec(
                [
                    "python3",
                    "-I",
                    "-B",
                    "/usr/local/lib/silvasonic-vm/vm_extent_fill.py",
                    "--dir",
                    "/var/lib/silvasonic/vm-fill",
                    "--fill-fraction",
                    str(spec.fill_fraction),
                    "--tail-fill-fraction",
                    str(spec.tail_fill_fraction),
                    "--tail-size-mib",
                    str(spec.tail_size_mib),
                ],
                timeout=120.0,
                check=True,
            )
            fill_report = parse_json_stdout(fill_res.stdout, context="vm_extent_fill.py")
            if spec.fill_as_recordings:
                install_vm.exec(
                    ["chown", "-R", "silvasonic:silvasonic", "/var/lib/silvasonic/vm-fill"],
                    check=True,
                )
                install_vm.exec(
                    [
                        "runuser",
                        "-u",
                        "silvasonic",
                        "--",
                        "/opt/silvasonic/current/venv/bin/python",
                        "/usr/local/lib/silvasonic-vm/vm_register_fill.py",
                    ],
                    timeout=120.0,
                    check=True,
                )

        install_vm.shutdown(timeout=60.0)
    finally:
        install_vm.close()

    return LegacyStationDisk(
        disk_path=output_path,
        spec=spec,
        ssh_host_public_keys={algo: pub for algo, (_priv, pub) in keys.items()},
        release_id=bundles.box_bundles.release_a.release_id,
        fill_report=fill_report,
    )


__all__ = [
    "DEFAULT_LEGACY_MBR_DISK_ID",
    "DEFAULT_TAIL_SIZE_MIB",
    "LegacyStationDisk",
    "LegacyStationSpec",
    "build_legacy_station_disk",
    "ensure_fixed_ssh_host_keys",
    "render_legacy_cmdline",
    "render_legacy_config_txt",
    "render_legacy_fstab",
    "render_loop_swap_service",
    "render_nm_wired_connection",
]
