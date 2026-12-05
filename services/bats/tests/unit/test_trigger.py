"""Unit tests for the activity trigger."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest
from silvasonic.bats.spectrogram import (
    F_MIN,
    FRAME_S,
    N_MELS,
    SAMPLE_RATE,
    WINDOW_FRAMES,
    mel_frequencies,
    mel_power,
    window_starts,
)
from silvasonic.bats.trigger import (
    LEVEL_FLOOR_DB,
    MIN_BINS,
    MIN_FRAMES,
    active_windows,
    band_start,
    frame_levels,
    noise_floor,
    window_levels,
)
from silvasonic.core.schemas.bats import BatsSettings

THRESHOLD_DB = BatsSettings().trigger_threshold_db


def _levels(samples: np.ndarray, min_frequency_hz: float = F_MIN) -> tuple[list[int], list[float]]:
    mel = mel_power(samples)
    starts = window_starts(len(mel))
    return starts, window_levels(frame_levels(mel, min_frequency_hz), starts)


def _windows(samples: np.ndarray, min_frequency_hz: float = F_MIN) -> tuple[list[int], list[bool]]:
    starts, levels = _levels(samples, min_frequency_hz)
    return starts, active_windows(levels, THRESHOLD_DB)


def _tone_bursts(frequency_hz: float, seconds: float = 3.0) -> np.ndarray:
    """Noise with three short tone bursts at one frequency."""
    rng = np.random.default_rng(11)
    samples = (rng.standard_normal(int(seconds * SAMPLE_RATE)) * 0.01).astype(np.float32)
    t = np.arange(len(samples)) / SAMPLE_RATE
    for at in (1.0, 1.1, 1.2):
        burst = (t >= at) & (t < at + 0.01)
        samples[burst] += (0.05 * np.sin(2 * np.pi * frequency_hz * t[burst])).astype(np.float32)
    return samples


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
        active = frame_levels(mel_power(samples), F_MIN) >= THRESHOLD_DB
        assert 0.4 < active.mean() < 0.75


@pytest.mark.unit
class TestFrameLevels:
    """How far a frame rises above the noise floor."""

    def test_level_is_the_excess_in_decibels(self) -> None:
        """Cells 20 dB above a flat floor give the frame a level of 20 dB."""
        mel = np.ones((100, N_MELS), dtype=np.float32)
        mel[20, 3:6] = 100.0
        levels = frame_levels(mel, F_MIN)
        assert levels[20] == pytest.approx(20.0, abs=1e-4)
        assert levels[10] == pytest.approx(0.0, abs=1e-4)

    def test_one_hot_cell_is_not_enough(self) -> None:
        """The level is what ``MIN_BINS`` cells reach, not the strongest one."""
        assert MIN_BINS == 2
        mel = np.ones((100, N_MELS), dtype=np.float32)
        mel[20, 3] = 1000.0
        assert frame_levels(mel, F_MIN)[20] == pytest.approx(0.0, abs=1e-4)

    def test_weaker_of_two_cells_sets_the_level(self) -> None:
        mel = np.ones((100, N_MELS), dtype=np.float32)
        mel[20, 3] = 1000.0
        mel[20, 9] = 10.0
        assert frame_levels(mel, F_MIN)[20] == pytest.approx(10.0, abs=1e-4)

    def test_level_follows_each_bins_own_floor(self) -> None:
        """A loud bin is not active for being loud: the floor is per bin."""
        mel = np.ones((100, N_MELS), dtype=np.float32)
        mel[:, 40:44] = 500.0
        assert np.all(np.abs(frame_levels(mel, F_MIN)) < 1e-3)

    def test_digital_silence_has_the_lowest_level(self) -> None:
        levels = frame_levels(np.zeros((50, N_MELS), dtype=np.float32), F_MIN)
        assert np.all(levels == LEVEL_FLOOR_DB)

    def test_lowest_level_does_not_depend_on_the_log_kernel(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The AVX-512 ``log10`` of numpy returns the floor one float32 step too low."""
        log10 = np.log10
        monkeypatch.setattr(
            np, "log10", lambda values: np.nextafter(log10(values), np.float32(-np.inf))
        )
        levels = frame_levels(np.zeros((50, N_MELS), dtype=np.float32), F_MIN)
        assert np.all(levels == LEVEL_FLOOR_DB)

    def test_no_frames(self) -> None:
        assert frame_levels(np.zeros((0, N_MELS), dtype=np.float32), F_MIN).shape == (0,)

    def test_call_is_found_where_it_is(self, synth: Any) -> None:
        samples = synth.with_calls(4.0, [2.0, 2.1])
        levels = frame_levels(mel_power(samples), F_MIN)
        frames = np.flatnonzero(levels >= THRESHOLD_DB)
        assert len(frames) >= MIN_FRAMES
        assert np.all(np.abs(frames * FRAME_S - 2.05) < 0.1)


