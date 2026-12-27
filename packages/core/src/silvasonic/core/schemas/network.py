"""The station's network: the ``/network`` shapes and the network helper's messages (ADR-0048).

The network helper is a root service on the host that changes the station's
network through NetworkManager.  The ``api`` container reaches it over one
Unix socket, ``SILVASONIC_NETWORK_HELPER_SOCKET``; no other container has it.
The classes here are both sides of that socket and the Station API's
``/network`` bodies, so the socket and the HTTP answer cannot drift.

The wire, interface version 1:

- **One request per connection.**  The client writes one JSON object and a
  newline (:func:`encode_request`); the helper answers with one JSON object
  and a newline (:func:`encode_response`), then closes.  A message is at
  most :data:`MAX_MESSAGE_BYTES`.
- A request is ``{v, id, op, args}``; ``id`` is a UUIDv7 the client picks and
  the helper echoes.  An answer is ``{v, id, ok, result}`` or
  ``{v, id, ok: false, error: {code, detail, errors}}``, and its ``v`` is
  always the helper's own.
- Types are strict on both sides: a boolean is ``true`` or ``false``, never
  ``1`` or ``"yes"`` (``confirm`` is the safety flag of ADR-0048 §2.4); an
  integer is never ``1.0``; ``v`` is the integer ``1``.
- A request the helper cannot read is still answered.  With its ``id``
  readable, the helper echoes it and refuses: ``unsupported_version`` for
  another ``v``, ``unsupported_operation`` for an unknown ``op``, ``invalid``
  with the fields for anything else.  Without one (not JSON, no ``id``) it
  answers ``invalid`` with ``"id": null`` (golden ``unreadable.error``).
- Within ``v: 1`` changes are additive: new operations, new optional fields
  of an answer, new error codes.  An answer's unknown fields are ignored; a
  request's are refused, so a helper never drops an argument it does not
  understand.  :data:`ERROR_CODES` lists the codes of version 1.
- An optional argument left unset is absent from the request, not ``null``:
  in ``update_network``, an absent ``password`` keeps the stored one and
  ``null`` makes the network open.
- Arguments whose ``null`` means nothing are never ``null``: only
  ``password`` may be (an open network).  An ``update_wifi`` or
  ``update_network`` names at least one field to change.
- The helper, not the API, decides whether a change would cut the station's
  only uplink (ADR-0048 §2.2): ``update_wifi`` and ``remove_network`` carry
  the client's ``confirm``, and the helper answers ``last_uplink`` without it.
  :data:`REFUSALS` lists the refusals each operation may answer.
- Values are the contract's, not NetworkManager's: a country not set is
  ``null`` (never ``"00"``, the kernel's unset domain); an SSID is UTF-8 text,
  with bytes that are not UTF-8 replaced by U+FFFD, and a scan leaves out
  access points that hide their name.
- ``connect``, and an ``update_network`` that changes the password of the
  network carrying the uplink, answer as soon as the trial has started
  (``outcome: running``); ``status`` serves the outcome as ``last_trial``.

The password is a :class:`~pydantic.SecretStr` in every model: no ``repr``,
``str``, ``model_dump()`` or validation error shows it.  The one place that
writes it in plain text is the socket serialisation of :func:`encode_request`.

``contracts/network-helper/messages/`` holds the golden messages: one request,
answer and refusal of every operation, as they cross the socket
(pretty-printed; on the wire each is one line).  The tests of these models
read them, the API's tests answer from them, and the helper takes them as its
template.
"""

from __future__ import annotations

import json
import re
import string
import uuid
from collections.abc import Mapping
from ipaddress import IPv4Address
from pathlib import Path
from typing import Annotated, Any, ClassVar, Final, Literal

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    SecretStr,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    StrictInt,
    TypeAdapter,
    ValidationInfo,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic_core import PydanticCustomError

#: The interface version this module speaks (``v``).
PROTOCOL_VERSION: Final = 1

#: The largest message either side sends or accepts, newline included.
MAX_MESSAGE_BYTES: Final = 64 * 1024

#: Default path of the helper's socket on the host and in the ``api`` container.
DEFAULT_SOCKET: Final = Path("/run/silvasonic-network-helper/network-helper.sock")

