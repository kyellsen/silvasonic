"""Unit tests for silvasonic.core.worker_marker (ADR-0042 §2.5, Ruling E-1)."""

from __future__ import annotations

import asyncio
import builtins
import io
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest


@pytest.mark.unit
class TestMarkerPath:
    """Marker path resolution delegates to core.paths.worker_markers_dir()."""

    def test_resolves_under_data_root(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from silvasonic.core.worker_marker import marker_path

        monkeypatch.delenv("SILVASONIC_WORKER_MARKERS_DIR", raising=False)
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", "/var/lib/silvasonic")

        assert marker_path("birdnet") == Path("/var/lib/silvasonic/config/modules/birdnet.enabled")
        assert marker_path("bats") == Path("/var/lib/silvasonic/config/modules/bats.enabled")

    def test_explicit_markers_dir_overrides_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from silvasonic.core.worker_marker import marker_path

        monkeypatch.setenv("SILVASONIC_DATA_ROOT", "/var/lib/silvasonic")
        assert marker_path("bats", markers_dir=tmp_path) == tmp_path / "bats.enabled"

    @pytest.mark.parametrize("bad_name", ["", "..", "a/b", "bird net"])
    def test_invalid_analyzer_raises_value_error(self, bad_name: str) -> None:
        from silvasonic.core.worker_marker import marker_path

        with pytest.raises(ValueError, match="analyzer"):
            marker_path(bad_name)


@pytest.mark.unit
class TestPresenceOnlySemantics:
    """Presence is the ONLY signal; the file is never opened or parsed (Ruling E-1)."""

    def test_absent_file_is_not_present(self, tmp_path: Path) -> None:
        from silvasonic.core.worker_marker import is_marker_present

        assert is_marker_present(tmp_path / "bats.enabled") is False

    def test_directory_at_marker_path_is_not_present(self, tmp_path: Path) -> None:
        from silvasonic.core.worker_marker import is_marker_present

        folder = tmp_path / "bats.enabled"
        folder.mkdir()
        assert is_marker_present(folder) is False

    @pytest.mark.parametrize(
        "content",
        [
            b"",
            b'{"contract_version": 1, "updated_at": "2026-12-10T18:00:00Z"}\n',
            b'{"enabled": false}\n',
            b"\x80\xff\x00not-json-at-all",
        ],
        ids=["empty", "valid-json", "json-saying-false", "arbitrary-bytes"],
    )
    def test_any_existing_file_is_enabled_without_opening_or_parsing(
        self, tmp_path: Path, content: bytes
    ) -> None:
        from silvasonic.core.worker_marker import is_marker_present

        marker = tmp_path / "birdnet.enabled"
        marker.write_bytes(content)

        # Patch builtins.open, io.open, os.open, and Path.open so neither open()
        # nor Path.read_bytes()/read_text() can open the marker undetected (L2).
        fail = AssertionError("must never open marker")
        with (
            patch.object(builtins, "open", side_effect=fail),
            patch.object(io, "open", side_effect=fail),
            patch.object(os, "open", side_effect=fail),
            patch.object(Path, "open", side_effect=fail),
        ):
            assert is_marker_present(marker) is True

    @pytest.mark.skipif(os.geteuid() == 0, reason="root can open mode 0o000 files")
    def test_unreadable_existing_file_is_still_present(self, tmp_path: Path) -> None:
        from silvasonic.core.worker_marker import is_marker_present

        marker = tmp_path / "bats.enabled"
        marker.write_bytes(b"unreadable")
        marker.chmod(0o000)
        try:
            assert is_marker_present(marker) is True
        finally:
            marker.chmod(0o600)


@pytest.mark.unit
class TestWaitForMarker:
    """Async wait helper wakes promptly on marker creation or shutdown."""

    async def test_returns_true_immediately_when_marker_exists(self, tmp_path: Path) -> None:
        from silvasonic.core.worker_marker import wait_for_marker

        marker = tmp_path / "bats.enabled"
        marker.write_bytes(b"")
        shutdown = asyncio.Event()
        ticks: list[int] = []

        assert (
            await wait_for_marker(
                marker, shutdown, poll_interval_s=60.0, on_tick=lambda: ticks.append(1)
            )
            is True
        )
        assert len(ticks) == 1

    async def test_returns_false_immediately_when_shutdown_already_set(
        self, tmp_path: Path
    ) -> None:
        from silvasonic.core.worker_marker import wait_for_marker

        marker = tmp_path / "bats.enabled"
        shutdown = asyncio.Event()
        shutdown.set()

        started = time.monotonic()
        assert await wait_for_marker(marker, shutdown, poll_interval_s=60.0) is False
        assert time.monotonic() - started < 0.5

    async def test_wakes_promptly_on_marker_creation_and_invokes_on_tick(
        self, tmp_path: Path
    ) -> None:
        from silvasonic.core.worker_marker import wait_for_marker

        marker = tmp_path / "birdnet.enabled"
        shutdown = asyncio.Event()
        ticks: list[int] = []

        async def create_later() -> None:
            await asyncio.sleep(0.05)
            marker.write_bytes(b"")

        creator = asyncio.create_task(create_later())
        try:
            activated = await asyncio.wait_for(
                wait_for_marker(
                    marker, shutdown, poll_interval_s=0.01, on_tick=lambda: ticks.append(1)
                ),
                timeout=2.0,
            )
        finally:
            await creator

        assert activated is True
        assert len(ticks) >= 2

    async def test_wakes_immediately_on_shutdown_event(self, tmp_path: Path) -> None:
        from silvasonic.core.worker_marker import wait_for_marker

        marker = tmp_path / "birdnet.enabled"
        shutdown = asyncio.Event()

        asyncio.get_running_loop().call_later(0.03, shutdown.set)
        started = time.monotonic()
        activated = await asyncio.wait_for(
            wait_for_marker(marker, shutdown, poll_interval_s=60.0),
            timeout=2.0,
        )

        assert activated is False
        assert time.monotonic() - started < 0.5


@pytest.mark.unit
class TestWaitForMarkerRemoval:
    """Async wait helper wakes promptly on marker removal or shutdown."""

    async def test_returns_true_immediately_when_marker_already_absent(
        self, tmp_path: Path
    ) -> None:
        from silvasonic.core.worker_marker import wait_for_marker_removal

        marker = tmp_path / "bats.enabled"
        shutdown = asyncio.Event()
        ticks: list[int] = []

        assert (
            await wait_for_marker_removal(
                marker, shutdown, poll_interval_s=60.0, on_tick=lambda: ticks.append(1)
            )
            is True
        )
        assert len(ticks) == 1

    async def test_returns_false_immediately_when_shutdown_already_set(
        self, tmp_path: Path
    ) -> None:
        from silvasonic.core.worker_marker import wait_for_marker_removal

        marker = tmp_path / "bats.enabled"
        marker.write_bytes(b"")
        shutdown = asyncio.Event()
        shutdown.set()

        started = time.monotonic()
        assert await wait_for_marker_removal(marker, shutdown, poll_interval_s=60.0) is False
        assert time.monotonic() - started < 0.5

    async def test_wakes_promptly_on_marker_removal_and_invokes_on_tick(
        self, tmp_path: Path
    ) -> None:
        from silvasonic.core.worker_marker import wait_for_marker_removal

        marker = tmp_path / "bats.enabled"
        marker.write_bytes(b"")
        shutdown = asyncio.Event()
        ticks: list[int] = []

        async def remove_later() -> None:
            await asyncio.sleep(0.05)
            marker.unlink()

        remover = asyncio.create_task(remove_later())
        try:
            removed = await asyncio.wait_for(
                wait_for_marker_removal(
                    marker, shutdown, poll_interval_s=0.01, on_tick=lambda: ticks.append(1)
                ),
                timeout=2.0,
            )
        finally:
            await remover

        assert removed is True
        assert len(ticks) >= 2

    async def test_wakes_immediately_on_shutdown_while_marker_present(self, tmp_path: Path) -> None:
        from silvasonic.core.worker_marker import wait_for_marker_removal

        marker = tmp_path / "bats.enabled"
        marker.write_bytes(b"")
        shutdown = asyncio.Event()

        asyncio.get_running_loop().call_later(0.03, shutdown.set)
        started = time.monotonic()
        removed = await asyncio.wait_for(
            wait_for_marker_removal(marker, shutdown, poll_interval_s=60.0),
            timeout=2.0,
        )

        assert removed is False
        assert time.monotonic() - started < 0.5


@pytest.mark.unit
class TestWorkerMarkerZeroHeavyImports:
    """Idle workers importing core.worker_marker load zero ML or numeric libraries."""

    def test_import_loads_no_ml_numeric_or_analysis_libraries(self) -> None:
        code = (
            "import sys, silvasonic.core.worker_marker\n"
            "forbidden = (\n"
            "    'numpy', 'scipy', 'soundfile', 'soxr', 'onnxruntime',\n"
            "    'ai_edge_litert', 'torch', 'silvasonic.analysis',\n"
            "    'pydantic', 'sqlalchemy', 'structlog',\n"
            ")\n"
            "loaded = sorted(m for m in forbidden if m in sys.modules)\n"
            "print(loaded)\n"
        )
        env = {**os.environ, "PYTHONPATH": str(Path.cwd() / "packages/core/src")}
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )
        assert proc.stdout.strip() == "[]"
