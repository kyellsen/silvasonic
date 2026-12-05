"""Measure what the model costs: time per window, peak memory, CPU.

Usage::

    uv run python measure.py --onnx-dir DIR --out results/cost_<machine>.json [--threads 1]

Runs on any machine with the six ONNX files, the Raspberry Pi 5 included (it
needs only ``numpy``, ``onnxruntime`` and ``psutil``). Each configuration runs
in a process of its own, so its peak memory is its own: the front end alone,
one checkpoint, and the ensemble of six.

The recording is synthetic: 10 s of noise with frequency sweeps at 384 kHz,
the segment length the ultrasonic microphone profiles use. Every window is
sent to the model, the worst case: with the activity trigger, a recording
without bats costs the front end only.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import resource
import subprocess
import sys
import time
from pathlib import Path

import frontend
import numpy as np

RECORDING_S = 10.0


def recording() -> np.ndarray:
    """10 s of noise with twenty sweeps per second, float32 at 384 kHz."""
    rng = np.random.default_rng(20261205)
    sr = frontend.SAMPLE_RATE
    samples = (0.01 * rng.standard_normal(int(RECORDING_S * sr))).astype(np.float32)
    t = np.arange(int(0.004 * sr)) / sr
    phase = 2 * np.pi * (80_000.0 * t + (35_000.0 - 80_000.0) * t**2 / (2 * t[-1]))
    sweep = (0.3 * np.hanning(len(t)) * np.sin(phase)).astype(np.float32)
    for start in range(int(0.02 * sr), len(samples) - len(sweep), int(0.05 * sr)):
        samples[start : start + len(sweep)] += sweep
    return samples


def worker(onnx_dir: Path, members: int, threads: int, batch: int, repeats: int) -> dict:
    """Run one configuration in this process and report its cost."""
    import psutil

    process = psutil.Process()
    samples = recording()

    front_end = []
    for _ in range(repeats):
        start = time.perf_counter()
        mel = frontend.mel_power(samples)
        starts = frontend.window_starts(len(mel))
        active = frontend.active_windows(
            frontend.window_levels(frontend.frame_levels(mel), starts)
        )
        segments = np.stack([frontend.segment(mel, s) for s in starts])
        front_end.append(time.perf_counter() - start)

    result: dict = {
        "members": members,
        "threads": threads,
        "batch": batch,
        "windows": len(starts),
        "windows_triggered": int(sum(active)),
        "front_end_s": round(float(np.median(front_end)), 4),
    }

    if members:
        from model import MEMBERS, logits, open_session

        start = time.perf_counter()
        sessions = [open_session(onnx_dir / m, threads) for m in MEMBERS[:members]]
        result["load_s"] = round(time.perf_counter() - start, 3)
        for session in sessions:  # warm-up
            logits(session, segments[:batch], batch)

        cpu_before = process.cpu_times()
        wall = []
        for _ in range(repeats):
            start = time.perf_counter()
            for session in sessions:
                logits(session, segments, batch)
            wall.append(time.perf_counter() - start)
        cpu_after = process.cpu_times()
        inference = float(np.median(wall))
        cpu = (cpu_after.user + cpu_after.system) - (cpu_before.user + cpu_before.system)
        result |= {
            "inference_s_per_recording": round(inference, 3),
            "inference_ms_per_window": round(1000 * inference / len(starts), 1),
            "inference_cpu_share": round(cpu / sum(wall), 2),
            "real_time_factor": round((inference + result["front_end_s"]) / RECORDING_S, 3),
        }

    result["peak_rss_mb"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
    return result


def main() -> None:
    """Run every configuration in a process of its own and write the report."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--onnx-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--threads", type=int, nargs="+", default=[1])
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--worker", nargs=2, type=int, metavar=("MEMBERS", "BATCH"))
    args = parser.parse_args()

    if args.worker:
        members, batch = args.worker
        print(json.dumps(worker(args.onnx_dir, members, args.threads[0], batch, args.repeats)))
        return

    rows = []
    for threads in args.threads:
        for members, batch in ((0, 1), (1, 1), (1, 4), (6, 1), (6, 4)):
            if members == 0 and threads != args.threads[0]:
                continue
            command = [
                sys.executable,
                __file__,
                "--onnx-dir",
                str(args.onnx_dir),
                "--threads",
                str(threads),
                "--repeats",
                str(args.repeats),
                "--worker",
                str(members),
                str(batch),
            ]
            row = json.loads(subprocess.run(command, check=True, capture_output=True).stdout)
            rows.append(row)
            print(row)

    import onnxruntime

    report = {
        "machine": platform.machine(),
        "processor": platform.processor() or None,
        "cpu_count": os.cpu_count(),
        "python": platform.python_version(),
        "numpy": np.__version__,
        "onnxruntime": onnxruntime.__version__,
        "recording_s": RECORDING_S,
        "configurations": rows,
    }
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
