"""Unit tests for ``scripts/workpack_gate.sh``.

Verifies:
- R1: Unit suite and recorded browser run invoke the environment's ``pytest``
  script (never ``python -m pytest``), keeping clone sources first on
  ``PYTHONPATH`` and pytest's ``--basetemp`` outside the clone.
- R2: Integration tier runs via ``scripts/test.py:cmd_integration`` through
  ``SILVASONIC_HEAVY`` with the Podman socket when Python under ``packages/`` or
  ``services/``, ``tests/integration/``, a migration, or ``fixtures/`` changed;
  skips cleanly without a socket; does not run on ``web/``, ``docs/``, or
  ``deploy/``-only changes; fails the gate and prints failing test lines when
  red; derives both unit and integration commands from ``scripts/test.py`` so
  they cannot drift.
- R3: Migration and database-fixture changes print a ``gate: not run here:``
  block (green or red) naming matching ``tests/system/`` and ``tests/smoke/``
  files found by search at gate time; other changes omit it.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import test as test_runner

_REPO_ROOT = Path(__file__).resolve().parents[2]
_GATE_SCRIPT = _REPO_ROOT / "scripts" / "workpack_gate.sh"
_SCRIPTS_TO_COPY = (
    "check.py",
    "common.py",
    "memory_cap.py",
    "pipeline.py",
    "rust_gate.py",
    "test.py",
)


def _clean_git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return an environment isolated from host Git config and inherited ``GIT_*`` vars."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    if extra:
        env.update(extra)
    return env


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=repo,
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        check=True,
    )


def _write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


@contextmanager
def _podman_socket_dir(tmp_path: Path, *, create: bool) -> Generator[Path]:
    """Provide an ``XDG_RUNTIME_DIR`` with or without a real Unix Podman socket."""
    if not create:
        runtime_dir = tmp_path / "no-socket-runtime"
        runtime_dir.mkdir(parents=True, exist_ok=True)
        yield runtime_dir
        return

    # AF_UNIX paths are capped at 108 bytes on Linux; use a short temp directory
    # when pytest's tmp_path would exceed that limit.
    candidate = tmp_path / "rt" / "podman" / "podman.sock"
    short_dir: tempfile.TemporaryDirectory[str] | None = None
    if len(str(candidate)) >= 95:
        short_dir = tempfile.TemporaryDirectory(prefix="ss-sock-")
        runtime_dir = Path(short_dir.name)
    else:
        runtime_dir = tmp_path / "rt"
    sock_path = runtime_dir / "podman" / "podman.sock"
    sock_path.parent.mkdir(parents=True, exist_ok=True)

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(str(sock_path))
        sock.listen(1)
        yield runtime_dir
    finally:
        sock.close()
        if sock_path.exists():
            sock_path.unlink()
        if short_dir is not None:
            short_dir.cleanup()


@dataclass(frozen=True)
class GateHarness:
    """Isolated origin repository, clone, fake venv tools, and call log."""

    origin: Path
    clone: Path
    stub_bin: Path
    heavy_bin: Path
    scratch_root: Path
    call_log: Path

    def commit(self, files: dict[str, str], message: str = "chore: test change") -> None:
        """Write *files* into the clone and commit them on the package branch."""
        for rel, content in files.items():
            target = self.clone / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        _git(self.clone, "add", "--", *files.keys())
        _git(self.clone, "commit", "-m", message)

    def read_calls(self) -> list[dict[str, Any]]:
        """Parse every JSONL call recorded by the fake tools."""
        if not self.call_log.exists():
            return []
        return [
            json.loads(line)
            for line in self.call_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def run_gate(
        self,
        *,
        with_socket: bool = False,
        extra_env: dict[str, str] | None = None,
        clear_worker_env: bool = False,
    ) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]], Path]:
        """Run ``scripts/workpack_gate.sh`` inside the clone and return result, calls, socket."""
        if self.call_log.exists():
            self.call_log.unlink()

        with _podman_socket_dir(self.scratch_root.parent, create=with_socket) as runtime_dir:
            socket_path = runtime_dir / "podman" / "podman.sock"
            env = _clean_git_env(
                {
                    "PATH": f"{self.stub_bin}:{os.environ.get('PATH', '')}",
                    "XDG_RUNTIME_DIR": str(runtime_dir),
                    "WORKPACK_GATE_TMP": str(self.scratch_root),
                    "SILVASONIC_HEAVY": str(self.heavy_bin),
                }
            )
            # Clear overrides that could leak from the outer shell into the gate.
            clear_vars = [
                "DOCKER_HOST",
                "TESTCONTAINERS_RYUK_DISABLED",
                "OPENBLAS_NUM_THREADS",
                "OMP_NUM_THREADS",
                "WORKPACK_GATE_BASE",
            ]
            if clear_worker_env:
                clear_vars.extend(["SILVASONIC_UNIT_WORKERS", "SILVASONIC_INTEGRATION_WORKERS"])
            for var in clear_vars:
                env.pop(var, None)
            if extra_env:
                env.update(extra_env)

            result = subprocess.run(
                ["bash", str(_GATE_SCRIPT)],
                cwd=self.clone,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            return result, self.read_calls(), socket_path


def _build_harness(tmp_path: Path) -> GateHarness:
    """Create a minimal parent checkout with fake venv tools and a package clone."""
    origin = tmp_path / "project"
    clone = tmp_path / "clone"
    stub_bin = tmp_path / "stub-bin"
    scratch_root = tmp_path / "gate-scratch"
    call_log = tmp_path / "calls.jsonl"
    origin.mkdir()
    stub_bin.mkdir()

    # Base git repository representing the parent checkout.
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "config", "user.email", "test@example.invalid")
    _git(origin, "config", "user.name", "Test")
    _git(origin, "config", "commit.gpgsign", "false")

    base_files: dict[str, str] = {
        "pyproject.toml": (
            '[tool.ty.src]\ninclude = ["packages", "services"]\n'
            '[tool.pytest.ini_options]\naddopts = "-v --durations=10 --import-mode=importlib"\n'
        ),
        "packages/core/src/silvasonic/core/__init__.py": '"""Core."""\n',
        "services/api/src/silvasonic/api/__init__.py": '"""API."""\n',
        "tests/unit/test_placeholder.py": (
            "import pytest\n\n@pytest.mark.unit\ndef test_ok() -> None:\n    pass\n"
        ),
        "tests/integration/test_placeholder.py": (
            "import pytest\n\n@pytest.mark.integration\ndef test_ok() -> None:\n    pass\n"
        ),
        "packages/core/tests/integration/test_core_int.py": (
            "import pytest\n\n@pytest.mark.integration\ndef test_ok() -> None:\n    pass\n"
        ),
        "services/api/tests/integration/test_api_int.py": (
            "import pytest\n\n@pytest.mark.integration\ndef test_ok() -> None:\n    pass\n"
        ),
        "packages/core/src/silvasonic/core/database/migrations/0001_baseline.sql": (
            "CREATE TABLE t (id INTEGER PRIMARY KEY) STRICT;\n"
        ),
        "packages/core/tests/fixtures/database/v0001.sql": "INSERT INTO t VALUES (1);\n",
        "tests/system/test_database_migration_image.py": (
            'FIXTURES = Path("packages/core/tests/fixtures/database")\n'
            'CMD = ("-m", "silvasonic.core.database.migrate")\n'
        ),
        "tests/system/test_unrelated_system.py": ('AUDIO = Path("tests/fixtures/audio")\n'),
        "tests/smoke/test_native_api.py": (
            "def test_boot(harness):\n    harness.migrate_database()\n"
        ),
        "tests/smoke/test_unrelated_smoke.py": "def test_health():\n    pass\n",
        "web/package.json": '{"name": "web"}\n',
        "docs/index.md": "# Docs\n",
        "deploy/prototype/station.yml": "---\n",
    }
    for rel, content in base_files.items():
        path = origin / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    # Copy the real scripts so the clone runs the real scripts/test.py and scripts/check.py.
    scripts_dir = origin / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    for name in _SCRIPTS_TO_COPY:
        shutil.copy2(_REPO_ROOT / "scripts" / name, scripts_dir / name)

    _git(origin, "add", "-A")
    _git(origin, "commit", "-m", "chore: base")

    # Fake virtualenv in the parent checkout (git-untracked, like a real .venv).
    venv_bin = origin / ".venv" / "bin"
    venv_bin.mkdir(parents=True)

    logger_helper = (
        f"import json, os, sys\n"
        f"entry = {{\n"
        f'    "tool": TOOL,\n'
        f'    "argv": sys.argv[1:],\n'
        f'    "cwd": os.getcwd(),\n'
        f'    "env": {{\n'
        f"        k: os.environ.get(k)\n"
        f"        for k in (\n"
        f'            "PYTHONPATH",\n'
        f'            "PYTHONDONTWRITEBYTECODE",\n'
        f'            "DOCKER_HOST",\n'
        f'            "TESTCONTAINERS_RYUK_DISABLED",\n'
        f'            "OPENBLAS_NUM_THREADS",\n'
        f'            "OMP_NUM_THREADS",\n'
        f"        )\n"
        f"    }},\n"
        f"}}\n"
        f'with open({str(call_log)!r}, "a", encoding="utf-8") as handle:\n'
        f'    handle.write(json.dumps(entry) + "\\n")\n'
    )

    # Fake python: logs its args and delegates to the real Python interpreter so
    # scripts/check.py and scripts/test.py execute genuinely; short-circuits any
    # accidental `-m pytest` call after logging so red-first tests stay instant.
    _write_executable(
        venv_bin / "python",
        f"#!{sys.executable}\n"
        'TOOL = "python"\n' + logger_helper + 'is_m_pytest = sys.argv[1:3] == ["-m", "pytest"]\n'
        'is_short_m_pytest = len(sys.argv) > 1 and sys.argv[1] == "-mpytest"\n'
        "if is_m_pytest or is_short_m_pytest:\n"
        '    print("fake python -m pytest")\n'
        "    raise SystemExit(0)\n"
        + f"os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])\n",
    )

    # Fake pytest script: logs its args/env and simulates pass or failure by marker.
    _write_executable(
        venv_bin / "pytest",
        f"#!{sys.executable}\n"
        'TOOL = "pytest"\n'
        + logger_helper
        + 'fail_marker = os.environ.get("FAKE_PYTEST_FAIL_MARKER", "")\n'
        'marker = ""\n'
        'if "-m" in sys.argv:\n'
        '    idx = sys.argv.index("-m")\n'
        "    if idx + 1 < len(sys.argv):\n"
        "        marker = sys.argv[idx + 1]\n"
        "if fail_marker and marker == fail_marker:\n"
        '    print("=== short test summary info ===")\n'
        '    print(f"FAILED services/api/tests/{marker}/test_x.py::test_boom - AssertionError")\n'
        '    print(f"ERROR packages/core/tests/{marker}/test_y.py::test_err - RuntimeError")\n'
        "    for i in range(45):\n"
        '        print(f"trailing noise line {i}")\n'
        '    print("1 failed, 1 error in 0.12s")\n'
        "    raise SystemExit(1)\n"
        'print(f"2 passed in 0.05s ({marker})")\n',
    )

    for tool in ("ruff", "ty"):
        _write_executable(
            venv_bin / tool,
            f"#!{sys.executable}\nTOOL = {tool!r}\n" + logger_helper + f'print("{tool} ok")\n',
        )

    for tool in ("pnpm", "cargo"):
        _write_executable(
            stub_bin / tool,
            f"#!{sys.executable}\nTOOL = {tool!r}\n" + logger_helper + f'print("{tool} ok")\n',
        )

    _write_executable(
        stub_bin / "uv",
        f"#!{sys.executable}\n"
        'TOOL = "uv"\n' + logger_helper + 'if os.environ.get("FAKE_UV_ERROR"):\n'
        '    sys.stderr.write("context line before error\\n")\n'
        '    sys.stderr.write(os.environ["FAKE_UV_ERROR"] + "\\n")\n'
        '    raise SystemExit(int(os.environ.get("FAKE_UV_EXIT", "2")))\n'
        'if os.environ.get("FAKE_UV_FAIL") == "1":\n'
        '    sys.stderr.write("error: The virtual environment is out of sync with uv.lock\\n")\n'
        "    raise SystemExit(1)\n"
        'print("uv ok")\n',
    )

    heavy_bin = stub_bin / "fake-heavy"
    _write_executable(
        heavy_bin,
        f"#!{sys.executable}\n"
        'TOOL = "heavy"\n' + logger_helper + "os.execvp(sys.argv[1], sys.argv[1:])\n",
    )

    # Clone the parent checkout and switch to a package branch.
    subprocess.run(
        ["git", "clone", "-q", str(origin), str(clone)],
        env=_clean_git_env(),
        check=True,
    )
    _git(clone, "config", "user.email", "test@example.invalid")
    _git(clone, "config", "user.name", "Test")
    _git(clone, "config", "commit.gpgsign", "false")
    _git(clone, "checkout", "-q", "-b", "wp/test")

    return GateHarness(
        origin=origin,
        clone=clone,
        stub_bin=stub_bin,
        heavy_bin=heavy_bin,
        scratch_root=scratch_root,
        call_log=call_log,
    )


def _pytest_calls(calls: list[dict[str, Any]], marker: str) -> list[dict[str, Any]]:
    """Return fake ``pytest`` calls whose ``-m`` argument equals *marker*."""
    matched: list[dict[str, Any]] = []
    for call in calls:
        if call["tool"] != "pytest":
            continue
        argv = call["argv"]
        if "-m" in argv:
            idx = argv.index("-m")
            if idx + 1 < len(argv) and argv[idx + 1] == marker:
                matched.append(call)
    return matched


def _assert_no_python_m_pytest(calls: list[dict[str, Any]]) -> None:
    """Assert no Python interpreter call ran ``-m pytest``."""
    for call in calls:
        if call["tool"] != "python":
            continue
        argv = call["argv"]
        for i, arg in enumerate(argv):
            if arg == "-m" and i + 1 < len(argv) and argv[i + 1] == "pytest":
                pytest.fail(f"gate invoked python -m pytest: {argv!r}")
            if arg == "-mpytest":
                pytest.fail(f"gate invoked python -mpytest: {argv!r}")


def _basetemp_of(argv: list[str]) -> Path:
    for arg in argv:
        if arg.startswith("--basetemp="):
            return Path(arg.split("=", 1)[1])
    pytest.fail(f"missing --basetemp in pytest argv: {argv!r}")


@pytest.mark.unit
class TestR1PipelineInvocation:
    """R1: gate runs pytest via the environment's script, never ``python -m pytest``."""

    def test_unit_suite_uses_venv_pytest_script_with_clone_pythonpath_and_external_basetemp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _build_harness(tmp_path)
        harness.commit({"docs/index.md": "# Docs updated\n"})

        result, calls, _socket = harness.run_gate(with_socket=False)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "gate: green" in result.stdout
        _assert_no_python_m_pytest(calls)

        unit_calls = _pytest_calls(calls, "unit")
        assert len(unit_calls) == 1, calls
        call = unit_calls[0]

        monkeypatch.setattr(test_runner, "PROJECT_ROOT", harness.clone)
        expected_prefix = test_runner.cmd_unit()[3:]
        assert call["argv"][: len(expected_prefix)] == expected_prefix
        # scripts/test.py passes -rs, which drops fE from pytest's short test summary;
        # the gate must pass -rfEs afterwards so grep ^(FAILED|ERROR) sees failing lines.
        assert "-rfEs" in call["argv"][len(expected_prefix) :]
        assert "-p" in call["argv"]
        assert "no:cacheprovider" in call["argv"]

        basetemp = _basetemp_of(call["argv"])
        assert not basetemp.is_relative_to(harness.clone)
        assert basetemp.is_relative_to(harness.scratch_root)

        pythonpath = call["env"]["PYTHONPATH"].split(":")
        expected_sources = [
            str(harness.clone / "packages" / "core" / "src"),
            str(harness.clone / "services" / "api" / "src"),
        ]
        assert pythonpath[: len(expected_sources)] == expected_sources
        assert str(harness.clone) not in pythonpath
        assert call["env"]["PYTHONDONTWRITEBYTECODE"] == "1"
        assert call["env"]["OPENBLAS_NUM_THREADS"] == "1"
        assert call["env"]["OMP_NUM_THREADS"] == "1"

        heavy_calls = [c for c in calls if c["tool"] == "heavy"]
        assert any(
            str(harness.origin / ".venv" / "bin" / "pytest") in c["argv"] for c in heavy_calls
        )

    def test_recorded_browser_run_uses_venv_pytest_script(self, tmp_path: Path) -> None:
        harness = _build_harness(tmp_path)
        harness.commit({"web/src/app.ts": "export const x = 1;\n"})

        result, calls, socket_path = harness.run_gate(with_socket=True)

        assert result.returncode == 0, result.stdout + result.stderr
        _assert_no_python_m_pytest(calls)

        e2e_calls = _pytest_calls(calls, "e2e")
        assert len(e2e_calls) == 1, calls
        call = e2e_calls[0]
        assert "tests/e2e/test_app_recorded.py" in call["argv"]
        assert "no:cov" in call["argv"]
        assert "--override-ini" in call["argv"]
        assert 'addopts="--import-mode=importlib"' in call["argv"]
        assert "no:cacheprovider" in call["argv"]
        assert not _basetemp_of(call["argv"]).is_relative_to(harness.clone)
        assert call["env"]["DOCKER_HOST"] == f"unix://{socket_path}"
        assert call["env"]["TESTCONTAINERS_RYUK_DISABLED"] == "true"

        pythonpath = call["env"]["PYTHONPATH"].split(":")
        assert pythonpath[0] == str(harness.clone / "packages" / "core" / "src")

    def test_gate_script_contains_no_python_m_pytest(self) -> None:
        active_lines = [
            line
            for line in _GATE_SCRIPT.read_text(encoding="utf-8").splitlines()
            if not line.lstrip().startswith("#")
        ]
        body = "\n".join(active_lines)
        assert "-m pytest" not in body
        assert "-mpytest" not in body


