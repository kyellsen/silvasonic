"""Settings of the Fleet-Agent, from ``SILVASONIC_FLEET_*`` variables (ADR-0047 §2.2).

A station without a fleet does not run the service at all (compose profile
``fleet``).  Where it runs with an address or a token that does not do,
it stays up and does nothing but say so (:func:`load_settings`): a
container that exits would be restarted without pause.  Neither is read
again while it runs.
"""

import ipaddress
import os
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import (
    AliasChoices,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

#: The prefix every station token carries; another one is a token of something else.
TOKEN_PREFIX = "sft_"


def is_local_host(host: str) -> bool:
    """Whether ``host`` names a machine in the station's own network.

    A loopback or private address, ``localhost``, or a name without a dot:
    a container on the compose network or a machine on the LAN.  A name
    with a dot may be public and is not trusted with plain HTTP.
    """
    if host == "localhost" or (host and "." not in host and ":" not in host):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_private


class ServiceSettings(BaseSettings):
    """What the service needs to run at all: its health endpoint and heartbeat."""

    # A refused value never appears in the error: it may be the token.
    model_config = SettingsConfigDict(env_prefix="SILVASONIC_FLEET_", hide_input_in_errors=True)

    #: Port of the health endpoint.
    AGENT_PORT: int = 9300

    #: Redis for the heartbeat, the station's variable.
    REDIS_URL: str = Field(
        default="redis://localhost:6379/0",
        validation_alias=AliasChoices("SILVASONIC_REDIS_URL", "REDIS_URL"),
    )

    #: Seconds between two heartbeats.
    HEARTBEAT_INTERVAL_S: float = Field(
        default=10.0,
        validation_alias=AliasChoices("SILVASONIC_HEARTBEAT_INTERVAL_S", "HEARTBEAT_INTERVAL_S"),
    )


class FleetAgentSettings(ServiceSettings):
    """What the Fleet-Agent needs to report."""

    #: Address of the fleet server, e.g. ``https://fleet.example.org``.
    URL: str

    #: The station token (``sft_…``), created on the fleet server.
    TOKEN: SecretStr

    #: Seconds between two reports, before the jitter of ±10 %.
    REPORT_INTERVAL_S: float = Field(default=60.0, ge=60.0)

    #: Accept ``http://`` for a server in the station's own network: a home
    #: machine in the LAN, or a desk test.
    ALLOW_HTTP: bool = False

    #: The Station API as this container reaches it.
    STATION_API_URL: str = "http://api:8000"

    #: Path to the station-owned viewer token file issued by the API (ADR-0034 §5.2).
    #: Defaults to ``<SILVASONIC_RUNTIME_PATH>/api/fleet-agent.token`` when
    #: ``SILVASONIC_RUNTIME_PATH`` is set.
    STATION_TOKEN_FILE: Path | None = None

    @field_validator("URL")
    @classmethod
    def _without_trailing_slash(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @field_validator("TOKEN")
    @classmethod
    def _is_a_station_token(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith(TOKEN_PREFIX):
            # The value itself stays out of the message: it may be a secret of something else.
            raise ValueError(f"is no station token: it does not start with {TOKEN_PREFIX}")
        return value

    @model_validator(mode="after")
    def _default_station_token_file(self) -> FleetAgentSettings:
        if self.STATION_TOKEN_FILE is None:
            runtime_path = os.environ.get("SILVASONIC_RUNTIME_PATH", "").strip()
            if runtime_path:
                self.STATION_TOKEN_FILE = Path(runtime_path) / "api" / "fleet-agent.token"
        return self

    @model_validator(mode="after")
    def _https_unless_local(self) -> FleetAgentSettings:
        parts = urlsplit(self.URL)
        if parts.scheme == "https" and parts.hostname:
            return self
        if parts.scheme == "http" and parts.hostname:
            if not self.ALLOW_HTTP:
                raise ValueError("URL: http:// needs SILVASONIC_FLEET_ALLOW_HTTP=true")
            if not is_local_host(parts.hostname):
                raise ValueError("URL: http:// is accepted for the station's own network only")
            return self
        raise ValueError("URL: an https:// address of the fleet server is needed")


def describe(error: ValidationError) -> str:
    """The refused settings by name and reason, without a value: one may be the token."""
    parts = []
    for entry in error.errors(include_input=False, include_url=False):
        where = ".".join(str(part) for part in entry["loc"])
        parts.append(f"{where}: {entry['msg']}" if where else entry["msg"])
    return "; ".join(parts)


def load_settings() -> tuple[ServiceSettings, FleetAgentSettings | None, str | None]:
    """The settings from the environment, or the reason they do not do.

    Returns:
        What the service needs to run; the settings to report with, or
        ``None``; and, if ``None``, why.
    """
    try:
        settings = FleetAgentSettings()  # from the environment
    except ValidationError as exc:
        return ServiceSettings(), None, describe(exc)
    return settings, settings, None
