"""Unit tests for the activity trigger."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pytest
from silvasonic.bats import trigger
from silvasonic.bats.analysis import read_mono
from silvasonic.bats.selftest import GOLDEN_DIR, load_golden
from silvasonic.bats.spectrogram import (
    F_MIN,
    FRAME_S,
    LOG_FLOOR,
    N_MELS,
    SAMPLE_RATE,
    WINDOW_FRAMES,
    mel_frequencies,
    mel_power,
    window_starts,
)
from silvasonic.bats.trigger import (
    AVERAGED_RISE_DB,
    FLOOR_BLOCK_FRAMES,
    GAP_RISE_DB,
    LEVEL_FLOOR_DB,
    MIN_BINS,
    MIN_FRAMES,
    PERIOD_FRAMES,
    PERIODICITY_MIN,
    SUSTAINED_FRAMES,
    active_windows,
    averaged_floor,
    background,
    band_start,
    frame_levels,
    noise_floor,
    periodicity,
    plain_floor,
    window_levels,
)
from silvasonic.core.schemas.bats import BatsSettings

THRESHOLD_DB = BatsSettings().trigger_threshold_db
#: Excerpts of real recordings; their sources are in the README beside them.
FIXTURES = Path(__file__).parents[1] / "fixtures"
#: The threshold in force when the room recordings were made, with the plain
#: noise floor as the only floor (2026-12-05).
OLD_THRESHOLD_DB = 16.0
#: Noise as the station's recordings hold it above about 52 kHz: its plain
#: floor lies below the model's log offset in nearly every bin, so the level
#: is the power over it. The room's bins between 15 and 52 kHz lie above the
#: offset, as the white noise of the other tests (0.01) does everywhere.
REAL_NOISE = 0.0005
#: A pipistrelle pass the authors' code was checked on (golden values).
GOLDEN_AUDIO = GOLDEN_DIR / load_golden()["audio"]["file"]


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


def _pulses(
    rate_hz: float,
    seconds: float = 4.0,
    pulse_s: float = 0.004,
    frequency_hz: float = 37_000.0,
    level: float = 0.1,
    noise: float = 0.01,
) -> np.ndarray:
    """Noise with short tone pulses at a fixed rate, 20 dB above the noise.

    Electronics repeat such pulses 60 to 240 times a second, a bat its calls
    at most about 15 times a second outside a feeding buzz.
    """
    rng = np.random.default_rng(13)
    samples = (rng.standard_normal(int(seconds * SAMPLE_RATE)) * noise).astype(np.float32)
    n = int(pulse_s * SAMPLE_RATE)
    t = np.arange(n) / SAMPLE_RATE
    pulse = (level * np.sin(2 * np.pi * frequency_hz * t) * np.hanning(n)).astype(np.float32)
    for at in np.arange(0.0, seconds - pulse_s, 1.0 / rate_hz):
        start = int(at * SAMPLE_RATE)
        samples[start : start + n] += pulse
    return samples


def _horseshoe(
    call_s: float = 0.04,
    period_s: float = 0.08,
    seconds: float = 10.0,
    level: float = 0.1,
    noise: float = 0.01,
) -> np.ndarray:
    """Noise with a horseshoe bat's constant-frequency calls at 81 kHz, half of the time."""
    rng = np.random.default_rng(17)
    samples = (rng.standard_normal(int(seconds * SAMPLE_RATE)) * noise).astype(np.float32)
    t = np.arange(len(samples)) / SAMPLE_RATE
    calling = (t % period_s) < call_s
    samples += (level * np.sin(2 * np.pi * 81_000.0 * t) * calling).astype(np.float32)
    return samples


def _crowd(
    calls_per_s: float,
    level: float,
    seconds: float = 10.0,
    noise: float = REAL_NOISE,
    seed: int = 19,
) -> np.ndarray:
    """Many bats at once, as at a lamp or a roost: calls at random times, all in one band.

    Each call sweeps from 60 to 45 kHz in 5 ms and holds 45 kHz for 3 ms more,
    its level varying by up to 6 dB either way. Every call shares the same
    frequency track, the worst case for a floor taken per bin.
    """
    rng = np.random.default_rng(seed)
    samples = rng.standard_normal(int(seconds * SAMPLE_RATE)) * noise
    sweep = np.linspace(60_000.0, 45_000.0, int(0.005 * SAMPLE_RATE))
    track = np.concatenate([sweep, np.full(int(0.003 * SAMPLE_RATE), 45_000.0)])
    call = np.sin(2 * np.pi * np.cumsum(track) / SAMPLE_RATE) * np.hanning(len(track))
    times = np.cumsum(rng.exponential(1.0 / calls_per_s, size=int(2 * calls_per_s * seconds)))
    for at in times[times < seconds - 0.01]:
        start = int(at * SAMPLE_RATE)
        samples[start : start + len(call)] += level * 10 ** (rng.uniform(-6, 6) / 20) * call
    return samples.astype(np.float32)


