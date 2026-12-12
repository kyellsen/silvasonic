#!/usr/bin/env python3
"""Render per-RAM-class systemd memory drop-ins for Silvasonic analysis workers.

Pure Python 3.11+ standard-library helper called by ``deploy/native/install.py``
in Stage 2 (ADR-0042 §2.10, Ruling B-9).  Determines fixed ``MemoryHigh=`` and
``MemoryMax=`` limits for ``silvasonic-birdnet.service`` and
``silvasonic-bats.service`` from host total memory (``/proc/meminfo``):

* ``<= 4096 MiB`` (2 GB / 4 GB Pi 5): BirdNET ``448M/512M``, Bats ``448M/512M``.
* ``> 4096 MiB`` (8 GB / 16 GB hosts): BirdNET ``1024M/1152M``, Bats ``512M/640M``.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import re
import sys
from pathlib import Path

#: Host RAM boundary in MiB separating standard (<= 4 GB) from high-RAM (> 4 GB) stations.
RAM_CLASS_THRESHOLD_MIB = 4096

#: Drop-in filename installed under ``/etc/systemd/system/<unit>.d/``.
DROPIN_FILENAME = "20-silvasonic-ram.conf"

_MEMTOTAL_RE = re.compile(r"^MemTotal:\s*(\d+)\s*(kB|mB|MB|B)?\s*$", re.MULTILINE)


@dataclasses.dataclass(frozen=True)
class WorkerMemoryLimits:
    """MemoryHigh and MemoryMax values (in MiB) for one analysis worker unit."""

    memory_high_mib: int
    memory_max_mib: int


#: Fixed limits for standard hosts (<= 4096 MiB total RAM).
STANDARD_RAM_LIMITS: dict[str, WorkerMemoryLimits] = {
    "silvasonic-birdnet.service": WorkerMemoryLimits(memory_high_mib=448, memory_max_mib=512),
    "silvasonic-bats.service": WorkerMemoryLimits(memory_high_mib=448, memory_max_mib=512),
}

#: Fixed limits for high-RAM hosts (> 4096 MiB total RAM, e.g. 8 GB Pi 5).
HIGH_RAM_LIMITS: dict[str, WorkerMemoryLimits] = {
    "silvasonic-birdnet.service": WorkerMemoryLimits(memory_high_mib=1024, memory_max_mib=1152),
    "silvasonic-bats.service": WorkerMemoryLimits(memory_high_mib=512, memory_max_mib=640),
}


def parse_meminfo_total_mib(meminfo_text: str) -> int:
    """Parse ``MemTotal`` from ``/proc/meminfo`` text and return whole MiB.

    Linux ``/proc/meminfo`` reports ``kB`` meaning KiB (1024 bytes).

    Raises:
        ValueError: If ``MemTotal`` is absent, malformed, or non-positive.
    """
    match = _MEMTOTAL_RE.search(meminfo_text)
    if match is None:
        msg = "MemTotal line missing or malformed in meminfo"
        raise ValueError(msg)
    raw_value = int(match.group(1))
    unit = match.group(2) or "kB"
    if unit == "kB":
        total_mib = raw_value // 1024
    elif unit in {"mB", "MB"}:
        total_mib = raw_value
    else:
        total_mib = raw_value // (1024 * 1024)
    if total_mib <= 0:
        msg = f"MemTotal must be positive, got {raw_value} {unit}"
        raise ValueError(msg)
    return total_mib


def read_mem_total_mib(meminfo_path: Path = Path("/proc/meminfo")) -> int:
    """Read host total memory in MiB from ``meminfo_path`` (default ``/proc/meminfo``)."""
    return parse_meminfo_total_mib(meminfo_path.read_text(encoding="utf-8"))


def limits_for_ram(mem_total_mib: int) -> dict[str, WorkerMemoryLimits]:
    """Return fixed worker memory limits for a host with ``mem_total_mib`` MiB RAM.

    Raises:
        ValueError: If ``mem_total_mib`` is not a positive integer.
    """
    if isinstance(mem_total_mib, bool) or mem_total_mib <= 0:
        msg = f"mem_total_mib must be a positive integer, got {mem_total_mib!r}"
        raise ValueError(msg)
    table = STANDARD_RAM_LIMITS if mem_total_mib <= RAM_CLASS_THRESHOLD_MIB else HIGH_RAM_LIMITS
    return dict(table)


def render_worker_dropin(
    unit_name: str,
    limits: WorkerMemoryLimits,
    *,
    mem_total_mib: int | None = None,
) -> str:
    """Render one systemd drop-in file for ``unit_name`` with ``limits``."""
    ram_note = (
        f"host RAM {mem_total_mib} MiB "
        f"({'<= 4096 MiB' if mem_total_mib <= RAM_CLASS_THRESHOLD_MIB else '> 4096 MiB'})"
        if mem_total_mib is not None
        else "per host RAM class"
    )
    lines = [
        "# Managed by silvasonic deploy/native/ram_dropin.py (ADR-0042 §2.10, B-9).",
        f"# Unit: {unit_name} ({ram_note}).",
        "[Service]",
        f"MemoryHigh={limits.memory_high_mib}M",
        f"MemoryMax={limits.memory_max_mib}M",
        "",
    ]
    return "\n".join(lines)


def render_worker_dropins(mem_total_mib: int) -> dict[str, str]:
    """Render drop-in text keyed by worker unit name for ``mem_total_mib``."""
    selected = limits_for_ram(mem_total_mib)
    return {
        unit_name: render_worker_dropin(unit_name, limits, mem_total_mib=mem_total_mib)
        for unit_name, limits in selected.items()
    }


def render_dropin_files(mem_total_mib: int) -> dict[str, bytes]:
    """Render host-relative drop-in paths (``etc/systemd/system/<unit>.d/...``) to UTF-8 bytes."""
    rendered = render_worker_dropins(mem_total_mib)
    return {
        f"etc/systemd/system/{unit_name}.d/{DROPIN_FILENAME}": content.encode("utf-8")
        for unit_name, content in rendered.items()
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ram_dropin.py",
        description="Render per-RAM-class systemd memory drop-ins for Silvasonic analysis workers.",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--meminfo",
        type=Path,
        default=Path("/proc/meminfo"),
        help="Path to /proc/meminfo (default: /proc/meminfo).",
    )
    group.add_argument(
        "--mem-total-mib",
        type=int,
        default=None,
        help="Explicit host RAM total in MiB instead of reading /proc/meminfo.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint printing a JSON map of host-relative drop-in paths and contents."""
    args = _build_parser().parse_args(argv)
    total_mib = (
        args.mem_total_mib if args.mem_total_mib is not None else read_mem_total_mib(args.meminfo)
    )
    payload = {
        "mem_total_mib": total_mib,
        "ram_class": "standard" if total_mib <= RAM_CLASS_THRESHOLD_MIB else "high",
        "files": {
            rel: content.decode("utf-8") for rel, content in render_dropin_files(total_mib).items()
        },
    }
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
