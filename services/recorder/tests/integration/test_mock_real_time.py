"""Integration test: the mock source delivers audio in real time (gate run 32).

A mock Recorder stands in for a microphone in the system tests.  Read as
fast as the disk allows, a looped file once wrote 1809 segments (869 MB) in
5 s, a load no station has, so the promotion was not tested the way it runs.
Both mock branches, the lavfi sine and a file, must write at the rate a
microphone would deliver.
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path

import pytest
from silvasonic.recorder.ffmpeg_pipeline import FFmpegConfig, FFmpegPipeline
from silvasonic.recorder.workspace import ensure_workspace

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg"),
]

RATE = 48000
RUN_S = 6.0
_FIXTURE = (
    Path(__file__).parents[4]
    / "tests"
    / "fixtures"
    / "audio"
    / "XC521936 - European Robin - Erithacus rubecula.wav"
)


def _bytes_written(workspace: Path) -> int:
    return sum(path.stat().st_size for path in workspace.rglob("*.wav"))


@pytest.mark.parametrize("mock_file", [None, _FIXTURE], ids=["lavfi", "file"])
def test_the_mock_writes_in_real_time(tmp_path: Path, mock_file: Path | None) -> None:
    if mock_file is not None and not mock_file.exists():
        pytest.fail(f"fixture missing: {mock_file}")
    ensure_workspace(tmp_path)
    config = FFmpegConfig(
        sample_rate_hz=RATE, segment_duration_s=2, raw_enabled=False, processed_enabled=True
    )
    pipeline = FFmpegPipeline(config, tmp_path, mock_source=True, mock_file=mock_file)

    started = time.monotonic()
    pipeline.start()
    try:
        time.sleep(RUN_S)
    finally:
        pipeline.stop()
    elapsed = time.monotonic() - started

    real_time = RATE * 2 * elapsed  # mono, 16 bit
    written = _bytes_written(tmp_path)
    # A few headers and FFmpeg's start make up the margin; a mock read as fast
    # as the disk allows writes thousands of times this.
    assert written <= 1.2 * real_time, f"{written / elapsed:.0f} B/s, real time {RATE * 2} B/s"
    assert written >= 0.5 * real_time, "the mock wrote next to nothing"
