"""Single configurable ``SILVASONIC_DATA_ROOT`` path resolver (ADR-0042 §2.4, B-12).

Pure standard library: imported by ``silvasonic.core.database.location`` and
``silvasonic.core.database.migrate`` before any heavy framework loads, and by
``silvasonic.core.worker_marker`` so idle workers import zero ML/numeric
libraries.

Precedence for every resolver:
    1. Explicit service environment variable (e.g. ``SILVASONIC_DB_PATH``,
       ``SILVASONIC_RECORDINGS_DIR``) when set and non-empty.
    2. ``<SILVASONIC_DATA_ROOT>/<subpath>`` when ``SILVASONIC_DATA_ROOT`` is
       set and non-empty.
    3. Legacy container default (``/data/...``, or ``/app/models`` for model
       directories), preserving E-5 container compatibility.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

#: Environment variable naming the station's single persistent data root.
DATA_ROOT_ENV = "SILVASONIC_DATA_ROOT"

#: Explicit override environment variables.
DB_PATH_ENV = "SILVASONIC_DB_PATH"
RECORDINGS_DIR_ENV = "SILVASONIC_RECORDINGS_DIR"
PROCESSOR_DIR_ENV = "SILVASONIC_PROCESSOR_DIR"
CONFIG_DIR_ENV = "SILVASONIC_CONFIG_DIR"
RECORDER_CONFIG_DIR_ENV = "SILVASONIC_RECORDER_CONFIG_DIR"
WORKER_MARKERS_DIR_ENV = "SILVASONIC_WORKER_MARKERS_DIR"
MODELS_DIR_ENV = "SILVASONIC_MODELS_DIR"
NETWORK_HELPER_STATE_DIR_ENV = "SILVASONIC_NETWORK_HELPER_STATE_DIR"

#: Legacy container defaults (E-5).
DEFAULT_DB_PATH = Path("/data/database/silvasonic.db")
DEFAULT_RECORDER_DIR = Path("/data/recorder")
DEFAULT_PROCESSOR_DIR = Path("/data/processor")
DEFAULT_CONFIG_DIR = Path("/data/config")
DEFAULT_RECORDER_CONFIG_DIR = Path("/data/config/recorder")
DEFAULT_WORKER_MARKERS_DIR = Path("/data/config/modules")
DEFAULT_MODELS_DIR = Path("/app/models")
DEFAULT_DATA_DIR = Path("/data")
DEFAULT_NETWORK_HELPER_DIR = Path("/var/lib/silvasonic/network-helper")

_SAFE_ANALYZER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


def _env_path(name: str) -> Path | None:
    """Return ``Path`` for non-empty environment variable *name*, or ``None``."""
    raw = os.environ.get(name, "").strip()
    return Path(raw) if raw else None


def _validate_analyzer(analyzer: str) -> str:
    """Validate that *analyzer* is a safe single path segment."""
    if not _SAFE_ANALYZER_RE.fullmatch(analyzer):
        msg = f"Invalid analyzer name {analyzer!r}: must match [A-Za-z0-9][A-Za-z0-9_-]*"
        raise ValueError(msg)
    return analyzer


def data_root() -> Path | None:
    """Return ``Path(SILVASONIC_DATA_ROOT)`` when set and non-empty, else ``None``."""
    return _env_path(DATA_ROOT_ENV)


def _resolve(env_var: str, subpath: Path, legacy: Path) -> Path:
    """Resolve explicit env var > ``SILVASONIC_DATA_ROOT / subpath`` > *legacy*."""
    explicit = _env_path(env_var)
    if explicit is not None:
        return explicit
    root = data_root()
    if root is not None:
        return root / subpath
    return legacy


def database_path() -> Path:
    """Resolve the station SQLite database file path."""
    return _resolve(DB_PATH_ENV, Path("database/silvasonic.db"), DEFAULT_DB_PATH)


def recorder_dir() -> Path:
    """Resolve the Recorder workspace root (recordings and segment journals)."""
    return _resolve(RECORDINGS_DIR_ENV, Path("recorder"), DEFAULT_RECORDER_DIR)


def processor_dir() -> Path:
    """Resolve the Processor workspace directory."""
    return _resolve(PROCESSOR_DIR_ENV, Path("processor"), DEFAULT_PROCESSOR_DIR)


def config_dir() -> Path:
    """Resolve the configuration directory.

    Honours ``SILVASONIC_CONFIG_DIR`` (used under E-2 for the release's shipped
    read-only ``share/config``), falling back to ``<data_root>/config`` or
    ``/data/config``.
    """
    return _resolve(CONFIG_DIR_ENV, Path("config"), DEFAULT_CONFIG_DIR)


def recorder_config_dir() -> Path:
    """Resolve the writable directory holding native ``recorder-config`` files.

    Intentionally resolves directly from ``SILVASONIC_RECORDER_CONFIG_DIR`` or
    ``<data_root>/config/recorder`` (not via ``SILVASONIC_CONFIG_DIR``) so a
    unit setting ``SILVASONIC_CONFIG_DIR`` to read-only ``share/config`` (E-2)
    keeps writing recorder configs into ``<data_root>/config/recorder``.
    """
    return _resolve(RECORDER_CONFIG_DIR_ENV, Path("config/recorder"), DEFAULT_RECORDER_CONFIG_DIR)


def worker_markers_dir() -> Path:
    """Resolve the writable directory holding worker activation markers (E-1).

    Intentionally resolves directly from ``SILVASONIC_WORKER_MARKERS_DIR`` or
    ``<data_root>/config/modules`` (not via ``SILVASONIC_CONFIG_DIR``).
    """
    return _resolve(WORKER_MARKERS_DIR_ENV, Path("config/modules"), DEFAULT_WORKER_MARKERS_DIR)


def models_dir(analyzer: str) -> Path:
    """Resolve the ML models directory for *analyzer* (e.g. ``"birdnet"``, ``"bats"``).

    Precedence:
        1. ``SILVASONIC_<ANALYZER>_MODEL_DIR`` (exact model directory)
        2. ``SILVASONIC_MODELS_DIR/<analyzer>``
        3. ``<SILVASONIC_DATA_ROOT>/models/<analyzer>``
        4. Legacy container default ``/app/models``
    """
    name = _validate_analyzer(analyzer)
    per_analyzer = _env_path(f"SILVASONIC_{name.upper()}_MODEL_DIR")
    if per_analyzer is not None:
        return per_analyzer
    models_root = _env_path(MODELS_DIR_ENV)
    if models_root is not None:
        return models_root / name
    root = data_root()
    if root is not None:
        return root / "models" / name
    return DEFAULT_MODELS_DIR


def analyzer_dir(analyzer: str) -> Path:
    """Resolve the runtime workspace directory for *analyzer* (clips and wiki images).

    Precedence:
        1. ``SILVASONIC_<ANALYZER>_DIR``
        2. ``<SILVASONIC_DATA_ROOT>/<analyzer>``
        3. Legacy container default ``/data/<analyzer>``
    """
    name = _validate_analyzer(analyzer)
    return _resolve(f"SILVASONIC_{name.upper()}_DIR", Path(name), DEFAULT_DATA_DIR / name)


def network_helper_dir() -> Path:
    """Resolve the writable state directory for the host network helper (ADR-0048).

    Precedence:
        1. ``SILVASONIC_NETWORK_HELPER_STATE_DIR``
        2. ``<SILVASONIC_DATA_ROOT>/network-helper``
        3. Host default ``/var/lib/silvasonic/network-helper``
    """
    return _resolve(
        NETWORK_HELPER_STATE_DIR_ENV,
        Path("network-helper"),
        DEFAULT_NETWORK_HELPER_DIR,
    )
