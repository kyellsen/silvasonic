"""Unit tests for bounded on-demand journal loading across multiple workspaces.

Verifies that when one or more microphones have a backlog exceeding the
per-workspace in-memory journal cache (``_MAX_UNMATERIALIZED_JOURNAL_ENTRIES``),
each ``(workspace, day)`` journal file is loaded at most once per indexing cycle
while keeping memory strictly bounded.
"""

from __future__ import annotations

import json
import os
import time
import tracemalloc
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.processor import indexer

pytestmark = pytest.mark.unit

MIC_ID = uuid.UUID("0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f")


def _write(
    root: Path,
    ws: str,
    run_id: str,
    count: int,
    offset_s: int,
    *,
    day: datetime | None = None,
    seq_start: int = 0,
) -> None:
    jdir = root / ws / "journal"
    raw = root / ws / "data" / "raw"
    jdir.mkdir(parents=True, exist_ok=True)
    raw.mkdir(parents=True, exist_ok=True)
    base_day = day or datetime(2026, 6, 1, tzinfo=UTC)
    start = base_day + timedelta(seconds=offset_s)
    jfile = jdir / f"segments-{base_day:%Y-%m-%d}.jsonl"
    with jfile.open("a", encoding="utf-8") as fh:
        for i in range(count):
            seq = seq_start + i
            t = start + timedelta(seconds=10 * i)
            stem = f"{t:%Y-%m-%dT%H-%M-%S}Z_10s_{run_id}_{seq:08d}"
            (raw / f"{stem}.flac").write_bytes(b"x")
            entry = {
                "v": 1,
                "segment": stem,
                "run_id": run_id,
                "sequence": seq,
                "started_at": t.isoformat().replace("+00:00", "Z"),
                "clock_synced": True,
                "frames_lost_before": 0,
                "files": {
                    "raw": {
                        "name": f"{stem}.flac",
                        "sample_rate_hz": 48000,
                        "channels": 1,
                        "frames": 480000,
                        "size_bytes": 500000,
                        "sha256": "0123456789abcdef" * 4,
                    }
                },
            }
            fh.write(json.dumps(entry, separators=(",", ":")) + "\n")


def _session(n_segments: int) -> AsyncMock:
    session = AsyncMock()
    empty = MagicMock()
    empty.all.return_value = []
    mic = MagicMock()
    mic.fetchone.return_value = (MIC_ID,)
    ins = MagicMock()
    ins.rowcount = 1
    batches = (n_segments + 999) // 1000
    session.execute.side_effect = [empty] * batches + [mic, mic] + [ins] * (n_segments + 10)
    return session


