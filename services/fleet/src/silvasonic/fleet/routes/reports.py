"""Reports: ``POST /reports``, the one operation a station calls."""

import asyncio
import json
import math
from datetime import UTC, datetime
from typing import Any

import structlog
from fastapi import APIRouter, Request, Response
from pydantic import ValidationError
from silvasonic.api.problems import ApiError, field_errors
from silvasonic.core.schemas.fleet import (
    MAX_REPORT_BYTES,
    MAX_REPORT_DEPTH,
    REPORT_YEARS,
    StationReport,
)
from silvasonic.fleet import models
from silvasonic.fleet.deps import Now, Session, Settings, WriteSession
from silvasonic.fleet.reports import accept_report
from silvasonic.fleet.tokens import find_token

logger = structlog.get_logger()

router = APIRouter(tags=["Reports"])

_BEARER = "bearer "

#: The integers SQLite stores: a larger one fails when it is bound to a column.
INT64_MIN, INT64_MAX = -(2**63), 2**63 - 1

#: The times a report may hold (review P2): ``REPORT_YEARS`` as times.
EARLIEST, LATEST = (datetime(year, 1, 1, tzinfo=UTC) for year in REPORT_YEARS)

#: Seconds a client has to send the body of a report once its token is known.
READ_TIMEOUT_S = 15.0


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


def unstorable(value: Any) -> str | None:
    """Why the server cannot store ``value``, a validated report; ``None`` if it can.

    Validation turns a JSON string such as ``"99999999999999999999"`` into an
    integer for a field that holds one, which must fit the column as well,
    and it accepts any time with an offset.  SQLite refuses a document
    nested deeper than 1000 levels, and parser and validation take one far
    deeper, so the depth is bounded here.  The walk keeps its own stack: a
    document nested deeply enough would end a recursive one.
    """
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict | list | tuple) and depth > MAX_REPORT_DEPTH:
            return f"A report may be nested {MAX_REPORT_DEPTH} levels deep at most."
        if isinstance(item, dict):
            stack.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list | tuple):
            stack.extend((child, depth + 1) for child in item)
        elif isinstance(item, bool):
            continue
        elif isinstance(item, int) and not INT64_MIN <= item <= INT64_MAX:
            return "Integers must fit 64 bits."
        elif isinstance(item, datetime) and not EARLIEST <= item < LATEST:
            return "Times must lie between 1970 and 2200."
    return None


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


async def read_capped(request: Request, limit: int, *, timeout_s: float | None = None) -> bytes:
    """Read the request body, giving up as soon as it exceeds ``limit`` bytes.

    A client that sends slowly holds a connection and the body read so far;
    it gets ``timeout_s`` seconds for the whole body, :data:`READ_TIMEOUT_S`
    unless given (review P1).

    Raises:
        ApiError: 413 ``payload_too_large``; 408 ``request_timeout``.
    """
    if timeout_s is None:
        timeout_s = READ_TIMEOUT_S
    try:
        async with asyncio.timeout(timeout_s):
            return await _read_capped(request, limit)
    except TimeoutError as exc:
        raise ApiError(
            408, "request_timeout", f"A report must arrive within {timeout_s:g} seconds."
        ) from exc


async def _read_capped(request: Request, limit: int) -> bytes:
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
    except RecursionError as exc:
        raise ApiError(422, "validation_failed", "The body is nested too deeply.") from exc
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
    except RecursionError as exc:
        raise ApiError(422, "validation_failed", "The body is nested too deeply.") from exc
    except ValidationError as exc:
        errors = [{**error, "loc": ("body", *error["loc"])} for error in exc.errors()]
        raise ApiError(
            422, "validation_failed", "The report is invalid.", errors=field_errors(errors)
        ) from exc
    if (reason := unstorable(report.model_dump())) is not None:
        raise ApiError(422, "validation_failed", reason)
    return report, document


@router.post("/reports", status_code=204, response_class=Response)
async def submit_report(
    request: Request, reader: Session, session: WriteSession, settings: Settings, now: Now
) -> Response:
    """Accept one report of the station the token speaks for.

    The token is looked up through the reader before the body is read: a
    client without a token gets its answer before the server holds any of
    its bytes (review P1).  The reader's snapshot ends before the body is
    read, and the report is validated before the first statement of the
    write session: the write lock is taken for a known token's valid report
    only, never while the server waits for a client or for a stranger.
    """
    secret = bearer_secret(request)
    found = await find_token(reader, secret)
    # Read the id before the rollback, which expires the row.
    token_id = found.id if found is not None else None
    await reader.rollback()
    if token_id is None:
        raise unauthenticated()
    body = await read_capped(request, MAX_REPORT_BYTES)
    report, document = parse_report(body)
    # The same token under the lock: it may have been revoked in between.
    token = await session.get(models.Token, token_id)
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
