"""Native E2E: the Station app in Playwright against native API + native Caddy.

Replaces the containerised ``redis_on`` / ``api_on`` / ``gateway_on`` stack of
``test_app_on_stack.py`` with :class:`NativeStationHarness` launching native
``silvasonic.api`` and native ``caddy`` (serving ``web/build``) on ephemeral
loopback ports, driving the pinned Playwright browser container via
``network_mode="host"`` against ``http://127.0.0.1:<caddy_port>``.
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import httpx
import pytest
from silvasonic.test_utils.process_harness import (
    NativeStationHarness,
    require_caddy_binary,
    require_native_tool_or_skip,
)
from silvasonic.test_utils.process_harness import (
    native_station as native_station,
)

from ._browser import WEB, missing_prerequisite, run_playwright
from ._seed import seed

#: How long the browser run may take once the native stack is up.
BROWSER_TIMEOUT_S = 480


@pytest.mark.e2e
@pytest.mark.timeout(600)
def test_native_station_app_on_the_stack(
    native_station: NativeStationHarness,
    tmp_path: Path,
) -> None:
    """Seed the native stack, verify its API through Caddy, and run ``web/e2e-stack/``.

    Skips cleanly while ``caddy`` or ``web/build`` is absent and
    ``SILVASONIC_REQUIRE_NATIVE_TOOLS`` is unset; fails hard once that switch
    is enabled.  Playwright traces stay in ``results_dir`` only on failure.
    """
    require_caddy_binary()
    web_build = WEB / "build"
    if not (web_build / "index.html").is_file():
        require_native_tool_or_skip(
            f"Station SPA build missing at {web_build / 'index.html'}; "
            "run `pnpm --dir web run build` first"
        )

    missing = missing_prerequisite()
    if missing is not None:
        pytest.fail(f"E2E browser run impossible: {missing}")

    native_station.migrate_database()
    seeded = asyncio.run(seed(native_station.data_root / "database", native_station.data_root))
    native_station.start_service("api")
    native_station.start_caddy(web_root=web_build)

    results_dir = tmp_path / "playwright-results"
    results_dir.mkdir()
    try:
        with httpx.Client(
            base_url=native_station.caddy_url,
            auth=native_station.gateway_auth,
            timeout=10,
            trust_env=False,
        ) as http:
            assert http.get("/api/v1/station").status_code == 200
            recording = f"/api/v1/recordings/{seeded.recording}"
            for stream in ("raw", "processed"):
                part = http.get(
                    f"{recording}/audio?stream={stream}",
                    headers={"Range": "bytes=0-1023"},
                )
                assert part.status_code == 206, (stream, part.text)
                assert part.headers["content-range"].startswith("bytes 0-1023/"), stream
            picture = http.get(f"{recording}/spectrogram?width=300&height=100")
            assert picture.status_code == 200, picture.text
            assert picture.headers["content-type"] == "image/png"
            clip = http.get(f"/api/v1/detections/{seeded.detection}/clip")
            assert clip.status_code == 200, clip.text
            missing_rec = f"/api/v1/recordings/{seeded.missing_recording}"
            described = http.get(missing_rec).json()
            assert [described[name]["available"] for name in ("raw", "processed")] == [
                False,
                False,
            ]
            assert described["deletion_reason"] == "missing"
            gone = http.get(f"{missing_rec}/audio?stream=raw")
            assert (gone.status_code, gone.json()["code"]) == (410, "media_unavailable"), gone.text

        run = run_playwright(
            None,
            native_station.caddy_url,
            native_station.gateway_auth,
            seeded.as_env(),
            results_dir,
            BROWSER_TIMEOUT_S,
            network_mode="host",
        )
    except Exception as exc:
        msg = (
            f"Native stack test failed (traces in {results_dir}): {type(exc).__name__}: {exc}\n"
            f"--- Native stack logs ---\n{native_station.format_logs()}"
        )
        raise AssertionError(msg) from exc

    assert run.exit_code == 0, (
        f"Playwright failed (traces in {results_dir}):\n{run.output}\n"
        f"--- Native stack logs ---\n{native_station.format_logs()}"
    )
    shutil.rmtree(results_dir)
