"""Helpers of the integration tests: a clock to set, reports to send, the contract check."""

import copy
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import FastAPI
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012
from silvasonic.core.ids import uuid7
from silvasonic.fleet.app import create_app
from silvasonic.fleet.database import create_fleet_engine
from silvasonic.fleet.messages import Message
from silvasonic.fleet.notify import NotifyError
from silvasonic.fleet.settings import FleetServerSettings
from silvasonic.fleet.tokens import create_token
from silvasonic.fleet.watch import Watch
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

PREFIX = "/api/v1"
FLEET_URI = "fleet-openapi.yaml"

#: The header the Console sends with every request (ADR-0034, :mod:`silvasonic.fleet.csrf`).
CONSOLE = {"X-Silvasonic-Csrf": "1"}

#: The host name of the test clients (``http://fleet``), which ``settings`` lets in.
HOST = "fleet"

#: The moment the tests start at: the contract's example report was just sent.
T0 = datetime(2027, 1, 1, 6, 30, 2, tzinfo=UTC)


class FakeClock:
    """The server's clock, set by the test, and the monotonic clock beside it."""

    def __init__(self, now: datetime = T0) -> None:
        self.now = now
        self.stepped = timedelta(0)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **duration: float) -> datetime:
        """Let time pass, e.g. ``advance(minutes=15)``: both clocks move."""
        self.now += timedelta(**duration)
        return self.now

    def step(self, **duration: float) -> datetime:
        """Set the wall clock forward (or back, with negative values); no time passes."""
        self.now += timedelta(**duration)
        self.stepped += timedelta(**duration)
        return self.now

    def monotonic(self) -> float:
        """Seconds that only passing time moves."""
        return (self.now - self.stepped).timestamp()


def iso(value: datetime) -> str:
    """RFC 3339 in UTC with ``Z``, as a station writes a time."""
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def build_report(
    example: dict[str, Any],
    sent_at: datetime,
    *,
    station_id: str | None = None,
    name: str | None = None,
    segment_age: timedelta = timedelta(seconds=10),
    **parts: Any,
) -> dict[str, Any]:
    """A new report of the example station, sent at ``sent_at``.

    Every report gets its own id.  The last segment of each microphone is
    ``segment_age`` old by the station's clock.  ``parts`` replace top-level
    fields, e.g. ``storage=None`` or ``dropped_count=7``.
    """
    report = copy.deepcopy(example)
    report["id"] = str(uuid7())
    report["sent_at"] = iso(sent_at)
    if station_id is not None:
        report["station"]["id"] = station_id
    if name is not None:
        report["station"]["name"] = name
    report["status"]["time"] = iso(sent_at)
    for microphone in report["microphones"]:
        microphone["recording"]["last_segment_at"] = iso(sent_at - segment_age)
    report.update(parts)
    return report


def bearer(secret: str) -> dict[str, str]:
    """The header a station authenticates with."""
    return {"Authorization": f"Bearer {secret}"}


def new_station_id() -> str:
    """An id for a second station."""
    return str(uuid.UUID(int=uuid7().int))


@dataclass
class ReportingStation:
    """A station of a test: its id, its token and the report it sent last."""

    id: str
    name: str
    secret: str
    last_report: dict[str, Any] = field(default_factory=dict)


class Fleet:
    """Stations that report to the server under test, each with a token of its own."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        sessions: async_sessionmaker[AsyncSession],
        clock: FakeClock,
        example: dict[str, Any],
    ) -> None:
        self.client = client
        self.sessions = sessions
        self.clock = clock
        self.example = example

    async def add(self, name: str, **report: Any) -> ReportingStation:
        """A new station that has sent its first report now."""
        async with self.sessions() as session:
            _, secret = await create_token(session, name, now=self.clock())
            await session.commit()
        station = ReportingStation(id=new_station_id(), name=name, secret=secret)
        await self.report(station, **report)
        return station

    async def report(self, station: ReportingStation, **report: Any) -> None:
        """Send a report of ``station`` now; ``report`` goes to :func:`build_report`.

        A station may report every ten seconds: move the clock between two
        reports of the same one.
        """
        document = build_report(
            self.example, self.clock(), station_id=station.id, name=station.name, **report
        )
        response = await self.client.post(
            PREFIX + "/reports", json=document, headers=bearer(station.secret)
        )
        assert response.status_code == 204, response.text
        station.last_report = document


class Outbox:
    """A channel that keeps what it is given; while ``down`` it takes nothing."""

    def __init__(self) -> None:
        self.messages: list[Message] = []
        self.down = False

    async def send(self, message: Message) -> None:
        """Keep the message, or refuse it as a channel that is down does."""
        if self.down:
            raise NotifyError("the channel is down")
        self.messages.append(message)

    def take(self) -> list[Message]:
        """The messages sent since the last look."""
        messages, self.messages = self.messages, []
        return messages


@dataclass
class Server:
    """A server under test: a client on it, and its application."""

    client: httpx.AsyncClient
    app: FastAPI

    @property
    def watch(self) -> Watch:
        """The server's watch; a test runs its passes one by one."""
        watch: Watch = self.app.state.watch
        return watch


