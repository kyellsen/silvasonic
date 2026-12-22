"""E2E: every recorded Station and Console browser spec in the pinned image.

The specs live with the app (``web/e2e/``, ``web/playwright.config.ts``),
playing recorded API answers back to ``vite preview`` of ``web/build/`` in both
the ``desktop`` and ``phone`` projects.  This test joins the ``e2e`` stage
beside ``test_native_app_on_stack.py`` and runs inside the pinned Playwright image
without network (``network_mode="none"``), building ``web/build/`` first when
missing or older than its source inputs.
"""

import shutil
from pathlib import Path

import pytest

from ._browser import ensure_web_build, run_recorded_playwright

#: How long the full recorded suite (desktop + phone) may take in the container.
#: It takes 350-480 s on a shared CI runner; the bound only catches a hang.
BROWSER_TIMEOUT_S = 900


@pytest.mark.e2e
@pytest.mark.timeout(1080)
def test_recorded_specs_pass(_browser_ready: None, tmp_path: Path) -> None:
    """Every spec of ``web/e2e/`` passes in desktop and phone, offline.

    Playwright's traces and screenshots stay in ``tmp_path`` only when a spec
    fails; a passing run leaves no directory behind.
    """
    ensure_web_build()
    run = run_recorded_playwright(tmp_path, BROWSER_TIMEOUT_S)
    assert run.exit_code == 0, f"Playwright failed (traces in {tmp_path}):\n{run.output}"
    shutil.rmtree(tmp_path)
