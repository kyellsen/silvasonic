"""Stdlib-only bridge to ``deploy/slot`` modules, ``persistence.tsv``, and Pi 5 / VM boot info.

Every A/B slot primitive — bundle signature verification, streaming writes with
read-back, ``autoboot.txt`` single-sector commit, state persistence, unit
validation, and activation — comes directly from ``deploy/slot`` (never a second
implementation). Loaded via ``importlib`` so ``deploy/convert`` stays strictly
stdlib-only and runs both from a repository checkout and from a directory copied
onto a station.
"""

from __future__ import annotations

import contextlib
import csv
import importlib
import json
import os
import select
import shutil
import socket
import stat
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from _convert.common import PreconditionError

#: Environment variables overriding discovery of switcher, persistence table, and DT root.
ENV_SLOT_LIB_DIR = "SILVASONIC_SLOT_LIB_DIR"
ENV_SLOT_BIN = "SILVASONIC_SLOT_BIN"
ENV_PERSISTENCE_TSV = "SILVASONIC_PERSISTENCE_TSV"
ENV_DT_ROOT = "SILVASONIC_SLOT_DT_ROOT"

#: Virtio-serial device exposed by the station VM rig's stand-in firmware.
VM_BOOTCTL_DEVICE = Path("/dev/virtio-ports/org.silvasonic.bootctl")

#: Default Pi 5 hardware and VM stand-in device-tree roots.
PI_DT_ROOT = Path("/proc/device-tree")
VM_DT_ROOT = Path("/run/silvasonic-dt")


def _convert_dir() -> Path:
    return Path(__file__).resolve().parents[1]


def find_slot_lib_dir(explicit: Path | None = None) -> Path:
    """Locate the directory containing the ``silvasonic_slot`` Python package."""
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(explicit)
    env_val = os.environ.get(ENV_SLOT_LIB_DIR, "").strip()
    if env_val:
        candidates.append(Path(env_val))

    cdir = _convert_dir()
    # 1. Sibling deploy/slot inside repo or rsync'd deploy/ tree
    candidates.append(cdir.parent / "slot" / "usr" / "local" / "libexec")
    # 2. Copied right next to convert/ on a station
    candidates.append(cdir / "slot" / "usr" / "local" / "libexec")
    candidates.append(cdir.parent / "silvasonic_slot_lib")
    # 3. Installed inside an A/B image slot
    candidates.append(Path("/usr/local/libexec"))

    for cand in candidates:
        if (cand / "silvasonic_slot" / "__init__.py").is_file():
            return cand
    raise PreconditionError(
        "cannot locate silvasonic_slot package (deploy/slot/usr/local/libexec/silvasonic_slot); "
        f"set {ENV_SLOT_LIB_DIR} or copy deploy/slot alongside deploy/convert. Checked: "
        + ", ".join(str(c) for c in candidates)
    )


def find_slot_bin(explicit: Path | None = None) -> Path | None:
    """Locate the executable ``silvasonic-slot`` CLI entrypoint if available."""
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(explicit)
    env_val = os.environ.get(ENV_SLOT_BIN, "").strip()
    if env_val:
        candidates.append(Path(env_val))
    cdir = _convert_dir()
    candidates.append(cdir.parent / "slot" / "usr" / "local" / "sbin" / "silvasonic-slot")
    candidates.append(cdir / "slot" / "usr" / "local" / "sbin" / "silvasonic-slot")
    candidates.append(Path("/usr/local/sbin/silvasonic-slot"))
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def load_slot_module(submodule: str, *, slot_lib_dir: Path | None = None) -> Any:
    """Import and return ``silvasonic_slot.<submodule>`` from ``deploy/slot``."""
    lib_dir = find_slot_lib_dir(slot_lib_dir)
    lib_str = str(lib_dir)
    if lib_str not in sys.path:
        sys.path.insert(0, lib_str)
    return importlib.import_module(f"silvasonic_slot.{submodule}")