def _plain_levels(mel: np.ndarray) -> list[float]:
    """Window levels over the plain noise floor alone, the trigger before 2026-12-06."""
    excess = mel / noise_floor(mel)
    k = excess.shape[1] - MIN_BINS
    frames = 10.0 * np.log10(np.partition(excess, k, axis=1)[:, k])
    return window_levels(frames.astype(np.float32), window_starts(len(mel)))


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


@pytest.mark.unit
class TestPlainFloor:
    """The lower quartile, at most ``GAP_RISE_DB`` above the bin's quietest frames."""

    @pytest.mark.parametrize("level", [REAL_NOISE, 0.01])
    def test_noise_keeps_its_lower_quartile(self, synth: Any, level: float) -> None:
        """The bound touches a few of the narrowest bins only, by less than a decibel."""
        mel = mel_power(synth.noise(10.0, seed=8, level=level))
        lowered = noise_floor(mel) / plain_floor(mel)
        assert np.all(lowered >= 1.0)
        assert np.all(lowered < 10 ** (1.0 / 10))
        assert np.mean(lowered == 1.0) > 0.9

    def test_a_call_filling_nine_tenths_of_the_time_is_not_its_floor(self) -> None:
        """The quartile lies in the call; the gaps hold the floor, ``GAP_RISE_DB`` up at most."""
        mel = mel_power(_horseshoe(call_s=0.045, period_s=0.05, seconds=4.0, noise=REAL_NOISE))
        call_bin = int(np.argmax(mel.mean(axis=0)))
        column = mel[:, call_bin]
        k = int(trigger.GAP_QUANTILE * (len(column) - 1))
        gaps = np.partition(column, k)[k]
        quartile, plain = noise_floor(mel)[call_bin], plain_floor(mel)[call_bin]
        assert plain == pytest.approx(10 ** (GAP_RISE_DB / 10) * gaps, rel=1e-5)
        assert plain < quartile / 100.0

    def test_a_steady_tone_stays_its_floor(self, synth: Any) -> None:
        samples = synth.noise(4.0, seed=2)
        t = np.arange(len(samples)) / SAMPLE_RATE
        mel = mel_power(samples + (0.1 * np.sin(2 * np.pi * 60_000.0 * t)).astype(np.float32))
        tone_bin = int(np.argmax(mel.mean(axis=0)))
        assert plain_floor(mel)[tone_bin] == noise_floor(mel)[tone_bin]


@pytest.mark.unit
class TestAveragedFloor:
    """The floor of the bin's power averaged over ``FLOOR_BLOCK_FRAMES``."""

    def test_one_value_per_mel_bin(self, synth: Any) -> None:
        floor = averaged_floor(mel_power(synth.noise(1.0)))
        assert floor.shape == (N_MELS,)
        assert np.all(floor > 0)

    def test_stationary_noise_floor_is_near_its_mean(self, synth: Any) -> None:
        mel = mel_power(synth.noise(4.0, seed=4))
        assert averaged_floor(mel) == pytest.approx(mel.mean(axis=0), rel=0.25)

    def test_pulse_train_is_its_own_floor(self) -> None:
        """The plain floor lies in the gaps between the pulses, the averaged one in the train."""
        mel = mel_power(_pulses(100.0))
        pulse_bin = int(np.argmax(mel.mean(axis=0)))
        assert averaged_floor(mel)[pulse_bin] > 10.0 * noise_floor(mel)[pulse_bin]

    def test_fewer_frames_than_a_block(self) -> None:
        """All frames are one block: the floor is their mean."""
        assert FLOOR_BLOCK_FRAMES > 5
        mel = np.random.default_rng(6).random((5, N_MELS)).astype(np.float32)
        assert averaged_floor(mel) == pytest.approx(mel.mean(axis=0), rel=1e-5)


