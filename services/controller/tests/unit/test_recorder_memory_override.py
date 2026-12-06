"""Unit tests: the Recorder's memory override, the way back to 512m (ADR-0020 §2.1).

``SILVASONIC_RECORDER_MEMORY_LIMIT`` is typed by hand into a station's
``.env``.  A value Podman takes reaches every Recorder's spec; any other is
logged as an error, once per value, and the default runs, so a typo never
stops recording.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from silvasonic.controller import container_spec
from silvasonic.controller.container_spec import RecorderEnvConfig, build_recorder_spec
from structlog.testing import capture_logs

_DEFAULT = RecorderEnvConfig.model_fields["RECORDER_MEMORY_LIMIT"].default


def _microphone() -> MagicMock:
    microphone = MagicMock()
    microphone.hardware_id = "0869-0389-00000000034F"
    microphone.hardware = {"alsa_device": "hw:2,0", "usb_serial": "00000000034F"}
    return microphone


def _profile() -> MagicMock:
    profile = MagicMock()
    profile.slug = "ultramic_384_evo"
    profile.config = {"audio": {"sample_rate_hz": 384000, "channels": 1}}
    return profile


@pytest.fixture
def override(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setattr(container_spec, "_REPORTED_INVALID", set())
    monkeypatch.setenv("SILVASONIC_NETWORK", "test-net")
    monkeypatch.setenv("SILVASONIC_WORKSPACE_PATH", "/mnt/workspace")
    return monkeypatch


@pytest.mark.unit
class TestTheOverride:
    """A valid value is used as it is."""

    def test_it_reaches_the_recorder_spec(self, override: pytest.MonkeyPatch) -> None:
        override.setenv("SILVASONIC_RECORDER_MEMORY_LIMIT", "512m")

        assert build_recorder_spec(_microphone(), _profile()).memory_limit == "512m"

    @pytest.mark.parametrize("value", ["512m", "512M", "1g", "1G", "128m", "4096m", "4g"])
    def test_whole_mib_or_gib_from_the_floor_to_the_ceiling(
        self, override: pytest.MonkeyPatch, value: str
    ) -> None:
        override.setenv("SILVASONIC_RECORDER_MEMORY_LIMIT", value)

        with capture_logs() as logs:
            assert value == RecorderEnvConfig().RECORDER_MEMORY_LIMIT

        assert logs == []


@pytest.mark.unit
class TestATypo:
    """An invalid value falls back to the default, loudly; the start goes ahead."""

    @pytest.mark.parametrize(
        "value", ["512", "512 m", "0.5", "512mb", "", "half", "512m\n", "\u0665\u0661\u0662m"]
    )
    def test_invalid_falls_back(self, override: pytest.MonkeyPatch, value: str) -> None:
        override.setenv("SILVASONIC_RECORDER_MEMORY_LIMIT", value)

        with capture_logs() as logs:
            spec = build_recorder_spec(_microphone(), _profile())

        assert spec.memory_limit == _DEFAULT
        (event,) = [e for e in logs if e["event"] == "recorder.memory_limit_invalid"]
        assert event["log_level"] == "error"
        assert event["value"] == value
        assert event["used"] == _DEFAULT
        assert f"every Recorder runs with {_DEFAULT}" in event["consequence"]

    @pytest.mark.parametrize("value", ["127m", "64m", "0m", "0g"])
    def test_below_the_floor_falls_back(self, override: pytest.MonkeyPatch, value: str) -> None:
        override.setenv("SILVASONIC_RECORDER_MEMORY_LIMIT", value)

        with capture_logs() as logs:
            assert RecorderEnvConfig().RECORDER_MEMORY_LIMIT == _DEFAULT

        assert [e["value"] for e in logs if e["event"] == "recorder.memory_limit_invalid"] == [
            value
        ]

    @pytest.mark.parametrize("value", ["4097m", "5g", "99999999999g"])
    def test_above_the_ceiling_falls_back(self, override: pytest.MonkeyPatch, value: str) -> None:
        """A huge value would overflow Podman's byte count and fail every create."""
        override.setenv("SILVASONIC_RECORDER_MEMORY_LIMIT", value)

        with capture_logs() as logs:
            assert RecorderEnvConfig().RECORDER_MEMORY_LIMIT == _DEFAULT

        assert [e["value"] for e in logs if e["event"] == "recorder.memory_limit_invalid"] == [
            value
        ]


@pytest.mark.unit
class TestOnceAValue:
    """The spec is built per microphone and reconcile cycle; the error is logged once."""

    def test_the_next_builds_log_nothing(self, override: pytest.MonkeyPatch) -> None:
        override.setenv("SILVASONIC_RECORDER_MEMORY_LIMIT", "512 m")

        with capture_logs() as logs:
            for _ in range(3):
                assert build_recorder_spec(_microphone(), _profile()).memory_limit == _DEFAULT

        assert [e["value"] for e in logs if e["event"] == "recorder.memory_limit_invalid"] == [
            "512 m"
        ]

    def test_another_typo_is_logged_again(self, override: pytest.MonkeyPatch) -> None:
        with capture_logs() as logs:
            for value in ("512 m", "512 m", "512mb"):
                override.setenv("SILVASONIC_RECORDER_MEMORY_LIMIT", value)
                RecorderEnvConfig()

        assert [e["value"] for e in logs if e["event"] == "recorder.memory_limit_invalid"] == [
            "512 m",
            "512mb",
        ]
