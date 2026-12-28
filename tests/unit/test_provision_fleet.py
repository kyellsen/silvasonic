"""Unit tests for the fleet administration client against real ``central/fleet`` (R7, N6)."""

from __future__ import annotations

import logging
import sys
import uuid
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from silvasonic.fleet.app import create_app
from silvasonic.fleet.settings import FleetServerSettings

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
PROVISION_DIR = REPO_ROOT / "deploy" / "provision"
if str(PROVISION_DIR) not in sys.path:
    sys.path.insert(0, str(PROVISION_DIR))


@pytest.fixture
def real_fleet_client(tmp_path: Path) -> Iterator[TestClient]:
    """Run the real ``central/fleet`` admin FastAPI app in-process on a fresh SQLite DB."""
    db_path = tmp_path / "fleet.db"
    settings = FleetServerSettings(
        DB_PATH=db_path,
        ADMIN_HOSTNAMES="fleet-admin.example.invalid,localhost,127.0.0.1",
    )
    # The app closes only the engines it made itself.
    app = create_app(settings)
    with TestClient(
        app,
        base_url="https://fleet-admin.example.invalid",
        follow_redirects=False,
    ) as tc:
        yield tc


def _asgi_transport(tc: TestClient) -> Any:
    """Adapt Starlette's ``TestClient`` to ``FleetAdminClient``'s transport signature."""

    def _send(
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout_s: float,
    ) -> tuple[int, Mapping[str, str], bytes]:
        del timeout_s
        resp = tc.request(method, url, headers=dict(headers), content=body)
        return resp.status_code, dict(resp.headers), resp.content

    return _send


