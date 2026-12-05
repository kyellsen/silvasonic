"""Settings of the fleet server, from ``SILVASONIC_FLEET_SERVER_*`` variables.

The periods, the history and the channels are the questions ADR-0047 leaves
to the operator; each default is that ADR's recommendation.
"""

from datetime import timedelta
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class FleetServerSettings(BaseSettings):
    """What the fleet server needs before it starts."""

    model_config = SettingsConfigDict(env_prefix="SILVASONIC_FLEET_SERVER_")

    #: Listen port inside the container; a reverse proxy stands in front of it.
    PORT: int = 8000

    #: The server's own database file. Its directory must exist.
    DB_PATH: Path = Path("/data/fleet/fleet.db")

    #: Seconds without a report until a station is silent.
    SILENT_AFTER_S: float = Field(default=900, gt=0)

    #: Seconds without a segment, by the station's clock, until a microphone is stalled.
    STALLED_AFTER_S: float = Field(default=900, gt=0)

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

    @property
    def silent_after(self) -> timedelta:
        """``SILENT_AFTER_S`` as a duration."""
        return timedelta(seconds=self.SILENT_AFTER_S)

    @property
    def stalled_after(self) -> timedelta:
        """``STALLED_AFTER_S`` as a duration."""
        return timedelta(seconds=self.STALLED_AFTER_S)
