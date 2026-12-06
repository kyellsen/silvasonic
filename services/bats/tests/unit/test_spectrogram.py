"""Unit tests for the NumPy front end of the bat model."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest
from silvasonic.bats.spectrogram import (
    F_MAX,
    F_MIN,
    FRAME_S,
    GROUP_SAMPLES,
    HOP,
    N_FFT,
    N_MELS,
    SAMPLE_RATE,
    STEP_FRAMES,
    WINDOW_FRAMES,
    _mel_frames,
    frame_count,
    hz_to_mel,
    mel_filterbank,
    mel_frequencies,
    mel_power,
    mel_power_stream,
    mel_to_hz,
    normalize,
    segment,
    window_starts,
)

# Band edges of the model's mel bins as its authors publish them
# (``mel128_freq9k_150k.txt`` of BSG-BAT v0.21, rounded to 0.1 Hz there):
# index into the 128 values, frequency in Hz.
PUBLISHED_MEL_FREQUENCIES = {
    0: 9000.0,
    1: 9201.6,
    2: 9407.7,
    10: 11231.8,
    40: 21831.2,
    75: 47403.1,
    126: 146713.6,
    127: 150000.0,
}


@pytest.mark.unit
class TestMelScale:
    """Slaney's mel scale, as librosa computes it with ``htk=False``."""

    def test_linear_below_one_kilohertz(self) -> None:
        assert hz_to_mel([0.0, 200.0, 1000.0]) == pytest.approx([0.0, 3.0, 15.0])

    def test_logarithmic_above_one_kilohertz(self) -> None:
        # 27 mel steps per factor of 6.4
        assert hz_to_mel([6400.0])[0] == pytest.approx(15.0 + 27.0)

    def test_roundtrip(self) -> None:
        hz = np.array([50.0, 999.0, 1000.0, 9000.0, 40_000.0, 150_000.0])
        assert mel_to_hz(hz_to_mel(hz)) == pytest.approx(hz, rel=1e-12)

    def test_matches_the_published_table(self) -> None:
        """128 mel-spaced frequencies across the band are the authors' table."""
        frequencies = mel_frequencies(N_MELS)
        assert len(frequencies) == N_MELS
        for index, published in PUBLISHED_MEL_FREQUENCIES.items():
            assert frequencies[index] == pytest.approx(published, abs=0.06)

    def test_band_edges(self) -> None:
        edges = mel_frequencies(N_MELS + 2)
        assert edges[0] == pytest.approx(F_MIN)
        assert edges[-1] == pytest.approx(F_MAX)
        assert np.all(np.diff(edges) > 0)


