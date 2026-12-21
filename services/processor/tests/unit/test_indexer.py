"""Unit tests for the Indexer module.

Tests WAV metadata extraction, path parsing, timestamp parsing,
idempotency, and workspace scanning — all without a real DB.
"""

from __future__ import annotations

import os
import time
import uuid
import wave
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from silvasonic.processor import indexer

MIC_ID = uuid.UUID("0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f")


def _create_wav(
    path: Path, *, duration_s: float = 1.0, sample_rate_hz: int = 48000, channels: int = 1
) -> None:
    """Create a minimal valid WAV file for testing."""
    n_frames = int(duration_s * sample_rate_hz)
    with wave.open(str(path), "w") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)  # 16-bit
        wf.setframerate(sample_rate_hz)
        # Write silence (zeros)
        wf.writeframes(b"\x00\x00" * channels * n_frames)


def _candidates(recordings_dir: Path, state: indexer.IndexerState | None = None) -> list[Path]:
    """List the workspace the way a cycle does; return the new files of every segment."""
    state = state if state is not None else indexer.IndexerState()
    state.refresh(recordings_dir)
    return [
        recordings_dir / segment.path(stream)
        for segment in state.segments()
        for stream in sorted(segment.new)
    ]


def _compiled_params(statement: Any) -> dict[str, Any]:
    """The bound parameters of an INSERT or UPDATE the indexer sent."""
    from sqlalchemy.dialects import sqlite

    return statement.compile(dialect=sqlite.dialect()).params


@pytest.mark.unit
class TestScanWorkspace:
    """Verify workspace listing logic."""

    def test_discovers_processed_wavs(self, tmp_path: Path) -> None:
        """Listing finds WAV files in */data/processed/ directories."""
        dev_dir = tmp_path / "mic-01" / "data" / "processed"
        dev_dir.mkdir(parents=True)
        wav = dev_dir / "2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav"
        _create_wav(wav)

        result = _candidates(tmp_path)
        assert result == [wav]

    def test_buffer_dir_excluded(self, tmp_path: Path) -> None:
        """Files in .buffer/ directories are never returned."""
        buf_dir = tmp_path / "mic-01" / ".buffer" / "processed"
        buf_dir.mkdir(parents=True)
        _create_wav(buf_dir / "2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav")

        assert _candidates(tmp_path) == []

    def test_only_data_dir_scanned(self, tmp_path: Path) -> None:
        """Only */data/{processed,raw}/*.wav is matched, not stray files."""
        # File in root — should not match
        _create_wav(tmp_path / "stray.wav")

        assert _candidates(tmp_path) == []

    def test_missing_recordings_dir_lists_nothing(self, tmp_path: Path) -> None:
        """A workspace that does not exist (yet) is an empty workspace."""
        assert _candidates(tmp_path / "absent") == []

    def test_multiple_workspaces_discovered(self, tmp_path: Path) -> None:
        """Files from multiple microphone directories are all discovered."""
        for name in ("mic-01", "mic-02"):
            d = tmp_path / name / "data" / "processed"
            d.mkdir(parents=True)
            _create_wav(d / "2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav")

        assert len(_candidates(tmp_path)) == 2

    def test_stream_named_by_its_directory_not_the_base_path(self, tmp_path: Path) -> None:
        """A base path with a ``raw`` or ``processed`` component misleads nothing (P-17)."""
        recordings_dir = tmp_path / "processed" / "raw"
        raw_dir = recordings_dir / "mic-01" / "data" / "raw"
        raw_dir.mkdir(parents=True)
        _create_wav(raw_dir / "2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav")

        state = indexer.IndexerState()
        state.refresh(recordings_dir)
        (segment,) = state.segments()

        assert segment.new == {indexer.RAW}
        assert segment.raw_path == (
            "mic-01/data/raw/2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav"
        )


