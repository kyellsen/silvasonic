"""In-process FLAC compression for legacy WAV files before uploading (ADR-0051).

Uses ``soundfile`` (``libsndfile`` / Xiph ``libFLAC``) in a worker thread
instead of spawning an external ``ffmpeg`` subprocess. Recordings already
stored as ``.flac`` are uploaded directly by :class:`UploadWorker`.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import soundfile as sf
import structlog

log = structlog.get_logger()

# Streaming block size (frames per read/write iteration)
_BLOCK_FRAMES = 65_536
# soundfile compression_level 0.625 == libFLAC level 5 (default balance)
_FLAC_COMPRESSION_LEVEL = 0.625


class FlacEncodingError(Exception):
    """Raised when FLAC encoding fails."""


def _encode_sync(wav_path: Path, flac_path: Path) -> int:
    """Encode ``wav_path`` to ``flac_path`` via ``libsndfile`` (blocking)."""
    part_path = flac_path.with_name(f".{flac_path.name}.part")
    try:
        with sf.SoundFile(str(wav_path), mode="r") as src:
            subtype = "PCM_24" if src.subtype in ("PCM_24", "PCM_32") else "PCM_16"
            with sf.SoundFile(
                str(part_path),
                mode="w",
                samplerate=src.samplerate,
                channels=src.channels,
                format="FLAC",
                subtype=subtype,
                compression_level=_FLAC_COMPRESSION_LEVEL,
            ) as dst:
                for block in src.blocks(blocksize=_BLOCK_FRAMES, dtype="int32"):
                    dst.write(block)
        os.replace(part_path, flac_path)
    except Exception as exc:
        part_path.unlink(missing_ok=True)
        flac_path.unlink(missing_ok=True)
        msg = f"libFLAC encoding failed for {wav_path.name}: {exc}"
        raise FlacEncodingError(msg) from exc

    if not flac_path.exists() or flac_path.stat().st_size == 0:
        flac_path.unlink(missing_ok=True)
        msg = "libFLAC encoding succeeded but output file is missing or empty"
        raise FlacEncodingError(msg)

    return flac_path.stat().st_size


async def encode_wav_to_flac(wav_path: Path, output_dir: Path) -> Path:
    """Encode a legacy WAV file to FLAC in-process using ``soundfile``/``libFLAC``.

    Args:
        wav_path: Path to the original WAV file.
        output_dir: Directory to place the resulting FLAC file (local temporary directory).

    Returns:
        Path to the completed FLAC file.

    Raises:
        RuntimeError: If source file does not exist.
        FlacEncodingError: If FLAC encoding fails or produces an empty file.
    """
    if not wav_path.exists():
        msg = f"File not found: {wav_path}"
        raise RuntimeError(msg)

    flac_path = output_dir / wav_path.with_suffix(".flac").name
    output_dir.mkdir(parents=True, exist_ok=True)

    log.debug("flac_encoder.start", source=wav_path.name, target=flac_path.name)
    size = await asyncio.to_thread(_encode_sync, wav_path, flac_path)
    log.debug("flac_encoder.success", source=wav_path.name, size=size)
    return flac_path