#: The golden messages, ``<op>.<request|response|error>[-<variant>].json``.
MESSAGES_DIR: Final = (
    Path(__file__).resolve().parents[6] / "contracts" / "network-helper" / "messages"
)

Operation = Literal[
    "status",
    "update_wifi",
    "scan",
    "list_networks",
    "add_network",
    "update_network",
    "remove_network",
    "connect",
]

#: Codes of the helper's own failures; any operation may answer them.
FAILURE_CODES: Final = frozenset(
    {
        "networkmanager_unavailable",
        "unsupported_version",  # a ``v`` the helper does not speak
        "unsupported_operation",  # an ``op`` the helper does not know
        "internal",
    }
)

#: The refusals each operation may answer besides :data:`FAILURE_CODES`:
#: ``last_uplink`` (the change cuts the only uplink and ``confirm`` was not
#: given), ``trial_running`` (a write while a trial runs; reads run alongside),
#: ``not_found`` (no such profile, or not a Wi-Fi client profile, such as an
#: Ethernet one), ``invalid`` (``errors`` names each field and why, never a value).
REFUSALS: Final[Mapping[Operation, frozenset[str]]] = {
    "status": frozenset(),
    "scan": frozenset(),
    "list_networks": frozenset(),
    "update_wifi": frozenset({"last_uplink", "trial_running", "invalid"}),
    # A trial's checkpoint rolls back with DELETE_NEW_CONNECTIONS: a profile
    # added during a trial would be deleted by a rollback.
    "add_network": frozenset({"trial_running", "invalid"}),
    "update_network": frozenset({"not_found", "trial_running", "invalid"}),
    "remove_network": frozenset({"not_found", "last_uplink", "trial_running"}),
    "connect": frozenset({"not_found", "trial_running"}),
}

#: ``error.code`` values of interface version 1; a client treats any other as ``internal``.
ERROR_CODES: Final = FAILURE_CODES | frozenset().union(*REFUSALS.values())

_COUNTRY = r"^[A-Z]{2}$"
_PASSPHRASE_CHARACTERS = frozenset(chr(code) for code in range(0x20, 0x7F))
_HEX_DIGITS = frozenset(string.hexdigits)

_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _canonical_uuid(value: object) -> object:
    if isinstance(value, str):
        if not _UUID.fullmatch(value):
            raise PydanticCustomError("uuid_parsing", "A message id is a UUID with hyphens")
        return uuid.UUID(value)
    return value


#: A message id: a UUID in its hyphenated text form, nothing looser.
MessageId = Annotated[uuid.UUID, BeforeValidator(_canonical_uuid)]
#: The interface version: the integer 1, not ``true`` or ``1.0``.
Version = Annotated[int, Field(ge=PROTOCOL_VERSION, le=PROTOCOL_VERSION)]

Country = Annotated[str, Field(pattern=_COUNTRY, examples=["DE"])]
Priority = Annotated[int, Field(ge=-999, le=999)]
Percent = Annotated[int, Field(ge=0, le=100)]


# --- The password ----------------------------------------------------------------


def _passphrase(value: object) -> object:
    """Check a WPA2/WPA3 Personal passphrase before it becomes a ``SecretStr``.

    8 to 63 printable ASCII characters, or 64 hexadecimal digits.  The
    messages name the rule, never the value or its length.
    """
    if isinstance(value, SecretStr) or not isinstance(value, str):
        return value  # already checked, or a type error pydantic reports
    if len(value) < 8:
        raise PydanticCustomError("string_too_short", "A Wi-Fi password has at least 8 characters")
    if len(value) > 64:
        raise PydanticCustomError("string_too_long", "A Wi-Fi password has at most 64 characters")
    if len(value) == 64 and not set(value) <= _HEX_DIGITS:
        raise PydanticCustomError(
            "wifi_password", "A Wi-Fi password of 64 characters is 64 hexadecimal digits"
        )
    if not set(value) <= _PASSPHRASE_CHARACTERS:
        raise PydanticCustomError(
            "wifi_password", "A Wi-Fi password consists of printable ASCII characters"
        )
    return value


