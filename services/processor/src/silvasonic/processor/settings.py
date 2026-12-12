"""Processor service environment settings.

Infrastructure-level settings read from environment variables (Tier 1, .env
or native ``/etc/silvasonic/station.env``).  Runtime-tunable settings
(Janitor thresholds, Indexer intervals) are read from the ``storage`` section
of the ``settings`` table via ``StorageSettings`` (schemas/settings.py) on
startup — see ``ProcessorService.load_config()``.
"""

from __future__ import annotations

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings
from silvasonic.core.enrichment.enrichment_task import (
    POLL_INTERVAL_S as DEFAULT_ENRICHMENT_POLL_INTERVAL_S,
)
from silvasonic.core.paths import analyzer_dir, processor_dir, recorder_dir


class ProcessorEnvSettings(BaseSettings):
    """Environment variables for the Processor service.

    All fields are populated from ``SILVASONIC_*`` environment variables.
    Workspace directories resolve through :mod:`silvasonic.core.paths`:
    explicit ``SILVASONIC_<NAME>_DIR`` > ``<SILVASONIC_DATA_ROOT>/<subpath>`` >
    legacy container ``/data/...`` default (Ruling E-5).
    """

    model_config = {"env_prefix": "SILVASONIC_"}

    # --- Service Infrastructure ---

    # TCP port for the /healthy endpoint (compose.yml exposes this; unused when
    # SILVASONIC_HEALTH_HTTP_ENABLED=false in native systemd units).
    PROCESSOR_PORT: int = 9200

    # Redis connection URL for heartbeats (empty disables Redis cleanly).
    REDIS_URL: str = "redis://localhost:6379/0"

    # --- Heartbeat ---

    # How often (seconds) to publish a heartbeat / status update.
    # Lower = faster dashboard updates, higher = less traffic.
    # Range: 1-60.  Default 10 is a good balance.
    HEARTBEAT_INTERVAL_S: float = 10.0

    # --- Workspace Paths (ADR-0042 §2.4, E-5) ---

    # Path to Recorder workspace (mounted read-write — Janitor delete authority)
    RECORDINGS_DIR: str = Field(default_factory=lambda: str(recorder_dir()))

    # Path to Processor workspace (read-write — internal state)
    PROCESSOR_DIR: str = Field(default_factory=lambda: str(processor_dir()))

    # Analyzer workspaces for sole species portrait caching (ADR-0042 §2.10)
    BIRDNET_DIR: str = Field(default_factory=lambda: str(analyzer_dir("birdnet")))
    BATS_DIR: str = Field(default_factory=lambda: str(analyzer_dir("bats")))

    # --- Species Portrait Enrichment (ADR-0042 §2.10) ---

    # How often (seconds) the background enrichment task polls SQLite for new
    # un-enriched species rows across analyzers.
    ENRICHMENT_POLL_INTERVAL_S: float = Field(
        default=DEFAULT_ENRICHMENT_POLL_INTERVAL_S,
        gt=0.0,
    )

    # --- Logging: Two-Phase Strategy ---
    # Phase 1 (Startup): Every event is logged individually.
    # Phase 2 (Steady State): Events are accumulated into periodic summaries.

    # Duration (seconds) of the detailed startup logging phase.
    # Range: 60-600.  Default 300 (5 min).
    PROCESSOR_LOG_STARTUP_S: float = 300.0

    # Interval (seconds) between steady-state log summaries.
    # Range: 60-3600.  Default 300 (5 min).
    PROCESSOR_LOG_SUMMARY_INTERVAL_S: float = 300.0

    @field_validator("RECORDINGS_DIR", mode="before")
    @classmethod
    def _empty_recordings_dir_uses_resolver(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return str(recorder_dir())
        return value

    @field_validator("PROCESSOR_DIR", mode="before")
    @classmethod
    def _empty_processor_dir_uses_resolver(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return str(processor_dir())
        return value

    @field_validator("BIRDNET_DIR", mode="before")
    @classmethod
    def _empty_birdnet_dir_uses_resolver(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return str(analyzer_dir("birdnet"))
        return value

    @field_validator("BATS_DIR", mode="before")
    @classmethod
    def _empty_bats_dir_uses_resolver(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return str(analyzer_dir("bats"))
        return value
