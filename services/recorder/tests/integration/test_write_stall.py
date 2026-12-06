"""Integration test: a hanging write costs no audio (overrun finding, 2026-12-06).

On the station a stall of about 3 s cost a segment 0.392 s of audio: FFmpeg's
writes hung, its queues filled, it stopped reading the capture device, and
the device overran.  Here a real FFmpeg runs the Recorder's own output part
(``FFmpegConfig.output_args``) behind a capture that behaves like ALSA:

- a producer writes PCM at its real rate into a non-blocking pipe and drops
  what does not fit, as a ring buffer overruns;
- FFmpeg reads it in packets of one ALSA period: 1 ms, the period of a
  full-speed USB microphone, or 125 µs, the smallest a high-speed one gets,
  or 512 frames, about 10 ms at 48 kHz;
- FFmpeg writes its segments into FIFOs whose readers stop for ``STALL_S``,
  so its writes hang as on a card that does not answer.

With the Recorder's packets and queues no sample is lost and the raw stream
is the producer's bytes; without them the same stall drops audio, so the test
can tell the two apart.

Packets this small need the WAV demuxer's ``-max_size`` below 1024 bytes,
which FFmpeg 7.1 (the Recorder image's) and 9.0 accept and 5.1 and 6.1 (the
CI runner's, Ubuntu 24.04) refuse.  A case whose period this FFmpeg cannot
read is skipped with the demuxer's limit in its reason; the case of 512
frames runs on every one.  The FFmpeg that records is the image's.
"""

from __future__ import annotations

import contextlib
import fcntl
import functools
import hashlib
import os
import re
import shutil
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import NoReturn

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


@functools.cache
def _ffmpeg_version() -> str:
    out = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, check=False)
    lines = out.stdout.splitlines()
    return lines[0] if lines else "version unknown"


@functools.cache
def _wav_min_packet_bytes() -> int:
    """The smallest ``-max_size`` this FFmpeg's WAV demuxer takes (0 if unknown)."""
    out = subprocess.run(
        ["ffmpeg", "-hide_banner", "-h", "demuxer=wav"],
        capture_output=True,
        text=True,
        check=False,
    )
    found = re.search(r"-max_size\s.*\(from (\d+) to", out.stdout)
    return int(found[1]) if found else 0


