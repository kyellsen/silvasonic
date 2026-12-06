"""Integration test: durable promotion with a real FFmpeg (lavfi source).

What the unit tests cannot show: with a real segment muxer writing, a disk
whose ``fsync`` never returns delays only the promotion of one segment per
stream, never the recording.  FFmpeg keeps running, every segment arrives in
``data/`` with no gap in the sequence, and ``.buffer/`` never holds more than
the segment being written and the one being promoted.

A real power cut cannot be reproduced here; the measurement device measures
what the syncs buy (see the Recorder README, "Power loss").
"""

from __future__ import annotations

import re
import subprocess
import threading
import time
import wave
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from silvasonic.recorder import ffmpeg_pipeline
from silvasonic.recorder.durable import DurableMover, fsync_path
from silvasonic.recorder.ffmpeg_pipeline import FFmpegConfig, FFmpegPipeline
from silvasonic.recorder.workspace import ensure_workspace


def _ffmpeg_available() -> bool:
    try:
        result = subprocess.run(["ffmpeg", "-version"], capture_output=True, timeout=5)
        return result.returncode == 0
    except FileNotFoundError, subprocess.TimeoutExpired:
        return False


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _ffmpeg_available(), reason="FFmpeg not installed"),
]

_SEGMENT_S = 1
_RUN_S = 5.5
_SEQ = re.compile(r"_(\d{8})(?:_unsynced)?\.wav$")


def _pipeline(workspace: Path) -> FFmpegPipeline:
    ensure_workspace(workspace)
    config = FFmpegConfig(sample_rate_hz=48000, channels=1, segment_duration_s=_SEGMENT_S)
    return FFmpegPipeline(config=config, workspace=workspace, mock_source=True)


def _seqs(directory: Path) -> list[int]:
    return sorted(int(m[1]) for p in directory.glob("*.wav") if (m := _SEQ.search(p.name)))


def _audio_s(directory: Path) -> float:
    total = 0.0
    for path in directory.glob("*.wav"):
        with wave.open(str(path), "rb") as wav:
            total += wav.getnframes() / wav.getframerate()
    return total


@pytest.fixture
def hanging_fsync() -> Iterator[threading.Event]:
    """Every ``fsync`` hangs until the test ends, like a card that stopped answering."""
    release = threading.Event()

    def hang(path: Path, *, directory: bool) -> None:
        release.wait(timeout=60)

    def mover(name: str) -> DurableMover:
        return DurableMover(name, timeout_s=0.3, fsync=hang)

    with patch.object(ffmpeg_pipeline, "DurableMover", mover):
        yield release
    release.set()


class TestHangingDisk:
    """A hanging ``fsync`` delays promotion only, never the recording."""

    def test_recording_and_promotion_go_on(
        self, tmp_path: Path, hanging_fsync: threading.Event
    ) -> None:
        pipeline = _pipeline(tmp_path)
        buffered: list[int] = []
        pipeline.start()
        try:
            deadline = time.monotonic() + _RUN_S
            while time.monotonic() < deadline:
                time.sleep(0.1)
                assert pipeline.is_active, "FFmpeg stopped while the disk hung"
                for stream in ("raw", "processed"):
                    buffered.append(len(list((tmp_path / ".buffer" / stream).glob("*.wav"))))
            promoted_while_hanging = pipeline.segments_promoted
        finally:
            pipeline.stop()

        # At least four full segments per stream were promoted during the hang.
        assert promoted_while_hanging >= 8
        # Nothing piles up: the segment being written and at most one more.
        assert max(buffered) <= 2
        for stream in ("raw", "processed"):
            data_dir = tmp_path / "data" / stream
            seqs = _seqs(data_dir)
            assert seqs == list(range(len(seqs))), f"{stream}: a segment is missing"
            assert _audio_s(data_dir) >= _RUN_S - 1.5, f"{stream}: audio is missing"
            assert not list((tmp_path / ".buffer" / stream).glob("*.wav"))


