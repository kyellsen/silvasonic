"""Active first-boot hardware bench checks and status formatting (R2, R5, R6, D3, D5).

Never opens a microphone device (judges audio on Recorder-promoted segments
instead), runs CPU/I/O tests at the lowest priority, restores the fan cooling
state on every exit path including SIGTERM/SIGINT/SIGHUP without switching the
thermal zone policy, unlinks temporary storage test files immediately, and
never modifies ``provisioned.json`` or any A/B slot state.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import errno
import fcntl
import hashlib
import json
import math
import mmap
import multiprocessing
import os
import re
import signal
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Any, Literal

from .inventory import (
    collect_inventory,
    collect_silvasonic_media_labels,
    find_fan_cooling_device,
    has_global_ip_address,
    read_audio_devices,
    read_fan_rpm,
    read_meminfo_mib,
    read_temperature_c,
    read_throttled_raw,
    read_throttled_raw_fresh,
    run_inventory,
)
from .io_utils import (
    DEFAULT_BENCH_OUTPUT_PATH,
    HARDWARE_SCHEMA_VERSION,
    HardwareEnvironment,
    probe_usb_audio,
    read_int_opt,
    read_text_opt,
    sanitize_interface_name,
    sanitize_recorder_instance_id,
    set_idle_io_priority,
    set_lowest_cpu_priority,
    utc_now_iso,
    write_json_atomic_0644,
)
from .profiles import (
    load_all_profile_match_rules,
    load_profile_match_rules,
    score_device_against_expected_profile,
)

#: Shared hard budget for all non-network active checks combined (seconds, R2, L4).
ACTIVE_CHECKS_BUDGET_SECONDS = 150.0

#: Minimum Pi 5 bootloader date supporting partition-filtered config.txt (ADR-0044 §5.2).
MIN_BOOTLOADER_DATE = "2025-03-10"

#: Minimum free space on ``/data`` required to run the 256 MiB medium test (R2).
MIN_MEDIUM_FREE_BYTES = 2 * 1024**3

#: Minimum sequential write speed on ``/data`` (MiB/s, R2).
MIN_MEDIUM_WRITE_MIB_S = 10.0

#: Hard cap on write phase duration so a broken card cannot exceed the 150 s budget (R2).
MEDIUM_WRITE_MAX_SECONDS = 45.0

#: Hard cap on read-back phase duration to guard against a hung device (not corruption, L2).
MEDIUM_READ_MAX_SECONDS = 75.0

#: Fan speed threshold at max cooling state (rpm, R2).
MIN_FAN_PEAK_RPM = 2000

#: Thermal failure threshold under 30 s full load (°C, R2).
MAX_THERMAL_TEMP_C = 80.0

#: Minimum acceptable negotiated supply current when ``power = "supply"`` (mA, R2).
MIN_SUPPLY_CURRENT_MA = 5000

#: Audio sample peak amplitude threshold counted as clipped (full scale = 1.0, L9).
CLIP_PEAK_THRESHOLD = 0.999

#: Delayed microphone verification timer unit (ADR-0057 §2.6, mic1 R5).
MIC_VERIFY_TIMER_UNIT = "silvasonic-hardware-mic-verify.timer"

#: Internal budget for delayed microphone verification (< TimeoutStartSec=120s).
MIC_VERIFY_BUDGET_SECONDS = 90.0

#: Bounded wait for ALSA capture card registration after a USB audio device appears.
MIC_ALSA_SETTLE_MAX_SECONDS = 15.0

#: Max consecutive verify-microphone ticks to defer an unready newly arrived microphone.
MIC_VERIFY_MAX_DEFER_ATTEMPTS = 2

#: Bounded wait for run_bench to acquire hardware-check.json lock (25 + 150 + 90 < 270 s).
BENCH_LOCK_WAIT_MAX_SECONDS = 25.0

#: Grace window after a runtime baseline write during which manual bench defers an unready mic.
BENCH_BASELINE_REPLUG_GRACE_SECONDS = 60.0

#: Runtime baseline file tracking newest promoted segment per workspace on unplug/arrival (R5).
MIC_VERIFY_BASELINE_FILENAME = "mic-verify.json"


@dataclass(frozen=True)
class _MicVerifyBaseline:
    """Runtime segment baseline stored in ``/run/silvasonic-hardware/mic-verify.json``."""

    usb_audio_count: int
    workspaces: dict[str, tuple[str, int] | None]
    written_at: dt.datetime | None = None


class _HardwareCheckLockBusyError(RuntimeError):
    """Raised when the hardware-check writer lock cannot be acquired within its wait bound."""


def hardware_check_lock_path(output_path: Path) -> Path:
    """Return the advisory flock sidecar path serializing writers to ``output_path`` (R5)."""
    return output_path.with_name(f".{output_path.name}.lock")


@contextlib.contextmanager
def _acquire_hardware_check_lock(
    output_path: Path,
    *,
    blocking: bool,
    timeout_s: float | None = None,
    monotonic: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> Generator[None]:
    """Acquire an advisory ``flock`` serializing ``bench`` and ``verify-microphone`` (R5)."""
    parent = output_path.parent
    try:
        st_parent = os.lstat(parent)
    except FileNotFoundError:
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, 0o755)
        st_parent = os.lstat(parent)
    if stat.S_ISLNK(st_parent.st_mode) or not stat.S_ISDIR(st_parent.st_mode):
        raise OSError(errno.ELOOP, f"refusing symlink or non-directory parent: {parent}")

    lock_path = hardware_check_lock_path(output_path)
    fd = os.open(
        lock_path,
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o644,
    )
    locked = False
    try:
        if blocking and timeout_s is not None:
            mono_fn = monotonic if monotonic is not None else time.monotonic
            sleep_fn = sleep if sleep is not None else time.sleep
            deadline = mono_fn() + max(0.0, timeout_s)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                        raise
                    remaining = deadline - mono_fn()
                    if remaining <= 0.0:
                        raise _HardwareCheckLockBusyError(
                            f"hardware-check lock busy at {lock_path} after {timeout_s:.0f} s"
                        ) from exc
                    sleep_fn(min(0.25, remaining))
        else:
            flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                fcntl.flock(fd, flags)
                locked = True
            except OSError as exc:
                if not blocking and exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise _HardwareCheckLockBusyError(
                        f"hardware-check lock busy at {lock_path}"
                    ) from exc
                raise
        yield
    finally:
        if locked:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def _overall_from_checks(checks: list[dict[str, Any]]) -> Literal["ok", "warn", "fail"]:
    statuses = {str(c.get("status")) for c in checks if isinstance(c, dict)}
    if "fail" in statuses:
        return "fail"
    if "warn" in statuses:
        return "warn"
    return "ok"


def _is_microphone_missing_check(check: dict[str, Any] | None) -> bool:
    if not isinstance(check, dict):
        return False
    if check.get("status") != "warn":
        return False
    details = check.get("details")
    return isinstance(details, dict) and details.get("code") == "microphone_missing"


def _find_microphone_check(doc: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
    checks = doc.get("checks")
    if not isinstance(checks, list):
        return None
    for idx, item in enumerate(checks):
        if isinstance(item, dict) and item.get("name") == "microphone":
            return idx, item
    return None


def _recorded_usb_audio_count(mic_check: dict[str, Any], *, expected_count: int) -> int | None:
    """Return the recorded audio-class USB device count for a non-missing mic check.

    Reads ``details.usb_audio_count`` when present. For legacy files written before
    this field existed, ``expected_count`` stands in for ``ok`` and non-missing
    ``warn``; a legacy ``fail`` without the field returns ``None`` and stays ``fail``.
    """
    status = mic_check.get("status")
    if status not in ("ok", "warn", "fail"):
        return None
    details = mic_check.get("details")
    if isinstance(details, dict):
        raw_cnt = details.get("usb_audio_count")
        if isinstance(raw_cnt, int) and not isinstance(raw_cnt, bool) and raw_cnt >= 0:
            return raw_cnt
    if status in ("ok", "warn"):
        return expected_count
    return None


def _recorded_missing_found_count(mic_check: dict[str, Any]) -> int:
    """Return the recorded count of already-verified present mics in a missing check."""
    details = mic_check.get("details")
    if isinstance(details, dict):
        raw = details.get("found_count")
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
            return raw
    return 0


def _pending_arrival_attempts(mic_check: dict[str, Any]) -> int:
    """Return how many consecutive verify ticks already deferred a newly arrived mic."""
    details = mic_check.get("details")
    if isinstance(details, dict):
        raw = details.get("pending_arrival_attempts")
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
            return raw
    return 0


def _is_deferred_late_arrival(mic_check: dict[str, Any]) -> bool:
    """Return True if ``mic_check`` recorded a deferred late-arriving microphone."""
    details = mic_check.get("details")
    return isinstance(details, dict) and bool(details.get("deferred_late_arrival"))


def _provisioned_mark_exists(env: HardwareEnvironment) -> bool:
    """Return True if ``/data/update/provisioned.json`` exists (including unreadable/symlink)."""
    mark_path = env.data_dir / "update" / "provisioned.json"
    try:
        os.lstat(mark_path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _refresh_runtime_inventory_if_mic_changed(env: HardwareEnvironment) -> None:
    """Refresh ``status.json`` best-effort when live ``microphones`` differs from cached (R8)."""
    from .inventory import _read_microphones_status, _read_regular_json_dict_opt

    status_path = env.run_dir / "status.json"
    live_mics = _read_microphones_status(env)
    cached = _read_regular_json_dict_opt(status_path)
    if cached is not None and cached.get("microphones") == live_mics:
        return
    with contextlib.suppress(OSError):
        run_inventory(env, output_path=status_path)


#: Minimum fraction of clipped samples (>= 0.1 %) required to trigger a clip warning (L9).
CLIP_RATIO_THRESHOLD = 0.001

#: Tolerance for comparing Linux MemTotal against nominal board RAM GiB (R4).
RAM_USABLE_RATIO = 0.85

#: Headroom reserved inside a cgroup memory limit for Python parent + child + kernel overhead.
CGROUP_MEMORY_HEADROOM_MIB = 128

#: Valid bench check result states (D3).
CheckStatus = Literal["ok", "warn", "fail", "skipped"]
MediumKindExpected = Literal["sd", "nvme", "any"]
PowerKindExpected = Literal["supply", "poe"]

_BTIME_RE = re.compile(r"^btime\s+(\d+)\s*$", re.MULTILINE)
_VALID_NETWORK_KINDS = frozenset({"ethernet", "wifi"})
_VALID_MEDIUM_KINDS = frozenset({"sd", "nvme", "any"})
_VALID_POWER_KINDS = frozenset({"supply", "poe"})

_SIGNAL_ANALYZE_SCRIPT = (
    "import json, sys, numpy as np, soundfile as sf\n"
    "path = sys.argv[1]\n"
    "total = 0\n"
    "first_vals = None\n"
    "ch_identical = None\n"
    "clipped = 0\n"
    "peak = 0.0\n"
    "sum_sq = 0.0\n"
    "with sf.SoundFile(path, 'r') as f:\n"
    "    sr = int(f.samplerate)\n"
    "    ch = int(f.channels)\n"
    "    ch_identical = np.ones(ch, dtype=bool)\n"
    "    for block in f.blocks(blocksize=65536, dtype='float32', always_2d=True):\n"
    "        if block.size == 0:\n"
    "            continue\n"
    "        if first_vals is None:\n"
    "            first_vals = block[0].copy()\n"
    "        for c in range(ch):\n"
    "            if ch_identical[c] and not bool(np.all(block[:, c] == first_vals[c])):\n"
    "                ch_identical[c] = False\n"
    "        abs_b = np.abs(block)\n"
    "        b_peak = float(abs_b.max())\n"
    "        if b_peak > peak:\n"
    "            peak = b_peak\n"
    "        clipped += int(np.count_nonzero(abs_b >= 0.999))\n"
    "        sum_sq += float(np.sum(block.astype(np.float64) ** 2))\n"
    "        total += int(block.size)\n"
    "rms = (sum_sq / total) ** 0.5 if total > 0 else 0.0\n"
    "clip_ratio = (clipped / total) if total > 0 else 0.0\n"
    "stuck = [int(i) for i in range(len(ch_identical)) if bool(ch_identical[i])] "
    "if ch_identical is not None else []\n"
    "all_identical = bool(\n"
    "    total == 0 or (ch_identical is not None and bool(np.all(ch_identical)))\n"
    ")\n"
    "any_channel_identical = bool(total == 0 or len(stuck) > 0)\n"
    "print(json.dumps({\n"
    "    'sample_rate': sr,\n"
    "    'channels': ch,\n"
    "    'samples': total,\n"
    "    'all_identical': all_identical,\n"
    "    'any_channel_identical': any_channel_identical,\n"
    "    'stuck_channels': stuck,\n"
    "    'peak': peak,\n"
    "    'rms': rms,\n"
    "    'clipped_samples': clipped,\n"
    "    'clip_ratio': clip_ratio,\n"
    "}))\n"
)


class StopFlag:
    """Signal-safe stop flag: signal handlers only flip a boolean and never raise (Rule 4)."""

    def __init__(self) -> None:
        """Initialize stop flag unset."""
        self.requested: bool = False
        self.signum: int | None = None

    def handle_signal(self, signum: int, _frame: FrameType | None) -> None:
        """Record termination signal without raising."""
        self.requested = True
        self.signum = signum


class HardwareCheckReadError(RuntimeError):
    """Raised when ``hardware-check.json`` exists but cannot be parsed or validated."""


@dataclass(frozen=True)
class HardwareExpected:
    """Hardware expectations resolved from ``provisioned.json`` or R4 defaults."""

    ram_gib_min: int = 4
    fan: bool = True
    medium: MediumKindExpected = "any"
    network: tuple[str, ...] = ("ethernet",)
    power: PowerKindExpected = "supply"
    microphone_profile: str | None = None
    microphones_expected: int = 1

    def to_dict(self) -> dict[str, Any]:
        """Serialize expectations into a JSON-compatible dictionary."""
        return {
            "ram_gib_min": self.ram_gib_min,
            "fan": self.fan,
            "medium": self.medium,
            "network": list(self.network),
            "power": self.power,
            "microphone_profile": self.microphone_profile,
            "microphones_expected": self.microphones_expected,
        }

    @classmethod
    def from_expected_dict(
        cls,
        hw: dict[str, Any] | None,
        *,
        default_microphones: int = 1,
    ) -> HardwareExpected:
        """Parse expectations from an ``expected`` or ``hardware_expected`` dict (M1, D4)."""
        if not isinstance(hw, dict):
            return cls(microphones_expected=default_microphones)

        raw_mics = hw.get("microphones_expected", default_microphones)
        mics = (
            raw_mics
            if isinstance(raw_mics, int) and not isinstance(raw_mics, bool) and raw_mics >= 0
            else default_microphones
        )

        raw_ram = hw.get("ram_gib_min", 4)
        ram_gib_min = (
            raw_ram
            if isinstance(raw_ram, int) and not isinstance(raw_ram, bool) and raw_ram >= 1
            else 4
        )

        raw_fan = hw.get("fan", True)
        fan = raw_fan if isinstance(raw_fan, bool) else True

        raw_med = hw.get("medium", "any")
        medium: MediumKindExpected = (
            raw_med if isinstance(raw_med, str) and raw_med in _VALID_MEDIUM_KINDS else "any"
        )

        raw_net = hw.get("network")
        if isinstance(raw_net, list) and all(
            isinstance(x, str) and x in _VALID_NETWORK_KINDS for x in raw_net
        ):
            network = tuple(dict.fromkeys(raw_net))
        else:
            network = ("ethernet",)

        raw_power = hw.get("power", "supply")
        power: PowerKindExpected = (
            raw_power
            if isinstance(raw_power, str) and raw_power in _VALID_POWER_KINDS
            else "supply"
        )

        raw_prof = hw.get("microphone_profile")
        mic_profile = raw_prof if isinstance(raw_prof, str) and raw_prof.strip() else None

        return cls(
            ram_gib_min=ram_gib_min,
            fan=fan,
            medium=medium,
            network=network,
            power=power,
            microphone_profile=mic_profile,
            microphones_expected=mics,
        )

    @classmethod
    def from_provisioned_doc(cls, doc: dict[str, Any] | None) -> HardwareExpected:
        """Parse expectations from ``update/provisioned.json``, falling back to R4 defaults."""
        if not isinstance(doc, dict):
            return cls()
        raw_mics = doc.get("microphones_expected", 1)
        mics = (
            raw_mics
            if isinstance(raw_mics, int) and not isinstance(raw_mics, bool) and raw_mics >= 0
            else 1
        )
        hw = doc.get("hardware_expected")
        if not isinstance(hw, dict):
            return cls(microphones_expected=mics)
        return cls.from_expected_dict(hw, default_microphones=mics)


def _make_check(
    name: str,
    status: CheckStatus,
    summary: str,
    *,
    remedy: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "status": status,
        "summary": summary,
        "remedy": remedy,
        "details": details or {},
    }


def _read_cgroup_memory_limit_mib(env: HardwareEnvironment) -> int | None:
    """Read the effective cgroup v2 ``min(memory.high, memory.max)`` in MiB, or ``None``."""
    cg_text = read_text_opt(env.proc_root / "self" / "cgroup")
    if cg_text is None:
        return None
    rel_path: str | None = None
    for line in cg_text.splitlines():
        if line.startswith("0::"):
            rel_path = line[3:].strip().lstrip("/")
            break
    if rel_path is None:
        return None
    cg_dir = (
        env.sys_root / "fs" / "cgroup" / rel_path if rel_path else env.sys_root / "fs" / "cgroup"
    )
    limits_mib: list[int] = []
    for filename in ("memory.high", "memory.max"):
        raw = read_text_opt(cg_dir / filename)
        if raw is None or raw == "max":
            continue
        if raw.isdigit():
            val_bytes = int(raw)
            if val_bytes > 0:
                limits_mib.append(val_bytes // (1024 * 1024))
    return min(limits_mib) if limits_mib else None


def compute_memory_test_mib(env: HardwareEnvironment, *, available_mib: int) -> int:
    """Compute pattern test size: <= 40 % of available RAM, bounded by cgroup limit (R2)."""
    forty_pct = int(available_mib * 0.40)
    budget = min(forty_pct, env.mem_test_max_mib)
    cg_limit = _read_cgroup_memory_limit_mib(env)
    if cg_limit is not None:
        cg_budget = max(0, cg_limit - CGROUP_MEMORY_HEADROOM_MIB)
        budget = min(budget, cg_budget)
    return max(0, budget)


def check_bootloader(inventory: dict[str, Any]) -> dict[str, Any]:
    """Check Pi 5 bootloader build date >= 2025-03-10 (R2)."""
    bl = inventory.get("bootloader") or {}
    build_date = bl.get("build_date")
    if not isinstance(build_date, str) or not build_date:
        return _make_check(
            "bootloader",
            "warn",
            "bootloader build date not readable",
            remedy="verify that the Raspberry Pi 5 EEPROM bootloader is 2025-03-10 or later",
            details={"build_date": None, "min_date": MIN_BOOTLOADER_DATE},
        )
    if build_date < MIN_BOOTLOADER_DATE:
        return _make_check(
            "bootloader",
            "fail",
            f"bootloader date {build_date} is older than {MIN_BOOTLOADER_DATE}",
            remedy="update the Raspberry Pi 5 EEPROM bootloader at the bench",
            details={"build_date": build_date, "min_date": MIN_BOOTLOADER_DATE},
        )
    return _make_check(
        "bootloader",
        "ok",
        f"bootloader date {build_date} (>= {MIN_BOOTLOADER_DATE})",
        details={"build_date": build_date, "min_date": MIN_BOOTLOADER_DATE},
    )


def check_memory(
    env: HardwareEnvironment,
    inventory: dict[str, Any],
    expected: HardwareExpected,
    *,
    stop_flag: StopFlag | None = None,
) -> dict[str, Any]:
    """Verify installed RAM >= expected GiB and run a bounded mmap pattern test (R2, R4)."""
    mem = inventory.get("memory") or {}
    total_mib = mem.get("total_mib")
    _tot, avail_mib = read_meminfo_mib(env)
    min_usable_mib = int(expected.ram_gib_min * 1024 * RAM_USABLE_RATIO)
    if not isinstance(total_mib, int):
        return _make_check(
            "memory",
            "fail",
            "installed RAM could not be read from /proc/meminfo",
            remedy="check system memory reporting",
            details={"expected_gib_min": expected.ram_gib_min},
        )
    if total_mib < min_usable_mib:
        return _make_check(
            "memory",
            "fail",
            f"installed RAM {total_mib} MiB is below expected {expected.ram_gib_min} GiB",
            remedy=f"use a board with at least {expected.ram_gib_min} GiB RAM or adjust the batch",
            details={
                "total_mib": total_mib,
                "expected_gib_min": expected.ram_gib_min,
                "min_usable_mib": min_usable_mib,
            },
        )
    if avail_mib is None:
        return _make_check(
            "memory",
            "warn",
            f"{total_mib} MiB installed; available RAM unreadable so pattern test skipped",
            remedy="check /proc/meminfo MemAvailable",
            details={"total_mib": total_mib, "tested_mib": 0},
        )

    test_mib = compute_memory_test_mib(env, available_mib=avail_mib)
    if test_mib < 1:
        return _make_check(
            "memory",
            "skipped",
            f"{total_mib} MiB installed; pattern test skipped (unit/available budget < 1 MiB)",
            details={"total_mib": total_mib, "available_mib": avail_mib, "tested_mib": 0},
        )

    mib_bytes = 1024 * 1024
    base_pattern = os.urandom(mib_bytes)
    bad_blocks = 0
    interrupted = False
    try:
        with mmap.mmap(-1, test_mib * mib_bytes) as buf:
            for idx in range(test_mib):
                if stop_flag is not None and stop_flag.requested:
                    interrupted = True
                    break
                tag = idx.to_bytes(4, "big")
                chunk = tag + base_pattern[4:]
                start = idx * mib_bytes
                buf[start : start + mib_bytes] = chunk
            if not interrupted:
                for idx in range(test_mib):
                    if stop_flag is not None and stop_flag.requested:
                        interrupted = True
                        break
                    tag = idx.to_bytes(4, "big")
                    expected_chunk = tag + base_pattern[4:]
                    start = idx * mib_bytes
                    if buf[start : start + mib_bytes] != expected_chunk:
                        bad_blocks += 1
    except OSError as exc:
        return _make_check(
            "memory",
            "fail",
            f"memory pattern test failed to allocate {test_mib} MiB: {exc}",
            remedy="check memory limits and board RAM",
            details={"total_mib": total_mib, "tested_mib": test_mib},
        )

    if interrupted:
        return _make_check(
            "memory",
            "fail",
            "memory test interrupted by termination signal",
            remedy="re-run 'silvasonic-hardware bench' to complete the memory test",
            details={"total_mib": total_mib, "tested_mib": test_mib},
        )
    if bad_blocks > 0:
        return _make_check(
            "memory",
            "fail",
            f"{bad_blocks} bad 1 MiB block(s) detected in {test_mib} MiB pattern test",
            remedy="replace the Raspberry Pi 5 board (RAM fault)",
            details={"total_mib": total_mib, "tested_mib": test_mib, "bad_blocks": bad_blocks},
        )
    return _make_check(
        "memory",
        "ok",
        f"{total_mib} MiB installed, {test_mib} MiB pattern test passed",
        details={"total_mib": total_mib, "tested_mib": test_mib, "bad_blocks": 0},
    )


def check_fan(
    env: HardwareEnvironment,
    expected: HardwareExpected,
    *,
    stop_flag: StopFlag | None = None,
    observed_throttled_out: list[int] | None = None,
) -> dict[str, Any]:
    """Drive pwm-fan to max_state, confirm speed rises > 2000 rpm, always restore state (R2)."""
    if not expected.fan:
        return _make_check(
            "fan",
            "skipped",
            "fan not expected by station configuration",
            details={"expected": False},
        )

    idle_rpm = read_fan_rpm(env)
    if idle_rpm is None:
        return _make_check(
            "fan",
            "fail",
            "no speed measured",
            remedy="check that its plug sits in the board's fan header",
            details={"idle_rpm": None, "peak_rpm": None},
        )

    cdev = find_fan_cooling_device(env)
    if cdev is None:
        return _make_check(
            "fan",
            "fail",
            f"{idle_rpm} rpm measured, but pwm-fan cooling device is missing",
            remedy="check the board's fan header and kernel pwm-fan driver",
            details={"idle_rpm": idle_rpm, "peak_rpm": None},
        )

    cur_state_path = cdev / "cur_state"
    max_state_path = cdev / "max_state"
    prev_state = read_text_opt(cur_state_path)
    max_state = read_text_opt(max_state_path)
    if prev_state is None or max_state is None:
        return _make_check(
            "fan",
            "fail",
            f"{idle_rpm} rpm measured, but fan state cannot be read",
            remedy="check pwm-fan sysfs permissions and hardware",
            details={"idle_rpm": idle_rpm, "peak_rpm": None},
        )

    peak_rpm = idle_rpm
    interrupted = False

    try:
        for _ in range(max(1, env.fan_sample_count)):
            if stop_flag is not None and stop_flag.requested:
                interrupted = True
                break
            cur_state_path.write_text(f"{max_state}\n", encoding="utf-8")
            env.sleep(env.fan_sample_interval_s)
            if stop_flag is not None and stop_flag.requested:
                interrupted = True
                break
            cur_rpm = read_fan_rpm(env)
            if cur_rpm is not None and cur_rpm > peak_rpm:
                peak_rpm = cur_rpm
            if observed_throttled_out is not None:
                cur_thr = read_throttled_raw(env)
                if cur_thr is not None:
                    observed_throttled_out.append(cur_thr)
    except OSError as exc:
        return _make_check(
            "fan",
            "fail",
            f"fan control failed ({exc})",
            remedy="check that its plug sits in the board's fan header",
            details={"idle_rpm": idle_rpm, "peak_rpm": peak_rpm},
        )
    finally:
        # Always restore the cooling state (C1: thermal zone policy is never modified).
        with contextlib.suppress(OSError):
            cur_state_path.write_text(f"{prev_state}\n", encoding="utf-8")

    if interrupted:
        return _make_check(
            "fan",
            "fail",
            "fan test interrupted by termination signal (fan state restored)",
            remedy="re-run 'silvasonic-hardware bench' to complete the fan check",
            details={"idle_rpm": idle_rpm, "peak_rpm": peak_rpm},
        )

    already_at_max = prev_state == max_state
    rose = peak_rpm > idle_rpm or (already_at_max and peak_rpm > MIN_FAN_PEAK_RPM)
    if not rose or peak_rpm <= MIN_FAN_PEAK_RPM:
        return _make_check(
            "fan",
            "fail",
            f"fan speed did not rise above {MIN_FAN_PEAK_RPM} rpm "
            f"({idle_rpm} rpm before, {peak_rpm} rpm at max state)",
            remedy=(
                "check that its plug sits in the board's fan header and that the blades turn freely"
            ),
            details={"idle_rpm": idle_rpm, "peak_rpm": peak_rpm},
        )

    return _make_check(
        "fan",
        "ok",
        f"{idle_rpm} rpm idle, {peak_rpm} rpm at max state",
        details={"idle_rpm": idle_rpm, "peak_rpm": peak_rpm},
    )


def check_medium(
    env: HardwareEnvironment,
    inventory: dict[str, Any],
    expected: HardwareExpected,
    *,
    stop_flag: StopFlag | None = None,
    deadline_m: float | None = None,
) -> dict[str, Any]:
    """Verify boot medium kind and 256 MiB write/fdatasync/readback test on ``/data`` (R2)."""
    boot_med = inventory.get("boot_medium") or {}
    actual_kind = boot_med.get("kind")
    if expected.medium != "any" and actual_kind != expected.medium:
        return _make_check(
            "medium",
            "fail",
            f"booted from {actual_kind or 'unknown'} medium, expected {expected.medium}",
            remedy=f"check the boot order and verify the station boots from {expected.medium}",
            details={"expected_kind": expected.medium, "actual_kind": actual_kind},
        )

    target_dir = env.data_dir / "update" if (env.data_dir / "update").is_dir() else env.data_dir
    try:
        free_bytes = env.free_space_bytes(target_dir)
    except OSError as exc:
        return _make_check(
            "medium",
            "fail",
            f"cannot check free space on {target_dir}: {exc}",
            remedy="verify that the /data partition is mounted read-write",
            details={"expected_kind": expected.medium, "actual_kind": actual_kind},
        )

    if free_bytes < MIN_MEDIUM_FREE_BYTES:
        free_gib = free_bytes / (1024**3)
        return _make_check(
            "medium",
            "skipped",
            f"less than 2 GiB free on /data ({free_gib:.2f} GiB available)",
            details={
                "expected_kind": expected.medium,
                "actual_kind": actual_kind,
                "free_bytes": free_bytes,
            },
        )

    total_mib = max(1, env.medium_test_mib)
    chunk_mib = max(1, min(env.medium_chunk_mib, total_mib))
    chunk_count = max(1, total_mib // chunk_mib)
    actual_total_mib = chunk_count * chunk_mib
    chunk_bytes = chunk_mib * 1024 * 1024

    set_idle_io_priority()
    # Sweep any stale .hwcheck-* regular files left behind by a prior power cut or SIGKILL (L6).
    with contextlib.suppress(OSError):
        for stale in target_dir.glob(".hwcheck-*"):
            with contextlib.suppress(OSError):
                st_stale = os.lstat(stale)
                if not stat.S_ISLNK(st_stale.st_mode) and stat.S_ISREG(st_stale.st_mode):
                    stale.unlink(missing_ok=True)

    base_chunk = os.urandom(chunk_bytes)
    expected_digests: list[bytes] = []

    fd = -1
    temp_path: Path | None = None
    try:
        fd, raw_path = tempfile.mkstemp(prefix=".hwcheck-", dir=str(target_dir))
        temp_path = Path(raw_path)
        # Unlink immediately while holding the open fd so even SIGKILL leaves no file behind (L6).
        with contextlib.suppress(OSError):
            temp_path.unlink(missing_ok=True)
            temp_path = None

        write_start = env.monotonic()
        write_deadline = write_start + MEDIUM_WRITE_MAX_SECONDS
        if deadline_m is not None:
            write_deadline = min(write_deadline, deadline_m)
        worst_chunk_s = 0.0
        bytes_written = 0
        timed_out_write = False
        interrupted = False

        for idx in range(chunk_count):
            if stop_flag is not None and stop_flag.requested:
                interrupted = True
                break
            tag = idx.to_bytes(4, "big")
            block = tag + base_chunk[4:]
            expected_digests.append(hashlib.sha256(block).digest())

            c_start = env.monotonic()
            view = memoryview(block)
            pos = 0
            while pos < len(view):
                written = os.write(fd, view[pos:])
                if written <= 0:
                    raise OSError("short write to /data")
                pos += written
            os.fdatasync(fd)
            c_elapsed = max(0.0, env.monotonic() - c_start)
            if c_elapsed > worst_chunk_s:
                worst_chunk_s = c_elapsed
            bytes_written += chunk_bytes
            if env.monotonic() > write_deadline:
                timed_out_write = True
                break

        write_elapsed = max(env.monotonic() - write_start, 1e-6)
        written_mib = bytes_written / (1024 * 1024)
        write_mib_s = written_mib / write_elapsed

        if interrupted:
            return _make_check(
                "medium",
                "fail",
                "medium test interrupted by termination signal",
                remedy="re-run 'silvasonic-hardware bench' to complete the medium test",
                details={"written_mib": round(written_mib, 1)},
            )
        if timed_out_write:
            return _make_check(
                "medium",
                "fail",
                f"write speed {write_mib_s:.1f} MiB/s is below 10 MiB/s (exceeded write budget)",
                remedy="replace the storage medium with an endurance SD card or NVMe SSD",
                details={
                    "write_mib_s": round(write_mib_s, 2),
                    "written_mib": round(written_mib, 1),
                },
            )

        # Drop page cache before reading back so we verify data from the medium itself (R2).
        fadvise = getattr(os, "posix_fadvise", None)
        dontneed = getattr(os, "POSIX_FADV_DONTNEED", None)
        if fadvise is not None and dontneed is not None:
            with contextlib.suppress(OSError):
                fadvise(fd, 0, 0, dontneed)

        os.lseek(fd, 0, os.SEEK_SET)
        read_start = env.monotonic()
        read_deadline = read_start + MEDIUM_READ_MAX_SECONDS
        if deadline_m is not None:
            read_deadline = min(read_deadline, deadline_m)
        read_mismatch = False
        read_timed_out = False
        for idx in range(chunk_count):
            if stop_flag is not None and stop_flag.requested:
                interrupted = True
                break
            chunks_read: list[bytes] = []
            remaining = chunk_bytes
            while remaining > 0:
                piece = os.read(fd, remaining)
                if not piece:
                    read_mismatch = True
                    break
                chunks_read.append(piece)
                remaining -= len(piece)
            if read_mismatch:
                break
            got = b"".join(chunks_read)
            if hashlib.sha256(got).digest() != expected_digests[idx]:
                read_mismatch = True
                break
            if idx + 1 < chunk_count and env.monotonic() >= read_deadline:
                read_timed_out = True
                break
        read_elapsed = max(env.monotonic() - read_start, 1e-6)
        read_mib_s = actual_total_mib / read_elapsed
    except OSError as exc:
        return _make_check(
            "medium",
            "fail",
            f"storage medium I/O error on /data: {exc}",
            remedy="replace the storage medium",
            details={"expected_kind": expected.medium, "actual_kind": actual_kind},
        )
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        if temp_path is not None:
            with contextlib.suppress(OSError):
                temp_path.unlink(missing_ok=True)

    if interrupted:
        return _make_check(
            "medium",
            "fail",
            "medium test interrupted during read-back",
            remedy="re-run 'silvasonic-hardware bench' to complete the medium test",
        )
    if read_mismatch:
        return _make_check(
            "medium",
            "fail",
            f"read-back verification mismatch after writing {actual_total_mib} MiB on /data",
            remedy="replace the storage medium (data corruption detected)",
            details={
                "actual_kind": actual_kind,
                "write_mib_s": round(write_mib_s, 2),
                "read_mib_s": round(read_mib_s, 2),
                "tested_mib": actual_total_mib,
            },
        )
    if read_timed_out:
        return _make_check(
            "medium",
            "fail",
            f"read-back timed out after {MEDIUM_READ_MAX_SECONDS:.0f} s on /data "
            f"(no data mismatch seen)",
            remedy="check the storage medium and cable/slot connection",
            details={
                "actual_kind": actual_kind,
                "write_mib_s": round(write_mib_s, 2),
                "read_mib_s": round(read_mib_s, 2),
                "tested_mib": actual_total_mib,
            },
        )
    if write_mib_s < MIN_MEDIUM_WRITE_MIB_S:
        return _make_check(
            "medium",
            "fail",
            f"write speed {write_mib_s:.1f} MiB/s is below 10 MiB/s on /data",
            remedy="replace the storage medium with a faster endurance card or NVMe SSD",
            details={
                "actual_kind": actual_kind,
                "write_mib_s": round(write_mib_s, 2),
                "read_mib_s": round(read_mib_s, 2),
                "slowest_chunk_ms": round(worst_chunk_s * 1000.0, 1),
                "tested_mib": actual_total_mib,
            },
        )
    return _make_check(
        "medium",
        "ok",
        f"{actual_kind or 'medium'} write {write_mib_s:.1f} MiB/s, read {read_mib_s:.1f} MiB/s "
        f"({actual_total_mib} MiB verified)",
        details={
            "actual_kind": actual_kind,
            "write_mib_s": round(write_mib_s, 2),
            "read_mib_s": round(read_mib_s, 2),
            "slowest_chunk_ms": round(worst_chunk_s * 1000.0, 1),
            "tested_mib": actual_total_mib,
        },
    )


def _cpu_burn_worker(duration_s: float) -> None:
    """CPU stress worker running at the lowest CPU and I/O priority (D5)."""
    # Reset SIGTERM/SIGINT/SIGHUP to default so forked workers exit promptly on terminate() (L5).
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        with contextlib.suppress(OSError, ValueError):
            signal.signal(sig, signal.SIG_DFL)
    set_lowest_cpu_priority()
    set_idle_io_priority()
    end = time.monotonic() + duration_s
    while time.monotonic() < end:
        math.factorial(3000)


def _run_default_cpu_load(
    env: HardwareEnvironment,
    duration_s: float,
    stop_flag: StopFlag | None,
    on_tick: list[float],
    fan_peaks: list[int],
    throttled_samples: list[int] | None = None,
) -> bool:
    """Spawn one lowest-priority burn worker per CPU core for ``duration_s`` seconds."""
    n_workers = max(1, env.cpu_count())
    procs = [
        multiprocessing.Process(target=_cpu_burn_worker, args=(duration_s,))
        for _ in range(n_workers)
    ]
    interrupted = False
    try:
        for p in procs:
            p.start()
        end = env.monotonic() + duration_s
        while env.monotonic() < end:
            if stop_flag is not None and stop_flag.requested:
                interrupted = True
                break
            cur_t = read_temperature_c(env)
            if cur_t is not None:
                on_tick.append(cur_t)
            cur_rpm = read_fan_rpm(env)
            if cur_rpm is not None:
                fan_peaks.append(cur_rpm)
            if throttled_samples is not None:
                cur_thr = read_throttled_raw(env)
                if cur_thr is not None:
                    throttled_samples.append(cur_thr)
            remaining = end - env.monotonic()
            if remaining > 0:
                env.sleep(min(1.0, remaining))
    finally:
        if interrupted:
            for p in procs:
                if p.is_alive():
                    with contextlib.suppress(OSError):
                        p.terminate()
        for p in procs:
            p.join(timeout=5.0)
            if p.is_alive():
                with contextlib.suppress(OSError):
                    p.kill()
                p.join(timeout=2.0)
    return interrupted


def check_thermal(
    env: HardwareEnvironment,
    *,
    stop_flag: StopFlag | None = None,
    deadline_m: float | None = None,
    observed_throttled_out: list[int] | None = None,
) -> dict[str, Any]:
    """Run 30 s full CPU load at lowest weight; fail at >= 80 °C or new throttle/UV flags (R2)."""
    temp_before = read_temperature_c(env)
    throttled_before = read_throttled_raw(env)
    temps: list[float] = [temp_before] if temp_before is not None else []
    fan_peaks: list[int] = []
    throttled_samples: list[int] = []
    rpm_before = read_fan_rpm(env)
    if rpm_before is not None:
        fan_peaks.append(rpm_before)

    effective_dur = env.load_duration_s
    if deadline_m is not None:
        budget_left = deadline_m - env.monotonic()
        if budget_left <= 0.0:
            return _make_check(
                "thermal",
                "fail",
                "active bench budget exhausted before thermal load test",
                remedy="fix the preceding slow check and re-run 'silvasonic-hardware bench'",
                details={"temp_before_c": temp_before, "peak_temp_c": temp_before},
            )
        effective_dur = min(effective_dur, budget_left)

    interrupted = False
    if env.load_runner is not None:
        env.load_runner(effective_dur, stop_flag)
        if stop_flag is not None and stop_flag.requested:
            interrupted = True
    else:
        interrupted = _run_default_cpu_load(
            env,
            effective_dur,
            stop_flag,
            temps,
            fan_peaks,
            throttled_samples,
        )

    temp_after = read_temperature_c(env)
    if temp_after is not None:
        temps.append(temp_after)
    rpm_after = read_fan_rpm(env)
    if rpm_after is not None:
        fan_peaks.append(rpm_after)
    throttled_after = read_throttled_raw(env) if interrupted else read_throttled_raw_fresh(env)
    if throttled_after is not None:
        throttled_samples.append(throttled_after)

    if observed_throttled_out is not None:
        if throttled_before is not None:
            observed_throttled_out.append(throttled_before)
        observed_throttled_out.extend(throttled_samples)

    throttled_union: int | None = None
    if throttled_samples:
        throttled_union = 0
        for sample in throttled_samples:
            throttled_union |= sample

    peak_temp = max(temps) if temps else None
    peak_rpm = max(fan_peaks) if fan_peaks else None

    if interrupted:
        return _make_check(
            "thermal",
            "fail",
            "thermal load test interrupted by termination signal",
            remedy="re-run 'silvasonic-hardware bench' to complete the thermal check",
            details={"temp_before_c": temp_before, "peak_temp_c": peak_temp},
        )

    # Check for any NEW or active undervoltage/throttling flag seen at any sample during load (M2).
    new_flags = 0
    if throttled_union is not None:
        before_val = throttled_before if throttled_before is not None else 0
        new_flags = (throttled_union & ~before_val) | (throttled_union & 0xF)

    if new_flags != 0:
        assert throttled_union is not None
        return _make_check(
            "thermal",
            "fail",
            f"new undervoltage or throttling flags during load (0x{throttled_union:x})",
            remedy="check the power supply, heatsink, and fan cooling",
            details={
                "temp_before_c": temp_before,
                "peak_temp_c": peak_temp,
                "peak_fan_rpm": peak_rpm,
                "throttled_before": f"0x{throttled_before:x}"
                if throttled_before is not None
                else None,
                "throttled_after": (
                    f"0x{throttled_after:x}" if throttled_after is not None else None
                ),
                "throttled_union": f"0x{throttled_union:x}",
                "new_flags": f"0x{new_flags:x}",
            },
        )

    if peak_temp is None:
        return _make_check(
            "thermal",
            "skipped",
            "thermal sensor not readable",
            details={"temp_before_c": None, "peak_temp_c": None},
        )

    if peak_temp >= MAX_THERMAL_TEMP_C:
        return _make_check(
            "thermal",
            "fail",
            f"peak temperature {peak_temp:.1f} °C reached >= {MAX_THERMAL_TEMP_C:.0f} °C "
            f"under {effective_dur:.0f} s full load",
            remedy="check the heatsink mounting, thermal pad, and fan airflow",
            details={
                "temp_before_c": temp_before,
                "peak_temp_c": peak_temp,
                "peak_fan_rpm": peak_rpm,
            },
        )

    if throttled_union is None:
        temp_desc = (
            f"{temp_before:.1f} °C before, {peak_temp:.1f} °C peak under "
            f"{effective_dur:.0f} s full load"
            if temp_before is not None
            else f"{peak_temp:.1f} °C peak under {effective_dur:.0f} s full load"
        )
        return _make_check(
            "thermal",
            "warn",
            f"{temp_desc}; throttling and undervoltage flags not readable",
            remedy="verify Pi firmware get_throttled (sysfs or vcgencmd) reporting",
            details={
                "temp_before_c": temp_before,
                "peak_temp_c": peak_temp,
                "peak_fan_rpm": peak_rpm,
                "throttled_after": None,
            },
        )

    return _make_check(
        "thermal",
        "ok",
        f"{temp_before:.1f} °C before, {peak_temp:.1f} °C peak under "
        f"{effective_dur:.0f} s full load"
        if temp_before is not None
        else f"{peak_temp:.1f} °C peak under {effective_dur:.0f} s full load",
        details={
            "temp_before_c": temp_before,
            "peak_temp_c": peak_temp,
            "peak_fan_rpm": peak_rpm,
        },
    )


def check_power(
    inventory: dict[str, Any],
    expected: HardwareExpected,
    *,
    observed_throttled_raw: int | None = None,
) -> dict[str, Any]:
    """Fail on undervoltage; warn on < 5 A for ``supply``, ok with value for ``poe`` (R2)."""
    thr = inventory.get("throttling") or {}
    uv_now = thr.get("undervoltage_now")
    uv_occ = thr.get("undervoltage_occurred")
    raw_hex = thr.get("raw_hex")
    if isinstance(observed_throttled_raw, int):
        if observed_throttled_raw & 0x1:
            uv_now = True
        if observed_throttled_raw & 0x10000:
            uv_occ = True
        if (uv_now is True or uv_occ is True) and raw_hex in (None, "0x0"):
            raw_hex = f"0x{observed_throttled_raw:x}"
    pwr = inventory.get("power") or {}
    max_cur = pwr.get("max_current_ma")
    usb_en = pwr.get("usb_max_current_enable")

    if uv_now is True or uv_occ is True:
        return _make_check(
            "power",
            "fail",
            f"undervoltage detected (flags {raw_hex or 'alarm'})",
            remedy="check the power supply, USB-C cable, or PoE HAT/splitter",
            details={
                "expected_power": expected.power,
                "max_current_ma": max_cur,
                "usb_max_current_enable": usb_en,
                "throttled_hex": raw_hex,
            },
        )

    flags_unreadable = uv_now is None and uv_occ is None

    if expected.power == "poe":
        cur_text = (
            f"{max_cur} mA reported" if isinstance(max_cur, int) else "USB-C current not reported"
        )
        if flags_unreadable:
            return _make_check(
                "power",
                "warn",
                f"PoE expected ({cur_text}); undervoltage flags not readable",
                remedy="verify Pi firmware undervoltage reporting",
                details={
                    "expected_power": "poe",
                    "max_current_ma": max_cur,
                    "usb_max_current_enable": usb_en,
                    "throttled_hex": None,
                },
            )
        return _make_check(
            "power",
            "ok",
            f"PoE expected; {cur_text}",
            details={
                "expected_power": "poe",
                "max_current_ma": max_cur,
                "usb_max_current_enable": usb_en,
            },
        )

    if not isinstance(max_cur, int):
        return _make_check(
            "power",
            "warn",
            "negotiated supply current not readable",
            remedy="verify a 5 V / 5 A USB-C PD power supply is connected",
            details={"expected_power": "supply", "max_current_ma": None},
        )

    if max_cur < MIN_SUPPLY_CURRENT_MA:
        return _make_check(
            "power",
            "warn",
            f"{max_cur} mA negotiated (below {MIN_SUPPLY_CURRENT_MA} mA)",
            remedy="use a 5 V / 5 A USB-C PD power supply and cable",
            details={
                "expected_power": "supply",
                "max_current_ma": max_cur,
                "usb_max_current_enable": usb_en,
            },
        )

    if flags_unreadable:
        return _make_check(
            "power",
            "warn",
            f"{max_cur} mA negotiated; undervoltage flags not readable",
            remedy="verify Pi firmware undervoltage reporting",
            details={
                "expected_power": "supply",
                "max_current_ma": max_cur,
                "usb_max_current_enable": usb_en,
                "throttled_hex": None,
            },
        )

    return _make_check(
        "power",
        "ok",
        f"{max_cur} mA negotiated (USB max current {'on' if usb_en else 'off'})",
        details={
            "expected_power": "supply",
            "max_current_ma": max_cur,
            "usb_max_current_enable": usb_en,
        },
    )


def _nmcli_devices(env: HardwareEnvironment) -> list[tuple[str, str, str]]:
    """Query NetworkManager device states without requesting SSIDs/connection names (R6)."""
    proc = env.cmd_runner(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "dev", "status"])
    if proc.returncode != 0 or not proc.stdout:
        return []
    out: list[tuple[str, str, str]] = []
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(":")
        if len(parts) < 3:
            continue
        dev, dev_type, state = parts[0].strip(), parts[1].strip().lower(), parts[2].strip().lower()
        if dev and dev_type in _VALID_NETWORK_KINDS:
            out.append((dev, dev_type, state))
    return out


def check_network(
    env: HardwareEnvironment,
    expected: HardwareExpected,
    *,
    stop_flag: StopFlag | None = None,
) -> dict[str, Any]:
    """Wait up to 90 s for all expected kinds to be connected in NM with addresses at once (R2)."""
    expected_kinds = tuple(dict.fromkeys(expected.network))
    if not expected_kinds:
        return _make_check(
            "network",
            "skipped",
            "no network interface expected by station configuration",
            details={"expected": []},
        )

    deadline = env.monotonic() + env.network_timeout_s
    connect_attempted: set[str] = set()
    connected_by_kind: dict[str, str] = {}
    interrupted = False

    while True:
        nm_devs = _nmcli_devices(env)
        connected_by_kind = {}
        for dev, kind, state in nm_devs:
            if kind not in expected_kinds:
                continue
            if state == "connected" or state.startswith("connected "):
                if has_global_ip_address(env, dev) is True:
                    connected_by_kind.setdefault(kind, dev)
            elif state == "disconnected" and dev not in connect_attempted:
                rem_connect = deadline - env.monotonic()
                if rem_connect > 0:
                    connect_attempted.add(dev)
                    wait_cap = max(1, min(10, int(rem_connect)))
                    env.cmd_runner(["nmcli", "-w", str(wait_cap), "dev", "connect", dev])

        if all(k in connected_by_kind for k in expected_kinds):
            break
        if stop_flag is not None and stop_flag.requested:
            interrupted = True
            break
        remaining = deadline - env.monotonic()
        if remaining <= 0:
            break
        env.sleep(min(2.0, remaining))

    if interrupted:
        return _make_check(
            "network",
            "fail",
            "network check interrupted by termination signal",
            remedy="re-run 'silvasonic-hardware bench' to complete the network check",
        )

    missing = [k for k in expected_kinds if k not in connected_by_kind]
    safe_connected = {k: sanitize_interface_name(v) for k, v in sorted(connected_by_kind.items())}
    if missing:
        missing_str = ", ".join(missing)
        remedies: list[str] = []
        if "ethernet" in missing:
            remedies.append("check the Ethernet cable and switch port")
        if "wifi" in missing:
            remedies.append("check the Wi-Fi credentials, country setting, and access point")
        return _make_check(
            "network",
            "fail",
            f"{missing_str} not activated in NetworkManager with an address within "
            f"{env.network_timeout_s:.0f} s",
            remedy="; ".join(remedies) or "check network connectivity",
            details={
                "expected": list(expected_kinds),
                "connected": safe_connected,
                "missing": missing,
            },
        )

    details: dict[str, Any] = {
        "expected": list(expected_kinds),
        "connected": safe_connected,
    }

    if "ethernet" in connected_by_kind:
        eth_dev = connected_by_kind["ethernet"]
        eth_label = sanitize_interface_name(eth_dev)
        raw_speed = read_int_opt(env.sys_root / "class" / "net" / eth_dev / "speed")
        speed_mbps = raw_speed if raw_speed is not None and raw_speed > 0 else None
        details["ethernet_speed_mbps"] = speed_mbps
        if speed_mbps is not None and speed_mbps < 100:
            return _make_check(
                "network",
                "fail",
                f"ethernet ({eth_label}) link speed {speed_mbps} Mbit/s is below 100 Mbit/s",
                remedy="check the Ethernet cable and switch port",
                details=details,
            )
        if speed_mbps is not None and speed_mbps < 1000:
            return _make_check(
                "network",
                "warn",
                f"ethernet ({eth_label}) link speed {speed_mbps} Mbit/s is below 1000 Mbit/s",
                remedy="check the Ethernet cable (Cat5e or better) and switch port",
                details=details,
            )
        if speed_mbps is None:
            return _make_check(
                "network",
                "warn",
                f"all expected interfaces active ({', '.join(expected_kinds)}); "
                f"ethernet ({eth_label}) link speed not readable",
                remedy="verify the Ethernet link speed on the switch",
                details=details,
            )
        return _make_check(
            "network",
            "ok",
            f"all expected interfaces active ({', '.join(expected_kinds)}), "
            f"ethernet {speed_mbps} Mbit/s",
            details=details,
        )

    return _make_check(
        "network",
        "ok",
        f"all expected interfaces active ({', '.join(expected_kinds)})",
        details=details,
    )


def _read_boot_btime(env: HardwareEnvironment) -> int | None:
    text = read_text_opt(env.proc_root / "stat")
    if text is None:
        return None
    m = _BTIME_RE.search(text)
    return int(m.group(1)) if m else None


def _read_recorder_workspace_name(env: HardwareEnvironment, instance_id: str) -> str:
    """Resolve ``workspace_name`` from the Recorder config, falling back to ``instance_id``."""
    candidates = (
        env.data_dir / "silvasonic" / "config" / "recorder" / f"{instance_id}.json",
        env.recorder_data_dir.parent / "config" / "recorder" / f"{instance_id}.json",
    )
    for cfg_path in candidates:
        try:
            doc = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(doc, dict):
            ws = doc.get("workspace_name")
            if isinstance(ws, str) and ws.strip():
                return ws.strip()
    return instance_id


def _active_recording_workspaces(env: HardwareEnvironment) -> set[str] | None:
    """Return workspace names of Recorders in ``recording`` state, or ``None`` if none exist."""
    snaps = _snapshot_recorders(env)
    if not snaps:
        return None
    return {
        _read_recorder_workspace_name(env, inst)
        for inst, st in snaps.items()
        if st.get("state") == "recording"
    }


def _iter_workspace_promoted_segments(
    ws_dir: Path,
) -> Generator[tuple[str, int, float, str]]:
    """Stream ``(rel_path_posix, mtime_ns, mtime_s, full_path_str)`` in O(1) memory.

    Uses ``os.scandir`` without allocating a list or per-file ``Path`` objects so stations
    holding hundreds of thousands of segments stay well below the unit's 192 MiB memory cap.
    Subdirectories are visited newest-name-first so readiness checks short-circuit quickly.
    """
    ws_str = os.fspath(ws_dir).rstrip(os.sep)
    ws_prefix = ws_str + os.sep
    raw_dir = os.path.join(ws_str, "data", "raw")
    stack: list[str] = [raw_dir]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                subdirs: list[str] = []
                for entry in it:
                    name = entry.name
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            subdirs.append(entry.path)
                            continue
                        if not (name.endswith(".flac") or name.endswith(".wav")):
                            continue
                        if name.endswith((".part.flac", ".part.wav")):
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not stat.S_ISREG(st.st_mode) or st.st_size == 0:
                        continue
                    full = entry.path
                    rel = full[len(ws_prefix) :] if full.startswith(ws_prefix) else name
                    if os.sep != "/":
                        rel = rel.replace(os.sep, "/")
                    yield (rel, st.st_mtime_ns, st.st_mtime, full)
                if subdirs:
                    # Push ascending so LIFO pop visits newest date subdirectories first.
                    subdirs.sort()
                    stack.extend(subdirs)
        except OSError:
            continue


def _segment_passes_baseline(
    ws_name: str,
    rel_path: str,
    mtime_ns: int,
    baseline: _MicVerifyBaseline | None,
) -> bool:
    """Return True iff the segment is strictly newer than any recorded baseline entry."""
    if baseline is None:
        return True
    if ws_name not in baseline.workspaces:
        return True
    entry = baseline.workspaces[ws_name]
    if entry is None:
        return True
    base_rel, base_mtime_ns = entry
    return rel_path != base_rel and mtime_ns > base_mtime_ns


def _capture_mic_verify_baseline(
    env: HardwareEnvironment, *, usb_audio_count: int
) -> _MicVerifyBaseline:
    """Capture current USB audio count and newest promoted segment per workspace."""
    workspaces: dict[str, tuple[str, int] | None] = {}
    rec_root = env.recorder_data_dir
    if rec_root.is_dir():
        with contextlib.suppress(OSError):
            for ws_dir in sorted(rec_root.iterdir()):
                if not ws_dir.is_dir():
                    continue
                newest: tuple[int, str] | None = None
                for rel, mtime_ns, _mtime_s, _cand in _iter_workspace_promoted_segments(ws_dir):
                    if newest is None or (mtime_ns, rel) > newest:
                        newest = (mtime_ns, rel)
                workspaces[ws_dir.name] = (newest[1], newest[0]) if newest is not None else None
    return _MicVerifyBaseline(
        usb_audio_count=usb_audio_count,
        workspaces=workspaces,
        written_at=env.now_utc(),
    )


def _read_mic_verify_baseline(env: HardwareEnvironment) -> _MicVerifyBaseline | None:
    """Tolerantly read ``/run/silvasonic-hardware/mic-verify.json`` (refuses symlinks)."""
    path = env.run_dir / MIC_VERIFY_BASELINE_FILENAME
    try:
        st_parent = os.lstat(path.parent)
        if stat.S_ISLNK(st_parent.st_mode) or not stat.S_ISDIR(st_parent.st_mode):
            return None
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    cnt = raw.get("usb_audio_count")
    if not isinstance(cnt, int) or isinstance(cnt, bool) or cnt < 0:
        return None
    raw_ws = raw.get("workspaces")
    if not isinstance(raw_ws, dict):
        return None
    workspaces: dict[str, tuple[str, int] | None] = {}
    for ws_name, val in raw_ws.items():
        if not isinstance(ws_name, str) or not ws_name:
            return None
        if val is None:
            workspaces[ws_name] = None
            continue
        if not isinstance(val, dict):
            return None
        rel = val.get("path")
        mtime_ns = val.get("mtime_ns")
        if (
            not isinstance(rel, str)
            or not rel
            or not isinstance(mtime_ns, int)
            or isinstance(mtime_ns, bool)
            or mtime_ns < 0
        ):
            return None
        workspaces[ws_name] = (rel, mtime_ns)
    written_at: dt.datetime | None = None
    raw_written = raw.get("written_at")
    if isinstance(raw_written, str) and raw_written:
        try:
            parsed = dt.datetime.fromisoformat(raw_written.replace("Z", "+00:00"))
            written_at = (
                parsed.astimezone(dt.UTC)
                if parsed.tzinfo is not None
                else parsed.replace(tzinfo=dt.UTC)
            )
        except ValueError:
            written_at = None
    return _MicVerifyBaseline(
        usb_audio_count=cnt,
        workspaces=workspaces,
        written_at=written_at,
    )


def _write_mic_verify_baseline(env: HardwareEnvironment, baseline: _MicVerifyBaseline) -> bool:
    """Atomically write ``/run/silvasonic-hardware/mic-verify.json`` (refusing symlinks)."""
    payload: dict[str, Any] = {
        "schema_version": HARDWARE_SCHEMA_VERSION,
        "usb_audio_count": baseline.usb_audio_count,
        "written_at": utc_now_iso(
            baseline.written_at if baseline.written_at is not None else env.now_utc()
        ),
        "workspaces": {
            ws: ({"path": entry[0], "mtime_ns": entry[1]} if entry is not None else None)
            for ws, entry in sorted(baseline.workspaces.items())
        },
    }
    try:
        write_json_atomic_0644(env.run_dir / MIC_VERIFY_BASELINE_FILENAME, payload)
    except OSError:
        return False
    return True


def _remove_mic_verify_baseline(env: HardwareEnvironment) -> None:
    """Remove runtime baseline file once a non-missing verdict is durable (best-effort)."""
    path = env.run_dir / MIC_VERIFY_BASELINE_FILENAME
    try:
        st = os.lstat(path)
        if stat.S_ISREG(st.st_mode):
            path.unlink()
    except OSError:
        pass


def _workspace_has_segment_after_baseline(
    env: HardwareEnvironment,
    ws_name: str,
    *,
    baseline: _MicVerifyBaseline | None,
    btime: int | None,
) -> bool:
    """Cheap check: True iff ``ws_name`` has a promoted segment since boot past ``baseline``."""
    ws_dir = env.recorder_data_dir / ws_name
    if not ws_dir.is_dir():
        return False
    for rel, mtime_ns, mtime_s, _cand in _iter_workspace_promoted_segments(ws_dir):
        if btime is not None and mtime_s < btime - 2.0:
            continue
        if _segment_passes_baseline(ws_name, rel, mtime_ns, baseline):
            return True
    return False


def _find_promoted_segments_since_boot(
    env: HardwareEnvironment,
    *,
    allowed_workspaces: set[str] | None = None,
    baseline: _MicVerifyBaseline | None = None,
) -> list[Path]:
    """Return the newest promoted FLAC/WAV segment per active Recorder workspace since boot."""
    rec_root = env.recorder_data_dir
    if not rec_root.is_dir():
        return []
    btime = _read_boot_btime(env)
    newest_by_ws: dict[str, tuple[int, str, str]] = {}
    with contextlib.suppress(OSError):
        for ws_dir in sorted(rec_root.iterdir()):
            if not ws_dir.is_dir():
                continue
            if allowed_workspaces is not None and ws_dir.name not in allowed_workspaces:
                continue
            for rel, mtime_ns, mtime_s, cand_str in _iter_workspace_promoted_segments(ws_dir):
                if btime is not None and mtime_s < btime - 2.0:
                    continue
                if not _segment_passes_baseline(ws_dir.name, rel, mtime_ns, baseline):
                    continue
                prev = newest_by_ws.get(ws_dir.name)
                if prev is None or (mtime_ns, rel) > (prev[0], prev[1]):
                    newest_by_ws[ws_dir.name] = (mtime_ns, rel, cand_str)
    return [Path(triple[2]) for _ws, triple in sorted(newest_by_ws.items())]


def _analyze_segment_subprocess(
    env: HardwareEnvironment,
    segment_path: Path,
    *,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    if env.signal_analyzer is not None:
        return env.signal_analyzer(segment_path)
    eff_timeout = max(5.0, min(30.0, timeout_s))
    cmd = [
        str(env.release_python),
        "-I",
        "-B",
        "-c",
        _SIGNAL_ANALYZE_SCRIPT,
        str(segment_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=eff_timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"signal decode timed out after {eff_timeout:.0f} s") from exc
    except OSError as exc:
        raise RuntimeError(f"signal decoder unavailable ({type(exc).__name__})") from exc
    if proc.returncode != 0:
        raise RuntimeError(
            f"corrupt or unreadable audio segment (decoder exited {proc.returncode})"
        )
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("signal decoder returned invalid JSON") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("signal decoder returned non-object JSON")
    return parsed


def check_microphone(
    env: HardwareEnvironment,
    inventory: dict[str, Any],
    expected: HardwareExpected,
    *,
    stop_flag: StopFlag | None = None,
    deadline_m: float | None = None,
    initial_usb_audio_count: int | None = None,
    defer_unready_arrival: bool = False,
    segment_baseline: _MicVerifyBaseline | None = None,
) -> dict[str, Any]:
    """Verify capture count, profile USB match, and promoted segment audio signal (R2, D5, R4)."""
    result, usb_probe = _check_microphone_inner(
        env,
        inventory,
        expected,
        stop_flag=stop_flag,
        deadline_m=deadline_m,
        initial_usb_audio_count=initial_usb_audio_count,
        defer_unready_arrival=defer_unready_arrival,
        segment_baseline=segment_baseline,
    )
    if result.get("status") != "skipped":
        probe = usb_probe if usb_probe is not None else probe_usb_audio(env.sys_root)
        if probe.readable and probe.audio_device_count is not None:
            details = result.get("details")
            if isinstance(details, dict) and "usb_audio_count" not in details:
                details["usb_audio_count"] = probe.audio_device_count
    return result


def _check_microphone_inner(
    env: HardwareEnvironment,
    inventory: dict[str, Any],
    expected: HardwareExpected,
    *,
    stop_flag: StopFlag | None = None,
    deadline_m: float | None = None,
    initial_usb_audio_count: int | None = None,
    defer_unready_arrival: bool = False,
    segment_baseline: _MicVerifyBaseline | None = None,
) -> tuple[dict[str, Any], Any]:
    """Inner implementation returning ``(check_dict, last_usb_probe)``."""
    if expected.microphones_expected == 0:
        return (
            _make_check(
                "microphone",
                "skipped",
                "no microphones expected",
                details={"expected_count": 0},
            ),
            None,
        )

    raw_devices = inventory.get("audio_devices")
    if raw_devices is None:
        return (
            _make_check(
                "microphone",
                "fail",
                f"ALSA capture audio device list unreadable "
                f"(expected {expected.microphones_expected})",
                remedy="check ALSA /proc/asound and sound driver status",
                details={
                    "expected_count": expected.microphones_expected,
                    "found_count": None,
                },
            ),
            None,
        )

    devices = list(raw_devices)
    found_count = len(devices)
    usb_probe = probe_usb_audio(env.sys_root)

    # If fewer capture cards than expected exist while a USB audio device has just arrived and
    # ALSA capture enumeration is still catching up, wait bounded before declaring a driver
    # defect (or defer when bench budget ran out or bounded verify-microphone retries remain).
    alsa_late_arrival_deferred = False
    if (
        found_count < expected.microphones_expected
        and usb_probe.readable
        and usb_probe.audio_device_count is not None
        and usb_probe.audio_device_count > found_count
    ):
        alsa_wait_start = env.monotonic()
        alsa_deadline = alsa_wait_start + MIC_ALSA_SETTLE_MAX_SECONDS
        if deadline_m is not None:
            alsa_deadline = min(alsa_deadline, deadline_m)
        alsa_budget_cut_short = (
            deadline_m is not None
            and (alsa_deadline - alsa_wait_start) < MIC_ALSA_SETTLE_MAX_SECONDS
        )
        while (
            found_count < expected.microphones_expected
            and usb_probe.readable
            and usb_probe.audio_device_count is not None
            and usb_probe.audio_device_count > found_count
        ):
            if stop_flag is not None and stop_flag.requested:
                break
            remaining = alsa_deadline - env.monotonic()
            if remaining <= 0:
                break
            env.sleep(min(1.0, remaining))
            fresh_raw = read_audio_devices(env)
            if fresh_raw is not None:
                devices = list(fresh_raw)
                found_count = len(devices)
            usb_probe = probe_usb_audio(env.sys_root)

        if (
            found_count < expected.microphones_expected
            and usb_probe.readable
            and usb_probe.audio_device_count is not None
            and usb_probe.audio_device_count > found_count
            and initial_usb_audio_count is not None
            and usb_probe.audio_device_count > initial_usb_audio_count
            and found_count >= initial_usb_audio_count
            and (alsa_budget_cut_short or defer_unready_arrival)
        ):
            if found_count == 0:
                missing_cnt = max(1, expected.microphones_expected - found_count)
                return (
                    _make_check(
                        "microphone",
                        "warn",
                        "microphone arrived late during bench; verification deferred",
                        remedy="connect the microphone; recording starts by itself",
                        details={
                            "code": "microphone_missing",
                            "expected_count": expected.microphones_expected,
                            "found_count": 0,
                            "missing_count": missing_cnt,
                            "deferred_late_arrival": True,
                        },
                    ),
                    usb_probe,
                )
            alsa_late_arrival_deferred = True

    if found_count > expected.microphones_expected:
        return (
            _make_check(
                "microphone",
                "fail",
                f"found {found_count} capture USB audio device(s), expected "
                f"{expected.microphones_expected}",
                remedy="check the USB microphone connection and hub power",
                details={
                    "expected_count": expected.microphones_expected,
                    "found_count": found_count,
                },
            ),
            usb_probe,
        )

    if (
        not alsa_late_arrival_deferred
        and found_count < expected.microphones_expected
        and usb_probe.readable
        and usb_probe.audio_device_count is not None
        and usb_probe.audio_device_count > found_count
    ):
        return (
            _make_check(
                "microphone",
                "fail",
                f"found {usb_probe.audio_device_count} USB audio device(s) but only {found_count} "
                f"ALSA capture card(s) (expected {expected.microphones_expected})",
                remedy="check the USB audio driver and microphone connection",
                details={
                    "expected_count": expected.microphones_expected,
                    "found_count": found_count,
                    "usb_audio_count": usb_probe.audio_device_count,
                },
            ),
            usb_probe,
        )

    missing_count = 0
    if found_count < expected.microphones_expected:
        if not usb_probe.readable or usb_probe.audio_device_count is None:
            return (
                _make_check(
                    "microphone",
                    "fail",
                    f"found {found_count} capture USB audio device(s), expected "
                    f"{expected.microphones_expected} ({usb_probe.reason})",
                    remedy="check the USB microphone connection and hub power",
                    details={
                        "expected_count": expected.microphones_expected,
                        "found_count": found_count,
                        "usb_readable": False,
                    },
                ),
                usb_probe,
            )
        missing_count = expected.microphones_expected - found_count
        if found_count == 0:
            return (
                _make_check(
                    "microphone",
                    "warn",
                    f"missing (0 of {expected.microphones_expected} connected)",
                    remedy="connect the microphone; recording starts by itself",
                    details={
                        "code": "microphone_missing",
                        "expected_count": expected.microphones_expected,
                        "found_count": 0,
                        "missing_count": missing_count,
                    },
                ),
                usb_probe,
            )

    profile_slug = expected.microphone_profile
    name_only_match = False
    found_ids = [str(d.get("usb_id") or d.get("name") or "unknown") for d in devices]
    if profile_slug and profile_slug != "generic_usb":
        rules = load_profile_match_rules(env.profiles_dir, profile_slug)
        if rules is None or not rules.has_criteria():
            return (
                _make_check(
                    "microphone",
                    "fail",
                    f"expected microphone profile {profile_slug!r} has no match rules in release",
                    remedy="check the batch file's microphone_profile against the release profiles",
                    details={"expected_profile": profile_slug},
                ),
                usb_probe,
            )
        all_rules = load_all_profile_match_rules(env.profiles_dir)
        best_score = max(
            (score_device_against_expected_profile(d, rules, all_rules) for d in devices),
            default=0,
        )
        if best_score == 0:
            return (
                _make_check(
                    "microphone",
                    "fail",
                    f"no connected microphone matches expected profile {profile_slug!r} "
                    f"(found: {', '.join(found_ids)})",
                    remedy=f"connect a {profile_slug} microphone or update the batch profile",
                    details={
                        "expected_profile": profile_slug,
                        "found_devices": found_ids,
                    },
                ),
                usb_probe,
            )
        if best_score < 100:
            name_only_match = True

    active_workspaces = _active_recording_workspaces(env)
    required_segments = max(
        found_count,
        len(active_workspaces) if active_workspaces else 0,
    )
    segments = _find_promoted_segments_since_boot(
        env, allowed_workspaces=active_workspaces, baseline=segment_baseline
    )
    if len(segments) < required_segments:
        # On stations without an RTC battery, an NTP clock step during network wait moves
        # /proc/stat btime forward past already-promoted segments' mtime (L3). Wait bounded
        # for one more segment cycle before failing.
        rec_snaps = _snapshot_recorders(env)
        max_seg_s = max(
            (float(st.get("segment_duration_s") or 10.0) for st in rec_snaps.values()),
            default=10.0,
        )
        desired_seg_wait = min(max_seg_s + 5.0, 20.0)
        seg_wait_start = env.monotonic()
        wait_deadline = seg_wait_start + desired_seg_wait
        if deadline_m is not None:
            wait_deadline = min(wait_deadline, deadline_m)
        while len(segments) < required_segments:
            if stop_flag is not None and stop_flag.requested:
                break
            remaining = wait_deadline - env.monotonic()
            if remaining <= 0:
                break
            env.sleep(min(1.0, remaining))
            active_workspaces = _active_recording_workspaces(env)
            required_segments = max(
                found_count,
                len(active_workspaces) if active_workspaces else 0,
            )
            segments = _find_promoted_segments_since_boot(
                env, allowed_workspaces=active_workspaces, baseline=segment_baseline
            )

    # A microphone plugged in after bench start may need slightly longer than the 15 s bench
    # segment wait for Controller startup + first FLAC promotion. Defer to verify-microphone
    # (while first-boot arming still catches a device that never records) whenever every
    # pre-existing microphone already has a promoted segment.
    late_arrival_deferred = (
        len(segments) < required_segments
        and initial_usb_audio_count is not None
        and found_count > initial_usb_audio_count
        and len(segments) >= initial_usb_audio_count
    )

    if not late_arrival_deferred:
        if not segments:
            return (
                _make_check(
                    "microphone",
                    "fail",
                    "no promoted audio segment found since this boot",
                    remedy=(
                        "check that silvasonic-recorder is running and writing segments to /data"
                    ),
                    details={
                        "expected_count": expected.microphones_expected,
                        "found_count": found_count,
                        "segments_checked": 0,
                    },
                ),
                usb_probe,
            )
        if len(segments) < required_segments:
            return (
                _make_check(
                    "microphone",
                    "fail",
                    f"found promoted audio segments for only {len(segments)} of "
                    f"{required_segments} present recording microphone(s) since this boot",
                    remedy=(
                        "check that every expected Recorder is running and writing "
                        "segments to /data"
                    ),
                    details={
                        "expected_count": expected.microphones_expected,
                        "found_count": found_count,
                        "segments_found": len(segments),
                    },
                ),
                usb_probe,
            )

    clipped_any = False
    analyzed: list[dict[str, Any]] = []
    for seg_path in segments:
        if stop_flag is not None and stop_flag.requested:
            return (
                _make_check(
                    "microphone",
                    "fail",
                    "microphone check interrupted by termination signal",
                    remedy="re-run 'silvasonic-hardware bench' to complete the microphone check",
                ),
                usb_probe,
            )
        decode_timeout = (
            max(5.0, min(30.0, deadline_m - env.monotonic())) if deadline_m is not None else 30.0
        )
        try:
            metrics = _analyze_segment_subprocess(env, seg_path, timeout_s=decode_timeout)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            return (
                _make_check(
                    "microphone",
                    "fail",
                    f"could not decode promoted segment {seg_path.name}: {exc}",
                    remedy="check Recorder output format and release soundfile environment",
                    details={"segment": seg_path.name},
                ),
                usb_probe,
            )
        analyzed.append(
            {
                "segment": seg_path.name,
                "sample_rate": metrics.get("sample_rate"),
                "channels": metrics.get("channels"),
                "samples": metrics.get("samples"),
                "peak": round(float(metrics.get("peak", 0.0)), 4),
                "rms": round(float(metrics.get("rms", 0.0)), 6),
                "clip_ratio": round(float(metrics.get("clip_ratio", 0.0)), 6),
            }
        )
        if (
            metrics.get("all_identical") is True
            or metrics.get("any_channel_identical") is True
            or int(metrics.get("samples", 0)) == 0
        ):
            return (
                _make_check(
                    "microphone",
                    "fail",
                    f"promoted segment {seg_path.name} contains identical samples "
                    "(silent or stuck ADC channel)",
                    remedy="check the microphone capsule, cable, and mute switch",
                    details={"segments": analyzed},
                ),
                usb_probe,
            )
        peak = float(metrics.get("peak", 0.0))
        clip_ratio = float(metrics.get("clip_ratio", 0.0))
        if peak >= CLIP_PEAK_THRESHOLD and clip_ratio >= CLIP_RATIO_THRESHOLD:
            clipped_any = True

    if late_arrival_deferred or alsa_late_arrival_deferred:
        missing_cnt = max(1, expected.microphones_expected - len(segments))
        return (
            _make_check(
                "microphone",
                "warn",
                "microphone arrived late during bench; verification deferred",
                remedy="connect the microphone; recording starts by itself",
                details={
                    "code": "microphone_missing",
                    "expected_count": expected.microphones_expected,
                    "found_count": len(segments),
                    "missing_count": missing_cnt,
                    "deferred_late_arrival": True,
                },
            ),
            usb_probe,
        )

    if missing_count > 0:
        extra_warnings: list[str] = []
        remedies: list[str] = ["connect the microphone; recording starts by itself"]
        if name_only_match:
            extra_warnings.append(
                f"matched profile {profile_slug!r} by ALSA name only "
                f"(found: {', '.join(found_ids)})"
            )
            remedies.append("verify the microphone USB IDs against the profile match rules")
        if clipped_any:
            extra_warnings.append("promoted segment is clipped")
            remedies.append("check microphone gain, placement, or loud bench noise")
        summary = (
            f"missing ({found_count} of {expected.microphones_expected} connected); "
            f"{found_count} present device(s) verified"
        )
        if extra_warnings:
            summary += f"; {'; '.join(extra_warnings)}"
        details_partial: dict[str, Any] = {
            "code": "microphone_missing",
            "expected_count": expected.microphones_expected,
            "found_count": found_count,
            "missing_count": missing_count,
            "expected_profile": profile_slug,
            "found_devices": found_ids,
            "segments": analyzed,
        }
        if extra_warnings:
            details_partial["extra_warnings"] = extra_warnings
        return (
            _make_check(
                "microphone",
                "warn",
                summary,
                remedy="; ".join(remedies),
                details=details_partial,
            ),
            usb_probe,
        )

    if name_only_match or clipped_any:
        warn_parts: list[str] = []
        remedies: list[str] = []
        if name_only_match:
            warn_parts.append(
                f"matched profile {profile_slug!r} by ALSA name only "
                f"(found: {', '.join(found_ids)})"
            )
            remedies.append("verify the microphone USB IDs against the profile match rules")
        if clipped_any:
            warn_parts.append("promoted segment is clipped")
            remedies.append("check microphone gain, placement, or loud bench noise")
        return (
            _make_check(
                "microphone",
                "warn",
                f"{len(devices)} capture device(s) verified; {'; '.join(warn_parts)}",
                remedy="; ".join(remedies),
                details={
                    "expected_count": expected.microphones_expected,
                    "expected_profile": profile_slug,
                    "found_devices": found_ids,
                    "segments": analyzed,
                },
            ),
            usb_probe,
        )

    return (
        _make_check(
            "microphone",
            "ok",
            f"{len(devices)} capture device(s) verified; signal present and unclipped",
            details={
                "expected_count": expected.microphones_expected,
                "expected_profile": profile_slug,
                "segments": analyzed,
            },
        ),
        usb_probe,
    )


def check_duplicate_medium(
    env: HardwareEnvironment,
    inventory: dict[str, Any],
) -> dict[str, Any]:
    """Fail if a second medium carries Silvasonic partition labels, naming both (R2)."""
    all_media = collect_silvasonic_media_labels(env)
    if len(all_media) <= 1:
        boot_dev = (inventory.get("boot_medium") or {}).get("device")
        return _make_check(
            "duplicate_medium",
            "ok",
            "no second Silvasonic medium detected",
            details={"media": sorted(all_media.keys()) or ([boot_dev] if boot_dev else [])},
        )

    label_to_disks: dict[str, list[str]] = {}
    for disk, labels in all_media.items():
        for lbl in labels:
            label_to_disks.setdefault(lbl, []).append(disk)
    shared = sorted(lbl for lbl, disks in label_to_disks.items() if len(disks) > 1)
    media_names = sorted(all_media.keys())
    label_desc = ", ".join(shared) if shared else "Silvasonic"
    return _make_check(
        "duplicate_medium",
        "fail",
        f"duplicate Silvasonic partition labels ({label_desc}) found on {', '.join(media_names)}",
        remedy="remove the second Silvasonic medium before booting the station",
        details={"media": media_names, "shared_labels": shared},
    )


def _read_recorder_timing_config(env: HardwareEnvironment, instance_id: str) -> tuple[float, float]:
    """Read ``(segment_duration_s, heartbeat_interval_s)`` for ``instance_id`` (defaults 10/10)."""
    cfg_path = env.data_dir / "silvasonic" / "config" / "recorder" / f"{instance_id}.json"
    seg_s = 10.0
    hb_s = 10.0
    try:
        doc = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return seg_s, hb_s
    if not isinstance(doc, dict):
        return seg_s, hb_s
    stream = doc.get("stream")
    if isinstance(stream, dict):
        raw_seg = stream.get("segment_duration_s")
        if isinstance(raw_seg, (int, float)) and not isinstance(raw_seg, bool) and raw_seg > 0:
            seg_s = float(raw_seg)
    raw_hb = doc.get("heartbeat_interval_s")
    if isinstance(raw_hb, (int, float)) and not isinstance(raw_hb, bool) and raw_hb > 0:
        hb_s = float(raw_hb)
    return seg_s, hb_s


def _snapshot_recorders(env: HardwareEnvironment) -> dict[str, dict[str, Any]]:
    """Read current Recorder runtime status files without touching audio hardware."""
    out: dict[str, dict[str, Any]] = {}
    if not env.recorder_run_dir.is_dir():
        return out
    with contextlib.suppress(OSError):
        for inst_dir in sorted(env.recorder_run_dir.iterdir()):
            status_path = inst_dir / "status.json"
            if not status_path.is_file():
                continue
            try:
                doc = json.loads(status_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(doc, dict):
                continue
            rec = doc.get("recorder")
            if not isinstance(rec, dict):
                continue
            raw_ts = doc.get("timestamp")
            ts_val = (
                float(raw_ts)
                if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool)
                else None
            )
            seg_s, hb_s = _read_recorder_timing_config(env, inst_dir.name)
            out[inst_dir.name] = {
                "state": rec.get("state"),
                "start_count": int(rec.get("start_count") or 0),
                "frames_dropped": int(rec.get("frames_dropped") or 0),
                "segments_promoted": int(rec.get("segments_promoted") or 0),
                "timestamp": ts_val,
                "segment_duration_s": seg_s,
                "heartbeat_interval_s": hb_s,
            }
    return out


def _wait_for_fresh_recorder_snapshots(
    env: HardwareEnvironment,
    before: dict[str, dict[str, Any]],
    *,
    active_end_wall_s: float,
    stop_flag: StopFlag | None = None,
    deadline_m: float | None = None,
) -> dict[str, dict[str, Any]]:
    """Wait bounded for every active Recorder's ``status.json`` to refresh past bench end (M2)."""
    active_before = {inst: st for inst, st in before.items() if st.get("state") == "recording"}
    if not active_before:
        return _snapshot_recorders(env)
    max_hb = max(float(st.get("heartbeat_interval_s") or 10.0) for st in active_before.values())
    wait_s = min(max_hb + 5.0, 20.0)
    deadline = env.monotonic() + wait_s
    if deadline_m is not None:
        deadline = min(deadline, deadline_m)
    while True:
        snap = _snapshot_recorders(env)
        all_fresh = True
        for inst in active_before:
            cur = snap.get(inst)
            if cur is None or cur.get("state") != "recording":
                continue
            cur_ts = cur.get("timestamp")
            if not isinstance(cur_ts, (int, float)) or float(cur_ts) < active_end_wall_s - 0.5:
                all_fresh = False
                break
        if all_fresh:
            return snap
        if stop_flag is not None and stop_flag.requested:
            return snap
        remaining = deadline - env.monotonic()
        if remaining <= 0:
            return snap
        env.sleep(min(1.0, remaining))


