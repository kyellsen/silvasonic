"""Reports: ``POST /reports``, the one operation a station calls."""

import asyncio
import json
import math
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, NoReturn

import structlog
from fastapi import APIRouter, Request, Response
from pydantic import ValidationError
from silvasonic.apikit.problems import ApiError, field_errors
from silvasonic.core.schemas.api import ProblemFieldError
from silvasonic.core.schemas.fleet import (
    FLEET_PROTOCOL_VERSION,
    MAX_REPORT_BYTES,
    MAX_REPORT_DEPTH,
    REPORT_YEARS,
    StationReport,
    supported_fleet_protocol_versions,
)
from silvasonic.fleet import models
from silvasonic.fleet.alert_bounds import filter_report_alerts
from silvasonic.fleet.deps import Now, Session, Settings, WriteSession
from silvasonic.fleet.reports import (
    MIN_REPORT_INTERVAL,
    accept_report,
    rate_limited,
    too_soon,
)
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


#: The answer to a body nested deeper than ``MAX_REPORT_DEPTH``.
NESTED_TOO_DEEPLY = f"The body is nested too deeply: {MAX_REPORT_DEPTH} levels at most."

#: A JSON string, escapes included; what lies inside one is no structure.  It
#: ends at its closing quote or at the end of the body, a lone backslash
#: included, so a match never fails and never starts over: a string that
#: does not end would otherwise be tried again from each escaped quote in
#: it, quadratic in the body (2026-12-06).  The possessive quantifiers never
#: step back.
_STRING = re.compile(rb'"(?:[^"\\]++|\\.)*+(?:"|\\?\Z)', re.DOTALL)
#: Every byte but the four that open and close an array or an object.
_NOT_BRACKETS = bytes(set(range(256)) - set(b"[]{}"))
_OPENING = frozenset(b"[{")


def nested_deeper_than(body: bytes, limit: int) -> bool:
    """Whether ``body`` nests arrays and objects deeper than ``limit``.

    Counted on the bytes, outside strings, before anything parses them: the
    document is kept as it came, fields the models drop included, and SQLite
    refuses one nested deeper than 1000 levels.  Whether the parser itself
    gives up depends on the host's stack size, which is not the server's to
    choose; on a large stack it took 100 000 levels.  Linear on every body:
    one pass over at most ``MAX_REPORT_BYTES`` to remove the strings and one
    to keep the brackets, both in C, then one over the brackets; about 2 to
    6 ms for 256 KiB.  A body that is not JSON may be counted wrongly; the
    parser refuses it next.
    """
    depth = 0
    for byte in _STRING.sub(b"", body).translate(None, _NOT_BRACKETS):
        if byte in _OPENING:
            depth += 1
            if depth > limit:
                return True
        else:
            depth -= 1
    return False


def unstorable(value: Any) -> str | None:
    """Why the server cannot store ``value``, a validated report; ``None`` if it can.

    Validation turns a JSON string such as ``"99999999999999999999"`` into an
    integer for a field that holds one, which must fit the column as well,
    and it accepts any time with an offset.  The walk keeps its own stack,
    which needs no depth of the interpreter's.
    """
    stack: list[Any] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list | tuple):
            stack.extend(item)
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


def _reject_unsupported_protocol_version(version: int, supported: frozenset[int]) -> NoReturn:
    """Log and reject a report whose protocol major version is outside ``supported``."""
    supported_sorted = sorted(supported)
    supported_text = ", ".join(str(v) for v in supported_sorted)
    logger.warning(
        "fleet.report_unsupported_protocol_version",
        protocol_version=version,
        supported=supported_sorted,
    )
    raise ApiError(
        422,
        "validation_failed",
        f"Report protocol_version {version} is not supported; "
        f"this server accepts: {supported_text}.",
        errors=[
            ProblemFieldError(
                pointer="/protocol_version",
                code="not_supported",
                detail=(
                    f"protocol_version {version} is not supported (supported: {supported_text})."
                ),
            )
        ],
    )


def _extract_raw_protocol_version(raw: Any) -> int | None:
    """Return an integer protocol version from raw JSON (an int or an integer float).

    Strings are left to the model: it reads ``"2"`` as 2, and the check after
    validation refuses that version.
    """
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and math.isfinite(raw) and raw.is_integer():
        return int(raw)
    return None


def parse_report(
    body: bytes,
    *,
    current_protocol_version: int = FLEET_PROTOCOL_VERSION,
) -> tuple[StationReport, dict[str, Any]]:
    """Validate a body as a report; return it with the document as received.

    The depth is checked on the bytes first, so the parser never descends
    into a body nested too deeply; its ``RecursionError`` stays caught as a
    second net.  The protocol major version is checked before Pydantic model
    validation so reports from unsupported protocol versions (outside ``N`` and
    ``N - 1``) are refused with an explicit ``422`` naming ``/protocol_version``.

    Raises:
        ApiError: 422 ``validation_failed``, with one entry per invalid field.
    """
    if nested_deeper_than(body, MAX_REPORT_DEPTH):
        raise ApiError(422, "validation_failed", NESTED_TOO_DEEPLY)
    try:
        document = load_json(body)
    except RecursionError as exc:
        raise ApiError(422, "validation_failed", NESTED_TOO_DEEPLY) from exc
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

    supported = supported_fleet_protocol_versions(current_protocol_version)
    raw_version = _extract_raw_protocol_version(document.get("protocol_version", 1))
    if raw_version is not None and raw_version >= 1 and raw_version not in supported:
        _reject_unsupported_protocol_version(raw_version, supported)

    try:
        report = StationReport.model_validate(document)
    except RecursionError as exc:
        raise ApiError(422, "validation_failed", NESTED_TOO_DEEPLY) from exc
    except ValidationError as exc:
        errors = [{**error, "loc": ("body", *error["loc"])} for error in exc.errors()]
        raise ApiError(
            422, "validation_failed", "The report is invalid.", errors=field_errors(errors)
        ) from exc
    if report.protocol_version not in supported:
        _reject_unsupported_protocol_version(report.protocol_version, supported)
    if (reason := unstorable(report.model_dump())) is not None:
        raise ApiError(422, "validation_failed", reason)
    return report, document


