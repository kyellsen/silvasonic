"""Clips: the audio of a detection, cut out of the raw recording.

A bat detection is checked by eye on its spectrogram, so the clip keeps the
recording's own samples: same rate, same sample format, nothing resampled or
rescaled. It outlives the raw recording, which the Janitor deletes first.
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
    """Name the clip of a detection: recording, span in milliseconds, species.

    The name follows from the detection alone, so analysing a recording again
    (a claim taken over) overwrites its clips instead of adding new ones.
    """
    species = re.sub(r"[^a-zA-Z0-9]", "", label)
    return f"{recording_id}_{round(start_s * 1000)}_{round(end_s * 1000)}_{species}.wav"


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
    tmp = dest.with_name(f".{dest.stem}.part{dest.suffix}")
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
            sf.write(str(tmp), samples, audio.samplerate, subtype=audio.subtype)
        os.replace(tmp, dest)
        return True
    except Exception as e:
        tmp.unlink(missing_ok=True)
        log.warning("bats.clip_extraction_failed", error=str(e), path=str(dest))
        return False
