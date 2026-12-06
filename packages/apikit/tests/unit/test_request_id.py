"""Unit tests for the request ID a response carries."""

import uuid

import pytest
from silvasonic.apikit.request_id import HEADER, request_id_from
from starlette.datastructures import Headers


@pytest.mark.unit
class TestRequestId:
    """``X-Request-Id`` is the client's when safe, else a new one."""

    def test_keeps_a_safe_client_id(self) -> None:
        """A short token of safe characters is passed through."""
        assert request_id_from(Headers({HEADER: "abc-123.x:y_z"})) == "abc-123.x:y_z"

    @pytest.mark.parametrize("supplied", ["", "a b", "x" * 129, "evil\r\nSet-Cookie: 1", "ä"])
    def test_replaces_an_unsafe_id(self, supplied: str) -> None:
        """Anything else is replaced by a UUIDv7."""
        generated = request_id_from(Headers({HEADER: supplied}))
        assert uuid.UUID(generated).version == 7

    def test_generates_one_when_absent(self) -> None:
        """Without a header the API makes one."""
        assert uuid.UUID(request_id_from(Headers({}))).version == 7