@pytest.mark.unit
class TestParseTimestamp:
    """Verify timestamp extraction from filenames."""

    @pytest.mark.parametrize(
        ("filename", "expected_ts"),
        [
            # Standard segment
            (
                "2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav",
                datetime(2026, 3, 26, 1, 35, 0, tzinfo=UTC),
            ),
            # Segment with 0s and max seq
            (
                "2026-01-01T00-00-00Z_30s_1a2b3c4d_99999999.wav",
                datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
            ),
            # Maximum limits format and leap year timing
            (
                "2028-02-29T23-59-59Z_15s_ffffffff_00000000.wav",
                datetime(2028, 2, 29, 23, 59, 59, tzinfo=UTC),
            ),
        ],
    )
    def test_valid_filenames(self, filename: str, expected_ts: datetime) -> None:
        """Parse ISO-timestamp correctly from various valid v0.6 component combinations."""
        ts = indexer.parse_timestamp(filename)
        assert ts == expected_ts

    def test_invalid_format_raises(self) -> None:
        """Non-matching filename raises ValueError."""
        with pytest.raises(ValueError):
            indexer.parse_timestamp("not_a_timestamp.wav")

    def test_parse_timestamp_warns_on_1970(self) -> None:
        """A timestamp with a pre-NTP year logs a warning but parses successfully."""
        from unittest.mock import patch

        with patch("silvasonic.processor.indexer.log.warning") as mock_warn:
            ts = indexer.parse_timestamp("1970-01-01T00-01-05Z_10s_1a2b3c4d_00000000.wav")
            assert ts.year == 1970
            mock_warn.assert_called_once()
            assert mock_warn.call_args[1]["year"] == 1970


@pytest.mark.unit
class TestClockMarker:
    """Segments named with an unsynchronised clock carry a suffix (Issue 002)."""

    def test_marked_segment_parses_and_flags(self) -> None:
        """The suffix leaves the timestamp intact and sets the flag."""
        name = "2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000_unsynced.wav"
        assert indexer.parse_timestamp(name) == datetime(2026, 3, 26, 1, 35, 0, tzinfo=UTC)
        assert indexer.is_clock_synced(name) is False

    def test_plain_segment_is_synced(self) -> None:
        """Names without the suffix, the normal case, are trusted."""
        assert indexer.is_clock_synced("2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav") is True

    def test_unknown_suffix_rejected(self) -> None:
        """Only the documented suffix is accepted."""
        with pytest.raises(ValueError):
            indexer.is_clock_synced("2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000_x.wav")

    async def test_marker_reaches_the_insert(self, tmp_path: Path) -> None:
        """The indexer stores the flag with the recording."""
        dev_dir = tmp_path / "mic-01" / "data" / "raw"
        dev_dir.mkdir(parents=True)
        _create_wav(dev_dir / "2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000_unsynced.wav")

        microphone_result = MagicMock()
        microphone_result.fetchone.return_value = (MIC_ID,)
        exists_result = MagicMock()
        exists_result.all.return_value = []
        session = AsyncMock()
        session.execute = AsyncMock(side_effect=[exists_result, microphone_result, MagicMock()])

        result = await indexer.index_recordings(session, tmp_path)

        assert result.new == 1
        insert_params = _compiled_params(session.execute.await_args_list[-1].args[0])
        assert insert_params["clock_synced"] is False
        assert insert_params["microphone_id"] == MIC_ID


@pytest.mark.unit
class TestExtractMetadata:
    """Verify WAV metadata extraction via soundfile."""

    def test_wav_metadata_extraction(self, tmp_path: Path) -> None:
        """Extracted metadata matches the synthetic WAV properties."""
        wav = tmp_path / "test.wav"
        _create_wav(wav, duration_s=2.0, sample_rate_hz=48000, channels=2)

        meta = indexer.extract_metadata(wav)
        assert meta.sample_rate_hz == 48000
        assert meta.channels == 2
        assert abs(meta.duration_s - 2.0) < 0.01
        assert meta.size_bytes > 0


@pytest.mark.unit
class TestCandidatePath:
    """A candidate's relative path is the one the database stores."""

    def test_rel_path_from_workspace_stream_and_name(self) -> None:
        """Workspace ``ultramic-01``, processed stream → ``ultramic-01/data/processed/seg.wav``."""
        candidate = indexer.Candidate("ultramic-01", indexer.PROCESSED, "seg.wav")
        assert candidate.rel_path == "ultramic-01/data/processed/seg.wav"


