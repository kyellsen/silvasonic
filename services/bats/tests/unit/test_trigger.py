"""Unit tests for the activity trigger."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest
from silvasonic.bats.spectrogram import (
    FRAME_S,
    N_MELS,
    SAMPLE_RATE,
    WINDOW_FRAMES,
    mel_power,
    window_starts,
)
from silvasonic.bats.trigger import (
    EXCESS_DB,
    MIN_FRAMES,
    active_frames,
    active_windows,
    noise_floor,
)


def _windows(samples: np.ndarray) -> tuple[list[int], list[bool]]:
    mel = mel_power(samples)
    starts = window_starts(len(mel))
    return starts, active_windows(active_frames(mel), starts)


@pytest.mark.unit
class TestNoiseFloor:
    """The noise floor of a mel bin is a low quantile of its power."""

    def test_one_value_per_mel_bin(self, synth: Any) -> None:
        floor = noise_floor(mel_power(synth.noise(1.0)))
        assert floor.shape == (N_MELS,)
        assert np.all(floor > 0)

    def test_short_calls_do_not_raise_it(self, synth: Any) -> None:
        quiet = noise_floor(mel_power(synth.noise(2.0, seed=3)))
        with_calls = noise_floor(mel_power(synth.with_calls(2.0, [0.2, 0.9, 1.5], seed=3)))
        assert with_calls == pytest.approx(quiet, rel=0.05)

    def test_survives_a_call_most_of_the_time(self) -> None:
        """A tone present 60 % of the time is still above the floor.

        A horseshoe bat calls with a duty cycle above one half; with the
        median as the floor it would be its own background.
        """
        rng = np.random.default_rng(5)
        samples = (rng.standard_normal(2 * SAMPLE_RATE) * 0.01).astype(np.float32)
        t = np.arange(len(samples)) / SAMPLE_RATE
        duty = (t % 0.05) < 0.03
        samples += (0.05 * np.sin(2 * np.pi * 80_000.0 * t) * duty).astype(np.float32)
        active = active_frames(mel_power(samples))
        assert 0.4 < active.mean() < 0.75


@pytest.mark.unit
class TestActiveFrames:
    """Frames with energy above the noise floor."""

    @pytest.mark.parametrize("seed", range(8))
    def test_noise_triggers_no_window(self, synth: Any, seed: int) -> None:
        """Stationary noise: a stray frame at most, never a window."""
        _, active = _windows(synth.noise(10.0, seed=seed))
        assert not any(active)

    def test_noise_level_does_not_matter(self, synth: Any) -> None:
        """The trigger is relative to the recording's own floor."""
        for level in (0.0005, 0.01, 0.3):
            _, active = _windows(synth.noise(5.0, seed=1, level=level))
            assert not any(active)

    def test_digital_silence_triggers_nothing(self) -> None:
        _, active = _windows(np.zeros(3 * SAMPLE_RATE, dtype=np.float32))
        assert not any(active)

    def test_call_is_found_where_it_is(self, synth: Any) -> None:
        samples = synth.with_calls(4.0, [2.0, 2.1])
        active = active_frames(mel_power(samples))
        frames = np.flatnonzero(active)
        assert len(frames) >= MIN_FRAMES
        assert np.all(np.abs(frames * FRAME_S - 2.05) < 0.1)

    def test_faint_call_is_not_dropped(self, synth: Any) -> None:
        """A call 8 dB below the default test call still passes."""
        samples = synth.with_calls(3.0, [1.0, 1.1, 1.2], level=0.02)
        _, active = _windows(samples)
        assert any(active)

    def test_steady_tone_is_background(self, synth: Any) -> None:
        """A constant carrier (a switching power supply) is its own floor."""
        samples = synth.noise(4.0, seed=2)
        t = np.arange(len(samples)) / SAMPLE_RATE
        samples = samples + (0.1 * np.sin(2 * np.pi * 60_000.0 * t)).astype(np.float32)
        _, active = _windows(samples)
        assert not any(active)

    def test_excess_is_in_decibels(self) -> None:
        """A cell must exceed its floor by ``EXCESS_DB`` to count."""
        mel = np.ones((100, N_MELS), dtype=np.float32)
        below = 10 ** ((EXCESS_DB - 0.5) / 10)
        above = 10 ** ((EXCESS_DB + 0.5) / 10)
        mel[10, 3:6] = below
        mel[20, 3:6] = above
        active = active_frames(mel)
        assert not active[10]
        assert active[20]

    def test_one_hot_cell_is_not_enough(self) -> None:
        mel = np.ones((100, N_MELS), dtype=np.float32)
        mel[20, 3] = 1000.0
        assert not active_frames(mel).any()


@pytest.mark.unit
class TestActiveWindows:
    """Windows with enough active frames."""

    def test_only_windows_that_hold_the_call(self, synth: Any) -> None:
        starts, active = _windows(synth.with_calls(10.0, [3.0, 3.1, 3.2, 3.3, 3.4]))
        hit = [start for start, is_active in zip(starts, active, strict=True) if is_active]
        # The calls lie in frames 1500 to 1702
        assert hit
        for start in hit:
            assert start <= 1702 and start + WINDOW_FRAMES > 1500
        assert len(hit) <= 4

    def test_single_active_frame_does_not_trigger(self) -> None:
        active = np.zeros(2000, dtype=bool)
        active[700] = True
        assert not any(active_windows(active, window_starts(2000)))

    def test_two_active_frames_trigger_their_windows(self) -> None:
        active = np.zeros(2000, dtype=bool)
        active[[700, 705]] = True
        starts = window_starts(2000)
        result = active_windows(active, starts)
        expected = [start <= 700 and start + WINDOW_FRAMES > 705 for start in starts]
        assert result == expected
        assert any(result)

    def test_window_beyond_the_recording(self) -> None:
        """A recording shorter than a window: the one window ends with it."""
        active = np.zeros(100, dtype=bool)
        active[[10, 11]] = True
        assert active_windows(active, [0]) == [True]
