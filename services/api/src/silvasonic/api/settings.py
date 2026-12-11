"""Infrastructure settings of the API service, from ``SILVASONIC_*`` variables."""

import ipaddress
import os
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from silvasonic.core.schemas.network import DEFAULT_SOCKET

type TrustedProxyNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

#: The contract in a checkout of the repository; the image sets its own path.
_REPOSITORY_CONTRACT = Path(__file__).resolve().parents[5] / "docs" / "api" / "openapi.yaml"


def parse_trusted_proxies(value: str) -> tuple[TrustedProxyNetwork, ...]:
    """Parse comma-separated IP addresses or CIDR networks for ``SILVASONIC_API_TRUSTED_PROXIES``.

    An empty or whitespace-only string returns ``()`` (trust no proxy).  Any
    malformed or empty comma-separated entry raises :class:`ValueError` naming
    ``SILVASONIC_API_TRUSTED_PROXIES``.
    """
    stripped = value.strip()
    if not stripped:
        return ()
    networks: list[TrustedProxyNetwork] = []
    for raw_entry in stripped.split(","):
        entry = raw_entry.strip()
        if not entry:
            raise ValueError(
                "SILVASONIC_API_TRUSTED_PROXIES contains an empty entry; "
                "use comma-separated IP addresses or CIDR networks."
            )
        try:
            networks.append(ipaddress.ip_network(entry, strict=True))
        except ValueError:
            raise ValueError(
                f"SILVASONIC_API_TRUSTED_PROXIES entry {entry!r} is not a valid IP address "
                "or CIDR network."
            ) from None
    return tuple(networks)


def setup_code_path_from_env() -> Path | None:
    """Read ``SILVASONIC_API_SETUP_CODE_PATH`` without validating unrelated HTTP settings."""
    raw = os.environ.get("SILVASONIC_API_SETUP_CODE_PATH")
    if raw is None or not raw.strip():
        return None
    return Path(raw)


