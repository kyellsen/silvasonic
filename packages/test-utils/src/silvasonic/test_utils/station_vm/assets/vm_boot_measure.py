#!/usr/bin/env python3
"""Measure kernel-start to Recorder-recording timing for the current VM boot."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path


def _systemctl_prop(unit: str | None, prop: str) -> str:
    cmd = ["systemctl", "show", "-p", prop, "--value"]
    if unit:
        cmd.append(unit)
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _first_pipeline_starting_s(unit: str) -> float:
    proc = subprocess.run(
        ["journalctl", "-b", "0", "-u", unit, "-o", "json", "--no-pager"],
        capture_output=True,
        text=True,
        check=True,
    )
    for line in proc.stdout.splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            continue
        msg = entry.get("MESSAGE", "")
        if not isinstance(msg, str):
            continue
        matched = False
        try:
            parsed = json.loads(msg)
            matched = isinstance(parsed, dict) and parsed.get("event") == "pipeline.starting"
        except json.JSONDecodeError:
            matched = "pipeline.starting" in msg
        if matched:
            mono = entry.get("__MONOTONIC_TIMESTAMP")
            if mono is not None and str(mono).isdigit():
                return int(str(mono)) / 1_000_000.0
    raise RuntimeError(f"no pipeline.starting event found in journal for {unit}")


def main(argv: list[str] | None = None) -> int:
    """Emit one JSON object with boot monotonic timings and critical chain."""
    parser = argparse.ArgumentParser(description="Collect Recorder boot timing from journald.")
    parser.add_argument("--instance", default="vm-loopback-0")
    args = parser.parse_args(argv)

    unit = f"silvasonic-recorder@{args.instance}.service"
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    userspace_us = int(_systemctl_prop(None, "UserspaceTimestampMonotonic") or "0")
    exec_us = int(_systemctl_prop(unit, "ExecMainStartTimestampMonotonic") or "0")
    recording_s = _first_pipeline_starting_s(unit)

    chain_proc = subprocess.run(
        ["systemd-analyze", "critical-chain", unit, "--no-pager"],
        capture_output=True,
        text=True,
        check=False,
    )
    print(
        json.dumps(
            {
                "boot_id": boot_id,
                "kernel_to_userspace_s": round(userspace_us / 1_000_000.0, 6),
                "kernel_to_recorder_exec_s": round(exec_us / 1_000_000.0, 6),
                "kernel_to_recording_s": round(recording_s, 6),
                "critical_chain": chain_proc.stdout.strip(),
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
