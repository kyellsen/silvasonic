"""Unit tests for GET /station software.slot and configurable device-tree root (ND6 R5, R7)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from silvasonic.api.routes import station as station_route
from silvasonic.api.settings import ApiSettings
from silvasonic.core.schemas import api as v1


@pytest.mark.unit
class TestStationSlotSchemaAndReader:
    """Validate StationSlot model and uncached /run/silvasonic-slot/status.json reader (R5)."""

    def test_station_software_slot_is_optional_and_accepts_a_or_b(self) -> None:
        """StationSoftware.slot defaults to None and accepts valid StationSlot values."""
        without_slot = v1.StationSoftware(version="0.14.0", api_version=v1.API_VERSION)
        assert without_slot.slot is None

        slot_a = v1.StationSlot(booted="a", accepted=False)
        sw = v1.StationSoftware(version="0.14.0", api_version=v1.API_VERSION, slot=slot_a)
        assert sw.model_dump() == {
            "version": "0.14.0",
            "api_version": v1.API_VERSION,
            "slot": {"booted": "a", "accepted": False},
        }

        with pytest.raises(ValidationError):
            v1.StationSlot.model_validate({"booted": "c", "accepted": True})

    def test_read_slot_status_missing_returns_none(self, tmp_path: Path) -> None:
        assert station_route.read_slot_status(tmp_path / "missing.json") is None

    def test_read_slot_status_valid_and_not_cached(self, tmp_path: Path) -> None:
        status_path = tmp_path / "status.json"
        status_path.write_text(
            json.dumps({"schema_version": 1, "slot": "a", "accepted": False}),
            encoding="utf-8",
        )
        assert station_route.read_slot_status(status_path) == v1.StationSlot(
            booted="a", accepted=False
        )

        # Updating the file changes the next read immediately (never cached).
        status_path.write_text(
            json.dumps({"schema_version": 1, "slot": "b", "accepted": True}),
            encoding="utf-8",
        )
        assert station_route.read_slot_status(status_path) == v1.StationSlot(
            booted="b", accepted=True
        )

    @pytest.mark.parametrize(
        "payload",
        [
            "{not json",
            "[]",
            json.dumps({"schema_version": 2, "slot": "a", "accepted": True}),
            json.dumps({"schema_version": True, "slot": "a", "accepted": True}),
            json.dumps({"slot": "a", "accepted": True}),
            json.dumps({"schema_version": 1, "slot": "c", "accepted": True}),
            json.dumps({"schema_version": 1, "slot": "a", "accepted": "true"}),
            json.dumps({"schema_version": 1, "slot": "a", "accepted": 1}),
            json.dumps({"schema_version": 1, "slot": "a"}),
        ],
    )
    def test_read_slot_status_malformed_returns_none(self, tmp_path: Path, payload: str) -> None:
        status_path = tmp_path / "status.json"
        status_path.write_text(payload, encoding="utf-8")
        assert station_route.read_slot_status(status_path) is None

    def test_read_slot_status_refuses_symlink_and_directory(self, tmp_path: Path) -> None:
        real = tmp_path / "real.json"
        real.write_text(
            json.dumps({"schema_version": 1, "slot": "a", "accepted": True}),
            encoding="utf-8",
        )
        link = tmp_path / "link.json"
        link.symlink_to(real)
        assert station_route.read_slot_status(link) is None

        subdir = tmp_path / "dir.json"
        subdir.mkdir()
        assert station_route.read_slot_status(subdir) is None


@pytest.mark.unit
class TestDeviceTreeAndSlotStatusSettings:
    """R5 & R7: ApiSettings configures device-tree root and slot status path."""

    def test_slot_dt_root_defaults_to_proc_device_tree_and_honors_env(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("SILVASONIC_SLOT_DT_ROOT", raising=False)
        assert Path("/proc/device-tree") == ApiSettings().SLOT_DT_ROOT

        monkeypatch.setenv("SILVASONIC_SLOT_DT_ROOT", "   ")
        assert Path("/proc/device-tree") == ApiSettings().SLOT_DT_ROOT

        monkeypatch.setenv("SILVASONIC_SLOT_DT_ROOT", str(tmp_path))
        assert tmp_path == ApiSettings().SLOT_DT_ROOT

    def test_slot_status_path_defaults_and_honors_env(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("SILVASONIC_SLOT_STATUS_PATH", raising=False)
        assert Path("/run/silvasonic-slot/status.json") == ApiSettings().SLOT_STATUS_PATH

        monkeypatch.setenv("SILVASONIC_SLOT_STATUS_PATH", "   ")
        assert Path("/run/silvasonic-slot/status.json") == ApiSettings().SLOT_STATUS_PATH

        custom = tmp_path / "status.json"
        monkeypatch.setenv("SILVASONIC_SLOT_STATUS_PATH", str(custom))
        assert custom == ApiSettings().SLOT_STATUS_PATH

    def test_hardware_status_path_defaults_and_honors_env(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("SILVASONIC_HARDWARE_STATUS_PATH", raising=False)
        assert Path("/run/silvasonic-hardware/status.json") == ApiSettings().HARDWARE_STATUS_PATH

        monkeypatch.setenv("SILVASONIC_HARDWARE_STATUS_PATH", "   ")
        assert Path("/run/silvasonic-hardware/status.json") == ApiSettings().HARDWARE_STATUS_PATH

        custom = tmp_path / "hw-status.json"
        monkeypatch.setenv("SILVASONIC_HARDWARE_STATUS_PATH", str(custom))
        assert custom == ApiSettings().HARDWARE_STATUS_PATH


@pytest.mark.unit
class TestHardwareExpectedMicrophonesReader:
    """Validate uncached /run/silvasonic-hardware/status.json reader (mic2 D3)."""

    def test_missing_file_returns_none(self, tmp_path: Path) -> None:
        assert station_route.read_expected_microphones(tmp_path / "missing.json") is None

    def test_valid_values_and_not_cached(self, tmp_path: Path) -> None:
        status_path = tmp_path / "status.json"
        status_path.write_text(
            json.dumps({"schema_version": 1, "microphones": {"expected": 2}}),
            encoding="utf-8",
        )
        assert station_route.read_expected_microphones(status_path) == 2

        status_path.write_text(
            json.dumps({"schema_version": 1, "microphones": {"expected": 0}}),
            encoding="utf-8",
        )
        assert station_route.read_expected_microphones(status_path) == 0

        status_path.write_text(
            json.dumps({"schema_version": 1, "microphones": {"expected": None}}),
            encoding="utf-8",
        )
        assert station_route.read_expected_microphones(status_path) is None

    @pytest.mark.parametrize(
        "payload",
        [
            "{not json",
            "[]",
            json.dumps({"schema_version": 2, "microphones": {"expected": 1}}),
            json.dumps({"schema_version": True, "microphones": {"expected": 1}}),
            json.dumps({"microphones": {"expected": 1}}),
            json.dumps({"schema_version": 1}),
            json.dumps({"schema_version": 1, "microphones": None}),
            json.dumps({"schema_version": 1, "microphones": []}),
            json.dumps({"schema_version": 1, "microphones": {}}),
            json.dumps({"schema_version": 1, "microphones": {"expected": True}}),
            json.dumps({"schema_version": 1, "microphones": {"expected": "1"}}),
            json.dumps({"schema_version": 1, "microphones": {"expected": 1.5}}),
            json.dumps({"schema_version": 1, "microphones": {"expected": -1}}),
        ],
    )
    def test_malformed_or_unknown_version_returns_none(self, tmp_path: Path, payload: str) -> None:
        status_path = tmp_path / "status.json"
        status_path.write_text(payload, encoding="utf-8")
        assert station_route.read_expected_microphones(status_path) is None

    def test_refuses_symlink_directory_and_oversized_file(self, tmp_path: Path) -> None:
        real = tmp_path / "real.json"
        real.write_text(
            json.dumps({"schema_version": 1, "microphones": {"expected": 1}}),
            encoding="utf-8",
        )
        link = tmp_path / "link.json"
        link.symlink_to(real)
        assert station_route.read_expected_microphones(link) is None

        subdir = tmp_path / "dir.json"
        subdir.mkdir()
        assert station_route.read_expected_microphones(subdir) is None

        huge = tmp_path / "huge.json"
        huge.write_text(
            json.dumps({"schema_version": 1, "microphones": {"expected": 1}, "pad": "x" * 70_000}),
            encoding="utf-8",
        )
        assert station_route.read_expected_microphones(huge) is None

    def test_huge_integer_returns_none_without_raising(self, tmp_path: Path) -> None:
        status_path = tmp_path / "status.json"
        status_path.write_text(
            '{"schema_version": 1, "microphones": {"expected": ' + "9" * 5000 + "}}",
            encoding="utf-8",
        )
        assert station_route.read_expected_microphones(status_path) is None
