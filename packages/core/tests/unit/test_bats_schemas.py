"""Unit tests for the contracts of the bat analysis worker."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from silvasonic.core import schemas
from silvasonic.core.schemas.analysis import ANALYZER_MODULES
from silvasonic.core.schemas.bats import BatsDetectionDetails, BatsSettings

SHA256 = "42f209d0e023785df31c12a4af3ff9fb4470fde5e25d42cd8d2ecc0f2505e0e6"


def _details(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "model_name": "BSG-BAT",
        "model_version": "0.21",
        "model_sha256": SHA256,
        "model_licence": "CC-BY-4.0",
        "min_confidence": 0.5,
        "window_count": 3,
        "mean_confidence": 0.8,
    }
    values.update(overrides)
    return values


@pytest.mark.unit
class TestAnalyzerModules:
    """The bat worker is an analyzer like BirdNET."""

    def test_bats_writes_analysis_state(self) -> None:
        assert "bats" in ANALYZER_MODULES
        assert "birdnet" in ANALYZER_MODULES

    def test_exported(self) -> None:
        assert schemas.BatsSettings is BatsSettings
        assert schemas.BatsDetectionDetails is BatsDetectionDetails


@pytest.mark.unit
class TestBatsSettings:
    """The ``bats`` section of the settings table."""

    def test_defaults(self) -> None:
        settings = BatsSettings()
        assert settings.min_confidence == 0.5
        assert settings.clip_padding_s == 0.25
        assert settings.thread_count == 1
        assert settings.processing_order == "oldest_first"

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
            {"processing_order": "random"},
        ],
    )
    def test_out_of_range_values_are_refused(self, values: dict[str, object]) -> None:
        with pytest.raises(ValidationError):
            BatsSettings.model_validate(values)

    def test_bounds_are_accepted(self) -> None:
        settings = BatsSettings(
            min_confidence=0.99, clip_padding_s=5.0, thread_count=4, processing_order="newest_first"
        )
        assert settings.thread_count == 4


@pytest.mark.unit
class TestBatsDetectionDetails:
    """The ``details`` of a bat detection carry the model's provenance (ADR-0046)."""

    def test_roundtrip(self) -> None:
        details = BatsDetectionDetails.model_validate(_details())
        assert details.model_dump() == _details()

    @pytest.mark.parametrize(
        "field", ["model_name", "model_version", "model_sha256", "model_licence"]
    )
    def test_provenance_is_required(self, field: str) -> None:
        values = _details()
        del values[field]
        with pytest.raises(ValidationError):
            BatsDetectionDetails.model_validate(values)

    @pytest.mark.parametrize("field", ["model_name", "model_version", "model_licence"])
    def test_provenance_is_not_empty(self, field: str) -> None:
        with pytest.raises(ValidationError):
            BatsDetectionDetails.model_validate(_details(**{field: ""}))

    @pytest.mark.parametrize(
        "sha256",
        ["", "42f209d0", SHA256.upper(), SHA256 + "0", SHA256[:-1] + "g", f"sha256:{SHA256}"],
    )
    def test_sha256_is_64_lowercase_hex_digits(self, sha256: str) -> None:
        with pytest.raises(ValidationError):
            BatsDetectionDetails.model_validate(_details(model_sha256=sha256))

    def test_a_pass_has_at_least_one_window(self) -> None:
        with pytest.raises(ValidationError):
            BatsDetectionDetails.model_validate(_details(window_count=0))
