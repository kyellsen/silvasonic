"""Environment configuration for the bat analysis worker."""

from __future__ import annotations

from pydantic import Field, field_validator
from silvasonic.analysis.settings import WorkerEnvSettings
from silvasonic.core.paths import analyzer_dir, models_dir


class BatsEnvSettings(WorkerEnvSettings):
    """Environment configuration for the bat analysis worker."""

    INSTANCE_ID: str = "bats"
    WORKSPACE_DIR: str = Field(default_factory=lambda: str(analyzer_dir("bats")))

    # Directory that holds the model's weights
    # (explicit env > SILVASONIC_MODELS_DIR/bats > SILVASONIC_DATA_ROOT/models/bats > /app/models)
    BATS_MODEL_DIR: str = Field(default_factory=lambda: str(models_dir("bats")))

    @field_validator("WORKSPACE_DIR", mode="before")
    @classmethod
    def _default_empty_workspace_dir(cls, value: object) -> object:
        """Treat an empty ``SILVASONIC_WORKSPACE_DIR`` as unset."""
        if isinstance(value, str) and not value.strip():
            return str(analyzer_dir("bats"))
        return value

    @field_validator("BATS_MODEL_DIR", mode="before")
    @classmethod
    def _default_empty_model_dir(cls, value: object) -> object:
        """Treat an empty ``SILVASONIC_BATS_MODEL_DIR`` as unset."""
        if isinstance(value, str) and not value.strip():
            return str(models_dir("bats"))
        return value
