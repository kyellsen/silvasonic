#!/usr/bin/env python3
"""Decode a recorded FLAC segment inside the VM and verify the known sine tone."""

from __future__ import annotations

import argparse
import json
import math
import struct
import subprocess
import sys
from pathlib import Path


def _goertzel_power(samples: tuple[int, ...], sample_rate_hz: int, target_hz: float) -> float:
    n = len(samples)
    if n == 0:
        return 0.0
    omega = 2.0 * math.pi * target_hz / sample_rate_hz
    coeff = 2.0 * math.cos(omega)
    s_prev = 0.0
    s_prev2 = 0.0
    for x in samples:
        s = x + coeff * s_prev - s_prev2
        s_prev2 = s_prev
        s_prev = s
    power = s_prev2 * s_prev2 + s_prev * s_prev - coeff * s_prev * s_prev2
    return max(0.0, power) / (n * n)


def main(argv: list[str] | None = None) -> int:
    """Decode ``--flac`` via ``flac`` CLI and emit JSON verification details."""
    parser = argparse.ArgumentParser(description="Verify a known sine tone in a FLAC segment.")
    parser.add_argument("--flac", required=True, type=Path)
    parser.add_argument("--sample-rate", type=int, default=48000)
    parser.add_argument("--expected-freq-hz", type=float, default=1000.0)
    parser.add_argument("--min-rms", type=float, default=500.0)
    parser.add_argument("--min-snr-db", type=float, default=12.0)
    args = parser.parse_args(argv)

    proc = subprocess.run(
        [
            "flac",
            "-d",
            "-s",
            "-c",
            "--force-raw-format",
            "--endian=little",
            "--sign=signed",
            str(args.flac),
        ],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": f"flac decode failed (exit {proc.returncode}): "
                    f"{proc.stderr.decode('utf-8', 'replace').strip()}",
                }
            )
        )
        return 1

    raw = proc.stdout
    count = len(raw) // 2
    if count < args.sample_rate // 4:
        print(json.dumps({"ok": False, "error": f"too few samples decoded: {count}"}))
        return 1

    # Analyze up to 2 seconds from the middle to skip any edge transient.
    window = min(count, args.sample_rate * 2)
    start = max(0, (count - window) // 2)
    samples = struct.unpack(f"<{window}h", raw[start * 2 : (start + window) * 2])

    rms = math.sqrt(sum(s * s for s in samples) / window)
    target_power = _goertzel_power(samples, args.sample_rate, args.expected_freq_hz)
    probes = [
        f
        for f in (250.0, 440.0, 650.0, 1500.0, 2200.0, 3500.0, 6000.0)
        if abs(f - args.expected_freq_hz) >= 150.0
    ]
    noise_power = max(_goertzel_power(samples, args.sample_rate, f) for f in probes)
    snr_db = 10.0 * math.log10((target_power + 1e-12) / (noise_power + 1e-12))
    ok = rms >= args.min_rms and snr_db >= args.min_snr_db
    print(
        json.dumps(
            {
                "ok": ok,
                "samples_total": count,
                "duration_s": round(count / args.sample_rate, 3),
                "rms": round(rms, 2),
                "snr_db": round(snr_db, 2),
                "expected_freq_hz": args.expected_freq_hz,
            }
        )
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
