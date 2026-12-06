"""Unit tests for the error mapping: every error is an RFC 9457 problem document."""

import json
from collections.abc import AsyncIterator
from datetime import date
from typing import Annotated, Any

import httpx
import pytest
from fastapi import FastAPI, Query
from pydantic import BaseModel, TypeAdapter, ValidationError
from silvasonic.apikit.problems import (
    PROBLEM_MEDIA_TYPE,
    PROBLEM_TYPE_BASE,
    ApiError,
    field_error_code,
    field_errors,
    invalid_parameter,
    not_found,
    pointer,
    register_problem_handlers,
)
from silvasonic.apikit.request_id import HEADER, RequestIdMiddleware
from sqlalchemy.exc import OperationalError


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)
    register_problem_handlers(app)

    @app.get("/items")
    async def items(limit: Annotated[int, Query(ge=1, le=500)] = 50) -> dict[str, int]:
        return {"limit": limit}

    @app.get("/missing")
    async def missing() -> None:
        raise not_found("thing", "x")

    @app.get("/locked")
    async def locked() -> None:
        raise OperationalError("SELECT 1", {}, Exception("database is locked"))

    @app.get("/broken")
    async def broken() -> None:
        raise RuntimeError("secret detail that must not leak")

    return app


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=_app(), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


class _Window(BaseModel):
    start: str


@pytest.mark.unit
class TestMapping:
    """Pure helpers of the mapping."""

    @pytest.mark.parametrize(
        ("error_type", "code"),
        [
            ("missing", "required"),
            ("greater_than_equal", "out_of_range"),
            ("less_than_equal", "out_of_range"),
            ("literal_error", "not_allowed"),
            ("uuid_parsing", "invalid_format"),
            ("timezone_aware", "invalid_format"),
            ("int_parsing", "invalid_type"),
            ("string_pattern_mismatch", "invalid_format"),
            ("date_parsing", "invalid_format"),
            ("date_from_datetime_parsing", "invalid_format"),
            ("date_from_datetime_inexact", "invalid_format"),
            ("date_type", "invalid_format"),
            ("time_parsing", "invalid_format"),
            ("string_type", "invalid_type"),
            ("list_type", "invalid_type"),
            ("dict_type", "invalid_type"),
            ("model_type", "invalid_type"),
            ("model_attributes_type", "invalid_type"),
            ("something_new", "invalid"),
        ],
    )
    def test_field_error_code(self, error_type: str, code: str) -> None:
        """Each pydantic error type maps to a stable per-field code."""
        assert field_error_code(error_type) == code

    @pytest.mark.parametrize(
        ("annotation", "value", "code"),
        [
            (date, "tomorrow", "invalid_format"),
            (date, "2027-02-30", "invalid_format"),
            (date, 3.5, "invalid_format"),
            (str, 7, "invalid_type"),
            (list[str], "mic", "invalid_type"),
            (dict[str, int], [1], "invalid_type"),
            (_Window, "always", "invalid_type"),
        ],
        ids=[
            "word-date",
            "no-such-day",
            "number-date",
            "number-string",
            "string-list",
            "list-object",
            "string-model",
        ],
    )
    def test_pydantic_errors_map(self, annotation: Any, value: Any, code: str) -> None:
        """The error types pydantic raises for a date or a value of another kind are mapped."""
        with pytest.raises(ValidationError) as caught:
            TypeAdapter(annotation).validate_json(json.dumps(value), strict=True)
        assert field_error_code(caught.value.errors()[0]["type"]) == code

    @pytest.mark.parametrize(
        ("location", "expected"),
        [
            (("query", "limit"), "limit"),
            (("path", "recording_id"), "recording_id"),
            (("header", "accept-language"), "accept-language"),
            (("body", "review", "note"), "/review/note"),
            (("body", "a/b", "c~d"), "/a~1b/c~0d"),
            (("query",), "query"),
            ((), ""),
        ],
    )
    def test_pointer(self, location: tuple[str, ...], expected: str) -> None:
        """A parameter is named, a body field is a JSON Pointer (RFC 6901)."""
        assert pointer(location) == expected

    def test_field_errors(self) -> None:
        """FastAPI's error list becomes the contract's ``errors``."""
        errors = field_errors(
            [{"loc": ("query", "limit"), "type": "less_than_equal", "msg": "too big"}]
        )
        assert [error.model_dump() for error in errors] == [
            {"pointer": "limit", "code": "out_of_range", "detail": "too big"}
        ]

    def test_invalid_parameter(self) -> None:
        """A route's own parameter check is a 422 with one field error."""
        problem = invalid_parameter("cursor", "invalid_cursor", "bad")
        assert (problem.status, problem.code) == (422, "validation_failed")
        assert problem.errors[0].pointer == "cursor"

    def test_api_problem_without_detail(self) -> None:
        """An ApiError without detail still has a message."""
        problem = ApiError(500, "internal_error")
        assert str(problem) == "internal_error"
        assert problem.headers == {}


@pytest.mark.unit
class TestHandlers:
    """Every error leaves the app as a problem document with a request ID."""

    async def test_validation_error(self, client: httpx.AsyncClient) -> None:
        """An invalid parameter answers 422 ``validation_failed`` naming the parameter."""
        response = await client.get("/items", params={"limit": 0})
        assert response.status_code == 422
        assert response.headers["content-type"] == PROBLEM_MEDIA_TYPE
        body = response.json()
        assert body["type"] == PROBLEM_TYPE_BASE + "validation_failed"
        assert body["title"] == "Unprocessable Content"
        assert body["code"] == "validation_failed"
        assert body["instance"] == "/items"
        assert body["request_id"] == response.headers[HEADER]
        assert body["errors"] == [
            {"pointer": "limit", "code": "out_of_range", "detail": body["errors"][0]["detail"]}
        ]

    async def test_not_found(self, client: httpx.AsyncClient) -> None:
        """A missing resource answers 404 ``not_found``; no ``errors`` key."""
        response = await client.get("/missing")
        assert response.status_code == 404
        body = response.json()
        assert body["code"] == "not_found"
        assert "errors" not in body

    async def test_unknown_route(self, client: httpx.AsyncClient) -> None:
        """A path nobody serves is a 404 problem too."""
        response = await client.get("/nowhere")
        assert response.status_code == 404
        assert response.json()["code"] == "not_found"

    async def test_wrong_method(self, client: httpx.AsyncClient) -> None:
        """A method the path does not accept is 405 ``method_not_allowed``."""
        response = await client.delete("/items")
        assert response.status_code == 405
        assert response.json()["code"] == "method_not_allowed"
        assert "GET" in response.headers["allow"]

    async def test_database_unavailable(self, client: httpx.AsyncClient) -> None:
        """A locked or missing database is 503 with ``Retry-After``."""
        response = await client.get("/locked")
        assert response.status_code == 503
        assert response.json()["code"] == "database_unavailable"
        assert response.headers["retry-after"] == "5"

    async def test_internal_error_does_not_leak(self, client: httpx.AsyncClient) -> None:
        """Any other exception is 500 ``internal_error`` without its message."""
        response = await client.get("/broken", headers={HEADER: "trace-1"})
        assert response.status_code == 500
        body = response.json()
        assert body["code"] == "internal_error"
        assert "secret" not in response.text
        assert body["request_id"] == "trace-1"
        assert response.headers[HEADER] == "trace-1"