class TestFleetAdminClientRealApp:
    """R7: real ``central/fleet`` in-process tests for register, bound token, revoke, 409."""

    def test_register_and_mint_bound_token_then_revoke_on_retry_leaves_exactly_one_token(
        self, real_fleet_client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        from _provision import fleet_client
        from _provision.secrets import SecretRedactor

        caplog.set_level(logging.DEBUG)
        redactor = SecretRedactor()
        client = fleet_client.FleetAdminClient(
            "https://fleet-admin.example.invalid",
            redactor=redactor,
            transport=_asgi_transport(real_fleet_client),
        )
        station_id = str(uuid.uuid4())

        # 1. Register new station (201) and mint bound token.
        st_doc = client.register_station(station_id, name="Meadow North", group="field-north")
        assert st_doc["id"] == station_id
        assert st_doc["lifecycle"] == "prepared"
        assert st_doc["group"] == "field-north"

        tok1 = client.create_bound_token(name="Meadow North", station_id=station_id)
        assert tok1.station_id == station_id
        assert tok1.token_secret.startswith("sft_")
        assert tok1.token_prefix == tok1.token_secret[:8]
        # Secret registered and never in repr or logs.
        assert redactor.contains_secret(tok1.token_secret)
        assert tok1.token_secret not in repr(tok1)
        assert tok1.token_secret not in caplog.text

        # 2. Repeated run after kill: idempotent PUT (200), revoke old token by id, mint new one.
        st_doc2 = client.register_station(station_id, name="Meadow North", group="field-north")
        assert st_doc2["id"] == station_id

        revoked = client.revoke_token(tok1.token_id)
        assert revoked is True
        # Revoking an already-revoked token is idempotent (returns False, no error).
        assert client.revoke_token(tok1.token_id) is False

        tok2 = client.create_bound_token(name="Meadow North", station_id=station_id)
        assert tok2.token_id != tok1.token_id
        assert tok2.token_secret != tok1.token_secret
        assert tok2.token_secret not in caplog.text

        # Verify on the real server that EXACTLY ONE token exists for this station (N6).
        listed = real_fleet_client.get("/api/v1/station-tokens")
        assert listed.status_code == 200
        items = listed.json()["items"]
        assert len(items) == 1
        assert items[0]["id"] == tok2.token_id
        assert items[0]["station_id"] == station_id

    def test_l4_list_tokens_for_station_finds_tokens_whose_response_was_lost(
        self, real_fleet_client: TestClient
    ) -> None:
        """L4: list_tokens_for_station queries GET /station-tokens across pages for a station."""
        from _provision import fleet_client

        client = fleet_client.FleetAdminClient(
            "https://fleet-admin.example.invalid",
            transport=_asgi_transport(real_fleet_client),
        )
        sid_a = str(uuid.uuid4())
        sid_b = str(uuid.uuid4())
        client.register_station(sid_a, name="Lost Resp A", group="default")
        client.register_station(sid_b, name="Other Station B", group="default")
        t1 = client.create_bound_token(name="Lost Resp A", station_id=sid_a)
        t2 = client.create_bound_token(name="Lost Resp A", station_id=sid_a)
        _tb = client.create_bound_token(name="Other Station B", station_id=sid_b)

        found = client.list_tokens_for_station(sid_a)
        assert set(found) == {t1.token_id, t2.token_id}

    def test_put_409_conflict_stops_with_server_reason(self, real_fleet_client: TestClient) -> None:
        from _provision import fleet_client

        client = fleet_client.FleetAdminClient(
            "https://fleet-admin.example.invalid",
            transport=_asgi_transport(real_fleet_client),
        )
        sid1 = str(uuid.uuid4())
        sid2 = str(uuid.uuid4())
        client.register_station(sid1, name="Taken Ridge", group="default")

        # Duplicate name on another station_id -> 409 with server's reason.
        with pytest.raises(fleet_client.FleetConflictError) as exc_info:
            client.register_station(sid2, name="Taken Ridge", group="default")
        assert exc_info.value.status_code == 409
        assert "already" in str(exc_info.value).lower()

        # Same station_id with different name -> 409 with server's reason.
        with pytest.raises(fleet_client.FleetConflictError) as exc_info2:
            client.register_station(sid1, name="Other Name", group="default")
        assert exc_info2.value.status_code == 409
        assert "different" in str(exc_info2.value).lower()

    def test_csrf_header_is_sent_and_missing_csrf_would_be_rejected_by_real_server(
        self, real_fleet_client: TestClient
    ) -> None:
        from _provision import fleet_client

        seen_headers: list[dict[str, str]] = []
        base_transport = _asgi_transport(real_fleet_client)

        def _spy_transport(
            method: str,
            url: str,
            headers: Mapping[str, str],
            body: bytes | None,
            timeout_s: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            seen_headers.append(dict(headers))
            return base_transport(method, url, headers, body, timeout_s)

        client = fleet_client.FleetAdminClient(
            "https://fleet-admin.example.invalid",
            transport=_spy_transport,
        )
        sid = str(uuid.uuid4())
        client.register_station(sid, name="Csrf Station", group="default")
        tok = client.create_bound_token(name="Csrf Station", station_id=sid)
        client.revoke_token(tok.token_id)

        assert len(seen_headers) == 3
        for hdrs in seen_headers:
            assert hdrs.get("X-Silvasonic-Csrf") == "1"

        # Confirm the real server rejects the same PUT without the CSRF header (403).
        raw_resp = real_fleet_client.put(
            f"/api/v1/stations/{uuid.uuid4()}",
            json={"name": "No Csrf", "group": "default"},
        )
        assert raw_resp.status_code == 403


class TestFleetClientEdgeCasesAndTransport:
    """Redirects, old servers (404/405), unreachable server, URL resolution, and secret hygiene."""

    @pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
    def test_redirects_are_never_followed(self, status: int) -> None:
        from _provision import fleet_client

        calls = 0

        def _redirect_transport(
            method: str,
            url: str,
            headers: Mapping[str, str],
            body: bytes | None,
            timeout_s: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            nonlocal calls
            del method, url, headers, body, timeout_s
            calls += 1
            return status, {"Location": "https://attacker.example.invalid/steal"}, b""

        client = fleet_client.FleetAdminClient(
            "https://fleet-admin.example.invalid",
            transport=_redirect_transport,
        )
        with pytest.raises(fleet_client.FleetRedirectError):
            client.register_station(str(uuid.uuid4()), name="Redir", group="default")
        assert calls == 1

    @pytest.mark.parametrize("status", [404, 405])
    def test_old_server_404_or_405_on_put_raises_unavailable_for_pending_fallback(
        self, status: int
    ) -> None:
        from _provision import fleet_client

        def _old_server_transport(
            method: str,
            url: str,
            headers: Mapping[str, str],
            body: bytes | None,
            timeout_s: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            del method, url, headers, body, timeout_s
            return status, {"Content-Type": "application/problem+json"}, b'{"detail":"not found"}'

        client = fleet_client.FleetAdminClient(
            "https://fleet-admin.example.invalid",
            transport=_old_server_transport,
        )
        with pytest.raises(fleet_client.FleetUnavailableError):
            client.register_station(str(uuid.uuid4()), name="OldSrv", group="default")

    def test_stdlib_transport_unreachable_and_redirect_and_secret_scrubbed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import http.client

        from _provision import fleet_client
        from _provision.secrets import SecretRedactor

        # 1. Connection refused on stdlib transport -> FleetUnavailableError
        class _FailConn:
            def __init__(self, *_a: Any, **_kw: Any) -> None:
                pass

            def request(self, *_a: Any, **_kw: Any) -> None:
                raise ConnectionRefusedError("connection refused")

            def close(self) -> None:
                pass

        monkeypatch.setattr(http.client, "HTTPConnection", _FailConn)
        client = fleet_client.FleetAdminClient("http://127.0.0.1:19999")
        with pytest.raises(fleet_client.FleetUnavailableError):
            client.register_station(str(uuid.uuid4()), name="Down", group="default")

        # 2. Malformed token response containing a secret never leaks body/headers in exception.
        secret = "sft_LEAK_CANARY_TOKEN_0123456789ABCDEF"
        redactor = SecretRedactor()

        def _bad_token_transport(
            method: str,
            url: str,
            headers: Mapping[str, str],
            body: bytes | None,
            timeout_s: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            del method, url, headers, body, timeout_s
            return (
                201,
                {"X-Debug-Secret": secret},
                f'{{"id":"not-complete","token":"{secret}"}}'.encode(),
            )

        client2 = fleet_client.FleetAdminClient(
            "https://fleet-admin.example.invalid",
            redactor=redactor,
            transport=_bad_token_transport,
        )
        with pytest.raises(fleet_client.FleetError) as exc_info:
            client2.create_bound_token(name="Leaky", station_id=str(uuid.uuid4()))
        assert secret not in str(exc_info.value)

    def test_resolve_fleet_admin_url_from_cli_or_env_and_refuses_credentials(self) -> None:
        from _provision import fleet_client

        assert (
            fleet_client.resolve_fleet_admin_url(
                "https://admin.example.invalid/", env={"SILVASONIC_FLEET_ADMIN_URL": "http://x"}
            )
            == "https://admin.example.invalid"
        )
        assert (
            fleet_client.resolve_fleet_admin_url(
                None, env={"SILVASONIC_FLEET_ADMIN_URL": "http://127.0.0.1:8001/"}
            )
            == "http://127.0.0.1:8001"
        )
        assert fleet_client.resolve_fleet_admin_url(None, env={}) is None

        with pytest.raises(fleet_client.FleetError):
            fleet_client.resolve_fleet_admin_url("ftp://admin.example.invalid", env={})
        with pytest.raises(fleet_client.FleetError):
            fleet_client.resolve_fleet_admin_url("https://user:pass@admin.example.invalid", env={})

    def test_l4_create_bound_token_refuses_mismatched_station_id(self) -> None:
        """Review 4 L4 (F04): refuse a 201 token response bound to a different station_id."""
        import json

        from _provision import fleet_client
        from _provision.secrets import SecretRedactor

        requested_sid = str(uuid.uuid4())
        wrong_sid = str(uuid.uuid4())
        secret = "sft_MISMATCH_CANARY_TOKEN_0123456789"
        redactor = SecretRedactor()

        def _mismatch_transport(
            method: str,
            url: str,
            headers: Mapping[str, str],
            body: bytes | None,
            timeout_s: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            del method, url, headers, body, timeout_s
            payload = {
                "id": str(uuid.uuid4()),
                "token_prefix": "sft_MISM",
                "station_id": wrong_sid,
                "token": secret,
            }
            return 201, {"Content-Type": "application/json"}, json.dumps(payload).encode()

        client = fleet_client.FleetAdminClient(
            "https://fleet-admin.example.invalid",
            redactor=redactor,
            transport=_mismatch_transport,
        )
        with pytest.raises(fleet_client.FleetError) as exc_info:
            client.create_bound_token(name="Station A", station_id=requested_sid)
        assert secret not in str(exc_info.value)

    @pytest.mark.parametrize(
        "bad_url",
        [
            "http://fleet.example.com",
            "http://fleet-admin.example.invalid",
            "http://192.168.1.10:8001",
            "http://0.0.0.0:8001",
            "http://localhost.example.invalid",
        ],
    )
    def test_r10_plain_http_refused_for_non_loopback_hosts(self, bad_url: str) -> None:
        """R10 (L7): administration URL must use https:// except on loopback hosts."""
        from _provision import fleet_client

        with pytest.raises(fleet_client.FleetError, match="https"):
            fleet_client.resolve_fleet_admin_url(bad_url, env={})
        with pytest.raises(fleet_client.FleetError, match="https"):
            fleet_client.FleetAdminClient(bad_url)

    @pytest.mark.parametrize(
        "ok_url",
        [
            "https://fleet.example.com",
            "https://fleet-admin.example.invalid:8443",
            "http://localhost:8001",
            "http://127.0.0.1:8001",
            "http://127.0.0.2:8001",
            "http://[::1]:8001",
        ],
    )
    def test_r10_https_and_loopback_http_accepted(self, ok_url: str) -> None:
        """R10 (L7): https:// everywhere and http:// on loopback hosts are accepted."""
        from _provision import fleet_client

        assert fleet_client.resolve_fleet_admin_url(ok_url, env={}) == ok_url.rstrip("/")

    def test_r7_unavailable_error_distinguishes_cert_unreachable_and_unsupported(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R7 (L4): FleetUnavailableError records certificate_refused, unreachable, unsupported."""
        import http.client
        import ssl

        from _provision import fleet_client

        def _cert_boom(self: Any, *_a: Any, **_kw: Any) -> None:
            raise ssl.SSLCertVerificationError("certificate has expired")

        monkeypatch.setattr(http.client.HTTPSConnection, "request", _cert_boom)
        c1 = fleet_client.FleetAdminClient("https://fleet-admin.example.invalid")
        with pytest.raises(fleet_client.FleetUnavailableError) as exc_cert:
            c1.register_station(str(uuid.uuid4()), name="Cert", group="default")
        assert exc_cert.value.reason_kind == "certificate_refused"
        assert "certificate" in str(exc_cert.value).lower()

        def _net_boom(self: Any, *_a: Any, **_kw: Any) -> None:
            raise ConnectionRefusedError("connection refused")

        monkeypatch.setattr(http.client.HTTPSConnection, "request", _net_boom)
        with pytest.raises(fleet_client.FleetUnavailableError) as exc_net:
            c1.register_station(str(uuid.uuid4()), name="Down", group="default")
        assert exc_net.value.reason_kind == "unreachable"
        assert "unreachable" in str(exc_net.value).lower()

        c2 = fleet_client.FleetAdminClient(
            "https://fleet-admin.example.invalid",
            transport=lambda *_a: (404, {}, b'{"detail":"not found"}'),
        )
        with pytest.raises(fleet_client.FleetUnavailableError) as exc_404:
            c2.register_station(str(uuid.uuid4()), name="Old", group="default")
        assert exc_404.value.reason_kind == "unsupported"
        assert "no station registration" in str(exc_404.value).lower()

    def test_pv4t_r6_non_cert_tls_error_is_not_reported_as_certificate_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R6 (L6): only SSLCertVerificationError is 'certificate refused'; other TLS is named."""
        import http.client
        import ssl

        from _provision import fleet_client

        def _wrong_version(self: Any, *_a: Any, **_kw: Any) -> None:
            raise ssl.SSLError(1, "[SSL: WRONG_VERSION_NUMBER] wrong version number")

        monkeypatch.setattr(http.client.HTTPSConnection, "request", _wrong_version)
        client = fleet_client.FleetAdminClient("https://fleet-admin.example.invalid")
        with pytest.raises(fleet_client.FleetUnavailableError) as exc_tls:
            client.register_station(str(uuid.uuid4()), name="WrongTLS", group="default")
        assert exc_tls.value.reason_kind != "certificate_refused"
        assert exc_tls.value.reason_kind == "tls_error"
        assert "certificate refused" not in str(exc_tls.value).lower()
        assert "tls" in str(exc_tls.value).lower()

    def test_l8_list_stations_follows_next_cursor_across_pages_on_real_fleet_app(
        self, real_fleet_client: TestClient
    ) -> None:
        """L8 (m13): list_stations follows next_cursor across multiple pages against real fleet."""
        from _provision import fleet_client

        client = fleet_client.FleetAdminClient(
            "https://fleet-admin.example.invalid",
            transport=_asgi_transport(real_fleet_client),
        )
        # DEFAULT_LIMIT in central/fleet is 50; registering 55 stations forces 2 pages.
        expected_ids: set[str] = set()
        for idx in range(55):
            sid = str(uuid.uuid4())
            client.register_station(sid, name=f"Paged Station {idx:03d}", group="field-north")
            expected_ids.add(sid)

        listed = client.list_stations(lifecycles=("prepared", "delivered", "reporting", "retired"))
        found_ids = {str(item["id"]) for item in listed}
        assert expected_ids.issubset(found_ids), (
            f"missing {len(expected_ids - found_ids)} stations from paginated list_stations"
        )
