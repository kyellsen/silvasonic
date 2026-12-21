"""Child-process anonymous memory bounds (R2) and idle-cycle I/O counts (R3).

Uses ``services/processor/tests/memory_benchmark.py`` to run Reconciliation,
Indexer, and Janitor cycles in isolated child processes and assert that
anonymous RSS (``RssAnon`` from ``/proc/self/status``) stays bounded as the
number of stored segments grows, and that an idle Indexer cycle reads zero
database pages and zero stream directory entries.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def _load_benchmark_module() -> Any:
    """Load the sibling ``memory_benchmark.py`` helper without modifying sys.path."""
    bench_path = Path(__file__).resolve().parents[1] / "memory_benchmark.py"
    name = "silvasonic_processor_memory_benchmark"
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, bench_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.timeout(90)
def test_processor_anonymous_memory_stays_bounded_with_segment_count(tmp_path: Path) -> None:
    """R2: Steady and peak anonymous RSS stay bounded from 10k to 40k dual-stream segments.

    R2 requires at most +15 MiB steady and +40 MiB peak across +230 000 files
    (20 000 -> 250 000). This test measures 10 000 -> 40 000 dual-stream segments
    (20 000 -> 80 000 files, +60 000 files; both sizes exceed SQLite's 2 MiB
    default page cache) in fresh child processes and asserts bounds computed
    directly from the brief's ratio (15 * 60/230 = 3.91 MiB steady,
    40 * 60/230 = 10.43 MiB peak) on both the combined Processor-like lifecycle
    and each individual component.
    """
    bench = _load_benchmark_module()
    n_lo = 10_000
    n_hi = 40_000

    db_lo, rec_lo = bench.build_workspace(tmp_path / "n_lo", n_lo, dual_stream=True)
    db_hi, rec_hi = bench.build_workspace(tmp_path / "n_hi", n_hi, dual_stream=True)

    combined_lo = bench.run_child_measurement("combined", db_lo, rec_lo, n_lo, dual_stream=True)
    combined_hi = bench.run_child_measurement("combined", db_hi, rec_hi, n_hi, dual_stream=True)

    by_phase_lo = {p.phase: p for p in combined_lo}
    by_phase_hi = {p.phase: p for p in combined_hi}

    # R2 exact proportional scaling: 15 MiB steady / 40 MiB peak over 230 000 files
    delta_files = (n_hi - n_lo) * 2
    steady_bound_mib = 15.0 * delta_files / (250_000 - 20_000)
    peak_bound_mib = 40.0 * delta_files / (250_000 - 20_000)

    # Final steady anonymous RSS after reconciliation, cold/idle/incremental Indexer, and Janitor
    steady_delta = (
        by_phase_hi["janitor_cycle_2"].steady_mib - by_phase_lo["janitor_cycle_2"].steady_mib
    )
    peak_lo = max(p.peak_mib for p in combined_lo)
    peak_hi = max(p.peak_mib for p in combined_hi)
    peak_delta = peak_hi - peak_lo

    assert steady_delta <= steady_bound_mib, (
        f"steady RssAnon grew by {steady_delta:.2f} MiB (bound {steady_bound_mib:.2f} MiB; "
        f"{by_phase_lo['janitor_cycle_2'].steady_mib:.2f} -> "
        f"{by_phase_hi['janitor_cycle_2'].steady_mib:.2f} MiB) from {n_lo} to {n_hi} segments"
    )
    assert peak_delta <= peak_bound_mib, (
        f"peak RssAnon grew by {peak_delta:.2f} MiB (bound {peak_bound_mib:.2f} MiB; "
        f"{peak_lo:.2f} -> {peak_hi:.2f} MiB) from {n_lo} to {n_hi} segments; "
        f"lo={[(p.phase, p.steady_mib, p.peak_mib) for p in combined_lo]}, "
        f"hi={[(p.phase, p.steady_mib, p.peak_mib) for p in combined_hi]}"
    )

    # Also guard each component phase individually so one component cannot hide under another's peak
    for phase in ("reconciliation", "indexer_cold", "indexer_incremental", "janitor_cycle"):
        p_delta = by_phase_hi[phase].peak_mib - by_phase_lo[phase].peak_mib
        assert p_delta <= peak_bound_mib, (
            f"phase {phase} peak RssAnon grew by {p_delta:.2f} MiB "
            f"(bound {peak_bound_mib:.2f} MiB; "
            f"{by_phase_lo[phase].peak_mib:.2f} -> {by_phase_hi[phase].peak_mib:.2f} MiB)"
        )


async def test_idle_indexer_cycle_reads_zero_db_pages_and_zero_stream_entries(
    tmp_path: Path,
) -> None:
    """R3: An idle Indexer cycle executes zero SQL statements and lists zero stream files."""
    bench = _load_benchmark_module()
    n_segments = 2_000
    db_path, rec_dir = bench.build_workspace(tmp_path / "idle_io", n_segments, dual_stream=True)

    counts = await bench.measure_idle_indexer_io(db_path, rec_dir)

    assert counts.db_statements == 0, (
        f"expected 0 DB statements on idle, got {counts.db_statements}"
    )
    assert counts.db_pages_read == 0, (
        f"expected 0 DB pages read on idle, got {counts.db_pages_read}"
    )
    assert counts.stream_dir_entries == 0, (
        f"expected 0 stream dir entries on idle, got {counts.stream_dir_entries}"
    )
    assert counts.listings_delta == 0, (
        f"expected 0 new listings on idle, got {counts.listings_delta}"
    )
    # 1 workspace entry + at most 2 scans of the 1 daily journal file
    assert counts.total_dir_entries <= 3, (
        f"expected <= 3 total dir entries on idle, got {counts.total_dir_entries}"
    )


async def test_db_page_counter_reads_actual_sqlite_pages_not_statement_count(
    tmp_path: Path,
) -> None:
    """L2: Page-read measurement reflects actual SQLite pages fetched, not statement count."""
    bench = _load_benchmark_module()
    db_path, rec_dir = bench.build_workspace(tmp_path / "page_count", 2_000, dual_stream=False)

    # A single cold SELECT across 2 000 rows executes <=2 statements (BEGIN + SELECT)
    # but reads dozens of 4 KiB SQLite pages.
    counts = await bench.measure_idle_indexer_io(db_path, rec_dir, run_probe_scan=True)
    assert counts.db_statements >= 1
    assert counts.db_pages_read > 10, (
        f"expected > 10 SQLite pages read for full table scan, got {counts.db_pages_read}"
    )
