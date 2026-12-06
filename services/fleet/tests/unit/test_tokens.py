"""Station tokens: their form, and that only a hash is kept (ADR-0047 §2.3)."""

import hashlib

import pytest
from fastapi import Request
from silvasonic.apikit.problems import ApiError
from silvasonic.core.schemas.fleet import STATION_TOKEN_PREFIX
from silvasonic.fleet.routes.reports import bearer_secret, parse_report
from silvasonic.fleet.settings import FleetServerSettings
from silvasonic.fleet.tokens import hash_secret, new_secret, prefix_of


def _request(authorization: str | None) -> Request:
    headers = [] if authorization is None else [(b"authorization", authorization.encode())]
    return Request({"type": "http", "headers": headers})


@pytest.mark.unit
class TestTokenSecret:
    def test_a_secret_is_the_prefix_and_32_random_bytes(self) -> None:
        secret = new_secret()
        assert secret.startswith(STATION_TOKEN_PREFIX)
        # 32 bytes are 43 characters of URL-safe base64 without padding
        assert len(secret) == len(STATION_TOKEN_PREFIX) + 43

    def test_two_secrets_differ(self) -> None:
        assert new_secret() != new_secret()

    def test_the_stored_form_is_a_sha256_hash(self) -> None:
        secret = new_secret()
        assert hash_secret(secret) == hashlib.sha256(secret.encode()).hexdigest()
        assert secret not in hash_secret(secret)

    def test_the_prefix_recognises_a_secret_without_revealing_it(self) -> None:
        secret = new_secret()
        assert prefix_of(secret) == secret[:8]
        assert prefix_of(secret).startswith(STATION_TOKEN_PREFIX)


@pytest.mark.unit
class TestBearerSecret:
    def test_the_secret_is_taken_from_the_header(self) -> None:
        assert bearer_secret(_request("Bearer sft_abc")) == "sft_abc"
        assert bearer_secret(_request("bearer  sft_abc ")) == "sft_abc"

    @pytest.mark.parametrize(
        "header", [None, "", "Bearer", "Bearer ", "Basic dXNlcjpwYXNz", "sft_abc"]
    )
    def test_anything_else_is_unauthenticated(self, header: str | None) -> None:
        with pytest.raises(ApiError) as refused:
            bearer_secret(_request(header))
        assert refused.value.status == 401
        assert refused.value.code == "unauthenticated"
        assert refused.value.headers == {"WWW-Authenticate": "Bearer"}


@pytest.mark.unit
class TestParseReport:
    @pytest.mark.parametrize("body", [b"", b"not json", b"[1, 2]", b'"text"'])
    def test_a_body_that_is_no_json_object_is_refused(self, body: bytes) -> None:
        with pytest.raises(ApiError) as refused:
            parse_report(body)
        assert (refused.value.status, refused.value.code) == (422, "validation_failed")

    def test_an_invalid_field_is_named_by_its_pointer(self) -> None:
        with pytest.raises(ApiError) as refused:
            parse_report(b'{"id": "not-a-uuid"}')
        pointers = {error.pointer for error in refused.value.errors}
        assert {"/id", "/sent_at", "/station", "/dropped_count"} <= pointers
        codes = {error.pointer: error.code for error in refused.value.errors}
        assert codes["/id"] == "invalid_format"
        assert codes["/station"] == "required"


@pytest.mark.unit
class TestSettings:
    def test_the_defaults_are_the_recommendations_of_the_adr(self) -> None:
        settings = FleetServerSettings()
        assert settings.SILENT_AFTER_S == 900
        assert settings.STALLED_AFTER_S == 900
        assert settings.HISTORY_DAYS == 90
        assert settings.NOTIFY_URLS == ""
        assert settings.LANGUAGE == "en"

    def test_every_variable_has_the_servers_prefix(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SILVASONIC_FLEET_SERVER_SILENT_AFTER_S", "120")
        monkeypatch.setenv("SILVASONIC_FLEET_SERVER_HISTORY_DAYS", "30")
        settings = FleetServerSettings()
        assert settings.silent_after.total_seconds() == 120
        assert settings.HISTORY_DAYS == 30

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("SILENT_AFTER_S", "0"),
            ("STALLED_AFTER_S", "-1"),
            ("HISTORY_DAYS", "0"),
            ("LANGUAGE", "fr"),
        ],
    )
    def test_a_value_that_makes_no_sense_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, name: str, value: str
    ) -> None:
        monkeypatch.setenv(f"SILVASONIC_FLEET_SERVER_{name}", value)
        with pytest.raises(ValueError, match=name):
            FleetServerSettings()