class _SocketContext:
    """Marks the one serialisation that writes a password in plain text."""


_SOCKET: Final = _SocketContext()


def _reveal_on_socket(secret: SecretStr, info: SerializationInfo) -> str:
    # The one place a password leaves a SecretStr: the request on the socket.
    if info.context is _SOCKET:
        return secret.get_secret_value()
    return str(secret)


#: A WPA2/WPA3 Personal passphrase (``WifiPassword``); write-only.
WifiPassword = Annotated[
    SecretStr,
    BeforeValidator(_passphrase),
    PlainSerializer(_reveal_on_socket, return_type=str, when_used="json"),
]


def _ssid_bytes(value: str) -> str:
    if len(value.encode("utf-8")) > 32:
        raise PydanticCustomError("string_too_long", "A network name has at most 32 bytes")
    if "\x00" in value:
        raise PydanticCustomError(
            "string_pattern_mismatch",
            "A network name cannot contain a NUL character",
        )
    return value


#: A network name: 1 to 32 bytes as UTF-8.
Ssid = Annotated[
    str,
    Field(min_length=1, max_length=32, examples=["example-network"]),
    AfterValidator(_ssid_bytes),
]


# --- What the station reports (answers of the helper and of the API) -------------


class NetworkUplink(BaseModel):
    """The connection that carries the station's default route (``NetworkUplink``).

    On ``wifi`` the network, its signal and its rate are in :attr:`WifiRadio.link`.
    """

    #: Open enum: ``ethernet``, ``wifi``.
    type: str
    connected_at: AwareDatetime | None
    ipv4_address: IPv4Address | None
    metered: bool


class WifiLink(BaseModel):
    """The station's connection to a Wi-Fi network, uplink or not (``WifiLink``)."""

    #: The known network (``KnownWifiNetwork.id``) the station is in.
    network_id: str
    ssid: str
    connected_at: AwareDatetime | None
    signal_percent: Percent | None
    #: Open enum (``WifiBand``): ``2.4ghz``, ``5ghz``, ``6ghz``.
    band: str | None
    link_rate_bits_per_s: int | None


class WifiRadio(BaseModel):
    """The Wi-Fi radio, its country, the setup access point and the link (``WifiRadio``)."""

    #: No default: an answer without it is not "radio on".
    enabled: bool
    country: Country | None
    access_point_open: bool
    #: ``None`` while the station is in no Wi-Fi network.
    link: WifiLink | None


class WifiTrial(BaseModel):
    """A trial of a network, rolled back by NetworkManager if it fails (``WifiTrial``)."""

    #: The profile being tried; after a new password, the new profile.
    network_id: str
    #: The profile the trial replaces when it succeeds; ``None`` for a plain switch.
    replaces_network_id: str | None = None
    ssid: str
    #: Open enum: ``running``, ``connected``, ``rolled_back``.
    outcome: str
    #: Open enum: ``wrong_password``, ``not_in_reach``, ``no_address``, ``timeout``.
    reason: str | None = None
    started_at: AwareDatetime
    finished_at: AwareDatetime | None


class NetworkStatus(BaseModel):
    """The uplink, the radio and the latest trial (``NetworkStatus``)."""

    uplink: NetworkUplink | None
    wifi: WifiRadio
    last_trial: WifiTrial | None


class KnownWifiNetwork(BaseModel):
    """A Wi-Fi network the station joins when in reach (``KnownWifiNetwork``)."""

    id: str
    ssid: str
    hidden: bool
    priority: Priority
    has_password: bool
    active: bool


class VisibleWifiNetwork(BaseModel):
    """A Wi-Fi network in reach, from a scan (``VisibleWifiNetwork``)."""

    ssid: str
    signal_percent: Percent
    #: Open enum (``WifiBand``).
    band: str
    #: Open enum (``WifiSecurity``): ``open``, ``personal``, ``enterprise``, ``other``.
    security: str
    known: bool


# --- What a client asks (bodies of the API) --------------------------------------


