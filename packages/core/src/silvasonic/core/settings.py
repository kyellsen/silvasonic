"""Database location loaded from environment variables (ADR-0037, ADR-0042)."""

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from silvasonic.core.database.location import DEFAULT_DB_PATH, database_path

__all__ = ["DEFAULT_DB_PATH", "DatabaseSettings"]


class DatabaseSettings(BaseSettings):
    """Where the station database file lives.

    Honours ``SILVASONIC_DB_PATH`` first, then ``SILVASONIC_DATA_ROOT``
    (``<data_root>/database/silvasonic.db``), and falls back to the legacy
    container path ``/data/database/silvasonic.db`` (ADR-0042 §2.4).
    """

    SILVASONIC_DB_PATH: Path = Field(default_factory=database_path)

    @field_validator("SILVASONIC_DB_PATH", mode="before")
    @classmethod
    def _empty_db_path_uses_resolver(cls, value: object) -> object:
        """Treat an empty/whitespace ``SILVASONIC_DB_PATH`` as unset."""
        if isinstance(value, str) and not value.strip():
            return database_path()
        return value

    @property
    def database_url(self) -> str:
        """SQLAlchemy URL of the database file (async ``aiosqlite`` driver)."""
        return f"sqlite+aiosqlite:///{self.SILVASONIC_DB_PATH}"

    model_config = SettingsConfigDict(env_prefix="", case_sensitive=True)
