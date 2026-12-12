"""Settings of the Fleet-Agent, from systemd credentials and env vars (ADR-0047, ADR-0042).

On native systemd units, the fleet station token (``sft_…``) is delivered via
``LoadCredential=fleet-token`` (``<CREDENTIALS_DIRECTORY>/fleet-token``),
falling back to ``SILVASONIC_FLEET_TOKEN`` for container tests and local
development (Ruling E-4, E-5).  Where the service runs with an address or a
token that does not do, it stays up in degraded state and says so in
``status.json`` (:func:`load_settings`) instead of crash-looping.  Neither is
read again while it runs.
"""

from __future__ import annotations

import contextlib
import ipaddress
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import (
    AliasChoices,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic.fields import FieldInfo
from pydantic_core import PydanticCustomError
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

#: The prefix every station token carries; another one is a token of something else.
TOKEN_PREFIX = "sft_"

#: Environment variable set by systemd when ``LoadCredential=`` is active.
CREDENTIALS_DIR_ENV = "CREDENTIALS_DIRECTORY"

#: Credential filename under ``CREDENTIALS_DIRECTORY`` carrying the ``sft_`` fleet token.
FLEET_TOKEN_CREDENTIAL_NAME = "fleet-token"

#: Maximum bytes read from the systemd credential file.
MAX_CREDENTIAL_BYTES = 4096


@dataclass(frozen=True, slots=True)
class _CredentialLoadError:
    """Internal marker for a failed credential-file read, carrying only a redacted reason."""

    reason: str


def _read_credential_token() -> str | _CredentialLoadError | None:
    """Read ``<CREDENTIALS_DIRECTORY>/fleet-token`` safely, or ``None`` if absent.

    Returns:
        The stripped token string when the credential file exists and is valid
        UTF-8, ``None`` when ``CREDENTIALS_DIRECTORY`` is unset/blank or the
        file does not exist (allowing fallback to ``SILVASONIC_FLEET_TOKEN``),
        or a :class:`_CredentialLoadError` carrying a redacted reason when the
        credential exists or cannot be accessed safely.
    """
    cred_dir = os.environ.get(CREDENTIALS_DIR_ENV, "").strip()
    if not cred_dir:
        return None

    cred_file = Path(cred_dir) / FLEET_TOKEN_CREDENTIAL_NAME
    cred_label = f"{CREDENTIALS_DIR_ENV}/{FLEET_TOKEN_CREDENTIAL_NAME}"
    fd: int | None = None
    try:
        fd = os.open(cred_file, os.O_RDONLY | os.O_NONBLOCK)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return _CredentialLoadError(f"credential at {cred_label} is not a regular file")
        if info.st_size > MAX_CREDENTIAL_BYTES:
            return _CredentialLoadError(f"credential at {cred_label} exceeds maximum size")
        chunks: list[bytes] = []
        remaining = MAX_CREDENTIAL_BYTES
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        if remaining == 0 and os.read(fd, 1):
            return _CredentialLoadError(f"credential at {cred_label} exceeds maximum size")
    except FileNotFoundError:
        if cred_file.is_symlink():
            return _CredentialLoadError(f"cannot read {cred_label}: broken symlink")
        return None
    except OSError as exc:
        return _CredentialLoadError(f"cannot read {cred_label}: {exc.__class__.__name__}")
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)

    try:
        token = b"".join(chunks).decode("utf-8").strip()
    except UnicodeDecodeError:
        return _CredentialLoadError(f"credential at {cred_label} is not valid UTF-8")

    if not token:
        return _CredentialLoadError(f"credential at {cred_label} is empty")
    return token


class _FleetCredentialSettingsSource(PydanticBaseSettingsSource):
    """Settings source reading ``TOKEN`` from ``CREDENTIALS_DIRECTORY/fleet-token``."""

    def get_field_value(
        self, field: FieldInfo, field_name: str
    ) -> tuple[Any, str, bool]:  # pragma: no cover - unused by __call__
        """Required abstract method; values are supplied directly by :meth:`__call__`."""
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        """Return ``{"TOKEN": ...}`` when the credential file is present or broken."""
        loaded = _read_credential_token()
        if loaded is None:
            return {}
        return {"TOKEN": loaded}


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

    #: Path to the station-owned API token file (``sst_…``, ADR-0034 §5.2).
    #: Unset, the agent omits ``Authorization`` on Station API requests.
    STATION_TOKEN_PATH: Path | None = None

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Read ``TOKEN`` from ``CREDENTIALS_DIRECTORY/fleet-token`` ahead of env vars."""
        return (
            init_settings,
            _FleetCredentialSettingsSource(settings_cls),
            env_settings,
            dotenv_settings,
            file_secret_settings,
        )

    @field_validator("STATION_TOKEN_PATH", mode="before")
    @classmethod
    def _empty_station_token_path_is_none(cls, value: object) -> object:
        """Treat empty or whitespace-only env values as unset instead of ``Path('.')``."""
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator("URL")
    @classmethod
    def _without_trailing_slash(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @field_validator("TOKEN", mode="before")
    @classmethod
    def _check_credential_load_error(cls, value: object) -> object:
        if isinstance(value, _CredentialLoadError):
            raise PydanticCustomError("credential_error", "{reason}", {"reason": value.reason})
        return value

    @field_validator("TOKEN")
    @classmethod
    def _is_a_station_token(cls, value: SecretStr) -> SecretStr:
        secret = value.get_secret_value()
        if not secret.startswith(TOKEN_PREFIX):
            # The value itself stays out of the message: it may be a secret of something else.
            raise ValueError(f"is no station token: it does not start with {TOKEN_PREFIX}")
        if not secret.isascii() or any(
            ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in secret
        ):
            raise ValueError("is no station token: contains whitespace or control characters")
        return value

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
