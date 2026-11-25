"""Unit tests for the recorder's stall timeout floor (K-07)."""

from __future__ import annotations

import json
import os
from unittest.mock import patch

import pytest
from silvasonic.recorder.settings import STALL_LATENCY_MARGIN_S, RecorderSettings

_ENV_KEYS = (
    "SILVASONIC_RECORDER_CONFIG_JSON",
    "SILVASONIC_RECORDER_WATCHDOG_CHECK_INTERVAL_S",
    "SILVASONIC_RECORDER_WATCHDOG_STALL_TIMEOUT_S",
)


def _settings(segment_duration_s: int | None, **env: str) -> RecorderSettings:
    """Build settings with an injected profile using ``segment_duration_s``."""
    values = dict(env)
    if segment_duration_s is not None:
        values["SILVASONIC_RECORDER_CONFIG_JSON"] = json.dumps(
            {
                "audio": {"sample_rate_hz": 48000},
                "stream": {"segment_duration_s": segment_duration_s},
            }
        )
    with patch.dict(os.environ, values):
        for key in _ENV_KEYS:  # ignore whatever the outer environment sets
            if key not in values:
                os.environ.pop(key, None)
        return RecorderSettings()


@pytest.mark.unit
class TestStallTimeoutFloor:
    """The stall timeout always covers one segment plus a margin."""

    def test_long_segments_raise_the_timeout(self) -> None:
        """120 s segments push the 60 s default above one segment."""
        timeout_s = _settings(120).RECORDER_WATCHDOG_STALL_TIMEOUT_S
        assert timeout_s == 120 + STALL_LATENCY_MARGIN_S
        assert timeout_s > 120

    def test_check_interval_does_not_inflate_the_floor(self) -> None:
        """A long check interval never slows stall detection for short segments."""
        settings = _settings(30, SILVASONIC_RECORDER_WATCHDOG_CHECK_INTERVAL_S="20")
        assert settings.RECORDER_WATCHDOG_STALL_TIMEOUT_S == 60.0

    def test_segments_up_to_fifty_seconds_keep_the_default(self) -> None:
        """The floor only applies once segment plus margin exceeds 60 s."""
        assert _settings(50).RECORDER_WATCHDOG_STALL_TIMEOUT_S == 60.0
        assert _settings(51).RECORDER_WATCHDOG_STALL_TIMEOUT_S == 51 + STALL_LATENCY_MARGIN_S

    def test_short_segments_keep_the_configured_timeout(self) -> None:
        """Shipped 10 s segments keep the 60 s default: detection is not slower."""
        assert _settings(10).RECORDER_WATCHDOG_STALL_TIMEOUT_S == 60.0

    def test_larger_configured_timeout_is_kept(self) -> None:
        """An operator timeout above the floor is left untouched."""
        settings = _settings(120, SILVASONIC_RECORDER_WATCHDOG_STALL_TIMEOUT_S="300")
        assert settings.RECORDER_WATCHDOG_STALL_TIMEOUT_S == 300.0

    def test_no_injected_config_keeps_the_default(self) -> None:
        """Without a profile the default timeout stays as configured."""
        assert _settings(None).RECORDER_WATCHDOG_STALL_TIMEOUT_S == 60.0
