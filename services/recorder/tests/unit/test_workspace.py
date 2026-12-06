"""Unit tests for silvasonic.recorder.workspace module."""

import os
import re
from pathlib import Path

import pytest


@pytest.mark.unit
class TestEnsureWorkspace:
    """Tests for ensure_workspace()."""

    def test_creates_all_directories(self, tmp_path: Path) -> None:
        """All four expected directories are created."""
        from silvasonic.recorder.workspace import ensure_workspace

        ensure_workspace(tmp_path)

        assert (tmp_path / "data" / "raw").is_dir()
        assert (tmp_path / "data" / "processed").is_dir()
        assert (tmp_path / ".buffer" / "raw").is_dir()
        assert (tmp_path / ".buffer" / "processed").is_dir()

    def test_idempotent(self, tmp_path: Path) -> None:
        """Calling twice does not raise or change existing dirs."""
        from silvasonic.recorder.workspace import ensure_workspace

        ensure_workspace(tmp_path)

        # Create a file inside to verify it persists
        marker = tmp_path / "data" / "raw" / "test.txt"
        marker.write_text("keep me")

        ensure_workspace(tmp_path)

        assert marker.read_text() == "keep me"

    def test_creates_nested_parents(self, tmp_path: Path) -> None:
        """Works with a nested base path that doesn't exist yet."""
        from silvasonic.recorder.workspace import ensure_workspace

        deep = tmp_path / "a" / "b" / "c"
        ensure_workspace(deep)

        assert (deep / "data" / "raw").is_dir()
        assert (deep / ".buffer" / "processed").is_dir()

    def test_promotes_orphan_segments_from_buffer(self, tmp_path: Path) -> None:
        """Orphan WAVs in .buffer/ are promoted to data/ on startup."""
        from silvasonic.recorder.workspace import ensure_workspace

        # Simulate a previous crash: WAV files left in .buffer/
        for subdir in ("data/raw", "data/processed", ".buffer/raw", ".buffer/processed"):
            (tmp_path / subdir).mkdir(parents=True)

        orphan_raw = tmp_path / ".buffer" / "raw" / "orphan1.wav"
        orphan_proc = tmp_path / ".buffer" / "processed" / "orphan2.wav"
        orphan_raw.write_text("raw orphan")
        orphan_proc.write_text("processed orphan")

        ensure_workspace(tmp_path)

        # Orphans should be moved to data/
        assert not orphan_raw.exists()
        assert not orphan_proc.exists()
        assert (tmp_path / "data" / "raw" / "orphan1.wav").read_text() == "raw orphan"
        assert (tmp_path / "data" / "processed" / "orphan2.wav").read_text() == "processed orphan"


def _write_wav(path: Path, seconds: float, rate: int = 48000) -> None:
    import wave

    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\x00\x00" * int(rate * seconds))


# The Indexer's filename pattern (ADR-0011), as silvasonic.processor.indexer has it
_INDEXED_NAME = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z_\d+s_[a-f0-9]{8}_\d{8}(_unsynced)?\.wav$"
)


