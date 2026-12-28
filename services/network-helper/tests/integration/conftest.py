"""Shared parametrization for Python and Rust network-helper integration runs (ADR-0059).

Imports nothing from ``silvasonic.network_helper``.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest


def _load_harness() -> Any:
    mod_name = "_network_helper_blackbox_harness"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    harness_path = Path(__file__).resolve().with_name("_harness.py")
    spec = importlib.util.spec_from_file_location(mod_name, harness_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


_HARNESS = _load_harness()


@pytest.fixture(params=["python", "rust"], ids=["python", "rust"])
def helper_cmd(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> list[str]:
    """Select the Python module or native Rust binary for one integration test run.

    Configures ``SILVASONIC_NETWORK_HELPER_BIN`` so ``HelperProcess`` launches
    the selected implementation, and returns the exact argv for direct
    ``subprocess`` tests.
    """
    impl: str = request.param
    if impl == "python":
        monkeypatch.delenv(_HARNESS.HELPER_BIN_ENV, raising=False)
        return list(_HARNESS.python_helper_command())
    binary = _HARNESS.require_rust_network_helper_binary()
    monkeypatch.setenv(_HARNESS.HELPER_BIN_ENV, str(binary))
    return [str(binary)]
