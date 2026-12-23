"""Configuration for root-level unit tests.

Adds ``scripts/`` to ``sys.path`` so that ``common`` and ``setup`` modules
can be imported directly in tests without relative path gymnastics.

This runs before any test module import via the pytest conftest mechanism.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

# Make scripts/ importable as top-level modules (common, setup, …)
_SCRIPTS_DIR = str(Path(__file__).resolve().parents[2] / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)


def _probe_ansible_playbook_header(config: pytest.Config) -> str:
    """Return a single-line summary of the ``ansible-playbook`` engine on ``PATH``."""
    binary = shutil.which("ansible-playbook")
    if binary is None:
        return "ansible-playbook: not on PATH"

    tmp_factory = getattr(config, "_tmp_path_factory", None)
    if tmp_factory is None:
        return f"ansible-playbook: {binary} (no tmp_path_factory for version probe)"

    work = Path(tmp_factory.mktemp("ansible-ver"))
    home = work / "h"
    local_tmp = work / "l"
    remote_tmp = work / "r"
    for directory in (home, local_tmp, remote_tmp):
        directory.mkdir(parents=True, exist_ok=True)
    cfg = work / "ansible.cfg"
    cfg.write_text("[defaults]\n", encoding="utf-8")

    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "LC_ALL": os.environ.get("LC_ALL") or os.environ.get("LANG") or "C.UTF-8",
        "ANSIBLE_CONFIG": str(cfg),
        "ANSIBLE_HOME": str(home),
        "ANSIBLE_LOCAL_TEMP": str(local_tmp),
        "ANSIBLE_REMOTE_TEMP": str(remote_tmp),
    }
    try:
        proc = subprocess.run(
            [binary, "--version"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"ansible-playbook: version probe failed ({exc})"

    stdout_lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    stderr_lines = [line.strip() for line in proc.stderr.splitlines() if line.strip()]
    if proc.returncode != 0 or not stdout_lines:
        detail = (
            stderr_lines[-1]
            if stderr_lines
            else (stdout_lines[-1] if stdout_lines else "no output")
        )
        return f"ansible-playbook: version probe failed (exit {proc.returncode}: {detail})"

    header = stdout_lines[0]
    py_ver = next(
        (
            line.split("=", 1)[1].strip().split()[0]
            for line in stdout_lines[1:]
            if line.lower().startswith("python version") and "=" in line
        ),
        None,
    )
    if py_ver:
        return f"ansible-playbook: {header} (Python {py_ver})"
    return f"ansible-playbook: {header}"


def pytest_report_header(config: pytest.Config) -> list[str]:
    """Print the ``ansible-playbook`` engine version once in the unit test session header."""
    if hasattr(config, "workerinput"):
        return []
    return [_probe_ansible_playbook_header(config)]


@pytest.fixture(scope="session")
def _runtime_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("runtime")


@pytest.fixture(autouse=True)
def _private_runtime_dir(_runtime_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A test that calls compose() makes no directory in the user's runtime directory.

    compose() creates the station's runtime directory and exports its path;
    the export is undone after each test.
    """
    monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(_runtime_dir))


@pytest.fixture(autouse=True)
def _no_pause_before_conversion_reboots(monkeypatch: pytest.MonkeyPatch) -> None:
    """The conversion tool leaves its last lines on the screen for a while; a test does not wait."""
    common = sys.modules.get("_convert.common")
    if common is not None:
        monkeypatch.setattr(common, "REBOOT_NOTICE_S", 0.0)
