"""Which files of a recording go to the archive (ADR-0040 §2.2).

Pure decision over what the work poller read; no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from silvasonic.core.archive import AUDIBLE_MAX_RATE_HZ, Stream
from silvasonic.core.schemas.settings import ArchiveSettings
from silvasonic.processor.modules.work_poller import PendingRecording


@dataclass(frozen=True)
class FileChoice:
    """One file the archive wants."""

    stream: Stream
    path: Path


def judged_silent(recording: PendingRecording, archive: ArchiveSettings) -> bool:
    """Whether the raw file stays out: opted-in microphone, bat worker found it silent.

    Silent needs a finished analysis whose activity trigger did not fire and
    whose model found nothing, both recorded.  A failed, missing or
    unfinished analysis is not silent, nor is a finished one that lacks
    either field: unknown is not silent, and the file goes up.
    """
    return (
        recording.hardware_id in archive.release_silent
        and recording.sample_rate_hz > AUDIBLE_MAX_RATE_HZ
        and recording.bat_state == "done"
        and recording.bat_activity is False
        and recording.bat_detection_count == 0
    )


def select_files(recording: PendingRecording, archive: ArchiveSettings) -> list[FileChoice]:
    """The files of ``recording`` the archive wants now (ADR-0040 §2.2, ADR-0051).

    The lossless ``raw`` stream goes up unless an opted-in microphone's bat
    analysis judged it silent (:func:`judged_silent`). The ``processed`` (48 kHz)
    stream is deterministically derivable from lossless ``raw`` and is therefore
    only uploaded when ``raw`` is released silent. Files already uploaded are
    left out.
    """
    choices: list[FileChoice] = []
    if not judged_silent(recording, archive):
        choices.append(FileChoice("raw", recording.raw_path))
    elif recording.processed_path is not None:
        choices.append(FileChoice("processed", recording.processed_path))
    return [c for c in choices if c.stream not in recording.uploaded_streams]