@pytest.mark.unit
class TestR2IntegrationTier:
    """R2: integration tier triggers, Podman socket gating, failure reporting, anti-drift."""

    @pytest.mark.parametrize(
        "changed_path",
        [
            "packages/core/src/silvasonic/core/sample.py",
            "services/api/src/silvasonic/api/sample.py",
            "tests/integration/test_added.py",
            "packages/core/tests/integration/helper.sql",
            "services/api/tests/integration/test_added.py",
            "packages/core/src/silvasonic/core/database/migrations/0007_sample.sql",
            "central/fleet/src/silvasonic/fleet/migrations/0004_sample.sql",
            "packages/core/tests/fixtures/database/v0007.sql",
            "tests/fixtures/audio/sample.wav",
            "services/bats/tests/fixtures/sample.flac",
        ],
    )
    def test_each_trigger_alone_runs_integration_tier(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed_path: str
    ) -> None:
        harness = _build_harness(tmp_path)
        harness.commit({changed_path: "# changed\n"})

        result, calls, socket_path = harness.run_gate(with_socket=True)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "gate: integration suite: ok" in result.stdout
        _assert_no_python_m_pytest(calls)

        int_calls = _pytest_calls(calls, "integration")
        assert len(int_calls) == 1, calls
        call = int_calls[0]

        monkeypatch.setattr(test_runner, "PROJECT_ROOT", harness.clone)
        expected_prefix = test_runner.cmd_integration()[3:]
        assert call["argv"][: len(expected_prefix)] == expected_prefix
        assert "-rfEs" in call["argv"][len(expected_prefix) :]
        assert "no:cacheprovider" in call["argv"]
        assert not _basetemp_of(call["argv"]).is_relative_to(harness.clone)
        assert call["env"]["DOCKER_HOST"] == f"unix://{socket_path}"
        assert call["env"]["TESTCONTAINERS_RYUK_DISABLED"] == "true"
        assert call["env"]["PYTHONDONTWRITEBYTECODE"] == "1"
        assert call["env"]["OPENBLAS_NUM_THREADS"] == "1"
        assert call["env"]["OMP_NUM_THREADS"] == "1"
        assert call["env"]["PYTHONPATH"].split(":")[0] == str(
            harness.clone / "packages" / "core" / "src"
        )

        heavy_int = [
            c
            for c in calls
            if c["tool"] == "heavy" and "-m" in c["argv"] and "integration" in c["argv"]
        ]
        assert len(heavy_int) == 1

    @pytest.mark.parametrize(
        "changed_path",
        [
            "web/src/routes/+page.svelte",
            "docs/development/testing.md",
            "deploy/prototype/station.yml",
            "deploy/native/stage2/systemd/silvasonic-database-migrate.service",
            "packages/core/README.md",
        ],
    )
    def test_non_reaching_changes_do_not_run_integration_tier(
        self, tmp_path: Path, changed_path: str
    ) -> None:
        harness = _build_harness(tmp_path)
        harness.commit({changed_path: "updated\n"})

        result, calls, _socket = harness.run_gate(with_socket=True)

        assert result.returncode == 0, result.stdout + result.stderr
        assert _pytest_calls(calls, "integration") == []
        assert "integration suite" not in result.stdout

    def test_no_socket_skips_integration_tier_and_keeps_exit_code_zero(
        self, tmp_path: Path
    ) -> None:
        harness = _build_harness(tmp_path)
        harness.commit({"packages/core/src/silvasonic/core/sample.py": "VALUE = 1\n"})

        result, calls, socket_path = harness.run_gate(with_socket=False)

        assert result.returncode == 0, result.stdout + result.stderr
        assert (
            f"gate: integration suite: skipped, no Podman socket at {socket_path}" in result.stdout
        )
        assert "gate: green" in result.stdout
        assert _pytest_calls(calls, "integration") == []

    def test_no_socket_skips_integration_tier_and_keeps_red_exit_code(self, tmp_path: Path) -> None:
        harness = _build_harness(tmp_path)
        harness.commit({"packages/core/src/silvasonic/core/sample.py": "VALUE = 1\n"})

        result, calls, socket_path = harness.run_gate(
            with_socket=False,
            extra_env={"FAKE_PYTEST_FAIL_MARKER": "unit"},
        )

        assert result.returncode == 1
        assert (
            f"gate: integration suite: skipped, no Podman socket at {socket_path}" in result.stdout
        )
        assert "gate: red: unit suite" in result.stdout
        assert _pytest_calls(calls, "integration") == []

    def test_red_integration_tier_makes_gate_red_and_prints_failing_test_lines(
        self, tmp_path: Path
    ) -> None:
        harness = _build_harness(tmp_path)
        harness.commit({"services/api/src/silvasonic/api/sample.py": "VALUE = 1\n"})

        result, _calls, _socket = harness.run_gate(
            with_socket=True,
            extra_env={"FAKE_PYTEST_FAIL_MARKER": "integration"},
        )

        assert result.returncode == 1
        assert "gate: integration suite: FAILED" in result.stdout
        assert "gate: red: integration suite" in result.stdout
        assert "FAILED services/api/tests/integration/test_x.py::test_boom - AssertionError" in (
            result.stdout
        )
        assert "ERROR packages/core/tests/integration/test_y.py::test_err - RuntimeError" in (
            result.stdout
        )

    def test_gate_derives_unit_and_integration_commands_from_scripts_test_py(
        self, tmp_path: Path
    ) -> None:
        """Changing ``scripts/test.py`` changes the gate's pytest arguments automatically."""
        harness = _build_harness(tmp_path)
        extra_int_dir = harness.clone / "services" / "extra" / "tests" / "integration"
        extra_int_dir.mkdir(parents=True)
        (extra_int_dir / "test_extra.py").write_text("", encoding="utf-8")

        test_py = harness.clone / "scripts" / "test.py"
        original = test_py.read_text(encoding="utf-8")
        mutated = (
            original.replace(
                'UNIT_WORKERS = int(os.environ.get("SILVASONIC_UNIT_WORKERS", "10"))',
                'UNIT_WORKERS = int(os.environ.get("SILVASONIC_UNIT_WORKERS", "5"))',
            )
            .replace(
                'INTEGRATION_WORKERS = int(os.environ.get("SILVASONIC_INTEGRATION_WORKERS", "6"))',
                'INTEGRATION_WORKERS = int(os.environ.get("SILVASONIC_INTEGRATION_WORKERS", "3"))',
            )
            .replace(
                '        str(INTEGRATION_WORKERS),\n        "--tb=short",',
                '        str(INTEGRATION_WORKERS),\n        "--maxfail=7",\n        "--tb=short",',
            )
        )
        assert mutated != original
        harness.commit(
            {
                "scripts/test.py": mutated,
                "services/extra/tests/integration/test_extra.py": "# added\n",
            }
        )

        result, calls, _socket = harness.run_gate(with_socket=True, clear_worker_env=True)

        assert result.returncode == 0, result.stdout + result.stderr

        unit_argv = _pytest_calls(calls, "unit")[0]["argv"]
        assert unit_argv[unit_argv.index("-n") + 1] == "5"

        int_argv = _pytest_calls(calls, "integration")[0]["argv"]
        assert "services/extra/tests/integration" in int_argv
        assert int_argv[int_argv.index("-n") + 1] == "3"
        assert "--maxfail=7" in int_argv