class _Guarded(BaseModel):
    """No field ``null`` unless ``null`` means something; a change names a field."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    #: Fields whose ``null`` means something: ``password``, an open network.
    _nullable: ClassVar[frozenset[str]] = frozenset()
    #: Fields of which at least one must be set; empty where nothing is a change.
    _changes: ClassVar[frozenset[str]] = frozenset()

    @field_validator("*", mode="before")
    @classmethod
    def _no_stray_null(cls, value: object, info: ValidationInfo) -> object:
        if value is None and info.field_name not in cls._nullable:
            raise PydanticCustomError("null_not_allowed", "This field cannot be null")
        return value

    @model_validator(mode="after")
    def _one_change(self) -> _Guarded:
        if self._changes and not self.model_fields_set & self._changes:
            raise PydanticCustomError("missing", "Name at least one field to change")
        return self


class _Patch(_Guarded):
    """A merge patch (``minProperties: 1``)."""


class WifiUpdate(_Patch):
    """Switch the radio or set the country (``WifiUpdate``, a merge patch)."""

    _changes: ClassVar[frozenset[str]] = frozenset({"enabled", "country"})

    enabled: bool | None = None
    country: Country | None = None


class KnownWifiNetworkCreate(BaseModel):
    """A network to remember (``KnownWifiNetworkCreate``)."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    ssid: Ssid
    #: ``None`` for an open network.
    password: WifiPassword | None = None
    hidden: bool = False
    priority: Priority = 0


class KnownWifiNetworkUpdate(_Patch):
    """Change a remembered network (``KnownWifiNetworkUpdate``, a merge patch).

    ``password`` absent keeps the stored password; ``null`` makes the network open.
    """

    _nullable: ClassVar[frozenset[str]] = frozenset({"password"})
    _changes: ClassVar[frozenset[str]] = frozenset({"password", "hidden", "priority"})

    password: WifiPassword | None = None
    hidden: bool | None = None
    priority: Priority | None = None


# --- The socket: requests --------------------------------------------------------


class _Args(_Guarded):
    """The arguments of one operation; an optional one left unset is absent."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, strict=True)

    @model_serializer(mode="wrap")
    def _leave_out_unset(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        fields = type(self).model_fields
        return {
            name: value
            for name, value in data.items()
            if name in self.model_fields_set
            or fields[name].is_required()
            or fields[name].default is not None
        }


class NoArgs(_Args):
    """``status``, ``scan`` and ``list_networks`` take no arguments."""


class UpdateWifiArgs(_Args):
    """``update_wifi``: the fields of :class:`WifiUpdate` and the client's ``confirm``."""

    _changes: ClassVar[frozenset[str]] = WifiUpdate._changes

    enabled: bool | None = None
    country: Country | None = None
    confirm: bool = False


class AddNetworkArgs(_Args):
    """``add_network``: the fields of :class:`KnownWifiNetworkCreate`."""

    _nullable: ClassVar[frozenset[str]] = frozenset({"password"})

    ssid: Ssid
    password: WifiPassword | None = None
    hidden: bool = False
    priority: Priority = 0


class UpdateNetworkArgs(_Args):
    """``update_network``: the profile and the fields of :class:`KnownWifiNetworkUpdate`."""

    _nullable: ClassVar[frozenset[str]] = KnownWifiNetworkUpdate._nullable
    _changes: ClassVar[frozenset[str]] = KnownWifiNetworkUpdate._changes

    network_id: str
    password: WifiPassword | None = None
    hidden: bool | None = None
    priority: Priority | None = None


class RemoveNetworkArgs(_Args):
    """``remove_network``: the profile and the client's ``confirm``."""

    network_id: str
    confirm: bool = False


class ConnectArgs(_Args):
    """``connect``: the profile to try."""

    network_id: str


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, strict=True)

    v: Version = PROTOCOL_VERSION
    id: MessageId


class StatusRequest(_Request):
    """``status`` → :class:`NetworkStatus`."""

    op: Literal["status"] = "status"
    args: NoArgs = Field(default_factory=NoArgs)


class UpdateWifiRequest(_Request):
    """``update_wifi`` → :class:`WifiRadio`."""

    op: Literal["update_wifi"] = "update_wifi"
    args: UpdateWifiArgs


class ScanRequest(_Request):
    """``scan`` → :class:`ScanResult`."""

    op: Literal["scan"] = "scan"
    args: NoArgs = Field(default_factory=NoArgs)


