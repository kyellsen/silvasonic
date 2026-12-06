"""Unit tests for merging analysis windows into bat passes."""

from __future__ import annotations

import numpy as np
import pytest
from silvasonic.bats.model import BACKGROUND, LABELS
from silvasonic.bats.passes import BatPass, merge_windows
from silvasonic.bats.spectrogram import STEP_FRAMES, WINDOW_FRAMES

PIP = LABELS.index("Pipistrellus pipistrellus")
NOC = LABELS.index("Nyctalus noctula")


def _probabilities(rows: list[dict[int, float]]) -> np.ndarray:
    out = np.zeros((len(rows), len(LABELS)), dtype=np.float32)
    for i, row in enumerate(rows):
        for label_index, probability in row.items():
            out[i, label_index] = probability
    return out


@pytest.mark.unit
class TestMergeWindows:
    """One detection per pass of a species."""

    def test_nothing_above_the_threshold(self) -> None:
        probabilities = _probabilities([{PIP: 0.4}, {PIP: 0.49}])
        assert merge_windows([0, 250], probabilities, 0.5, 5001) == []

    def test_single_window(self) -> None:
        (single,) = merge_windows([500], _probabilities([{PIP: 0.9}]), 0.5, 5001)
        assert isinstance(single, BatPass)
        assert (single.label_index, single.start_frame, single.end_frame) == (
            PIP,
            500,
            500 + WINDOW_FRAMES,
        )
        assert single.window_count == 1
        assert single.confidence == pytest.approx(0.9)
        assert single.mean_confidence == pytest.approx(0.9)

    def test_threshold_is_inclusive(self) -> None:
        passes = merge_windows([0], _probabilities([{PIP: 0.5}]), 0.5, 5001)
        assert len(passes) == 1

    def test_overlapping_windows_are_one_pass(self) -> None:
        """Six windows over three seconds: one animal, one detection."""
        starts = [i * STEP_FRAMES for i in range(6)]
        scores = [0.6, 0.8, 0.95, 0.9, 0.7, 0.55]
        passes = merge_windows(
            starts, _probabilities([{PIP: score} for score in scores]), 0.5, 5001
        )
        assert len(passes) == 1
        merged = passes[0]
        assert merged.start_frame == 0
        assert merged.end_frame == starts[-1] + WINDOW_FRAMES
        assert merged.window_count == 6
        assert merged.confidence == pytest.approx(0.95)
        assert merged.mean_confidence == pytest.approx(sum(scores) / 6)
        assert merged.peak_frame == starts[2], "the clip is cut around the strongest window"

    def test_the_first_of_equal_maxima_is_the_peak(self) -> None:
        starts = [0, 250, 500]
        passes = merge_windows(
            starts, _probabilities([{PIP: 0.7}, {PIP: 0.9}, {PIP: 0.9}]), 0.5, 5001
        )
        assert passes[0].peak_frame == 250

    def test_touching_windows_are_one_pass(self) -> None:
        """The next window starts where the previous ends: still one pass."""
        passes = merge_windows(
            [0, WINDOW_FRAMES], _probabilities([{PIP: 0.9}, {PIP: 0.9}]), 0.5, 5001
        )
        assert len(passes) == 1
        assert passes[0].window_count == 2

    def test_gap_splits_the_pass(self) -> None:
        """Windows that do not touch are two passes."""
        starts = [0, 250, 1000, 1250]
        passes = merge_windows(starts, _probabilities([{PIP: 0.9}] * 4), 0.5, 5001)
        assert [(p.start_frame, p.end_frame, p.window_count) for p in passes] == [
            (0, 250 + WINDOW_FRAMES, 2),
            (1000, 1250 + WINDOW_FRAMES, 2),
        ]

    def test_window_below_the_threshold_splits_only_with_a_gap(self) -> None:
        """A weak window between two strong ones that still overlap: one pass."""
        starts = [0, 250, 500]
        probabilities = _probabilities([{PIP: 0.9}, {PIP: 0.2}, {PIP: 0.9}])
        passes = merge_windows(starts, probabilities, 0.5, 5001)
        assert len(passes) == 1
        assert passes[0].window_count == 2
        assert passes[0].end_frame == 500 + WINDOW_FRAMES

    def test_windows_dropped_by_the_trigger_split_a_pass(self) -> None:
        """Only analysed windows are given: silence between them is a gap."""
        passes = merge_windows([0, 2000], _probabilities([{PIP: 0.9}] * 2), 0.5, 5001)
        assert len(passes) == 2

    def test_species_are_merged_separately(self) -> None:
        starts = [0, 250, 500]
        probabilities = _probabilities([{PIP: 0.9, NOC: 0.7}, {PIP: 0.9}, {PIP: 0.9, NOC: 0.8}])
        passes = merge_windows(starts, probabilities, 0.5, 5001)
        by_label = {p.label_index: p for p in passes}
        assert by_label[PIP].window_count == 3
        assert by_label[NOC].window_count == 2
        assert by_label[NOC].confidence == pytest.approx(0.8)

    def test_background_is_never_a_pass(self) -> None:
        probabilities = _probabilities([{BACKGROUND: 0.99}, {BACKGROUND: 0.99}])
        assert merge_windows([0, 250], probabilities, 0.5, 5001) == []

    def test_pass_ends_with_the_recording(self) -> None:
        """A short recording's zero-padded window does not reach past its end."""
        passes = merge_windows([0], _probabilities([{PIP: 0.9}]), 0.5, 200)
        assert passes[0].end_frame == 200

    def test_order_is_by_start_then_label(self) -> None:
        starts = [0, 2000]
        probabilities = _probabilities([{PIP: 0.9, NOC: 0.9}, {NOC: 0.9}])
        passes = merge_windows(starts, probabilities, 0.5, 5001)
        assert [(p.start_frame, p.label_index) for p in passes] == [
            (0, NOC),
            (0, PIP),
            (2000, NOC),
        ]

    def test_mismatched_lengths_are_refused(self) -> None:
        with pytest.raises(ValueError):
            merge_windows([0, 250, 500], _probabilities([{PIP: 0.9}] * 2), 0.5, 5001)
