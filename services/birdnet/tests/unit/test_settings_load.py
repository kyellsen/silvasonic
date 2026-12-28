"""A stored setting the model rejects does not end the BirdNET worker."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.birdnet import service as birdnet_service
from silvasonic.birdnet.service import BirdNETService
from silvasonic.core.schemas.birdnet_models import BY_QUALITY
from silvasonic.core.schemas.settings import BirdnetSettings, StationSettings
from structlog.testing import CapturingLogger

STATION = {"name": "Garten", "latitude": 53.5, "longitude": 10.0}


@pytest.fixture
def service(tmp_path: Path) -> BirdNETService:
    with patch.dict(
        "os.environ",
        {
            "SILVASONIC_INSTANCE_ID": "birdnet-test",
            "SILVASONIC_WORKSPACE_DIR": str(tmp_path),
            "SILVASONIC_RECORDINGS_DIR": str(tmp_path / "recorder"),
        },
    ):
        return BirdNETService()


@pytest.fixture
def logged(monkeypatch: pytest.MonkeyPatch) -> CapturingLogger:
    """The module's logger itself: capture_logs() misses a logger cached earlier."""
    recorded = CapturingLogger()
    monkeypatch.setattr(birdnet_service, "log", recorded)
    return recorded


def _stored(monkeypatch: pytest.MonkeyPatch, rows: dict[str, Any]) -> None:
    """Let ``get_session`` hand out ``settings`` rows with these values."""
    result = MagicMock()
    result.scalars.return_value = [
        SimpleNamespace(section=section, value=value) for section, value in rows.items()
    ]
    session = MagicMock()
    session.execute = AsyncMock(return_value=result)

    @asynccontextmanager
    async def get_session() -> AsyncGenerator[MagicMock]:
        yield session

    monkeypatch.setattr(birdnet_service, "get_session", get_session)


def _events(logged: CapturingLogger, name: str) -> list[dict[str, Any]]:
    return [
        call.kwargs
        for call in logged.calls
        if call.method_name == "error" and call.args and call.args[0] == name
    ]


@pytest.mark.unit
class TestInvalidStoredSettings:
    """The worker analyses on: the values in use, or the defaults at a start."""

    async def test_rejected_section_starts_on_its_defaults(
        self, service: BirdNETService, monkeypatch: pytest.MonkeyPatch, logged: CapturingLogger
    ) -> None:
        """``min_confidence: 0.0`` once ended the worker with "config not loaded"."""
        _stored(monkeypatch, {"birdnet": {"min_confidence": 0.0}, "station": STATION})

        await service.load_config()

        assert service.birdnet_config == BirdnetSettings()
        assert service.station_config == StationSettings.model_validate(STATION)
        assert _events(logged, "birdnet.settings_invalid") == [
            {
                "section": "birdnet",
                "errors": [
                    {
                        "field": "min_confidence",
                        "error": "Input should be greater than or equal to 0.01",
                    }
                ],
                "replaced": "fields",
                "running_on": "defaults",
            }
        ]

    async def test_rejected_station_keeps_the_valid_birdnet_section(
        self, service: BirdNETService, monkeypatch: pytest.MonkeyPatch, logged: CapturingLogger
    ) -> None:
        """One section at fault does not throw away the other."""
        _stored(
            monkeypatch,
            {"birdnet": {"min_confidence": 0.4}, "station": {**STATION, "latitude": "north"}},
        )

        await service.load_config()

        assert service.birdnet_config == BirdnetSettings(min_confidence=0.4)
        assert service.station_config == StationSettings.model_validate(
            {**STATION, "latitude": None}
        )
        assert [event["section"] for event in _events(logged, "birdnet.settings_invalid")] == [
            "station"
        ]

    async def test_rejected_change_keeps_the_values_in_use(
        self, service: BirdNETService, monkeypatch: pytest.MonkeyPatch, logged: CapturingLogger
    ) -> None:
        """A refresh that reads a rejected value goes on with what it analysed with."""
        _stored(monkeypatch, {"birdnet": {"min_confidence": 0.4}, "station": STATION})
        await service.load_config()
        _stored(monkeypatch, {"birdnet": {"min_confidence": 0.0}, "station": STATION})

        await service.load_config()

        assert service.birdnet_config == BirdnetSettings(min_confidence=0.4)
        [event] = _events(logged, "birdnet.settings_invalid")
        assert event["running_on"] == "values in use"

    async def test_a_value_above_a_tightened_bound_costs_only_its_field(
        self, service: BirdNETService, monkeypatch: pytest.MonkeyPatch, logged: CapturingLogger
    ) -> None:
        """``thread_count: 8`` stored before the bound of 4: the other values stay."""
        stored = {"model": "birdnet-plus-3.0-10k-bnl", "min_confidence": 0.4, "thread_count": 8}
        _stored(monkeypatch, {"birdnet": stored, "station": STATION})

        await service.load_config()

        assert service.birdnet_config == BirdnetSettings(
            model="birdnet-plus-3.0-10k-bnl", min_confidence=0.4
        )
        [event] = _events(logged, "birdnet.settings_invalid")
        assert [error["field"] for error in event["errors"]] == ["thread_count"]
        assert event["replaced"] == "fields"

    async def test_a_rejected_field_takes_its_value_in_use(
        self, service: BirdNETService, monkeypatch: pytest.MonkeyPatch, logged: CapturingLogger
    ) -> None:
        """At a refresh the rejected field keeps what the worker runs with."""
        _stored(monkeypatch, {"birdnet": {"thread_count": 2}, "station": STATION})
        await service.load_config()
        _stored(
            monkeypatch, {"birdnet": {"thread_count": 8, "min_confidence": 0.4}, "station": STATION}
        )

        await service.load_config()

        assert service.birdnet_config == BirdnetSettings(thread_count=2, min_confidence=0.4)

    async def test_valid_sections_are_read_as_stored(
        self, service: BirdNETService, monkeypatch: pytest.MonkeyPatch, logged: CapturingLogger
    ) -> None:
        """The fallback is for rejected values only; a missing section is the defaults."""
        _stored(monkeypatch, {"birdnet": {"min_confidence": 0.4, "overlap_s": 1.5}})

        await service.load_config()

        assert service.birdnet_config == BirdnetSettings(min_confidence=0.4, overlap_s=1.5)
        assert service.station_config == StationSettings()
        assert logged.calls == []


@pytest.mark.unit
class TestStartWithoutSettings:
    """A database that could not be read at the start does not end the worker either."""

    async def test_run_starts_on_defaults_and_says_so(
        self, service: BirdNETService, monkeypatch: pytest.MonkeyPatch, logged: CapturingLogger
    ) -> None:
        """Nothing loaded: the defaults, named in one error, then the engine starts."""
        service.station_config = StationSettings.model_validate(STATION)
        reached_engine = MagicMock(side_effect=RuntimeError("stop at the engine"))
        monkeypatch.setattr(birdnet_service, "verify_files", reached_engine)
        # The failed start holds until the shutdown, which is already set
        service._shutdown_event.set()

        await service.run()

        assert [c.args[0].key for c in reached_engine.call_args_list] == [m.key for m in BY_QUALITY]
        assert service.birdnet_config == BirdnetSettings()
        assert service.station_config == StationSettings.model_validate(STATION)
        assert _events(logged, "birdnet.settings_unavailable") == [
            {"sections": ["birdnet"], "running_on": "defaults"}
        ]