class ListNetworksRequest(_Request):
    """``list_networks`` → :class:`NetworkList`."""

    op: Literal["list_networks"] = "list_networks"
    args: NoArgs = Field(default_factory=NoArgs)


class AddNetworkRequest(_Request):
    """``add_network`` → :class:`KnownWifiNetwork`."""

    op: Literal["add_network"] = "add_network"
    args: AddNetworkArgs


class UpdateNetworkRequest(_Request):
    """``update_network`` → :class:`NetworkUpdated`."""

    op: Literal["update_network"] = "update_network"
    args: UpdateNetworkArgs


class RemoveNetworkRequest(_Request):
    """``remove_network`` → :class:`Removed`."""

    op: Literal["remove_network"] = "remove_network"
    args: RemoveNetworkArgs


class ConnectRequest(_Request):
    """``connect`` → :class:`WifiTrial` with ``outcome: running``."""

    op: Literal["connect"] = "connect"
    args: ConnectArgs


#: Any request, told apart by ``op``.
AnyRequest = (
    StatusRequest
    | UpdateWifiRequest
    | ScanRequest
    | ListNetworksRequest
    | AddNetworkRequest
    | UpdateNetworkRequest
    | RemoveNetworkRequest
    | ConnectRequest
)


_REQUESTS: Final[TypeAdapter[AnyRequest]] = TypeAdapter(
    Annotated[AnyRequest, Field(discriminator="op")],
    config=ConfigDict(hide_input_in_errors=True),
)


def encode_request(request: AnyRequest) -> bytes:
    """The request as it goes on the socket: one JSON line, the password in plain text."""
    return request.model_dump_json(context=_SOCKET).encode("utf-8") + b"\n"


def decode_request(line: bytes) -> AnyRequest:
    """Read one request line (the helper's side); raises ``ValidationError``."""
    return _REQUESTS.validate_json(line)


def decode_request_object(data: Mapping[str, Any]) -> AnyRequest:
    """Validate an already-decoded JSON request object; raises ``ValidationError``."""
    return _REQUESTS.validate_python(data)


# --- The socket: answers ---------------------------------------------------------


class ScanResult(BaseModel):
    """The answer to ``scan``."""

    items: list[VisibleWifiNetwork]


class NetworkList(BaseModel):
    """The answer to ``list_networks``."""

    items: list[KnownWifiNetwork]


class NetworkUpdated(BaseModel):
    """The answer to ``update_network``: the changed network, or the trial it started."""

    network: KnownWifiNetwork | None = None
    trial: WifiTrial | None = None

    @model_validator(mode="after")
    def _one_of_both(self) -> NetworkUpdated:
        if (self.network is None) == (self.trial is None):
            raise ValueError("an update answers either network or trial")
        return self


class Removed(BaseModel):
    """The answer to ``remove_network``: ``{}``."""


#: The answer model of each operation.
RESULTS: Final[Mapping[Operation, type[BaseModel]]] = {
    "status": NetworkStatus,
    "update_wifi": WifiRadio,
    "scan": ScanResult,
    "list_networks": NetworkList,
    "add_network": KnownWifiNetwork,
    "update_network": NetworkUpdated,
    "remove_network": Removed,
    "connect": WifiTrial,
}


class HelperFieldError(BaseModel):
    """One invalid argument: its name and why, never its value."""

    field: str
    code: str


class HelperError(BaseModel):
    """Why the helper refused a request."""

    code: str
    detail: str | None = None
    errors: list[HelperFieldError] | None = None


class HelperResponse(BaseModel):
    """The helper's answer to one request.

    ``v`` is any integer here, so that a client can tell an answer of another
    interface version from a garbled one.  ``id`` is ``None`` only in the
    answer to a request whose ``id`` the helper could not read.
    """

    model_config = ConfigDict(strict=True)

    v: int
    id: MessageId | None
    ok: bool
    result: dict[str, Any] | None = None
    error: HelperError | None = None

    @model_validator(mode="after")
    def _result_or_error(self) -> HelperResponse:
        if self.ok and self.result is None:
            raise ValueError("an answer with ok: true carries result")
        if not self.ok and self.error is None:
            raise ValueError("an answer with ok: false carries error")
        return self