@pytest.mark.unit
class TestRescuedSegmentNames:
    """Orphans from .buffer/ get the name the Indexer registers (P-07)."""

    def _orphans(self, base: Path, seconds: float = 4.0) -> None:
        for stream, rate in (("raw", 384000), ("processed", 48000)):
            buffer_dir = base / ".buffer" / stream
            buffer_dir.mkdir(parents=True)
            _write_wav(buffer_dir / "1a2b3c4d_00000042.wav", seconds, rate)
            # Closed at the same moment: 2026-11-25 21:00:14 UTC
            os.utime(buffer_dir / "1a2b3c4d_00000042.wav", (1_795_640_414, 1_795_640_414))

    def test_both_streams_get_the_promoters_name(self, tmp_path: Path) -> None:
        """Start = mtime minus the audio held; the configured duration; one name for both."""
        from silvasonic.recorder.workspace import ensure_workspace

        self._orphans(tmp_path)
        ensure_workspace(tmp_path, segment_duration_s=10, clock_state=lambda: True)

        expected = "2026-11-25T21-00-10Z_10s_1a2b3c4d_00000042.wav"
        assert [p.name for p in (tmp_path / "data" / "raw").iterdir()] == [expected]
        assert [p.name for p in (tmp_path / "data" / "processed").iterdir()] == [expected]
        assert _INDEXED_NAME.match(expected)
        assert not list((tmp_path / ".buffer").rglob("*.wav"))

    def test_unsynchronised_clock_marks_the_name(self, tmp_path: Path) -> None:
        """Named while the clock is not synchronised: the ``_unsynced`` marker."""
        from silvasonic.recorder.workspace import ensure_workspace

        self._orphans(tmp_path)
        ensure_workspace(tmp_path, segment_duration_s=10, clock_state=lambda: False)

        (rescued,) = (tmp_path / "data" / "raw").iterdir()
        assert rescued.name.endswith("_00000042_unsynced.wav")
        assert _INDEXED_NAME.match(rescued.name)

    def test_an_unfinalised_orphan_is_read_and_logged_once(self, tmp_path: Path) -> None:
        """Gate run 30: one orphan logged ``segment.header_unfinalized`` twice."""
        from unittest.mock import patch

        from silvasonic.recorder import ffmpeg_pipeline
        from silvasonic.recorder.workspace import ensure_workspace

        self._orphans(tmp_path)
        for wav in (tmp_path / ".buffer").rglob("*.wav"):
            data = bytearray(wav.read_bytes())
            data[40:44] = (0xFFFFFFFF).to_bytes(4, "little")  # FFmpeg died: no trailer
            wav.write_bytes(bytes(data))
            os.utime(wav, (1_795_640_414, 1_795_640_414))

        with patch.object(ffmpeg_pipeline, "log") as log:
            ensure_workspace(tmp_path, segment_duration_s=10, clock_state=lambda: True)

        unfinalised = [
            c for c in log.warning.call_args_list if c.args[0] == "segment.header_unfinalized"
        ]
        assert len(unfinalised) == 2  # one per stream
        expected = "2026-11-25T21-00-10Z_10s_1a2b3c4d_00000042.wav"
        assert [p.name for p in (tmp_path / "data" / "raw").iterdir()] == [expected]

    def test_naming_failure_never_stops_the_start(self, tmp_path: Path) -> None:
        """If naming fails the orphan still leaves .buffer/ under its own name."""
        from silvasonic.recorder.workspace import ensure_workspace

        self._orphans(tmp_path)

        def broken_clock() -> bool:
            raise OSError("adjtimex")

        ensure_workspace(tmp_path, clock_state=broken_clock)

        assert (tmp_path / "data" / "raw" / "1a2b3c4d_00000042.wav").exists()
        assert not list((tmp_path / ".buffer").rglob("*.wav"))