@pytest.mark.unit
class TestPeriodicity:
    """Whether a bin's power repeats with a period of 4 to 20 ms, as a pulse train's does."""

    @staticmethod
    def _strongest(mel: np.ndarray) -> float:
        b = int(np.argmax(mel.mean(axis=0)))
        return periodicity(mel[:, b], float(plain_floor(mel)[b]))

    @pytest.mark.parametrize("rate_hz", [50.0, 60.0, 94.0, 100.0, 120.0, 240.0])
    def test_pulse_train_repeats(self, rate_hz: float) -> None:
        pulse_s = 0.002 if rate_hz > 200 else 0.004
        mel = mel_power(_pulses(rate_hz, pulse_s=pulse_s, noise=REAL_NOISE))
        assert self._strongest(mel) >= PERIODICITY_MIN

    def test_crowd_of_bats_does_not(self) -> None:
        assert self._strongest(mel_power(_crowd(90.0, 0.01))) < PERIODICITY_MIN

    @pytest.mark.parametrize("rate_hz", [10.0, 20.0, 45.0])
    def test_a_bat_calling_at_a_steady_rate_does_not(self, rate_hz: float) -> None:
        """Up to 45 calls a second the period is longer than the lags looked at."""
        assert self._strongest(mel_power(_pulses(rate_hz, noise=REAL_NOISE))) < PERIODICITY_MIN

    def test_a_call_filling_nine_tenths_of_the_time_does_not(self) -> None:
        mel = mel_power(_horseshoe(call_s=0.045, period_s=0.05, seconds=4.0, noise=REAL_NOISE))
        assert self._strongest(mel) < PERIODICITY_MIN

    def test_noise_does_not(self, synth: Any) -> None:
        mel = mel_power(synth.noise(4.0, seed=5))
        assert all(
            periodicity(mel[:, b], float(f)) < PERIODICITY_MIN
            for b, f in enumerate(plain_floor(mel))
        )

    def test_digital_silence_has_no_period(self) -> None:
        assert periodicity(np.zeros(500, dtype=np.float32), 0.0) == -1.0

    def test_too_few_frames_for_the_longest_lag(self) -> None:
        column = np.tile(np.array([1.0, 1.0, 100.0, 1.0, 1.0], dtype=np.float32), 4)
        assert len(column) < 2 * (PERIOD_FRAMES[1] + 1)
        assert periodicity(column, 1.0) == -1.0


@pytest.mark.unit
class TestBackground:
    """The averaged floor, at most ``AVERAGED_RISE_DB`` above the plain floor unless periodic."""

    def test_crowd_of_bats_cannot_raise_its_floor_beyond_the_bound(self) -> None:
        """A crowd lifts the averaged floor by its own level; the bound keeps the floor down."""
        mel = mel_power(_crowd(90.0, 0.1, noise=0.01))
        floor, plain = background(mel)
        bound = plain * 10 ** (AVERAGED_RISE_DB / 10)
        call_bin = int(np.argmax(mel.mean(axis=0)))
        assert averaged_floor(mel)[call_bin] > 10.0 * bound[call_bin]
        assert np.all(floor <= bound * (1 + 1e-5))

    @pytest.mark.parametrize("level", [0.1, 1.0])
    def test_pulse_train_keeps_its_averaged_floor(self, level: float) -> None:
        mel = mel_power(_pulses(100.0, level=level))
        floor, plain = background(mel)
        pulse_bin = int(np.argmax(mel.mean(axis=0)))
        assert floor[pulse_bin] == averaged_floor(mel)[pulse_bin]
        assert floor[pulse_bin] > 10 ** (AVERAGED_RISE_DB / 10) * plain[pulse_bin]

    def test_floors_are_raised_to_the_models_log_offset(self) -> None:
        floor, plain = background(np.zeros((100, N_MELS), dtype=np.float32))
        assert np.all(floor == np.float32(LOG_FLOOR))
        assert np.all(plain == np.float32(LOG_FLOOR))


@pytest.mark.unit
class TestDenseCalling:
    """Many bats at once are activity, never background (review of rule 2, finding F1)."""

    @pytest.mark.parametrize("calls_per_s", [60.0, 90.0])
    @pytest.mark.parametrize("level", [0.003, 0.01, 0.1])
    def test_crowd_triggers_every_window(self, calls_per_s: float, level: float) -> None:
        _, active = _windows(_crowd(calls_per_s, level))
        assert all(active)

    def test_crowd_above_louder_noise_triggers_every_window(self) -> None:
        """Above the model's log offset the bound, not the clamp, keeps it."""
        _, active = _windows(_crowd(90.0, 0.1, noise=0.01))
        assert all(active)


