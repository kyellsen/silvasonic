"""Stdlib-only native Recorder binary discovery shared by test harness and scripts.

Kept free of third-party imports so ``scripts/test.py`` (invoked under the
system ``BOOTSTRAP_PYTHON`` outside ``.venv``) and
``silvasonic.test_utils.recorder_binary`` share one exact search order.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[5]


def find_recorder_binary(repo_root: Path | None = None) -> Path | None:
    """Locate the native Rust ``silvasonic-recorder`` binary.

    Search order:
    1. ``SILVASONIC_RECORDER_BIN`` environment variable.
    2. ``<repo_root>/target/debug/silvasonic-recorder`` (default Cargo test/dev build).
    3. ``<repo_root>/target/release/silvasonic-recorder``.
    4. ``silvasonic-recorder`` on ``PATH``.
    """
    env_bin = os.environ.get("SILVASONIC_RECORDER_BIN")
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    root = _REPO_ROOT if repo_root is None else repo_root
    for rel in (
        "target/debug/silvasonic-recorder",
        "target/release/silvasonic-recorder",
    ):
        candidate = root / rel
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    on_path = shutil.which("silvasonic-recorder")
    return Path(on_path) if on_path else None
