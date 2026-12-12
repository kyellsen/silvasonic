"""Native smoke tests — conditional ``If-Match`` / ``ETag`` writes through native Caddy.

Replaces the containerised ``tests/smoke/test_station_etag.py`` with native
``silvasonic.api`` behind native ``caddy`` rendering
``deploy/native/stage2/caddy/Caddyfile``.  Skips cleanly when ``caddy`` is
absent while ``SILVASONIC_REQUIRE_NATIVE_TOOLS`` is unset.
"""

from __future__ import annotations

import httpx
import pytest
from silvasonic.test_utils.process_harness import (
    NativeStationHarness,
    require_caddy_binary,
)
from silvasonic.test_utils.process_harness import (
    native_station as native_station,
)
from silvasonic.test_utils.stack import seed_station

STATION = "/api/v1/station"
MERGE_PATCH = {"Content-Type": "application/merge-patch+json"}


@pytest.mark.smoke
class TestNativeStationETagThroughGateway:
    """``GET`` carries a strong ``ETag``, ``PATCH`` with it writes, a stale one is ``412``."""

    def test_read_write_and_stale_etag_through_native_caddy(
        self, native_station: NativeStationHarness
    ) -> None:
        require_caddy_binary()
        native_station.migrate_database()
        seed_station(native_station.data_root / "database")
        native_station.start_service("api", api_writes=True)
        native_station.start_caddy()

        url = f"{native_station.caddy_url}{STATION}"
        assert httpx.get(url, timeout=10.0, trust_env=False).status_code == 401

        with httpx.Client(
            auth=native_station.gateway_auth,
            timeout=10.0,
            trust_env=False,
        ) as http:
            read = http.get(url)
            assert read.status_code == 200, read.text
            first = read.headers.get("etag")
            assert first, "GET /station arrived without its ETag"
            assert not first.startswith("W/"), first
            original_name = read.json()["name"]

            try:
                renamed = http.patch(
                    url,
                    json={"name": f"{original_name} renamed"},
                    headers={**MERGE_PATCH, "If-Match": first},
                )
                assert renamed.status_code == 200, renamed.text
                assert renamed.json()["name"] == f"{original_name} renamed"
                second = renamed.headers.get("etag")
                assert second, "PATCH /station arrived without the new ETag"
                assert second != first

                stale = http.patch(
                    url,
                    json={"name": f"{original_name} stale"},
                    headers={**MERGE_PATCH, "If-Match": first},
                )
                assert stale.status_code == 412, stale.text
                assert stale.json()["code"] == "precondition_failed"
                assert stale.headers.get("etag") == second
            finally:
                current = http.get(url).headers["etag"]
                back = http.patch(
                    url,
                    json={"name": original_name},
                    headers={**MERGE_PATCH, "If-Match": current},
                )
                assert (back.status_code, back.json().get("name")) == (
                    200,
                    original_name,
                ), back.text


@pytest.mark.smoke
class TestNativeStationWriteSwitchOff:
    """With writes off (station default), native Caddy passes ``403 writes_disabled``."""

    def test_patch_is_writes_disabled(self, native_station: NativeStationHarness) -> None:
        require_caddy_binary()
        native_station.migrate_database()
        seed_station(native_station.data_root / "database")
        native_station.start_service("api", api_writes=False)
        native_station.start_caddy()

        url = f"{native_station.caddy_url}{STATION}"
        response = httpx.patch(
            url,
            json={"name": "Never Stored"},
            headers={**MERGE_PATCH, "If-Match": '"1"'},
            auth=native_station.gateway_auth,
            timeout=10.0,
            trust_env=False,
        )
        assert response.status_code == 403, response.text
        assert response.json()["code"] == "writes_disabled"