@pytest.mark.unit
class TestNativeSampleRate:
    """sample_rate_hz and channels are the microphone's native values."""

    async def _insert_params(
        self, tmp_path: Path, state: indexer.IndexerState | None = None
    ) -> dict[str, object]:
        session = AsyncMock()
        exists_result = MagicMock()
        exists_result.all.return_value = []
        microphone_result = MagicMock()
        microphone_result.fetchone.return_value = (MIC_ID,)
        session.execute = AsyncMock(side_effect=[exists_result, microphone_result, MagicMock()])
        result = await indexer.index_recordings(session, tmp_path, state=state)
        assert result.new == 1
        return _compiled_params(session.execute.await_args_list[-1].args[0])

    async def test_dual_stream_stores_raw_rate(self, tmp_path: Path) -> None:
        """Raw at 384 kHz stereo, processed at 48 kHz mono → 384000 Hz, 2 channels."""
        name = "2026-03-26T01-35-00Z_1s_1a2b3c4d_00000000.wav"
        for stream in ("raw", "processed"):
            (tmp_path / "mic-01" / "data" / stream).mkdir(parents=True)
        _create_wav(tmp_path / "mic-01/data/raw" / name, sample_rate_hz=384000, channels=2)
        _create_wav(tmp_path / "mic-01/data/processed" / name, sample_rate_hz=48000)

        params = await self._insert_params(tmp_path)

        assert params["sample_rate_hz"] == 384000
        assert params["channels"] == 2
        assert params["processed_path"] == f"mic-01/data/processed/{name}"
        assert params["raw_path"] == f"mic-01/data/raw/{name}"

    async def test_missing_raw_falls_back_to_processed(self, tmp_path: Path) -> None:
        """Once the raw file is overdue the processed file's header is the fallback."""
        name = "2026-03-26T01-35-00Z_1s_1a2b3c4d_00000000.wav"
        (tmp_path / "mic-01" / "data" / "processed").mkdir(parents=True)
        _create_wav(tmp_path / "mic-01/data/processed" / name, sample_rate_hz=48000)

        params = await self._insert_params(tmp_path, indexer.IndexerState(pair_grace_s=0))

        assert params["sample_rate_hz"] == 48000
        assert params["channels"] == 1
        assert params["raw_size_bytes"] == 0

    async def test_raw_only_stores_raw_rate(self, tmp_path: Path) -> None:
        """A raw-only microphone stores its raw file's rate."""
        name = "2026-03-26T01-35-00Z_1s_1a2b3c4d_00000000.wav"
        (tmp_path / "mic-01" / "data" / "raw").mkdir(parents=True)
        _create_wav(tmp_path / "mic-01/data/raw" / name, sample_rate_hz=96000)

        params = await self._insert_params(tmp_path)

        assert params["sample_rate_hz"] == 96000
        assert params["processed_path"] is None


@pytest.mark.unit
class TestIdempotency:
    """Verify that existing entries are skipped."""

    async def test_idempotent_skip_existing(self, tmp_path: Path) -> None:
        """File already in DB (mocked fetchone returns row) is not re-inserted."""
        dev_dir = tmp_path / "mic-01" / "data" / "processed"
        dev_dir.mkdir(parents=True)
        _create_wav(dev_dir / "2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav")

        # Mock session that says "row exists"
        mock_result = MagicMock()
        mock_result.all.return_value = [
            (
                "mic-01/data/raw/2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav",
                "mic-01/data/processed/2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav",
                96044,
            )
        ]

        session = AsyncMock()
        session.execute = AsyncMock(return_value=mock_result)
        session.commit = AsyncMock()

        result = await indexer.index_recordings(session, tmp_path)
        assert result.skipped == 1
        assert result.new == 0
        # commit should NOT be called (no new rows)
        session.commit.assert_not_called()


@pytest.mark.unit
class TestMicrophoneExistenceCheck:
    """Verify Indexer checks microphone existence before INSERT."""

    async def test_skips_file_when_microphone_not_registered(self, tmp_path: Path) -> None:
        """File for unregistered microphone is skipped, not errored.

        When the Controller hasn't registered a microphone yet, the Indexer
        must skip the file (not crash with FK violation) and count it
        as skipped — it's a transient timing issue, not a data problem.
        """
        dev_dir = tmp_path / "mic-01" / "data" / "raw"
        dev_dir.mkdir(parents=True)
        _create_wav(dev_dir / "2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav")

        # Mock: idempotency → not indexed
        idempotency_result = MagicMock()
        idempotency_result.all.return_value = []

        # Mock: microphone check → NOT in DB
        microphone_result = MagicMock()
        microphone_result.fetchone.return_value = None

        session = AsyncMock()
        session.execute = AsyncMock(side_effect=[idempotency_result, microphone_result])
        session.commit = AsyncMock()

        result = await indexer.index_recordings(session, tmp_path)

        assert result.skipped == 1
        assert result.new == 0
        assert result.errors == 0
        session.commit.assert_not_called()


