"""Framed JSON wire protocol for the Silvasonic Network Helper (ADR-0048).

Decodes incoming request lines with :mod:`silvasonic.core.schemas.network`,
dispatches to :class:`~silvasonic.network_helper.service.NetworkHelperService`,
and encodes responses matching the golden fixtures in
``contracts/network-helper/messages/``.

Passwords are never logged and never echoed in errors or results.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any, Final, get_args

import structlog
from pydantic import ValidationError
from silvasonic.core.schemas import network
from silvasonic.network_helper.backend import HelperDomainError
from silvasonic.network_helper.service import NetworkHelperService

log = structlog.get_logger()

_OPERATIONS: Final[frozenset[str]] = frozenset(get_args(network.Operation))
#: Maximum number of per-field validation errors returned in ``error.errors``.
MAX_FIELD_ERRORS: Final[int] = 20
_UUID_RE: Final = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

#: Maps Pydantic validation error types to the contract's field error codes.
_PYDANTIC_CODE_MAP: Final[dict[str, str]] = {
    "missing": "required",
    "string_too_short": "too_short",
    "string_too_long": "too_long",
    "greater_than_equal": "out_of_range",
    "less_than_equal": "out_of_range",
    "greater_than": "out_of_range",
    "less_than": "out_of_range",
    "extra_forbidden": "not_allowed",
    "null_not_allowed": "not_allowed",
    "bool_type": "invalid_type",
    "int_type": "invalid_type",
    "string_type": "invalid_type",
    "dict_type": "invalid_type",
    "list_type": "invalid_type",
    "string_pattern_mismatch": "invalid_format",
    "uuid_parsing": "invalid_format",
    "wifi_password": "invalid_format",
}


def unreadable_response() -> network.HelperResponse:
    """Response for a request without a readable JSON object or canonical UUID ``id``."""
    return network.HelperResponse(
        v=network.PROTOCOL_VERSION,
        id=None,
        ok=False,
        error=network.HelperError(
            code="invalid",
            detail="The request is not a JSON object with an id",
        ),
    )


def _error_response(
    request_id: uuid.UUID | None,
    *,
    code: str,
    detail: str,
    errors: list[network.HelperFieldError] | None = None,
) -> network.HelperResponse:
    return network.HelperResponse(
        v=network.PROTOCOL_VERSION,
        id=request_id,
        ok=False,
        error=network.HelperError(code=code, detail=detail, errors=errors),
    )


def _field_errors_from_validation(error: ValidationError) -> list[network.HelperFieldError]:
    """Convert Pydantic validation errors into ``{field, code}`` pairs without values."""
    fields: list[network.HelperFieldError] = []
    for problem in error.errors():
        if len(fields) >= MAX_FIELD_ERRORS:
            break
        loc = [str(part) for part in problem.get("loc", ())]
        if "args" in loc[:-1]:
            field_name = loc[loc.index("args") + 1]
        elif loc:
            field_name = loc[-1]
        else:
            field_name = "args"
        code = _PYDANTIC_CODE_MAP.get(str(problem.get("type", "")), "invalid")
        fields.append(network.HelperFieldError(field=field_name, code=code))
    return fields


def encode_bounded_response(response: network.HelperResponse) -> bytes:
    """Encode ``response`` ensuring the serialized frame never exceeds ``MAX_MESSAGE_BYTES``."""
    encoded = network.encode_response(response)
    if len(encoded) <= network.MAX_MESSAGE_BYTES:
        return encoded
    if not response.ok and response.error is not None and response.error.errors:
        trimmed = network.HelperResponse(
            v=response.v,
            id=response.id,
            ok=False,
            error=network.HelperError(
                code=response.error.code,
                detail=response.error.detail,
                errors=None,
            ),
        )
        encoded = network.encode_response(trimmed)
        if len(encoded) <= network.MAX_MESSAGE_BYTES:
            return encoded
    log.warning(
        "network_helper.response_too_large",
        request_id=str(response.id) if response.id is not None else None,
        size_bytes=len(encoded),
    )
    fallback = _error_response(
        response.id,
        code="internal",
        detail="The response exceeded the maximum message size",
    )
    return network.encode_response(fallback)


_MAX_EXACT_INT_DIGITS: Final = 18


def _reject_json_constant(token: str) -> Any:
    """Reject non-standard JSON constants (``NaN``, ``Infinity``, ``-Infinity``)."""
    raise ValueError(f"Non-standard JSON constant not allowed: {token}")


def _parse_json_int(token: str) -> int:
    """Parse a JSON integer without tripping Python's 4300-digit string limit.

    Any integer exceeding 18 digits is guaranteed outside every wire integer
    constraint (``v == 1``, ``priority in [-999, 999]``) and is clamped to a
    signed sentinel of the same sign so validation reports ``unsupported_version``
    or ``out_of_range`` consistently with non-Python implementations.
    """
    digits = token.lstrip("-")
    if len(digits) > _MAX_EXACT_INT_DIGITS:
        return -(10**18) if token.startswith("-") else 10**18
    return int(token)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject JSON objects containing duplicate keys (RFC 8259 §4)."""
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON object key not allowed: {key!r}")
        obj[key] = value
    return obj


