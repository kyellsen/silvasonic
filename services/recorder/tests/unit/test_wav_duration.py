"""Unit tests for WAV duration of segments whose header FFmpeg never finalised (N-03).

FFmpeg writes 0xFFFFFFFF into the RIFF and data sizes when it opens a WAV
and fixes them in its trailer. Killed before the trailer (SIGKILL, OOM,
crash), the placeholder stays and reads as ~12 h of audio.
"""

from __future__ import annotations

import os
import struct
import wave
from collections.abc import MutableMapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import structlog
from silvasonic.recorder import ffmpeg_pipeline
from silvasonic.recorder.ffmpeg_pipeline import segment_start_time, wav_duration_s
from structlog.testing import LogCapture

_PLACEHOLDER = 0xFFFFFFFF


def _chunk(chunk_id: bytes, payload: bytes, size: int | None = None) -> bytes:
    """Return one RIFF chunk, padded to an even length."""
    declared = len(payload) if size is None else size
    pad = b"\x00" if len(payload) % 2 else b""
    return chunk_id + struct.pack("<I", declared) + payload + pad


def _write_riff_wav(
    path: Path,
    duration_s: float,
    *,
    sample_rate: int = 48000,
    channels: int = 1,
    sample_width: int = 2,
    riff_size: int | None = None,
    data_size: int | None = None,
    list_chunk: bool = False,
) -> None:
    """Write a PCM WAV of silence with optionally overridden header sizes."""
    block_align = channels * sample_width
    fmt = struct.pack(
        "<HHIIHH",
        1,  # WAVE_FORMAT_PCM
        channels,
        sample_rate,
        sample_rate * block_align,
        block_align,
        sample_width * 8,
    )
    samples = b"\x00" * (int(duration_s * sample_rate) * block_align)
    body = b"WAVE" + _chunk(b"fmt ", fmt)
    if list_chunk:
        # FFmpeg's muxer writes a LIST/INFO chunk (encoder tag) before data.
        body += _chunk(b"LIST", b"INFOISFT" + struct.pack("<I", 13) + b"Lavf61.7.100\x00")
    body += _chunk(b"data", samples, size=data_size)
    declared_riff = len(body) if riff_size is None else riff_size
    path.write_bytes(b"RIFF" + struct.pack("<I", declared_riff) + body)


@pytest.fixture
def pipeline_logs(monkeypatch: pytest.MonkeyPatch) -> list[MutableMapping[str, Any]]:
    """Capture what the pipeline module logs, whatever structlog's global state.

    ``capture_logs`` changes the global configuration, which a logger cached
    under an earlier ``configure_logging`` (``cache_logger_on_first_use``) no
    longer reads after logging was configured again: the warning then went to
    stdout, and the test failed only after such tests had run before it.
    """
    capture = LogCapture()
    logger = structlog.wrap_logger(
        structlog.ReturnLogger(), processors=[capture], wrapper_class=structlog.BoundLogger
    )
    monkeypatch.setattr(ffmpeg_pipeline, "log", logger)
    return capture.entries


def _set_mtime(path: Path, when: datetime) -> None:
    """Set a file's mtime to the given aware datetime."""
    ts = when.timestamp()
    os.utime(path, (ts, ts))


@pytest.mark.unit
class TestWavDurationUnfinalizedHeader:
    """A killed FFmpeg leaves size placeholders; the file size bounds the duration."""

    def test_finalised_header_is_trusted(
        self, tmp_path: Path, pipeline_logs: list[MutableMapping[str, Any]]
    ) -> None:
        """A complete header yields its own duration without a warning."""
        seg = tmp_path / "seg.wav"
        _write_riff_wav(seg, 2.5, list_chunk=True)

        assert wav_duration_s(seg) == pytest.approx(2.5)
        assert not [e for e in pipeline_logs if e["event"] == "segment.header_unfinalized"]

    def test_placeholder_sizes_use_file_size(
        self, tmp_path: Path, pipeline_logs: list[MutableMapping[str, Any]]
    ) -> None:
        """RIFF and data sizes of 0xFFFFFFFF give the frames the file holds."""
        seg = tmp_path / "seg.wav"
        _write_riff_wav(seg, 2.73, riff_size=_PLACEHOLDER, data_size=_PLACEHOLDER)

        # Precondition: the stdlib reader takes the placeholder at face value.
        with wave.open(str(seg), "rb") as wav:
            assert wav.getnframes() / wav.getframerate() > 40_000

        assert wav_duration_s(seg) == pytest.approx(2.73)
        warnings = [e for e in pipeline_logs if e["event"] == "segment.header_unfinalized"]
        assert len(warnings) == 1
        assert warnings[0]["log_level"] == "warning"
        assert warnings[0]["file_frames"] == int(2.73 * 48000)

    def test_placeholder_behind_list_chunk(self, tmp_path: Path) -> None:
        """The data chunk is found behind FFmpeg's LIST chunk."""
        seg = tmp_path / "seg.wav"
        _write_riff_wav(
            seg,
            1.5,
            channels=2,
            riff_size=_PLACEHOLDER,
            data_size=_PLACEHOLDER,
            list_chunk=True,
        )

        assert wav_duration_s(seg) == pytest.approx(1.5)

    def test_header_claiming_more_than_file_holds(self, tmp_path: Path) -> None:
        """A truncated file whose header claims 10 s yields what it holds."""
        seg = tmp_path / "seg.wav"
        _write_riff_wav(seg, 3.0, data_size=10 * 48000 * 2)

        assert wav_duration_s(seg) == pytest.approx(3.0)

    def test_placeholder_with_partial_trailing_frame(self, tmp_path: Path) -> None:
        """A half-written last frame is not counted."""
        seg = tmp_path / "seg.wav"
        _write_riff_wav(seg, 1.0, data_size=_PLACEHOLDER)
        with seg.open("ab") as fh:
            fh.write(b"\x00")  # one byte of a two-byte frame

        assert wav_duration_s(seg) == pytest.approx(1.0)

    def test_placeholder_without_audio(self, tmp_path: Path) -> None:
        """Killed right after the header: zero duration, never negative."""
        seg = tmp_path / "seg.wav"
        _write_riff_wav(seg, 0.0, riff_size=_PLACEHOLDER, data_size=_PLACEHOLDER)

        assert wav_duration_s(seg) == 0.0

    def test_start_time_of_killed_segment(self, tmp_path: Path) -> None:
        """A killed segment is dated by its real length, not ~12 h too early."""
        seg = tmp_path / "seg.wav"
        _write_riff_wav(seg, 4.0, riff_size=_PLACEHOLDER, data_size=_PLACEHOLDER)
        _set_mtime(seg, datetime(2026, 3, 30, 10, 30, 10, tzinfo=UTC))

        assert segment_start_time(seg, 10) == datetime(2026, 3, 30, 10, 30, 6, tzinfo=UTC)

    def test_truncated_header_falls_back_to_nominal(self, tmp_path: Path) -> None:
        """A file cut inside its header still yields the nominal fallback."""
        seg = tmp_path / "seg.wav"
        _write_riff_wav(seg, 1.0, data_size=_PLACEHOLDER)
        seg.write_bytes(seg.read_bytes()[:30])
        _set_mtime(seg, datetime(2026, 3, 30, 10, 30, 10, tzinfo=UTC))

        assert wav_duration_s(seg) is None
        assert segment_start_time(seg, 10) == datetime(2026, 3, 30, 10, 30, 0, tzinfo=UTC)