def check_recording_continuity(
    before: dict[str, dict[str, Any]],
    after: dict[str, dict[str, Any]],
    *,
    expected: HardwareExpected,
    elapsed_s: float = 0.0,
    active_end_wall_s: float | None = None,
    all_microphones_missing: bool = False,
    microphone_arrived_during_bench: bool = False,
) -> dict[str, Any]:
    """Fail if any recording Recorder dropped frames, stalled, restarted, or went stale (D5, M2)."""
    active_before = {inst: st for inst, st in before.items() if st.get("state") == "recording"}
    if not active_before:
        if expected.microphones_expected == 0:
            return _make_check(
                "recording",
                "skipped",
                "no active Recorders before bench (microphones_expected=0)",
            )
        if all_microphones_missing:
            return _make_check(
                "recording",
                "skipped",
                "no active Recorders before bench (all expected microphones missing)",
                details={"code": "microphone_missing"},
            )
        if microphone_arrived_during_bench:
            return _make_check(
                "recording",
                "skipped",
                "no active Recorders before bench (microphone arrived during bench)",
            )
        return _make_check(
            "recording",
            "warn",
            "no Recorder status snapshot available before bench",
            remedy="verify silvasonic-recorder status files under /run/silvasonic",
        )

    issues: list[str] = []
    checked_labels: list[str] = []
    for idx, (inst, b) in enumerate(sorted(active_before.items()), start=1):
        label = sanitize_recorder_instance_id(inst, index=idx)
        checked_labels.append(label)
        a = after.get(inst)
        if a is None:
            issues.append(f"{label}: status disappeared during bench")
            continue
        if a.get("state") != "recording":
            issues.append(f"{label}: left recording state ({a.get('state')!r})")
        if active_end_wall_s is not None:
            a_ts = a.get("timestamp")
            if not isinstance(a_ts, (int, float)) or float(a_ts) < active_end_wall_s - 0.5:
                issues.append(f"{label}: status stale after bench (no fresh heartbeat)")
        if int(a["start_count"]) > int(b["start_count"]):
            issues.append(f"{label}: restarted during bench")
        dropped_delta = int(a["frames_dropped"]) - int(b["frames_dropped"])
        if dropped_delta > 0:
            issues.append(f"{label}: dropped {dropped_delta} audio frame(s) during bench")
        promoted_delta = int(a["segments_promoted"]) - int(b["segments_promoted"])
        if promoted_delta < 0:
            issues.append(f"{label}: segments_promoted decreased during bench")
        else:
            seg_dur = float(b.get("segment_duration_s") or 10.0)
            if seg_dur > 0 and elapsed_s >= 2.0 * seg_dur:
                min_new = max(1, int(elapsed_s // seg_dur) - 1)
                if promoted_delta < min_new:
                    issues.append(
                        f"{label}: promoted only {promoted_delta} segment(s) during "
                        f"{elapsed_s:.0f} s bench (expected >= {min_new})"
                    )

    if issues:
        return _make_check(
            "recording",
            "fail",
            "recording disturbed during bench: " + "; ".join(issues),
            remedy="check medium write speed, power supply, and USB bandwidth",
            details={"issues": issues},
        )

    return _make_check(
        "recording",
        "ok",
        f"{len(active_before)} Recorder(s) ran without lost frames or interruption during bench",
        details={"recorders_checked": checked_labels},
    )


def run_bench(
    env: HardwareEnvironment,
    expected: HardwareExpected,
    *,
    output_path: Path | None = DEFAULT_BENCH_OUTPUT_PATH,
    install_signal_handlers: bool = False,
    expected_source: str = "defaults",
) -> dict[str, Any]:
    """Run all active R2 + D5 bench checks and write ``hardware-check.json`` (mode ``0644``)."""
    lock_cm = (
        _acquire_hardware_check_lock(
            output_path,
            blocking=True,
            timeout_s=BENCH_LOCK_WAIT_MAX_SECONDS,
            monotonic=env.monotonic,
            sleep=env.sleep,
        )
        if output_path is not None
        else contextlib.nullcontext()
    )
    with lock_cm:
        return _run_bench_unlocked(
            env,
            expected,
            output_path=output_path,
            install_signal_handlers=install_signal_handlers,
            expected_source=expected_source,
        )


def _run_bench_unlocked(
    env: HardwareEnvironment,
    expected: HardwareExpected,
    *,
    output_path: Path | None = DEFAULT_BENCH_OUTPUT_PATH,
    install_signal_handlers: bool = False,
    expected_source: str = "defaults",
) -> dict[str, Any]:
    """Inner implementation of :func:`run_bench` called under the writer lock."""
    stop = StopFlag()
    prev_handlers: dict[signal.Signals, Any] = {}
    if install_signal_handlers:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with contextlib.suppress(OSError, ValueError):
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, stop.handle_signal)

    start_m = env.monotonic()
    active_used_s = 0.0

    def _active_deadline() -> float:
        return env.monotonic() + max(0.0, ACTIVE_CHECKS_BUDGET_SECONDS - active_used_s)

    def _sample_throttled(acc: list[int]) -> None:
        raw = read_throttled_raw(env)
        if raw is not None:
            acc.append(raw)

    try:
        inventory = collect_inventory(env)
        initial_usb_probe = probe_usb_audio(env.sys_root)
        initial_usb_audio_count = (
            initial_usb_probe.audio_device_count if initial_usb_probe.readable else None
        )
        # A manual bench applies the segment baseline when the stored result is missing or a
        # baseline with another USB count exists (first boot with neither behaves unchanged).
        prior_mic_check: dict[str, Any] | None = None
        if output_path is not None:
            try:
                prior_doc = read_hardware_check(output_path)
            except HardwareCheckReadError:
                prior_doc = None
            if prior_doc is not None:
                found_prior = _find_microphone_check(prior_doc)
                if found_prior is not None:
                    prior_mic_check = found_prior[1]
        prior_is_missing = prior_mic_check is not None and _is_microphone_missing_check(
            prior_mic_check
        )
        existing_baseline = _read_mic_verify_baseline(env)
        recorders_before = _snapshot_recorders(env)
        any_recorder_failed = any(st.get("state") == "failed" for st in recorders_before.values())
        bench_baseline: _MicVerifyBaseline | None = None
        effective_initial_usb = initial_usb_audio_count
        if prior_is_missing or (
            existing_baseline is not None
            and initial_usb_audio_count is not None
            and existing_baseline.usb_audio_count != initial_usb_audio_count
        ):
            if existing_baseline is not None:
                bench_baseline = existing_baseline
            elif initial_usb_audio_count is not None:
                bench_baseline = _capture_mic_verify_baseline(
                    env, usb_audio_count=initial_usb_audio_count
                )
            # Defer an arrived device without a newer segment only while the replug is recent
            # (USB count differs from baseline, no baseline existed yet, or the baseline is
            # younger than BENCH_BASELINE_REPLUG_GRACE_SECONDS and not already deferred) and
            # never when a Recorder is failed.
            baseline_differs = (
                existing_baseline is None
                or initial_usb_audio_count is None
                or existing_baseline.usb_audio_count != initial_usb_audio_count
            )
            baseline_young = False
            if (
                not baseline_differs
                and existing_baseline is not None
                and existing_baseline.written_at is not None
            ):
                age_s = (env.now_utc() - existing_baseline.written_at).total_seconds()
                baseline_young = 0.0 <= age_s < BENCH_BASELINE_REPLUG_GRACE_SECONDS
            already_deferred = prior_mic_check is not None and _is_deferred_late_arrival(
                prior_mic_check
            )
            if not any_recorder_failed and (
                baseline_differs or (baseline_young and not already_deferred)
            ):
                usb_candidates = [c for c in (effective_initial_usb,) if c is not None]
                if prior_is_missing and prior_mic_check is not None:
                    usb_candidates.append(_recorded_missing_found_count(prior_mic_check))
                if existing_baseline is not None:
                    usb_candidates.append(existing_baseline.usb_audio_count)
                if usb_candidates:
                    effective_initial_usb = min(usb_candidates)
        observed_throttled: list[int] = []
        _sample_throttled(observed_throttled)
        active_start_m = env.monotonic()

        checks: list[dict[str, Any]] = [
            check_bootloader(inventory),
            check_duplicate_medium(env, inventory),
        ]

        t0 = env.monotonic()
        checks.append(check_memory(env, inventory, expected, stop_flag=stop))
        active_used_s += max(0.0, env.monotonic() - t0)

        t0 = env.monotonic()
        checks.append(
            check_fan(
                env,
                expected,
                stop_flag=stop,
                observed_throttled_out=observed_throttled,
            )
        )
        active_used_s += max(0.0, env.monotonic() - t0)

        t0 = env.monotonic()
        checks.append(
            check_medium(
                env,
                inventory,
                expected,
                stop_flag=stop,
                deadline_m=_active_deadline(),
            )
        )
        active_used_s += max(0.0, env.monotonic() - t0)
        _sample_throttled(observed_throttled)

        t0 = env.monotonic()
        checks.append(
            check_thermal(
                env,
                stop_flag=stop,
                deadline_m=_active_deadline(),
                observed_throttled_out=observed_throttled,
            )
        )
        active_used_s += max(0.0, env.monotonic() - t0)

        observed_union: int | None = None
        if observed_throttled:
            observed_union = 0
            for val in observed_throttled:
                observed_union |= val
        checks.append(
            check_power(
                collect_inventory(env),
                expected,
                observed_throttled_raw=observed_union,
            )
        )

        # Network wait has its own separate 90 s budget (R2), outside the 150 s active budget.
        checks.append(check_network(env, expected, stop_flag=stop))

        t0 = env.monotonic()
        # Take a fresh ALSA audio device list right before check_microphone so a microphone
        # plugged in during earlier checks is never mixed with an old device list.
        fresh_audio = read_audio_devices(env)
        mic_inventory = {**inventory, "audio_devices": fresh_audio}
        mic_check = check_microphone(
            env,
            mic_inventory,
            expected,
            stop_flag=stop,
            deadline_m=_active_deadline(),
            initial_usb_audio_count=effective_initial_usb,
            segment_baseline=bench_baseline,
        )
        inventory["audio_devices"] = read_audio_devices(env)
        checks.append(mic_check)
        active_used_s += max(0.0, env.monotonic() - t0)

        raw_mic_details = mic_check.get("details")
        mic_details: dict[str, Any] = raw_mic_details if isinstance(raw_mic_details, dict) else {}
        all_mics_missing = (
            mic_check.get("status") == "warn"
            and mic_details.get("code") == "microphone_missing"
            and mic_details.get("found_count") == 0
        )
        mic_arrived_during_bench = initial_usb_audio_count == 0 and not recorders_before

        active_elapsed_s = max(0.0, env.monotonic() - active_start_m)
        active_end_wall_s = env.now_utc().timestamp()
        recorders_after = _wait_for_fresh_recorder_snapshots(
            env,
            recorders_before,
            active_end_wall_s=active_end_wall_s,
            stop_flag=stop,
            deadline_m=_active_deadline(),
        )
        checks.append(
            check_recording_continuity(
                recorders_before,
                recorders_after,
                expected=expected,
                elapsed_s=active_elapsed_s,
                active_end_wall_s=active_end_wall_s,
                all_microphones_missing=all_mics_missing,
                microphone_arrived_during_bench=mic_arrived_during_bench,
            )
        )
    finally:
        for sig, prev in prev_handlers.items():
            with contextlib.suppress(OSError, ValueError):
                signal.signal(sig, prev)

    overall = _overall_from_checks(checks)

    result: dict[str, Any] = {
        "schema_version": HARDWARE_SCHEMA_VERSION,
        "checked_at": utc_now_iso(env.now_utc()),
        "duration_s": round(max(0.0, env.monotonic() - start_m), 2),
        "overall": overall,
        "expected_source": expected_source,
        "expected": expected.to_dict(),
        "checks": checks,
        "inventory": inventory,
    }
    if output_path is not None:
        write_json_atomic_0644(output_path, result)
        # R8: refresh runtime status.json immediately when durable bench result changes.
        with contextlib.suppress(OSError):
            run_inventory(env, output_path=env.run_dir / "status.json")
        # Start delayed verification timer before capturing the baseline so an interruption
        # cannot leave the timer stopped while the durable check says missing.
        if _is_microphone_missing_check(mic_check):
            env.cmd_runner(["systemctl", "start", "--no-block", MIC_VERIFY_TIMER_UNIT])
            end_usb = probe_usb_audio(env.sys_root)
            if (
                end_usb.readable
                and end_usb.audio_device_count is not None
                and (
                    existing_baseline is None
                    or existing_baseline.usb_audio_count != end_usb.audio_device_count
                )
            ):
                _write_mic_verify_baseline(
                    env,
                    _capture_mic_verify_baseline(env, usb_audio_count=end_usb.audio_device_count),
                )
        else:
            _remove_mic_verify_baseline(env)
    return result


def _stop_timer_if_still_non_missing(
    env: HardwareEnvironment,
    hardware_check_path: Path,
) -> dict[str, Any]:
    """Stop the mic-verify timer under the writer lock only if a fresh read stays non-missing."""
    try:
        lock_cm = _acquire_hardware_check_lock(hardware_check_path, blocking=False)
        with lock_cm:
            try:
                fresh_doc = read_hardware_check(hardware_check_path)
            except HardwareCheckReadError as exc:
                if not _provisioned_mark_exists(env):
                    env.cmd_runner(["systemctl", "stop", MIC_VERIFY_TIMER_UNIT])
                return {"action": "unreadable", "detail": str(exc)}
            if fresh_doc is None:
                if not _provisioned_mark_exists(env):
                    env.cmd_runner(["systemctl", "stop", MIC_VERIFY_TIMER_UNIT])
                return {"action": "no_hardware_check"}
            fresh_exp_raw = fresh_doc.get("expected")
            fresh_expected = (
                HardwareExpected.from_expected_dict(fresh_exp_raw)
                if isinstance(fresh_exp_raw, dict)
                else HardwareExpected()
            )
            fresh_mic = _find_microphone_check(fresh_doc)
            if (
                fresh_expected.microphones_expected > 0
                and fresh_mic is not None
                and _is_microphone_missing_check(fresh_mic[1])
            ):
                return {
                    "action": "waiting",
                    "expected_count": fresh_expected.microphones_expected,
                }
            env.cmd_runner(["systemctl", "stop", MIC_VERIFY_TIMER_UNIT])
            return {"action": "not_missing"}
    except _HardwareCheckLockBusyError:
        return {"action": "lock_busy"}
    except OSError as exc:
        return {"action": "lock_error", "detail": str(exc)}


def verify_microphone(
    env: HardwareEnvironment,
    *,
    hardware_check_path: Path = DEFAULT_BENCH_OUTPUT_PATH,
    install_signal_handlers: bool = False,
) -> dict[str, Any]:
    """Delayed R5 microphone proof: cheap check while missing, single mic check on arrival.

    Never touches A/B slots or ``provisioned.json``, never decodes audio or invokes the
    release Python while no Recorder has promoted a segment, serializes with manual
    ``silvasonic-hardware bench`` via an advisory ``flock``, rewrites only the
    ``microphone`` check and ``overall`` atomically, refreshes ``status.json``, and
    stops ``silvasonic-hardware-mic-verify.timer`` once a non-missing verdict is recorded.
    """
    try:
        doc = read_hardware_check(hardware_check_path)
    except HardwareCheckReadError as exc:
        if not _provisioned_mark_exists(env):
            env.cmd_runner(["systemctl", "stop", MIC_VERIFY_TIMER_UNIT])
        return {"action": "unreadable", "detail": str(exc)}
    if doc is None:
        if not _provisioned_mark_exists(env):
            env.cmd_runner(["systemctl", "stop", MIC_VERIFY_TIMER_UNIT])
        return {"action": "no_hardware_check"}

    exp_raw = doc.get("expected")
    expected = (
        HardwareExpected.from_expected_dict(exp_raw)
        if isinstance(exp_raw, dict)
        else HardwareExpected()
    )

    found_mic = _find_microphone_check(doc)
    if found_mic is None or not _is_microphone_missing_check(found_mic[1]):
        # Any non-missing verdict (ok, warn, or fail) returns to missing iff USB sysfs is readable
        # and fewer audio-class USB devices are present than both the recorded count and expected.
        if found_mic is not None and expected.microphones_expected > 0:
            recorded_cnt = _recorded_usb_audio_count(
                found_mic[1], expected_count=expected.microphones_expected
            )
            if recorded_cnt is not None:
                usb_probe = probe_usb_audio(env.sys_root)
                if (
                    usb_probe.readable
                    and usb_probe.audio_device_count is not None
                    and usb_probe.audio_device_count < recorded_cnt
                    and usb_probe.audio_device_count < expected.microphones_expected
                ):
                    try:
                        lock_cm = _acquire_hardware_check_lock(hardware_check_path, blocking=False)
                        with lock_cm:
                            fresh_doc = read_hardware_check(hardware_check_path)
                            if fresh_doc is None:
                                if not _provisioned_mark_exists(env):
                                    env.cmd_runner(["systemctl", "stop", MIC_VERIFY_TIMER_UNIT])
                                return {"action": "no_hardware_check"}
                            fresh_mic = _find_microphone_check(fresh_doc)
                            if fresh_mic is None or _is_microphone_missing_check(fresh_mic[1]):
                                return {"action": "not_missing"}
                            fresh_exp_raw = fresh_doc.get("expected")
                            fresh_expected = (
                                HardwareExpected.from_expected_dict(fresh_exp_raw)
                                if isinstance(fresh_exp_raw, dict)
                                else expected
                            )
                            fresh_recorded = _recorded_usb_audio_count(
                                fresh_mic[1], expected_count=fresh_expected.microphones_expected
                            )
                            fresh_usb = probe_usb_audio(env.sys_root)
                            if (
                                fresh_recorded is None
                                or not fresh_usb.readable
                                or fresh_usb.audio_device_count is None
                                or fresh_usb.audio_device_count >= fresh_recorded
                                or fresh_usb.audio_device_count
                                >= fresh_expected.microphones_expected
                            ):
                                env.cmd_runner(["systemctl", "stop", MIC_VERIFY_TIMER_UNIT])
                                return {"action": "not_missing"}
                            found_cnt = fresh_usb.audio_device_count
                            missing_cnt = fresh_expected.microphones_expected - found_cnt
                            # After a fail with >1 devices, we do not know which one was unplugged;
                            # set found_count=0 so remaining devices are re-verified next tick.
                            verified_remaining = (
                                0 if fresh_mic[1].get("status") == "fail" else found_cnt
                            )
                            missing_check = _make_check(
                                "microphone",
                                "warn",
                                f"missing ({found_cnt} of "
                                f"{fresh_expected.microphones_expected} connected)",
                                remedy="connect the microphone; recording starts by itself",
                                details={
                                    "code": "microphone_missing",
                                    "expected_count": fresh_expected.microphones_expected,
                                    "found_count": verified_remaining,
                                    "missing_count": missing_cnt,
                                    "usb_audio_count": found_cnt,
                                },
                            )
                            updated_checks = list(fresh_doc["checks"])
                            updated_checks[fresh_mic[0]] = missing_check
                            updated_doc = dict(fresh_doc)
                            updated_doc["checks"] = updated_checks
                            updated_doc["overall"] = _overall_from_checks(updated_checks)
                            if not _hardware_check_file_exists(hardware_check_path):
                                return {"action": "no_hardware_check"}
                            write_json_atomic_0644(hardware_check_path, updated_doc)
                            # Start the timer before capturing the baseline so an interruption or
                            # OOM during baseline scan cannot leave the timer stopped.
                            env.cmd_runner(
                                ["systemctl", "start", "--no-block", MIC_VERIFY_TIMER_UNIT]
                            )
                            _write_mic_verify_baseline(
                                env, _capture_mic_verify_baseline(env, usb_audio_count=found_cnt)
                            )
                            with contextlib.suppress(OSError):
                                run_inventory(env, output_path=env.run_dir / "status.json")
                            return {
                                "action": "reset_to_missing",
                                "overall": updated_doc["overall"],
                                "check": missing_check,
                            }
                    except _HardwareCheckLockBusyError:
                        # The timer may be stopped while a manual bench holds the lock; start it
                        # so the next tick evaluates the unplug once the lock clears.
                        env.cmd_runner(["systemctl", "start", "--no-block", MIC_VERIFY_TIMER_UNIT])
                        return {"action": "lock_busy"}
        return _stop_timer_if_still_non_missing(env, hardware_check_path)

    if expected.microphones_expected <= 0:
        return _stop_timer_if_still_non_missing(env, hardware_check_path)

    # R8: keep /run/silvasonic-hardware/status.json current whenever mic presence changes.
    _refresh_runtime_inventory_if_mic_changed(env)

    # If a partially verified microphone (e.g. 1 of 2 connected) was unplugged while another is
    # still missing, lower recorded found_count so its replacement is proved.
    recorded_checked = _recorded_missing_found_count(found_mic[1])
    usb_probe = probe_usb_audio(env.sys_root)
    if (
        recorded_checked > 0
        and usb_probe.readable
        and usb_probe.audio_device_count is not None
        and usb_probe.audio_device_count < recorded_checked
    ):
        try:
            lock_cm = _acquire_hardware_check_lock(hardware_check_path, blocking=False)
            with lock_cm:
                fresh_doc = read_hardware_check(hardware_check_path)
                if fresh_doc is None:
                    if not _provisioned_mark_exists(env):
                        env.cmd_runner(["systemctl", "stop", MIC_VERIFY_TIMER_UNIT])
                    return {"action": "no_hardware_check"}
                fresh_mic = _find_microphone_check(fresh_doc)
                if fresh_mic is None or not _is_microphone_missing_check(fresh_mic[1]):
                    env.cmd_runner(["systemctl", "stop", MIC_VERIFY_TIMER_UNIT])
                    return {"action": "not_missing"}
                fresh_exp_raw = fresh_doc.get("expected")
                fresh_expected = (
                    HardwareExpected.from_expected_dict(fresh_exp_raw)
                    if isinstance(fresh_exp_raw, dict)
                    else expected
                )
                fresh_checked = _recorded_missing_found_count(fresh_mic[1])
                fresh_usb = probe_usb_audio(env.sys_root)
                if (
                    fresh_usb.readable
                    and fresh_usb.audio_device_count is not None
                    and fresh_usb.audio_device_count < fresh_checked
                ):
                    found_cnt = fresh_usb.audio_device_count
                    missing_cnt = max(1, fresh_expected.microphones_expected - found_cnt)
                    missing_check = _make_check(
                        "microphone",
                        "warn",
                        f"missing ({found_cnt} of {fresh_expected.microphones_expected} connected)",
                        remedy="connect the microphone; recording starts by itself",
                        details={
                            "code": "microphone_missing",
                            "expected_count": fresh_expected.microphones_expected,
                            "found_count": found_cnt,
                            "missing_count": missing_cnt,
                            "usb_audio_count": found_cnt,
                        },
                    )
                    updated_checks = list(fresh_doc["checks"])
                    updated_checks[fresh_mic[0]] = missing_check
                    updated_doc = dict(fresh_doc)
                    updated_doc["checks"] = updated_checks
                    updated_doc["overall"] = _overall_from_checks(updated_checks)
                    if not _hardware_check_file_exists(hardware_check_path):
                        return {"action": "no_hardware_check"}
                    write_json_atomic_0644(hardware_check_path, updated_doc)
                    _write_mic_verify_baseline(
                        env, _capture_mic_verify_baseline(env, usb_audio_count=found_cnt)
                    )
                    with contextlib.suppress(OSError):
                        run_inventory(env, output_path=env.run_dir / "status.json")
                    return {
                        "action": "reset_to_missing",
                        "overall": updated_doc["overall"],
                        "check": missing_check,
                    }
        except _HardwareCheckLockBusyError:
            return {"action": "lock_busy"}

    # Compare live USB audio count against the runtime segment baseline. Missing/malformed file
    # or another USB count writes a fresh baseline and judges nothing in this run so every
    # arrival and removal requires a genuinely newer segment.
    baseline: _MicVerifyBaseline | None = None
    if usb_probe.readable and usb_probe.audio_device_count is not None:
        baseline = _read_mic_verify_baseline(env)
        if baseline is None or baseline.usb_audio_count != usb_probe.audio_device_count:
            _write_mic_verify_baseline(
                env,
                _capture_mic_verify_baseline(env, usb_audio_count=usb_probe.audio_device_count),
            )
            return {
                "action": "waiting",
                "expected_count": expected.microphones_expected,
                "recording_ready": 0,
            }

    # R5 cheap check: inspect Recorder runtime status JSON first, skipping any segment walk
    # whenever the number of recording Recorders alone cannot exceed already-verified devices.
    snaps = _snapshot_recorders(env)
    recording_snaps = [(inst, st) for inst, st in snaps.items() if st.get("state") == "recording"]
    has_active_deferral = _pending_arrival_attempts(found_mic[1]) > 0
    if not recording_snaps or (
        not has_active_deferral
        and len(recording_snaps) <= recorded_checked
        and len(recording_snaps) < expected.microphones_expected
    ):
        return {
            "action": "waiting",
            "expected_count": expected.microphones_expected,
            "recording_ready": 0 if not recording_snaps else len(recording_snaps),
        }

    btime = _read_boot_btime(env)
    ready_count = 0
    for inst, st in recording_snaps:
        if baseline is not None:
            ws_name = _read_recorder_workspace_name(env, inst)
            if _workspace_has_segment_after_baseline(env, ws_name, baseline=baseline, btime=btime):
                ready_count += 1
        elif int(st.get("segments_promoted") or 0) >= 1:
            ready_count += 1
    if ready_count == 0 or (
        not has_active_deferral
        and ready_count <= recorded_checked
        and ready_count < expected.microphones_expected
    ):
        return {
            "action": "waiting",
            "expected_count": expected.microphones_expected,
            "recording_ready": ready_count,
        }

    # Acquire non-blocking lock so we never race with or overwrite a manual `bench` run.
    try:
        lock_cm = _acquire_hardware_check_lock(hardware_check_path, blocking=False)
        with lock_cm:
            # Re-read under lock in case a concurrent manual bench just finished.
            fresh_doc = read_hardware_check(hardware_check_path)
            if fresh_doc is None:
                if not _provisioned_mark_exists(env):
                    env.cmd_runner(["systemctl", "stop", MIC_VERIFY_TIMER_UNIT])
                return {"action": "no_hardware_check"}
            fresh_mic = _find_microphone_check(fresh_doc)
            if fresh_mic is None or not _is_microphone_missing_check(fresh_mic[1]):
                env.cmd_runner(["systemctl", "stop", MIC_VERIFY_TIMER_UNIT])
                return {"action": "not_missing"}

            fresh_exp_raw = fresh_doc.get("expected")
            fresh_expected = (
                HardwareExpected.from_expected_dict(fresh_exp_raw)
                if isinstance(fresh_exp_raw, dict)
                else expected
            )
            fresh_checked = _recorded_missing_found_count(fresh_mic[1])
            prior_defer_attempts = _pending_arrival_attempts(fresh_mic[1])
            allow_defer = prior_defer_attempts < MIC_VERIFY_MAX_DEFER_ATTEMPTS

            stop = StopFlag()
            prev_handlers: dict[signal.Signals, Any] = {}
            if install_signal_handlers:
                for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                    with contextlib.suppress(OSError, ValueError):
                        prev_handlers[sig] = signal.getsignal(sig)
                        signal.signal(sig, stop.handle_signal)
            try:
                inv = collect_inventory(env)
                new_mic = check_microphone(
                    env,
                    inv,
                    fresh_expected,
                    stop_flag=stop,
                    deadline_m=env.monotonic() + MIC_VERIFY_BUDGET_SECONDS,
                    initial_usb_audio_count=fresh_checked if allow_defer else None,
                    defer_unready_arrival=allow_defer,
                    segment_baseline=baseline,
                )
            finally:
                for sig, prev in prev_handlers.items():
                    with contextlib.suppress(OSError, ValueError):
                        signal.signal(sig, prev)

            # Never persist a false failure caused by shutdown/SIGTERM interruption.
            if stop.requested:
                return {"action": "interrupted"}

            # Never resurrect a document that was removed while decoding was in flight.
            if not _hardware_check_file_exists(hardware_check_path):
                return {"action": "no_hardware_check"}

            if _is_microphone_missing_check(new_mic):
                if _is_deferred_late_arrival(new_mic):
                    new_details = new_mic.get("details")
                    if isinstance(new_details, dict):
                        new_details["pending_arrival_attempts"] = prior_defer_attempts + 1
                if new_mic == fresh_mic[1]:
                    _refresh_runtime_inventory_if_mic_changed(env)
                    return {
                        "action": "waiting",
                        "expected_count": fresh_expected.microphones_expected,
                        "recording_ready": ready_count,
                    }
                updated_checks = list(fresh_doc["checks"])
                updated_checks[fresh_mic[0]] = new_mic
                updated_doc = dict(fresh_doc)
                updated_doc["checks"] = updated_checks
                updated_doc["overall"] = _overall_from_checks(updated_checks)
                write_json_atomic_0644(hardware_check_path, updated_doc)
                with contextlib.suppress(OSError):
                    run_inventory(env, output_path=env.run_dir / "status.json")
                return {
                    "action": "verified_partial",
                    "microphone_status": new_mic["status"],
                    "overall": updated_doc["overall"],
                    "check": new_mic,
                }

            updated_checks = list(fresh_doc["checks"])
            updated_checks[fresh_mic[0]] = new_mic
            updated_doc = dict(fresh_doc)
            updated_doc["checks"] = updated_checks
            updated_doc["overall"] = _overall_from_checks(updated_checks)
            write_json_atomic_0644(hardware_check_path, updated_doc)
            _remove_mic_verify_baseline(env)

            with contextlib.suppress(OSError):
                run_inventory(env, output_path=env.run_dir / "status.json")
            env.cmd_runner(["systemctl", "stop", MIC_VERIFY_TIMER_UNIT])
            return {
                "action": "verified",
                "microphone_status": new_mic["status"],
                "overall": updated_doc["overall"],
                "check": new_mic,
            }
    except _HardwareCheckLockBusyError:
        return {"action": "lock_busy"}


def _hardware_check_file_exists(path: Path) -> bool:
    """Return True iff ``path`` currently exists as a regular file (not a symlink)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode)


def read_hardware_check(path: Path) -> dict[str, Any] | None:
    """Read and validate ``hardware-check.json`` (tolerant of unknown v1 keys), or ``None``."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise HardwareCheckReadError(f"cannot stat {path}: {exc}") from exc

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise HardwareCheckReadError(f"refusing symlink or non-regular file at {path}")

    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HardwareCheckReadError(f"cannot parse {path}: {exc}") from exc

    if not isinstance(doc, dict):
        raise HardwareCheckReadError(f"hardware-check.json at {path} must be a JSON object")
    ver = doc.get("schema_version")
    if (
        isinstance(ver, bool)
        or not isinstance(ver, int)
        or ver < 1
        or ver > HARDWARE_SCHEMA_VERSION
    ):
        raise HardwareCheckReadError(
            f"unsupported hardware-check.json schema_version {ver!r} "
            f"(expected 1..{HARDWARE_SCHEMA_VERSION})"
        )
    checks = doc.get("checks")
    if not isinstance(checks, list):
        raise HardwareCheckReadError("hardware-check.json missing checks list")
    return doc


def format_hardware_check_lines(doc: dict[str, Any]) -> list[tuple[str, str]]:
    """Return ``(status, plain_line)`` for every ``fail`` and ``warn`` check (R5)."""
    lines: list[tuple[str, str]] = []
    checks = doc.get("checks")
    if not isinstance(checks, list):
        return lines
    for item in checks:
        if not isinstance(item, dict):
            continue
        status = item.get("status")
        if status not in ("fail", "warn"):
            continue
        name = str(item.get("name") or "hardware")
        summary = " ".join(str(item.get("summary") or status).split())
        remedy_raw = item.get("remedy")
        remedy = " ".join(str(remedy_raw).split()) if isinstance(remedy_raw, str) else ""
        text = f"{name}: {summary}; {remedy}" if remedy else f"{name}: {summary}"
        lines.append((status, text))
    return lines