@asynccontextmanager
async def restarted(
    settings: FleetServerSettings,
    engine: AsyncEngine,
    clock: FakeClock,
    outbox: Outbox | None = None,
) -> AsyncGenerator[Server]:
    """A server started now on the same database."""
    reader = create_fleet_engine(settings.DB_PATH, read_only=True)
    app = create_app(
        settings,
        engine=engine,
        reader=reader,
        clock=clock,
        monotonic=clock.monotonic,
        notifier=outbox or Outbox(),
    )
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://fleet", headers=CONSOLE
        ) as http:
            yield Server(http, app)
    finally:
        await reader.dispose()


# --- Contract check -------------------------------------------------------------

FORMATS = FormatChecker()


@FORMATS.checks("date-time", raises=ValueError)
def _utc_date_time(value: object) -> bool:
    """RFC 3339 with an explicit zone; the contract wants UTC (``Z``)."""
    if not isinstance(value, str):
        return True
    if not value.endswith("Z"):
        raise ValueError(f"{value!r} is not in UTC with Z")
    datetime.fromisoformat(value)
    return True


def _escape(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _unescape(token: str) -> str:
    return token.replace("~1", "/").replace("~0", "~")


def _match_path(contract: dict[str, Any], path: str) -> str:
    """The contract's path template that ``path`` (without the prefix) fills in."""
    parts = path.split("/")
    for template in contract["paths"]:
        pieces = template.split("/")
        if len(pieces) == len(parts) and all(
            piece == part or (piece.startswith("{") and piece.endswith("}"))
            for piece, part in zip(pieces, parts, strict=True)
        ):
            return template
    raise AssertionError(f"{path} is not a path of the contract")


class Contract:
    """The fleet contract, with the station contract its ``$ref`` point into."""

    def __init__(self, documents: dict[str, dict[str, Any]]) -> None:
        self.documents = documents
        self.registry: Registry = Registry().with_resources(
            (uri, Resource.from_contents(document, default_specification=DRAFT202012))
            for uri, document in documents.items()
        )

    def _declared(self, template: str, method: str, status: int) -> tuple[str, list[str], Any]:
        """The response object for a status: its document, its pointer and itself."""
        uri = FLEET_URI
        responses = self.documents[uri]["paths"][template][method]["responses"]
        key = str(status) if str(status) in responses else "default"
        pointer = ["paths", _escape(template), method, "responses", key]
        node = responses[key]
        while "$ref" in node:
            target, _, fragment = node["$ref"].partition("#/")
            uri = target or uri
            pointer = fragment.split("/")
            node = self.documents[uri]
            for token in pointer:
                node = node[_unescape(token)]
        return uri, pointer, node

    def assert_conforms(self, response: httpx.Response) -> None:
        """Validate ``response`` against the contract's response for its operation and status."""
        url = response.request.url
        template = _match_path(self.documents[FLEET_URI], url.path.removeprefix(PREFIX))
        method = response.request.method.lower()
        uri, pointer, declared = self._declared(template, method, response.status_code)
        assert response.headers.get("x-request-id"), f"{url}: no X-Request-Id"
        for header in declared.get("headers", {}):
            assert header.lower() in response.headers, f"{url}: no {header} header"
        if "content" not in declared:
            assert response.content == b"", f"{url}: {response.status_code} must have no body"
            return
        media_type = response.headers["content-type"].split(";")[0]
        assert media_type in declared["content"], (
            f"{url}: {response.status_code} as {media_type}, "
            f"contract has {list(declared['content'])}"
        )
        reference = "/".join([*pointer, "content", _escape(media_type), "schema"])
        validator = Draft202012Validator(
            {"$ref": f"{uri}#/{reference}"}, registry=self.registry, format_checker=FORMATS
        )
        errors = sorted(
            validator.iter_errors(response.json()), key=lambda error: list(error.absolute_path)
        )
        assert not errors, "\n".join(
            f"{url} at {list(error.absolute_path)}: {error.message}" for error in errors
        )