def encode_response(response: HelperResponse) -> bytes:
    """The answer as it goes on the socket: one JSON line (the helper's side)."""
    message = response.model_dump(mode="json")  # "id": null stays, for an unreadable request
    for key in ("result", "error"):
        if message[key] is None:
            del message[key]
    if "error" in message:
        message["error"] = {k: v for k, v in message["error"].items() if v is not None}
    return json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n"


def golden_message(name: str) -> dict[str, Any]:
    """The golden message ``name``, e.g. ``"add_network.request"``."""
    message: dict[str, Any] = json.loads((MESSAGES_DIR / f"{name}.json").read_text("utf-8"))
    return message


# --- Exported cross-language contract models (ADR-0059 §2.1) ---------------------


class _OkResponse(BaseModel):
    """Base envelope for a successful wire response (tolerant of unknown fields)."""

    model_config = ConfigDict(strict=True)

    v: int
    id: MessageId
    ok: Literal[True] = True


class StatusResponse(_OkResponse):
    """Successful wire response for ``status``."""

    result: NetworkStatus


class UpdateWifiResponse(_OkResponse):
    """Successful wire response for ``update_wifi``."""

    result: WifiRadio


class ScanResponse(_OkResponse):
    """Successful wire response for ``scan``."""

    result: ScanResult


class ListNetworksResponse(_OkResponse):
    """Successful wire response for ``list_networks``."""

    result: NetworkList


class AddNetworkResponse(_OkResponse):
    """Successful wire response for ``add_network``."""

    result: KnownWifiNetwork


class UpdateNetworkResponse(_OkResponse):
    """Successful wire response for ``update_network``."""

    result: NetworkUpdated


class RemoveNetworkResponse(_OkResponse):
    """Successful wire response for ``remove_network``."""

    result: Removed


class ConnectResponse(_OkResponse):
    """Successful wire response for ``connect``."""

    result: WifiTrial


class ErrorResponse(BaseModel):
    """Error wire response for any operation or an unreadable request."""

    model_config = ConfigDict(strict=True)

    v: int
    id: MessageId | None
    ok: Literal[False] = False
    error: HelperError


class NetworkHelperContract(BaseModel):
    """Cross-language contract for the network helper wire protocol and trial state file.

    Exported to ``contracts/network-helper/schema.json`` so Python and Rust
    implementations share one definition for every request, per-operation
    response, error envelope, and persisted ``last_trial.json`` payload
    (ADR-0048, ADR-0059 §2.1).
    """

    v: StrictInt = Field(
        default=PROTOCOL_VERSION,
        ge=1,
        description=(
            "Major version of the network-helper contract (absent means 1 in this "
            "contract container; wire requests must carry integer v=1)."
        ),
    )
    request: Annotated[AnyRequest, Field(discriminator="op")] | None = Field(
        default=None,
        description="Any request sent from a client to the network helper, discriminated by op",
    )
    status_response: StatusResponse | None = Field(
        default=None,
        description="Successful wire response for status",
    )
    update_wifi_response: UpdateWifiResponse | None = Field(
        default=None,
        description="Successful wire response for update_wifi",
    )
    scan_response: ScanResponse | None = Field(
        default=None,
        description="Successful wire response for scan",
    )
    list_networks_response: ListNetworksResponse | None = Field(
        default=None,
        description="Successful wire response for list_networks",
    )
    add_network_response: AddNetworkResponse | None = Field(
        default=None,
        description="Successful wire response for add_network",
    )
    update_network_response: UpdateNetworkResponse | None = Field(
        default=None,
        description="Successful wire response for update_network",
    )
    remove_network_response: RemoveNetworkResponse | None = Field(
        default=None,
        description="Successful wire response for remove_network",
    )
    connect_response: ConnectResponse | None = Field(
        default=None,
        description="Successful wire response for connect",
    )
    error_response: ErrorResponse | None = Field(
        default=None,
        description="Error wire response for any operation or an unreadable request",
    )
    last_trial: WifiTrial | None = Field(
        default=None,
        description="Persisted last_trial.json state file written atomically by the helper",
    )