def _needs_packets_of(frames: int) -> None:
    """Skip unless this FFmpeg reads packets of ``frames`` 16-bit mono frames."""
    smallest = _wav_min_packet_bytes()
    if frames * 2 < smallest:
        pytest.skip(
            f"{_ffmpeg_version()}: its WAV demuxer reads packets of at least {smallest} "
            f"bytes (-max_size), this period needs {frames * 2}; FFmpeg 7.1 and 9.0 read them"
        )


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
        self.late_max_s = 0.0  # the producer's lateness: a starved test, not a stalled card
        self.readers: list[tuple[Path, threading.Thread]] = []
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
                reader = threading.Thread(
                    target=self._copy, args=(fifo, self.out / stream / fifo.name), daemon=True
                )
                reader.start()
                self.readers.append((fifo, reader))

    def _copy(self, fifo: Path, target: Path) -> None:
        """Copy what FFmpeg writes; a FIFO it never wrote ends at once and leaves no file."""
        with fifo.open("rb") as src:
            dst = None
            try:
                while True:
                    while self.paused.is_set():
                        time.sleep(0.01)
                    chunk = src.read(65536)
                    if not chunk:
                        return
                    if dst is None:
                        dst = target.open("wb")
                    dst.write(chunk)
            finally:
                if dst is not None:
                    dst.close()

    def _release_readers(self) -> None:
        """End the readers of the FIFOs FFmpeg never opened.

        Such a reader blocks in ``open()`` until a writer comes.  A writer that
        opens and closes at once lets it read EOF and return; left blocked, it
        outlives the test in the xdist worker.  A reader of a FIFO FFmpeg did
        write copies all of it, however late it runs.
        """
        for fifo, reader in self.readers:
            deadline = time.monotonic() + 5
            while reader.is_alive() and time.monotonic() < deadline:
                # ENXIO: the reader has not reached open() yet
                with contextlib.suppress(OSError):
                    os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
                reader.join(0.05)

    def record(self, output_args: list[str], run_id: str, period_frames: int) -> tuple[int, int]:
        """Record ``RUN_S`` with one write stall; return frames produced and dropped."""
        self._fifos(run_id)
        try:
            return self._record(output_args, period_frames)
        finally:
            self._release_readers()

    def _record(self, output_args: list[str], period_frames: int) -> tuple[int, int]:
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
            str(period_frames * 2),
            "-i",
            "pipe:0",
            *output_args,
        ]
        proc = subprocess.Popen(cmd, stdin=read_fd, stderr=subprocess.PIPE)
        os.close(read_fd)
        try:
            return self._produce(proc, write_fd)
        finally:
            # On an error path FFmpeg may still run; with its readers released
            # its next open() would block for good.
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def _produce(self, proc: subprocess.Popen[bytes], write_fd: int) -> tuple[int, int]:
        """Write ``RUN_S`` of PCM in real time, stall the card once, wait for FFmpeg."""
        produced = dropped = 0
        ticks = 0
        start = time.monotonic()
        stall = threading.Timer(STALL_AT_S, self.paused.set)
        resume = threading.Timer(STALL_AT_S + STALL_S, self.paused.clear)
        stall.start()
        resume.start()
        try:
            while (now := time.monotonic() - start) < RUN_S:
                self.late_max_s = max(self.late_max_s, now - ticks / 100)
                while ticks <= int(now * 100):  # 10 ms of audio per tick
                    data = (ticks % 30000).to_bytes(2, "little") * (self.rate // 100)
                    ticks += 1
                    try:
                        written = os.write(write_fd, data)
                    except BlockingIOError:
                        written = 0
                    except BrokenPipeError:
                        # FFmpeg exited: its stderr says why, below
                        self._ffmpeg_gone(proc)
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
        if proc.returncode != 0:
            self._ffmpeg_gone(proc, err)
        return produced, dropped

    @staticmethod
    def _ffmpeg_gone(proc: subprocess.Popen[bytes], err: bytes | None = None) -> NoReturn:
        """Fail with what FFmpeg said: its version, exit code and stderr."""
        if err is None:
            _, err = proc.communicate(timeout=60)
        pytest.fail(
            f"FFmpeg exited with {proc.returncode} ({_ffmpeg_version()}):\n"
            f"{err.decode(errors='replace')}"
        )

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
        ("rate", "period_frames"),
        [
            (48000, 48),  # 1 ms
            (48000, 6),  # 125 µs
            # The station's UltraMic: period 384 frames (1 ms), ring 0.341 s
            (384000, 384),
            (48000, 512),  # 10.7 ms, readable by every FFmpeg
        ],
    )
    def test_a_stall_of_seconds_costs_no_sample(
        self, tmp_path: Path, rate: int, period_frames: int
    ) -> None:
        _needs_packets_of(period_frames)
        station = _Station(tmp_path, rate)
        args = station.config.output_args(station.workspace, "1a2b3c4d")

        produced, dropped = station.record(args, "1a2b3c4d", period_frames)

        assert not [r.name for _, r in station.readers if r.is_alive()]  # review L7
        assert dropped == 0, (
            f"{dropped / rate:.3f} s dropped during a {STALL_S} s stall; "
            f"the producer was at most {station.late_max_s:.3f} s late"
        )
        assert station.frames("raw") == produced
        assert station.raw_digest() == station.sent.hexdigest()  # bit-perfect (ADR-0011)
        # The processed stream is resampled to 48 kHz: compare in seconds.
        assert abs(station.frames("processed") / 48000 - produced / rate) <= 0.01

    @pytest.mark.parametrize("period_frames", [6, 512])
    def test_without_the_buffer_the_same_stall_drops_audio(
        self, tmp_path: Path, period_frames: int
    ) -> None:
        _needs_packets_of(period_frames)
        station = _Station(tmp_path)
        args = _without_buffer(station.config.output_args(station.workspace, "1a2b3c4d"))
        assert "-af" in station.config.output_args(station.workspace, "x")

        _produced, dropped = station.record(args, "1a2b3c4d", period_frames)

        assert not [r.name for _, r in station.readers if r.is_alive()]
        assert dropped / RATE > 0.5, "the stall did not reach the capture: test not sensitive"


class TestNoFalseShortSegments:
    def test_a_steady_run_reports_no_short_segment(self, tmp_path: Path) -> None:
        """FFmpeg's own segments, cut at their boundaries, are never reported as short.

        Proven against the mock source only: lavfi's timestamps count samples.
        ALSA's come from the wall clock, and the first segment on a device is
        not covered here.
        """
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
