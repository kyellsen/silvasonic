"""Integration tests: scripts/memory_cap.py against the real systemd user manager.

The cap is only worth something if systemd enforces it: a stage that grows
past MemoryMax ends, and nothing it started outlives the stage. Skipped on
CI, where the cap is off whatever the runner could do, and where
``systemd-run --user --scope`` does not work.

An ordinary run proves that the scope carries the cap: systemd wrote it into
the scope's cgroup, and the kernel enforces what stands there. The two tests
that grow a process until the kernel kills it run only when
``SILVASONIC_TEST_MEMORY_CAP_KILL=1`` is set: every OOM kill in a user scope
raises a desktop notification ("terminated by the Linux kernel because the
system is low on memory"), and every integration run of every session and
of the gate fired two. Run them by hand after a change to
scripts/memory_cap.py.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import uuid
from pathlib import Path
from types import ModuleType

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "memory_cap.py"

# Grows by 16 MiB at a time until something stops it.
_GROW = "chunks = []\nwhile True:\n    chunks.append(bytearray(16 * 1024 * 1024))\n"

#: Set to 1 to run the tests that have the kernel kill a scope on purpose.
KILL_VAR = "SILVASONIC_TEST_MEMORY_CAP_KILL"

_CAP = "64M"
_CAP_BYTES = 64 * 1024 * 1024

# Writes the cgroup it runs in and that cgroup's memory limits to limits.txt.
_READ_LIMITS = (
    "from pathlib import Path\n"
    "group = Path('/proc/self/cgroup').read_text().strip().split('::', 1)[1]\n"
    "base = Path('/sys/fs/cgroup' + group)\n"
    "limits = [(base / name).read_text().strip()"
    " for name in ('memory.max', 'memory.swap.max')]\n"
    "Path('limits.txt').write_text('\\n'.join([group, *limits]))\n"
)


def _unit_gone(unit: str) -> bool:
    """The scope is neither running nor kept as failed."""
    shown = subprocess.run(
        ["systemctl", "--user", "list-units", f"{unit}.scope", "--all", "--no-legend"],
        capture_output=True,
        text=True,
        check=False,
    )
    return shown.stdout.strip() == ""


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
        # Say which: on CI the cap is off before systemd-run is even tried
        if module._on_ci():
            pytest.skip("the memory cap is off on CI")
        pytest.skip("systemd-run --user --scope does not work here")
    return module


@pytest.fixture
def memory_cap_kill(memory_cap: ModuleType) -> ModuleType:
    """The module, for a test that has the kernel kill a scope: on request only."""
    if os.environ.get(KILL_VAR) != "1":
        pytest.skip(
            "kills a scope on purpose, which raises a desktop notification; "
            f"set {KILL_VAR}=1 to run it"
        )
    return memory_cap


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

    def test_the_scope_carries_the_memory_cap(
        self, memory_cap: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The stage runs in its own scope, whose cgroup holds the cap and no swap.

        What stands in memory.max is what the kernel enforces; that it does
        is the kernel's part, proved by the kill tests on request.
        """
        monkeypatch.setenv(memory_cap.MEMORY_MAX_VAR, _CAP)
        stage = f"cap read {uuid.uuid4().hex[:8]}"
        unit = memory_cap.unit_name(stage)

        result = memory_cap.run_capped(
            [sys.executable, "-c", _READ_LIMITS], stage=stage, cwd=tmp_path
        )

        assert result.returncode == 0
        group, memory_max, swap_max = (tmp_path / "limits.txt").read_text().splitlines()
        assert group.endswith(f"/{unit}.scope")
        assert memory_max == str(_CAP_BYTES)
        assert swap_max == "0"
        assert _unit_gone(unit)

    def test_a_child_past_the_memory_cap_names_the_memory_cap(
        self,
        memory_cap_kill: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The real form: pytest stays while one worker grows past the cap.

        The kernel kills the child, systemd stops the rest with SIGTERM, and
        the stage still names the memory cap. On request only (``KILL_VAR``).
        """
        memory_cap = memory_cap_kill
        monkeypatch.setenv(memory_cap.MEMORY_MAX_VAR, _CAP)
        parent = (
            "import subprocess, sys, time\n"
            f"subprocess.run([sys.executable, '-c', {_GROW!r}])\n"
            "time.sleep(60)\n"
        )
        stage = f"oom child {uuid.uuid4().hex[:8]}"

        result = memory_cap.run_capped([sys.executable, "-c", parent], stage=stage, cwd=tmp_path)

        assert result.returncode != 0
        assert "memory cap" in capsys.readouterr().out
        assert _unit_gone(memory_cap.unit_name(stage))

    def test_a_stage_past_the_runtime_cap_names_the_runtime_cap(
        self,
        memory_cap: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv(memory_cap.RUNTIME_MAX_VAR, "2")
        stage = f"runtime {uuid.uuid4().hex[:8]}"

        result = memory_cap.run_capped(["sleep", "60"], stage=stage, cwd=tmp_path)

        assert result.returncode != 0
        assert "runtime cap" in capsys.readouterr().out
        assert _unit_gone(memory_cap.unit_name(stage))

    def test_a_stage_past_the_memory_cap_is_killed(
        self,
        memory_cap_kill: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Growing past MemoryMax ends the stage instead of the user's session.

        On request only (``KILL_VAR``); run it after a change to
        scripts/memory_cap.py.
        """
        memory_cap = memory_cap_kill
        monkeypatch.setenv(memory_cap.MEMORY_MAX_VAR, _CAP)

        result = memory_cap.run_capped(
            [sys.executable, "-c", _GROW], stage="memory cap probe", cwd=tmp_path
        )

        assert result.returncode in {137, -9}
        assert "memory cap" in capsys.readouterr().out
