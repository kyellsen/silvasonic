"""Shared timing constants for Silvasonic services.

Centralises values that are used identically across multiple modules
so they stay DRY and easy to find.
"""

from __future__ import annotations

DEFAULT_LOG_STARTUP_S: float = 300.0
"""Default duration (seconds) for the initial verbose logging phase (Two-Phase Logging)."""

DEFAULT_LOG_SUMMARY_INTERVAL_S: float = 300.0
"""Default interval (seconds) for steady-state summary logs (Two-Phase Logging)."""
