"""Unit tests for cutting clips out of raw recordings."""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest
import soundfile as sf
from silvasonic.bats.clips import (
    CLIPS_DIR,
    clip_filename,
    partial_path,
    remove_partial_clips,
    write_clip,
)
from silvasonic.bats.spectrogram import SAMPLE_RATE


@pytest.mark.unit
class TestClipFilename:
    """The name of a clip follows from its detection."""

    def test_format(self) -> None:
        recording_id = uuid.UUID("0193a1b2-0000-7000-8000-000000000001")
        name = clip_filename(recording_id, 3.0, 4.524, "Pipistrellus pipistrellus")
        assert name == f"{recording_id}_3000_4524_Pipistrelluspipistrellus.flac"

    def test_same_detection_same_name(self) -> None:
        """A recording analysed again overwrites its clips."""
        recording_id = uuid.uuid4()
        first = clip_filename(recording_id, 1.0, 2.024, "Nyctalus noctula")
        assert first == clip_filename(recording_id, 1.0, 2.024, "Nyctalus noctula")

    def test_species_are_told_apart(self) -> None:
        recording_id = uuid.uuid4()
        assert clip_filename(recording_id, 1.0, 2.0, "Nyctalus noctula") != clip_filename(
            recording_id, 1.0, 2.0, "Nyctalus leisleri"
        )

    def test_no_path_separator_from_a_label(self) -> None:
        name = clip_filename(uuid.uuid4(), 0.0, 1.0, "../../etc/passwd")
        assert "/" not in name
        assert ".." not in name.removesuffix(".wav")

    def test_clips_directory(self) -> None:
        assert CLIPS_DIR == "clips"


def _file(directory: Path, name: str, age_s: float) -> Path:
    path = directory / name
    path.write_bytes(b"RIFF")
    moment = time.time() - age_s
    os.utime(path, (moment, moment))
    return path


@pytest.mark.unit
class TestRemovePartialClips:
    """Only what a killed clip write left behind is removed."""

    def test_an_old_partial_clip_is_removed(self, tmp_path: Path) -> None:
        part = _file(tmp_path, partial_path(tmp_path / "a_0_1024_Nyctalusnoctula.wav").name, 3600)
        assert part.name == ".a_0_1024_Nyctalusnoctula.part.wav"
        assert remove_partial_clips(tmp_path, time.time() - 600) == 1
        assert not part.exists()

    def test_a_recent_partial_clip_stays(self, tmp_path: Path) -> None:
        """Another worker may be writing it now."""
        part = _file(tmp_path, ".a_0_1024_Nyctalusnoctula.part.wav", 60)
        assert remove_partial_clips(tmp_path, time.time() - 600) == 0
        assert part.exists()

    def test_a_finished_clip_stays_however_old(self, tmp_path: Path) -> None:
        """Whether a detection names it is the Janitor's question, not the worker's."""
        clip = _file(tmp_path, "a_0_1024_Nyctalusnoctula.wav", 30 * 86400)
        assert remove_partial_clips(tmp_path, time.time() - 600) == 0
        assert clip.exists()

    def test_other_files_and_directories_stay(self, tmp_path: Path) -> None:
        note = _file(tmp_path, "notes.part.wav", 3600)
        hidden = _file(tmp_path, ".hidden.wav", 3600)
        (tmp_path / ".sub.part.wav").mkdir()
        assert remove_partial_clips(tmp_path, time.time() - 600) == 0
        assert note.exists() and hidden.exists()
        assert (tmp_path / ".sub.part.wav").is_dir()


@pytest.mark.unit
class TestWriteClip:
    """A clip holds the recording's own samples."""

    def test_samples_are_copied_unchanged(self, synth: Any, tmp_path: Path) -> None:
        source = synth.write_wav(tmp_path / "rec.wav", synth.with_calls(2.0, [1.0]))
        dest = tmp_path / "clip.wav"

        assert write_clip(source, dest, 0.5, 1.5)

        original, rate = sf.read(str(source), dtype="int16")
        clip, clip_rate = sf.read(str(dest), dtype="int16")
        assert clip_rate == rate == SAMPLE_RATE
        assert np.array_equal(clip, original[SAMPLE_RATE // 2 : 3 * SAMPLE_RATE // 2])

    def test_sample_format_is_kept(self, synth: Any, tmp_path: Path) -> None:
        for subtype in ("PCM_16", "PCM_24", "FLOAT"):
            source = synth.write_wav(tmp_path / f"{subtype}.wav", synth.noise(0.5), subtype=subtype)
            dest = tmp_path / f"clip_{subtype}.wav"
            assert write_clip(source, dest, 0.1, 0.3)
            assert sf.info(str(dest)).subtype == subtype
            original, _ = sf.read(str(source), dtype="float64")
            clip, _ = sf.read(str(dest), dtype="float64")
            start = round(0.1 * SAMPLE_RATE)
            assert np.array_equal(clip, original[start : start + len(clip)])

    def test_span_is_clamped_to_the_recording(self, synth: Any, tmp_path: Path) -> None:
        """Padding before the start or after the end is cut off."""
        source = synth.write_wav(tmp_path / "rec.wav", synth.noise(1.0))
        dest = tmp_path / "clip.wav"
        assert write_clip(source, dest, -0.25, 1.25)
        assert sf.info(str(dest)).frames == SAMPLE_RATE

    def test_empty_span_writes_nothing(self, synth: Any, tmp_path: Path) -> None:
        source = synth.write_wav(tmp_path / "rec.wav", synth.noise(1.0))
        dest = tmp_path / "clip.wav"
        assert not write_clip(source, dest, 2.0, 3.0)
        assert not dest.exists()

    def test_missing_source(self, tmp_path: Path) -> None:
        dest = tmp_path / "clip.wav"
        assert not write_clip(tmp_path / "gone.wav", dest, 0.0, 1.0)
        assert list(tmp_path.iterdir()) == []

    def test_failed_write_leaves_no_file(self, synth: Any, tmp_path: Path) -> None:
        """A write that fails half-way (a full disk) leaves neither clip nor temp file."""
        source = synth.write_wav(tmp_path / "rec.wav", synth.noise(1.0))
        clips = tmp_path / "clips"
        clips.mkdir()

        def failing_write(path: str, *args: Any, **kwargs: Any) -> None:
            Path(path).write_bytes(b"RIFF")  # the header made it, the samples did not
            raise OSError("No space left on device")

        with patch("silvasonic.bats.clips.sf.write", side_effect=failing_write):
            assert not write_clip(source, clips / "clip.wav", 0.0, 0.5)
        assert list(clips.iterdir()) == []

    def test_existing_clip_is_replaced(self, synth: Any, tmp_path: Path) -> None:
        source = synth.write_wav(tmp_path / "rec.wav", synth.noise(1.0))
        dest = tmp_path / "clip.wav"
        dest.write_bytes(b"old")
        assert write_clip(source, dest, 0.0, 0.5)
        assert sf.info(str(dest)).frames == SAMPLE_RATE // 2
        assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []
