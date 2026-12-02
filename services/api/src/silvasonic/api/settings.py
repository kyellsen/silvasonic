"""Infrastructure settings of the API service, from ``SILVASONIC_*`` variables."""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class ApiSettings(BaseSettings):
    """What the API needs before it starts.

    The database file comes from ``silvasonic.core.settings.DatabaseSettings``
    (``SILVASONIC_DB_PATH``), as for every service with database access.
    """

    model_config = SettingsConfigDict(env_prefix="SILVASONIC_")

    #: Listen port inside the container; compose pins it (port_allocation.md).
    API_PORT: int = 8000

    #: Redis for the heartbeat (ADR-0019).
    REDIS_URL: str = "redis://redis:6379/0"

    #: Seconds between heartbeats.
    HEARTBEAT_INTERVAL_S: float = 10.0

    #: A path on the filesystem that holds the recordings; ``GET /storage``
    #: reports its usage, as the Janitor measures it.
    API_STORAGE_PATH: Path = Path("/data/recorder")
