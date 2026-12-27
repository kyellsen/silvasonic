"""Shared parametrization for Python and Rust network-helper integration runs (ADR-0059).

Imports nothing from ``silvasonic.network_helper``.
"""

from __future__ import annotations

import pytest

from ._harness import (
    HELPER_BIN_ENV,
    python_helper_command,
    require_rust_network_helper_binary,
)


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
        monkeypatch.delenv(HELPER_BIN_ENV, raising=False)
        return python_helper_command()
    binary = require_rust_network_helper_binary()
    monkeypatch.setenv(HELPER_BIN_ENV, str(binary))
    return [str(binary)]
