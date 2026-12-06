"""The API's client of the network helper (ADR-0048).

The helper is a root service on the host; the API reaches it over one Unix
socket, one request per connection.  The messages are
``silvasonic.core.schemas.network``.  This client is the only code that
talks to the socket, and it answers every route in one of three ways:

- the helper's result, read with the operation's model;
- the helper's refusal as a problem: ``last_uplink`` → ``409 last_uplink``,
  ``trial_running`` → ``409 conflict``, ``not_found`` → ``404``, ``invalid``
  → ``422 validation_failed`` with the fields it names; each only where the
  operation may refuse so (``network.REFUSALS``);
- ``503 network_unavailable`` for everything else: no socket, a refused or
  timed-out connection, an answer that is not one line of JSON or is longer
  than 64 KiB, another interface version, another request's id, an error
  code the operation does not answer, or an answer that does not fit the
  operation.  Never ``500``: a station without the helper (a development
  machine, a station before its installation) is expected, not a bug.

A ``503`` after a write leaves open whether the change happened: the helper
may have applied it, or started a trial, after the API stopped waiting.

The problem texts are the API's own; the helper's ``detail`` is not passed
on, so nothing the helper writes reaches a client unread.  The log names the
operation, the request id and the outcome, never the arguments: the password
travels in them, written in plain text only by
:func:`~silvasonic.core.schemas.network.encode_request`.

The client never waits for a trial to end: ``connect`` and a password change
of the active network answer when the trial has started, and the outcome
comes later through ``status``.
"""

import asyncio
import contextlib
from pathlib import Path
from typing import Final

import structlog
from pydantic import BaseModel, ValidationError
from silvasonic.apikit.problems import ApiError, pointer
from silvasonic.core.ids import uuid7
from silvasonic.core.schemas import network
from silvasonic.core.schemas.api import ProblemFieldError

log = structlog.get_logger()

#: Seconds the API waits for an answer; a scan takes longer.
TIMEOUT_S: Final = 10.0
SCAN_TIMEOUT_S: Final = 20.0

#: A per-field code of the contract the helper may name; any other is ``invalid``.
_FIELD_CODES: Final = frozenset(
    {
        "required",
        "out_of_range",
        "not_allowed",
        "invalid_type",
        "invalid_format",
        "too_long",
        "too_short",
        "invalid",
    }
)

#: Parameters of the routes outside the body: the path's ``network_id``, the query's ``confirm``.
_PARAMETERS: Final = frozenset({"network_id", "confirm"})


def _pointer(field: str) -> str:
    """Name a field the helper refused: a parameter by its name, a body field by a JSON Pointer."""
    return field if field in _PARAMETERS else pointer(("body", field))


def network_unavailable() -> ApiError:
    """The network helper does not answer, or not in a way the API can read (503)."""
    return ApiError(
        503,
        "network_unavailable",
        "The station's network setup does not answer.",
    )


def _refusal(op: network.Operation, error: network.HelperError) -> ApiError:
    """The problem a refusal of the helper answers; one ``op`` cannot give is 503."""
    if error.code not in network.REFUSALS[op]:
        return network_unavailable()
    match error.code:
        case "last_uplink":
            return ApiError(
                409,
                "last_uplink",
                "This change cuts the station's only uplink; repeat it with "
                "confirm=true to go ahead.",
            )
        case "trial_running":
            return ApiError(
                409,
                "conflict",
                "A network is being tried; change the network setup when the trial has ended.",
            )
        case "not_found":
            return ApiError(404, "not_found", "No known Wi-Fi network with this id.")
        case "invalid":
            return ApiError(
                422,
                "validation_failed",
                "The station's network setup refused the request.",
                errors=[
                    ProblemFieldError(
                        pointer=_pointer(field.field),
                        code=field.code if field.code in _FIELD_CODES else "invalid",
                    )
                    for field in error.errors or ()
                ],
            )
        case _:
            return network_unavailable()


