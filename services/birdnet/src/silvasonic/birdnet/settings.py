"""Environment configuration for the BirdNET background worker."""

from __future__ import annotations

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from silvasonic.core.heartbeat import DEFAULT_HEARTBEAT_INTERVAL_S
from silvasonic.core.paths import analyzer_dir, models_dir, recorder_dir
from silvasonic.core.worker_marker import MARKER_POLL_INTERVAL_S


class BirdnetEnvSettings(BaseSettings):
    """Environment configuration for the BirdNET background worker."""

    model_config = SettingsConfigDict(
        env_prefix="SILVASONIC_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    INSTANCE_ID: str = "birdnet"
    REDIS_URL: str = "redis://localhost:6379/0"
    HEARTBEAT_INTERVAL_S: float = DEFAULT_HEARTBEAT_INTERVAL_S
    WORKSPACE_DIR: str = Field(default_factory=lambda: str(analyzer_dir("birdnet")))

    # Worker orchestration timings
    DB_RETRY_INTERVAL_S: float = 5.0
    POLLING_INTERVAL_S: float = 2.0

    # Path to Recorder workspace (explicit env > SILVASONIC_DATA_ROOT/recorder > /data/recorder)
    RECORDINGS_DIR: str = Field(default_factory=lambda: str(recorder_dir()))

    # Directory holding pinned BirdNET model weights and label tables
    # (explicit env > SILVASONIC_MODELS_DIR/birdnet > DATA_ROOT/models/birdnet > /app/models)
    BIRDNET_MODEL_DIR: str = Field(default_factory=lambda: str(models_dir("birdnet")))

    # The model the Controller chose with the worker's memory limit
    # (SILVASONIC_BIRDNET_MODEL); unset, the ``model`` setting decides.
    BIRDNET_MODEL: str | None = None

    # Presence-only worker activation marker (ADR-0042 §2.5, Ruling E-1; off by default for E-5)
    WORKER_MARKER_REQUIRED: bool = False
    MARKER_POLL_INTERVAL_S: float = MARKER_POLL_INTERVAL_S
    WORKER_MARKERS_DIR: str | None = None

    @field_validator("WORKSPACE_DIR", mode="before")
    @classmethod
    def _default_empty_workspace_dir(cls, value: object) -> object:
        """Treat an empty ``SILVASONIC_WORKSPACE_DIR`` as unset."""
        if isinstance(value, str) and not value.strip():
            return str(analyzer_dir("birdnet"))
        return value

    @field_validator("RECORDINGS_DIR", mode="before")
    @classmethod
    def _default_empty_recordings_dir(cls, value: object) -> object:
        """Treat an empty ``SILVASONIC_RECORDINGS_DIR`` as unset."""
        if isinstance(value, str) and not value.strip():
            return str(recorder_dir())
        return value

    @field_validator("BIRDNET_MODEL_DIR", mode="before")
    @classmethod
    def _default_empty_model_dir(cls, value: object) -> object:
        """Treat an empty ``SILVASONIC_BIRDNET_MODEL_DIR`` as unset."""
        if isinstance(value, str) and not value.strip():
            return str(models_dir("birdnet"))
        return value