@pytest.mark.unit
class TestUnregisteredMicrophoneThrottle:
    """A workspace without a registered microphone costs no query and no log per cycle (P-15)."""

    async def test_checked_again_only_after_a_minute(self, tmp_path: Path) -> None:
        """The second cycle neither queries nor logs; after a minute it checks again."""
        dev_dir = tmp_path / "ghost-01" / "data" / "raw"
        dev_dir.mkdir(parents=True)
        _create_wav(dev_dir / "2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav")
        session = AsyncMock()
        session.execute = AsyncMock(side_effect=[_exists_result([]), _microphone_result(None)])
        state = indexer.IndexerState()

        with patch.object(indexer.log, "info") as info:
            first = await indexer.index_recordings(session, tmp_path, state=state)
            session.execute.reset_mock()
            second = await indexer.index_recordings(session, tmp_path, state=state)

        assert first.skipped == 1
        assert second.skipped == 0
        session.execute.assert_not_called()
        logged = [c.args[0] for c in info.call_args_list]
        assert logged.count("indexer.microphone_not_registered") == 1
        later = time.monotonic() + indexer.UNREGISTERED_RECHECK_S
        assert [s.name for s in state.segments(now=later)] == [
            "2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav"
        ]


@pytest.mark.unit
class TestSkipFiles:
    """Verify error blacklist prevents re-processing of failed files."""

    async def test_skipped_file_not_reprocessed(self, tmp_path: Path) -> None:
        """Broken files are skipped without DB queries.

        Prevents the Indexer from retrying the same broken file every
        polling cycle, which would flood the logs with identical errors.
        """
        dev_dir = tmp_path / "mic-01" / "data" / "processed"
        dev_dir.mkdir(parents=True)
        _create_wav(dev_dir / "2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav")

        session = AsyncMock()
        session.execute = AsyncMock()
        session.commit = AsyncMock()

        state = indexer.IndexerState()
        state.broken.add("mic-01/data/processed/2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav")
        result = await indexer.index_recordings(session, tmp_path, state=state)

        assert result.new == 0
        assert result.errors == 0
        # No DB interaction at all for errored files
        session.execute.assert_not_called()
        session.commit.assert_not_called()


# ===================================================================
# Cost per cycle (known-file cache, batched existence check)
# ===================================================================


def _exists_result(rows: list[tuple[str, str | None, int]]) -> MagicMock:
    result = MagicMock()
    result.all.return_value = rows
    return result


def _microphone_result(microphone_id: uuid.UUID | None) -> MagicMock:
    result = MagicMock()
    result.fetchone.return_value = (microphone_id,) if microphone_id is not None else None
    return result