@pytest.mark.unit
class TestFilterbank:
    """The mel filter bank of the model's band."""

    def test_shape_and_type(self) -> None:
        bank = mel_filterbank()
        assert bank.shape == (N_MELS, N_FFT // 2 + 1)
        assert bank.dtype == np.float32
        assert np.all(bank >= 0)

    def test_nothing_outside_the_band(self) -> None:
        bank = mel_filterbank()
        frequencies = np.fft.rfftfreq(N_FFT, 1.0 / SAMPLE_RATE)
        assert not bank[:, frequencies <= F_MIN].any()
        assert not bank[:, frequencies >= F_MAX].any()

    def test_every_filter_has_weight(self) -> None:
        """No mel bin is empty: the narrowest still covers an FFT bin."""
        assert np.all(mel_filterbank().sum(axis=1) > 0)

    def test_wide_filters_have_unit_area(self) -> None:
        """Slaney normalisation: a triangle's area in Hz is one."""
        bank = mel_filterbank()
        bin_width_hz = SAMPLE_RATE / N_FFT
        areas = bank.sum(axis=1) * bin_width_hz
        # The upper filters span many FFT bins, so the sum is the integral
        assert areas[-20:] == pytest.approx(1.0, abs=0.02)


@pytest.mark.unit
class TestMelPower:
    """The mel power spectrogram."""

    def test_frame_count(self) -> None:
        assert frame_count(0) == 1
        assert frame_count(HOP - 1) == 1
        assert frame_count(HOP) == 2
        # A 10 s segment
        assert frame_count(10 * SAMPLE_RATE) == 5001

    def test_shape_follows_frame_count(self, synth: Any) -> None:
        samples = synth.noise(1.5)
        mel = mel_power(samples)
        assert mel.shape == (frame_count(len(samples)), N_MELS)
        assert mel.dtype == np.float32

    def test_frame_time(self) -> None:
        frame_s, window_s, step_s = FRAME_S, WINDOW_FRAMES * FRAME_S, STEP_FRAMES * FRAME_S
        assert frame_s == pytest.approx(0.002)
        assert window_s == pytest.approx(1.024)
        assert step_s == pytest.approx(0.5)

    def test_tone_lands_in_its_mel_bin(self) -> None:
        """A 40 kHz tone has its power where the mel bins cover 40 kHz."""
        t = np.arange(SAMPLE_RATE // 2) / SAMPLE_RATE
        tone = (0.5 * np.sin(2 * np.pi * 40_000.0 * t)).astype(np.float32)
        mel = mel_power(tone)
        centres = mel_frequencies(N_MELS + 2)[1:-1]
        peak_bin = int(mel[len(mel) // 2].argmax())
        assert abs(centres[peak_bin] - 40_000.0) < 1000.0

    def test_tone_below_the_band_is_ignored(self) -> None:
        """A 4 kHz tone, however loud, leaves the model's band empty."""
        t = np.arange(SAMPLE_RATE // 2) / SAMPLE_RATE
        low = (0.9 * np.sin(2 * np.pi * 4000.0 * t)).astype(np.float32)
        high = (0.9 * np.sin(2 * np.pi * 40_000.0 * t)).astype(np.float32)
        # Away from the recording's edges, where the tone's onset is broadband
        inner = slice(20, -20)
        assert mel_power(low)[inner].max() < 1e-6 * mel_power(high)[inner].max()

    def test_grouping_changes_the_last_float_bit_at_most(self, synth: Any) -> None:
        """Groups of frames bound memory; one product over all frames is the reference."""
        samples = synth.with_calls(2.5, [0.3, 0.8, 2.1])
        padded = np.concatenate(
            [np.zeros(N_FFT // 2, np.float32), samples, np.zeros(N_FFT // 2, np.float32)]
        )
        frames = np.lib.stride_tricks.sliding_window_view(padded, N_FFT)[::HOP]
        window = 0.5 - 0.5 * np.cos(2.0 * np.pi * np.arange(N_FFT) / N_FFT)
        power = np.abs(np.fft.rfft(frames * window, axis=1).astype(np.complex64)) ** 2
        assert mel_power(samples) == pytest.approx(power @ mel_filterbank().T, rel=1e-5, abs=0)


@pytest.mark.unit
class TestMelPowerStream:
    """A recording read block by block gives the spectrogram of the whole."""

    @pytest.mark.parametrize(
        "block", [1000, HOP, GROUP_SAMPLES, GROUP_SAMPLES + 1, 3 * GROUP_SAMPLES]
    )
    def test_the_cut_into_blocks_changes_nothing(self, synth: Any, block: int) -> None:
        samples = synth.with_calls(3.3, [0.3, 1.5, 2.9])
        blocks = [samples[i : i + block] for i in range(0, len(samples), block)]
        mel, n_samples = mel_power_stream(blocks)
        assert n_samples == len(samples)
        np.testing.assert_array_equal(mel, mel_power(samples))

    @pytest.mark.parametrize(
        "n_samples",
        [
            GROUP_SAMPLES - 257,
            GROUP_SAMPLES - 256,
            GROUP_SAMPLES - 255,
            GROUP_SAMPLES - 1,
            GROUP_SAMPLES,
            GROUP_SAMPLES + 1,
            2 * GROUP_SAMPLES - 200,
            2 * GROUP_SAMPLES - 1,
        ],
    )
    @pytest.mark.parametrize("block", [1000, 3 * GROUP_SAMPLES])
    def test_every_length_near_a_group_border(self, n_samples: int, block: int) -> None:
        """A recording ending just before a group border gives no empty last group.

        Between 256 and 1 samples before the border the last full group holds
        every frame; the spectrogram is still the one of the whole recording
        transformed at once.
        """
        samples = (np.random.default_rng(n_samples).standard_normal(n_samples) * 0.01).astype(
            np.float32
        )
        blocks = [samples[i : i + block] for i in range(0, n_samples, block)]
        mel, _ = mel_power_stream(blocks)
        half = np.zeros(N_FFT // 2, dtype=np.float32)
        whole = _mel_frames(np.concatenate([half, samples, half]), frame_count(n_samples))
        assert mel.shape == (frame_count(n_samples), N_MELS)
        # One matrix product over the whole recording may round differently
        # from one per group of 512 frames, in the last float32 digit.
        np.testing.assert_allclose(mel, whole, rtol=1e-6, atol=0.0)

    def test_no_audio_is_one_empty_frame(self) -> None:
        mel, n_samples = mel_power_stream([])
        assert n_samples == 0
        assert mel.shape == (1, N_MELS)
        assert not mel.any()

    def test_short_blocks_are_collected_until_a_group_is_full(self, synth: Any) -> None:
        samples = synth.noise(GROUP_SAMPLES * 2.5 / SAMPLE_RATE)
        head = 7 * 3000
        blocks = [samples[i : i + 7] for i in range(0, head, 7)] + [samples[head:]]
        mel, _ = mel_power_stream(blocks)
        np.testing.assert_array_equal(mel, mel_power(samples))

    def test_click_is_centred_on_its_frame(self) -> None:
        """Frame ``i`` is centred on sample ``i * HOP`` (librosa's ``center=True``)."""
        samples = np.zeros(SAMPLE_RATE // 4, dtype=np.float32)
        samples[10 * HOP] = 1.0
        mel = mel_power(samples)
        assert int(mel.sum(axis=1).argmax()) == 10


@pytest.mark.unit
class TestNormalize:
    """The per-segment normalisation of the original."""

    def test_range(self, synth: Any) -> None:
        log_mel = np.log10(mel_power(synth.with_calls(1.1, [0.5])) + 1e-6)
        normalised = normalize(log_mel)
        assert normalised.dtype == np.float32
        assert normalised.min() >= 0.0
        assert normalised.max() <= 6.0

    def test_median_of_each_bin_is_zero(self, synth: Any) -> None:
        """Half of each mel bin lies at or below its median, so it is clipped to 0."""
        log_mel = np.log10(mel_power(synth.noise(1.1)) + 1e-6)
        normalised = normalize(log_mel)
        assert np.all(np.median(normalised, axis=0) == 0.0)

    def test_gain_does_not_matter_above_the_log_floor(self, synth: Any) -> None:
        """Well above the floor of the logarithm, gain cancels out."""
        samples = synth.noise(1.1, level=0.1) + synth.with_calls(1.1, [0.5], level=0.5)
        quiet = segment(mel_power(samples), 0)
        loud = segment(mel_power(samples * 4.0), 0)
        assert loud == pytest.approx(quiet, abs=0.01)

    def test_log_floor_flattens_very_quiet_audio(self, synth: Any) -> None:
        """Near the floor of the logarithm, the level of a recording matters.

        The original adds 1e-6 to the mel power before the logarithm. Noise
        below that floor loses its texture, so the same scene recorded 40 dB
        quieter is a different input to the model. That is the model's
        behaviour, kept as it is; the worker does not rescale.
        """
        samples = synth.noise(1.1, level=0.1)
        normal = segment(mel_power(samples), 0)
        faint = segment(mel_power(samples * 0.001), 0)
        assert float(np.abs(faint - normal).max()) > 0.5

    def test_silence_gives_zeros(self) -> None:
        """Digital silence has no variation: zeros, where the original has NaN."""
        silent = np.full((WINDOW_FRAMES, N_MELS), np.log10(1e-6), dtype=np.float32)
        normalised = normalize(silent)
        assert not np.isnan(normalised).any()
        assert not normalised.any()


@pytest.mark.unit
class TestSegment:
    """One model input."""

    def test_shape(self, synth: Any) -> None:
        mel = mel_power(synth.noise(2.0))
        assert segment(mel, 100).shape == (WINDOW_FRAMES, N_MELS)

    def test_short_recording_is_zero_padded(self, synth: Any) -> None:
        mel = mel_power(synth.with_calls(0.4, [0.1]))
        assert len(mel) < WINDOW_FRAMES
        padded = segment(mel, 0)
        assert padded.shape == (WINDOW_FRAMES, N_MELS)
        assert np.isfinite(padded).all()


@pytest.mark.unit
class TestWindowStarts:
    """Which windows of a recording are analysed."""

    def test_ten_second_segment(self) -> None:
        """Every 0.5 s, plus one window aligned to the end."""
        starts = window_starts(5001)
        assert starts[:3] == [0, 250, 500]
        assert starts[-2:] == [4250, 4489]
        assert len(starts) == 19

    def test_last_window_ends_with_the_recording(self) -> None:
        for n_frames in (513, 700, 1012, 1013, 5001, 30_001):
            assert window_starts(n_frames)[-1] + WINDOW_FRAMES == n_frames

    def test_every_frame_is_covered(self) -> None:
        n_frames = 1777
        covered = np.zeros(n_frames, dtype=bool)
        for start in window_starts(n_frames):
            covered[start : start + WINDOW_FRAMES] = True
        assert covered.all()

    def test_no_extra_window_when_the_steps_fit(self) -> None:
        assert window_starts(WINDOW_FRAMES + 2 * STEP_FRAMES) == [0, 250, 500]

    def test_short_recording_gets_one_window(self) -> None:
        assert window_starts(1) == [0]
        assert window_starts(WINDOW_FRAMES) == [0]

    def test_ascending_without_duplicates(self) -> None:
        starts = window_starts(5001)
        assert starts == sorted(set(starts))
