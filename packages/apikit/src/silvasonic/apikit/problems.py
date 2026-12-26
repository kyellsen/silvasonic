"""Errors as RFC 9457 problem documents with a stable ``code``.

Every error the API answers has the shape of ``Problem`` in the contract:
``type``, ``title``, ``status`` and ``code``, plus ``detail``, ``instance``,
``request_id`` and, for an invalid request, one ``errors`` entry per field.
Route code raises :class:`ApiError`; :func:`register_problem_handlers`
turns it, FastAPI's validation errors, unknown routes, an unreachable
database, a database at another schema version and any other exception
into such a document.
"""

from collections.abc import Mapping, Sequence
from http import HTTPStatus
from typing import Any

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from silvasonic.core.database.schema import SchemaVersionError
from silvasonic.core.schemas.api import Problem, ProblemFieldError
from sqlalchemy.exc import OperationalError
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = structlog.get_logger()

#: Media type of a problem document (RFC 9457).
PROBLEM_MEDIA_TYPE = "application/problem+json"

#: ``type`` is this base plus the code, as in the contract's example.
PROBLEM_TYPE_BASE = "https://docs.silvasonic.de/api/problems#"

#: Seconds a client waits before it retries a request the database could not serve.
RETRY_AFTER_S = 5

# FastAPI / pydantic error type -> the contract's per-field code.
_FIELD_ERROR_CODES: Mapping[str, str] = {
    "missing": "required",
    "greater_than": "out_of_range",
    "greater_than_equal": "out_of_range",
    "less_than": "out_of_range",
    "less_than_equal": "out_of_range",
    "literal_error": "not_allowed",
    "enum": "not_allowed",
    "int_parsing": "invalid_type",
    "int_type": "invalid_type",
    "int_from_float": "invalid_type",
    "float_parsing": "invalid_type",
    "float_type": "invalid_type",
    "finite_number": "invalid_type",
    "bool_parsing": "invalid_type",
    "bool_type": "invalid_type",
    # A JSON value of another kind than the field's: a number for a string,
    # a string for a list or an object.
    "string_type": "invalid_type",
    "list_type": "invalid_type",
    "dict_type": "invalid_type",
    "model_type": "invalid_type",
    "model_attributes_type": "invalid_type",
    "uuid_parsing": "invalid_format",
    "uuid_type": "invalid_format",
    "datetime_parsing": "invalid_format",
    "datetime_from_date_parsing": "invalid_format",
    "datetime_type": "invalid_format",
    "date_parsing": "invalid_format",
    "date_from_datetime_parsing": "invalid_format",
    "date_from_datetime_inexact": "invalid_format",
    "date_type": "invalid_format",
    "time_parsing": "invalid_format",
    "time_type": "invalid_format",
    "timezone_aware": "invalid_format",
    "string_pattern_mismatch": "invalid_format",
    "string_too_long": "too_long",
    "string_too_short": "too_short",
    "unknown_timezone": "unknown_timezone",
    "hidden_character": "invalid_format",
}

# HTTP status -> problem code for errors Starlette raises itself.
_STATUS_CODES: Mapping[int, str] = {
    404: "not_found",
    405: "method_not_allowed",
}


class ApiError(Exception):
    """An error the API answers with a problem document."""

    def __init__(
        self,
        status: int,
        code: str,
        detail: str | None = None,
        *,
        errors: Sequence[ProblemFieldError] = (),
        headers: Mapping[str, str] | None = None,
        analyzer: str | None = None,
        model_ids: Sequence[str] | None = None,
    ) -> None:
        """Describe the problem; ``title`` is the status phrase."""
        super().__init__(detail or code)
        self.status = status
        self.code = code
        self.detail = detail
        self.errors = list(errors)
        self.headers = dict(headers or {})
        self.analyzer = analyzer
        self.model_ids = list(model_ids) if model_ids is not None else None


def module_unavailable() -> ApiError:
    """The contract names the operation, but this station lacks the feature (404)."""
    return ApiError(404, "module_unavailable", "This station does not offer this operation (yet).")


def not_found(resource: str, identifier: object) -> ApiError:
    """The resource ``resource`` with ``identifier`` does not exist (404)."""
    return ApiError(404, "not_found", f"No {resource} with id {identifier}.")


def invalid_parameter(
    name: str,
    code: str,
    detail: str,
    *,
    analyzer: str | None = None,
    model_ids: Sequence[str] | None = None,
) -> ApiError:
    """One request parameter is invalid (422, ``validation_failed``)."""
    return ApiError(
        422,
        "validation_failed",
        "The request has an invalid parameter.",
        errors=[ProblemFieldError(pointer=name, code=code, detail=detail)],
        analyzer=analyzer,
        model_ids=model_ids,
    )


