"""Unit tests for S-1/B-7 segment journal ingestion and cross-run gap computation.

Covers:
- Dual-stream and raw-only .flac ingestion from journal/segments-YYYY-MM-DD.jsonl
  without calling soundfile and without checking .buffer/pending_sync/ markers
- B-2 tolerant unknown fields (top-level & nested), omitted v defaulting to 1,
  and v > 1 lines logged and skipped without crashing
- Truncated trailing line retried on next cycle, tail trim replacement, and
  inode/truncation offset recovery
- Missing audio files never produce a recordings row (directory truth)
- Mixed workspace holding both journaled .flac and unjournaled/rescued .flac/.wav
- Consecutive journal lines with different run_id values compute exact cross-run
  gap across same-day files, UTC midnight rollovers, and cycles
- Idempotent restart with fresh IndexerState
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
import soundfile as sf
import structlog.testing
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.database.schema import migrate
from silvasonic.core.database.session import create_station_engine
from silvasonic.processor import indexer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

MIC_ID = uuid.UUID("0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f")
SHA_RAW = "0123456789abcdef" * 4
SHA_PROC = "fedcba9876543210" * 4


def _make_journal_entry(
    *,
    stem: str,
    run_id: str = "1a2b3c4d",
    sequence: int = 0,
    started_at: str = "2027-01-01T06:30:00Z",
    clock_synced: bool = True,
    frames_lost_before: int = 0,
    ext: str = "flac",
    raw_rate: int = 384000,
    raw_channels: int = 1,
    raw_frames: int = 3840000,
    raw_size_bytes: int = 3921024,
    include_processed: bool = True,
    proc_rate: int = 48000,
    proc_channels: int = 1,
    proc_frames: int = 480000,
    proc_size_bytes: int = 412000,
    v: int | None = 1,
    extra_top: dict[str, Any] | None = None,
    extra_raw: dict[str, Any] | None = None,
    extra_files: dict[str, Any] | None = None,
) -> dict[str, Any]:
    raw_obj: dict[str, Any] = {
        "name": f"{stem}.{ext}",
        "sample_rate_hz": raw_rate,
        "channels": raw_channels,
        "frames": raw_frames,
        "size_bytes": raw_size_bytes,
        "sha256": SHA_RAW,
    }
    if extra_raw:
        raw_obj.update(extra_raw)
    files_obj: dict[str, Any] = {"raw": raw_obj}
    if include_processed:
        files_obj["processed"] = {
            "name": f"{stem}.{ext}",
            "sample_rate_hz": proc_rate,
            "channels": proc_channels,
            "frames": proc_frames,
            "size_bytes": proc_size_bytes,
            "sha256": SHA_PROC,
        }
    if extra_files:
        files_obj.update(extra_files)
    entry: dict[str, Any] = {
        "segment": stem,
        "run_id": run_id,
        "sequence": sequence,
        "started_at": started_at,
        "clock_synced": clock_synced,
        "frames_lost_before": frames_lost_before,
        "files": files_obj,
    }
    if v is not None:
        entry["v"] = v
    if extra_top:
        entry.update(extra_top)
    return entry


def _append_journal_line(journal_path: Path, payload: dict[str, Any] | str) -> None:
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    line = payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"))
    with journal_path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        if isinstance(payload, dict):
            fh.write("\n")


def _touch_audio(path: Path, content: bytes = b"opaque-not-decoded-by-soundfile") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _create_real_wav(
    path: Path, *, duration_s: float = 1.0, sample_rate_hz: int = 48000, channels: int = 1
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(duration_s * sample_rate_hz)
    with wave.open(str(path), "w") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate_hz)
        wf.writeframes(b"\x00\x00" * channels * n_frames)


def _create_real_flac(
    path: Path, *, duration_s: float = 1.0, sample_rate_hz: int = 48000, channels: int = 1
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(duration_s * sample_rate_hz)
    data = np.zeros((n_frames, channels), dtype=np.int16)
    sf.write(str(path), data, sample_rate_hz, format="FLAC", subtype="PCM_16")


def _mock_session(*, existing_rows: list[tuple[str, str | None, int]] | None = None) -> AsyncMock:
    session = AsyncMock()
    existing_result = MagicMock()
    existing_result.all.return_value = existing_rows or []
    mic_result = MagicMock()
    mic_result.fetchone.return_value = (MIC_ID,)
    insert_result = MagicMock()
    insert_result.rowcount = 1
    session.execute.side_effect = [existing_result, mic_result] + [insert_result] * 10
    return session


def _compiled_params(statement: Any) -> dict[str, Any]:
    from sqlalchemy.dialects import sqlite

    return statement.compile(dialect=sqlite.dialect()).params


@pytest.mark.unit
class TestSegmentJournalIngestion:
    """S5-1: Journal metadata ingestion without audio header decoding."""

    async def test_dual_stream_flac_ingested_from_journal_without_soundfile_or_pending_sync(
        self, tmp_path: Path
    ) -> None:
        """Dual-stream .flac uses journal metadata, never calls soundfile, ignores .buffer/."""
        ws = "ultra-01"
        stem = "2027-01-01T06-30-00Z_10s_1a2b3c4d_00000000"
        _touch_audio(tmp_path / ws / "data" / "raw" / f"{stem}.flac")
        _touch_audio(tmp_path / ws / "data" / "processed" / f"{stem}.flac")
        entry = _make_journal_entry(
            stem=stem,
            started_at="2027-01-01T06:30:00.250000Z",
            raw_rate=384000,
            raw_channels=1,
            raw_frames=3840000,
            raw_size_bytes=3921024,
            include_processed=True,
            proc_rate=48000,
            proc_frames=480000,
            proc_size_bytes=412000,
        )
        _append_journal_line(tmp_path / ws / "journal" / "segments-2027-01-01.jsonl", entry)

        session = _mock_session()
        state = indexer.IndexerState()

        # Place a legacy .buffer/pending_sync marker beside the promoted files and spy on
        # filesystem calls to prove Ruling S-1: the Indexer never inspects .buffer/ at all.
        pending_marker = tmp_path / ws / ".buffer" / "pending_sync" / f"{stem}.flac"
        pending_marker.parent.mkdir(parents=True)
        pending_marker.write_bytes(b"stale-marker")

        touched_paths: list[str] = []
        real_stat = os.stat
        real_lstat = os.lstat
        real_scandir = os.scandir
        real_listdir = os.listdir

        def _record(path: Any) -> None:
            touched_paths.append(os.fspath(path))

        def spy_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
            _record(path)
            return real_stat(path, *args, **kwargs)

        def spy_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
            _record(path)
            return real_lstat(path, *args, **kwargs)

        def spy_scandir(path: Any = ".", *args: Any, **kwargs: Any) -> Any:
            _record(path)
            return real_scandir(path, *args, **kwargs)

        def spy_listdir(path: Any = ".", *args: Any, **kwargs: Any) -> Any:
            _record(path)
            return real_listdir(path, *args, **kwargs)

        with (
            patch.object(
                indexer,
                "extract_metadata",
                side_effect=AssertionError("must not decode audio when journal covers segment"),
            ),
            patch("os.stat", side_effect=spy_stat),
            patch("os.lstat", side_effect=spy_lstat),
            patch("os.scandir", side_effect=spy_scandir),
            patch("os.listdir", side_effect=spy_listdir),
        ):
            result = await indexer.index_recordings(session, tmp_path, state=state)

        assert not any(".buffer" in p or "pending_sync" in p for p in touched_paths)
        assert pending_marker.exists()

        assert result.new == 1
        assert result.errors == 0
        assert result.waiting == 0
        # Third execute is the INSERT
        params = _compiled_params(session.execute.call_args_list[2].args[0])
        assert params["raw_path"] == f"{ws}/data/raw/{stem}.flac"
        assert params["processed_path"] == f"{ws}/data/processed/{stem}.flac"
        assert params["sample_rate_hz"] == 384000
        assert params["channels"] == 1
        assert params["duration_s"] == pytest.approx(10.0)
        assert params["raw_size_bytes"] == 3921024
        assert params["processed_size_bytes"] == 412000
        assert params["clock_synced"] is True
        assert params["started_at"] == datetime(2027, 1, 1, 6, 30, 0, 250000, tzinfo=UTC)

    async def test_raw_only_flac_ingested_from_journal_without_soundfile(
        self, tmp_path: Path
    ) -> None:
        """Raw-only .flac journal entry populates raw metadata and processed_path=None."""
        ws = "rode-01"
        stem = "2027-01-01T06-37-00Z_10s_1a2b3c4d_00000042_unsynced"
        _touch_audio(tmp_path / ws / "data" / "raw" / f"{stem}.flac")
        entry = _make_journal_entry(
            stem=stem,
            sequence=42,
            started_at="2027-01-01T06:37:00.500000Z",
            clock_synced=False,
            frames_lost_before=12000,
            raw_rate=48000,
            raw_channels=2,
            raw_frames=480000,
            raw_size_bytes=512000,
            include_processed=False,
        )
        _append_journal_line(tmp_path / ws / "journal" / "segments-2027-01-01.jsonl", entry)

        session = _mock_session()
        with (
            structlog.testing.capture_logs() as logs,
            patch.object(
                indexer,
                "extract_metadata",
                side_effect=AssertionError("must not decode audio when journal covers segment"),
            ),
        ):
            result = await indexer.index_recordings(session, tmp_path, state=indexer.IndexerState())

        assert result.new == 1
        assert result.errors == 0
        params = _compiled_params(session.execute.call_args_list[2].args[0])
        assert params["raw_path"] == f"{ws}/data/raw/{stem}.flac"
        assert params["processed_path"] is None
        assert params["sample_rate_hz"] == 48000
        assert params["channels"] == 2
        assert params["duration_s"] == pytest.approx(10.0)
        assert params["raw_size_bytes"] == 512000
        assert params["processed_size_bytes"] == 0
        assert params["clock_synced"] is False
        assert any(
            evt.get("event") == "indexer.segment_frames_lost"
            and evt.get("frames_lost_before") == 12000
            for evt in logs
        )

    async def test_unknown_fields_accepted_and_higher_major_version_skipped(
        self, tmp_path: Path
    ) -> None:
        """B-2: unknown top-level/nested fields & omitted v accepted; v > 1 logged & skipped."""
        ws = "mic-01"
        stem1 = "2027-01-01T06-30-10Z_10s_1a2b3c4d_00000001"
        stem2 = "2027-01-01T06-30-20Z_10s_1a2b3c4d_00000002"
        stem_v2 = "2027-01-01T06-30-30Z_10s_1a2b3c4d_00000003"
        _touch_audio(tmp_path / ws / "data" / "raw" / f"{stem1}.flac")
        _touch_audio(tmp_path / ws / "data" / "raw" / f"{stem2}.flac")
        # Intentionally no audio file on disk for stem_v2 so it only tests journal refusal

        jpath = tmp_path / ws / "journal" / "segments-2027-01-01.jsonl"
        # Entry 1: omits `v` (defaults to 1) + unknown top-level field
        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem=stem1,
                sequence=1,
                started_at="2027-01-01T06:30:10Z",
                v=None,
                include_processed=False,
                extra_top={"future_encoder_tag": "libFLAC-1.5"},
            ),
        )
        # Entry 2: v == 2 (higher major version, even with futuristic payload shape)
        _append_journal_line(
            jpath,
            {
                "v": 2,
                "segment": stem_v2,
                "brand_new_v2_schema": True,
            },
        )
        # Entry 3: unknown nested fields inside files & files.raw
        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem=stem2,
                sequence=2,
                started_at="2027-01-01T06:30:20Z",
                include_processed=False,
                extra_raw={"future_peak_dbfs": -18.4},
                extra_files={"future_aux_stream": {"note": "ignored"}},
            ),
        )

        session = _mock_session()
        state = indexer.IndexerState()
        with (
            structlog.testing.capture_logs() as logs,
            patch.object(
                indexer,
                "extract_metadata",
                side_effect=AssertionError("must not decode audio"),
            ),
        ):
            result = await indexer.index_recordings(session, tmp_path, state=state)

        assert result.new == 2
        assert result.errors == 0
        assert any(
            evt.get("event") == "indexer.journal_unsupported_version" and evt.get("version") == 2
            for evt in logs
        )

    async def test_truncated_trailing_line_retried_next_cycle_and_trimmed_tail_recovers(
        self, tmp_path: Path
    ) -> None:
        """Partial trailing line without newline waits until completed or trimmed by Recorder."""
        ws = "mic-01"
        stem1 = "2027-01-01T06-30-00Z_10s_1a2b3c4d_00000000"
        stem2 = "2027-01-01T06-30-10Z_10s_1a2b3c4d_00000001"
        stem3 = "2027-01-01T06-30-20Z_10s_1a2b3c4d_00000002"
        jpath = tmp_path / ws / "journal" / "segments-2027-01-01.jsonl"

        e1 = _make_journal_entry(
            stem=stem1, sequence=0, started_at="2027-01-01T06:30:00Z", include_processed=False
        )
        e2_str = json.dumps(
            _make_journal_entry(
                stem=stem2, sequence=1, started_at="2027-01-01T06:30:10Z", include_processed=False
            ),
            separators=(",", ":"),
        )
        split_at = len(e2_str) // 2

        _touch_audio(tmp_path / ws / "data" / "raw" / f"{stem1}.flac")
        _append_journal_line(jpath, e1)
        _append_journal_line(jpath, e2_str[:split_at])  # truncated: no trailing newline

        state = indexer.IndexerState()
        session1 = _mock_session()
        with patch.object(indexer, "extract_metadata", side_effect=AssertionError("no decode")):
            r1 = await indexer.index_recordings(session1, tmp_path, state=state)
        assert r1.new == 1
        assert r1.errors == 0

        # Offset must stay at the end of line 1, not inside the partial line 2
        expected_offset_after_line1 = len((json.dumps(e1, separators=(",", ":")) + "\n").encode())
        cursor = state.journal_cursor(ws, "segments-2027-01-01.jsonl")
        assert cursor is not None
        assert cursor[1] == expected_offset_after_line1

        # Complete line 2 and materialize its file on disk
        _touch_audio(tmp_path / ws / "data" / "raw" / f"{stem2}.flac")
        _append_journal_line(jpath, e2_str[split_at:] + "\n")

        session2 = _mock_session()
        with patch.object(indexer, "extract_metadata", side_effect=AssertionError("no decode")):
            r2 = await indexer.index_recordings(session2, tmp_path, state=state)
        assert r2.new == 1
        assert r2.errors == 0

        # Now simulate a crash partial tail followed by Recorder trim + fresh line 3
        _append_journal_line(jpath, '{"v":1,"segment":"partial-crash')
        state.refresh(tmp_path)  # sees partial tail, keeps offset at end of line 2
        offset_after_line2 = state.journal_cursor(ws, "segments-2027-01-01.jsonl")
        assert offset_after_line2 is not None
        with jpath.open("r+b") as fh:
            fh.truncate(offset_after_line2[1])
        _touch_audio(tmp_path / ws / "data" / "raw" / f"{stem3}.flac")
        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem=stem3, sequence=2, started_at="2027-01-01T06:30:20Z", include_processed=False
            ),
        )

        session3 = _mock_session()
        with patch.object(indexer, "extract_metadata", side_effect=AssertionError("no decode")):
            r3 = await indexer.index_recordings(session3, tmp_path, state=state)
        assert r3.new == 1
        assert r3.errors == 0

    async def test_journal_line_with_missing_files_is_never_inserted(self, tmp_path: Path) -> None:
        """Directory truth: journal entries whose audio files are absent produce 0 rows."""
        ws = "mic-01"
        stem_missing = "2027-01-01T06-30-00Z_10s_1a2b3c4d_00000000"
        stem_half = "2027-01-01T06-30-10Z_10s_1a2b3c4d_00000001"
        jpath = tmp_path / ws / "journal" / "segments-2027-01-01.jsonl"
        # Raw-only with no file on disk
        _append_journal_line(
            jpath,
            _make_journal_entry(stem=stem_missing, sequence=0, include_processed=False),
        )
        # Dual-stream where only raw is on disk (processed missing) -> must wait, not insert
        _touch_audio(tmp_path / ws / "data" / "raw" / f"{stem_half}.flac")
        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem=stem_half,
                sequence=1,
                started_at="2027-01-01T06:30:10Z",
                include_processed=True,
            ),
        )

        session = _mock_session()
        state = indexer.IndexerState(pair_grace_s=30.0)
        result = await indexer.index_recordings(session, tmp_path, state=state)

        assert result.new == 0
        assert result.waiting == 1
        assert result.errors == 0

    async def test_mixed_directory_journaled_flac_and_unjournaled_wav_and_rescued_flac(
        self, tmp_path: Path
    ) -> None:
        """Chief addendum #4: journaled .flac uses journal; unjournaled .wav/.flac use soundfile."""
        ws = "mic-01"
        stem_journaled = "2027-01-01T06-30-00Z_10s_1a2b3c4d_00000000"
        stem_legacy_wav = "2026-12-01T06-30-00Z_10s_aabbccdd_00000000"
        stem_rescued_flac = "2027-01-01T06-30-10Z_10s_1a2b3c4d_00000001"

        # 1. Journaled .flac (dummy content proves soundfile is NOT called for it)
        _touch_audio(tmp_path / ws / "data" / "raw" / f"{stem_journaled}.flac")
        _append_journal_line(
            tmp_path / ws / "journal" / "segments-2027-01-01.jsonl",
            _make_journal_entry(
                stem=stem_journaled,
                sequence=0,
                started_at="2027-01-01T06:30:00Z",
                raw_rate=96000,
                raw_frames=960000,
                raw_size_bytes=777777,
                include_processed=False,
            ),
        )
        # 2. Unjournaled legacy .wav
        _create_real_wav(
            tmp_path / ws / "data" / "raw" / f"{stem_legacy_wav}.wav",
            duration_s=1.0,
            sample_rate_hz=48000,
        )
        # 3. Unjournaled .buffer/-rescued .flac
        _create_real_flac(
            tmp_path / ws / "data" / "raw" / f"{stem_rescued_flac}.flac",
            duration_s=1.0,
            sample_rate_hz=48000,
        )

        decoded_files: list[str] = []
        real_extract = indexer.extract_metadata

        def spy_extract(path: Path) -> indexer.WavMeta:
            decoded_files.append(path.name)
            return real_extract(path)

        session = _mock_session()
        with patch.object(indexer, "extract_metadata", side_effect=spy_extract):
            result = await indexer.index_recordings(session, tmp_path, state=indexer.IndexerState())

        assert result.new == 3
        assert result.errors == 0
        # soundfile was called ONLY for the two unjournaled files, never for the journaled one
        assert sorted(decoded_files) == sorted(
            [f"{stem_legacy_wav}.wav", f"{stem_rescued_flac}.flac"]
        )

    async def test_cross_run_gap_computed_across_run_id_change_and_midnight(
        self, tmp_path: Path
    ) -> None:
        """Different consecutive run_ids emit exact gap_s while frames_lost_before == 0."""
        ws = "ultra-01"
        # End of day 1: run aaaa1111, starts 23:59:50Z, 3840000 frames @ 384kHz (= 10s)
        # -> ends 00:00:00Z
        stem_prev = "2027-01-01T23-59-50Z_10s_aaaa1111_00000005"
        # Start of day 2: run bbbb2222, starts 00:00:07.250Z, frames_lost_before=0 -> gap_s = 7.25
        stem_curr = "2027-01-02T00-00-07Z_10s_bbbb2222_00000000"
        # Next segment same run bbbb2222 -> no gap emitted
        stem_same = "2027-01-02T00-00-17Z_10s_bbbb2222_00000001"

        _append_journal_line(
            tmp_path / ws / "journal" / "segments-2027-01-01.jsonl",
            _make_journal_entry(
                stem=stem_prev,
                run_id="aaaa1111",
                sequence=5,
                started_at="2027-01-01T23:59:50Z",
                frames_lost_before=0,
                raw_rate=384000,
                raw_frames=3840000,
                include_processed=False,
            ),
        )
        _append_journal_line(
            tmp_path / ws / "journal" / "segments-2027-01-02.jsonl",
            _make_journal_entry(
                stem=stem_curr,
                run_id="bbbb2222",
                sequence=0,
                started_at="2027-01-02T00:00:07.250000Z",
                frames_lost_before=0,
                raw_rate=384000,
                raw_frames=3840000,
                include_processed=False,
            ),
        )
        _append_journal_line(
            tmp_path / ws / "journal" / "segments-2027-01-02.jsonl",
            _make_journal_entry(
                stem=stem_same,
                run_id="bbbb2222",
                sequence=1,
                started_at="2027-01-02T00:00:17.250000Z",
                frames_lost_before=0,
                raw_rate=384000,
                raw_frames=3840000,
                include_processed=False,
            ),
        )

        state = indexer.IndexerState()
        session = AsyncMock()
        empty_result = MagicMock()
        empty_result.all.return_value = []
        session.execute.return_value = empty_result
        with structlog.testing.capture_logs() as logs:
            r1 = await indexer.index_recordings(session, tmp_path, state=state)

        expected_gap = (
            datetime(2027, 1, 2, 0, 0, 7, 250000, tzinfo=UTC)
            - (datetime(2027, 1, 1, 23, 59, 50, tzinfo=UTC) + timedelta(seconds=3840000 / 384000))
        ).total_seconds()
        assert expected_gap == pytest.approx(7.25)
        assert len(r1.cross_run_gaps) == 1
        gap = r1.cross_run_gaps[0]
        assert gap.workspace == ws
        assert gap.prev_run_id == "aaaa1111"
        assert gap.run_id == "bbbb2222"
        assert gap.gap_s == pytest.approx(7.25)
        assert any(
            evt.get("event") == "indexer.cross_run_gap"
            and evt.get("workspace") == ws
            and evt.get("prev_run_id") == "aaaa1111"
            and evt.get("run_id") == "bbbb2222"
            and evt.get("gap_s") == pytest.approx(7.25)
            for evt in logs
        )

        # Second cycle with no new journal lines emits zero duplicate gaps
        r2 = await indexer.index_recordings(session, tmp_path, state=state)
        assert r2.cross_run_gaps == []

        # Third cycle appends a third run cccc3333 -> detects gap against stem_same across cycles
        stem_third = "2027-01-02T00-00-40Z_10s_cccc3333_00000000"
        _append_journal_line(
            tmp_path / ws / "journal" / "segments-2027-01-02.jsonl",
            _make_journal_entry(
                stem=stem_third,
                run_id="cccc3333",
                sequence=0,
                started_at="2027-01-02T00:00:40.000000Z",
                frames_lost_before=0,
                raw_rate=384000,
                raw_frames=3840000,
                include_processed=False,
            ),
        )
        r3 = await indexer.index_recordings(session, tmp_path, state=state)
        assert len(r3.cross_run_gaps) == 1
        assert r3.cross_run_gaps[0].prev_run_id == "bbbb2222"
        assert r3.cross_run_gaps[0].run_id == "cccc3333"
        assert r3.cross_run_gaps[0].gap_s == pytest.approx(12.75)

    def test_journal_cursor_recovers_on_inode_replacement(self, tmp_path: Path) -> None:
        """Replacing a journal file with a new inode resets the offset to 0."""
        ws = "mic-01"
        jpath = tmp_path / ws / "journal" / "segments-2027-01-01.jsonl"
        stem1 = "2027-01-01T06-30-00Z_10s_1a2b3c4d_00000000"
        stem2 = "2027-01-01T06-30-10Z_10s_1a2b3c4d_00000001"
        _touch_audio(tmp_path / ws / "data" / "raw" / f"{stem1}.flac")
        _append_journal_line(
            jpath,
            _make_journal_entry(stem=stem1, sequence=0, include_processed=False),
        )

        state = indexer.IndexerState()
        state.refresh(tmp_path)
        first_cursor = state.journal_cursor(ws, "segments-2027-01-01.jsonl")
        assert first_cursor is not None

        # Atomically replace journal file with a brand-new inode containing stem2
        _touch_audio(tmp_path / ws / "data" / "raw" / f"{stem2}.flac")
        replacement = tmp_path / ws / "journal" / ".replacement.tmp"
        _append_journal_line(
            replacement,
            _make_journal_entry(
                stem=stem2, sequence=1, started_at="2027-01-01T06:30:10Z", include_processed=False
            ),
        )
        os.replace(replacement, jpath)

        state.refresh(tmp_path)
        second_cursor = state.journal_cursor(ws, "segments-2027-01-01.jsonl")
        assert second_cursor is not None
        assert second_cursor[0] != first_cursor[0]
        assert state.journal_entry(ws, f"{stem2}.flac") is not None

    def test_permanent_partial_tail_does_not_force_relisting_every_cycle(
        self, tmp_path: Path
    ) -> None:
        """L1: Unchanged partial tail on a past-day journal does not defeat mtime caching."""
        ws = "mic-01"
        raw = tmp_path / ws / "data" / "raw"
        raw.mkdir(parents=True)
        stem1 = "2027-03-01T23-59-50Z_10s_aaaa1111_00000000"
        stem2 = "2027-03-01T23-59-59Z_10s_aaaa1111_00000001"
        (raw / f"{stem1}.flac").write_bytes(b"x")
        jpath = tmp_path / ws / "journal" / "segments-2027-03-01.jsonl"
        e1 = _make_journal_entry(
            stem=stem1,
            run_id="aaaa1111",
            sequence=0,
            started_at="2027-03-01T23:59:50Z",
            include_processed=False,
        )
        e2_str = json.dumps(
            _make_journal_entry(
                stem=stem2,
                run_id="aaaa1111",
                sequence=1,
                started_at="2027-03-01T23:59:59Z",
                include_processed=False,
            ),
            separators=(",", ":"),
        )
        split_at = len(e2_str) // 2
        _append_journal_line(jpath, e1)
        _append_journal_line(jpath, e2_str[:split_at])

        state = indexer.IndexerState()
        state.refresh(tmp_path)
        # Age the directory listing past the racy-mtime window without touching the file
        for directory in state._directories.values():
            directory.listed_wall_ns += 10_000_000_000
        first_listings = state.listings

        for _ in range(5):
            state.refresh(tmp_path)

        assert state.listings == first_listings, (
            f"listed {state.listings - first_listings} extra times on unchanged partial tail"
        )

        # Once the tail actually finishes writing, the next cycle picks it up immediately
        (raw / f"{stem2}.flac").write_bytes(b"y")
        _append_journal_line(jpath, e2_str[split_at:] + "\n")
        state.refresh(tmp_path)
        assert state.journal_entry(ws, f"{stem2}.flac") is not None


