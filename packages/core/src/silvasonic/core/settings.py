"""Database location loaded from environment variables (ADR-0037)."""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict
from silvasonic.core.database.location import DEFAULT_DB_PATH


class DatabaseSettings(BaseSettings):
    """Where the station database file lives.

    Every service with database access mounts the same host directory at
    the same path, so the default works inside every container.
    """

    SILVASONIC_DB_PATH: Path = DEFAULT_DB_PATH

    @property
    def database_url(self) -> str:
        """SQLAlchemy URL of the database file (async ``aiosqlite`` driver)."""
        return f"sqlite+aiosqlite:///{self.SILVASONIC_DB_PATH}"

    model_config = SettingsConfigDict(env_prefix="", case_sensitive=True)
