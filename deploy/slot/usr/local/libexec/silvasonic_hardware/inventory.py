"""Read-only station hardware inventory (R1, R6, D2, D6).

Never modifies hardware state, never opens a microphone, never raises on
unreadable paths (every unreadable field becomes ``null``), and never writes a
full board serial, IP address, SSID, or host name.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import stat
from pathlib import Path
from typing import Any

from .io_utils import (
    DEFAULT_INVENTORY_OUTPUT_PATH,
    HARDWARE_SCHEMA_VERSION,
    SILVASONIC_PARTITION_LABELS,
    HardwareEnvironment,
    asound_absent_with_no_sound_cards,
    probe_usb_audio,
    read_be_u32_opt,
    read_be_uint_opt,
    read_int_opt,
    read_text_opt,
    sanitize_interface_name,
    utc_now_iso,
    write_json_atomic_0644,
)

_MEM_TOTAL_RE = re.compile(r"^MemTotal:\s+(\d+)\s+kB", re.MULTILINE)
_MEM_AVAIL_RE = re.compile(r"^MemAvailable:\s+(\d+)\s+kB", re.MULTILINE)
_CARD_NUM_RE = re.compile(r"^card(\d+)$")
_PART_SUFFIX_RE = re.compile(r"^(mmcblk\d+|nvme\d+n\d+)p\d+$")
_SIMPLE_PART_RE = re.compile(r"^([a-z]+)\d+$")
_RATES_NUM_RE = re.compile(r"\d+")
_VCGENCMD_THROTTLED_RE = re.compile(r"^throttled=0x([0-9a-fA-F]{1,8})$")


def _read_board(env: HardwareEnvironment) -> dict[str, Any]:
    model = read_text_opt(env.dt_root / "model")
    raw_serial = read_text_opt(env.dt_root / "serial-number")
    serial_last4 = raw_serial[-4:] if raw_serial else None
    return {
        "model": model,
        "serial_last4": serial_last4,
    }


def read_meminfo_mib(env: HardwareEnvironment) -> tuple[int | None, int | None]:
    """Return ``(total_mib, available_mib)`` from ``/proc/meminfo``, or ``None`` if unreadable."""
    text = read_text_opt(env.proc_root / "meminfo")
    if text is None:
        return None, None
    m_tot = _MEM_TOTAL_RE.search(text)
    m_avail = _MEM_AVAIL_RE.search(text)
    total_mib = int(m_tot.group(1)) // 1024 if m_tot else None
    avail_mib = int(m_avail.group(1)) // 1024 if m_avail else None
    return total_mib, avail_mib


def _read_bootloader(env: HardwareEnvironment) -> dict[str, Any]:
    ts = read_be_uint_opt(env.dt_root / "chosen" / "bootloader" / "build-timestamp")
    if ts is None or ts <= 0:
        return {"build_date": None}
    try:
        build_date = dt.datetime.fromtimestamp(ts, tz=dt.UTC).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        build_date = None
    return {"build_date": build_date}


def _read_power(env: HardwareEnvironment) -> dict[str, Any]:
    power_dir = env.dt_root / "chosen" / "power"
    max_cur = read_be_u32_opt(power_dir / "max_current")
    usb_flag = read_be_u32_opt(power_dir / "usb_max_current_enable")
    return {
        "max_current_ma": max_cur,
        "usb_max_current_enable": (bool(usb_flag) if usb_flag is not None else None),
    }


def _read_hat(env: HardwareEnvironment) -> dict[str, Any]:
    hat_dir = env.dt_root / "hat"
    if hat_dir.is_dir():
        vendor = read_text_opt(hat_dir / "vendor")
        product = read_text_opt(hat_dir / "product")
        if vendor or product:
            return {
                "identifiable": True,
                "vendor": vendor,
                "product": product,
                "status": "identified",
            }
    return {
        "identifiable": False,
        "vendor": None,
        "product": None,
        "status": "not identifiable",
    }


def _whole_disk_from_dev_name(dev_name: str, sys_block: Path) -> str | None:
    base = dev_name.removeprefix("/dev/")
    if not base:
        return None
    if (sys_block / base).is_dir():
        return base
    # Check direct child partition directory under /sys/block/<disk>/<part>
    with contextlib.suppress(OSError):
        for disk_dir in sorted(sys_block.iterdir()):
            if (disk_dir / base).exists():
                return disk_dir.name
    m_p = _PART_SUFFIX_RE.match(base)
    if m_p:
        return m_p.group(1)
    m_s = _SIMPLE_PART_RE.match(base)
    if m_s:
        return m_s.group(1)
    return None


def _find_root_source_device(env: HardwareEnvironment) -> str | None:
    mountinfo = read_text_opt(env.proc_root / "self" / "mountinfo")
    root_source: str | None = None
    if mountinfo is not None:
        for line in mountinfo.splitlines():
            if " - " not in line:
                continue
            left, right = line.split(" - ", 1)
            lparts = left.split()
            rparts = right.split()
            if len(lparts) >= 5 and len(rparts) >= 2 and lparts[4] == "/":
                src = rparts[1]
                if src.startswith("/dev/"):
                    root_source = src
    if root_source and root_source != "/dev/root":
        return root_source
    # Fallback via findmnt when /proc/self/mountinfo is absent or shows /dev/root.
    proc = env.cmd_runner(["findmnt", "-no", "SOURCE", "/"])
    if proc.returncode == 0:
        cand = proc.stdout.strip()
        if cand.startswith("/dev/"):
            return cand
    return None


def _classify_medium_kind(disk_name: str, disk_dir: Path) -> str | None:
    if disk_name.startswith("nvme"):
        return "nvme"
    if disk_name.startswith("mmcblk"):
        return "sd"
    if disk_name.startswith("sd"):
        with contextlib.suppress(OSError):
            dev_link = disk_dir / "device"
            if dev_link.is_symlink():
                resolved = str(os.path.realpath(dev_link))
                if "/usb" in resolved.lower():
                    return "usb"
            resolved_dir = str(os.path.realpath(disk_dir))
            if "/usb" in resolved_dir.lower():
                return "usb"
        if read_text_opt(disk_dir / "removable") == "1":
            return "usb"
    return None


def _read_disk_size_bytes(disk_dir: Path) -> int | None:
    sectors = read_int_opt(disk_dir / "size")
    return sectors * 512 if sectors is not None and sectors >= 0 else None


def _read_disk_model(disk_dir: Path) -> str | None:
    return read_text_opt(disk_dir / "device" / "model") or read_text_opt(
        disk_dir / "device" / "name"
    )


def _read_boot_medium(env: HardwareEnvironment) -> dict[str, Any]:
    sys_block = env.sys_root / "block"
    root_src = _find_root_source_device(env)
    if root_src is None or not sys_block.is_dir():
        return {"kind": None, "device": None, "model": None, "size_bytes": None}
    disk = _whole_disk_from_dev_name(root_src, sys_block)
    if disk is None or not (sys_block / disk).is_dir():
        return {"kind": None, "device": None, "model": None, "size_bytes": None}
    disk_dir = sys_block / disk
    return {
        "kind": _classify_medium_kind(disk, disk_dir),
        "device": disk,
        "model": _read_disk_model(disk_dir),
        "size_bytes": _read_disk_size_bytes(disk_dir),
    }


def _read_nvme_devices(env: HardwareEnvironment) -> list[dict[str, Any]] | None:
    sys_block = env.sys_root / "block"
    if not sys_block.is_dir():
        return None
    devices: list[dict[str, Any]] = []
    try:
        entries = sorted(sys_block.glob("nvme*n*"))
    except OSError:
        return None
    for entry in entries:
        if not entry.is_dir():
            continue
        link_speed = read_text_opt(
            entry / "device" / "device" / "current_link_speed"
        ) or read_text_opt(entry / "device" / "current_link_speed")
        devices.append(
            {
                "device": entry.name,
                "model": _read_disk_model(entry),
                "size_bytes": _read_disk_size_bytes(entry),
                "link_speed": link_speed,
            }
        )
    return devices


def _collect_silvasonic_media_labels_opt(
    env: HardwareEnvironment,
) -> dict[str, list[str]] | None:
    """Map whole disks to Silvasonic GPT labels, or ``None`` if neither sysfs nor blkid worked."""
    sys_block = env.sys_root / "block"
    by_disk: dict[str, set[str]] = {}
    readable = False
    if sys_block.is_dir():
        try:
            disk_dirs = sorted(sys_block.iterdir())
        except OSError:
            disk_dirs = []
        else:
            readable = True
        for disk_dir in disk_dirs:
            if not disk_dir.is_dir():
                continue
            disk_name = disk_dir.name
            with contextlib.suppress(OSError):
                for child in sorted(disk_dir.iterdir()):
                    uevent = read_text_opt(child / "uevent")
                    if uevent is None:
                        continue
                    for line in uevent.splitlines():
                        if line.startswith("PARTNAME="):
                            lbl = line.split("=", 1)[1].strip()
                            if lbl in SILVASONIC_PARTITION_LABELS:
                                by_disk.setdefault(disk_name, set()).add(lbl)
    if not by_disk:
        # Fallback to blkid -o export (util-linux) when sysfs PARTNAME is unavailable.
        proc = env.cmd_runner(["blkid", "-o", "export"])
        if proc.returncode == 0:
            readable = True
        if proc.returncode == 0 and proc.stdout:
            cur_dev: str | None = None
            cur_label: str | None = None
            for raw_line in [*proc.stdout.splitlines(), ""]:
                line = raw_line.strip()
                if not line:
                    if cur_dev and cur_label in SILVASONIC_PARTITION_LABELS:
                        disk = _whole_disk_from_dev_name(cur_dev, sys_block)
                        if disk:
                            by_disk.setdefault(disk, set()).add(cur_label)
                    cur_dev = None
                    cur_label = None
                elif line.startswith("DEVNAME="):
                    cur_dev = line.split("=", 1)[1].strip()
                elif line.startswith("PARTLABEL="):
                    cur_label = line.split("=", 1)[1].strip()
    if not readable:
        return None
    return {disk: sorted(labels) for disk, labels in sorted(by_disk.items())}


def collect_silvasonic_media_labels(env: HardwareEnvironment) -> dict[str, list[str]]:
    """Map every whole disk carrying Silvasonic GPT partition labels to its sorted labels."""
    return _collect_silvasonic_media_labels_opt(env) or {}


def has_global_ip_address(env: HardwareEnvironment, iface: str) -> bool | None:
    """Return True iff ``iface`` carries a non-link-local IP address (never returns the IP)."""
    proc = env.cmd_runner(["ip", "-j", "addr", "show", "dev", iface])
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, list):
        return None
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        addr_info = entry.get("addr_info")
        if not isinstance(addr_info, list):
            continue
        for addr in addr_info:
            if not isinstance(addr, dict):
                continue
            scope = addr.get("scope")
            family = addr.get("family")
            local = str(addr.get("local") or "")
            if scope in ("host", "link"):
                continue
            if family == "inet" and local.startswith("169.254."):
                continue
            if family in ("inet", "inet6") and local:
                return True
    return False


def _read_network_interfaces(env: HardwareEnvironment) -> list[dict[str, Any]] | None:
    net_dir = env.sys_root / "class" / "net"
    if not net_dir.is_dir():
        return None
    try:
        entries = sorted(net_dir.iterdir())
    except OSError:
        return None
    out: list[dict[str, Any]] = []
    for entry in entries:
        if not (entry / "device").exists():
            continue
        kind = (
            "wifi"
            if ((entry / "wireless").exists() or (entry / "phy80211").exists())
            else "ethernet"
        )
        carrier = read_text_opt(entry / "carrier")
        operstate = read_text_opt(entry / "operstate")
        link: bool | None
        if carrier == "1":
            link = True
        elif carrier == "0":
            link = False
        elif operstate == "up":
            link = True
        elif operstate == "down":
            link = False
        else:
            link = None
        raw_speed = read_int_opt(entry / "speed")
        speed_mbps = raw_speed if raw_speed is not None and raw_speed > 0 else None
        has_addr = has_global_ip_address(env, entry.name)
        out.append(
            {
                "name": sanitize_interface_name(entry.name),
                "kind": kind,
                "link": link,
                "speed_mbps": speed_mbps,
                "has_address": has_addr,
            }
        )
    return out


def find_fan_hwmon_rpm_path(env: HardwareEnvironment) -> Path | None:
    """Locate ``fan1_input`` for ``pwmfan`` under ``/sys/class/hwmon``."""
    hwmon_root = env.sys_root / "class" / "hwmon"
    if not hwmon_root.is_dir():
        return None
    with contextlib.suppress(OSError):
        for entry in sorted(hwmon_root.glob("hwmon*")):
            name = read_text_opt(entry / "name")
            if name in ("pwmfan", "pwm-fan"):
                cand = entry / "fan1_input"
                if cand.exists():
                    return cand
    return None


def find_fan_cooling_device(env: HardwareEnvironment) -> Path | None:
    """Locate the ``pwm-fan`` cooling device under ``/sys/class/thermal``."""
    thermal_root = env.sys_root / "class" / "thermal"
    if not thermal_root.is_dir():
        return None
    with contextlib.suppress(OSError):
        for entry in sorted(thermal_root.glob("cooling_device*")):
            if read_text_opt(entry / "type") == "pwm-fan":
                return entry
    return None


def read_fan_rpm(env: HardwareEnvironment) -> int | None:
    """Read current fan RPM from ``pwmfan`` hwmon, or ``None`` if unreadable."""
    rpm_path = find_fan_hwmon_rpm_path(env)
    return read_int_opt(rpm_path) if rpm_path is not None else None


def _read_fan(env: HardwareEnvironment) -> dict[str, Any]:
    hwmon_root = env.sys_root / "class" / "hwmon"
    thermal_root = env.sys_root / "class" / "thermal"
    if not hwmon_root.is_dir() and not thermal_root.is_dir():
        return {"present": None, "rpm": None}
    rpm_path = find_fan_hwmon_rpm_path(env)
    cdev = find_fan_cooling_device(env)
    present = rpm_path is not None or cdev is not None
    rpm = read_int_opt(rpm_path) if rpm_path is not None else None
    return {"present": present, "rpm": rpm}


def find_cpu_thermal_zone(env: HardwareEnvironment) -> Path | None:
    """Locate ``cpu-thermal`` thermal zone, falling back to ``thermal_zone0``."""
    thermal_root = env.sys_root / "class" / "thermal"
    if not thermal_root.is_dir():
        return None
    with contextlib.suppress(OSError):
        for entry in sorted(thermal_root.glob("thermal_zone*")):
            if read_text_opt(entry / "type") == "cpu-thermal":
                return entry
    tz0 = thermal_root / "thermal_zone0"
    return tz0 if tz0.is_dir() else None


def read_temperature_c(env: HardwareEnvironment) -> float | None:
    """Read SoC temperature in degrees Celsius, or ``None`` if unreadable."""
    zone = find_cpu_thermal_zone(env)
    if zone is None:
        return None
    raw = read_int_opt(zone / "temp")
    return round(raw / 1000.0, 2) if raw is not None else None


def _read_throttled_sysfs(env: HardwareEnvironment) -> int | None:
    """Read Pi firmware ``get_throttled`` hex bitmask from sysfs if present."""
    candidates: list[Path] = []
    fw_drv = env.sys_root / "bus" / "platform" / "drivers" / "raspberrypi-firmware"
    if fw_drv.is_dir():
        with contextlib.suppress(OSError):
            candidates.extend(sorted(fw_drv.glob("*/get_throttled")))
    plat = env.sys_root / "devices" / "platform"
    if plat.is_dir():
        with contextlib.suppress(OSError):
            candidates.extend(sorted(plat.glob("soc*/*:firmware/get_throttled")))
    for path in candidates:
        raw = read_text_opt(path)
        if raw is None:
            continue
        try:
            return int(raw, 16)
        except ValueError:
            continue
    return None


def read_throttled_raw(env: HardwareEnvironment) -> int | None:
    """Read Pi firmware throttling/undervoltage bitmask: sysfs first, else ``vcgencmd`` (M1).

    When falling back to ``vcgencmd get_throttled``, enforces at most one subprocess
    per second (using ``env.monotonic()``) and parses ``throttled=0x<hex>`` strictly.
    """
    sysfs_val = _read_throttled_sysfs(env)
    if sysfs_val is not None:
        return sysfs_val

    now_m = env.monotonic()
    if env._vcgencmd_last_m is not None and (now_m - env._vcgencmd_last_m) < 1.0:
        return env._vcgencmd_last_val

    proc = env.cmd_runner(["vcgencmd", "get_throttled"])
    parsed: int | None = None
    if proc.returncode == 0 and proc.stdout:
        match = _VCGENCMD_THROTTLED_RE.match(proc.stdout.strip())
        if match is not None:
            parsed = int(match.group(1), 16)
    env._vcgencmd_last_m = now_m
    env._vcgencmd_last_val = parsed
    return parsed


def read_throttled_raw_fresh(env: HardwareEnvironment) -> int | None:
    """Read a fresh throttling/undervoltage bitmask without exceeding 1 ``vcgencmd``/s (L2).

    If sysfs is absent and a ``vcgencmd`` call happened less than 1 s ago, waits out
    the remainder of that second so flags raised right before load end are never missed.
    """
    sysfs_val = _read_throttled_sysfs(env)
    if sysfs_val is not None:
        return sysfs_val

    if env._vcgencmd_last_m is not None:
        remaining = 1.0 - (env.monotonic() - env._vcgencmd_last_m)
        if remaining > 0.0:
            env.sleep(remaining + 0.001)
    return read_throttled_raw(env)


def _read_rpi_volt_alarm(env: HardwareEnvironment) -> bool | None:
    hwmon_root = env.sys_root / "class" / "hwmon"
    if not hwmon_root.is_dir():
        return None
    with contextlib.suppress(OSError):
        for entry in sorted(hwmon_root.glob("hwmon*")):
            if read_text_opt(entry / "name") == "rpi_volt":
                val = read_int_opt(entry / "in0_lcrit_alarm")
                if val is not None:
                    return val != 0
    return None


def _read_throttling(env: HardwareEnvironment) -> dict[str, Any]:
    raw = read_throttled_raw(env)
    if raw is not None:
        return {
            "raw_hex": f"0x{raw:x}",
            "undervoltage_now": bool(raw & 0x1),
            "undervoltage_occurred": bool(raw & 0x10000),
            "throttled_now": bool(raw & 0x4),
            "throttled_occurred": bool(raw & 0x40000),
            "arm_freq_capped_now": bool(raw & 0x2),
            "arm_freq_capped_occurred": bool(raw & 0x20000),
            "soft_temp_limit_now": bool(raw & 0x8),
            "soft_temp_limit_occurred": bool(raw & 0x80000),
        }
    uv_alarm = _read_rpi_volt_alarm(env)
    return {
        "raw_hex": None,
        "undervoltage_now": uv_alarm,
        "undervoltage_occurred": None,
        "throttled_now": None,
        "throttled_occurred": None,
        "arm_freq_capped_now": None,
        "arm_freq_capped_occurred": None,
        "soft_temp_limit_now": None,
        "soft_temp_limit_occurred": None,
    }


def read_audio_devices(env: HardwareEnvironment) -> list[dict[str, Any]] | None:
    """Read capture-capable ALSA USB audio devices (``[]`` when none exist, ``None`` unreadable)."""
    return _read_audio_devices(env)


def _read_audio_devices(env: HardwareEnvironment) -> list[dict[str, Any]] | None:
    asound_root = env.proc_root / "asound"
    try:
        os.lstat(asound_root)
    except FileNotFoundError:
        ok_empty = asound_absent_with_no_sound_cards(proc_root=env.proc_root, sys_root=env.sys_root)
        return [] if ok_empty else None
    except OSError:
        return None
    if not asound_root.is_dir():
        return None
    try:
        card_dirs = sorted(asound_root.glob("card*"))
    except OSError:
        return None
    devices: list[dict[str, Any]] = []
    for card_dir in card_dirs:
        m = _CARD_NUM_RE.match(card_dir.name)
        if m is None or not card_dir.is_dir():
            continue
        stream_text = read_text_opt(card_dir / "stream0")
        if stream_text is None:
            continue
        _, sep, capture_section = stream_text.partition("Capture:")
        if not sep or not capture_section.strip():
            continue
        # Stop capture section at Playback: if Playback appears after Capture.
        capture_only = capture_section.partition("Playback:")[0]
        first_line = stream_text.splitlines()[0].strip()
        clean_name = first_line.split(" at usb-", 1)[0].strip() or first_line
        alsa_id = read_text_opt(card_dir / "id")
        usb_id_raw = read_text_opt(card_dir / "usbid")
        usb_id = usb_id_raw.lower() if usb_id_raw else None

        rates: set[int] = set()
        channels: set[int] = set()
        for line in capture_only.splitlines():
            stripped = line.strip()
            if stripped.startswith("Rates:"):
                for num in _RATES_NUM_RE.findall(stripped.removeprefix("Rates:")):
                    val = int(num)
                    if val > 0:
                        rates.add(val)
            elif stripped.startswith("Channels:"):
                m_ch = _RATES_NUM_RE.search(stripped.removeprefix("Channels:"))
                if m_ch:
                    ch_val = int(m_ch.group(0))
                    if ch_val > 0:
                        channels.add(ch_val)

        dev: dict[str, Any] = {
            "card": int(m.group(1)),
            "name": clean_name,
            "usb_id": usb_id,
            "rates": sorted(rates),
            "channels": sorted(channels),
        }
        if alsa_id is not None:
            dev["alsa_id"] = alsa_id
        devices.append(dev)
    devices.sort(key=lambda d: int(d["card"]))
    return devices


def _read_clock(env: HardwareEnvironment) -> dict[str, Any]:
    proc = env.cmd_runner(["timedatectl", "show", "-p", "NTPSynchronized", "--value"])
    if proc.returncode != 0:
        return {"synchronized": None}
    val = proc.stdout.strip().lower()
    if val == "yes":
        return {"synchronized": True}
    if val == "no":
        return {"synchronized": False}
    return {"synchronized": None}


def _read_regular_json_dict_opt(path: Path) -> dict[str, Any] | None:
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _read_microphones_status(env: HardwareEnvironment) -> dict[str, Any]:
    """Build the R8 ``microphones`` object (expected, present, missing, verified)."""
    mark_doc = _read_regular_json_dict_opt(env.data_dir / "update" / "provisioned.json")
    hw_doc = _read_regular_json_dict_opt(env.data_dir / "update" / "hardware-check.json")

    expected: int | None = None
    if mark_doc is not None:
        raw_exp = mark_doc.get("microphones_expected")
        if isinstance(raw_exp, int) and not isinstance(raw_exp, bool) and raw_exp >= 0:
            expected = raw_exp
    if expected is None and hw_doc is not None:
        exp_sec = hw_doc.get("expected")
        if isinstance(exp_sec, dict):
            raw_exp = exp_sec.get("microphones_expected")
            if isinstance(raw_exp, int) and not isinstance(raw_exp, bool) and raw_exp >= 0:
                expected = raw_exp

    usb = probe_usb_audio(env.sys_root)
    present: int | None = usb.audio_device_count if usb.readable else None
    missing: int | None = (
        max(0, expected - present) if (expected is not None and present is not None) else None
    )

    verified = False
    if hw_doc is not None and isinstance(hw_doc.get("checks"), list):
        mic_check: dict[str, Any] | None = None
        for item in hw_doc["checks"]:
            if isinstance(item, dict) and item.get("name") == "microphone":
                mic_check = item
        if mic_check is not None:
            st = mic_check.get("status")
            details = mic_check.get("details") if isinstance(mic_check.get("details"), dict) else {}
            if st == "ok" or (st == "warn" and details.get("code") != "microphone_missing"):
                verified = True

    return {
        "expected": expected,
        "present": present,
        "missing": missing,
        "verified": verified,
    }


def collect_inventory(env: HardwareEnvironment) -> dict[str, Any]:
    """Collect the complete read-only R1 hardware inventory without ever raising."""
    total_mib, _avail_mib = read_meminfo_mib(env)
    boot_medium = _read_boot_medium(env)
    all_media = _collect_silvasonic_media_labels_opt(env)
    boot_dev = boot_medium.get("device")
    other_media: list[dict[str, Any]] | None = (
        None
        if all_media is None
        else [
            {"device": disk, "labels": labels}
            for disk, labels in all_media.items()
            if disk != boot_dev
        ]
    )
    return {
        "schema_version": HARDWARE_SCHEMA_VERSION,
        "collected_at": utc_now_iso(env.now_utc()),
        "board": _read_board(env),
        "memory": {"total_mib": total_mib},
        "bootloader": _read_bootloader(env),
        "power": _read_power(env),
        "hat": _read_hat(env),
        "boot_medium": boot_medium,
        "nvme_devices": _read_nvme_devices(env),
        "other_silvasonic_media": other_media,
        "network_interfaces": _read_network_interfaces(env),
        "fan": _read_fan(env),
        "thermal": {"temperature_c": read_temperature_c(env)},
        "throttling": _read_throttling(env),
        "audio_devices": _read_audio_devices(env),
        "microphones": _read_microphones_status(env),
        "clock": _read_clock(env),
    }


def run_inventory(
    env: HardwareEnvironment,
    *,
    output_path: Path | None = DEFAULT_INVENTORY_OUTPUT_PATH,
) -> dict[str, Any]:
    """Collect inventory and atomically write ``status.json`` (mode ``0644``)."""
    doc = collect_inventory(env)
    if output_path is not None:
        write_json_atomic_0644(output_path, doc)
    return doc
