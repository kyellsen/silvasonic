"""Pydantic settings for the Controller service.

All fields read from ``SILVASONIC_*`` environment variables at startup.
Unknown ``SILVASONIC_*`` variables (including legacy container-era variables
such as ``SILVASONIC_CONTROLLER_MODE`` or ``SILVASONIC_REDIS_URL`` that an
existing station's environment may still carry) are ignored so the Controller
starts cleanly in its single native mode.
"""

from pydantic_settings import BaseSettings, SettingsConfigDict


class ControllerSettings(BaseSettings):
    """Controller service configuration from environment variables.

    All fields are populated from ``SILVASONIC_*`` environment variables
    with sensible defaults for development.
    """

    model_config = SettingsConfigDict(env_prefix="SILVASONIC_", extra="ignore")

    # --- Service Infrastructure ---

    # Optional TCP port when SILVASONIC_HEALTH_HTTP_ENABLED=true (off by default).
    CONTROLLER_PORT: int = 9100

    # --- Status File Heartbeat ---

    # How often (seconds) to refresh <runtime>/controller/status.json.
    # Range: 1-60.  Default 10 is a good balance.
    HEARTBEAT_INTERVAL_S: float = 10.0

    # --- Reconciliation Loop ---

    # How often (seconds) the controller reconciles hardware, Recorder configs,
    # and worker activation markers.
    # Range: 0.5-10.  Default 1.0 is responsive without busy-looping.
    RECONCILE_INTERVAL_S: float = 1.0

    # How long (seconds) to wait before marking a missing microphone disconnected.
    # Debounces momentary USB hotplugging or 'flapping'.
    # Default: 3.0 allows for quick ALSA reinits without removing the Recorder config.
    DEVICE_OFFLINE_GRACE_PERIOD_S: float = 3.0

    # --- Logging: Two-Phase Strategy ---
    # Phase 1 (Startup): Every event is logged individually for operator confidence.
    # Phase 2 (Steady State): Events are accumulated into periodic summaries.

    # Duration (seconds) of the detailed startup logging phase.
    # After this period, logging switches to periodic summaries.
    # Range: 60-600.  Default 300 (5 min) covers typical boot + first recording.
    CONTROLLER_LOG_STARTUP_S: float = 300.0

    # Interval (seconds) between steady-state log summaries.
    # Each summary includes reconciliation stats, Recorder/worker counts, and uptime.
    # Range: 60-3600.  Default 300 (5 min) provides regular visibility.
    CONTROLLER_LOG_SUMMARY_INTERVAL_S: float = 300.0

    # --- Background Monitor Intervals ---

    # How often (seconds) to check SQLite connectivity.
    # Range: 5-60.  Default 10 keeps status reporting responsive.
    CONTROLLER_MONITOR_POLL_INTERVAL_S: float = 10.0
