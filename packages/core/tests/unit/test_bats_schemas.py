"""Unit tests for the contracts of the bat analysis worker."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from silvasonic.core import schemas
from silvasonic.core.schemas.analysis import ANALYZER_MODULES, AnalysisState
from silvasonic.core.schemas.bats import (
    TRIGGER_RULE,
    BatsAnalysisState,
    BatsDetectionDetails,
    BatsSettings,
)


def _details(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "min_confidence": 0.5,
        "window_count": 3,
        "mean_confidence": 0.8,
        "clip_start_s": 2.75,
        "clip_end_s": 4.274,
    }
    values.update(overrides)
    return values


def _analysed(
    *,
    detection_count: int = 0,
    activity_db: float = 1.0,
    windows: int = 19,
    windows_active: int = 0,
    trigger_min_frequency_hz: float = 15000.0,
) -> BatsAnalysisState:
    return BatsAnalysisState.analysed(
        detection_count=detection_count,
        activity_db=activity_db,
        windows=windows,
        windows_active=windows_active,
        trigger_min_frequency_hz=trigger_min_frequency_hz,
    )


@pytest.mark.unit
class TestAnalyzerModules:
    """The bat worker is an analyzer like BirdNET."""

    def test_bats_writes_analysis_state(self) -> None:
        assert "bats" in ANALYZER_MODULES
        assert "birdnet" in ANALYZER_MODULES

    def test_exported(self) -> None:
        assert schemas.BatsSettings is BatsSettings
        assert schemas.BatsDetectionDetails is BatsDetectionDetails
        assert schemas.BatsAnalysisState is BatsAnalysisState


@pytest.mark.unit
class TestBatsSettings:
    """The ``bats`` section of the settings table."""

    def test_defaults(self) -> None:
        settings = BatsSettings()
        assert settings.min_confidence == 0.5
        assert settings.clip_padding_s == 0.25
        assert settings.thread_count == 1
        assert settings.processing_order == "oldest_first"
        assert settings.trigger_threshold_db == 23.0
        assert settings.trigger_min_frequency_hz == 15000.0

    def test_empty_section_is_the_defaults(self) -> None:
        assert BatsSettings.model_validate({}) == BatsSettings()

    @pytest.mark.parametrize(
        "values",
        [
            {"min_confidence": 0.0},
            {"min_confidence": 1.0},
            {"clip_padding_s": -0.1},
            {"clip_padding_s": 5.1},
            {"thread_count": 0},
            {"thread_count": 5},
            {"processing_order": "random"},
            {"trigger_threshold_db": 2.9},
            {"trigger_threshold_db": 60.1},
            {"trigger_min_frequency_hz": 8999.0},
            {"trigger_min_frequency_hz": 100001.0},
        ],
    )
    def test_out_of_range_values_are_refused(self, values: dict[str, object]) -> None:
        with pytest.raises(ValidationError):
            BatsSettings.model_validate(values)

    def test_bounds_are_accepted(self) -> None:
        settings = BatsSettings(
            min_confidence=0.99,
            clip_padding_s=5.0,
            thread_count=4,
            processing_order="newest_first",
            trigger_threshold_db=60.0,
            trigger_min_frequency_hz=100000.0,
        )
        assert settings.thread_count == 4
        assert BatsSettings(trigger_threshold_db=3.0).trigger_threshold_db == 3.0
        assert BatsSettings(trigger_min_frequency_hz=9000.0).trigger_min_frequency_hz == 9000.0


@pytest.mark.unit
class TestBatsAnalysisState:
    """The ``bats`` entry of ``analysis_state`` keeps what the trigger found (ADR-0040)."""

    def test_analysed_with_activity(self) -> None:
        state = _analysed(activity_db=23.44, windows_active=3)
        assert (state.state, state.reason, state.detection_count) == ("done", None, 0)
        assert state.ultrasonic_activity is True
        assert state.activity_db == 23.4
        assert (state.windows, state.windows_active) == (19, 3)
        assert state.trigger_min_frequency_hz == 15000.0

    def test_analysed_without_activity(self) -> None:
        state = _analysed(activity_db=7.96, windows_active=0)
        assert state.ultrasonic_activity is False
        assert state.activity_db == 8.0

    def test_stored_entry(self) -> None:
        """The keys other services read by name."""
        entry = _analysed(
            detection_count=2, activity_db=31.0, windows_active=5, trigger_min_frequency_hz=17000.0
        ).to_json()
        assert set(entry) == {
            "state",
            "reason",
            "finished_at",
            "detection_count",
            "ultrasonic_activity",
            "activity_db",
            "windows",
            "windows_active",
            "trigger_min_frequency_hz",
            "trigger_rule",
        }
        assert entry["ultrasonic_activity"] is True
        assert entry["trigger_min_frequency_hz"] == 17000.0
        assert entry["finished_at"].endswith("Z")
        assert BatsAnalysisState.model_validate(entry).windows_active == 5

    def test_general_readers_still_read_the_entry(self) -> None:
        """The Station API reads every entry as an ``AnalysisState``."""
        entry = _analysed(detection_count=2, activity_db=31.0, windows_active=5).to_json()
        general = AnalysisState.model_validate(entry)
        assert (general.state, general.detection_count) == ("done", 2)

    def test_activity_is_required(self) -> None:
        """A ``done`` entry of this worker without the trigger's result is refused."""
        with pytest.raises(ValidationError):
            BatsAnalysisState.done(1)
        entry = AnalysisState.done(1).to_json()
        with pytest.raises(ValidationError):
            BatsAnalysisState.model_validate(entry)

    def test_window_counts_are_not_negative(self) -> None:
        entry = _analysed(windows=1).to_json()
        for field in ("windows", "windows_active"):
            with pytest.raises(ValidationError):
                BatsAnalysisState.model_validate({**entry, field: -1})

    def test_a_new_entry_names_the_current_trigger_rule(self) -> None:
        """The bounded floors are rule 3; its levels compare with none of rules 1 and 2."""
        assert TRIGGER_RULE == 3
        assert _analysed().to_json()["trigger_rule"] == 3

    def test_an_entry_without_a_trigger_rule_is_rule_1(self) -> None:
        """Entries written before the key existed hold levels of the plain floor alone."""
        entry = _analysed().to_json()
        del entry["trigger_rule"]
        assert BatsAnalysisState.model_validate(entry).trigger_rule == 1

    def test_trigger_rule_is_positive(self) -> None:
        entry = _analysed().to_json()
        with pytest.raises(ValidationError):
            BatsAnalysisState.model_validate({**entry, "trigger_rule": 0})

    def test_band_edge_is_required(self) -> None:
        """A level without its band cannot be compared with another."""
        entry = _analysed().to_json()
        del entry["trigger_min_frequency_hz"]
        with pytest.raises(ValidationError):
            BatsAnalysisState.model_validate(entry)
        with pytest.raises(ValidationError):
            BatsAnalysisState.model_validate({**entry, "trigger_min_frequency_hz": 0.0})


