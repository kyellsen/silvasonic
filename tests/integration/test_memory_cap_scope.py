"""Integration tests: scripts/memory_cap.py against the real systemd user manager.

The cap is only worth something if systemd enforces it: a stage that grows
past MemoryMax ends, and nothing it started outlives the stage. Skipped
where ``systemd-run --user --scope`` does not work, which includes CI.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import uuid
from pathlib import Path
from types import ModuleType

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "memory_cap.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("memory_cap_under_test", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def memory_cap() -> ModuleType:
    module = _load()
    if not module.cap_available():
        pytest.skip("systemd-run --user --scope does not work here")
    return module


@pytest.mark.integration
class TestRealScope:
    """systemd enforces what run_capped asks for."""

    def test_an_orphan_does_not_outlive_its_stage(
        self, memory_cap: ModuleType, tmp_path: Path
    ) -> None:
        """A child left behind keeps a scope alive; run_capped stops it."""
        marker = f"silvasonic-orphan-{uuid.uuid4().hex}"
        script = f"exec -a {marker} sleep 300"
        result = memory_cap.run_capped(
            ["bash", "-c", f"bash -c '{script}' & disown; exit 0"],
            stage=f"orphan {marker[-8:]}",
            cwd=tmp_path,
        )

        assert result.returncode == 0
        left = subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True)
        assert left.stdout == "", f"orphan still running: {left.stdout}"

    def test_a_stage_past_the_memory_cap_is_killed(
        self, memory_cap: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Growing past MemoryMax ends the stage instead of the user's session."""
        monkeypatch.setenv(memory_cap.MEMORY_MAX_VAR, "64M")
        grow = "chunks = []\nwhile True:\n    chunks.append(bytearray(16 * 1024 * 1024))\n"

        result = memory_cap.run_capped(
            [sys.executable, "-c", grow], stage="memory cap probe", cwd=tmp_path
        )

        assert result.returncode in {137, -9}
