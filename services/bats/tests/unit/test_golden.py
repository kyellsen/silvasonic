"""The front end and the trigger against the golden values of the original code."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from silvasonic.bats.analysis import read_mono
from silvasonic.bats.spectrogram import mel_power, segment, window_starts
from silvasonic.bats.trigger import frame_levels, window_levels
from silvasonic.core.schemas.bats import BatsSettings

FIXTURES = Path(__file__).parent.parent / "fixtures"
GOLDEN: dict[str, Any] = json.loads((FIXTURES / "golden_bsgbat_r1.json").read_text())
AUDIO = FIXTURES / GOLDEN["audio"]["file"]
#: Largest difference to the original's segment found on 19 recordings: 3.6e-6.
SEGMENT_ATOL = 1e-5


@pytest.fixture(scope="module")
def mel() -> np.ndarray:
    return mel_power(read_mono(AUDIO))


@pytest.mark.unit
class TestGoldenFrontEnd:
    """The segment the model gets is the one the authors' librosa code builds."""

    def test_fixture_is_the_recorded_file(self) -> None:
        assert hashlib.sha256(AUDIO.read_bytes()).hexdigest() == GOLDEN["audio"]["sha256"]

    def test_segment_bin_means(self, mel: np.ndarray) -> None:
        ours = segment(mel, GOLDEN["segment_start_frame"])
        np.testing.assert_allclose(ours.mean(axis=0), GOLDEN["segment_bin_mean"], atol=SEGMENT_ATOL)

    def test_segment_frame_means(self, mel: np.ndarray) -> None:
        ours = segment(mel, GOLDEN["segment_start_frame"])
        np.testing.assert_allclose(
            ours.mean(axis=1), GOLDEN["segment_frame_mean"], atol=SEGMENT_ATOL
        )

    def test_segment_cells(self, mel: np.ndarray) -> None:
        ours = segment(mel, GOLDEN["segment_start_frame"])
        for frame, mel_bin, value in GOLDEN["segment_cells"]:
            assert ours[frame, mel_bin] == pytest.approx(value, abs=SEGMENT_ATOL), (frame, mel_bin)


@pytest.mark.unit
class TestGoldenTrigger:
    """Regression values: a change of the trigger's levels is a decision, not an accident."""

    def test_window_starts(self, mel: np.ndarray) -> None:
        assert window_starts(len(mel)) == GOLDEN["trigger_window_starts"]

    def test_levels(self, mel: np.ndarray) -> None:
        settings = BatsSettings()
        levels = window_levels(
            frame_levels(mel, settings.trigger_min_frequency_hz), window_starts(len(mel))
        )
        np.testing.assert_allclose(levels, GOLDEN["trigger_levels_db"], atol=1e-3)
        assert min(levels) >= settings.trigger_threshold_db, "a real call must trigger"
