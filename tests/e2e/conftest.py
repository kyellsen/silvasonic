"""Shared fixtures for the E2E browser tests.

Both ``test_app_recorded.py`` (offline recorded specs) and
``test_native_app_on_stack.py`` (native API + native Caddy) drive the pinned
Playwright browser container (``_browser.py``) and need no built project
container images.
"""

import pytest

from ._browser import missing_prerequisite


@pytest.fixture(scope="session")
def _browser_ready() -> None:
    """Fail before starting the browser container if prerequisites are missing."""
    missing = missing_prerequisite()
    if missing is not None:
        pytest.fail(f"E2E browser run impossible: {missing}")