@pytest.mark.unit
class TestR3NotRunHereNotice:
    """R3: migration or database-fixture changes name unrun system/smoke tests."""

    def test_migration_change_prints_not_run_here_block_found_at_gate_time(
        self, tmp_path: Path
    ) -> None:
        harness = _build_harness(tmp_path)
        harness.commit(
            {
                "packages/core/src/silvasonic/core/database/migrations/0007_new.sql": (
                    "CREATE TABLE extra (id INTEGER PRIMARY KEY) STRICT;\n"
                ),
                "tests/system/test_dynamic_fixture_check.py": (
                    'PATH = "packages/core/tests/fixtures/database"\n'
                ),
                "tests/smoke/test_dynamic_migrate_smoke.py": (
                    "def test_step(s):\n    s.migrate_database()\n"
                ),
            }
        )

        result, _calls, _socket = harness.run_gate(with_socket=False)

        assert result.returncode == 0, result.stdout + result.stderr
        notice_lines = [
            line for line in result.stdout.splitlines() if line.startswith("gate: not run here:")
        ]
        assert notice_lines, result.stdout
        block = "\n".join(notice_lines)
        assert "images" in block
        assert "tests/system/test_database_migration_image.py" in block
        assert "tests/system/test_dynamic_fixture_check.py" in block
        assert "tests/smoke/test_native_api.py" in block
        assert "tests/smoke/test_dynamic_migrate_smoke.py" in block
        assert "tests/system/test_unrelated_system.py" not in block
        assert "tests/smoke/test_unrelated_smoke.py" not in block

    def test_database_fixture_change_prints_not_run_here_block(self, tmp_path: Path) -> None:
        harness = _build_harness(tmp_path)
        harness.commit(
            {"packages/core/tests/fixtures/database/v0006.sql": "INSERT INTO t VALUES (2);\n"}
        )

        result, _calls, _socket = harness.run_gate(with_socket=False)

        assert result.returncode == 0, result.stdout + result.stderr
        notice_lines = [
            line for line in result.stdout.splitlines() if line.startswith("gate: not run here:")
        ]
        assert notice_lines, result.stdout
        block = "\n".join(notice_lines)
        assert "tests/system/test_database_migration_image.py" in block
        assert "tests/smoke/test_native_api.py" in block

    def test_not_run_here_block_still_prints_when_gate_is_red(self, tmp_path: Path) -> None:
        harness = _build_harness(tmp_path)
        harness.commit(
            {
                "packages/core/src/silvasonic/core/database/migrations/0007_new.sql": (
                    "CREATE TABLE extra (id INTEGER PRIMARY KEY) STRICT;\n"
                )
            }
        )

        result, _calls, _socket = harness.run_gate(
            with_socket=False,
            extra_env={"FAKE_PYTEST_FAIL_MARKER": "unit"},
        )

        assert result.returncode == 1
        assert "gate: red: unit suite" in result.stdout
        notice_lines = [
            line for line in result.stdout.splitlines() if line.startswith("gate: not run here:")
        ]
        assert notice_lines, result.stdout
        assert any("tests/system/test_database_migration_image.py" in line for line in notice_lines)

    @pytest.mark.parametrize(
        "changed_path",
        [
            "packages/core/src/silvasonic/core/sample.py",
            "tests/fixtures/audio/sample.wav",
            "services/bats/tests/fixtures/sample.flac",
            "web/src/app.ts",
            "docs/development/testing.md",
        ],
    )
    def test_other_changes_omit_not_run_here_block(self, tmp_path: Path, changed_path: str) -> None:
        harness = _build_harness(tmp_path)
        harness.commit({changed_path: "updated\n"})

        result, _calls, _socket = harness.run_gate(with_socket=False)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "gate: not run here:" not in result.stdout

    def test_not_run_here_search_matches_real_system_and_smoke_trees(self, tmp_path: Path) -> None:
        """Against the repository's real system/smoke trees, only migration/fixture tests match."""
        harness = _build_harness(tmp_path)
        for tier in ("system", "smoke"):
            dest = harness.clone / "tests" / tier
            shutil.rmtree(dest)
            shutil.copytree(_REPO_ROOT / "tests" / tier, dest)
        harness.commit(
            {
                "packages/core/src/silvasonic/core/database/migrations/0007_new.sql": (
                    "CREATE TABLE extra (id INTEGER PRIMARY KEY) STRICT;\n"
                )
            }
        )

        result, _calls, _socket = harness.run_gate(with_socket=False)

        assert result.returncode == 0, result.stdout + result.stderr
        notice_lines = [
            line for line in result.stdout.splitlines() if line.startswith("gate: not run here:")
        ]
        block = "\n".join(notice_lines)
        assert "tests/system/test_database_migration_image.py" in block
        assert "tests/smoke/test_native_api.py" in block
        assert "tests/smoke/test_native_bats.py" in block
        assert "tests/smoke/test_native_station_etag.py" in block
        assert "tests/system/test_bats_real_inference.py" not in block
        assert "tests/system/test_fleet_two_stations.py" not in block
        assert "tests/smoke/conftest.py" not in block

    def test_native_unit_change_runs_the_rust_tests_that_read_the_units(
        self, tmp_path: Path
    ) -> None:
        """``crates/silvasonic-recorder/tests/native_units.rs`` pins files of ``deploy/native``."""
        harness = _build_harness(tmp_path)
        harness.commit({"Cargo.toml": "[workspace]\n"})
        base = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=harness.clone,
            env=_clean_git_env(),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        harness.commit({"deploy/native/systemd/silvasonic.slice": "[Slice]\n"})

        result, calls, _socket = harness.run_gate(
            with_socket=False, extra_env={"WORKPACK_GATE_BASE": base}
        )

        assert result.returncode == 0, result.stdout + result.stderr
        cargo = [call["argv"] for call in calls if call["tool"] == "cargo"]
        assert len(cargo) == 1
        assert cargo[0][0] == "test"
        assert cargo[0][-4:] == ["-p", "silvasonic-recorder", "--test", "native_units"]

    def test_network_helper_crate_change_builds_binary_before_integration_suite(
        self, tmp_path: Path
    ) -> None:
        """Changing ``crates/silvasonic-network-helper/`` builds the binary before integration."""
        harness = _build_harness(tmp_path)
        harness.commit({"Cargo.toml": "[workspace]\n"})
        base = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=harness.clone,
            env=_clean_git_env(),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        harness.commit({"crates/silvasonic-network-helper/src/lib.rs": "// edited\n"})

        result, calls, _socket = harness.run_gate(
            with_socket=True, extra_env={"WORKPACK_GATE_BASE": base}
        )

        assert result.returncode == 0, result.stdout + result.stderr
        build_idx = next(
            idx
            for idx, call in enumerate(calls)
            if call["tool"] == "cargo"
            and call["argv"]
            == ["build", "--bin", "silvasonic-network-helper", "--offline", "--locked"]
        )
        int_idx = next(
            idx
            for idx, call in enumerate(calls)
            if call["tool"] == "pytest"
            and "-m" in call["argv"]
            and call["argv"][call["argv"].index("-m") + 1] == "integration"
        )
        assert build_idx < int_idx, calls


