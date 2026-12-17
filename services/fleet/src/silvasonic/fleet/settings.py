"""Settings of the fleet server, from ``SILVASONIC_FLEET_SERVER_*`` variables.

The periods, the history and the channels are the questions ADR-0047 leaves
to the operator; each default is that ADR's recommendation.
"""

import ipaddress
import re
from datetime import timedelta
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

#: Addresses that bind a listener to every interface of the machine.
EVERY_ADDRESS = frozenset({"0.0.0.0", "::", ""})

#: A DNS name or an IPv4 address, as a ``Host`` header carries it.
_NAME = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")


def admin_host_name(entry: str) -> str:
    """One entry of ``ADMIN_HOSTNAMES`` as a ``Host`` header names it, or ``ValueError``.

    A name or an IPv4 address in lower case without a trailing dot; an IPv6
    address in brackets, compressed, as a browser writes it, whether the
    entry has the brackets or not.  An empty entry, ``*``, a URL, a port or a
    path is refused: each would match nothing, or, empty, a request without
    ``Host``.
    """
    name = entry.strip().lower()
    if not name:
        raise ValueError("ADMIN_HOSTNAMES has an empty entry")
    bare = name[1:-1] if name.startswith("[") and name.endswith("]") else name
    if ":" in bare:
        try:
            return f"[{ipaddress.IPv6Address(bare).compressed}]"
        except ValueError:
            raise ValueError(
                f"ADMIN_HOSTNAMES entry {entry.strip()!r} is no host name: "
                "give a name or an address without scheme, port or path"
            ) from None
    name = name.rstrip(".")
    if not _NAME.fullmatch(name):
        raise ValueError(
            f"ADMIN_HOSTNAMES entry {entry.strip()!r} is no host name: "
            "give a name or an address without scheme, port, path or wildcard"
        )
    return name


class FleetServerSettings(BaseSettings):
    """What the fleet server needs before it starts."""

    model_config = SettingsConfigDict(env_prefix="SILVASONIC_FLEET_SERVER_")

    #: Address of the public listener: ``POST /reports``, ``GET /info`` and
    #: ``GET /health``, nothing else.  A reverse proxy stands in front of it.
    HOST: str = "0.0.0.0"

    #: Port of the public listener.
    PORT: int = Field(default=8000, ge=0, le=65535)

    #: Address of the listener for reading and administration: the station
    #: list, deleting a station, station tokens.  Loopback unless set, so it
    #: is reached through a proxy on the same machine or not at all.  Set it
    #: to a private address, such as the machine's tailnet address, to reach
    #: it from there.  It asks nobody for a password.
    ADMIN_HOST: str = "127.0.0.1"

    #: Port of the listener for reading and administration.
    ADMIN_PORT: int = Field(default=8001, ge=0, le=65535)

    #: Host names the admin listener answers to, comma-separated; any other
    #: ``Host`` is refused (:mod:`silvasonic.fleet.hosts`).  Loopback by
    #: default; add the proxy's name or the tailnet name people use.  Checked
    #: at start: a security setting read wrongly would fail silently.
    ADMIN_HOSTNAMES: str = "localhost,127.0.0.1,[::1]"

    #: Addresses of the proxy whose ``X-Forwarded-For`` names the client in
    #: the access log, comma-separated, as Uvicorn takes them (addresses or
    #: networks).  Loopback: Caddy on the same machine, as ``deploy/fleet/``
    #: runs it.  Anyone else's header is ignored, so a client cannot write
    #: the address it likes into the log.  ``*`` trusts everyone.
    FORWARDED_ALLOW_IPS: str = "127.0.0.1"

    #: Emit Uvicorn's HTTP access log (off by default so client IP addresses
    #: are not written to logs; structured ``fleet.report_accepted`` and
    #: ``fleet.report_refused`` lines without addresses always stay on).
    ACCESS_LOG: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "SILVASONIC_FLEET_ACCESS_LOG",
            "SILVASONIC_FLEET_SERVER_ACCESS_LOG",
            "ACCESS_LOG",
        ),
    )

    #: The server's own database file. Its directory must exist.
    DB_PATH: Path = Path("/data/fleet/fleet.db")

    #: The Console's static build, which the image carries here.  Without an
    #: ``index.html`` in it, the admin listener serves the API alone.
    CONSOLE_DIR: Path = Path("/srv/console")

    #: Seconds without a report until a station is silent.
    SILENT_AFTER_S: float = Field(default=900, gt=0)

    #: Seconds without a segment, by the station's clock, until a microphone is stalled.
    STALLED_AFTER_S: float = Field(default=900, gt=0)

    #: Seconds a condition opened from a station's report must be absent before
    #: its alert resolves (ADR-0047 §2.6).  ``0`` resolves immediately.
    ALERT_RESOLVE_HOLD_S: float = Field(default=600, ge=0)

    #: Raise messages allowed per station and alert code within an hour
    #: (ADR-0047 §2.6).  Alerts over budget are still stored and shown; only
    #: their push is held until the budget allows, if still active.
    ALERT_CODE_BUDGET_PER_HOUR: int = Field(default=4, ge=1)

    #: Days the row of numbers of a report is kept.
    HISTORY_DAYS: int = Field(default=90, ge=1)

    #: Channels for messages: one Apprise URL each, separated by spaces or line
    #: breaks.  Empty: a message is written to the log only.  A URL holds its
    #: channel's secret and is never logged.
    NOTIFY_URLS: str = ""

    #: Address of the Console, for the link in a message.
    PUBLIC_URL: str | None = None

    #: Language of the messages.
    LANGUAGE: Literal["en", "de"] = "en"

    @field_validator("ADMIN_HOSTNAMES")
    @classmethod
    def _host_names(cls, value: str) -> str:
        names = [admin_host_name(entry) for entry in value.split(",")]
        return ",".join(names)

    @model_validator(mode="after")
    def _two_ports(self) -> FleetServerSettings:
        if self.PORT == self.ADMIN_PORT != 0:
            raise ValueError("PORT and ADMIN_PORT must differ: they are two listeners")
        return self

    @property
    def admin_hostnames(self) -> frozenset[str]:
        """The checked entries of ``ADMIN_HOSTNAMES``."""
        return frozenset(self.ADMIN_HOSTNAMES.split(","))

    @property
    def admin_on_every_address(self) -> bool:
        """Whether reading and administration listen on every interface."""
        return self.ADMIN_HOST.strip() in EVERY_ADDRESS

    @property
    def silent_after(self) -> timedelta:
        """``SILENT_AFTER_S`` as a duration."""
        return timedelta(seconds=self.SILENT_AFTER_S)

    @property
    def stalled_after(self) -> timedelta:
        """``STALLED_AFTER_S`` as a duration."""
        return timedelta(seconds=self.STALLED_AFTER_S)

    @property
    def alert_resolve_hold(self) -> timedelta:
        """``ALERT_RESOLVE_HOLD_S`` as a duration."""
        return timedelta(seconds=self.ALERT_RESOLVE_HOLD_S)