@pytest.mark.unit
class TestOrphansAreDurable:
    """An orphan is synced before its move and its new directory after, like a segment."""

    def test_orphan_is_synced_file_then_directory(self, tmp_path: Path) -> None:
        from unittest.mock import patch

        from silvasonic.recorder import workspace
        from silvasonic.recorder.durable import DurableMover

        (tmp_path / ".buffer" / "raw").mkdir(parents=True)
        orphan = tmp_path / ".buffer" / "raw" / "orphan1.wav"
        orphan.write_text("raw orphan")
        synced: list[tuple[str, bool]] = []

        def record(path: Path, *, directory: bool) -> None:
            synced.append((path.name, directory))

        mover = DurableMover("orphans", fsync=record)
        with patch.object(workspace, "log"):
            workspace.ensure_workspace(tmp_path, mover=mover)
            assert mover.wait_idle(5)

        assert synced == [("orphan1.wav", False), ("raw", True)]
        assert (tmp_path / "data" / "raw" / "orphan1.wav").exists()

    def test_a_slow_disk_does_not_delay_the_start(self, tmp_path: Path) -> None:
        """Several orphans on a disk that takes 1 s per sync: the rescue waits for none."""
        import time
        from unittest.mock import patch

        from silvasonic.recorder import workspace
        from silvasonic.recorder.durable import DurableMover

        for stream in ("raw", "processed"):
            buffer_dir = tmp_path / ".buffer" / stream
            buffer_dir.mkdir(parents=True)
            for seq in range(4):
                _write_wav(buffer_dir / f"1a2b3c4d_{seq:08d}.wav", 0.5)
        synced: list[Path] = []

        def slow(path: Path, *, directory: bool) -> None:
            time.sleep(1.0)
            synced.append(path)

        mover = DurableMover("orphans", fsync=slow)
        started = time.monotonic()
        with patch.object(workspace, "log"):
            workspace.ensure_workspace(tmp_path, clock_state=lambda: True, mover=mover)
        took = time.monotonic() - started

        assert took < 0.5  # eight orphans would take 16 s of syncs
        assert len(list((tmp_path / "data").rglob("*.wav"))) == 8
        assert not list((tmp_path / ".buffer").rglob("*.wav"))
        assert mover.sync_pending  # the syncs go on in the background