@pytest.mark.unit
class TestRealRecordingRegime:
    """Floors below the model's log offset: the level is the power over 1e-6."""

    def test_floors_lie_below_the_log_offset(self, synth: Any) -> None:
        mel = mel_power(synth.noise(10.0, seed=3, level=REAL_NOISE))
        assert np.mean(plain_floor(mel) < LOG_FLOOR) > 0.9

    @pytest.mark.parametrize("seed", range(4))
    def test_noise_triggers_no_window(self, synth: Any, seed: int) -> None:
        _, active = _windows(synth.noise(10.0, seed=seed, level=REAL_NOISE))
        assert not any(active)

    def test_pipistrelle_20_db_quieter_triggers(self) -> None:
        """The faintest sensitivity guarded: about 1.6 dB above the threshold."""
        quieter = read_mono(GOLDEN_AUDIO) * np.float32(10 ** (-20 / 20))
        _, active = _windows(quieter)
        assert active and all(active)

    def test_level_falls_with_the_recording(self) -> None:
        """10 dB quieter is a 10 dB lower level: no floor of its own takes up the loss."""
        samples = read_mono(GOLDEN_AUDIO)
        _, loud = _levels(samples)
        _, quiet = _levels(samples * np.float32(10 ** (-10 / 20)))
        assert np.array(loud) - np.array(quiet) == pytest.approx(10.0, abs=0.05)


@pytest.mark.unit
class TestSustained:
    """A cell above the plain floor for ``SUSTAINED_FRAMES`` keeps that excess."""

    def test_only_a_run_of_sustained_frames_counts(self) -> None:
        """Over a pulse train, a run of 16 ms keeps its excess; one frame less does not.

        Two bins carry a train of two frames in five, 30 dB above the floor:
        averaged, it is 4 dB above its own floor. One run fills the gaps for
        ``SUSTAINED_FRAMES``, another for one frame less.
        """
        assert SUSTAINED_FRAMES == 8
        mel = np.ones((300, N_MELS), dtype=np.float32)
        mel[np.arange(300) % 5 < 2, 3:5] = 1000.0
        mel[100 : 100 + SUSTAINED_FRAMES, 3:5] = 1000.0
        mel[200 : 200 + SUSTAINED_FRAMES - 1, 3:5] = 1000.0
        levels = frame_levels(mel, F_MIN)
        assert levels[100 : 100 + SUSTAINED_FRAMES] == pytest.approx(30.0, abs=1e-3)
        assert levels[200 : 200 + SUSTAINED_FRAMES - 1] == pytest.approx(3.97, abs=0.01)
        assert levels[50] == pytest.approx(3.97, abs=0.01)
        assert levels[52] == pytest.approx(0.0, abs=1e-3)

    def test_survives_a_call_most_of_the_time(self) -> None:
        """A tone present 60 % of the time is still above the floor.

        A horseshoe bat calls with a duty cycle above one half; with the
        median as the floor it would be its own background, and averaged it
        is.
        """
        rng = np.random.default_rng(5)
        samples = (rng.standard_normal(2 * SAMPLE_RATE) * 0.01).astype(np.float32)
        t = np.arange(len(samples)) / SAMPLE_RATE
        duty = (t % 0.05) < 0.03
        samples += (0.05 * np.sin(2 * np.pi * 80_000.0 * t) * duty).astype(np.float32)
        active = frame_levels(mel_power(samples), F_MIN) >= THRESHOLD_DB
        assert 0.4 < active.mean() < 0.75

    def test_horseshoe_bat_triggers(self) -> None:
        _, active = _windows(_horseshoe())
        assert all(active)

    @pytest.mark.parametrize(
        ("bound", "sustained", "triggers"),
        [
            (True, True, True),
            (True, False, True),
            (False, True, True),
            (False, False, False),
        ],
    )
    def test_horseshoe_bat_needs_the_bound_or_the_sustained_excess(
        self, monkeypatch: pytest.MonkeyPatch, bound: bool, sustained: bool, triggers: bool
    ) -> None:
        """Against the unbounded averaged floor alone its calls are background."""
        if not bound:
            monkeypatch.setattr(trigger, "AVERAGED_RISE_DB", 200.0)
        if not sustained:
            monkeypatch.setattr(trigger, "SUSTAINED_FRAMES", 10**6)
        _, active = _windows(_horseshoe())
        assert all(active) if triggers else not any(active)

    def test_a_call_filling_two_thirds_of_the_time_triggers(self) -> None:
        _, active = _windows(_horseshoe(call_s=0.0325, period_s=0.05, seconds=4.0))
        assert all(active)

    def test_a_call_filling_four_fifths_of_the_time_triggers(self) -> None:
        """Rule 2 took it as its own floor (about 13 dB); its 10 ms gaps hold the floor now."""
        samples = _horseshoe(call_s=0.04, period_s=0.05, seconds=4.0, level=0.02, noise=REAL_NOISE)
        _, active = _windows(samples)
        assert all(active)

    def test_above_the_log_offset_a_filling_call_pays_the_gap_bound(self) -> None:
        """The stated cost (module docstring): its floor lies ``GAP_RISE_DB`` above its gaps.

        The same call above the white noise of the other tests stays about 3 dB
        short of the threshold; 10 dB louder it passes.
        """
        _, levels = _levels(_horseshoe(call_s=0.04, period_s=0.05, seconds=4.0))
        assert THRESHOLD_DB - 6.0 < max(levels) < THRESHOLD_DB
        _, active = _windows(_horseshoe(call_s=0.04, period_s=0.05, seconds=4.0, level=0.3))
        assert all(active)

    @pytest.mark.parametrize(("call_s", "period_s"), [(0.045, 0.05), (0.09, 0.1), (0.093, 0.1)])
    def test_a_call_filling_nine_tenths_of_the_time_triggers(
        self, call_s: float, period_s: float
    ) -> None:
        """Calls 20 dB above 1e-6 at a station's noise, with gaps of 5 to 10 ms."""
        samples = _horseshoe(call_s, period_s, seconds=4.0, level=0.02, noise=REAL_NOISE)
        _, active = _windows(samples)
        assert all(active)

    def test_gaps_shorter_than_about_four_ms_are_not_seen(self) -> None:
        """The stated limit (module docstring): the frames do not resolve 2.5 ms gaps."""
        samples = _horseshoe(0.0475, 0.05, seconds=4.0, level=0.02, noise=REAL_NOISE)
        _, active = _windows(samples)
        assert not any(active)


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
        """Calls 6 dB below the default test call still pass."""
        samples = synth.with_calls(3.0, [1.0, 1.1, 1.2], level=0.05)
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