@pytest.mark.unit
class TestR9VenvSyncCheck:
    """R9: gate checks project .venv against uv.lock at start, stops with exit 2 if out of step."""

    _EXPECTED_UV_ARGV: tuple[str, ...] = (
        "sync",
        "--check",
        "--offline",
        "--frozen",
        "--all-packages",
        "--all-extras",
    )

    def test_out_of_step_venv_stops_at_start_with_exit_2_one_line_and_touches_nothing(
        self, tmp_path: Path
    ) -> None:
        harness = _build_harness(tmp_path)
        harness.commit({"docs/index.md": "# Docs updated\n"})
        origin_before = sorted(p.relative_to(harness.origin) for p in harness.origin.rglob("*"))
        git_status_before = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=harness.origin,
            env=_clean_git_env(),
            capture_output=True,
            text=True,
            check=True,
        ).stdout

        result, calls, _socket = harness.run_gate(
            with_socket=False,
            extra_env={"FAKE_UV_FAIL": "1"},
        )

        assert result.returncode == 2, result.stdout + result.stderr
        output_lines = [
            line for line in (result.stdout + result.stderr).splitlines() if line.strip()
        ]
        assert len(output_lines) == 1, output_lines
        line = output_lines[0]
        assert "uv.lock" in line and ".venv" in line, line
        assert "uv sync --frozen --all-packages --all-extras" in line, line

        assert len(calls) == 1, calls
        uv_call = calls[0]
        assert uv_call["tool"] == "uv"
        assert tuple(uv_call["argv"]) == self._EXPECTED_UV_ARGV
        assert uv_call["cwd"] == str(harness.origin)

        # Nothing in the project checkout was modified.
        origin_after = sorted(p.relative_to(harness.origin) for p in harness.origin.rglob("*"))
        assert origin_after == origin_before
        git_status_after = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=harness.origin,
            env=_clean_git_env(),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert git_status_after == git_status_before, git_status_after

    def test_in_step_venv_checks_project_checkout_first_and_proceeds_to_green(
        self, tmp_path: Path
    ) -> None:
        harness = _build_harness(tmp_path)
        harness.commit({"docs/index.md": "# Docs updated\n"})

        result, calls, _socket = harness.run_gate(with_socket=False)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "gate: green" in result.stdout
        assert calls and calls[0]["tool"] == "uv", calls
        assert tuple(calls[0]["argv"]) == self._EXPECTED_UV_ARGV
        assert calls[0]["cwd"] == str(harness.origin)

    def test_without_uv_on_path_prints_one_line_and_proceeds(self, tmp_path: Path) -> None:
        harness = _build_harness(tmp_path)
        harness.commit({"docs/index.md": "# Docs updated\n"})

        path_dirs = [
            entry
            for entry in os.environ.get("PATH", "").split(os.pathsep)
            if entry and not (Path(entry) / "uv").exists()
        ]
        no_uv_path = os.pathsep.join(path_dirs)
        assert shutil.which("uv", path=no_uv_path) is None

        result, calls, _socket = harness.run_gate(
            with_socket=False,
            extra_env={"PATH": no_uv_path},
        )

        assert result.returncode == 0, result.stdout + result.stderr
        assert "gate: green" in result.stdout
        uv_notice_lines = [
            line
            for line in (result.stdout + result.stderr).splitlines()
            if "uv" in line.lower() and line.startswith("gate:")
        ]
        assert len(uv_notice_lines) == 1, result.stdout + result.stderr
        assert not [c for c in calls if c["tool"] == "uv"]
        assert _pytest_calls(calls, "unit")

    @pytest.mark.parametrize("uv_exit", ["2", "1"])
    def test_uv_other_error_stops_with_exit_2_and_names_uv_last_line_not_out_of_step(
        self, tmp_path: Path, uv_exit: str
    ) -> None:
        """L5 (R9): non-mismatch uv failures report uv's last line, never 'out of step'."""
        harness = _build_harness(tmp_path)
        harness.commit({"docs/index.md": "# Docs updated\n"})

        result, calls, _socket = harness.run_gate(
            with_socket=False,
            extra_env={
                "FAKE_UV_ERROR": "error: Failed to initialize cache at /proc/nope",
                "FAKE_UV_EXIT": uv_exit,
            },
        )

        assert result.returncode == 2, result.stdout + result.stderr
        output_lines = [
            line for line in (result.stdout + result.stderr).splitlines() if line.strip()
        ]
        assert len(output_lines) == 1, output_lines
        line = output_lines[0]
        assert "Failed to initialize cache at /proc/nope" in line, line
        assert "out of step" not in line.lower(), line
        assert len(calls) == 1 and calls[0]["tool"] == "uv", calls