@pytest.mark.unit
class TestJournalMemoryBounds:
    """F1: Indexer restart memory stays strictly bounded over multi-day journals."""

    @staticmethod
    def _write_bulk_journal(
        root: Path,
        *,
        count: int,
        create_audio: bool,
        workspace: str = "mic-01",
    ) -> list[str]:
        jdir = root / workspace / "journal"
        raw_dir = root / workspace / "data" / "raw"
        jdir.mkdir(parents=True, exist_ok=True)
        raw_dir.mkdir(parents=True, exist_ok=True)
        start = datetime(2026, 6, 1, tzinfo=UTC)
        stems: list[str] = []
        with (jdir / "segments-2026-06-01.jsonl").open("w", encoding="utf-8") as fh:
            for i in range(count):
                t = start + timedelta(seconds=10 * i)
                stem = f"{t:%Y-%m-%dT%H-%M-%S}Z_10s_1a2b3c4d_{i:08d}"
                stems.append(stem)
                if create_audio:
                    (raw_dir / f"{stem}.flac").write_bytes(b"opaque-not-decoded")
                fh.write(
                    json.dumps(
                        _make_journal_entry(
                            stem=stem,
                            sequence=i,
                            started_at=t.isoformat().replace("+00:00", "Z"),
                            raw_rate=48000,
                            raw_frames=480000,
                            raw_size_bytes=500000,
                            include_processed=False,
                        ),
                        separators=(",", ":"),
                    )
                    + "\n"
                )
        return stems

    def test_restart_refresh_caps_journal_cache_inline_for_aged_out_segments(
        self, tmp_path: Path
    ) -> None:
        """Aged-out journal lines never accumulate above the cache cap during refresh."""
        import tracemalloc

        lines = 3000
        cap = indexer._MAX_UNMATERIALIZED_JOURNAL_ENTRIES
        self._write_bulk_journal(tmp_path, count=lines, create_audio=False)

        state = indexer.IndexerState()
        peak_entries = 0
        original = state._record_journal_entry

        def spy(workspace: str, entry: Any) -> None:
            nonlocal peak_entries
            original(workspace, entry)
            peak_entries = max(peak_entries, sum(len(b) for b in state._journal_entries.values()))

        tracemalloc.start()
        try:
            with patch.object(state, "_record_journal_entry", side_effect=spy):
                state.refresh(tmp_path)
            _current, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert peak_entries <= cap, f"{peak_entries} journal entries held at once (cap {cap})"
        assert peak_bytes < 5 * 1024 * 1024, f"peak traced memory {peak_bytes} exceeded 5 MiB"

    async def test_restart_refresh_bounds_cache_with_on_disk_files_and_loads_evicted_on_demand(
        self, tmp_path: Path
    ) -> None:
        """On-disk segments stay capped in RAM; evicted unindexed ones load from journal."""
        import tracemalloc

        lines = 2500
        cap = indexer._MAX_UNMATERIALIZED_JOURNAL_ENTRIES
        stems = self._write_bulk_journal(tmp_path, count=lines, create_audio=True)

        state = indexer.IndexerState()
        tracemalloc.start()
        try:
            state.refresh(tmp_path)
            _current, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        held_entries = sum(len(b) for b in state._journal_entries.values())
        assert held_entries <= cap, f"{held_entries} journal entries still held (cap {cap})"
        assert peak_bytes < 5 * 1024 * 1024, f"peak traced memory {peak_bytes} exceeded 5 MiB"

        # Simulate restart where segments 1..2499 are already in DB, only evicted segment 0 is new
        existing_rows = [(f"mic-01/data/raw/{stem}.flac", None, 500000) for stem in stems[1:]]
        session = AsyncMock()
        # _existing_rows batches by 1000 -> 3 SELECT calls for 2500 segments
        batch1 = MagicMock()
        batch1.all.return_value = existing_rows[:999]
        batch2 = MagicMock()
        batch2.all.return_value = existing_rows[999:1999]
        batch3 = MagicMock()
        batch3.all.return_value = existing_rows[1999:]
        mic_res = MagicMock()
        mic_res.fetchone.return_value = (MIC_ID,)
        ins_res = MagicMock()
        ins_res.rowcount = 1
        session.execute.side_effect = [batch1, batch2, batch3, mic_res, ins_res]

        with patch.object(
            indexer,
            "extract_metadata",
            side_effect=AssertionError("evicted segment must load from journal, not soundfile"),
        ):
            result = await indexer.index_recordings(session, tmp_path, state=state)

        assert result.new == 1
        assert result.skipped == lines - 1
        assert result.errors == 0