def _parse_envelope_header(line: bytes) -> tuple[uuid.UUID | None, dict[str, Any] | None]:
    """Best-effort parse of strict UTF-8 JSON to extract a canonical UUID ``id``."""
    if line.startswith(b"\xef\xbb\xbf"):
        return None, None
    try:
        text = line.decode("utf-8")
        decoded: Any = json.loads(
            text,
            parse_constant=_reject_json_constant,
            parse_int=_parse_json_int,
            object_pairs_hook=_reject_duplicate_keys,
        )
        # An escaped lone surrogate is no character: encoding it again fails (ValueError).
        json.dumps(decoded, ensure_ascii=False).encode("utf-8")
    except ValueError, UnicodeDecodeError, RecursionError:
        return None, None
    if not isinstance(decoded, dict):
        return None, None
    raw_id = decoded.get("id")
    if not isinstance(raw_id, str) or not _UUID_RE.fullmatch(raw_id):
        return None, decoded
    return uuid.UUID(raw_id), decoded


def _serialize_result(result: Any) -> dict[str, Any]:
    """Serialize an operation result model into the wire ``result`` dict."""
    if isinstance(result, network.NetworkUpdated):
        if result.trial is not None:
            return {"trial": result.trial.model_dump(mode="json")}
        if result.network is not None:
            return {"network": result.network.model_dump(mode="json")}
    return dict(result.model_dump(mode="json"))


async def dispatch_request(
    request: network.AnyRequest,
    service: NetworkHelperService,
) -> dict[str, Any]:
    """Dispatch a validated request to ``service`` and return the ``result`` payload."""
    match request:
        case network.StatusRequest():
            return _serialize_result(await service.status())
        case network.UpdateWifiRequest():
            return _serialize_result(await service.update_wifi(request.args))
        case network.ScanRequest():
            return _serialize_result(await service.scan())
        case network.ListNetworksRequest():
            return _serialize_result(await service.list_networks())
        case network.AddNetworkRequest():
            return _serialize_result(await service.add_network(request.args))
        case network.UpdateNetworkRequest():
            return _serialize_result(await service.update_network(request.args))
        case network.RemoveNetworkRequest():
            return _serialize_result(await service.remove_network(request.args))
        case network.ConnectRequest():
            return _serialize_result(await service.connect(request.args))


async def handle_raw_request(
    line: bytes,
    service: NetworkHelperService,
) -> tuple[network.HelperResponse, str | None]:
    """Parse one raw JSON line, execute it, and return ``(HelperResponse, op)``.

    Never logs ``line`` or any request arguments.
    """
    request_id, raw = _parse_envelope_header(line)
    if request_id is None or raw is None:
        return unreadable_response(), None

    raw_version = raw.get("v")
    if type(raw_version) is not int or raw_version != network.PROTOCOL_VERSION:
        return (
            _error_response(
                request_id,
                code="unsupported_version",
                detail=f"Protocol version {network.PROTOCOL_VERSION} is required",
            ),
            None,
        )

    raw_op = raw.get("op")
    if not isinstance(raw_op, str) or raw_op not in _OPERATIONS:
        return (
            _error_response(
                request_id,
                code="unsupported_operation",
                detail="Unknown operation",
            ),
            None,
        )

    try:
        request = network.decode_request_object(raw)
    except ValidationError as error:
        return (
            _error_response(
                request_id,
                code="invalid",
                detail="The request arguments are not valid",
                errors=_field_errors_from_validation(error),
            ),
            raw_op,
        )

    try:
        result = await dispatch_request(request, service)
    except HelperDomainError as error:
        return (
            _error_response(
                request.id,
                code=error.code,
                detail=error.detail,
                errors=error.errors,
            ),
            request.op,
        )
    except Exception as exc:
        log.error(
            "network_helper.unexpected_error",
            op=request.op,
            request_id=str(request.id),
            error=type(exc).__name__,
        )
        return (
            _error_response(
                request.id,
                code="internal",
                detail="Unexpected internal helper error",
            ),
            request.op,
        )

    return (
        network.HelperResponse(
            v=network.PROTOCOL_VERSION,
            id=request.id,
            ok=True,
            result=result,
        ),
        request.op,
    )
