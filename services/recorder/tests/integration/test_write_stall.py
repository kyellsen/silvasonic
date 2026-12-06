"""Integration test: a hanging write costs no audio (overrun finding, 2026-12-06).

On the station a stall of about 3 s cost a segment 0.392 s of audio: FFmpeg's
writes hung, its queues filled, it stopped reading the capture device, and
the device overran.  Here a real FFmpeg runs the Recorder's own output part
(``FFmpegConfig.output_args``) behind a capture that behaves like ALSA:

- a producer writes PCM at its real rate into a non-blocking pipe and drops
  what does not fit, as a ring buffer overruns;
- FFmpeg reads it in packets of one ALSA period: 1 ms, the period of a
  full-speed USB microphone, or 125 µs, the smallest a high-speed one gets;
- FFmpeg writes its segments into FIFOs whose readers stop for ``STALL_S``,
  so its writes hang as on a card that does not answer.

With the Recorder's packets and queues no sample is lost and the raw stream
is the producer's bytes; without them the same stall drops audio, so the test
can tell the two apart.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import shutil
import struct
import subprocess
import threading
import time
from pathlib import Path

import pytest
from silvasonic.recorder.ffmpeg_pipeline import FFmpegConfig

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg"),
]

RATE = 48000
SEGMENT_S = 2
STALL_AT_S = 2.0
STALL_S = 5.0
RUN_S = 8.0
WARM_UP_S = 0.5  # FFmpeg's start: drops then are not the stall's
_F_SETPIPE_SZ = 1031


def _wav_header(rate: int) -> bytes:
    return (
        b"RIFF"
        + struct.pack("<I", 0xFFFFFFFF)
        + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
        + b"data"
        + struct.pack("<I", 0xFFFFFFFF)
    )


def _payload(path: Path) -> int:
    data = path.read_bytes()
    at = data.find(b"data")
    return len(data) - at - 8 if at >= 0 else 0


class _Station:
    """A capture, an FFmpeg with the Recorder's outputs, a card that stops."""

    def __init__(self, tmp_path: Path, rate: int = RATE) -> None:
        self.rate = rate
        self.workspace = tmp_path / "workspace"
        self.out = tmp_path / "written"
        self.paused = threading.Event()
        self.sent = hashlib.sha256()
        self.config = FFmpegConfig(sample_rate_hz=rate, segment_duration_s=SEGMENT_S)

    def _fifos(self, run_id: str) -> None:
        for stream in ("raw", "processed"):
            buffer_dir = self.workspace / ".buffer" / stream
            buffer_dir.mkdir(parents=True)
            (self.out / stream).mkdir(parents=True)
            for seq in range(int(RUN_S / SEGMENT_S) + 3):
                fifo = buffer_dir / f"{run_id}_{seq:08d}.wav"
                os.mkfifo(fifo)
                threading.Thread(
                    target=self._copy, args=(fifo, self.out / stream / fifo.name), daemon=True
                ).start()

    def _copy(self, fifo: Path, target: Path) -> None:
        with fifo.open("rb") as src, target.open("wb") as dst:
            while True:
                while self.paused.is_set():
                    time.sleep(0.01)
                chunk = src.read(65536)
                if not chunk:
                    return
                dst.write(chunk)

    def record(self, output_args: list[str], run_id: str, packet_us: int) -> tuple[int, int]:
        """Record ``RUN_S`` with one write stall; return frames produced and dropped."""
        self._fifos(run_id)
        read_fd, write_fd = os.pipe()
        # The ring buffer: FFmpeg 7.1's ALSA input holds at most 131072 frames.
        with contextlib.suppress(OSError):
            fcntl.fcntl(write_fd, _F_SETPIPE_SZ, 131072 * 2)
        os.write(write_fd, _wav_header(self.rate))
        flags = fcntl.fcntl(write_fd, fcntl.F_GETFL)
        fcntl.fcntl(write_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        cmd = [
            "ffmpeg",
            "-y",
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "wav",
            "-ignore_length",
            "1",
            "-max_size",
            str(self.rate * packet_us // 1_000_000 * 2),
            "-i",
            "pipe:0",
            *output_args,
        ]
        proc = subprocess.Popen(cmd, stdin=read_fd, stderr=subprocess.PIPE)
        os.close(read_fd)
        produced = dropped = 0
        ticks = 0
        start = time.monotonic()
        stall = threading.Timer(STALL_AT_S, self.paused.set)
        resume = threading.Timer(STALL_AT_S + STALL_S, self.paused.clear)
        stall.start()
        resume.start()
        try:
            while (now := time.monotonic() - start) < RUN_S:
                while ticks <= int(now * 100):  # 10 ms of audio per tick
                    data = (ticks % 30000).to_bytes(2, "little") * (self.rate // 100)
                    ticks += 1
                    try:
                        written = os.write(write_fd, data)
                    except BlockingIOError:
                        written = 0
                    self.sent.update(data[:written])
                    produced += written // 2
                    if now >= WARM_UP_S:
                        dropped += (len(data) - written) // 2
                time.sleep(0.002)
        finally:
            os.close(write_fd)
            stall.cancel()
            resume.cancel()
            self.paused.clear()
        _, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, err.decode()
        return produced, dropped

    def frames(self, stream: str) -> int:
        return sum(_payload(f) for f in (self.out / stream).iterdir()) // 2

    def raw_digest(self) -> str:
        """SHA-256 of the raw segments' audio, in order."""
        digest = hashlib.sha256()
        for segment in sorted((self.out / "raw").iterdir()):
            data = segment.read_bytes()
            digest.update(data[data.find(b"data") + 8 :])
        return digest.hexdigest()


def _without_buffer(args: list[str]) -> list[str]:
    """The output part without the queues and without the packet filter."""
    out: list[str] = []
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg in ("-thread_queue_size", "-af"):
            skip = True
        else:
            out.append(arg)
    return out


class TestWriteStall:
    @pytest.mark.parametrize(
        ("rate", "packet_us"),
        [
            (48000, 1000),
            (48000, 125),
            # The station's UltraMic: period 384 frames (1 ms), ring 0.341 s
            (384000, 1000),
        ],
    )
    def test_a_stall_of_seconds_costs_no_sample(
        self, tmp_path: Path, rate: int, packet_us: int
    ) -> None:
        station = _Station(tmp_path, rate)
        args = station.config.output_args(station.workspace, "1a2b3c4d")

        produced, dropped = station.record(args, "1a2b3c4d", packet_us)

        assert dropped == 0, f"{dropped / rate:.3f} s dropped during a {STALL_S} s stall"
        assert station.frames("raw") == produced
        assert station.raw_digest() == station.sent.hexdigest()  # bit-perfect (ADR-0011)
        # The processed stream is resampled to 48 kHz: compare in seconds.
        assert abs(station.frames("processed") / 48000 - produced / rate) <= 0.01

    def test_without_the_buffer_the_same_stall_drops_audio(self, tmp_path: Path) -> None:
        station = _Station(tmp_path)
        args = _without_buffer(station.config.output_args(station.workspace, "1a2b3c4d"))
        assert "-af" in station.config.output_args(station.workspace, "x")

        _produced, dropped = station.record(args, "1a2b3c4d", 125)

        assert dropped / RATE > 0.5, "the stall did not reach the capture: test not sensitive"


class TestNoFalseShortSegments:
    def test_a_steady_run_reports_no_short_segment(self, tmp_path: Path) -> None:
        """FFmpeg's own segments, cut at their boundaries, are never reported as short."""
        from silvasonic.recorder.ffmpeg_pipeline import FFmpegPipeline
        from silvasonic.recorder.recording_stats import RecordingStats
        from silvasonic.recorder.workspace import ensure_workspace

        ensure_workspace(tmp_path)
        stats = RecordingStats(startup_duration_s=0.0, summary_interval_s=9999.0)
        pipeline = FFmpegPipeline(
            FFmpegConfig(segment_duration_s=SEGMENT_S), tmp_path, mock_source=True, stats=stats
        )
        pipeline.start()
        try:
            time.sleep(SEGMENT_S * 3 + 1.5)
        finally:
            pipeline.stop()

        assert pipeline.segments_promoted >= 6
        assert stats.short_segments() == {}
        assert pipeline.ffmpeg_log.snapshot()["errors"] == 0