@pytest.mark.unit
class TestCrossRunGapEdgeCases:
    """F3: Middle-hole completion, late rescue backfill, and restart replay suppression."""

    async def test_middle_hole_completion_does_not_overstate_cross_run_gap(
        self, tmp_path: Path
    ) -> None:
        """Journal ``A0, A2, A1(completed), B0`` measures gap from ``end(A2)``, not ``A1``."""
        ws = "ultra-01"
        jpath = tmp_path / ws / "journal" / "segments-2027-02-01.jsonl"
        stem_a0 = "2027-02-01T10-00-00Z_10s_aaaa1111_00000000"
        stem_a2 = "2027-02-01T10-00-20Z_10s_aaaa1111_00000002"
        stem_a1 = "2027-02-01T10-00-10Z_10s_aaaa1111_00000001"
        stem_b0 = "2027-02-01T10-00-35Z_10s_bbbb2222_00000000"

        for stem, run_id, seq, started_at in [
            (stem_a0, "aaaa1111", 0, "2027-02-01T10:00:00Z"),
            (stem_a2, "aaaa1111", 2, "2027-02-01T10:00:20Z"),
            # Middle hole completed out of order after A2
            (stem_a1, "aaaa1111", 1, "2027-02-01T10:00:10Z"),
            (stem_b0, "bbbb2222", 0, "2027-02-01T10:00:35.500000Z"),
        ]:
            _append_journal_line(
                jpath,
                _make_journal_entry(
                    stem=stem,
                    run_id=run_id,
                    sequence=seq,
                    started_at=started_at,
                    raw_rate=48000,
                    raw_frames=480000,
                    include_processed=False,
                ),
            )

        state = indexer.IndexerState()
        session = AsyncMock()
        empty_result = MagicMock()
        empty_result.all.return_value = []
        session.execute.return_value = empty_result
        result = await indexer.index_recordings(session, tmp_path, state=state)

        assert len(result.cross_run_gaps) == 1
        gap = result.cross_run_gaps[0]
        assert gap.prev_run_id == "aaaa1111"
        assert gap.run_id == "bbbb2222"
        assert gap.prev_segment == stem_a2
        assert gap.segment == stem_b0
        assert gap.gap_s == pytest.approx(5.5)

    async def test_late_rescue_backfill_for_prior_run_emits_no_spurious_gap(
        self, tmp_path: Path
    ) -> None:
        """Backfilling ``A1`` after ``B0`` started must not emit spurious gaps or disturb ``B``."""
        ws = "ultra-01"
        jpath = tmp_path / ws / "journal" / "segments-2027-02-01.jsonl"
        stem_a0 = "2027-02-01T10-00-00Z_10s_aaaa1111_00000000"
        stem_a2 = "2027-02-01T10-00-20Z_10s_aaaa1111_00000002"
        stem_b0 = "2027-02-01T10-00-35Z_10s_bbbb2222_00000000"
        stem_a1 = "2027-02-01T10-00-10Z_10s_aaaa1111_00000001"
        stem_b1 = "2027-02-01T10-00-45Z_10s_bbbb2222_00000001"
        stem_c0 = "2027-02-01T10-01-00Z_10s_cccc3333_00000000"

        for stem, run_id, seq, started_at in [
            (stem_a0, "aaaa1111", 0, "2027-02-01T10:00:00Z"),
            (stem_a2, "aaaa1111", 2, "2027-02-01T10:00:20Z"),
            (stem_b0, "bbbb2222", 0, "2027-02-01T10:00:35Z"),
        ]:
            _append_journal_line(
                jpath,
                _make_journal_entry(
                    stem=stem,
                    run_id=run_id,
                    sequence=seq,
                    started_at=started_at,
                    raw_rate=48000,
                    raw_frames=480000,
                    include_processed=False,
                ),
            )

        state = indexer.IndexerState()
        session = AsyncMock()
        empty_result = MagicMock()
        empty_result.all.return_value = []
        session.execute.return_value = empty_result
        r1 = await indexer.index_recordings(session, tmp_path, state=state)
        assert len(r1.cross_run_gaps) == 1
        assert r1.cross_run_gaps[0].gap_s == pytest.approx(5.0)

        # Late rescue appends A1 for already-superseded run aaaa1111, followed by B1
        for stem, run_id, seq, started_at in [
            (stem_a1, "aaaa1111", 1, "2027-02-01T10:00:10Z"),
            (stem_b1, "bbbb2222", 1, "2027-02-01T10:00:45Z"),
        ]:
            _append_journal_line(
                jpath,
                _make_journal_entry(
                    stem=stem,
                    run_id=run_id,
                    sequence=seq,
                    started_at=started_at,
                    raw_rate=48000,
                    raw_frames=480000,
                    include_processed=False,
                ),
            )

        with structlog.testing.capture_logs() as logs:
            r2 = await indexer.index_recordings(session, tmp_path, state=state)
        assert r2.cross_run_gaps == []
        assert not any(evt.get("event") == "indexer.cross_run_gap" for evt in logs)

        # Next run C0 measures from end(B1) = 10:00:55Z -> gap = 5.0s
        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem=stem_c0,
                run_id="cccc3333",
                sequence=0,
                started_at="2027-02-01T10:01:00Z",
                raw_rate=48000,
                raw_frames=480000,
                include_processed=False,
            ),
        )
        r3 = await indexer.index_recordings(session, tmp_path, state=state)
        assert len(r3.cross_run_gaps) == 1
        assert r3.cross_run_gaps[0].prev_run_id == "bbbb2222"
        assert r3.cross_run_gaps[0].prev_segment == stem_b1
        assert r3.cross_run_gaps[0].gap_s == pytest.approx(5.0)

    async def test_restart_over_already_indexed_segments_suppresses_replayed_gap(
        self, tmp_path: Path
    ) -> None:
        """A fresh IndexerState over already-indexed segments emits zero replayed gap warnings."""
        ws = "ultra-01"
        jpath = tmp_path / ws / "journal" / "segments-2027-02-01.jsonl"
        stem_a0 = "2027-02-01T10-00-00Z_10s_aaaa1111_00000000"
        stem_b0 = "2027-02-01T10-00-25Z_10s_bbbb2222_00000000"

        for stem, run_id, started_at in [
            (stem_a0, "aaaa1111", "2027-02-01T10:00:00Z"),
            (stem_b0, "bbbb2222", "2027-02-01T10:00:25Z"),
        ]:
            _append_journal_line(
                jpath,
                _make_journal_entry(
                    stem=stem,
                    run_id=run_id,
                    sequence=0,
                    started_at=started_at,
                    raw_rate=48000,
                    raw_frames=480000,
                    include_processed=False,
                ),
            )

        # Simulate DB already holding B0 (even after audio was deleted from disk)
        existing_res = MagicMock()
        existing_res.all.return_value = [(f"{ws}/data/raw/{stem_b0}.flac", None, 500000)]
        session = AsyncMock()
        session.execute.return_value = existing_res

        fresh_state = indexer.IndexerState()
        with structlog.testing.capture_logs() as logs:
            result = await indexer.index_recordings(session, tmp_path, state=fresh_state)

        assert result.cross_run_gaps == []
        assert not any(evt.get("event") == "indexer.cross_run_gap" for evt in logs)

    async def test_late_backfill_of_unseen_earlier_run_preserves_active_watermark(
        self, tmp_path: Path
    ) -> None:
        """Unseen earlier run backfilled after ``B0`` must not hijack ``B``'s watermark (M1)."""
        ws = "mic-01"
        jpath = tmp_path / ws / "journal" / "segments-2027-03-01.jsonl"
        stem_e0 = "2027-03-01T10-00-00Z_10s_eeee0000_00000000"
        stem_b0 = "2027-03-01T10-00-30Z_10s_bbbb2222_00000000"
        stem_a0 = "2027-03-01T10-00-12Z_10s_aaaa1111_00000000"
        stem_a1 = "2027-03-01T10-00-17Z_10s_aaaa1111_00000001"
        stem_b1 = "2027-03-01T10-00-40Z_10s_bbbb2222_00000001"
        stem_b2 = "2027-03-01T10-00-50Z_10s_bbbb2222_00000002"
        stem_c0 = "2027-03-01T10-01-05Z_10s_cccc3333_00000000"

        for stem, run_id, seq, started_at, frames in [
            (stem_e0, "eeee0000", 0, "2027-03-01T10:00:00Z", 480000),
            (stem_b0, "bbbb2222", 0, "2027-03-01T10:00:30Z", 480000),
            # Run A never wrote a journal line before crashing; silva-rescue backfills it after B0
            (stem_a0, "aaaa1111", 0, "2027-03-01T10:00:12Z", 240000),
            (stem_a1, "aaaa1111", 1, "2027-03-01T10:00:17Z", 240000),
            (stem_b1, "bbbb2222", 1, "2027-03-01T10:00:40Z", 480000),
            (stem_b2, "bbbb2222", 2, "2027-03-01T10:00:50Z", 480000),
        ]:
            _append_journal_line(
                jpath,
                _make_journal_entry(
                    stem=stem,
                    run_id=run_id,
                    sequence=seq,
                    started_at=started_at,
                    raw_rate=48000,
                    raw_frames=frames,
                    include_processed=False,
                ),
            )

        state = indexer.IndexerState()
        session = AsyncMock()
        empty_res = MagicMock()
        empty_res.all.return_value = []
        session.execute.return_value = empty_res

        with structlog.testing.capture_logs() as logs1:
            r1 = await indexer.index_recordings(session, tmp_path, state=state)

        # Only the real E0 -> B0 transition (20.0s) is emitted; zero negative backfill gaps
        assert [(g.prev_run_id, g.run_id, g.gap_s) for g in r1.cross_run_gaps] == [
            ("eeee0000", "bbbb2222", pytest.approx(20.0))
        ]
        warn_gaps1 = [evt for evt in logs1 if evt.get("event") == "indexer.cross_run_gap"]
        assert len(warn_gaps1) == 1
        assert warn_gaps1[0]["run_id"] == "bbbb2222"

        # Next restart C0 starts 5.0s after end(B2) = 10:01:00Z
        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem=stem_c0,
                run_id="cccc3333",
                sequence=0,
                started_at="2027-03-01T10:01:05Z",
                raw_rate=48000,
                raw_frames=480000,
                include_processed=False,
            ),
        )
        r2 = await indexer.index_recordings(session, tmp_path, state=state)
        assert len(r2.cross_run_gaps) == 1
        assert r2.cross_run_gaps[0].prev_run_id == "bbbb2222"
        assert r2.cross_run_gaps[0].prev_segment == stem_b2
        assert r2.cross_run_gaps[0].run_id == "cccc3333"
        assert r2.cross_run_gaps[0].gap_s == pytest.approx(5.0)

    async def test_absurd_frames_journal_line_is_logged_and_skipped_without_wedging_indexer(
        self, tmp_path: Path
    ) -> None:
        """L1: A schema-valid line whose ``frames`` overflows ``timedelta`` is skipped safely."""
        import wave

        ws_bad = "mic-01"
        jpath = tmp_path / ws_bad / "journal" / "segments-2027-03-01.jsonl"
        stem_bad = "2027-03-01T10-00-00Z_10s_eeee0000_00000000"
        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem=stem_bad,
                run_id="eeee0000",
                sequence=0,
                started_at="2027-03-01T10:00:00Z",
                raw_rate=48000,
                raw_frames=10**18,
                include_processed=False,
            ),
        )

        # Unrelated workspace with a valid WAV must still index normally across cycles
        other_wav = (
            tmp_path / "mic-02" / "data" / "raw" / "2027-03-01T10-00-00Z_10s_dddd4444_00000000.wav"
        )
        other_wav.parent.mkdir(parents=True)
        with wave.open(str(other_wav), "w") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(8000)
            wf.writeframes(b"\x00\x00" * 8000)

        state = indexer.IndexerState()
        with structlog.testing.capture_logs() as logs:
            r1 = await indexer.index_recordings(_mock_session(), tmp_path, state=state)
            r2 = await indexer.index_recordings(_mock_session(), tmp_path, state=state)

        assert r1.new == 1
        assert r1.errors == 0
        assert r2.new == 0
        assert r2.errors == 0
        assert any(evt.get("event") == "indexer.journal_line_invalid" for evt in logs)
        cursor = state.journal_cursor(ws_bad, "segments-2027-03-01.jsonl")
        assert cursor is not None and cursor[1] == jpath.stat().st_size

    async def test_cross_run_gap_preserved_and_emitted_after_transient_db_query_error(
        self, tmp_path: Path
    ) -> None:
        """L2: A transient DB failure during ``_existing_rows`` does not drop pending gaps."""
        import sqlite3

        from sqlalchemy.exc import OperationalError

        ws = "ultra-01"
        jpath = tmp_path / ws / "journal" / "segments-2027-03-01.jsonl"
        stem_a0 = "2027-03-01T10-00-00Z_10s_aaaa1111_00000000"
        stem_b0 = "2027-03-01T10-00-25Z_10s_bbbb2222_00000000"
        for stem, run_id, started_at in [
            (stem_a0, "aaaa1111", "2027-03-01T10:00:00Z"),
            (stem_b0, "bbbb2222", "2027-03-01T10:00:25Z"),
        ]:
            _append_journal_line(
                jpath,
                _make_journal_entry(
                    stem=stem,
                    run_id=run_id,
                    sequence=0,
                    started_at=started_at,
                    raw_rate=48000,
                    raw_frames=480000,
                    include_processed=False,
                ),
            )

        state = indexer.IndexerState()
        failing_session = AsyncMock()
        failing_session.execute.side_effect = OperationalError(
            "SELECT", {}, sqlite3.OperationalError("database is locked")
        )
        with pytest.raises(OperationalError):
            await indexer.index_recordings(failing_session, tmp_path, state=state)

        # Next cycle succeeds and emits the preserved A0 -> B0 cross-run gap
        ok_session = AsyncMock()
        empty_res = MagicMock()
        empty_res.all.return_value = []
        ok_session.execute.return_value = empty_res
        with structlog.testing.capture_logs() as logs:
            r2 = await indexer.index_recordings(ok_session, tmp_path, state=state)

        assert len(r2.cross_run_gaps) == 1
        assert r2.cross_run_gaps[0].prev_run_id == "aaaa1111"
        assert r2.cross_run_gaps[0].run_id == "bbbb2222"
        assert r2.cross_run_gaps[0].gap_s == pytest.approx(15.0)
        assert any(evt.get("event") == "indexer.cross_run_gap" for evt in logs)

    async def test_restart_over_already_indexed_segment_suppresses_frames_lost_replay(
        self, tmp_path: Path
    ) -> None:
        """L3: ``indexer.segment_frames_lost`` does not replay for already-indexed segments."""
        ws = "ultra-01"
        jpath = tmp_path / ws / "journal" / "segments-2027-03-01.jsonl"
        stem_old = "2027-03-01T10-00-00Z_10s_aaaa1111_00000000"
        stem_new = "2027-03-01T10-00-10Z_10s_aaaa1111_00000001"
        stem_live = "2027-03-01T10-00-20Z_10s_aaaa1111_00000002"

        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem=stem_old,
                run_id="aaaa1111",
                sequence=0,
                started_at="2027-03-01T10:00:00Z",
                frames_lost_before=512,
                include_processed=False,
            ),
        )
        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem=stem_new,
                run_id="aaaa1111",
                sequence=1,
                started_at="2027-03-01T10:00:10Z",
                frames_lost_before=128,
                include_processed=False,
            ),
        )

        # stem_old is already in DB; stem_new is not yet in DB
        existing_res = MagicMock()
        existing_res.all.return_value = [(f"{ws}/data/raw/{stem_old}.flac", None, 500000)]
        session = AsyncMock()
        session.execute.return_value = existing_res

        state = indexer.IndexerState()
        with structlog.testing.capture_logs() as logs1:
            await indexer.index_recordings(session, tmp_path, state=state)

        warn_segments = [
            evt.get("segment") for evt in logs1 if evt.get("event") == "indexer.segment_frames_lost"
        ]
        assert warn_segments == [stem_new]

        # Live append after initial scan still warns immediately
        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem=stem_live,
                run_id="aaaa1111",
                sequence=2,
                started_at="2027-03-01T10:00:20Z",
                frames_lost_before=64,
                include_processed=False,
            ),
        )
        with structlog.testing.capture_logs() as logs2:
            await indexer.index_recordings(session, tmp_path, state=state)

        warn_live = [
            evt.get("segment") for evt in logs2 if evt.get("event") == "indexer.segment_frames_lost"
        ]
        assert warn_live == [stem_live]

    async def test_new_unsynced_run_after_clock_regression_holds_its_gap(
        self, tmp_path: Path
    ) -> None:
        """M1/R5: Synced A -> unsynced earlier B promotes B without emitting uncorrected gap."""
        ws = "mic-01"
        jpath = tmp_path / ws / "journal" / "segments-2027-03-01.jsonl"
        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem="2027-03-01T10-00-50Z_10s_aaaa1111_00000005",
                run_id="aaaa1111",
                sequence=5,
                started_at="2027-03-01T10:00:50Z",
                clock_synced=True,
                raw_rate=48000,
                raw_frames=480000,
                include_processed=False,
            ),
        )
        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem="2027-03-01T09-41-00Z_10s_bbbb2222_00000000_unsynced",
                run_id="bbbb2222",
                sequence=0,
                started_at="2027-03-01T09:41:00Z",
                clock_synced=False,
                raw_rate=48000,
                raw_frames=480000,
                include_processed=False,
            ),
        )

        session = AsyncMock()
        empty = MagicMock()
        empty.all.return_value = []
        session.execute.return_value = empty

        state = indexer.IndexerState()
        result = await indexer.index_recordings(session, tmp_path, state=state)
        # R5: uncorrected gap (-1200 s) is held until clock_reanchor arrives (or suppressed)
        assert result.cross_run_gaps == []
        assert state._run_watermarks[ws].run_id == "bbbb2222"

    async def test_run_after_regressed_run_measures_from_regressed_run(
        self, tmp_path: Path
    ) -> None:
        """M1: After clock-regressed B syncs and runs, C's gap measures from B, not A."""
        ws = "mic-01"
        jpath = tmp_path / ws / "journal" / "segments-2027-03-01.jsonl"
        stem_b800 = "2027-03-01T12-00-00Z_10s_bbbb2222_00000800"
        for stem, run_id, seq, started_at, synced in [
            (
                "2027-03-01T10-00-50Z_10s_aaaa1111_00000005",
                "aaaa1111",
                5,
                "2027-03-01T10:00:50Z",
                True,
            ),
            (
                "2027-03-01T09-41-00Z_10s_bbbb2222_00000000_unsynced",
                "bbbb2222",
                0,
                "2027-03-01T09:41:00Z",
                False,
            ),
            (stem_b800, "bbbb2222", 800, "2027-03-01T12:00:00Z", True),
            (
                "2027-03-01T12-00-15Z_10s_cccc3333_00000000",
                "cccc3333",
                0,
                "2027-03-01T12:00:15Z",
                True,
            ),
        ]:
            _append_journal_line(
                jpath,
                _make_journal_entry(
                    stem=stem,
                    run_id=run_id,
                    sequence=seq,
                    started_at=started_at,
                    clock_synced=synced,
                    raw_rate=48000,
                    raw_frames=480000,
                    include_processed=False,
                ),
            )

        session = AsyncMock()
        empty = MagicMock()
        empty.all.return_value = []
        session.execute.return_value = empty

        state = indexer.IndexerState()
        result = await indexer.index_recordings(session, tmp_path, state=state)
        assert [(g.prev_run_id, g.run_id) for g in result.cross_run_gaps] == [
            ("aaaa1111", "bbbb2222"),
            ("bbbb2222", "cccc3333"),
        ]
        last = result.cross_run_gaps[-1]
        assert last.prev_segment == stem_b800
        assert last.gap_s == pytest.approx(5.0)

    async def test_offline_station_restart_after_clock_reset_emits_gap(
        self, tmp_path: Path
    ) -> None:
        """M1: Offline station (unsynced A -> unsynced earlier B) still emits A -> B gap."""
        ws = "mic-01"
        jpath = tmp_path / ws / "journal" / "segments-2027-03-01.jsonl"
        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem="2027-03-01T10-00-50Z_10s_aaaa1111_00000005_unsynced",
                run_id="aaaa1111",
                sequence=5,
                started_at="2027-03-01T10:00:50Z",
                clock_synced=False,
                raw_rate=48000,
                raw_frames=480000,
                include_processed=False,
            ),
        )
        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem="2027-03-01T09-30-00Z_10s_bbbb2222_00000000_unsynced",
                run_id="bbbb2222",
                sequence=0,
                started_at="2027-03-01T09:30:00Z",
                clock_synced=False,
                raw_rate=48000,
                raw_frames=480000,
                include_processed=False,
            ),
        )

        session = AsyncMock()
        empty = MagicMock()
        empty.all.return_value = []
        session.execute.return_value = empty

        state = indexer.IndexerState()
        result = await indexer.index_recordings(session, tmp_path, state=state)
        assert [(g.prev_run_id, g.run_id) for g in result.cross_run_gaps] == [
            ("aaaa1111", "bbbb2222")
        ]

    async def test_backfilled_tail_segment_after_new_run_pins_gap_and_still_indexes(
        self, tmp_path: Path
    ) -> None:
        """L1: Journal order A0, A4, B0, A5 pins A4->B0 gap (no retroactive edit) and indexes A5."""
        ws = "mic-01"
        jpath = tmp_path / ws / "journal" / "segments-2027-03-01.jsonl"
        stem_a0 = "2027-03-01T10-00-00Z_10s_aaaa1111_00000000"
        stem_a4 = "2027-03-01T10-00-40Z_10s_aaaa1111_00000004"
        stem_b0 = "2027-03-01T10-01-15Z_10s_bbbb2222_00000000"
        stem_a5 = "2027-03-01T10-00-50Z_10s_aaaa1111_00000005"

        for stem, run_id, seq, started_at in [
            (stem_a0, "aaaa1111", 0, "2027-03-01T10:00:00Z"),
            (stem_a4, "aaaa1111", 4, "2027-03-01T10:00:40Z"),
            (stem_b0, "bbbb2222", 0, "2027-03-01T10:01:15Z"),
            # Previous run's final segment A5 is backfilled after B0 was already journaled.
            (stem_a5, "aaaa1111", 5, "2027-03-01T10:00:50Z"),
        ]:
            _touch_audio(tmp_path / ws / "data" / "raw" / f"{stem}.flac")
            _append_journal_line(
                jpath,
                _make_journal_entry(
                    stem=stem,
                    run_id=run_id,
                    sequence=seq,
                    started_at=started_at,
                    raw_rate=48000,
                    raw_frames=480000,
                    include_processed=False,
                ),
            )

        session = _mock_session()
        state = indexer.IndexerState()
        with (
            patch.object(
                indexer, "extract_metadata", side_effect=AssertionError("must use journal metadata")
            ),
            structlog.testing.capture_logs() as logs,
        ):
            result = await indexer.index_recordings(session, tmp_path, state=state)

        # Gap is measured from the last segment journaled before B0 (A4 ending 10:00:50Z ->
        # B0 starting 10:01:15Z = 25.0s, one 10s segment wider than end(A5)->start(B0)) and
        # is not retroactively rewritten when A5 arrives later.
        assert len(result.cross_run_gaps) == 1
        gap = result.cross_run_gaps[0]
        assert gap.prev_run_id == "aaaa1111"
        assert gap.run_id == "bbbb2222"
        assert gap.prev_segment == stem_a4
        assert gap.segment == stem_b0
        assert gap.gap_s == pytest.approx(25.0)

        gap_logs = [evt for evt in logs if evt.get("event") == "indexer.cross_run_gap"]
        assert len(gap_logs) == 1
        assert gap_logs[0]["prev_segment"] == stem_a4
        assert gap_logs[0]["segment"] == stem_b0
        assert gap_logs[0]["gap_s"] == pytest.approx(25.0)

        # A5 is still indexed normally from its journal metadata when its file exists on disk.
        assert result.new == 4
        inserted = [
            _compiled_params(call.args[0])
            for call in session.execute.call_args_list[2:]
            if call.args and hasattr(call.args[0], "compile")
        ]
        by_raw_path = {params["raw_path"]: params for params in inserted}
        a5_key = f"{ws}/data/raw/{stem_a5}.flac"
        assert a5_key in by_raw_path
        assert by_raw_path[a5_key]["duration_s"] == pytest.approx(10.0)
        assert by_raw_path[a5_key]["started_at"] == datetime(2027, 3, 1, 10, 0, 50, tzinfo=UTC)

    async def test_first_read_of_new_day_journal_must_not_swallow_live_gap_or_frames_lost(
        self, tmp_path: Path
    ) -> None:
        """L1: New UTC day journal in a running process must not downgrade live alerts to replay."""
        ws = "mic-01"
        raw = tmp_path / ws / "data" / "raw"
        jdir = tmp_path / ws / "journal"
        a0 = "2027-01-01T23-59-40Z_10s_aaaa1111_00000000"
        b0 = "2027-01-02T00-00-30Z_10s_bbbb2222_00000000"

        # Cycle 1: run A on day 1, journaled
        _create_real_wav(raw / f"{a0}.wav", duration_s=10.0, sample_rate_hz=8000)
        _append_journal_line(
            jdir / "segments-2027-01-01.jsonl",
            _make_journal_entry(
                stem=a0,
                run_id="aaaa1111",
                sequence=0,
                started_at="2027-01-01T23:59:40Z",
                raw_rate=8000,
                raw_frames=80000,
                raw_size_bytes=160044,
                ext="wav",
                include_processed=False,
            ),
        )
        state = indexer.IndexerState()
        r1 = await indexer.index_recordings(_mock_session(), tmp_path, state=state)
        assert r1.new == 1

        # Cycle 2: B0 promoted on day 2 before its journal line arrives -> directory fallback
        _create_real_wav(raw / f"{b0}.wav", duration_s=10.0, sample_rate_hz=8000)
        r2 = await indexer.index_recordings(_mock_session(), tmp_path, state=state)
        assert r2.new == 1

        # Cycle 3: first line of brand-new day-2 journal arrives (B0 row already exists in DB)
        _append_journal_line(
            jdir / "segments-2027-01-02.jsonl",
            _make_journal_entry(
                stem=b0,
                run_id="bbbb2222",
                sequence=0,
                started_at="2027-01-02T00:00:30Z",
                raw_rate=8000,
                raw_frames=80000,
                raw_size_bytes=160044,
                frames_lost_before=512,
                ext="wav",
                include_processed=False,
            ),
        )
        b0_rel = f"{ws}/data/raw/{b0}.wav"
        with structlog.testing.capture_logs() as logs:
            r3 = await indexer.index_recordings(
                _mock_session(existing_rows=[(b0_rel, None, 160044)]), tmp_path, state=state
            )

        assert len(r3.cross_run_gaps) == 1
        assert r3.cross_run_gaps[0].gap_s == pytest.approx(40.0)
        gap_events = [e for e in logs if e.get("event") == "indexer.cross_run_gap"]
        fl_events = [e for e in logs if e.get("event") == "indexer.segment_frames_lost"]
        assert len(gap_events) == 1
        assert gap_events[0]["gap_s"] == pytest.approx(40.0)
        assert len(fl_events) == 1
        assert fl_events[0]["frames_lost_before"] == 512

    async def test_unseen_synced_backfill_split_across_poll_cycles_emits_no_negative_gap(
        self, tmp_path: Path
    ) -> None:
        """F2: Unseen synced backfill in cycle 2 before B resumes in cycle 3 emits no gap."""
        ws = "mic-01"
        jpath = tmp_path / ws / "journal" / "segments-2027-03-01.jsonl"
        state = indexer.IndexerState()
        empty_res = MagicMock()
        empty_res.all.return_value = []
        session = AsyncMock()
        session.execute.return_value = empty_res

        # Cycle 1: E0 -> B0 (both clock-synced)
        for stem, run_id, seq, started_at in [
            ("2027-03-01T10-00-00Z_10s_eeee0000_00000000", "eeee0000", 0, "2027-03-01T10:00:00Z"),
            ("2027-03-01T10-00-30Z_10s_bbbb2222_00000000", "bbbb2222", 0, "2027-03-01T10:00:30Z"),
        ]:
            _append_journal_line(
                jpath,
                _make_journal_entry(
                    stem=stem,
                    run_id=run_id,
                    sequence=seq,
                    started_at=started_at,
                    raw_rate=48000,
                    raw_frames=480000,
                    include_processed=False,
                ),
            )
        r1 = await indexer.index_recordings(session, tmp_path, state=state)
        assert [(g.prev_run_id, g.run_id) for g in r1.cross_run_gaps] == [("eeee0000", "bbbb2222")]

        # Cycle 2: silva-rescue appends unseen earlier synced run A0, A1 while B is still recording
        for stem, seq, started_at in [
            ("2027-03-01T10-00-12Z_10s_aaaa1111_00000000", 0, "2027-03-01T10:00:12Z"),
            ("2027-03-01T10-00-17Z_10s_aaaa1111_00000001", 1, "2027-03-01T10:00:17Z"),
        ]:
            _append_journal_line(
                jpath,
                _make_journal_entry(
                    stem=stem,
                    run_id="aaaa1111",
                    sequence=seq,
                    started_at=started_at,
                    raw_rate=48000,
                    raw_frames=240000,
                    include_processed=False,
                ),
            )
        with structlog.testing.capture_logs() as logs2:
            r2 = await indexer.index_recordings(session, tmp_path, state=state)

        # Cycle 3: active run B writes its next segment B1
        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem="2027-03-01T10-00-40Z_10s_bbbb2222_00000001",
                run_id="bbbb2222",
                sequence=1,
                started_at="2027-03-01T10:00:40Z",
                raw_rate=48000,
                raw_frames=480000,
                include_processed=False,
            ),
        )
        with structlog.testing.capture_logs() as logs3:
            r3 = await indexer.index_recordings(session, tmp_path, state=state)

        assert r2.cross_run_gaps == []
        assert r3.cross_run_gaps == []
        assert not any(evt.get("event") == "indexer.cross_run_gap" for evt in logs2 + logs3)

    async def test_unseen_synced_backfill_followed_by_new_run_measures_from_active_run(
        self, tmp_path: Path
    ) -> None:
        """F2: Rescue of unseen older synced run A between B and new run C emits only B -> C."""
        ws = "mic-01"
        jpath = tmp_path / ws / "journal" / "segments-2027-01-01.jsonl"
        state = indexer.IndexerState()
        empty_res = MagicMock()
        empty_res.all.return_value = []
        session = AsyncMock()
        session.execute.return_value = empty_res

        for stem, seq, started_at in [
            ("2027-01-01T08-00-00Z_10s_bbbb2222_00000000", 0, "2027-01-01T08:00:00Z"),
            ("2027-01-01T08-00-10Z_10s_bbbb2222_00000001", 1, "2027-01-01T08:00:10Z"),
        ]:
            _append_journal_line(
                jpath,
                _make_journal_entry(
                    stem=stem,
                    run_id="bbbb2222",
                    sequence=seq,
                    started_at=started_at,
                    raw_rate=48000,
                    raw_frames=480000,
                    include_processed=False,
                ),
            )
        r1 = await indexer.index_recordings(session, tmp_path, state=state)
        assert r1.cross_run_gaps == []

        # Restart rescues older unseen synced run A (07:00), then new run C starts at 08:01:00
        for stem, run_id, started_at in [
            ("2027-01-01T07-00-00Z_10s_aaaa1111_00000000", "aaaa1111", "2027-01-01T07:00:00Z"),
            ("2027-01-01T08-01-00Z_10s_cccc3333_00000000", "cccc3333", "2027-01-01T08:01:00Z"),
        ]:
            _append_journal_line(
                jpath,
                _make_journal_entry(
                    stem=stem,
                    run_id=run_id,
                    sequence=0,
                    started_at=started_at,
                    raw_rate=48000,
                    raw_frames=480000,
                    include_processed=False,
                ),
            )
        r2 = await indexer.index_recordings(session, tmp_path, state=state)
        assert [(g.prev_run_id, g.run_id) for g in r2.cross_run_gaps] == [("bbbb2222", "cccc3333")]
        assert r2.cross_run_gaps[0].gap_s == pytest.approx(40.0)

    async def test_synced_reload_with_small_overlap_is_a_new_run(self, tmp_path: Path) -> None:
        """M1: Synced quick restart/reload within 2.5 s timeline drift advances watermark to B."""
        ws = "mic-01"
        jpath = tmp_path / ws / "journal" / "segments-2027-01-01.jsonl"
        state = indexer.IndexerState()
        empty_res = MagicMock()
        empty_res.all.return_value = []
        session = AsyncMock()
        session.execute.return_value = empty_res

        # Run A: nominal 08:00:00 .. 08:00:30; config reload starts synced run B at 08:00:29.5
        for stem, run_id, seq, started_at in [
            ("2027-01-01T08-00-00Z_10s_aaaa1111_00000000", "aaaa1111", 0, "2027-01-01T08:00:00Z"),
            ("2027-01-01T08-00-10Z_10s_aaaa1111_00000001", "aaaa1111", 1, "2027-01-01T08:00:10Z"),
            ("2027-01-01T08-00-20Z_10s_aaaa1111_00000002", "aaaa1111", 2, "2027-01-01T08:00:20Z"),
            (
                "2027-01-01T08-00-29Z_10s_bbbb2222_00000000",
                "bbbb2222",
                0,
                "2027-01-01T08:00:29.500000Z",
            ),
            (
                "2027-01-01T08-00-39Z_10s_bbbb2222_00000001",
                "bbbb2222",
                1,
                "2027-01-01T08:00:39.500000Z",
            ),
            (
                "2027-01-01T08-00-49Z_10s_bbbb2222_00000002",
                "bbbb2222",
                2,
                "2027-01-01T08:00:49.500000Z",
            ),
        ]:
            _append_journal_line(
                jpath,
                _make_journal_entry(
                    stem=stem,
                    run_id=run_id,
                    sequence=seq,
                    started_at=started_at,
                    raw_rate=48000,
                    raw_frames=480000,
                    include_processed=False,
                ),
            )
        r1 = await indexer.index_recordings(session, tmp_path, state=state)

        # Later run C starts at 12:00:00; gap must measure from B's end (08:00:59.5), not A's.
        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem="2027-01-01T12-00-00Z_10s_cccc3333_00000000",
                run_id="cccc3333",
                sequence=0,
                started_at="2027-01-01T12:00:00Z",
                raw_rate=48000,
                raw_frames=480000,
                include_processed=False,
            ),
        )
        r2 = await indexer.index_recordings(session, tmp_path, state=state)

        assert [(g.prev_run_id, g.run_id) for g in r1.cross_run_gaps] == [("aaaa1111", "bbbb2222")]
        assert r1.cross_run_gaps[0].gap_s == pytest.approx(-0.5)
        assert [(g.prev_run_id, g.run_id) for g in r2.cross_run_gaps] == [("bbbb2222", "cccc3333")]
        assert r2.cross_run_gaps[0].gap_s == pytest.approx(4 * 3600 - 59.5)

    async def test_synced_restart_after_large_backward_step_promotes_once_run_overtakes_watermark(
        self, tmp_path: Path
    ) -> None:
        """M1: Even a synced restart > 2.5 s behind promotes once a later segment passes A's end."""
        ws = "mic-01"
        jpath = tmp_path / ws / "journal" / "segments-2027-01-01.jsonl"
        state = indexer.IndexerState()
        empty_res = MagicMock()
        empty_res.all.return_value = []
        session = AsyncMock()
        session.execute.return_value = empty_res

        # Run A ends 08:00:30; synced run B starts at 08:00:20 (10 s backward step), then B1 ends
        # at 08:00:40 (> A's end).
        for stem, run_id, seq, started_at in [
            ("2027-01-01T08-00-20Z_10s_aaaa1111_00000002", "aaaa1111", 2, "2027-01-01T08:00:20Z"),
            ("2027-01-01T08-00-20Z_10s_bbbb2222_00000000", "bbbb2222", 0, "2027-01-01T08:00:20Z"),
            ("2027-01-01T08-00-30Z_10s_bbbb2222_00000001", "bbbb2222", 1, "2027-01-01T08:00:30Z"),
        ]:
            _append_journal_line(
                jpath,
                _make_journal_entry(
                    stem=stem,
                    run_id=run_id,
                    sequence=seq,
                    started_at=started_at,
                    raw_rate=48000,
                    raw_frames=480000,
                    include_processed=False,
                ),
            )
        r1 = await indexer.index_recordings(session, tmp_path, state=state)

        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem="2027-01-01T12-00-00Z_10s_cccc3333_00000000",
                run_id="cccc3333",
                sequence=0,
                started_at="2027-01-01T12:00:00Z",
                raw_rate=48000,
                raw_frames=480000,
                include_processed=False,
            ),
        )
        r2 = await indexer.index_recordings(session, tmp_path, state=state)

        assert [(g.prev_run_id, g.run_id) for g in r1.cross_run_gaps] == [("aaaa1111", "bbbb2222")]
        assert r1.cross_run_gaps[0].gap_s == pytest.approx(-10.0)
        assert [(g.prev_run_id, g.run_id) for g in r2.cross_run_gaps] == [("bbbb2222", "cccc3333")]
        assert r2.cross_run_gaps[0].gap_s == pytest.approx(4 * 3600 - 40.0)