class NetworkHelper:
    """Sends each request over its own connection to the helper's socket and reads the answer."""

    def __init__(
        self,
        path: Path,
        *,
        timeout_s: float = TIMEOUT_S,
        scan_timeout_s: float = SCAN_TIMEOUT_S,
    ) -> None:
        """Talk to the socket at ``path``."""
        self.path = path
        self.timeout_s = timeout_s
        self.scan_timeout_s = scan_timeout_s

    async def _exchange(self, line: bytes, timeout_s: float) -> bytes:
        """Write one line, read one line back; the connection ends with it."""
        async with asyncio.timeout(timeout_s):
            # The reader refuses a separator beyond ``limit``: a line of at most
            # MAX_MESSAGE_BYTES, newline included.
            reader, writer = await asyncio.open_unix_connection(
                self.path, limit=network.MAX_MESSAGE_BYTES - 1
            )
            try:
                writer.write(line)
                await writer.drain()
                return await reader.readuntil(b"\n")
            finally:
                writer.close()
                with contextlib.suppress(OSError):  # the helper closed first
                    await writer.wait_closed()

    async def call[R: BaseModel](self, request: network.AnyRequest, result: type[R]) -> R:
        """Send ``request`` and read the answer as ``result``, or raise the problem it is."""
        timeout_s = self.scan_timeout_s if request.op == "scan" else self.timeout_s
        context = {"op": request.op, "helper_request_id": str(request.id)}
        encoded = network.encode_request(request)
        if len(encoded) > network.MAX_MESSAGE_BYTES:
            # Only an unbounded path parameter can grow a request this far.
            log.warning("api.network_helper_request_too_large", **context, size=len(encoded))
            raise ApiError(
                422, "validation_failed", "The request is too large for the network setup."
            )
        try:
            line = await self._exchange(encoded, timeout_s)
        except (OSError, TimeoutError, EOFError, asyncio.LimitOverrunError) as error:
            # IncompleteReadError is an EOFError: the helper closed without an answer.
            log.warning("api.network_helper_unreachable", **context, error=type(error).__name__)
            raise network_unavailable() from error
        try:
            answer = network.HelperResponse.model_validate_json(line)
        except ValidationError as error:
            log.warning("api.network_helper_garbled", **context, errors=error.error_count())
            raise network_unavailable() from error
        if answer.v != network.PROTOCOL_VERSION or answer.id != request.id:
            log.warning(
                "api.network_helper_mismatch",
                **context,
                version=answer.v,
                id_matches=answer.id == request.id,
            )
            raise network_unavailable()
        if not answer.ok and answer.error is not None:
            code = answer.error.code
            expected = code in network.REFUSALS[request.op] or code in network.FAILURE_CODES
            log.info("api.network_helper", **context, outcome=code if expected else "unexpected")
            raise _refusal(request.op, answer.error)
        try:
            value = result.model_validate(answer.result)
        except ValidationError as error:
            log.warning("api.network_helper_garbled", **context, errors=error.error_count())
            raise network_unavailable() from error
        log.info("api.network_helper", **context, outcome="ok")
        return value

    # --- One method per operation ---------------------------------------------

    async def status(self) -> network.NetworkStatus:
        """The uplink, the radio and the latest trial."""
        return await self.call(network.StatusRequest(id=uuid7()), network.NetworkStatus)

    async def update_wifi(self, args: network.UpdateWifiArgs) -> network.WifiRadio:
        """Switch the radio or set the country; the helper decides about the last uplink."""
        return await self.call(network.UpdateWifiRequest(id=uuid7(), args=args), network.WifiRadio)

    async def scan(self) -> network.ScanResult:
        """The networks in reach."""
        return await self.call(network.ScanRequest(id=uuid7()), network.ScanResult)

    async def list_networks(self) -> network.NetworkList:
        """The networks the station knows."""
        return await self.call(network.ListNetworksRequest(id=uuid7()), network.NetworkList)

    async def add_network(self, args: network.AddNetworkArgs) -> network.KnownWifiNetwork:
        """Remember a network."""
        return await self.call(
            network.AddNetworkRequest(id=uuid7(), args=args), network.KnownWifiNetwork
        )

    async def update_network(self, args: network.UpdateNetworkArgs) -> network.NetworkUpdated:
        """Change a network: the changed network, or the trial a new password started."""
        return await self.call(
            network.UpdateNetworkRequest(id=uuid7(), args=args), network.NetworkUpdated
        )

    async def remove_network(self, args: network.RemoveNetworkArgs) -> None:
        """Forget a network; the helper decides about the last uplink."""
        await self.call(network.RemoveNetworkRequest(id=uuid7(), args=args), network.Removed)

    async def connect(self, network_id: str) -> network.WifiTrial:
        """Start a trial of a network; it answers with ``outcome: running``."""
        return await self.call(
            network.ConnectRequest(id=uuid7(), args=network.ConnectArgs(network_id=network_id)),
            network.WifiTrial,
        )