class ApiSettings(BaseSettings):
    """What the API needs before it starts.

    The database file comes from ``silvasonic.core.settings.DatabaseSettings``
    (``SILVASONIC_DB_PATH``), as for every service with database access.
    """

    model_config = SettingsConfigDict(env_prefix="SILVASONIC_")

    #: Listen port inside the container; compose pins it (port_allocation.md).
    API_PORT: int = 8000

    #: Redis for the live log lines (ADR-0022), and for the heartbeat where
    #: there is no runtime directory (ADR-0019).
    REDIS_URL: str = "redis://redis:6379/0"

    #: Seconds between heartbeats.
    HEARTBEAT_INTERVAL_S: float = 10.0

    #: The runtime directory (ADR-0041 §5): the API reads every service's
    #: status file there.  Unset, it reads the Redis keys instead.
    RUNTIME_PATH: Path | None = None

    #: A path on the filesystem that holds the recordings; ``GET /storage``
    #: reports its usage, as the Janitor measures it.
    API_STORAGE_PATH: Path = Path("/data/recorder")

    #: The Recorder workspace, mounted read-only: ``recordings.raw_path`` and
    #: ``processed_path`` are relative to it.
    API_RECORDINGS_PATH: Path = Path("/data/recorder")

    #: Holds one read-only workspace per analyzer, named after it
    #: (``/data/birdnet``): clips and species pictures are relative to that.
    API_ANALYZER_WORKSPACES_PATH: Path = Path("/data")

    #: Seconds a read of the services' heartbeats may take.
    API_STATUS_TIMEOUT_S: float = 1.0

    #: Seconds the analyzers' reading (the analysis alerts, the status's
    #: ``analysis.pending_count``) is reused before the database is read again.
    API_ANALYSIS_REFRESH_S: float = 60.0

    #: The most detections ``GET /detections/export`` writes into one file;
    #: an export that matches more is refused before it starts.  It bounds
    #: how long one download keeps the API reading: 250 000 rows stream in
    #: about 10 s on a workstation and an estimated minute in the API
    #: container on the station (half a core of a Raspberry Pi 5).
    API_EXPORT_MAX_ROWS: int = Field(default=250_000, ge=1)

    #: Seconds one export may stream before it is aborted: a paused or
    #: stalled download would otherwise hold the station's only export slot
    #: as long as its connection lives.  Ten times the estimated minute of a
    #: full file on the station.
    API_EXPORT_DEADLINE_S: float = Field(default=600.0, gt=0)

    #: Accept domain changes (``PATCH /modules/{id}``, ``PATCH /detections/{id}``,
    #: ``PATCH /station``, ``PATCH /microphones/{id}``, ``PATCH /settings/{section}``,
    #: ``/network``).  Does not govern setup, auth or user-management writes
    #: (``POST /setup``, ``/auth/*``, ``/users``), which use ``app.state.auth_writers``
    #: unconditionally.  Off until sign-in with roles is enforced on domain routes
    #: (ADR-0034): on, domain writes sit behind the Gateway's single per-installation
    #: login (``silvasonic.api.writes``).
    API_WRITES_ENABLED: bool = False

    #: The network helper's socket (ADR-0048), mounted into this container
    #: only.  Without it every ``/network`` operation answers
    #: ``503 network_unavailable``.
    NETWORK_HELPER_SOCKET: Path = DEFAULT_SOCKET

    #: The Station API contract: its ``planned`` operations answer
    #: ``module_unavailable``.
    API_CONTRACT_PATH: Path = _REPOSITORY_CONTRACT

    #: Live log lines kept in memory for ``GET /logs`` (the newest; ADR-0022).
    #: A line can hold several KB, so at most 2000 in the API's 256 MB.
    API_LOG_BUFFER_LINES: int = Field(default=1000, ge=1, le=2_000)

    #: Live log streams (``GET /logs/stream``) open at once; one more is ``429``.
    API_LOG_STREAMS_MAX: int = Field(default=4, ge=1, le=32)

    #: Seconds between the comment lines that keep an idle log stream open
    #: through proxies.
    API_LOG_HEARTBEAT_S: float = Field(default=15.0, gt=0, le=60)

    #: Path to the station's unique setup code file (mode 0600, ADR-0034 §5.1).
    #: Created by the installer or ``python -m silvasonic.api.setup_code`` and
    #: deleted once the first administrator claims the station.
    API_SETUP_CODE_PATH: Path | None = None

    #: Comma-separated IP addresses or CIDR networks of reverse proxies trusted
    #: to supply ``X-Forwarded-For``, ``X-Forwarded-Proto`` and
    #: ``X-Forwarded-Host`` (M-4).  Empty means trust no proxy headers at all.
    API_TRUSTED_PROXIES: str = ""

    #: Path where the API writes the station-owned ``fleet-agent`` Bearer token
    #: file (mode 0600, ADR-0034 §5.2).  When unset, no token is issued and no
    #: background retry task is started.
    API_FLEET_TOKEN_PATH: Path | None = None

    #: Default maximum request body size in bytes under ``/api/v1`` (64 KiB, M-5).
    API_AUTH_BODY_MAX_BYTES: int = Field(default=65_536, ge=1024, le=1_048_576)

    #: Seconds between background auth retention pruning passes (default 1 hour).
    API_RETENTION_INTERVAL_S: float = Field(default=3600.0, gt=0, allow_inf_nan=False)

    @field_validator("API_SETUP_CODE_PATH", "API_FLEET_TOKEN_PATH", mode="before")
    @classmethod
    def _empty_optional_path_is_none(cls, value: object) -> object:
        """Treat empty or whitespace-only env values as unset instead of ``Path('.')``."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("API_TRUSTED_PROXIES")
    @classmethod
    def _validate_trusted_proxies(cls, value: str) -> str:
        """Validate comma-separated IP addresses/CIDRs at startup (M-4)."""
        parse_trusted_proxies(value)
        return value.strip()

    @property
    def trusted_proxy_networks(self) -> tuple[TrustedProxyNetwork, ...]:
        """Parsed IPv4/IPv6 networks from :attr:`API_TRUSTED_PROXIES`."""
        return parse_trusted_proxies(self.API_TRUSTED_PROXIES)