@pytest.mark.unit
class TestCyclesStayCheap:
    """A cycle lists and queries only what changed since the last one (P-01)."""

    async def test_known_files_cost_no_query(self, tmp_path: Path) -> None:
        """Once indexed, a file is skipped without touching the DB."""
        dev_dir = tmp_path / "mic-01" / "data" / "raw"
        dev_dir.mkdir(parents=True)
        _create_wav(dev_dir / "2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav")

        session = AsyncMock()
        session.execute = AsyncMock(
            side_effect=[_exists_result([]), _microphone_result(MIC_ID), MagicMock()]
        )
        state = indexer.IndexerState()

        first = await indexer.index_recordings(session, tmp_path, state=state)
        assert first.new == 1
        assert state.is_known("mic-01/data/raw/2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav")

        session.execute.reset_mock()
        second = await indexer.index_recordings(session, tmp_path, state=state)

        assert second.new == 0
        session.execute.assert_not_called()

    async def test_unchanged_directory_is_not_listed_again(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An idle cycle costs a ``stat`` per directory, no listing of its files."""
        dev_dir = tmp_path / "mic-01" / "data" / "processed"
        dev_dir.mkdir(parents=True)
        _create_wav(dev_dir / "2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav")
        # The listing is trusted once the last change is old enough
        old = 1_700_000_000_000_000_000
        os.utime(dev_dir, ns=(old, old))
        state = indexer.IndexerState()

        state.refresh(tmp_path)
        listed: list[str] = []
        monkeypatch.setattr(indexer.os, "listdir", lambda path: listed.append(str(path)) or [])
        state.refresh(tmp_path)

        assert listed == []
        assert state.listings == 1

    async def test_changed_directory_is_listed_again(self, tmp_path: Path) -> None:
        """A promoted file changes the directory's mtime and is found."""
        dev_dir = tmp_path / "mic-01" / "data" / "processed"
        dev_dir.mkdir(parents=True)
        old = 1_700_000_000_000_000_000
        os.utime(dev_dir, ns=(old, old))
        state = indexer.IndexerState()
        state.refresh(tmp_path)
        assert state.segments() == []

        _create_wav(dev_dir / "2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav")
        state.refresh(tmp_path)

        assert [s.name for s in state.segments()] == [
            "2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav"
        ]

    async def test_recent_change_is_not_trusted(self, tmp_path: Path) -> None:
        """A listing taken in the same clock tick as a change is taken again."""
        dev_dir = tmp_path / "mic-01" / "data" / "processed"
        dev_dir.mkdir(parents=True)
        state = indexer.IndexerState()

        state.refresh(tmp_path)
        state.refresh(tmp_path)

        assert state.listings == 2

    async def test_old_listing_is_renewed(self, tmp_path: Path) -> None:
        """Each directory is listed again after ``MAX_LISTING_AGE_S``, whatever its mtime."""
        dev_dir = tmp_path / "mic-01" / "data" / "processed"
        dev_dir.mkdir(parents=True)
        old = 1_700_000_000_000_000_000
        os.utime(dev_dir, ns=(old, old))
        state = indexer.IndexerState()
        state.refresh(tmp_path)

        with patch.object(
            indexer.time, "monotonic", return_value=time.monotonic() + indexer.MAX_LISTING_AGE_S
        ):
            state.refresh(tmp_path)

        assert state.listings == 2

    async def test_existing_files_checked_in_one_query(self, tmp_path: Path) -> None:
        """Many unseen files that the DB already holds cost a single query."""
        dev_dir = tmp_path / "mic-01" / "data" / "processed"
        dev_dir.mkdir(parents=True)
        rows: list[tuple[str, str | None, int]] = []
        for seq in range(50):
            name = f"2026-03-26T01-35-{seq:02d}Z_10s_1a2b3c4d_{seq:08d}.wav"
            _create_wav(dev_dir / name)
            rows.append((f"mic-01/data/raw/{name}", f"mic-01/data/processed/{name}", 96044))

        session = AsyncMock()
        session.execute = AsyncMock(return_value=_exists_result(rows))
        state = indexer.IndexerState()

        result = await indexer.index_recordings(session, tmp_path, state=state)

        assert result.skipped == 50
        assert session.execute.await_count == 1
        assert state.segments() == []

    async def test_deleted_files_leave_the_state(self, tmp_path: Path) -> None:
        """Files the Janitor removed are dropped, so the state stays bounded."""
        dev_dir = tmp_path / "mic-01" / "data" / "raw"
        dev_dir.mkdir(parents=True)
        wav = dev_dir / "2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav"
        _create_wav(wav)
        state = indexer.IndexerState()
        state.refresh(tmp_path)
        (segment,) = state.segments()
        state.mark_known(segment)
        assert state.is_known(segment.raw_path)

        wav.unlink()
        state.refresh(tmp_path)

        assert not state.is_known(segment.raw_path)

    async def test_failing_file_keeps_earlier_inserts(self, tmp_path: Path) -> None:
        """Each insert commits on its own; a later failure rolls back only itself."""
        dev_dir = tmp_path / "mic-01" / "data" / "raw"
        dev_dir.mkdir(parents=True)
        good = "2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav"
        bad = "2026-03-26T01-35-10Z_10s_1a2b3c4d_00000001.wav"
        _create_wav(dev_dir / good)
        (dev_dir / bad).write_bytes(b"corrupt")

        session = AsyncMock()
        session.execute = AsyncMock(
            side_effect=[_exists_result([]), _microphone_result(MIC_ID), MagicMock()]
        )
        state = indexer.IndexerState()

        result = await indexer.index_recordings(session, tmp_path, state=state)

        assert result.new == 1
        assert result.errors == 1
        session.commit.assert_awaited_once()
        # Two releases of the read lock before file I/O (ADR-0037), then the
        # failing file's own rollback, which comes last.
        assert session.rollback.await_count == 3
        assert session.method_calls[-1] == call.rollback()
        assert state.is_known(f"mic-01/data/raw/{good}")
        assert state.broken == {f"mic-01/data/raw/{bad}"}

    async def test_streaming_dirty_directory_reconciles_and_retries_after_db_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Large dirty sets stream in bounded chunks and retry cleanly on transient DB error."""
        from sqlalchemy.exc import OperationalError

        dev_dir = tmp_path / "mic-01" / "data" / "raw"
        dev_dir.mkdir(parents=True)
        names = [f"2026-03-26T01-35-{seq:02d}Z_10s_1a2b3c4d_{seq:08d}.wav" for seq in range(12)]
        for name in names:
            _create_wav(dev_dir / name)

        monkeypatch.setattr(indexer, "_DIRECT_PENDING_LIMIT", 4)
        monkeypatch.setattr(indexer, "_EXISTS_BATCH_SIZE", 5)

        state = indexer.IndexerState()
        # First attempt fails on DB query during streaming reconciliation
        failing_session = AsyncMock()
        failing_session.execute = AsyncMock(
            side_effect=OperationalError("SELECT ...", {}, Exception("database is locked"))
        )
        r_err = await indexer.index_recordings(failing_session, tmp_path, state=state)
        assert r_err.database_error == "OperationalError"
        assert state.known_count("mic-01", indexer.RAW) == 0

        # Retry succeeds: 11 files already in DB, 1 file new
        existing_set = {f"mic-01/data/raw/{n}" for n in names[:-1]}

        def _fake_execute(stmt: Any, params: Any = None) -> MagicMock:
            sql = str(stmt)
            if "WHERE raw_path IN" in sql:
                found = [(p, None, 96044) for p in params["paths"] if p in existing_set]
                return _exists_result(found)
            if "microphones" in sql:
                return _microphone_result(MIC_ID)
            res = MagicMock()
            res.rowcount = 1
            return res

        ok_session = AsyncMock()
        ok_session.execute = AsyncMock(side_effect=_fake_execute)
        r_ok = await indexer.index_recordings(ok_session, tmp_path, state=state)

        assert (r_ok.new, r_ok.skipped, r_ok.errors) == (1, 11, 0)
        assert state.known_count("mic-01", indexer.RAW) == 12
        assert state.segments() == []

    async def test_incremental_add_and_delete_cost_one_scan_and_o1_lookups(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M2: +1 segment or -20 deletions scans each changed dir once with O(1) DB lookups."""
        from silvasonic.core.database.models.system import Microphone
        from silvasonic.core.database.session import create_station_engine
        from sqlalchemy.ext.asyncio import async_sessionmaker

        db_path = tmp_path / "station.db"
        rec_dir = tmp_path / "recordings"
        raw_dir = rec_dir / "mic-01" / "data" / "raw"
        proc_dir = rec_dir / "mic-01" / "data" / "processed"
        raw_dir.mkdir(parents=True)
        proc_dir.mkdir(parents=True)

        engine = create_station_engine(db_path)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as session:
                session.add(
                    Microphone(
                        id=MIC_ID,
                        hardware_id="hw-m2",
                        name="M2 Mic",
                        serial_number="SN-M2",
                        model="Test",
                        connection_state="connected",
                        enrollment_state="enrolled",
                        enabled=True,
                        hardware={},
                        workspace_name="mic-01",
                    )
                )
                await session.commit()

            # Seed 5 000 existing dual-stream segments directly in DB and on disk
            from datetime import timedelta

            from silvasonic.core.database.models.recordings import Recording

            n_existing = 5_000
            start = datetime(2026, 11, 1, tzinfo=UTC)
            names: list[str] = []
            recs: list[Recording] = []
            raw_fd = os.open(raw_dir, os.O_RDONLY)
            proc_fd = os.open(proc_dir, os.O_RDONLY)
            try:
                for i in range(n_existing):
                    t = start + timedelta(seconds=10 * i)
                    name = f"{t:%Y-%m-%dT%H-%M-%S}Z_10s_1a2b3c4d_{i:08d}.wav"
                    names.append(name)
                    os.close(os.open(name, os.O_CREAT | os.O_WRONLY, 0o644, dir_fd=raw_fd))
                    os.close(os.open(name, os.O_CREAT | os.O_WRONLY, 0o644, dir_fd=proc_fd))
                    recs.append(
                        Recording(
                            started_at=t,
                            microphone_id=MIC_ID,
                            raw_path=f"mic-01/data/raw/{name}",
                            processed_path=f"mic-01/data/processed/{name}",
                            duration_s=10.0,
                            sample_rate_hz=48000,
                            channels=1,
                            raw_size_bytes=96044,
                            processed_size_bytes=96044,
                        )
                    )
            finally:
                os.close(raw_fd)
                os.close(proc_fd)
            async with factory() as session:
                session.add_all(recs)
                await session.commit()

            old_ns = 1_700_000_000_000_000_000
            os.utime(raw_dir, ns=(old_ns, old_ns))
            os.utime(proc_dir, ns=(old_ns, old_ns))

            state = indexer.IndexerState()
            async with factory() as session:
                r_cold = await indexer.index_recordings(session, rec_dir, state=state)
            assert (r_cold.new, r_cold.skipped, r_cold.errors) == (0, n_existing, 0)

            stream_scans: list[str] = []
            looked_up_paths: list[str] = []
            real_scandir = indexer.os.scandir
            real_existing = indexer._existing_rows

            def spy_scandir(path: Any = ".") -> Any:
                # indexer.os is the os module itself: teardown's rmtree passes a descriptor.
                if isinstance(path, int):
                    return real_scandir(path)
                s = os.fspath(path)
                if isinstance(s, bytes):
                    s = s.decode()
                if s.endswith(("/data/raw", "/data/processed")):
                    stream_scans.append(s)
                return real_scandir(path)

            async def spy_existing(session: Any, raw_paths: list[str]) -> Any:
                looked_up_paths.extend(raw_paths)
                return await real_existing(session, raw_paths)

            monkeypatch.setattr(indexer.os, "scandir", spy_scandir)
            monkeypatch.setattr(indexer, "_existing_rows", spy_existing)

            # Case 1: +1 new dual-stream segment -> 1 scan per changed dir, 1 DB path lookup
            new_t = start + timedelta(seconds=10 * n_existing)
            new_name = f"{new_t:%Y-%m-%dT%H-%M-%S}Z_10s_1a2b3c4d_{n_existing:08d}.wav"
            _create_wav(raw_dir / new_name)
            _create_wav(proc_dir / new_name)
            async with factory() as session:
                r_add = await indexer.index_recordings(session, rec_dir, state=state)

            assert (r_add.new, r_add.skipped, r_add.errors) == (1, 0, 0)
            assert len(stream_scans) == 2, (
                f"expected 1 scan per stream dir, got {len(stream_scans)}"
            )
            assert len(looked_up_paths) == 1, (
                f"expected 1 raw_path lookup for +1 segment, got {len(looked_up_paths)}"
            )

            # Case 2: -20 deleted dual-stream segments (Janitor batch) -> 1 scan/dir, 0 DB lookups
            stream_scans.clear()
            looked_up_paths.clear()
            for name in names[:20]:
                (raw_dir / name).unlink()
                (proc_dir / name).unlink()
            async with factory() as session:
                r_del = await indexer.index_recordings(session, rec_dir, state=state)

            assert (r_del.new, r_del.skipped, r_del.errors) == (0, 0, 0)
            assert len(stream_scans) == 2, (
                f"expected 1 scan per stream dir, got {len(stream_scans)}"
            )
            assert len(looked_up_paths) == 0, (
                f"expected 0 raw_path lookups for deletions, got {len(looked_up_paths)}"
            )
        finally:
            await engine.dispose()

    def test_segments_does_not_perform_blocking_disk_io(self, tmp_path: Path) -> None:
        """L4: state.segments() checks partner presence in memory with zero blocking disk I/O."""
        raw_dir = tmp_path / "mic-01" / "data" / "raw"
        proc_dir = tmp_path / "mic-01" / "data" / "processed"
        raw_dir.mkdir(parents=True)
        proc_dir.mkdir(parents=True)
        name = "2026-03-26T01-35-00Z_10s_1a2b3c4d_00000000.wav"
        _create_wav(raw_dir / name)

        state = indexer.IndexerState()
        state.refresh(tmp_path)
        (seg_raw,) = state.segments()
        state.mark_known(seg_raw)

        # Partner processed file arrives in a later cycle
        _create_wav(proc_dir / name)
        state.refresh(tmp_path)

        with (
            patch.object(
                indexer.os.path,
                "exists",
                side_effect=AssertionError("blocking os.path.exists in segments"),
            ),
            patch.object(
                indexer.os,
                "stat",
                side_effect=AssertionError("blocking os.stat in segments"),
            ),
        ):
            (seg_proc,) = state.segments()
        assert seg_proc.new == frozenset({indexer.PROCESSED})
        assert seg_proc.present == frozenset({indexer.RAW, indexer.PROCESSED})


# ===================================================================
# Realistic Production Naming (Name-Mismatch)
# ===================================================================


@pytest.mark.unit
class TestRealisticProductionNaming:
    """Verify Indexer handles realistic workspace dir vs. microphone identity.

    In production, the Controller creates workspace directories using
    profile-slug-based naming (e.g., "ultramic-384-evo-034f"), while the
    microphone's key is a UUID and its hardware_id the Stable Device ID
    (e.g., "0869-0389-00000000034F").  The microphone's workspace_name
    column bridges the lookup.

    The Indexer extracts workspace_dir from the filesystem and queries
    ``SELECT id FROM microphones WHERE workspace_name = :ws_name``.

    See: Log Analysis Report 2026-03-30 — Name-Mismatch (workspace_name vs hardware_id).
    """

    async def test_indexes_file_with_production_workspace_name(self, tmp_path: Path) -> None:
        """Indexer must index files when workspace dir differs from hardware_id.

        Setup mirrors the exact production scenario:
        - Workspace dir: "ultramic-384-evo-034f" (from container_spec)
        - microphones.hardware_id in DB: "0869-0389-00000000034F" (from device_scanner)
        - microphones.workspace_name in DB: "ultramic-384-evo-034f" (from reconciler)
        - The DB contains the microphone, with workspace_name matching the dir.
        """
        workspace_dir = "ultramic-384-evo-034f"  # From build_recorder_config

        # Create a WAV file in the production-style workspace
        dev_dir = tmp_path / workspace_dir / "data" / "processed"
        dev_dir.mkdir(parents=True)
        raw_dir = tmp_path / workspace_dir / "data" / "raw"
        raw_dir.mkdir(parents=True)
        _create_wav(dev_dir / "2026-03-30T14-52-47Z_15s_1a2b3c4d_00000000.wav")
        _create_wav(raw_dir / "2026-03-30T14-52-47Z_15s_1a2b3c4d_00000000.wav")

        # Mock DB responses:
        # 1. Idempotency check → not indexed yet
        idempotency_result = MagicMock()
        idempotency_result.all.return_value = []

        # 2. Microphone lookup by workspace_name → returns the microphone id
        microphone_result = MagicMock()
        microphone_result.fetchone.return_value = (MIC_ID,)

        # 3. INSERT
        insert_result = AsyncMock()

        session = AsyncMock()
        session.execute = AsyncMock(
            side_effect=[idempotency_result, microphone_result, insert_result]
        )
        session.commit = AsyncMock()

        result = await indexer.index_recordings(session, tmp_path)

        # In the FIXED code: result.new should be 1
        assert result.new == 1, (
            f"Indexer failed to index recording from workspace dir "
            f"'{workspace_dir}'. "
            f"Got: new={result.new}, skipped={result.skipped}, errors={result.errors}"
        )


# ===================================================================
# Raw-Only Microphones Invisible to Indexer
# ===================================================================


@pytest.mark.unit
class TestRawOnlyMicrophoneDiscovery:
    """Verify that scan_workspace discovers microphones with only raw/ data.

    Devices with ``processed_enabled: false`` (Rode NT-USB, Generic USB,
    Behringer, Focusrite — 4 of 8 profiles) only produce files in
    ``data/raw/``, not ``data/processed/``.

    See: Gemini Log Analysis Report 2026-03-30 — RAW-Only microphone discovery.
    """

    def test_scan_workspace_discovers_raw_only_microphone(self, tmp_path: Path) -> None:
        """The listing must find WAV files from raw-only microphones.

        A device like the Rode NT-USB (48kHz native, no downsampling)
        has processed_enabled=False. Its workspace only contains
        data/raw/*.wav — no data/processed/ directory at all.
        """
        # Setup: raw-only workspace (no processed/ dir)
        raw_dir = tmp_path / "rode-nt-usb-p3d6" / "data" / "raw"
        raw_dir.mkdir(parents=True)
        _create_wav(raw_dir / "2026-03-30T14-52-47Z_15s_1a2b3c4d_00000000.wav")
        _create_wav(raw_dir / "2026-03-30T14-53-02Z_15s_1a2b3c4d_00000000.wav")

        # No processed/ directory exists — processed_enabled=False

        result = _candidates(tmp_path)

        assert len(result) == 2, (
            "The listing found no file for a raw-only microphone. "
            "Devices with processed_enabled=False are invisible to the indexer. "
            "4 of 8 profiles are affected (rode_nt_usb, generic_usb, "
            "behringer_uphoria, focusrite_scarlett)."
        )

    def test_scan_workspace_pairs_dual_stream(self, tmp_path: Path) -> None:
        """When both raw and processed exist, they form one segment (P-03).

        This prevents double-indexing for dual-stream microphones.
        """
        device_dir = tmp_path / "ultramic-384-evo-034f"
        processed_dir = device_dir / "data" / "processed"
        raw_dir = device_dir / "data" / "raw"
        processed_dir.mkdir(parents=True)
        raw_dir.mkdir(parents=True)

        filename = "2026-03-30T14-52-47Z_15s_1a2b3c4d_00000000.wav"
        _create_wav(processed_dir / filename)
        _create_wav(raw_dir / filename)

        state = indexer.IndexerState()
        state.refresh(tmp_path)
        (segment,) = state.segments()

        assert segment.new == segment.present == {indexer.RAW, indexer.PROCESSED}
        assert segment.complete
