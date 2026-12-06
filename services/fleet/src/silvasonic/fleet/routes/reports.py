"""Reports: ``POST /reports``, the one operation a station calls."""

import json
import math
from typing import Any

import structlog
from fastapi import APIRouter, Request, Response
from pydantic import ValidationError
from silvasonic.api.problems import ApiError, field_errors
from silvasonic.core.schemas.fleet import StationReport
from silvasonic.fleet import models
from silvasonic.fleet.deps import Now, Session, Settings, WriteSession
from silvasonic.fleet.reports import MAX_REPORT_BYTES, accept_report
from silvasonic.fleet.tokens import find_token

logger = structlog.get_logger()

router = APIRouter(tags=["Reports"])

_BEARER = "bearer "

#: The integers SQLite stores: a larger one fails when it is bound to a column.
INT64_MIN, INT64_MAX = -(2**63), 2**63 - 1


class NumberError(ValueError):
    """A number in the body that the server cannot store."""


def _quoted(text: str) -> str:
    """The number as the problem quotes it: the client's text, cut short."""
    return text if len(text) <= 24 else text[:20] + "..."


def _refuse_constant(name: str) -> float:
    raise NumberError(f"{name} is not a number JSON allows")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise NumberError(f"{_quoted(text)} is too large for a number")
    return value


def _int64(text: str) -> int:
    value = int(text)
    if not INT64_MIN <= value <= INT64_MAX:
        raise NumberError(f"{_quoted(text)} does not fit 64 bits")
    return value


def _outside_int64(value: Any) -> bool:
    """Whether ``value`` holds an integer beyond 64 bits, at any depth."""
    if isinstance(value, dict):
        return any(_outside_int64(item) for item in value.values())
    if isinstance(value, list | tuple):
        return any(_outside_int64(item) for item in value)
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and not INT64_MIN <= value <= INT64_MAX
    )


def load_json(body: bytes) -> Any:
    """Parse ``body`` as JSON with numbers the server can store (review finding 8).

    ``NaN`` and ``Infinity``, which Python's parser accepts and JSON does not,
    a decimal that overflows to infinity, and an integer beyond 64 bits are
    refused here, before validation: stored, the first ones make the
    document invalid JSON, and the last fails when it is bound to a column.
    Either was an answer ``500`` for every report of that station.

    Raises:
        NumberError: For such a number.
        ValueError: If the body is not JSON.
    """
    return json.loads(
        body, parse_constant=_refuse_constant, parse_float=_finite_float, parse_int=_int64
    )


def unauthenticated() -> ApiError:
    """The answer to a missing, unknown or revoked token: always the same."""
    return ApiError(
        401,
        "unauthenticated",
        "A valid station token is required.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def bearer_secret(request: Request) -> str:
    """The secret of ``Authorization: Bearer …``.

    Raises:
        ApiError: 401 if the header is missing or of another scheme.
    """
    header = request.headers.get("authorization", "")
    if not header.lower().startswith(_BEARER) or not header[len(_BEARER) :].strip():
        raise unauthenticated()
    return header[len(_BEARER) :].strip()


async def read_capped(request: Request, limit: int) -> bytes:
    """Read the request body, giving up as soon as it exceeds ``limit`` bytes.

    Raises:
        ApiError: 413 ``payload_too_large``.
    """
    too_large = ApiError(413, "payload_too_large", f"A report may be {limit // 1024} KB at most.")
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise too_large
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise too_large
    return bytes(body)


def parse_report(body: bytes) -> tuple[StationReport, dict[str, Any]]:
    """Validate a body as a report; return it with the document as received.

    Raises:
        ApiError: 422 ``validation_failed``, with one entry per invalid field.
    """
    try:
        document = load_json(body)
    except NumberError as exc:
        raise ApiError(
            422,
            "validation_failed",
            f"Numbers must be finite and integers fit 64 bits: {exc}.",
        ) from exc
    except ValueError as exc:
        raise ApiError(422, "validation_failed", "The body is not JSON.") from exc
    if not isinstance(document, dict):
        raise ApiError(422, "validation_failed", "The body is not a JSON object.")
    try:
        report = StationReport.model_validate(document)
    except ValidationError as exc:
        errors = [{**error, "loc": ("body", *error["loc"])} for error in exc.errors()]
        raise ApiError(
            422, "validation_failed", "The report is invalid.", errors=field_errors(errors)
        ) from exc
    # Validation turns a decimal such as 1e30 into an integer for a field that
    # holds one; that integer must fit the column as well.
    if _outside_int64(report.model_dump()):
        raise ApiError(422, "validation_failed", "Integers must fit 64 bits.")
    return report, document


@router.post("/reports", status_code=204, response_class=Response)
async def submit_report(
    request: Request, reader: Session, session: WriteSession, settings: Settings, now: Now
) -> Response:
    """Accept one report of the station the token speaks for.

    The header is checked, the body read, the token looked up through the
    reader and the report validated before the first statement of the
    write session: the write lock is taken for a known token's valid report
    only, never while the server waits for a client or for a stranger.
    """
    secret = bearer_secret(request)
    body = await read_capped(request, MAX_REPORT_BYTES)
    found = await find_token(reader, secret)
    if found is None:
        raise unauthenticated()
    report, document = parse_report(body)
    # The same token under the lock: it may have been revoked in between.
    token = await session.get(models.Token, found.id)
    if token is None:
        raise unauthenticated()
    accepted = await accept_report(
        session, token, report, document, now=now, stalled_after=settings.stalled_after
    )
    await session.commit()
    if accepted:
        logger.debug("fleet.report_accepted", station_id=report.station.id, report_id=report.id)
        # The report may end a silence or a stall: judge now, not in half a minute.
        request.app.state.watch.wake()
    return Response(status_code=204)
