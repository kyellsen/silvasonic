"""Step 0: Read-only station inventory, hard-blocker detection, and report generation (R2)."""

from __future__ import annotations

import fcntl
import gzip
import hashlib
import json
import os
import re
import stat
import struct
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from _convert import ext4, fat, gpt
from _convert.common import (
    TARGET_STATION_GID,
    TARGET_STATION_UID,
    BlockedError,
    KillHook,
    PreconditionError,
    StateStore,
    atomic_write_bytes,
    find_unknown_top_level_entries,
    fingerprint_from_table,
    new_initial_state,
    resolve_keep_paths,
    under_root,
    utc_now_iso,
)

#: Minimum total RAM (MiB) required to host /run/nextroot + e2fsck working set safely (A-26).
DEFAULT_MIN_MEMORY_MIB = 1024

#: Paths relative to ``root`` that Step 4 knows how to rewrite safely.
REWRITABLE_MBR_PATHS: frozenset[str] = frozenset(
    {
        "boot/firmware/cmdline.txt",
        "etc/fstab",
        "etc/initramfs-tools/conf.d/resume",
    }
)

#: Directories below ``root`` scanned recursively for MBR disk identifier references (L6).
_MBR_SCAN_DIRS: tuple[str, ...] = (
    "boot",
    "etc",
    "usr/local",
    "opt",
    "var/spool/cron",
    "var/lib/silvasonic/config",
    "root",
    "home",
)
_MBR_SCAN_FILES: tuple[str, ...] = ()

#: Linux ``BLKSSZGET`` ioctl to query a block device's logical sector size.
_BLKSSZGET = 0x1268

#: Built-in Pi 5 Wi-Fi interface name when no custom rename rule alters it.
_BUILTIN_WIFI_INTERFACES: frozenset[str] = frozenset({"wlan0", "wlan1"})

#: Kernel watchdog options checked in step 0 (ADR-0044 §5.6 row 0, A-12).
_WATCHDOG_CONFIG_KEYS: tuple[str, ...] = (
    "CONFIG_BCM2835_WDT",
    "CONFIG_WATCHDOG_HANDLE_BOOT_ENABLED",
    "CONFIG_WATCHDOG_OPEN_TIMEOUT",
)


@dataclass(frozen=True)
class Blocker:
    """A fatal finding that makes the conversion impossible."""

    code: str
    reason: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        """Serialize to JSON dictionary."""
        return {"code": self.code, "reason": self.reason, "detail": self.detail}


def _read_passwd_and_group(
    root: Path, station_user: str = "silvasonic"
) -> tuple[dict[str, Any], list[Blocker]]:
    """Inspect /etc/passwd and /etc/group for station user and UID/GID 450 conflicts (A-31)."""
    blockers: list[Blocker] = []
    passwd_path = under_root(root, "/etc/passwd")
    group_path = under_root(root, "/etc/group")

    user_uid: int | None = None
    user_gid: int | None = None
    uid_450_holder: str | None = None
    gid_450_holder: str | None = None

    if passwd_path.is_file():
        for line in passwd_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line or line.startswith("#"):
                continue
            parts = line.split(":")
            if len(parts) < 4:
                continue
            name, uid_s, gid_s = parts[0], parts[2], parts[3]
            if not (uid_s.isdigit() and gid_s.isdigit()):
                continue
            uid, gid = int(uid_s), int(gid_s)
            if name == station_user:
                user_uid, user_gid = uid, gid
            elif uid == TARGET_STATION_UID:
                uid_450_holder = name
    else:
        blockers.append(Blocker("missing_passwd", "/etc/passwd is missing", str(passwd_path)))

    if group_path.is_file():
        for line in group_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line or line.startswith("#"):
                continue
            parts = line.split(":")
            if len(parts) < 3:
                continue
            name, gid_s = parts[0], parts[2]
            if not gid_s.isdigit():
                continue
            gid = int(gid_s)
            if name == station_user:
                user_gid = gid
            elif gid == TARGET_STATION_GID:
                gid_450_holder = name
    else:
        blockers.append(Blocker("missing_group", "/etc/group is missing", str(group_path)))

    if user_uid is None or user_gid is None:
        blockers.append(
            Blocker(
                "missing_station_user",
                f"station account {station_user!r} not found in /etc/passwd or /etc/group",
                f"uid={user_uid}, gid={user_gid}",
            )
        )
    if uid_450_holder is not None:
        blockers.append(
            Blocker(
                "uid_450_taken",
                f"UID {TARGET_STATION_UID} is already taken by another account",
                f"account={uid_450_holder}",
            )
        )
    if gid_450_holder is not None:
        blockers.append(
            Blocker(
                "gid_450_taken",
                f"GID {TARGET_STATION_GID} is already taken by another group",
                f"group={gid_450_holder}",
            )
        )

    info = {
        "name": station_user,
        "uid": user_uid,
        "gid": user_gid,
        "uid_450_holder": uid_450_holder,
        "gid_450_holder": gid_450_holder,
    }
    info.update(_read_station_user_sessions(root, user_uid, station_user))
    return info, blockers


