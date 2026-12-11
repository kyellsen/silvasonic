"""Clips: the audio of a detection, cut out of the raw recording.

A bat detection is checked by eye on its spectrogram, so the clip keeps the
recording's own samples: same rate, same sample format, nothing resampled or
rescaled. Who deletes a clip and when is the Janitor's, by the storage rule
(ADR-0040); the worker removes none it has finished.
"""

from __future__ import annotations

import os
import re
import uuid
from pathlib import Path

import soundfile as sf
import structlog

log = structlog.get_logger()

#: Directory of the clips inside the worker's workspace; ``clip_path`` starts with it.
CLIPS_DIR = "clips"


def clip_filename(recording_id: uuid.UUID, start_s: float, end_s: float, label: str) -> str:
    """Name the clip of a detection: recording, the clip's span in milliseconds, species.

    The span is the clip's own, in seconds from the recording's start, not
    the pass's. It follows from the detection and ``clip_padding_s``, so
    analysing a recording again (a claim taken over) overwrites its clips
    instead of adding new ones.
    """
    species = re.sub(r"[^a-zA-Z0-9]", "", label)
    return f"{recording_id}_{round(start_s * 1000)}_{round(end_s * 1000)}_{species}.flac"


def partial_path(dest: Path) -> Path:
    """Name the temporary file a clip is written to: hidden, beside it, same extension."""
    return dest.with_name(f".{dest.stem}.part{dest.suffix}")


def remove_partial_clips(clips_dir: Path, modified_before: float) -> int:
    """Remove the temporary files of clips whose writing never finished.

    :func:`write_clip` writes under :func:`partial_path` and renames into
    place, so a worker killed in between leaves that file, which no detection
    ever names. Only such files directly in ``clips_dir`` are removed, and
    only those last modified before ``modified_before``: another worker may
    be writing one now.

    A finished clip stays, whether a detection names it or not. Deleting
    clips is the Janitor's (ADR-0040); a worker started beside a workspace
    whose database was set aside would otherwise remove every clip of that
    database.

    Args:
        clips_dir: The worker's clip directory.
        modified_before: Unix time; newer files are kept.

    Returns:
        The number of files removed.
    """
    removed = 0
    for path in clips_dir.iterdir():
        if not (path.name.startswith(".") and path.name.endswith((".part.flac", ".part.wav"))):
            continue
        try:
            if not path.is_file() or path.stat().st_mtime >= modified_before:
                continue
            path.unlink()
            removed += 1
        except FileNotFoundError:
            continue
    return removed


def write_clip(source: Path, dest: Path, start_s: float, end_s: float) -> bool:
    """Copy ``[start_s, end_s)`` of a recording into a file of its own.

    The clip is written whole or not at all: under a hidden temporary name
    beside ``dest`` that keeps the extension (the format follows it), renamed
    into place only when complete; on any failure the temporary file is
    removed. A detection whose clip failed is stored without ``clip_path``, so
    no row could ever lead the Janitor to a partial file.

    Args:
        source: The raw recording.
        dest: The clip to write.
        start_s: Start of the clip in the recording; clamped to its start.
        end_s: End of the clip in the recording; clamped to its end.

    Returns:
        ``True`` if ``dest`` now holds the clip.
    """
    tmp = partial_path(dest)
    try:
        with sf.SoundFile(str(source)) as audio:
            start = max(0, round(start_s * audio.samplerate))
            stop = min(audio.frames, round(end_s * audio.samplerate))
            if stop <= start:
                return False
            # Integer PCM is read and written as integers, so no sample changes
            dtype = "int32" if audio.subtype.startswith("PCM_") else "float32"
            audio.seek(start)
            samples = audio.read(stop - start, dtype=dtype, always_2d=True)
            if dest.suffix.lower() == ".flac":
                flac_subtype = "PCM_24" if audio.subtype in ("PCM_24", "PCM_32") else "PCM_16"
                sf.write(
                    str(tmp),
                    samples,
                    audio.samplerate,
                    format="FLAC",
                    subtype=flac_subtype,
                    compression_level=0.625,
                )
            else:
                sf.write(str(tmp), samples, audio.samplerate, subtype=audio.subtype)
        os.replace(tmp, dest)
        return True
    except Exception as e:
        tmp.unlink(missing_ok=True)
        log.warning("bats.clip_extraction_failed", error=str(e), path=str(dest))
        return False