@pytest.mark.unit
class TestJournalClockReanchorParsing:
    """Unit tests for v1.1.0 clock_reanchor journal parsing and state tracking."""

    def test_parse_run_and_sequence_extracts_canonical_and_ignores_legacy(self) -> None:
        assert indexer.parse_run_and_sequence(
            "2026-12-17T22-28-47Z_10s_145e560c_00000003_unsynced.flac"
        ) == ("145e560c", 3)
        assert indexer.parse_run_and_sequence("2026-12-17T22-32-05Z_10s_145e560c_00000004.wav") == (
            "145e560c",
            4,
        )
        assert indexer.parse_run_and_sequence("2025-12-01T12-00-00Z_10s.wav") == (None, None)

    def test_state_records_reanchor_and_adjusts_same_batch_cross_run_gap(
        self, tmp_path: Path
    ) -> None:
        ws = tmp_path / "mic-reanchor"
        (ws / "data" / "raw").mkdir(parents=True)
        jdir = ws / "journal"
        jdir.mkdir(parents=True)
        jpath = jdir / "segments-2026-12-17.jsonl"

        lines = [
            _make_journal_entry(
                stem="2026-12-17T22-30-51Z_10s_46207b52_00000115",
                run_id="46207b52",
                sequence=115,
                started_at="2026-12-17T22:30:51.560000Z",
                clock_synced=True,
                include_processed=False,
            ),
            _make_journal_entry(
                stem="2026-12-17T22-28-47Z_10s_145e560c_00000000_unsynced",
                run_id="145e560c",
                sequence=0,
                started_at="2026-12-17T22:28:47.114000Z",
                clock_synced=False,
                include_processed=False,
            ),
            _make_journal_entry(
                stem="2026-12-17T22-31-44Z_10s_145e560c_00000001",
                run_id="145e560c",
                sequence=1,
                started_at="2026-12-17T22:31:44.990000Z",
                clock_synced=True,
                include_processed=False,
                extra_top={
                    "clock_reanchor": {
                        "run_id": "145e560c",
                        "at_sequence": 1,
                        "offset_s": 167.876,
                    }
                },
            ),
        ]
        for line in lines:
            _append_journal_line(jpath, line)

        state = indexer.IndexerState()
        state.refresh(tmp_path)

        reanchor = state.run_reanchor("mic-reanchor", "145e560c")
        assert reanchor is not None
        assert (reanchor.at_sequence, reanchor.offset_s) == (1, pytest.approx(167.876))
        gaps = state.drain_cross_run_gaps()
        assert len(gaps) == 1
        assert gaps[0].gap_s == pytest.approx(33.43, abs=0.01)

    async def test_cross_cycle_clock_reanchor_reports_corrected_gap_once_never_uncorrected(
        self, tmp_path: Path
    ) -> None:
        """R5: Unsynced run in cycle 1 + clock_reanchor in cycle 2 emits corrected gap once."""
        ws = "mic-reanchor-cross"
        jdir = tmp_path / ws / "journal"
        jdir.mkdir(parents=True)
        jpath = jdir / "segments-2026-12-17.jsonl"

        # Cycle 1: Run A (synced) followed by Run B seq 0 (unsynced, regressed clock)
        for line in (
            _make_journal_entry(
                stem="2026-12-17T22-30-51Z_10s_46207b52_00000115",
                run_id="46207b52",
                sequence=115,
                started_at="2026-12-17T22:30:51.560000Z",
                clock_synced=True,
                include_processed=False,
            ),
            _make_journal_entry(
                stem="2026-12-17T22-28-47Z_10s_145e560c_00000000_unsynced",
                run_id="145e560c",
                sequence=0,
                started_at="2026-12-17T22:28:47.114000Z",
                clock_synced=False,
                include_processed=False,
            ),
        ):
            _append_journal_line(jpath, line)

        session = AsyncMock()
        empty = MagicMock()
        empty.all.return_value = []
        session.execute.return_value = empty

        state = indexer.IndexerState()
        with structlog.testing.capture_logs() as logs1:
            r1 = await indexer.index_recordings(session, tmp_path, state=state)

        assert r1.cross_run_gaps == []
        assert not any(evt.get("event") == "indexer.cross_run_gap" for evt in logs1)

        # Cycle 2: NTP syncs on seq 1 with clock_reanchor (+167.876 s)
        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem="2026-12-17T22-31-44Z_10s_145e560c_00000001",
                run_id="145e560c",
                sequence=1,
                started_at="2026-12-17T22:31:44.990000Z",
                clock_synced=True,
                include_processed=False,
                extra_top={
                    "clock_reanchor": {
                        "run_id": "145e560c",
                        "at_sequence": 1,
                        "offset_s": 167.876,
                    }
                },
            ),
        )
        # Mock mic lookup returning None (DB correction is tested separately)
        mic_none = MagicMock()
        mic_none.fetchone.return_value = None
        session.execute.return_value = mic_none

        with structlog.testing.capture_logs() as logs2:
            r2 = await indexer.index_recordings(session, tmp_path, state=state)

        assert len(r2.cross_run_gaps) == 1
        assert r2.cross_run_gaps[0].prev_run_id == "46207b52"
        assert r2.cross_run_gaps[0].run_id == "145e560c"
        assert r2.cross_run_gaps[0].gap_s == pytest.approx(33.43, abs=0.01)
        gap_logs2 = [evt for evt in logs2 if evt.get("event") == "indexer.cross_run_gap"]
        assert len(gap_logs2) == 1
        assert gap_logs2[0]["gap_s"] == pytest.approx(33.43, abs=0.01)

        # Cycle 3: normal synced continuation of Run B emits no further gap
        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem="2026-12-17T22-31-54Z_10s_145e560c_00000002",
                run_id="145e560c",
                sequence=2,
                started_at="2026-12-17T22:31:54.990000Z",
                clock_synced=True,
                include_processed=False,
            ),
        )
        with structlog.testing.capture_logs() as logs3:
            r3 = await indexer.index_recordings(session, tmp_path, state=state)

        assert r3.cross_run_gaps == []
        assert not any(evt.get("event") == "indexer.cross_run_gap" for evt in logs3)

    async def test_cross_cycle_clock_reanchor_forward_unsynced_clock_reports_corrected_gap_once(
        self, tmp_path: Path
    ) -> None:
        """R5: Forward-drifted unsynced run in cycle 1 + negative offset_s in cycle 2."""
        ws = "mic-reanchor-fwd"
        jdir = tmp_path / ws / "journal"
        jdir.mkdir(parents=True)
        jpath = jdir / "segments-2026-12-17.jsonl"

        for line in (
            _make_journal_entry(
                stem="2026-12-17T22-30-50Z_10s_46207b52_00000115",
                run_id="46207b52",
                sequence=115,
                started_at="2026-12-17T22:30:50Z",
                clock_synced=True,
                include_processed=False,
            ),
            # Unsynced clock jumped +600 s ahead; real start was 22:31:20 (gap = 20 s)
            _make_journal_entry(
                stem="2026-12-17T22-41-20Z_10s_145e560c_00000000_unsynced",
                run_id="145e560c",
                sequence=0,
                started_at="2026-12-17T22:41:20Z",
                clock_synced=False,
                include_processed=False,
            ),
        ):
            _append_journal_line(jpath, line)

        session = AsyncMock()
        empty = MagicMock()
        empty.all.return_value = []
        session.execute.return_value = empty

        state = indexer.IndexerState()
        with structlog.testing.capture_logs() as logs1:
            r1 = await indexer.index_recordings(session, tmp_path, state=state)

        assert r1.cross_run_gaps == []
        assert not any(evt.get("event") == "indexer.cross_run_gap" for evt in logs1)

        _append_journal_line(
            jpath,
            _make_journal_entry(
                stem="2026-12-17T22-31-30Z_10s_145e560c_00000001",
                run_id="145e560c",
                sequence=1,
                started_at="2026-12-17T22:31:30Z",
                clock_synced=True,
                include_processed=False,
                extra_top={
                    "clock_reanchor": {
                        "run_id": "145e560c",
                        "at_sequence": 1,
                        "offset_s": -600.0,
                    }
                },
            ),
        )
        mic_none = MagicMock()
        mic_none.fetchone.return_value = None
        session.execute.return_value = mic_none

        with structlog.testing.capture_logs() as logs2:
            r2 = await indexer.index_recordings(session, tmp_path, state=state)

        assert len(r2.cross_run_gaps) == 1
        assert r2.cross_run_gaps[0].gap_s == pytest.approx(20.0, abs=0.01)
        gap_logs2 = [evt for evt in logs2 if evt.get("event") == "indexer.cross_run_gap"]
        assert len(gap_logs2) == 1
        assert gap_logs2[0]["gap_s"] == pytest.approx(20.0, abs=0.01)

    async def test_reanchor_accepts_rate_tracked_same_run_overlap_and_rejects_excess(
        self, tmp_path: Path
    ) -> None:
        """R4: Nominal duration overlaps rate-tracked starts up to 20 ms; excess is rejected."""
        db_path = tmp_path / "station.db"
        conn = sqlite3.connect(db_path, isolation_level=None)
        migrate(conn)
        conn.close()

        engine = create_station_engine(db_path)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            ws_ok = "mic-clk1-r4-ok"
            ws_bad = "mic-clk1-r4-bad"
            async with factory() as session:
                session.add_all(
                    [
                        Microphone(
                            hardware_id="hw-clk1-r4-ok",
                            name="CLK1 R4 OK Mic",
                            serial_number="SN-CLK1-1",
                            model="Test",
                            hardware={},
                            workspace_name=ws_ok,
                        ),
                        Microphone(
                            hardware_id="hw-clk1-r4-bad",
                            name="CLK1 R4 Bad Mic",
                            serial_number="SN-CLK1-2",
                            model="Test",
                            hardware={},
                            workspace_name=ws_bad,
                        ),
                    ]
                )
                await session.commit()

            # Case 1: +500 ppm microphone -> 10 s nominal segment takes 9.995 s true time,
            # so corrected seq 1 nominal end overlaps seq 2 start by 5 ms (5_000 us > old 1_000 us).
            rec_root = tmp_path / "recordings"
            raw_ok = rec_root / ws_ok / "data" / "raw"
            raw_ok.mkdir(parents=True)
            jdir_ok = rec_root / ws_ok / "journal"
            jdir_ok.mkdir(parents=True)
            jpath_ok = jdir_ok / "segments-2026-12-17.jsonl"

            stems_ok = [
                (
                    "2026-12-17T22-28-47Z_10s_c1000001_00000000_unsynced",
                    0,
                    "2026-12-17T22:28:47.000000Z",
                    False,
                    None,
                ),
                (
                    "2026-12-17T22-28-56Z_10s_c1000001_00000001_unsynced",
                    1,
                    "2026-12-17T22:28:56.995000Z",
                    False,
                    None,
                ),
                (
                    "2026-12-17T22-31-54Z_10s_c1000001_00000002",
                    2,
                    "2026-12-17T22:31:54.866000Z",
                    True,
                    {"run_id": "c1000001", "at_sequence": 2, "offset_s": 167.876},
                ),
            ]
            for stem, seq, started_at, synced, reanchor in stems_ok:
                (raw_ok / f"{stem}.flac").write_bytes(b"a" * 64)
                _append_journal_line(
                    jpath_ok,
                    _make_journal_entry(
                        stem=stem,
                        run_id="c1000001",
                        sequence=seq,
                        started_at=started_at,
                        clock_synced=synced,
                        include_processed=False,
                        raw_size_bytes=64,
                        extra_top={"clock_reanchor": reanchor} if reanchor is not None else None,
                    ),
                )

            # Case 2: 25 ms overlap (exceeds R2's 20 ms bound) must still be rejected.
            raw_bad = rec_root / ws_bad / "data" / "raw"
            raw_bad.mkdir(parents=True)
            jdir_bad = rec_root / ws_bad / "journal"
            jdir_bad.mkdir(parents=True)
            jpath_bad = jdir_bad / "segments-2026-12-17.jsonl"

            stems_bad = [
                (
                    "2026-12-17T22-28-47Z_10s_c1000002_00000000_unsynced",
                    0,
                    "2026-12-17T22:28:47.000000Z",
                    False,
                    None,
                ),
                (
                    "2026-12-17T22-31-44Z_10s_c1000002_00000001",
                    1,
                    "2026-12-17T22:31:44.851000Z",
                    True,
                    {"run_id": "c1000002", "at_sequence": 1, "offset_s": 167.876},
                ),
            ]
            for stem, seq, started_at, synced, reanchor in stems_bad:
                (raw_bad / f"{stem}.flac").write_bytes(b"b" * 64)
                _append_journal_line(
                    jpath_bad,
                    _make_journal_entry(
                        stem=stem,
                        run_id="c1000002",
                        sequence=seq,
                        started_at=started_at,
                        clock_synced=synced,
                        include_processed=False,
                        raw_size_bytes=64,
                        extra_top={"clock_reanchor": reanchor} if reanchor is not None else None,
                    ),
                )

            with structlog.testing.capture_logs() as logs:
                async with factory() as session:
                    await indexer.index_recordings(session, rec_root, state=indexer.IndexerState())

            async with factory() as session:
                ok_rows = (
                    (
                        await session.execute(
                            select(Recording)
                            .where(Recording.run_id == "c1000001")
                            .order_by(Recording.sequence)
                        )
                    )
                    .scalars()
                    .all()
                )
                bad_rows = (
                    (
                        await session.execute(
                            select(Recording)
                            .where(Recording.run_id == "c1000002")
                            .order_by(Recording.sequence)
                        )
                    )
                    .scalars()
                    .all()
                )

            assert [r.time_quality for r in ok_rows] == ["corrected", "corrected", "synced"]
            assert ok_rows[1].started_at == datetime(2026, 12, 17, 22, 31, 44, 871000, tzinfo=UTC)
            assert [r.time_quality for r in bad_rows] == ["unsynced", "synced"]
            assert any(
                e.get("event") == "indexer.clock_reanchor_overlap" and e.get("run_id") == "c1000002"
                for e in logs
            )
        finally:
            await engine.dispose()

    async def test_reanchor_scales_same_run_overlap_tolerance_with_segment_length(
        self, tmp_path: Path
    ) -> None:
        """F3: Longer segments (60 s, 120 s) scale same-run tolerance up to 2 ms/s; excess fails."""
        db_path = tmp_path / "station_long.db"
        conn = sqlite3.connect(db_path, isolation_level=None)
        migrate(conn)
        conn.close()

        engine = create_station_engine(db_path)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            ws_120_ok = "mic-clk1-f3-120-ok"
            ws_120_bad = "mic-clk1-f3-120-bad"
            async with factory() as session:
                session.add_all(
                    [
                        Microphone(
                            hardware_id="hw-clk1-f3-120-ok",
                            name="CLK1 F3 120s OK",
                            serial_number="SN-CLK1-F3-1",
                            model="Test",
                            hardware={},
                            workspace_name=ws_120_ok,
                        ),
                        Microphone(
                            hardware_id="hw-clk1-f3-120-bad",
                            name="CLK1 F3 120s Bad",
                            serial_number="SN-CLK1-F3-2",
                            model="Test",
                            hardware={},
                            workspace_name=ws_120_bad,
                        ),
                    ]
                )
                await session.commit()

            rec_root = tmp_path / "recordings_long"
            # Case 1: 120 s segments at +178 ppm -> true duration is 119.97864 s, so corrected
            # seq 0 nominal end (120.0 s) overlaps seq 1 start by 21.36 ms (> old fixed 20 ms).
            raw_ok = rec_root / ws_120_ok / "data" / "raw"
            raw_ok.mkdir(parents=True)
            jdir_ok = rec_root / ws_120_ok / "journal"
            jdir_ok.mkdir(parents=True)
            jpath_ok = jdir_ok / "segments-2026-12-17.jsonl"

            frames_120s = 48_000 * 120
            for stem, seq, started_at, synced, reanchor in [
                (
                    "2026-12-17T22-28-00Z_120s_f3000001_00000000_unsynced",
                    0,
                    "2026-12-17T22:28:00.000000Z",
                    False,
                    None,
                ),
                (
                    "2026-12-17T22-32-47Z_120s_f3000001_00000001",
                    1,
                    "2026-12-17T22:32:47.854640Z",
                    True,
                    {"run_id": "f3000001", "at_sequence": 1, "offset_s": 167.876},
                ),
            ]:
                (raw_ok / f"{stem}.flac").write_bytes(b"a" * 64)
                _append_journal_line(
                    jpath_ok,
                    _make_journal_entry(
                        stem=stem,
                        run_id="f3000001",
                        sequence=seq,
                        started_at=started_at,
                        clock_synced=synced,
                        raw_rate=48_000,
                        raw_frames=frames_120s,
                        include_processed=False,
                        raw_size_bytes=64,
                        extra_top={"clock_reanchor": reanchor} if reanchor is not None else None,
                    ),
                )

            # Case 2: 120 s segment with 300 ms overlap (> 240 ms = 2 ms/s) must be rejected.
            raw_bad = rec_root / ws_120_bad / "data" / "raw"
            raw_bad.mkdir(parents=True)
            jdir_bad = rec_root / ws_120_bad / "journal"
            jdir_bad.mkdir(parents=True)
            jpath_bad = jdir_bad / "segments-2026-12-17.jsonl"

            for stem, seq, started_at, synced, reanchor in [
                (
                    "2026-12-17T22-28-00Z_120s_f3000002_00000000_unsynced",
                    0,
                    "2026-12-17T22:28:00.000000Z",
                    False,
                    None,
                ),
                (
                    "2026-12-17T22-32-47Z_120s_f3000002_00000001",
                    1,
                    "2026-12-17T22:32:47.576000Z",
                    True,
                    {"run_id": "f3000002", "at_sequence": 1, "offset_s": 167.876},
                ),
            ]:
                (raw_bad / f"{stem}.flac").write_bytes(b"b" * 64)
                _append_journal_line(
                    jpath_bad,
                    _make_journal_entry(
                        stem=stem,
                        run_id="f3000002",
                        sequence=seq,
                        started_at=started_at,
                        clock_synced=synced,
                        raw_rate=48_000,
                        raw_frames=frames_120s,
                        include_processed=False,
                        raw_size_bytes=64,
                        extra_top={"clock_reanchor": reanchor} if reanchor is not None else None,
                    ),
                )

            with structlog.testing.capture_logs() as logs:
                async with factory() as session:
                    await indexer.index_recordings(session, rec_root, state=indexer.IndexerState())

            async with factory() as session:
                ok_rows = (
                    (
                        await session.execute(
                            select(Recording)
                            .where(Recording.run_id == "f3000001")
                            .order_by(Recording.sequence)
                        )
                    )
                    .scalars()
                    .all()
                )
                bad_rows = (
                    (
                        await session.execute(
                            select(Recording)
                            .where(Recording.run_id == "f3000002")
                            .order_by(Recording.sequence)
                        )
                    )
                    .scalars()
                    .all()
                )

            assert [r.time_quality for r in ok_rows] == ["corrected", "synced"]
            assert [r.time_quality for r in bad_rows] == ["unsynced", "synced"]
            assert any(
                e.get("event") == "indexer.clock_reanchor_overlap" and e.get("run_id") == "f3000002"
                for e in logs
            )
        finally:
            await engine.dispose()
