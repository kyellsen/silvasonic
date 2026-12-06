"""Configuration for root-level unit tests.

Adds ``scripts/`` to ``sys.path`` so that ``common`` and ``setup`` modules
can be imported directly in tests without relative path gymnastics.

This runs before any test module import via the pytest conftest mechanism.
"""

import sys
from pathlib import Path

import pytest

# Make scripts/ importable as top-level modules (common, setup, …)
_SCRIPTS_DIR = str(Path(__file__).resolve().parents[2] / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)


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