def _read_station_user_sessions(
    root: Path, station_uid: int | None, station_user: str
) -> dict[str, Any]:
    """Read active processes, logind sessions, and linger state of the station user (row 0)."""
    active_pids: list[dict[str, Any]] = []
    proc_dir = under_root(root, "/proc")
    if station_uid is not None and proc_dir.is_dir():
        for entry in sorted(proc_dir.iterdir(), key=lambda p: p.name):
            if not entry.name.isdigit():
                continue
            status_file = entry / "status"
            try:
                raw = status_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            proc_name = ""
            uid_match = False
            for line in raw.splitlines():
                if line.startswith("Name:"):
                    proc_name = line.split(":", 1)[1].strip()
                elif line.startswith("Uid:"):
                    parts = line.split()
                    if any(tok.isdigit() and int(tok) == station_uid for tok in parts[1:]):
                        uid_match = True
            if uid_match:
                active_pids.append({"pid": int(entry.name), "name": proc_name})

    active_sessions: list[str] = []
    sessions_dir = under_root(root, "/run/systemd/sessions")
    if sessions_dir.is_dir():
        for entry in sorted(sessions_dir.iterdir(), key=lambda p: p.name):
            if not entry.is_file() or entry.is_symlink() or entry.name.endswith(".ref"):
                continue
            try:
                text = entry.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            sess_user: str | None = None
            sess_uid: int | None = None
            for line in text.splitlines():
                if line.startswith("USER="):
                    sess_user = line.split("=", 1)[1].strip()
                elif line.startswith("UID="):
                    val = line.split("=", 1)[1].strip()
                    if val.isdigit():
                        sess_uid = int(val)
            if sess_user == station_user or (station_uid is not None and sess_uid == station_uid):
                active_sessions.append(entry.name)

    runtime_dir_exists = (
        under_root(root, f"/run/user/{station_uid}").is_dir() if station_uid is not None else False
    )
    linger_enabled = under_root(root, f"/var/lib/systemd/linger/{station_user}").is_file()

    return {
        "active_pids": active_pids,
        "active_sessions": active_sessions,
        "user_runtime_dir_exists": runtime_dir_exists,
        "linger_enabled": linger_enabled,
    }


