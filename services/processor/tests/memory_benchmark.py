"""Memory and I/O benchmark helper for the Processor (Reconciliation, Indexer, Janitor).

Builds a realistic dual-stream Recorder workspace with ``N`` segments (``N`` raw files,
``N`` processed files, daily UTC segment journals, and ``N`` matching ``recordings``
rows in SQLite) and measures each component in an isolated child process using
Linux ``/proc/self/status`` ``RssAnon`` (anonymous memory, matching systemd's memory
accounting minus page cache).

Usage::

    PYTHONPATH=packages/core/src:services/processor/src
    python services/processor/tests/memory_benchmark.py --base-dir .tmp/bench
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

from silvasonic.core.database.schema import ensure_schema
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.schemas.settings import StorageSettings
from silvasonic.processor import indexer, janitor, reconciliation
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

#: Workspace directory name used by the benchmark fixture.
BENCH_WORKSPACE = "mic-bench-01"
#: Fixed microphone UUID so setup and worker child processes share it.
BENCH_MIC_ID = uuid.UUID("01930000-0000-7000-8000-000000000001")
#: Start time of segment 0 (old enough for closed-day journals to sit past buffer).
_START_UTC = datetime(2026, 11, 1, 0, 0, 0, tzinfo=UTC)
_SEGMENT_DURATION_S = 10
_RAW_RATE_HZ = 48_000
_RAW_FRAMES = _RAW_RATE_HZ * _SEGMENT_DURATION_S
_RUN_ID = "a1b2c3d4"


@dataclass(frozen=True, slots=True)
class PhaseMemory:
    """Anonymous memory (MiB) and duration observed for one component phase."""

    phase: str
    steady_mib: float
    peak_mib: float
    elapsed_s: float
    extra: dict[str, Any]


def read_rss_anon_kb() -> int:
    """Read current anonymous RSS (kB) from ``/proc/self/status``."""
    with open("/proc/self/status", encoding="ascii") as fh:
        for line in fh:
            if line.startswith("RssAnon:"):
                return int(line.split()[1])
    raise RuntimeError("RssAnon not found in /proc/self/status")


class _AnonSampler:
    """Background sampler tracking peak ``RssAnon`` (kB) over a phase."""

    def __init__(self, interval_s: float = 0.005) -> None:
        self._interval_s = interval_s
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._peak_kb = read_rss_anon_kb()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)

    def reset_peak(self) -> int:
        cur = read_rss_anon_kb()
        with self._lock:
            self._peak_kb = cur
        return cur

    def snapshot_peak(self) -> int:
        cur = read_rss_anon_kb()
        with self._lock:
            if cur > self._peak_kb:
                self._peak_kb = cur
            return self._peak_kb

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                cur = read_rss_anon_kb()
                with self._lock:
                    if cur > self._peak_kb:
                        self._peak_kb = cur
            except OSError:
                pass
            self._stop.wait(self._interval_s)


def _segment_stem(index: int, *, run_id: str = _RUN_ID) -> tuple[datetime, str]:
    started_at = _START_UTC + timedelta(seconds=_SEGMENT_DURATION_S * index)
    stem = f"{started_at:%Y-%m-%dT%H-%M-%S}Z_{_SEGMENT_DURATION_S}s_{run_id}_{index:08d}"
    return started_at, stem


def _journal_line(
    stem: str,
    started_at: datetime,
    sequence: int,
    *,
    dual_stream: bool,
    run_id: str = _RUN_ID,
) -> str:
    files: dict[str, Any] = {
        "raw": {
            "name": f"{stem}.flac",
            "sample_rate_hz": _RAW_RATE_HZ,
            "channels": 1,
            "frames": _RAW_FRAMES,
            "size_bytes": 16,
            "sha256": "0" * 64,
        }
    }
    if dual_stream:
        files["processed"] = {
            "name": f"{stem}.flac",
            "sample_rate_hz": _RAW_RATE_HZ,
            "channels": 1,
            "frames": _RAW_FRAMES,
            "size_bytes": 16,
            "sha256": "0" * 64,
        }
    payload = {
        "v": 1,
        "segment": stem,
        "run_id": run_id,
        "sequence": sequence,
        "started_at": started_at.isoformat().replace("+00:00", "Z"),
        "clock_synced": True,
        "frames_lost_before": 0,
        "files": files,
    }
    return json.dumps(payload, separators=(",", ":")) + "\n"


def build_workspace(
    root: Path,
    count: int,
    *,
    dual_stream: bool = True,
    write_journals: bool = True,
) -> tuple[Path, Path]:
    """Create a SQLite DB and Recorder workspace with *count* segments.

    Each segment gets a small file in ``data/raw`` (and ``data/processed`` when
    *dual_stream* is True), a matching row in ``recordings``, and an entry in
    its UTC daily journal file. Directory mtimes are backdated past the
    Indexer's racy-mtime window so idle-cycle checks work immediately.

    Returns:
        ``(db_path, recordings_dir)``.
    """
    if root.exists():
        shutil.rmtree(root)
    recordings_dir = root / "recordings"
    ws_dir = recordings_dir / BENCH_WORKSPACE
    raw_dir = ws_dir / "data" / "raw"
    proc_dir = ws_dir / "data" / "processed"
    jdir = ws_dir / "journal"
    raw_dir.mkdir(parents=True)
    if dual_stream:
        proc_dir.mkdir(parents=True)
    if write_journals:
        jdir.mkdir(parents=True)

    db_path = root / "station.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = OFF")
        ensure_schema(conn)
        conn.execute(
            """
            INSERT INTO microphones (
                id, hardware_id, name, serial_number, model,
                connection_state, enrollment_state, enabled, hardware, workspace_name
            ) VALUES (?, ?, ?, ?, ?, 'connected', 'enrolled', 1, '{}', ?)
            """,
            (
                BENCH_MIC_ID.hex,
                "hw-bench-01",
                "Bench Mic",
                "SN-BENCH-01",
                "UltraMic 384K EVO",
                BENCH_WORKSPACE,
            ),
        )
        conn.execute("INSERT OR REPLACE INTO modules (id, enabled) VALUES ('cloud_sync', 0)")
        conn.execute("INSERT OR REPLACE INTO modules (id, enabled) VALUES ('birdnet', 0)")
        conn.execute("INSERT OR REPLACE INTO modules (id, enabled) VALUES ('bats', 0)")

        batch: list[tuple[Any, ...]] = []
        journal_handles: dict[str, Any] = {}
        try:
            raw_dir_fd = os.open(raw_dir, os.O_RDONLY)
            proc_dir_fd = os.open(proc_dir, os.O_RDONLY) if dual_stream else -1
            try:
                for i in range(count):
                    started_at, stem = _segment_stem(i)
                    fname = f"{stem}.flac"
                    fd = os.open(
                        fname, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o644, dir_fd=raw_dir_fd
                    )
                    os.close(fd)
                    if dual_stream:
                        pfd = os.open(
                            fname, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o644, dir_fd=proc_dir_fd
                        )
                        os.close(pfd)

                    if write_journals:
                        day = started_at.strftime("%Y-%m-%d")
                        fh = journal_handles.get(day)
                        if fh is None:
                            fh = (jdir / f"segments-{day}.jsonl").open("w", encoding="utf-8")
                            journal_handles[day] = fh
                        fh.write(_journal_line(stem, started_at, i, dual_stream=dual_stream))

                    raw_rel = f"{BENCH_WORKSPACE}/data/raw/{fname}"
                    proc_rel = f"{BENCH_WORKSPACE}/data/processed/{fname}" if dual_stream else None
                    # Deterministic UUIDv7-shaped 32-char hex id ordered by index
                    rec_id = f"{i + 1:012x}70008000{i + 1:012x}"
                    batch.append(
                        (
                            rec_id,
                            to_epoch_us(started_at),
                            BENCH_MIC_ID.hex,
                            raw_rel,
                            proc_rel,
                            float(_SEGMENT_DURATION_S),
                            _RAW_RATE_HZ,
                            1,
                            16,
                            16 if dual_stream else 0,
                            1,
                            "synced",
                            _RUN_ID,
                            i,
                        )
                    )
                    if len(batch) >= 5000:
                        conn.executemany(
                            """
                            INSERT INTO recordings (
                                id, started_at, microphone_id, raw_path, processed_path,
                                duration_s, sample_rate_hz, channels, raw_size_bytes,
                                processed_size_bytes, clock_synced, time_quality, run_id, sequence
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            batch,
                        )
                        batch.clear()
                if batch:
                    conn.executemany(
                        """
                        INSERT INTO recordings (
                            id, started_at, microphone_id, raw_path, processed_path,
                            duration_s, sample_rate_hz, channels, raw_size_bytes,
                            processed_size_bytes, clock_synced, time_quality, run_id, sequence
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        batch,
                    )
                conn.commit()
            finally:
                os.close(raw_dir_fd)
                if proc_dir_fd >= 0:
                    os.close(proc_dir_fd)
        finally:
            for fh in journal_handles.values():
                fh.close()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()

    # Age stream directory mtimes past _RACY_MTIME_NS so idle cycles skip relisting
    old_ns = 1_700_000_000_000_000_000
    os.utime(raw_dir, ns=(old_ns, old_ns))
    if dual_stream:
        os.utime(proc_dir, ns=(old_ns, old_ns))

    return db_path, recordings_dir


def _add_new_segment(
    recordings_dir: Path,
    index: int,
    *,
    dual_stream: bool,
) -> str:
    ws_dir = recordings_dir / BENCH_WORKSPACE
    started_at, stem = _segment_stem(index)
    fname = f"{stem}.flac"
    (ws_dir / "data" / "raw" / fname).write_bytes(b"0123456789abcdef")
    if dual_stream:
        (ws_dir / "data" / "processed" / fname).write_bytes(b"0123456789abcdef")
    day = started_at.strftime("%Y-%m-%d")
    jpath = ws_dir / "journal" / f"segments-{day}.jsonl"
    jpath.parent.mkdir(parents=True, exist_ok=True)
    with jpath.open("a", encoding="utf-8") as fh:
        fh.write(_journal_line(stem, started_at, index, dual_stream=dual_stream))
    return fname


async def _measure_worker(
    mode: str,
    db_path: Path,
    recordings_dir: Path,
    count: int,
    dual_stream: bool,
) -> list[PhaseMemory]:
    engine = create_station_engine(db_path)
    factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )
    sampler = _AnonSampler()
    sampler.start()
    results: list[PhaseMemory] = []

    def _record(phase: str, t0: float, extra: dict[str, Any] | None = None) -> None:
        peak_kb = sampler.snapshot_peak()
        gc.collect()
        steady_kb = read_rss_anon_kb()
        results.append(
            PhaseMemory(
                phase=phase,
                steady_mib=round(steady_kb / 1024.0, 2),
                peak_mib=round(max(peak_kb, steady_kb) / 1024.0, 2),
                elapsed_s=round(time.monotonic() - t0, 3),
                extra=extra or {},
            )
        )

    try:
        gc.collect()
        sampler.reset_peak()
        _record("baseline", time.monotonic())

        if mode in ("reconciliation", "combined"):
            sampler.reset_peak()
            t0 = time.monotonic()
            async with factory() as session:
                reconciled = await reconciliation.run_audit(session, recordings_dir)
            _record("reconciliation", t0, {"reconciled": reconciled})

        if mode in ("indexer", "combined"):
            state = indexer.IndexerState()

            sampler.reset_peak()
            t0 = time.monotonic()
            async with factory() as session:
                r_cold = await indexer.index_recordings(session, recordings_dir, state=state)
            _record(
                "indexer_cold",
                t0,
                {"new": r_cold.new, "skipped": r_cold.skipped, "listings": state.listings},
            )

            sampler.reset_peak()
            t0 = time.monotonic()
            async with factory() as session:
                r_idle = await indexer.index_recordings(session, recordings_dir, state=state)
            _record(
                "indexer_idle",
                t0,
                {"new": r_idle.new, "skipped": r_idle.skipped, "listings": state.listings},
            )

            # Incremental cycle: 1 new segment arrives
            _add_new_segment(recordings_dir, count, dual_stream=dual_stream)
            sampler.reset_peak()
            t0 = time.monotonic()
            async with factory() as session:
                r_inc = await indexer.index_recordings(session, recordings_dir, state=state)
            _record(
                "indexer_incremental",
                t0,
                {
                    "new": r_inc.new,
                    "skipped": r_inc.skipped,
                    "waiting": r_inc.waiting,
                    "errors": r_inc.errors,
                    "error_details": r_inc.error_details,
                    "db_error": r_inc.database_error,
                    "listings": state.listings,
                },
            )

            # Age directory mtimes and run a steady idle cycle
            old_ns = 1_700_000_000_000_000_000
            raw_dir = recordings_dir / BENCH_WORKSPACE / "data" / "raw"
            proc_dir = recordings_dir / BENCH_WORKSPACE / "data" / "processed"
            os.utime(raw_dir, ns=(old_ns, old_ns))
            if dual_stream and proc_dir.exists():
                os.utime(proc_dir, ns=(old_ns, old_ns))
            # Force one cycle past racy mtime so is_current holds on the next idle cycle
            async with factory() as session:
                await indexer.index_recordings(session, recordings_dir, state=state)
            sampler.reset_peak()
            t0 = time.monotonic()
            async with factory() as session:
                r_idle2 = await indexer.index_recordings(session, recordings_dir, state=state)
            _record(
                "indexer_idle_after_inc",
                t0,
                {"new": r_idle2.new, "skipped": r_idle2.skipped, "listings": state.listings},
            )

        if mode in ("janitor", "combined"):
            settings = StorageSettings(cleanup_batch_files=10)
            prune_state = janitor.JournalPruneState()
            # Run Housekeeping cleanup (deletes 10 oldest rows/files) + closed journal prune
            sampler.reset_peak()
            t0 = time.monotonic()
            async with factory() as session:
                jr = await janitor.run_cleanup(
                    session,
                    recordings_dir,
                    settings,
                    mode=janitor.RetentionMode.HOUSEKEEPING,
                    disk_pct=75.0,
                )
                jp = await janitor.prune_closed_journals(
                    session,
                    recordings_dir,
                    now=_START_UTC + timedelta(days=40),
                    state=prune_state,
                )
            _record(
                "janitor_cycle",
                t0,
                {
                    "deleted": jr.recordings_deleted,
                    "pruned_journals": jp.pruned,
                    "kept_audio": jp.kept_audio_on_disk,
                },
            )

            # Second Janitor cycle (with warm JournalPruneState)
            sampler.reset_peak()
            t0 = time.monotonic()
            async with factory() as session:
                jr2 = await janitor.run_cleanup(
                    session,
                    recordings_dir,
                    settings,
                    mode=janitor.RetentionMode.HOUSEKEEPING,
                    disk_pct=75.0,
                )
                jp2 = await janitor.prune_closed_journals(
                    session,
                    recordings_dir,
                    now=_START_UTC + timedelta(days=40),
                    state=prune_state,
                )
            _record(
                "janitor_cycle_2",
                t0,
                {"deleted": jr2.recordings_deleted, "kept_audio": jp2.kept_audio_on_disk},
            )

    finally:
        sampler.stop()
        await engine.dispose()
    return results


def run_child_measurement(
    mode: str,
    db_path: Path,
    recordings_dir: Path,
    count: int,
    *,
    dual_stream: bool = True,
) -> list[PhaseMemory]:
    """Spawn a fresh Python child process and return its measured phases."""
    result_file = db_path.parent / f".bench_result_{mode}_{os.getpid()}.json"
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--worker",
        "--mode",
        mode,
        "--db-path",
        str(db_path),
        "--recordings-dir",
        str(recordings_dir),
        "--count",
        str(count),
        "--result-file",
        str(result_file),
    ]
    if not dual_stream:
        cmd.append("--raw-only")
    try:
        subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        payload = json.loads(result_file.read_text(encoding="utf-8"))
    finally:
        result_file.unlink(missing_ok=True)
    return [PhaseMemory(**item) for item in payload]


@dataclass(frozen=True, slots=True)
class IdleIoCounts:
    """I/O operations performed during a single idle Indexer cycle."""

    db_statements: int
    db_pages_read: int
    total_dir_entries: int
    stream_dir_entries: int
    listings_delta: int


def _read_rchar() -> tuple[int, int]:
    """Read process ``rchar`` (bytes read via read/pread syscalls) and the read size itself."""
    raw = Path("/proc/self/io").read_bytes()
    for line in raw.splitlines():
        if line.startswith(b"rchar:"):
            return int(line.split()[1]), len(raw)
    return 0, len(raw)


async def measure_idle_indexer_io(
    db_path: Path, recordings_dir: Path, *, run_probe_scan: bool = False
) -> IdleIoCounts:
    """Run one cold cycle followed by one idle cycle and count DB pages and dir entries.

    Measures:
    - ``db_statements``: SQL statements executed during the measured cycle.
    - ``db_pages_read``: actual SQLite pages fetched from disk/OS page cache,
      measured by flushing SQLite's in-process page cache (``PRAGMA shrink_memory``)
      before the cycle and summing ``/proc/self/io`` ``rchar`` bytes read inside
      ``before_cursor_execute``..``after_cursor_execute`` divided by ``PRAGMA page_size``.
    - ``total_dir_entries``: every directory entry yielded by ``os.scandir`` or
      returned by ``os.listdir`` during the cycle.
    - ``stream_dir_entries``: entries read specifically inside ``data/{raw,processed}``.
    """
    engine = create_station_engine(db_path)
    factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )
    state = indexer.IndexerState()
    try:
        async with factory() as session:
            await indexer.index_recordings(session, recordings_dir, state=state)
            page_size = int((await session.execute(text("PRAGMA page_size"))).scalar_one())
            await session.execute(text("PRAGMA shrink_memory"))
            await session.rollback()

        db_statements = 0
        db_bytes_read = 0
        rchar_start = 0
        total_dir_entries = 0
        stream_dir_entries = 0

        def _before_exec(*_args: Any) -> None:
            nonlocal db_statements, rchar_start
            db_statements += 1
            rchar_start, _ = _read_rchar()

        def _after_exec(*_args: Any) -> None:
            nonlocal db_bytes_read
            rchar_end, self_read = _read_rchar()
            delta = rchar_end - rchar_start - self_read
            if delta > 0:
                db_bytes_read += delta

        real_scandir = os.scandir
        real_listdir = os.listdir

        def _is_stream_dir(path: Any) -> bool:
            s = os.fspath(path)
            if isinstance(s, bytes):
                s = s.decode("utf-8", "surrogateescape")
            return s.endswith(("/data/raw", "/data/processed"))

        class _CountingScandir:
            def __init__(self, path: Any) -> None:
                self._stream = _is_stream_dir(path)
                self._ctx = real_scandir(path)

            def __enter__(self) -> _CountingScandir:
                self._ctx.__enter__()
                return self

            def __exit__(self, *exc: Any) -> None:
                self._ctx.__exit__(*exc)

            def __iter__(self) -> _CountingScandir:
                return self

            def __next__(self) -> os.DirEntry[Any]:
                nonlocal total_dir_entries, stream_dir_entries
                entry = next(self._ctx)
                total_dir_entries += 1
                if self._stream:
                    stream_dir_entries += 1
                return entry

            def close(self) -> None:
                self._ctx.close()

        def _counting_scandir(path: Any = ".") -> Any:
            return _CountingScandir(path)

        def _counting_listdir(path: Any = ".") -> list[Any]:
            nonlocal total_dir_entries, stream_dir_entries
            entries = real_listdir(path)
            total_dir_entries += len(entries)
            if _is_stream_dir(path):
                stream_dir_entries += len(entries)
            return entries

        listings_before = state.listings
        event.listen(engine.sync_engine, "before_cursor_execute", _before_exec)
        event.listen(engine.sync_engine, "after_cursor_execute", _after_exec)
        try:
            with (
                patch.object(indexer.os, "scandir", _counting_scandir),
                patch.object(indexer.os, "listdir", _counting_listdir),
            ):
                async with factory() as session:
                    if run_probe_scan:
                        await session.execute(text("SELECT sum(raw_size_bytes) FROM recordings"))
                    else:
                        await indexer.index_recordings(session, recordings_dir, state=state)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", _before_exec)
            event.remove(engine.sync_engine, "after_cursor_execute", _after_exec)

        db_pages_read = (db_bytes_read + page_size - 1) // page_size if db_bytes_read > 0 else 0
        return IdleIoCounts(
            db_statements=db_statements,
            db_pages_read=db_pages_read,
            total_dir_entries=total_dir_entries,
            stream_dir_entries=stream_dir_entries,
            listings_delta=state.listings - listings_before,
        )
    finally:
        await engine.dispose()


def _main() -> None:
    parser = argparse.ArgumentParser(description="Measure Processor anonymous memory")
    parser.add_argument("--worker", action="store_true")
    parser.add_argument(
        "--mode",
        choices=("reconciliation", "indexer", "janitor", "combined"),
        default="combined",
    )
    parser.add_argument("--db-path", type=Path)
    parser.add_argument("--recordings-dir", type=Path)
    parser.add_argument("--result-file", type=Path)
    parser.add_argument("--count", type=int, default=20_000)
    parser.add_argument("--base-dir", type=Path, default=Path(".tmp/bench"))
    parser.add_argument("--sizes", type=int, nargs="+", default=[20_000, 110_000, 250_000])
    parser.add_argument("--raw-only", action="store_true")
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--idle-io", action="store_true")
    args = parser.parse_args()

    dual_stream = not args.raw_only
    if args.worker:
        assert args.db_path is not None and args.recordings_dir is not None
        phases = asyncio.run(
            _measure_worker(args.mode, args.db_path, args.recordings_dir, args.count, dual_stream)
        )
        encoded = json.dumps([asdict(p) for p in phases])
        if args.result_file is not None:
            args.result_file.write_text(encoded, encoding="utf-8")
        else:
            print(encoded)
        return

    all_results: dict[int, dict[str, list[dict[str, Any]]]] = {}
    for size in args.sizes:
        ws_root = args.base_dir / f"n_{size}"
        print(f"Building workspace for N={size} (dual_stream={dual_stream})...", file=sys.stderr)
        t_build = time.monotonic()
        db_path, rec_dir = build_workspace(ws_root, size, dual_stream=dual_stream)
        print(f"  built in {time.monotonic() - t_build:.1f}s", file=sys.stderr)

        if args.idle_io:
            io_counts = asyncio.run(measure_idle_indexer_io(db_path, rec_dir))
            all_results[size] = {"idle_io": [asdict(io_counts)]}
            if not args.keep:
                shutil.rmtree(ws_root, ignore_errors=True)
            continue

        size_res: dict[str, list[dict[str, Any]]] = {}
        # Run isolated components first (reconciliation is read-only when all files exist)
        for mode in ("reconciliation", "indexer", "janitor"):
            # For indexer/janitor which mutate files/DB, rebuild or copy DB?
            # Reconciliation is read-only; indexer adds 1 file; janitor deletes 20 files.
            # Run reconciliation -> indexer -> janitor (each in its own child process).
            phases = run_child_measurement(mode, db_path, rec_dir, size, dual_stream=dual_stream)
            size_res[mode] = [asdict(p) for p in phases]

        # Rebuild cleanly for the combined Processor-like process run
        db_path, rec_dir = build_workspace(ws_root, size, dual_stream=dual_stream)
        phases = run_child_measurement("combined", db_path, rec_dir, size, dual_stream=dual_stream)
        size_res["combined"] = [asdict(p) for p in phases]

        all_results[size] = size_res
        if not args.keep:
            shutil.rmtree(ws_root, ignore_errors=True)

    print(json.dumps(all_results, indent=2))


if __name__ == "__main__":
    _main()
