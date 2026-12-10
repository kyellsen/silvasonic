"""Unit tests for FLAC-first indexer, janitor fallback, and schema support (ADR-0051)."""

from __future__ import annotations

from pathlib import Path

import pytest
from silvasonic.core.schemas.microphones import AudioConfig, StreamConfig
from silvasonic.processor.indexer import _FILENAME_REGEX
from silvasonic.processor.janitor import filesystem_fallback


@pytest.mark.unit
def test_audio_and_stream_config_defaults_and_capture_channels() -> None:
    """AudioConfig supports capture_channels downmix and StreamConfig defaults to flac."""
    rode = AudioConfig(sample_rate_hz=48_000, channels=1, capture_channels=2)
    assert rode.effective_capture_channels == 2
    ultra = AudioConfig(sample_rate_hz=384_000, channels=1)
    assert ultra.effective_capture_channels == 1
    assert StreamConfig().format == "flac"
    assert StreamConfig(format="wav").format == "wav"


@pytest.mark.unit
@pytest.mark.parametrize(
    "name",
    [
        "2026-12-09T20-00-00Z_10s_1a2b3c4d_00000000.flac",
        "2026-12-09T20-00-00Z_30s_1a2b3c4d_00000001_unsynced.flac",
        "2026-12-09T20-00-00Z_10s_1a2b3c4d_00000002.wav",
    ],
)
def test_indexer_regex_accepts_flac_and_legacy_wav(name: str) -> None:
    """Indexer filename regex matches both .flac and legacy .wav segments."""
    assert _FILENAME_REGEX.match(name) is not None


@pytest.mark.unit
async def test_janitor_panic_fallback_deletes_flac_segments(tmp_path: Path) -> None:
    """Panic filesystem fallback removes oldest .flac segments across raw and processed."""
    raw_dir = tmp_path / "mic1" / "data" / "raw"
    proc_dir = tmp_path / "mic1" / "data" / "processed"
    raw_dir.mkdir(parents=True)
    proc_dir.mkdir(parents=True)

    stem = "2026-12-09T20-00-00Z_10s_aabbccdd_00000000"
    raw_file = raw_dir / f"{stem}.flac"
    proc_file = proc_dir / f"{stem}.flac"
    raw_file.write_bytes(b"fLaC" * 100)
    proc_file.write_bytes(b"fLaC" * 20)

    outcome = await filesystem_fallback(tmp_path, batch_size=5, reason="test")

    assert outcome.segments == 1
    assert outcome.bytes_freed == 480
    assert not raw_file.exists()
    assert not proc_file.exists()
