"""Environment configuration every analysis worker shares."""

from __future__ import annotations

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from silvasonic.core.heartbeat import DEFAULT_HEARTBEAT_INTERVAL_S
from silvasonic.core.paths import recorder_dir
from silvasonic.core.worker_marker import MARKER_POLL_INTERVAL_S


class WorkerEnvSettings(BaseSettings):
    """Environment of an analysis worker; a worker adds its own fields and defaults."""

    model_config = SettingsConfigDict(
        env_prefix="SILVASONIC_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    INSTANCE_ID: str
    REDIS_URL: str = "redis://localhost:6379/0"
    HEARTBEAT_INTERVAL_S: float = DEFAULT_HEARTBEAT_INTERVAL_S
    WORKSPACE_DIR: str

    # Worker orchestration timings
    DB_RETRY_INTERVAL_S: float = 5.0
    POLLING_INTERVAL_S: float = 2.0

    # Path to Recorder workspace (explicit env > SILVASONIC_DATA_ROOT/recorder > /data/recorder)
    RECORDINGS_DIR: str = Field(default_factory=lambda: str(recorder_dir()))

    # Presence-only worker activation marker (ADR-0042 §2.5, Ruling E-1; off by default for E-5)
    WORKER_MARKER_REQUIRED: bool = False
    MARKER_POLL_INTERVAL_S: float = MARKER_POLL_INTERVAL_S
    WORKER_MARKERS_DIR: str | None = None

    @field_validator("RECORDINGS_DIR", mode="before")
    @classmethod
    def _default_empty_recordings_dir(cls, value: object) -> object:
        """Treat an empty ``SILVASONIC_RECORDINGS_DIR`` as unset."""
        if isinstance(value, str) and not value.strip():
            return str(recorder_dir())
        return value