def _read_memory_info(
    root: Path, min_memory_mib: int
) -> tuple[dict[str, int | None], list[Blocker]]:
    """Read /proc/meminfo under *root* and check against memory-system floor."""
    blockers: list[Blocker] = []
    meminfo_path = under_root(root, "/proc/meminfo")
    mem_total_kib: int | None = None
    mem_avail_kib: int | None = None

    if meminfo_path.is_file():
        for line in meminfo_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("MemTotal:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    mem_total_kib = int(parts[1])
            elif line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    mem_avail_kib = int(parts[1])

    mem_total_mib = mem_total_kib // 1024 if mem_total_kib is not None else None
    mem_avail_mib = mem_avail_kib // 1024 if mem_avail_kib is not None else None
    if mem_total_mib is None or mem_total_mib < min_memory_mib:
        blockers.append(
            Blocker(
                "memory_too_small",
                f"host memory ({mem_total_mib} MiB) is below required {min_memory_mib} MiB "
                "for the memory system (/run/nextroot)",
                f"mem_total_mib={mem_total_mib}, min_memory_mib={min_memory_mib}",
            )
        )

    return {
        "mem_total_kib": mem_total_kib,
        "mem_available_kib": mem_avail_kib,
        "mem_total_mib": mem_total_mib,
        "mem_available_mib": mem_avail_mib,
        "min_required_mib": min_memory_mib,
    }, blockers


def _scan_mbr_references(root: Path, mbr_disk_id: int) -> tuple[dict[str, Any], list[Blocker]]:
    """Find every text file below *root* naming the MBR disk identifier."""
    mbr_hex = f"{mbr_disk_id:08x}"
    pattern = re.compile(rf"\b(?:PARTUUID=)?{re.escape(mbr_hex)}(?:-\d\d)?\b", re.IGNORECASE)

    candidates: list[Path] = []
    for rel_file in _MBR_SCAN_FILES:
        p = under_root(root, rel_file)
        if p.is_file() and not p.is_symlink():
            candidates.append(p)
    for rel_dir in _MBR_SCAN_DIRS:
        base = under_root(root, rel_dir)
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames.sort()
            filenames.sort()
            cur = Path(dirpath)
            for name in filenames:
                p = cur / name
                if p.is_symlink() or not p.is_file():
                    continue
                candidates.append(p)

    rewritable: list[str] = []
    unrewritable: list[str] = []
    seen: set[str] = set()
    for p in candidates:
        rel = p.relative_to(root).as_posix()
        if rel in seen:
            continue
        seen.add(rel)
        try:
            st = p.lstat()
            if st.st_size > 2 * 1024 * 1024:
                continue
            raw = p.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw:
            continue
        text = raw.decode("utf-8", errors="replace")
        if pattern.search(text):
            if rel in REWRITABLE_MBR_PATHS:
                rewritable.append(rel)
            else:
                unrewritable.append(rel)

    blockers: list[Blocker] = []
    if unrewritable:
        blockers.append(
            Blocker(
                "unrewritable_mbr_reference",
                "found file(s) referencing the MBR disk identifier that the tool cannot rewrite",
                ", ".join(sorted(unrewritable)),
            )
        )
    return {
        "mbr_hex": mbr_hex,
        "scanned_dirs": list(_MBR_SCAN_DIRS),
        "rewritable": sorted(rewritable),
        "unrewritable": sorted(unrewritable),
    }, blockers


def _inspect_wifi_interface_naming(root: Path) -> tuple[dict[str, Any], list[Blocker]]:
    """Inspect NetworkManager Wi-Fi profiles and link-naming rules (A-20, R2).

    Never logs or returns Wi-Fi secrets (PSKs); reads only connection/interface metadata.
    """
    blockers: list[Blocker] = []
    conn_dir = under_root(root, "/etc/NetworkManager/system-connections")
    link_dir = under_root(root, "/etc/systemd/network")
    udev_dir = under_root(root, "/etc/udev/rules.d")

    profiles: list[dict[str, str | None]] = []
    if conn_dir.is_dir():
        for entry in sorted(conn_dir.iterdir()):
            if not entry.is_file() or entry.is_symlink():
                continue
            conn_type: str | None = None
            iface_name: str | None = None
            section = ""
            for line in entry.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.strip()
                if stripped.startswith("[") and stripped.endswith("]"):
                    section = stripped[1:-1].strip().lower()
                elif section == "connection" and "=" in stripped:
                    key, val = stripped.split("=", 1)
                    key = key.strip().lower()
                    val = val.strip()
                    if key == "type":
                        conn_type = val
                    elif key == "interface-name":
                        iface_name = val
            if conn_type == "wifi":
                profiles.append({"file": entry.name, "interface_name": iface_name})

    link_files = (
        sorted(p.name for p in link_dir.glob("*.link") if p.is_file()) if link_dir.is_dir() else []
    )
    udev_net_rules = (
        sorted(p.name for p in udev_dir.glob("*net*.rules") if p.is_file())
        if udev_dir.is_dir()
        else []
    )

    # Check if any Wi-Fi profile pins an interface name that would change in the A/B image
    # (which does not carry custom .link files such as 73-usb-net-by-mac.link or persistent-net)
    for prof in profiles:
        iface = prof["interface_name"]
        if iface is not None and iface not in _BUILTIN_WIFI_INTERFACES:
            blockers.append(
                Blocker(
                    "wifi_interface_name_change",
                    f"Wi-Fi profile {prof['file']!r} pins interface {iface!r}, which will change "
                    "without custom naming rules in the image",
                    f"profile={prof['file']}, interface_name={iface}, link_files={link_files}",
                )
            )
    if (
        not blockers
        and profiles
        and any(p["interface_name"] is not None for p in profiles)
        and (link_files or udev_net_rules)
    ):
        # Also detect custom .link rules that rename wlan devices
        for lf in link_files:
            content = (link_dir / lf).read_text(encoding="utf-8", errors="replace")
            if "wlan" in content.lower() and "namepolicy" in content.lower():
                blockers.append(
                    Blocker(
                        "wifi_interface_name_change",
                        f"custom network link rule {lf!r} renames Wi-Fi interfaces "
                        "and is not carried into the A/B image",
                        f"link_file={lf}",
                    )
                )
                break

    return {
        "wifi_profiles": profiles,
        "systemd_link_files": link_files,
        "udev_net_rules": udev_net_rules,
    }, blockers


def _read_kernel_watchdog_config(root: Path) -> dict[str, str | None]:
    """Read kernel watchdog options from /proc/config.gz or /boot/config-* (A-12)."""
    values: dict[str, str | None] = {k: None for k in _WATCHDOG_CONFIG_KEYS}
    text: str | None = None

    proc_cfg = under_root(root, "/proc/config.gz")
    if proc_cfg.is_file():
        try:
            text = gzip.decompress(proc_cfg.read_bytes()).decode("utf-8", errors="replace")
        except OSError:
            text = None
    if text is None:
        boot_dir = under_root(root, "/boot")
        if boot_dir.is_dir():
            configs = sorted(boot_dir.glob("config-*"))
            if configs:
                text = configs[-1].read_text(encoding="utf-8", errors="replace")

    if text is not None:
        for line in text.splitlines():
            stripped = line.strip()
            for key in _WATCHDOG_CONFIG_KEYS:
                if stripped.startswith(f"{key}="):
                    values[key] = stripped.split("=", 1)[1].strip()
                elif stripped == f"# {key} is not set":
                    values[key] = "n"
    return values


def _read_crontabs(root: Path) -> dict[str, Any]:
    """List system and per-user cron tables under *root* (ADR-0044 §5.6 row 0)."""
    user_crons: list[str] = []
    spool = under_root(root, "/var/spool/cron/crontabs")
    if spool.is_dir():
        user_crons = sorted(p.name for p in spool.iterdir() if p.is_file())
    cron_d: list[str] = []
    cron_d_dir = under_root(root, "/etc/cron.d")
    if cron_d_dir.is_dir():
        cron_d = sorted(p.name for p in cron_d_dir.iterdir() if p.is_file())
    return {
        "user_crontabs": user_crons,
        "etc_cron_d": cron_d,
        "etc_crontab_exists": under_root(root, "/etc/crontab").is_file(),
    }


def _read_service_states(root: Path) -> dict[str, Any]:
    """Read presence/enablement of rpi-connect and silvasonic-network-helper (A-6, A-19)."""
    etc_systemd = under_root(root, "/etc/systemd/system")
    nh_marker = under_root(root, "/etc/silvasonic/network-helper.enabled").is_file()
    nh_links = (
        sorted(
            p.relative_to(etc_systemd).as_posix()
            for p in etc_systemd.rglob("*network-helper*")
            if p.is_symlink() or p.is_file()
        )
        if etc_systemd.is_dir()
        else []
    )
    rpi_connect_state = under_root(root, "/var/lib/rpi-connect").exists() or any(
        (under_root(root, "/home")).glob("*/.config/rpi-connect*")
        if under_root(root, "/home").is_dir()
        else ()
    )
    return {
        "network_helper_marker": nh_marker,
        "network_helper_unit_links": nh_links,
        "rpi_connect_present": rpi_connect_state,
    }


def _read_nvme_atomic_write_unit(root: Path, disk_path: Path) -> dict[str, str | None]:
    """Read controller atomic write unit and logical block size (sysfs/BLKSSZGET, A-27, M5)."""
    dev_name = disk_path.resolve().name
    queue_dir = under_root(root, f"/sys/block/{dev_name}/queue")
    out: dict[str, str | None] = {
        "atomic_write_unit_min_bytes": None,
        "atomic_write_unit_max_bytes": None,
        "logical_block_size": None,
    }
    if queue_dir.is_dir():
        for key in out:
            p = queue_dir / key
            if p.is_file():
                out[key] = p.read_text(encoding="utf-8", errors="replace").strip()
    if out["logical_block_size"] is None and disk_path.exists():
        try:
            if stat.S_ISBLK(os.stat(disk_path).st_mode):
                fd = os.open(str(disk_path), os.O_RDONLY)
                try:
                    buf = bytearray(4)
                    fcntl.ioctl(fd, _BLKSSZGET, buf, True)
                    out["logical_block_size"] = str(struct.unpack("<I", buf)[0])
                finally:
                    os.close(fd)
        except OSError:
            pass
    return out


def _read_changed_package_files(root: Path) -> list[str]:
    """Return changed package files via ``dpkg --verify`` when dpkg status exists under *root*."""
    if not under_root(root, "/var/lib/dpkg/status").is_file():
        return []
    cmd = ["dpkg", "--verify"]
    if root != Path("/"):
        cmd.append(f"--root={root}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _has_later_conversion_progress(state: dict[str, Any]) -> bool:
    """Return True if *state* already holds copies or progress beyond step 0."""
    copies_section = state.get("copies")
    if isinstance(copies_section, dict) and (
        copies_section.get("taken") or copies_section.get("verified")
    ):
        return True
    if (
        state.get("saved_sector0_path")
        or state.get("gpt_identifiers")
        or state.get("step4_backups")
    ):
        return True
    steps = state.get("steps")
    if isinstance(steps, dict):
        for step_num, info in steps.items():
            if (
                str(step_num) != "0"
                and isinstance(info, dict)
                and info.get("status", "pending") != "pending"
            ):
                return True
    return False


def run_step0(
    *,
    root: Path,
    disk_path: Path,
    root_part_path: Path,
    state_dir: Path,
    apply: bool = False,
    boot_part_path: Path | None = None,
    boot_fs_uuid: str | None = None,
    station_user: str = "silvasonic",
    keep_paths: Sequence[Path] = (),
    data_root_rel: str = "var/lib/silvasonic",
    min_memory_mib: int = DEFAULT_MIN_MEMORY_MIB,
    boot_slot_bytes: int = gpt.BOOT_SLOT_SIZE_BYTES,
    root_slot_bytes: int = gpt.ROOT_SLOT_SIZE_BYTES,
    safety_margin_bytes: int = gpt.SHRINK_SAFETY_MARGIN_BYTES,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Run Step 0 read-only inventory and record state/report strictly under *state_dir*.

    Writes NOTHING to *root*, *disk_path*, or *root_part_path*.
    Raises ``BlockedError`` if any hard blocker is detected.
    """
    plan = [
        f"Step 0 read-only inventory plan for root={root}, disk={disk_path}, "
        f"root_part={root_part_path}:",
        "  - Parse MBR partition table and compute §5.2 6-partition GPT target geometry",
        "  - Inspect ext4 features, UUID, block count, and used blocks behind new end (dumpe2fs)",
        "  - Time a strictly read-only filesystem check (e2fsck -n -f)",
        "  - Check UID/GID 450 availability, memory floor, MBR ID file references, Wi-Fi naming",
        "  - Read kernel watchdog config, crontabs, rpi-connect/network-helper, NVMe AWUN",
        f"  - Write report and state ONLY under {state_dir} (with --apply)",
    ]
    for line in plan:
        print(line)

    blockers: list[Blocker] = []

    table = gpt.parse_disk_table(disk_path)
    if table.table_type != "mbr" or table.mbr_disk_id is None:
        blockers.append(
            Blocker(
                "disk_not_mbr",
                f"expected an MBR partition table before conversion, found {table.table_type}",
                str(disk_path),
            )
        )
    if len(table.partitions) < 2:
        blockers.append(
            Blocker(
                "unexpected_partition_count",
                f"expected 2 partitions on source MBR, found {len(table.partitions)}",
                str(disk_path),
            )
        )

    # First pass of dumpe2fs to read block_size, block_count, features, UUID
    ext4_prelim = ext4.inspect_ext4(root_part_path)
    bad_features = ext4.unshrinkable_features(ext4_prelim.features)
    if bad_features:
        blockers.append(
            Blocker(
                "ext4_unshrinkable_feature",
                f"ext4 has feature(s) resize2fs cannot shrink: {', '.join(bad_features)}",
                f"features={list(ext4_prelim.features)}",
            )
        )

    target_layout_dict: dict[str, Any] = {}
    new_fs_blocks: int | None = None
    if len(table.partitions) >= 2:
        try:
            layout = gpt.compute_target_layout(
                disk_size_bytes=table.total_sectors * table.sector_size,
                sector_size=table.sector_size,
                p1_start=table.partitions[0].start_lba,
                p1_size=table.partitions[0].size_sectors,
                p2_start=table.partitions[1].start_lba,
                fs_block_size=ext4_prelim.block_size,
                boot_slot_bytes=boot_slot_bytes,
                root_slot_bytes=root_slot_bytes,
                safety_margin_bytes=safety_margin_bytes,
            )
            target_layout_dict = layout.to_dict()
            new_fs_blocks = layout.new_fs_blocks
        except Exception as exc:
            blockers.append(
                Blocker("layout_impossible", f"cannot compute §5.2 partition layout: {exc}", "")
            )

    ext4_info = ext4.inspect_ext4(root_part_path, new_block_count=new_fs_blocks)
    ro_fsck = ext4.run_e2fsck(root_part_path, read_only=True, force=True)

    user_info, user_blockers = _read_passwd_and_group(root, station_user=station_user)
    blockers.extend(user_blockers)

    mem_info, mem_blockers = _read_memory_info(root, min_memory_mib=min_memory_mib)
    blockers.extend(mem_blockers)

    mbr_refs: dict[str, Any] = {"rewritable": [], "unrewritable": []}
    if table.mbr_disk_id is not None:
        mbr_refs, mbr_blockers = _scan_mbr_references(root, table.mbr_disk_id)
        blockers.extend(mbr_blockers)

    wifi_info, wifi_blockers = _inspect_wifi_interface_naming(root)
    blockers.extend(wifi_blockers)

    watchdog_cfg = _read_kernel_watchdog_config(root)
    crontabs = _read_crontabs(root)
    services = _read_service_states(root)
    nvme_awun = _read_nvme_atomic_write_unit(root, disk_path)
    changed_pkg_files = _read_changed_package_files(root)

    # LF17/LF18/LF19: Validate --keep entries (recordings + external top-level dirs) and
    # report any non-Debian top-level entries on the root filesystem on day 1.
    recorder_dir = under_root(root, f"{data_root_rel}/recorder")
    resolved_keeps = resolve_keep_paths(keep_paths, root_dir=root, recorder_dir=recorder_dir)
    state_exempt: set[str] = set()
    root_res = root.resolve()
    state_res = state_dir.resolve(strict=False)
    if state_res != root_res and state_res.is_relative_to(root_res):
        state_exempt.add(state_res.relative_to(root_res).parts[0])
    unknown_top = find_unknown_top_level_entries(
        root, exempt_names=state_exempt | set(resolved_keeps.external_dir_names)
    )
    if unknown_top:
        print(
            "Non-Debian top-level entries found on root (step 11 will refuse unless kept/removed):"
        )
        for item in unknown_top:
            print(f"  /{item['name']} ({item['file_count']} file(s), {item['total_bytes']} bytes)")
    if resolved_keeps.external_dirs:
        print("Kept external directories recorded by step 0:")
        for ext_d in resolved_keeps.external_dirs:
            print(
                f"  {ext_d['abs_path']} ({ext_d['file_count']} file(s), "
                f"{ext_d['total_bytes']} bytes)"
            )

    lbs_raw = nvme_awun.get("logical_block_size")
    if isinstance(lbs_raw, str) and lbs_raw.isdigit():
        logical_sector_bytes = int(lbs_raw)
        if logical_sector_bytes != 512:
            blockers.append(
                Blocker(
                    "unsupported_logical_sector_size",
                    f"disk logical sector size is {logical_sector_bytes} bytes; "
                    "conversion only supports 512-byte logical sectors",
                    f"logical_block_size={logical_sector_bytes}",
                )
            )

    resolved_boot_uuid = boot_fs_uuid
    if resolved_boot_uuid is None and boot_part_path is not None and boot_part_path.exists():
        try:
            resolved_boot_uuid = fat.read_fat32_volume_uuid(boot_part_path)
        except fat.FatParseError:
            resolved_boot_uuid = ext4.probe_vfat_uuid(boot_part_path)

    with disk_path.open("rb") as fh:
        sector0_bytes = fh.read(table.sector_size)
    sector0_sha256 = hashlib.sha256(sector0_bytes).hexdigest()

    disk_fp = fingerprint_from_table(
        disk_path,
        table,
        boot_fs_uuid=resolved_boot_uuid,
        root_fs_uuid=ext4_info.uuid,
        root_block_size=ext4_info.block_size,
        root_block_count=ext4_info.block_count,
    )

    status = "blocked" if blockers else "proven"
    report: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": utc_now_iso(),
        "status": status,
        "blockers": [b.to_dict() for b in blockers],
        "disk_fingerprint": disk_fp,
        "sector0_sha256": sector0_sha256,
        "target_layout": target_layout_dict,
        "ext4": {
            "uuid": ext4_info.uuid,
            "block_size": ext4_info.block_size,
            "block_count": ext4_info.block_count,
            "free_blocks": ext4_info.free_blocks,
            "features": list(ext4_info.features),
            "state": ext4_info.state,
            "used_blocks_behind_target": ext4_info.used_blocks_behind_target,
            "used_bytes_behind_target": ext4_info.used_blocks_behind_target * ext4_info.block_size,
        },
        "fsck_ro": ext4.summarize_e2fsck_result(ro_fsck),
        "fsck_ro_elapsed_s": round(ro_fsck.elapsed_s, 3),
        "station_user": user_info,
        "memory": mem_info,
        "mbr_id_files": mbr_refs,
        "wifi": wifi_info,
        "kernel_watchdog": watchdog_cfg,
        "crontabs": crontabs,
        "services": services,
        "nvme_atomic_write_unit": nvme_awun,
        "changed_package_files_count": len(changed_pkg_files),
        "changed_package_files": changed_pkg_files,
        "unknown_top_level_entries": unknown_top,
        "kept_spec": resolved_keeps.to_state_spec(),
    }

    if blockers:
        print("HARD BLOCKERS FOUND (conversion cannot proceed):")
        for blk in blockers:
            print(f"  [{blk.code}] {blk.reason} ({blk.detail})")

    if apply:
        store = StateStore(state_dir)
        existing_state: dict[str, Any] | None = None
        if store.exists():
            existing_state = store.load()
            if _has_later_conversion_progress(existing_state):
                raise PreconditionError(
                    "conversion state already exists with later progress (copies or steps > 0); "
                    "refusing to overwrite existing state — inspect it with `status`"
                )

        state_dir.mkdir(parents=True, exist_ok=True)
        report_path = state_dir / "step0_report.json"
        atomic_write_bytes(
            report_path,
            (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            mode=0o600,
            hook=hook,
            hook_prefix="step0_report",
        )

        if existing_state is not None:
            state = existing_state
            state["disk_fingerprint"] = disk_fp
            state["target_layout"] = target_layout_dict
            state["saved_sector0_sha256"] = sector0_sha256
            state["station_user"] = user_info
            state["mbr_id_files"] = list(mbr_refs["rewritable"])
        else:
            state = new_initial_state(
                disk_fingerprint=disk_fp,
                target_layout=target_layout_dict,
                saved_sector0_path=None,
                saved_sector0_sha256=sector0_sha256,
                station_user=user_info,
                mbr_id_files=mbr_refs["rewritable"],
            )
        # L2: re-running step0 --apply without --keep preserves an existing non-empty kept_spec.
        prev_spec = state.get("kept_spec")
        has_prev_keeps = isinstance(prev_spec, dict) and bool(
            prev_spec.get("recordings") or prev_spec.get("external_dirs")
        )
        if keep_paths or not has_prev_keeps:
            state["kept_spec"] = resolved_keeps.to_state_spec()
        state["steps"]["0"] = {
            "status": status,
            "completed_at": utc_now_iso(),
            "report_path": str(report_path),
            "fsck_ro_elapsed_s": round(ro_fsck.elapsed_s, 3),
            "blocker_codes": [b.code for b in blockers],
        }
        store.save(state, hook=hook)

    if blockers:
        codes = ", ".join(b.code for b in blockers)
        raise BlockedError(f"step 0 found hard blocker(s): {codes}")

    return report
