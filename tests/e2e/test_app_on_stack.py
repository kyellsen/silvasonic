"""E2E: the Station app in a browser on the real stack.

The specs live with the app (``web/e2e-stack/``, ``web/playwright.stack.config.ts``);
this test starts the stack they need (``conftest.py``) and runs them in the
pinned Playwright image (``_browser.py``).  Before the browser starts, the
test asks the gateway itself for what the seed promises, so a failing spec
points at the app, not at a stack that was never there.
"""

import shutil
from pathlib import Path

import httpx
import pytest

from ._browser import run_playwright
from .conftest import Stack

#: How long the browser run may take; the session's stack is up by then.
BROWSER_TIMEOUT_S = 480


@pytest.mark.e2e
@pytest.mark.timeout(600)
def test_station_app_on_the_stack(
    _browser_ready: None, stack: Stack, gateway_credentials: tuple[str, str], tmp_path: Path
) -> None:
    """The stack answers as seeded; then every spec of ``web/e2e-stack/`` passes.

    Playwright's results stay in ``tmp_path`` only when it fails; a passing
    run leaves no directory behind.
    """
    seeded = stack.station
    try:
        with httpx.Client(base_url=stack.host_url, auth=gateway_credentials, timeout=10) as http:
            assert http.get("/api/v1/station").status_code == 200
            recording = f"/api/v1/recordings/{seeded.recording}"
            for stream in ("raw", "processed"):
                part = http.get(
                    f"{recording}/audio?stream={stream}", headers={"Range": "bytes=0-1023"}
                )
                assert part.status_code == 206, (stream, part.text)
                assert part.headers["content-range"].startswith("bytes 0-1023/"), stream
            picture = http.get(f"{recording}/spectrogram?width=300&height=100")
            assert picture.status_code == 200, picture.text
            assert picture.headers["content-type"] == "image/png"
            clip = http.get(f"/api/v1/detections/{seeded.detection}/clip")
            assert clip.status_code == 200, clip.text
            missing = f"/api/v1/recordings/{seeded.missing_recording}"
            described = http.get(missing).json()
            assert [described[name]["available"] for name in ("raw", "processed")] == [False, False]
            assert described["deletion_reason"] == "missing"
            gone = http.get(f"{missing}/audio?stream=raw")
            assert (gone.status_code, gone.json()["code"]) == (410, "media_unavailable"), gone.text

        run = run_playwright(
            stack.network,
            stack.base_url,
            gateway_credentials,
            seeded.as_env(),
            tmp_path,
            BROWSER_TIMEOUT_S,
            extra_hosts=stack.extra_hosts,
        )
    except Exception as exc:
        msg = (
            f"Stack test failed (traces in {tmp_path}): {type(exc).__name__}: {exc}\n"
            f"--- Stack diagnostics ---\n{stack.diagnostics()}"
        )
        raise AssertionError(msg) from exc

    assert run.exit_code == 0, (
        f"Playwright failed (traces in {tmp_path}):\n{run.output}\n"
        f"--- Stack diagnostics ---\n{stack.diagnostics()}"
    )
    shutil.rmtree(tmp_path)
