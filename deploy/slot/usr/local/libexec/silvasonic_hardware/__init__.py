"""Silvasonic station hardware inventory and first-boot bench checks (ADR-0057 §2.6, hw1).

Pure Python 3.11+ standard-library package installed beside ``silvasonic_slot``
under ``/usr/local/libexec/silvasonic_hardware/`` with CLI entrypoint
``/usr/local/sbin/silvasonic-hardware``.
"""

from __future__ import annotations

from .bench import HardwareExpected, format_hardware_check_lines, read_hardware_check, run_bench
from .inventory import collect_inventory, run_inventory
from .io_utils import (
    DEFAULT_BENCH_OUTPUT_PATH,
    DEFAULT_INVENTORY_OUTPUT_PATH,
    HARDWARE_SCHEMA_VERSION,
    HardwareEnvironment,
    build_default_environment,
)

__all__ = [
    "DEFAULT_BENCH_OUTPUT_PATH",
    "DEFAULT_INVENTORY_OUTPUT_PATH",
    "HARDWARE_SCHEMA_VERSION",
    "HardwareEnvironment",
    "HardwareExpected",
    "build_default_environment",
    "collect_inventory",
    "format_hardware_check_lines",
    "read_hardware_check",
    "run_bench",
    "run_inventory",
]
