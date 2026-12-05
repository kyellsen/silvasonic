"""Reports: ``POST /reports``, the one operation a station calls."""

import json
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
        document = json.loads(body)
    except ValueError as exc:
        raise ApiError(422, "validation_failed", "The body is not JSON.") from exc
    if not isinstance(document, dict):
        raise ApiError(422, "validation_failed", "The body is not a JSON object.")
    try:
        return StationReport.model_validate(document), document
    except ValidationError as exc:
        errors = [{**error, "loc": ("body", *error["loc"])} for error in exc.errors()]
        raise ApiError(
            422, "validation_failed", "The report is invalid.", errors=field_errors(errors)
        ) from exc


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