@pytest.mark.unit
class TestBand:
    """The lower edge of the band the trigger listens in."""

    def test_models_band_edge_keeps_every_bin(self) -> None:
        assert band_start(F_MIN) == 0
        assert band_start(0.0) == 0

    def test_first_bin_centred_at_or_above_the_edge(self) -> None:
        centres = mel_frequencies(N_MELS + 2)[1:-1]
        first = band_start(20_000.0)
        assert centres[first] >= 20_000.0
        assert centres[first - 1] < 20_000.0

    def test_enough_bins_are_always_left(self) -> None:
        assert band_start(1e9) == N_MELS - MIN_BINS

    def test_sound_below_the_edge_does_not_trigger(self) -> None:
        """A bush-cricket at 12 kHz with the band starting at 20 kHz."""
        samples = _tone_bursts(12_000.0)
        assert any(_windows(samples)[1])
        assert not any(_windows(samples, min_frequency_hz=20_000.0)[1])

    def test_sound_above_the_edge_still_triggers(self) -> None:
        samples = _tone_bursts(45_000.0)
        assert any(_windows(samples, min_frequency_hz=20_000.0)[1])


@pytest.mark.unit
class TestWindowLevels:
    """The level of an analysis window."""

    def test_level_is_what_two_frames_reach(self) -> None:
        assert MIN_FRAMES == 2
        levels = np.zeros(2000, dtype=np.float32)
        levels[700] = 30.0
        levels[705] = 18.0
        starts = window_starts(2000)
        result = window_levels(levels, starts)
        for start, level in zip(starts, result, strict=True):
            holds_both = start <= 700 and start + WINDOW_FRAMES > 705
            assert level == pytest.approx(18.0 if holds_both else 0.0)

    def test_single_strong_frame_does_not_raise_it(self) -> None:
        levels = np.zeros(2000, dtype=np.float32)
        levels[700] = 40.0
        assert window_levels(levels, window_starts(2000)) == pytest.approx([0.0] * 7)

    def test_window_beyond_the_recording(self) -> None:
        """A recording shorter than a window: the one window ends with it."""
        levels = np.zeros(100, dtype=np.float32)
        levels[[10, 11]] = 25.0
        assert window_levels(levels, [0]) == pytest.approx([25.0])

    def test_window_too_short_for_two_frames(self) -> None:
        assert window_levels(np.full(1, 50.0, dtype=np.float32), [0]) == [LEVEL_FLOOR_DB]


@pytest.mark.unit
class TestActiveWindows:
    """Windows whose level reaches the threshold."""

    def test_threshold_is_reached_or_not(self) -> None:
        assert active_windows([15.9, 16.0, 16.1, LEVEL_FLOOR_DB], 16.0) == [
            False,
            True,
            True,
            False,
        ]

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

    def test_only_windows_that_hold_the_call(self, synth: Any) -> None:
        starts, active = _windows(synth.with_calls(10.0, [3.0, 3.1, 3.2, 3.3, 3.4]))
        hit = [start for start, is_active in zip(starts, active, strict=True) if is_active]
        # The calls lie in frames 1500 to 1702
        assert hit
        for start in hit:
            assert start <= 1702 and start + WINDOW_FRAMES > 1500
        assert len(hit) <= 4

    def test_level_tells_what_another_threshold_decides(self, synth: Any) -> None:
        """The level is the highest threshold at which the window is active."""
        _, levels = _levels(synth.with_calls(3.0, [1.0, 1.1, 1.2]))
        strongest = max(levels)
        assert strongest > THRESHOLD_DB
        assert any(active_windows(levels, strongest))
        assert not any(active_windows(levels, strongest + 0.1))

    def test_louder_call_has_a_higher_level(self, synth: Any) -> None:
        quiet = max(_levels(synth.with_calls(3.0, [1.0, 1.1], level=0.02))[1])
        loud = max(_levels(synth.with_calls(3.0, [1.0, 1.1], level=0.2))[1])
        assert loud == pytest.approx(quiet + 20.0, abs=1.5)