@dataclass
class _ReportLogContext:
    """Metadata collected during ``POST /reports`` for structured logging (no client address)."""

    station_id: uuid.UUID | None = None
    body_bytes: int = 0


@router.post("/reports", status_code=204, response_class=Response)
async def submit_report(
    request: Request, reader: Session, session: WriteSession, settings: Settings, now: Now
) -> Response:
    """Accept one report of the station the token speaks for.

    The token is looked up through the reader before the body is read: a
    client without a token gets its answer before the server holds any of
    its bytes (review P1).  A token whose last body began less than ten
    seconds ago, taken or refused, or whose last report is still being read,
    is refused before the body too: one token holds one connection at most
    and costs the event loop one body in ten seconds (review of 2026-12-06,
    B1).  The reader's snapshot ends before the body is read, and the
    report is validated before the first statement of the write session:
    the write lock is taken for a known token's valid report only, never
    while the server waits for a client or for a stranger.

    Every refusal closes the connection: a refused client keeps nothing it
    could go on feeding.
    """
    ctx = _ReportLogContext()
    try:
        return await _submit(request, reader, session, settings, now, ctx)
    except ApiError as exc:
        exc.headers.setdefault("Connection", "close")
        logger.info(
            "fleet.report_refused",
            station_id=str(ctx.station_id) if ctx.station_id is not None else None,
            status=exc.status,
            code=exc.code,
            bytes=ctx.body_bytes,
        )
        raise


async def _submit(
    request: Request,
    reader: Session,
    session: WriteSession,
    settings: Settings,
    now: Now,
    ctx: _ReportLogContext,
) -> Response:
    secret = bearer_secret(request)
    found = await find_token(reader, secret)
    # Read the id, station_id and last use before the rollback, which expires the row.
    token_id, token_station_id, last_used_at = (
        (found.id, found.station_id, found.last_used_at)
        if found is not None
        else (None, None, None)
    )
    await reader.rollback()
    ctx.station_id = token_station_id
    if token_id is None:
        raise unauthenticated()
    if (refusal := too_soon(last_used_at, now)) is not None:
        raise refusal
    # The last body read counts too, taken or refused: validation of a
    # refused one may cost the event loop as much as a taken one.  Timed on
    # the monotonic clock and after the lookup, so neither a wall clock
    # stepped back nor requests whose lookups finish out of order let a
    # second body through.
    attempts: dict[uuid.UUID, float] = request.app.state.report_attempts
    started = request.app.state.monotonic()
    interval_s = MIN_REPORT_INTERVAL.total_seconds()
    if (last_s := attempts.get(token_id)) is not None and started - last_s < interval_s:
        raise rate_limited(interval_s - (started - last_s))
    uploads: set[uuid.UUID] = request.app.state.uploads
    if token_id in uploads:
        raise ApiError(
            429,
            "rate_limited",
            "This token is sending a report already.",
            headers={"Retry-After": str(math.ceil(READ_TIMEOUT_S))},
        )
    uploads.add(token_id)
    attempts[token_id] = started
    try:
        body = await read_capped(request, MAX_REPORT_BYTES)
        ctx.body_bytes = len(body)
        report, document = parse_report(body)
        ctx.station_id = report.station.id
        document, dropped_reasons = filter_report_alerts(report, document)
        category_dropped_reasons: list[str] = []
        # The same token under the lock: it may have been revoked in between.
        token = await session.get(models.Token, token_id)
        if token is None:
            raise unauthenticated()
        accepted = await accept_report(
            session,
            token,
            report,
            document,
            now=now,
            stalled_after=settings.stalled_after,
            dropped_category_reasons=category_dropped_reasons,
        )
        await session.commit()
    finally:
        uploads.discard(token_id)
    logger.info(
        "fleet.report_accepted",
        station_id=str(report.station.id),
        report_id=str(report.id),
        status=204,
        bytes=ctx.body_bytes,
        duplicate=not accepted,
    )
    if accepted:
        if dropped_reasons:
            request.app.state.alert_drops.record(
                report.station.id, dropped_reasons, monotonic_now=started
            )
        if category_dropped_reasons:
            request.app.state.category_drops.record(
                report.station.id, category_dropped_reasons, monotonic_now=started
            )
        # The report may end a silence or a stall: judge now, not in half a minute.
        request.app.state.watch.wake()
    return Response(status_code=204)
