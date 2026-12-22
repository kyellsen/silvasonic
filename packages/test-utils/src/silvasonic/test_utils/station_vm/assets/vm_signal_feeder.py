#!/usr/bin/env python3
"""Continuous sine-wave signal feeder for the VM virtual sound card (snd-aloop).

Pipes a known 1000 Hz S16_LE 48 kHz mono sine wave into ``hw:Loopback,0,0`` via
``aplay`` so the real ``silvasonic-recorder`` capturing ``hw:Loopback,1,0``
records a verifiable non-silent tone. Automatically reconnects when the virtual
sound card is unbound and re-bound during hot-plug tests.
"""

from __future__ import annotations

import argparse
import contextlib
import math
import signal
import struct
import subprocess
import sys
import time


def _sine_chunk(
    *,
    freq_hz: float,
    sample_rate_hz: int,
    frames: int,
    amplitude: float,
) -> bytes:
    """Build one exact-period PCM S16_LE buffer so looping is phase-continuous."""
    cycles = max(1, round(freq_hz * frames / sample_rate_hz))
    actual_frames = max(1, round(cycles * sample_rate_hz / freq_hz))
    scale = amplitude * 32767.0
    samples = [
        round(scale * math.sin(2.0 * math.pi * cycles * i / actual_frames))
        for i in range(actual_frames)
    ]
    return struct.pack(f"<{len(samples)}h", *samples)


def main(argv: list[str] | None = None) -> int:
    """Stream a continuous sine tone to ALSA playback until terminated."""
    parser = argparse.ArgumentParser(description="Feed a known sine tone to snd-aloop.")
    parser.add_argument("--device", default="hw:Loopback,0,0")
    parser.add_argument("--freq-hz", type=float, default=1000.0)
    parser.add_argument("--sample-rate", type=int, default=48000)
    parser.add_argument("--amplitude", type=float, default=0.35)
    args = parser.parse_args(argv)

    stop = False

    def _on_signal(_signum: int, _frame: object) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    chunk = _sine_chunk(
        freq_hz=args.freq_hz,
        sample_rate_hz=args.sample_rate,
        frames=args.sample_rate // 10,
        amplitude=args.amplitude,
    )

    while not stop:
        proc = subprocess.Popen(
            [
                "aplay",
                "-q",
                "-D",
                args.device,
                "-t",
                "raw",
                "-f",
                "S16_LE",
                "-r",
                str(args.sample_rate),
                "-c",
                "1",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            assert proc.stdin is not None
            while not stop and proc.poll() is None:
                proc.stdin.write(chunk)
                proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        finally:
            if proc.stdin is not None:
                with contextlib.suppress(OSError):
                    proc.stdin.close()
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3.0)
        if not stop:
            time.sleep(0.25)
    return 0


if __name__ == "__main__":
    sys.exit(main())