@pytest.mark.unit
class TestEmptyOrphans:
    """An orphan without audio is not passed on as a segment (review L5)."""

    def test_zero_bytes_and_header_only_are_removed(self, tmp_path: Path) -> None:
        import wave

        from silvasonic.recorder.workspace import ensure_workspace

        buffer_dir = tmp_path / ".buffer" / "raw"
        buffer_dir.mkdir(parents=True)
        (buffer_dir / "1a2b3c4d_00000001.wav").write_bytes(b"")
        with wave.open(str(buffer_dir / "1a2b3c4d_00000002.wav"), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(48000)
        _write_wav(buffer_dir / "1a2b3c4d_00000003.wav", 0.5)

        ensure_workspace(tmp_path, clock_state=lambda: True)

        assert not list(buffer_dir.iterdir())
        (kept,) = (tmp_path / "data" / "raw").iterdir()
        assert kept.name.endswith("_00000003.wav")


@pytest.mark.unit
class TestRecordedName:
    """A file whose move a power cut undid gets back the name it had (review L3)."""

    def test_the_recorded_name_wins_over_the_clock(self, tmp_path: Path) -> None:
        from silvasonic.recorder.durable import TARGET_XATTR
        from silvasonic.recorder.workspace import ensure_workspace

        buffer_dir = tmp_path / ".buffer" / "raw"
        buffer_dir.mkdir(parents=True)
        orphan = buffer_dir / "1a2b3c4d_00000042.wav"
        _write_wav(orphan, 4.0)
        listed = "2026-11-25T21-00-10Z_10s_1a2b3c4d_00000042.wav"
        try:
            os.setxattr(orphan, TARGET_XATTR, listed.encode())
        except OSError:
            pytest.skip("filesystem without user xattrs")

        # The clock is unsynchronised after the cut; the name was given before it.
        ensure_workspace(tmp_path, segment_duration_s=10, clock_state=lambda: False)

        assert [p.name for p in (tmp_path / "data" / "raw").iterdir()] == [listed]

    def _orphan(self, tmp_path: Path, recorded: bytes) -> Path:
        from silvasonic.recorder.durable import TARGET_XATTR

        buffer_dir = tmp_path / ".buffer" / "raw"
        buffer_dir.mkdir(parents=True)
        orphan = buffer_dir / "1a2b3c4d_00000042.wav"
        _write_wav(orphan, 4.0)
        try:
            os.setxattr(orphan, TARGET_XATTR, recorded)
        except OSError:
            pytest.skip("filesystem without user xattrs")
        return orphan

    def test_a_name_of_another_segment_is_not_taken(self, tmp_path: Path) -> None:
        """A recorded name for another run or sequence falls back to the mtime name."""
        from silvasonic.recorder.workspace import ensure_workspace

        self._orphan(tmp_path, b"2026-11-25T21-00-10Z_10s_1a2b3c4d_00000041.wav")

        ensure_workspace(tmp_path, segment_duration_s=10, clock_state=lambda: True)

        (rescued,) = (tmp_path / "data" / "raw").iterdir()
        assert rescued.name.endswith("_10s_1a2b3c4d_00000042.wav")
        assert rescued.name != "2026-11-25T21-00-10Z_10s_1a2b3c4d_00000041.wav"

    def test_a_file_in_data_is_never_overwritten(self, tmp_path: Path) -> None:
        """The recorded name is taken: the orphan is named from its mtime instead."""
        from silvasonic.recorder.workspace import ensure_workspace

        listed = "2026-11-25T21-00-10Z_10s_1a2b3c4d_00000042.wav"
        self._orphan(tmp_path, listed.encode())
        data_dir = tmp_path / "data" / "raw"
        data_dir.mkdir(parents=True)
        (data_dir / listed).write_bytes(b"already there")

        ensure_workspace(tmp_path, segment_duration_s=10, clock_state=lambda: True)

        assert (data_dir / listed).read_bytes() == b"already there"
        names = sorted(p.name for p in data_dir.iterdir())
        assert len(names) == 2 and all(n.endswith("_1a2b3c4d_00000042.wav") for n in names)

    def test_both_names_taken_keeps_the_orphan_aside(self, tmp_path: Path) -> None:
        """Neither name is free: the orphan stays in .buffer/ under a name no promoter takes."""
        from unittest.mock import patch

        from silvasonic.recorder import workspace

        listed = "2026-11-25T21-00-10Z_10s_1a2b3c4d_00000042.wav"
        orphan = self._orphan(tmp_path, listed.encode())
        data_dir = tmp_path / "data" / "raw"
        data_dir.mkdir(parents=True)
        (data_dir / listed).write_bytes(b"already there")

        def same_name(*args: object, **kwargs: object) -> str:
            return listed

        with patch.object(workspace, "_rescued_name", same_name), patch.object(workspace, "log"):
            workspace.ensure_workspace(tmp_path, segment_duration_s=10, clock_state=lambda: True)

        assert (data_dir / listed).read_bytes() == b"already there"
        assert not orphan.exists()
        assert orphan.with_name(f"{orphan.name}.collision").exists()


@pytest.mark.unit
class TestRescueNeverStopsTheStart:
    """No failure of one orphan's move stops the start of recording (N-M2)."""

    def test_a_failing_move_is_logged_and_skipped(self, tmp_path: Path) -> None:
        from unittest.mock import MagicMock, patch

        from silvasonic.recorder import workspace

        buffer_dir = tmp_path / ".buffer" / "raw"
        buffer_dir.mkdir(parents=True)
        _write_wav(buffer_dir / "1a2b3c4d_00000000.wav", 0.5)
        mover = MagicMock()
        mover.move.side_effect = RuntimeError("helper thread refused")

        with patch.object(workspace, "log") as log:
            workspace.ensure_workspace(tmp_path, clock_state=lambda: True, mover=mover)

        assert (tmp_path / "data" / "raw").is_dir()
        assert [c.args[0] for c in log.exception.call_args_list] == ["workspace.orphan_move_failed"]

    def test_no_helper_thread_still_promotes(self, tmp_path: Path) -> None:
        import threading
        from unittest.mock import patch

        from silvasonic.recorder import durable, workspace

        buffer_dir = tmp_path / ".buffer" / "raw"
        buffer_dir.mkdir(parents=True)
        _write_wav(buffer_dir / "1a2b3c4d_00000000.wav", 0.5)

        with (
            patch.object(threading.Thread, "start", side_effect=RuntimeError("no thread")),
            patch.object(durable, "log"),
            patch.object(workspace, "log"),
        ):
            workspace.ensure_workspace(tmp_path, clock_state=lambda: True)

        assert len(list((tmp_path / "data" / "raw").glob("*.wav"))) == 1