@pytest.mark.unit
class TestElectronics:
    """Pulse trains of electronics are background; a bat's calls are not."""

    @pytest.mark.parametrize("rate_hz", [50.0, 60.0, 100.0, 120.0, 240.0])
    @pytest.mark.parametrize("level", [0.1, 1.0])
    def test_pulse_train_triggers_no_window(self, rate_hz: float, level: float) -> None:
        """Calls at so strict a rate are a train too: the stated limit (module docstring)."""
        _, active = _windows(_pulses(rate_hz, level=level))
        assert not any(active)

    @pytest.mark.parametrize("rate_hz", [50.0, 60.0, 100.0, 120.0, 240.0])
    def test_pulse_train_at_a_stations_noise_triggers_no_window(self, rate_hz: float) -> None:
        _, active = _windows(_pulses(rate_hz, noise=REAL_NOISE))
        assert not any(active)

    @pytest.mark.parametrize("rate_hz", [5.0, 10.0, 15.0, 20.0, 30.0, 45.0])
    def test_same_pulses_at_a_bats_rate_trigger(self, rate_hz: float) -> None:
        """Rule 2 lost 20 calls a second and more: they filled most 40 ms blocks."""
        _, active = _windows(_pulses(rate_hz))
        assert all(active)

    def test_quiet_room_triggers_no_window(self) -> None:
        """37 kHz pulses at 100 Hz beside the first station, which the model called a bat."""
        _, active = _windows(read_mono(FIXTURES / "quiet_room_pulse_train_2000ms.flac"))
        assert active and not any(active)

    def test_quiet_room_excerpt_holds_the_train(self) -> None:
        """Over the plain floor every window of it rises above the threshold of that day."""
        mel = mel_power(read_mono(FIXTURES / "quiet_room_pulse_train_2000ms.flac"))
        assert min(_plain_levels(mel)) > OLD_THRESHOLD_DB

    def test_idle_room_triggers_no_window(self) -> None:
        samples = read_mono(FIXTURES / "quiet_room_idle_1500ms.flac")
        _, active = _windows(samples)
        assert active and not any(active)
        assert min(_plain_levels(mel_power(samples))) > OLD_THRESHOLD_DB

    def test_horseshoe_bat_recording_triggers(self) -> None:
        """A greater horseshoe bat calling most of the time (xeno-canto XC1195934)."""
        _, active = _windows(
            read_mono(FIXTURES / "rhinolophus_ferrumequinum_xc1195934_1100ms.flac")
        )
        assert active and all(active)