def find_persistence_tsv(explicit: Path | None = None) -> Path:
    """Locate ``deploy/image/persistence.tsv``."""
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(explicit)
    env_val = os.environ.get(ENV_PERSISTENCE_TSV, "").strip()
    if env_val:
        candidates.append(Path(env_val))
    cdir = _convert_dir()
    candidates.append(cdir.parent / "image" / "persistence.tsv")
    candidates.append(cdir / "persistence.tsv")
    candidates.append(Path("/usr/share/silvasonic/persistence.tsv"))
    for cand in candidates:
        if cand.is_file():
            return cand
    raise PreconditionError(
        "cannot locate deploy/image/persistence.tsv; pass --persistence-tsv or copy "
        "deploy/image/persistence.tsv alongside deploy/convert. Checked: "
        + ", ".join(str(c) for c in candidates)
    )


@dataclass(frozen=True)
class PersistenceRow:
    """One parsed row of ``deploy/image/persistence.tsv``."""

    row_number: int
    adr_item: str
    kind: str
    data_rel: str
    target_path: str
    owner: str
    group: str
    mode: int | None
    mount_dep_units: tuple[str, ...]
    notes: str


def load_persistence_rows(path: Path) -> tuple[PersistenceRow, ...]:
    """Parse ``persistence.tsv`` strictly without dropping any row."""
    raw_lines = [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not raw_lines:
        raise PreconditionError(f"persistence table {path} is empty")
    reader = csv.DictReader(raw_lines, delimiter="\t")
    required = {
        "adr_item",
        "kind",
        "data_rel",
        "target_path",
        "owner",
        "group",
        "mode",
        "mount_dep_units",
        "notes",
    }
    if reader.fieldnames is None or not required.issubset(set(reader.fieldnames)):
        raise PreconditionError(f"persistence table {path} missing columns: {reader.fieldnames}")

    rows: list[PersistenceRow] = []
    for idx, row in enumerate(reader, start=2):
        mode_raw = (row["mode"] or "").strip()
        dep_raw = (row["mount_dep_units"] or "").strip()
        rows.append(
            PersistenceRow(
                row_number=idx,
                adr_item=(row["adr_item"] or "").strip(),
                kind=(row["kind"] or "").strip(),
                data_rel=(row["data_rel"] or "").strip().strip("/"),
                target_path=(row["target_path"] or "").strip(),
                owner=(row["owner"] or "").strip(),
                group=(row["group"] or "").strip(),
                mode=int(mode_raw, 8) if mode_raw else None,
                mount_dep_units=tuple(u.strip() for u in dep_raw.split(",") if u.strip()),
                notes=(row["notes"] or "").strip(),
            )
        )
    return tuple(rows)


def resolve_dt_root(explicit: Path | None = None) -> Path:
    """Resolve the device-tree root holding ``chosen/bootloader/{partition,tryboot}``."""
    if explicit is not None:
        return explicit
    env_val = os.environ.get(ENV_DT_ROOT, "").strip()
    if env_val:
        return Path(env_val)
    if (PI_DT_ROOT / "chosen" / "bootloader" / "partition").is_file():
        return PI_DT_ROOT
    if (VM_DT_ROOT / "chosen" / "bootloader" / "partition").is_file():
        return VM_DT_ROOT
    # Legacy env variable used by station_vm assets (points directly at .../chosen/bootloader)
    vm_env = os.environ.get("SILVASONIC_BOOTLOADER_DT_DIR", "").strip()
    if vm_env:
        p = Path(vm_env)
        if p.name == "bootloader" and p.parent.name == "chosen":
            return p.parent.parent
    return PI_DT_ROOT


def read_raw_dt_boot_info(dt_root: Path | None = None) -> tuple[int, bool]:
    """Read raw ``(partition, is_trial)`` big-endian u32s from device tree.

    Unlike ``silvasonic_slot.boot.read_device_tree_booted`` (which accepts only
    partitions 3 and 4), this also decodes partition 1 so Step 6 can report
    explicitly when ``reboot 3`` was ignored and partition 1 booted instead.
    """
    root = resolve_dt_root(dt_root)
    base = root / "chosen" / "bootloader"
    part_file = base / "partition"
    if not part_file.is_file():
        raise PreconditionError(
            f"device tree does not expose booted partition at {part_file}; "
            "cannot prove which partition the firmware booted"
        )
    raw_part = part_file.read_bytes()
    if len(raw_part) != 4:
        raise PreconditionError(
            f"device-tree partition file {part_file} has {len(raw_part)} bytes (expected 4)"
        )
    partition = int(struct.unpack(">I", raw_part)[0])

    tryboot_file = base / "tryboot"
    is_trial = False
    if tryboot_file.is_file():
        raw_tb = tryboot_file.read_bytes()
        if len(raw_tb) != 4:
            raise PreconditionError(
                f"device-tree tryboot file {tryboot_file} has {len(raw_tb)} bytes (expected 4)"
            )
        tb_val = int(struct.unpack(">I", raw_tb)[0])
        if tb_val not in (0, 1):
            raise PreconditionError(f"unexpected device-tree tryboot value: {tb_val}")
        is_trial = tb_val == 1

    return partition, is_trial


def _send_vm_bootctl_reboot(arg: str, *, bootctl_device: Path = VM_BOOTCTL_DEVICE) -> None:
    """Deliver a reboot argument over QEMU's virtio-serial ``org.silvasonic.bootctl`` port."""
    wire = (json.dumps({"cmd": "reboot", "arg": arg}, separators=(",", ":")) + "\n").encode("utf-8")
    st = bootctl_device.stat()
    if stat.S_ISSOCK(st.st_mode):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(5.0)
            sock.connect(str(bootctl_device))
            sock.sendall(wire)
            buf = bytearray()
            while b"\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf.extend(chunk)
    else:
        fd = os.open(bootctl_device, os.O_RDWR | os.O_NONBLOCK)
        try:
            view = memoryview(wire)
            written = 0
            deadline = time.monotonic() + 5.0
            while written < len(view):
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise PreconditionError(f"timed out writing to {bootctl_device}")
                _, wlist, _ = select.select([], [fd], [], rem)
                if wlist:
                    written += os.write(fd, view[written:])
            buf = bytearray()
            while b"\n" not in buf:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise PreconditionError(f"timed out awaiting ACK from {bootctl_device}")
                rlist, _, _ = select.select([fd], [], [], rem)
                if rlist:
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        break
                    buf.extend(chunk)
        finally:
            os.close(fd)
    line = buf.split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
    reply = json.loads(line) if line else {}
    if not isinstance(reply, dict) or reply.get("ok") is not True:
        raise PreconditionError(f"bootctl rejected reboot arg {arg!r}: {reply!r}")


def make_boot_command_runner(
    *,
    bootctl_device: Path = VM_BOOTCTL_DEVICE,
    base_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> Callable[[list[str]], subprocess.CompletedProcess[str]]:
    """Build a command runner for ``Pi5FirmwareBootBackend`` that supports both Pi 5 and VM.

    On a real Raspberry Pi 5 (no virtio-serial ``bootctl`` port), commands run verbatim
    (``reboot "0 tryboot"`` passes the argument to the kernel restart handler and firmware).
    Inside the station VM rig, ``reboot <arg>`` delivers ``arg`` over ``bootctl`` first and
    then invokes plain ``reboot``.
    """
    runner = base_runner or (
        lambda cmd: subprocess.run(cmd, capture_output=True, text=True, check=False)
    )

    def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd and cmd[0] == "reboot" and bootctl_device.exists():
            arg = cmd[1] if len(cmd) > 1 else ""
            _send_vm_bootctl_reboot(arg, bootctl_device=bootctl_device)
            return runner(["reboot"])
        if (
            cmd
            and cmd[0] == "systemctl"
            and len(cmd) >= 2
            and cmd[1] == "reboot"
            and bootctl_device.exists()
        ):
            _send_vm_bootctl_reboot("", bootctl_device=bootctl_device)
        return runner(cmd)

    return _run


def request_reboot_with_arg(
    arg: str,
    *,
    bootctl_device: Path = VM_BOOTCTL_DEVICE,
    reboot_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> None:
    """Invoke ``reboot <arg>`` on Pi 5 or deliver ``arg`` over VM ``bootctl`` then reboot."""
    runner = make_boot_command_runner(bootctl_device=bootctl_device, base_runner=reboot_runner)
    cmd = ["reboot", arg] if arg.strip() else ["systemctl", "reboot"]
    proc = runner(cmd)
    if proc.returncode != 0:
        raise PreconditionError(
            f"reboot command {' '.join(cmd)!r} failed (rc={proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()}"
        )


@contextlib.contextmanager
def mount_partition(
    device: Path,
    *,
    fstype: str,
    mountpoint: Path,
    writable: bool,
    mount_bin: str = "mount",
    umount_bin: str = "umount",
) -> Generator[Path]:
    """Temporarily mount *device* at *mountpoint* and always unmount on exit.

    Live behaviour note (from AB4a addendum): ``umount`` runs in ``finally`` even
    after a failure or simulated kill; a busy mountpoint raises ``PreconditionError``
    rather than leaving the partition silently mounted.
    """
    mountpoint.mkdir(parents=True, exist_ok=True)
    opts = "rw,noatime" if writable else "ro,noatime"
    proc = subprocess.run(
        [mount_bin, "-t", fstype, "-o", opts, str(device), str(mountpoint)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise PreconditionError(
            f"failed to mount {device} ({fstype}, {opts}) at {mountpoint}: "
            f"{(proc.stderr or proc.stdout).strip()}"
        )
    body_exc: BaseException | None = None
    try:
        yield mountpoint
    except BaseException as exc:
        body_exc = exc
        raise
    finally:
        uproc = subprocess.run(
            [umount_bin, str(mountpoint)],
            capture_output=True,
            text=True,
            check=False,
        )
        if uproc.returncode != 0:
            # Best-effort sync before retry once
            os.sync()
            retry = subprocess.run(
                [umount_bin, str(mountpoint)],
                capture_output=True,
                text=True,
                check=False,
            )
            if retry.returncode != 0 and body_exc is None:
                err_txt = (retry.stderr or retry.stdout or uproc.stderr or uproc.stdout).strip()
                raise PreconditionError(
                    f"failed to unmount busy mountpoint {mountpoint} ({device}): {err_txt}"
                )


def parse_passwd_map(passwd_path: Path) -> dict[str, tuple[int, int, str]]:
    """Parse ``etc/passwd`` into ``{name: (uid, gid, home)}``."""
    out: dict[str, tuple[int, int, str]] = {}
    if not passwd_path.is_file():
        raise PreconditionError(f"passwd file not found: {passwd_path}")
    for line in passwd_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split(":")
        if len(parts) >= 6 and parts[2].isdigit() and parts[3].isdigit():
            out[parts[0]] = (int(parts[2]), int(parts[3]), parts[5])
    return out


def parse_group_map(group_path: Path) -> dict[str, int]:
    """Parse ``etc/group`` into ``{name: gid}``."""
    out: dict[str, int] = {}
    if not group_path.is_file():
        raise PreconditionError(f"group file not found: {group_path}")
    for line in group_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split(":")
        if len(parts) >= 3 and parts[2].isdigit():
            out[parts[0]] = int(parts[2])
    return out


def read_release_info(root: Path) -> tuple[str | None, int | None]:
    """Read ``(release_id, schema_head)`` from ``<root>/opt/silvasonic/current``."""
    current = root / "opt" / "silvasonic" / "current"
    release: str | None = None
    schema_head: int | None = None

    rel_env = current / "release.env"
    if rel_env.is_file():
        for raw in rel_env.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if line.startswith("SILVASONIC_RELEASE_VERSION="):
                val = line.split("=", 1)[1].strip().strip("'\"")
                if val:
                    release = val

    manifest_path = current / "manifest.json"
    if manifest_path.is_file():
        with contextlib.suppress(OSError, UnicodeDecodeError, json.JSONDecodeError):
            doc = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(doc, dict):
                if release is None:
                    ver = doc.get("version")
                    commit = doc.get("commit")
                    if isinstance(ver, str) and isinstance(commit, str) and len(commit) >= 8:
                        release = f"{ver}+{commit[:8]}"
                raw_sh = doc.get("schema_head")
                if isinstance(raw_sh, int) and not isinstance(raw_sh, bool) and raw_sh >= 1:
                    schema_head = raw_sh
                else:
                    raw_min = doc.get("min_schema_version")
                    if isinstance(raw_min, int) and not isinstance(raw_min, bool) and raw_min >= 1:
                        schema_head = raw_min
    return release, schema_head


def resolve_partition_device(disk_path: Path, part_number: int) -> Path:
    """Derive standard Linux partition device path (``nvme0n1p3`` or ``vda3``)."""
    name = disk_path.name
    sep = "p" if name and name[-1].isdigit() else ""
    return disk_path.parent / f"{name}{sep}{part_number}"


def verify_confirmed_running_image_slot(
    *,
    data_dir: Path,
    bootsel_dir: Path,
    dt_root: Path | None,
    slot_lib_dir: Path | None,
    step_label: str,
    require_dt: bool = True,
) -> str:
    """Verify the running slot is a confirmed image slot (shared by Steps 11 and 12, M2).

    Accepts a trial boot (``tryboot=1`` in device tree) whose booted partition
    matches the slot confirmed by BOTH ``autoboot.txt`` and ``data/update/state.json``
    with ``pending_trial is None``, matching ``silvasonic_slot.switcher``.
    """
    autoboot_mod = load_slot_module("autoboot", slot_lib_dir=slot_lib_dir)
    state_mod = load_slot_module("state", slot_lib_dir=slot_lib_dir)

    slot_st = state_mod.read_state(data_dir / "update" / "state.json")
    if (
        slot_st is None
        or slot_st.pending_trial is not None
        or slot_st.confirmed_slot not in ("a", "b")
    ):
        raise PreconditionError(
            f"refusing {step_label}: data/update/state.json does not record a confirmed A/B slot "
            "without a pending trial"
        )
    confirmed_slot = slot_st.confirmed_slot
    slot_rec = slot_st.slots[confirmed_slot]
    if slot_rec.kind != "image" or slot_rec.status != "confirmed":
        raise PreconditionError(
            f"refusing {step_label}: confirmed slot {confirmed_slot!r} is not a confirmed "
            f"image slot (kind={slot_rec.kind!r}, status={slot_rec.status!r})"
        )

    ab_state = autoboot_mod.inspect_autoboot_file(bootsel_dir / "autoboot.txt")
    expected_ab = f"valid_{confirmed_slot}"
    if ab_state != expected_ab:
        raise PreconditionError(
            f"refusing {step_label}: partition 1 autoboot.txt state is {ab_state!r}, expected "
            f"{expected_ab!r} matching confirmed slot {confirmed_slot!r}"
        )

    dt_available = dt_root is not None or (
        Path("/proc/device-tree/chosen/bootloader/partition").is_file()
        or Path("/run/silvasonic-dt/chosen/bootloader/partition").is_file()
    )
    if require_dt or dt_available:
        booted_part, _is_trial = read_raw_dt_boot_info(dt_root)
        expected_part = 3 if confirmed_slot == "a" else 4
        if booted_part != expected_part:
            raise PreconditionError(
                f"refusing {step_label}: booted device tree reports partition={booted_part}, "
                f"expected confirmed slot {confirmed_slot!r} (partition={expected_part})"
            )
    return confirmed_slot


def make_slot_write_runner(
    *,
    slot_bin: Path | None = None,
    use_systemd_run: bool = True,
) -> Callable[[list[str]], subprocess.CompletedProcess[str]] | None:
    """Return a ``systemd-run`` command runner for ``IOWeight=50`` writes when available.

    When running on a live station with systemd (and ``silvasonic-slot`` located),
    ``SlotSwitcher._write_slot_image`` / Step 7 / Step 9 streams compressed images
    inside a transient unit with ``IOWeight=50`` (1/20 of capture, ADR-0044 §5.4).
    """
    if not use_systemd_run:
        return None
    if os.geteuid() != 0:
        return None
    if shutil.which("systemd-run") is None:
        return None
    if find_slot_bin(slot_bin) is None:
        return None
    if not Path("/run/systemd/system").is_dir():
        return None
    return lambda cmd: subprocess.run(cmd, capture_output=True, text=True, check=False)