@pytest.mark.unit
@pytest.mark.parametrize("workspaces", [1, 2])
async def test_on_demand_loader_calls(tmp_path: Path, workspaces: int) -> None:
    """At most one on-demand load per (workspace, day) per cycle for 1 and 2 workspaces."""
    per_ws = int(os.environ.get("RV4_PER_WS", "1500"))
    _write(tmp_path, "mic-01", "aaaa1111", per_ws, 0)
    if workspaces == 2:
        _write(tmp_path, "mic-02", "bbbb2222", per_ws, 3)
    state = indexer.IndexerState()
    real = indexer._load_journal_records_for_day
    calls = 0
    max_cached_per_ws = 0

    def spy(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls, max_cached_per_ws
        calls += 1
        for ws in ("mic-01", "mic-02"):
            max_cached_per_ws = max(max_cached_per_ws, len(state._journal_entries.get(ws, ())))
        return real(*args, **kwargs)

    t0 = time.perf_counter()
    with (
        patch.object(indexer, "_load_journal_records_for_day", side_effect=spy),
        patch.object(indexer, "extract_metadata", side_effect=AssertionError("no decode")),
    ):
        result = await indexer.index_recordings(
            _session(per_ws * workspaces), tmp_path, state=state
        )
    elapsed = time.perf_counter() - t0
    print(f"\nworkspaces={workspaces} new={result.new} loader_calls={calls} elapsed={elapsed:.2f}s")
    assert result.new == per_ws * workspaces
    # One load per (workspace, day) would be the bounded behaviour.
    assert calls <= workspaces, f"{calls} full re-reads of the day journal"
    # Per-workspace in-memory journal cache stays bounded at <= _MAX_UNMATERIALIZED_JOURNAL_ENTRIES
    assert max_cached_per_ws <= indexer._MAX_UNMATERIALIZED_JOURNAL_ENTRIES
    for ws in ("mic-01", "mic-02"):
        assert len(state._journal_entries.get(ws, ())) == 0


class _NoOpSession:
    """Minimal async session stub that avoids AsyncMock retaining every SQLAlchemy AST."""

    def __init__(self, n_segments: int) -> None:
        self._batches = (n_segments + 999) // 1000
        self._calls = 0
        self._empty = MagicMock()
        self._empty.all.return_value = []
        self._mic = MagicMock()
        self._mic.fetchone.return_value = (MIC_ID,)
        self._ins = MagicMock()
        self._ins.rowcount = 1

    async def execute(self, stmt: Any, *_args: Any, **_kwargs: Any) -> Any:
        self._calls += 1
        if self._calls <= self._batches:
            return self._empty
        if "microphones" in str(stmt):
            return self._mic
        return self._ins

    async def rollback(self) -> None:
        pass

    async def commit(self) -> None:
        pass


@pytest.mark.unit
async def test_on_demand_cache_stays_memory_bounded_across_multi_day_backlog(
    tmp_path: Path,
) -> None:
    """2 workspaces x 2 days loads each (workspace, day) once with bounded peak memory."""
    day1_count = 50
    day2_count = 1030
    day1 = datetime(2026, 6, 1, tzinfo=UTC)
    day2 = datetime(2026, 6, 2, tzinfo=UTC)
    for ws, run_id, offset_s in [("mic-01", "aaaa1111", 0), ("mic-02", "bbbb2222", 3)]:
        _write(tmp_path, ws, run_id, day1_count, offset_s, day=day1, seq_start=0)
        _write(tmp_path, ws, run_id, day2_count, offset_s, day=day2, seq_start=day1_count)

    total = (day1_count + day2_count) * 2
    state = indexer.IndexerState()
    real = indexer._load_journal_records_for_day
    loaded_keys: list[tuple[str, str]] = []

    def spy(recordings_dir: Path, workspace: str, day_str: str, wanted_names: set[str]) -> Any:
        loaded_keys.append((workspace, day_str))
        for ws in ("mic-01", "mic-02"):
            assert (
                len(state._journal_entries.get(ws, ()))
                <= indexer._MAX_UNMATERIALIZED_JOURNAL_ENTRIES
            )
        return real(recordings_dir, workspace, day_str, wanted_names)

    session: Any = _NoOpSession(total)
    tracemalloc.start()
    try:
        with (
            patch.object(indexer, "_load_journal_records_for_day", side_effect=spy),
            patch.object(indexer, "extract_metadata", side_effect=AssertionError("no decode")),
        ):
            result = await indexer.index_recordings(session, tmp_path, state=state)
        _current_b, peak_b = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result.new == total
    # Exactly 2 workspaces x 2 days -> at most 4 on-demand loads, no duplicate (ws, day) reloads
    assert len(loaded_keys) <= 4, f"reloaded day journals: {len(loaded_keys)}"
    assert len(loaded_keys) == len(set(loaded_keys))
    # Memory stays strictly bounded (single-day cache + capped per-workspace journal cache)
    assert peak_b < 12 * 1024 * 1024, f"peak traced memory {peak_b / (1024 * 1024):.1f} MiB"
    for ws in ("mic-01", "mic-02"):
        assert len(state._journal_entries.get(ws, ())) == 0
