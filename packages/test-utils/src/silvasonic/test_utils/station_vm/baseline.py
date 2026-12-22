"""Ten-boot Recorder startup baseline measurement and ADR-0056 P3 comparison (R3d)."""

from __future__ import annotations

import dataclasses
import json
import statistics
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from silvasonic.test_utils.station_vm.audio import SoundDriver
from silvasonic.test_utils.station_vm.errors import VmError

#: Environment variable overriding where the ten-boot baseline JSON is written.
VM_BASELINE_OUT_ENV: str = "SILVASONIC_VM_BASELINE_OUT"


@dataclasses.dataclass(frozen=True)
class BootSample:
    """Measured kernel-to-recording startup timings for one VM boot."""

    boot_index: int
    boot_id: str
    kernel_to_userspace_s: float
    kernel_to_recorder_exec_s: float
    kernel_to_recording_s: float
    critical_chain: str


@dataclasses.dataclass(frozen=True)
class BootBaseline:
    """Ten-boot Recorder startup baseline written for ADR-0056 P3 comparison."""

    schema_version: int
    git_commit: str
    release_id: str
    arch: str
    accel: str
    sound_driver: str
    boots_count: int
    min_s: float
    max_s: float
    median_s: float
    mean_s: float
    p95_s: float
    spread_s: float
    samples: tuple[BootSample, ...]


def parse_journal_recording_monotonic_s(journal_json_lines: str) -> float:
    """Extract the first ``pipeline.starting`` monotonic timestamp (seconds since kernel start)."""
    for raw_line in journal_json_lines.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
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
    raise VmError("no 'pipeline.starting' event with __MONOTONIC_TIMESTAMP found in journal")


def _percentile(sorted_values: Sequence[float], pct: float) -> float:
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (len(sorted_values) - 1) * pct
    low = int(rank)
    high = min(len(sorted_values) - 1, low + 1)
    frac = rank - low
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * frac


def build_baseline(
    *,
    git_commit: str,
    release_id: str,
    arch: str,
    accel: str,
    sound_driver: SoundDriver | str,
    samples: Sequence[BootSample],
) -> BootBaseline:
    """Aggregate per-boot ``BootSample`` records into a :class:`BootBaseline`."""
    if not samples:
        raise VmError("cannot build boot baseline from zero samples")
    values = sorted(s.kernel_to_recording_s for s in samples)
    driver_name = (
        sound_driver.kernel_module if isinstance(sound_driver, SoundDriver) else str(sound_driver)
    )
    min_s = values[0]
    max_s = values[-1]
    return BootBaseline(
        schema_version=1,
        git_commit=git_commit,
        release_id=release_id,
        arch=arch,
        accel=accel,
        sound_driver=driver_name,
        boots_count=len(samples),
        min_s=round(min_s, 6),
        max_s=round(max_s, 6),
        median_s=round(statistics.median(values), 6),
        mean_s=round(statistics.fmean(values), 6),
        p95_s=round(_percentile(values, 0.95), 6),
        spread_s=round(max_s - min_s, 6),
        samples=tuple(samples),
    )


def save_baseline(baseline: BootBaseline, path: Path) -> Path:
    """Write ``baseline`` as deterministic UTF-8 JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "schema_version": baseline.schema_version,
        "git_commit": baseline.git_commit,
        "release_id": baseline.release_id,
        "arch": baseline.arch,
        "accel": baseline.accel,
        "sound_driver": baseline.sound_driver,
        "boots_count": baseline.boots_count,
        "summary": {
            "min_s": baseline.min_s,
            "max_s": baseline.max_s,
            "median_s": baseline.median_s,
            "mean_s": baseline.mean_s,
            "p95_s": baseline.p95_s,
            "spread_s": baseline.spread_s,
        },
        "samples": [dataclasses.asdict(s) for s in baseline.samples],
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def load_baseline(path: Path) -> BootBaseline:
    """Load a previously saved :class:`BootBaseline` JSON file."""
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise VmError(f"invalid boot baseline JSON in {path}")
    summary = raw["summary"]
    samples = tuple(
        BootSample(
            boot_index=int(item["boot_index"]),
            boot_id=str(item["boot_id"]),
            kernel_to_userspace_s=float(item["kernel_to_userspace_s"]),
            kernel_to_recorder_exec_s=float(item["kernel_to_recorder_exec_s"]),
            kernel_to_recording_s=float(item["kernel_to_recording_s"]),
            critical_chain=str(item["critical_chain"]),
        )
        for item in raw["samples"]
    )
    return BootBaseline(
        schema_version=int(raw["schema_version"]),
        git_commit=str(raw["git_commit"]),
        release_id=str(raw["release_id"]),
        arch=str(raw["arch"]),
        accel=str(raw["accel"]),
        sound_driver=str(raw["sound_driver"]),
        boots_count=int(raw["boots_count"]),
        min_s=float(summary["min_s"]),
        max_s=float(summary["max_s"]),
        median_s=float(summary["median_s"]),
        mean_s=float(summary["mean_s"]),
        p95_s=float(summary["p95_s"]),
        spread_s=float(summary["spread_s"]),
        samples=samples,
    )


def compare_against_baseline(
    baseline: BootBaseline,
    *,
    candidate_samples: Sequence[float],
) -> dict[str, Any]:
    """Compare candidate boot timings against ``baseline`` per ADR-0056 §6.1 P3."""
    if not candidate_samples:
        raise VmError("candidate_samples must not be empty")
    cand_median = statistics.median(candidate_samples)
    cand_max = max(candidate_samples)
    within = cand_median <= baseline.max_s
    return {
        "within_baseline_spread": within,
        "baseline_min_s": baseline.min_s,
        "baseline_median_s": baseline.median_s,
        "baseline_max_s": baseline.max_s,
        "baseline_spread_s": baseline.spread_s,
        "candidate_median_s": round(cand_median, 6),
        "candidate_max_s": round(cand_max, 6),
        "delta_median_s": round(cand_median - baseline.median_s, 6),
    }