class TestHealthyDisk:
    """On a disk that answers, every promoted file is synced, and its directory."""

    def test_each_segment_is_synced_file_then_directory(self, tmp_path: Path) -> None:
        synced: list[tuple[str, bool]] = []
        lock = threading.Lock()

        def spy(path: Path, *, directory: bool) -> None:
            fsync_path(path, directory=directory)
            with lock:
                synced.append((path.name, directory))

        def mover(name: str) -> DurableMover:
            return DurableMover(name, fsync=spy)

        with patch.object(ffmpeg_pipeline, "DurableMover", mover):
            pipeline = _pipeline(tmp_path)
        pipeline.start()
        time.sleep(3.5)
        pipeline.stop()
        # The final pass moves without waiting; its syncs follow in the background.
        assert all(m.wait_idle(10) for m in pipeline._movers.values())

        promoted = pipeline.segments_promoted
        assert promoted >= 4
        files = [name for name, directory in synced if not directory]
        directories = [name for name, directory in synced if directory]
        assert len(files) == promoted  # each file once, before its move or after it
        assert sorted(set(directories)) == ["processed", "raw"]
        # One directory sync per live promotion, at least one per stream for the rest.
        assert promoted - 2 <= len(directories) <= promoted


class TestSlowDisk:
    """A disk that answers, slowly: a restart's gap does not grow, nothing races (review H1)."""

    def test_stop_and_restart_do_not_wait_for_syncs(self, tmp_path: Path) -> None:
        synced: list[Path] = []
        lock = threading.Lock()

        def slow(path: Path, *, directory: bool) -> None:
            time.sleep(0.25)  # below the timeout, but both syncs of a file exceed it
            with lock:
                synced.append(path)

        def mover(name: str) -> DurableMover:
            return DurableMover(name, timeout_s=0.3, fsync=slow)

        with patch.object(ffmpeg_pipeline, "DurableMover", mover):
            pipeline = _pipeline(tmp_path)
        stops: list[float] = []
        run_ids: list[str] = []
        for _ in range(2):  # start, record, stop as the watchdog does it, twice
            pipeline.start()
            run_ids.append(pipeline.run_id)
            time.sleep(2.5)
            assert pipeline.is_active
            started = time.monotonic()
            pipeline.stop()
            stops.append(time.monotonic() - started)

        movers = list(pipeline._movers.values())
        assert all(m.wait_idle(15) for m in movers)
        # Stopping took FFmpeg's exit and the renames, never the syncs.
        assert max(stops) < 2.0, stops
        assert not any(lock.locked() for lock in pipeline._buffer_locks.values()), (
            "a promoter outlived its join"
        )
        for stream in ("raw", "processed"):
            data_dir = tmp_path / "data" / stream
            assert not list((tmp_path / ".buffer" / stream).glob("*.wav"))
            for run_id in run_ids:
                seqs = sorted(
                    int(m[1])
                    for p in data_dir.glob(f"*_{run_id}_*.wav")
                    if (m := _SEQ.search(p.name))
                )
                assert seqs == list(range(len(seqs))) and seqs, f"{stream} {run_id}: a gap"
        # Every promoted file was synced, before its move or after it.
        synced_names = {p.name for p in synced}
        promoted = [p for p in (tmp_path / "data").rglob("*.wav")]
        unsynced = [
            p.name
            for p in promoted
            if p.name not in synced_names and not _synced_under_buffer_name(p, synced_names)
        ]
        assert not unsynced, unsynced


def _synced_under_buffer_name(promoted: Path, synced_names: set[str]) -> bool:
    """A file synced before its move was synced under its ``.buffer/`` name."""
    m = re.search(r"_([0-9a-f]{8})_(\d{8})(?:_unsynced)?\.wav$", promoted.name)
    return m is not None and f"{m[1]}_{m[2]}.wav" in synced_names
