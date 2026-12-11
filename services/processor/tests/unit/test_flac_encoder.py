"""Unit tests for the in-process libFLAC encoder (ADR-0051)."""

from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from silvasonic.processor.modules.flac_encoder import FlacEncodingError, encode_wav_to_flac


def _write_pcm_wav(path: Path, *, sr: int = 48_000, subtype: str = "PCM_16") -> np.ndarray:
    samples = np.linspace(-10_000, 10_000, sr // 10, dtype=np.int16)
    sf.write(str(path), samples, sr, format="WAV", subtype=subtype)
    return samples


@pytest.mark.unit
async def test_encode_creates_lossless_flac_file(tmp_path: Path) -> None:
    """encode_wav_to_flac encodes a 16-bit WAV losslessly into output_dir."""
    src = tmp_path / "in" / "test.wav"
    src.parent.mkdir()
    expected = _write_pcm_wav(src)
    out_dir = tmp_path / "out"

    result = await encode_wav_to_flac(src, out_dir)

    assert result == out_dir / "test.flac"
    assert result.exists()
    info = sf.info(str(result))
    assert info.format == "FLAC"
    assert info.subtype == "PCM_16"
    assert info.samplerate == 48_000
    decoded, _ = sf.read(str(result), dtype="int16")
    assert np.array_equal(decoded, expected)


@pytest.mark.unit
async def test_encode_preserves_24bit_depth(tmp_path: Path) -> None:
    """24-bit WAV sources are encoded as 24-bit FLAC."""
    src = tmp_path / "hi24.wav"
    samples = np.array([0, 100_000, -100_000, 1_000_000], dtype=np.int32) << 8
    sf.write(str(src), samples, 384_000, format="WAV", subtype="PCM_24")

    result = await encode_wav_to_flac(src, tmp_path / "out")

    info = sf.info(str(result))
    assert info.format == "FLAC"
    assert info.subtype == "PCM_24"
    assert info.samplerate == 384_000


@pytest.mark.unit
async def test_encode_fails_and_cleans_up_on_corrupt_wav(tmp_path: Path) -> None:
    """Corrupt/unrecognised bytes raise FlacEncodingError and leave no partial file."""
    bad = tmp_path / "corrupt.wav"
    bad.write_bytes(b"not a valid wav file")
    out_dir = tmp_path / "out"

    with pytest.raises(FlacEncodingError, match="libFLAC encoding failed"):
        await encode_wav_to_flac(bad, out_dir)

    assert not (out_dir / "corrupt.flac").exists()
    assert not (out_dir / ".corrupt.flac.part").exists()


@pytest.mark.unit
async def test_encode_raises_runtime_error_for_missing_input(tmp_path: Path) -> None:
    """Missing input raises RuntimeError (contract with UploadWorker)."""
    missing = tmp_path / "nonexistent.wav"

    with pytest.raises(RuntimeError, match="File not found"):
        await encode_wav_to_flac(missing, tmp_path)