def field_error_code(error_type: str) -> str:
    """Map a FastAPI / pydantic error type to the contract's per-field code."""
    return _FIELD_ERROR_CODES.get(error_type, "invalid")


def pointer(location: Sequence[str | int]) -> str:
    """Name the invalid field: a parameter by its name, the body by a JSON Pointer.

    FastAPI locates an error as ``("query", "limit")`` or
    ``("body", "review", "note")``.  The body as a whole is ``""``, the
    root in JSON Pointer (RFC 6901); ``"/"`` would name a key ``""``.
    """
    if not location:
        return ""
    source, *path = location
    if source == "body":
        return "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in path)
    return ".".join(str(part) for part in path) or str(source)


def field_errors(errors: Sequence[Mapping[str, Any]]) -> list[ProblemFieldError]:
    """Translate FastAPI's validation errors into the contract's ``errors``."""
    return [
        ProblemFieldError(
            pointer=pointer(tuple(error.get("loc", ()))),
            code=field_error_code(str(error.get("type", ""))),
            detail=str(error.get("msg", "")) or None,
        )
        for error in errors
    ]


def problem_document(request: Request, problem: ApiError, instance: str | None = None) -> Problem:
    """The problem document of ``problem`` for ``request``, with its request ID.

    ``instance`` names the resource the problem is about; the request's path
    by default.
    """
    return Problem(
        type=PROBLEM_TYPE_BASE + problem.code,
        title=HTTPStatus(problem.status).phrase,
        status=problem.status,
        code=problem.code,
        detail=problem.detail,
        instance=instance or request.url.path,
        request_id=getattr(request.state, "request_id", None),
        errors=problem.errors or None,
        analyzer=problem.analyzer,
        model_ids=problem.model_ids,
    )


def problem_response(request: Request, problem: ApiError) -> JSONResponse:
    """Render ``problem`` for ``request``, with its request ID."""
    document = problem_document(request, problem)
    headers = dict(problem.headers)
    if document.request_id is not None:
        headers["X-Request-Id"] = document.request_id
    return JSONResponse(
        document.model_dump(mode="json", exclude_none=True),
        status_code=problem.status,
        headers=headers,
        media_type=PROBLEM_MEDIA_TYPE,
    )


async def _api_problem(request: Request, exc: ApiError) -> JSONResponse:
    return problem_response(request, exc)


async def _validation_failed(request: Request, exc: RequestValidationError) -> JSONResponse:
    problem = ApiError(
        422,
        "validation_failed",
        "The request has an invalid parameter.",
        errors=field_errors(exc.errors()),
    )
    return problem_response(request, problem)


async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    reserved = getattr(request.app.state, "reserved", None)
    if (
        exc.status_code in (404, 405)
        and reserved is not None
        and reserved.reserves(request.method, request.url.path)
    ):
        # Named by the contract, but a feature this station lacks.
        return problem_response(request, module_unavailable())
    code = _STATUS_CODES.get(exc.status_code, "http_error")
    detail = exc.detail if isinstance(exc.detail, str) else None
    return problem_response(request, ApiError(exc.status_code, code, detail, headers=exc.headers))


async def _database_unavailable(request: Request, exc: OperationalError) -> JSONResponse:
    # A locked or missing database is a transient outage (ADR-0030): the client
    # retries, recording is not affected.
    logger.warning("api.database_unavailable", path=request.url.path, error=str(exc))
    problem = ApiError(
        503,
        "database_unavailable",
        "The station database cannot be read right now.",
        headers={"Retry-After": str(RETRY_AFTER_S)},
    )
    return problem_response(request, problem)


async def _schema_refused(request: Request, exc: SchemaVersionError) -> JSONResponse:
    # The session has logged the refusal and reported it as a health
    # condition; the API stays up and says why it cannot answer.  No
    # Retry-After: only a migration or a matching image ends it.
    problem = ApiError(
        503,
        "database_schema_mismatch",
        f"The station database is at schema version {exc.found}; "
        f"this API reads version {exc.expected}.",
    )
    return problem_response(request, problem)


async def _internal_error(request: Request, exc: Exception) -> JSONResponse:
    logger.error("api.internal_error", path=request.url.path, error=str(exc), exc_info=exc)
    return problem_response(request, ApiError(500, "internal_error"))


def register_problem_handlers(app: FastAPI) -> None:
    """Answer every error of ``app`` with a problem document."""
    app.exception_handler(ApiError)(_api_problem)
    app.exception_handler(RequestValidationError)(_validation_failed)
    app.exception_handler(StarletteHTTPException)(_http_error)
    app.exception_handler(OperationalError)(_database_unavailable)
    app.exception_handler(SchemaVersionError)(_schema_refused)
    # Starlette answers this one in its outermost middleware, then re-raises
    # the exception so that the server logs it.
    app.exception_handler(Exception)(_internal_error)
