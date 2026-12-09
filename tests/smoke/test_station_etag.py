"""Smoke tests: the station form's conditional write through the real gateway.

The Station app saves the station form with ``If-Match`` set to the ``ETag``
of ``GET /api/v1/station``.  ASGI tests and recorded responses never pass the
gateway; if it dropped or weakened the header, the form would loop on ``428``
or ``412``.  These tests send the form's requests through the built gateway
image to the built API image: with writes on to a stack of their own
(``writable_gateway``), with writes off, the default, to the session's API.
"""

import httpx
import pytest
from silvasonic.test_utils.stack import SMOKE_SESSION_TOKEN, AuthCredentials
from testcontainers.core.container import DockerContainer

STATION = "/api/v1/station"
MERGE_PATCH = {"Content-Type": "application/merge-patch+json", "X-Silvasonic-Csrf": "1"}
SESSION_COOKIES = {"silvasonic_session": SMOKE_SESSION_TOKEN}


def _url(gateway: DockerContainer) -> str:
    host = gateway.get_container_host_ip()
    return f"http://{host}:{gateway.get_exposed_port(80)}{STATION}"


@pytest.mark.smoke
class TestStationETagThroughTheGateway:
    """``GET`` gives the tag, ``PATCH`` with it writes, a stale one is refused."""

    def test_read_carries_a_strong_etag(
        self, writable_gateway: DockerContainer, gateway_credentials: tuple[str, str]
    ) -> None:
        response = httpx.get(
            _url(writable_gateway),
            auth=gateway_credentials,
            cookies=SESSION_COOKIES,
            timeout=10,
        )
        assert response.status_code == 200, response.text
        etag = response.headers.get("etag")
        assert etag, "GET /station arrived without its ETag"
        # The API compares the tag as it sent it; a weakened one is always 412.
        assert not etag.startswith("W/"), etag

    def test_write_with_the_tag_and_with_a_stale_one(
        self, writable_gateway: DockerContainer, gateway_credentials: tuple[str, str]
    ) -> None:
        with httpx.Client(auth=gateway_credentials, cookies=SESSION_COOKIES, timeout=10) as http:
            read = http.get(_url(writable_gateway))
            assert read.status_code == 200, read.text
            first, name = read.headers["etag"], read.json()["name"]
            try:
                renamed = http.patch(
                    _url(writable_gateway),
                    json={"name": f"{name} renamed"},
                    headers={**MERGE_PATCH, "If-Match": first},
                )
                assert renamed.status_code == 200, renamed.text
                assert renamed.json()["name"] == f"{name} renamed"
                second = renamed.headers.get("etag")
                assert second, "PATCH /station arrived without the new ETag"
                assert second != first

                stale = http.patch(
                    _url(writable_gateway),
                    json={"name": f"{name} stale"},
                    headers={**MERGE_PATCH, "If-Match": first},
                )
                assert stale.status_code == 412, stale.text
                assert stale.json()["code"] == "precondition_failed"
                assert stale.headers.get("etag") == second
            finally:
                current = http.get(_url(writable_gateway)).headers["etag"]
                back = http.patch(
                    _url(writable_gateway),
                    json={"name": name},
                    headers={**MERGE_PATCH, "If-Match": current},
                )
                assert (back.status_code, back.json().get("name")) == (200, name), back.text


@pytest.mark.smoke
class TestStationWriteSwitchOff:
    """With writes off, a station's default, the gateway passes the refusal."""

    def test_patch_is_writes_disabled(
        self,
        api_container: DockerContainer,
        api_auth: AuthCredentials,
        gateway_container: DockerContainer,
        gateway_credentials: tuple[str, str],
    ) -> None:
        _ = api_container  # the upstream ``api`` behind the gateway
        response = httpx.patch(
            _url(gateway_container),
            json={"name": "Never Stored"},
            # Any tag: the switch refuses before the stored one is read.
            headers={**MERGE_PATCH, "If-Match": '"1"'},
            auth=gateway_credentials,
            cookies={"silvasonic_session": api_auth.session_token},
            timeout=10,
        )
        assert response.status_code == 403, response.text
        assert response.json()["code"] == "writes_disabled"