@pytest.mark.unit
class TestDoneEntryFields:
    """A reader takes a missing field for unknown, never for silent."""

    def test_a_silent_recording_names_both(self) -> None:
        entry = _analysed(detection_count=0, windows_active=0).to_json()
        assert entry["ultrasonic_activity"] is False
        assert entry["detection_count"] == 0

    @pytest.mark.parametrize("field", ["ultrasonic_activity", "detection_count"])
    def test_an_entry_without_one_is_refused(self, field: str) -> None:
        entry = _analysed().to_json()
        del entry[field]
        with pytest.raises(ValidationError):
            BatsAnalysisState.model_validate(entry)

    def test_detection_count_is_never_negative(self) -> None:
        with pytest.raises(ValidationError):
            BatsAnalysisState.model_validate({**_analysed().to_json(), "detection_count": -1})


@pytest.mark.unit
class TestBatsDetectionDetails:
    """What a bat pass was found with; ``detections.model_id`` names the model (ADR-0046)."""

    def test_roundtrip(self) -> None:
        details = BatsDetectionDetails.model_validate(_details())
        assert details.model_dump() == _details()

    def test_the_model_is_not_repeated(self) -> None:
        assert not [name for name in BatsDetectionDetails.model_fields if name.startswith("model")]

    def test_a_pass_has_at_least_one_window(self) -> None:
        with pytest.raises(ValidationError):
            BatsDetectionDetails.model_validate(_details(window_count=0))

    def test_without_a_clip_its_span_is_none(self) -> None:
        details = BatsDetectionDetails.model_validate(_details(clip_start_s=None, clip_end_s=None))
        assert (details.clip_start_s, details.clip_end_s) == (None, None)

    def test_a_row_older_than_the_clip_span_is_read(self) -> None:
        """Rows of the worker before 2026-12-06 have no span; both ends read as ``None``."""
        values = _details()
        del values["clip_start_s"], values["clip_end_s"]
        details = BatsDetectionDetails.model_validate(values)
        assert (details.clip_start_s, details.clip_end_s) == (None, None)

    @pytest.mark.parametrize(
        "span",
        [
            {"clip_start_s": None},
            {"clip_end_s": None},
            {"clip_start_s": -0.1},
            {"clip_start_s": 4.274},
            {"clip_start_s": 5.0},
        ],
    )
    def test_a_clip_span_that_is_no_span_is_refused(self, span: dict[str, object]) -> None:
        with pytest.raises(ValidationError):
            BatsDetectionDetails.model_validate(_details(**span))
