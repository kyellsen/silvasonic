"""Unit tests for the analysis of one recording."""

from __future__ import annotations

import tracemalloc
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest
from silvasonic.analysis import errors
from silvasonic.analysis.errors import AudioUnreadableError
from silvasonic.bats import analysis as analysis_module
from silvasonic.bats.analysis import (
    CHUNK_WINDOWS,
    NonFiniteValuesError,
    UnsupportedSampleRateError,
    analyse_file,
    analyse_samples,
    analysis_steps,
    read_mono,
    read_spectrogram,
)
from silvasonic.bats.model import LABELS
from silvasonic.bats.passes import merge_windows
from silvasonic.bats.spectrogram import (
    FRAME_S,
    GROUP_SAMPLES,
    N_MELS,
    SAMPLE_RATE,
    WINDOW_FRAMES,
    FloatArray,
    mel_power,
    window_starts,
)
from silvasonic.bats.trigger import active_windows, frame_levels, window_levels
from silvasonic.core.schemas.bats import BatsSettings

PIPISTRELLE = "Pipistrellus pipistrellus"
DEFAULTS = BatsSettings()


def _active_windows(mel: FloatArray) -> int:
    """Count the windows the trigger finds active, asked as the analysis asks it."""
    levels = window_levels(
        frame_levels(mel, DEFAULTS.trigger_min_frequency_hz), window_starts(len(mel))
    )
    return sum(active_windows(levels, DEFAULTS.trigger_threshold_db))


@pytest.mark.unit
class TestActivityTriggerComesFirst:
    """The model sees only windows with ultrasonic activity."""

    def test_recording_without_activity_never_reaches_the_model(
        self, synth: Any, fake_classifier: Any
    ) -> None:
        model = fake_classifier({PIPISTRELLE: 0.99})
        result = analyse_samples(synth.noise(10.0), model, DEFAULTS)

        assert model.windows == 0
        assert result.passes == []
        assert result.windows == 19
        assert result.windows_active == 0

    def test_digital_silence(self, fake_classifier: Any) -> None:
        model = fake_classifier({PIPISTRELLE: 0.99})
        result = analyse_samples(np.zeros(2 * SAMPLE_RATE, dtype=np.float32), model, DEFAULTS)
        assert model.windows == 0
        assert result.passes == []

    def test_only_active_windows_are_analysed(self, synth: Any, fake_classifier: Any) -> None:
        model = fake_classifier({PIPISTRELLE: 0.9})
        samples = synth.with_calls(10.0, [3.0, 3.1, 3.2, 3.3, 3.4])
        result = analyse_samples(samples, model, DEFAULTS)

        assert 0 < result.windows_active < result.windows
        assert model.windows == result.windows_active

    def test_trigger_is_no_classifier(self, synth: Any, fake_classifier: Any) -> None:
        """Activity the model calls background yields no detection."""
        model = fake_classifier({"Background": 0.99})
        result = analyse_samples(synth.with_calls(4.0, [1.0, 1.1]), model, DEFAULTS)
        assert result.windows_active > 0
        assert result.passes == []

    def test_activity_is_reported_apart_from_the_model(
        self, synth: Any, fake_classifier: Any
    ) -> None:
        """What the trigger found does not depend on what the model says."""
        samples = synth.with_calls(4.0, [1.0, 1.1])
        nothing = analyse_samples(samples, fake_classifier({"Background": 0.99}), DEFAULTS)
        bat = analyse_samples(samples, fake_classifier({PIPISTRELLE: 0.9}), DEFAULTS)

        assert nothing.passes == [] and bat.passes
        assert nothing.windows_active == bat.windows_active > 0
        assert nothing.activity_db == bat.activity_db > DEFAULTS.trigger_threshold_db

    def test_level_of_a_recording_without_activity(self, synth: Any, fake_classifier: Any) -> None:
        """Noise has a level too: below the threshold, so nothing was active."""
        result = analyse_samples(synth.noise(10.0), fake_classifier(), DEFAULTS)
        assert 0.0 < result.activity_db < DEFAULTS.trigger_threshold_db

    def test_threshold_is_a_setting(self, synth: Any, fake_classifier: Any) -> None:
        samples = synth.with_calls(4.0, [1.0, 1.1])
        level = analyse_samples(samples, fake_classifier(), DEFAULTS).activity_db

        above = BatsSettings(trigger_threshold_db=min(level + 1.0, 60.0))
        model = fake_classifier({PIPISTRELLE: 0.9})
        result = analyse_samples(samples, model, above)
        assert result.windows_active == 0 and model.windows == 0
        # The level does not depend on the threshold in force
        assert result.activity_db == level

    def test_band_edge_is_a_setting(self, synth: Any, fake_classifier: Any) -> None:
        """The test calls sweep below 60 kHz; a band from 90 kHz hears none."""
        samples = synth.with_calls(4.0, [1.0, 1.1])
        high = BatsSettings(trigger_min_frequency_hz=90_000.0)
        model = fake_classifier({PIPISTRELLE: 0.9})
        result = analyse_samples(samples, model, high)
        assert result.windows_active == 0 and model.windows == 0
        assert result.passes == []
        # The result names the band its level was measured in
        assert result.trigger_min_frequency_hz == 90_000.0
        default = analyse_samples(samples, fake_classifier(), DEFAULTS)
        assert default.trigger_min_frequency_hz == DEFAULTS.trigger_min_frequency_hz


@pytest.mark.unit
class TestPasses:
    """What the analysis reports."""

    def test_one_pass_for_one_call_sequence(self, synth: Any, fake_classifier: Any) -> None:
        model = fake_classifier({PIPISTRELLE: 0.9})
        samples = synth.with_calls(10.0, [3.0, 3.1, 3.2, 3.3, 3.4])
        result = analyse_samples(samples, model, DEFAULTS)

        assert len(result.passes) == 1
        bat_pass = result.passes[0]
        assert LABELS[bat_pass.label_index] == PIPISTRELLE
        assert bat_pass.window_count == result.windows_active
        # The pass encloses the calls, which lie between 3.0 and 3.4 s
        assert bat_pass.start_frame * FRAME_S <= 3.0
        assert bat_pass.end_frame * FRAME_S >= 3.4
        assert bat_pass.confidence == pytest.approx(0.9)

    def test_two_call_sequences_are_two_passes(self, synth: Any, fake_classifier: Any) -> None:
        model = fake_classifier({PIPISTRELLE: 0.9})
        samples = synth.with_calls(10.0, [1.0, 1.1, 7.0, 7.1])
        result = analyse_samples(samples, model, DEFAULTS)
        assert len(result.passes) == 2
        assert result.passes[0].end_frame < result.passes[1].start_frame

    def test_threshold_is_applied(self, synth: Any, fake_classifier: Any) -> None:
        model = fake_classifier({PIPISTRELLE: 0.6})
        samples = synth.with_calls(4.0, [1.0, 1.1])
        assert analyse_samples(samples, model, DEFAULTS).passes
        assert not analyse_samples(samples, model, BatsSettings(min_confidence=0.7)).passes

    def test_duration_and_frames(self, synth: Any, fake_classifier: Any) -> None:
        result = analyse_samples(synth.noise(10.0), fake_classifier(), DEFAULTS)
        assert result.duration_s == pytest.approx(10.0)
        assert result.n_frames == 5001

    def test_short_recording(self, synth: Any, fake_classifier: Any) -> None:
        """Shorter than one window: one zero-padded window, a pass that ends with it."""
        model = fake_classifier({PIPISTRELLE: 0.9})
        result = analyse_samples(synth.with_calls(0.5, [0.2, 0.3]), model, DEFAULTS)
        assert result.windows == 1
        assert len(result.passes) == 1
        assert result.passes[0].end_frame == result.n_frames < WINDOW_FRAMES

    def test_many_windows_are_sent_in_chunks(self, synth: Any) -> None:
        """A long active recording reaches the model in bounded pieces."""
        sizes: list[int] = []

        class Recorder:
            provenance = None

            def probabilities(self, segments: np.ndarray) -> np.ndarray:
                sizes.append(len(segments))
                return np.zeros((len(segments), len(LABELS)), dtype=np.float32)

        seconds = 24.0
        calls = [0.2 + 0.1 * i for i in range(int((seconds - 0.4) / 0.1))]
        result = analyse_samples(synth.with_calls(seconds, calls), Recorder(), DEFAULTS)  # ty: ignore[invalid-argument-type]
        assert result.windows_active > CHUNK_WINDOWS
        assert max(sizes) <= CHUNK_WINDOWS
        assert sum(sizes) == result.windows_active


@pytest.mark.unit
class TestNonFiniteValues:
    """NaN never becomes a silent recording or a detection."""

    def test_samples_with_nan_stop_before_the_trigger(
        self, synth: Any, fake_classifier: Any
    ) -> None:
        samples = synth.with_calls(3.0, [1.0, 1.1])
        samples[SAMPLE_RATE // 2] = np.nan
        model = fake_classifier({PIPISTRELLE: 0.9})
        with pytest.raises(NonFiniteValuesError, match="samples"):
            analyse_samples(samples, model, DEFAULTS)
        assert model.windows == 0

    def test_nan_over_bat_calls_would_store_them_as_silent(
        self, synth: Any, fake_classifier: Any
    ) -> None:
        """What a wrong BLAS kernel did under arm64 emulation, from finite samples.

        NaN frames over the calls leave the trigger without an active window:
        without the guard the recording would be ``done`` with
        ``ultrasonic_activity`` false, silent for ``sync.archive.release_silent``.
        """
        samples = synth.with_calls(3.0, [1.0, 1.1])
        mel = mel_power(samples)
        broken = mel.copy()
        # The calls lie in frames 500 to 560
        broken[400:700] = np.nan
        assert _active_windows(mel) > 0
        assert _active_windows(broken) == 0

        model = fake_classifier({PIPISTRELLE: 0.9})
        with (
            patch.object(analysis_module, "mel_power", return_value=broken),
            pytest.raises(NonFiniteValuesError, match="arithmetic"),
        ):
            analyse_samples(samples, model, DEFAULTS)
        assert model.windows == 0

    def test_nan_from_the_model_would_be_a_detection(
        self, synth: Any, fake_classifier: Any
    ) -> None:
        """A NaN probability is not below the threshold.

        Without the guard it would merge into a pass: a detection of a
        species the model never scored.
        """
        model = fake_classifier({PIPISTRELLE: float("nan")})
        answers = model.probabilities(np.zeros((1, WINDOW_FRAMES, N_MELS), dtype=np.float32))
        passes = merge_windows([0], answers, DEFAULTS.min_confidence, WINDOW_FRAMES)
        assert [LABELS[p.label_index] for p in passes] == [PIPISTRELLE]

        model.windows = 0
        with pytest.raises(NonFiniteValuesError, match="model output"):
            analyse_samples(synth.with_calls(3.0, [1.0, 1.1]), model, DEFAULTS)
        assert model.windows > 0

    def test_a_float_file_with_nan_stops(
        self, synth: Any, fake_classifier: Any, tmp_path: Path
    ) -> None:
        samples = synth.noise(1.5)
        samples[1000] = np.nan
        path = synth.write_wav(tmp_path / "float.wav", samples, subtype="FLOAT")
        with pytest.raises(NonFiniteValuesError):
            analyse_file(path, fake_classifier(), DEFAULTS)


@pytest.mark.unit
class TestReadSpectrogram:
    """A recording is read block by block, never whole."""

    @pytest.mark.parametrize("seconds", [0.3, 2.5])
    def test_same_spectrogram_as_the_whole_file(
        self, synth: Any, tmp_path: Path, seconds: float
    ) -> None:
        path = synth.write_wav(tmp_path / "seg.wav", synth.with_calls(seconds, [0.1]))
        spectrogram = read_spectrogram(path)
        np.testing.assert_array_equal(spectrogram.mel, mel_power(read_mono(path)))
        assert spectrogram.n_samples == round(seconds * SAMPLE_RATE)
        assert spectrogram.samples_finite

    def test_stereo_is_averaged_block_by_block(self, synth: Any, tmp_path: Path) -> None:
        left, right = synth.noise(1.5, seed=1), synth.noise(1.5, seed=2)
        path = synth.write_wav(tmp_path / "stereo.wav", np.stack([left, right], axis=1))
        np.testing.assert_array_equal(read_spectrogram(path).mel, mel_power(read_mono(path)))

    def test_other_sample_rates_are_refused(self, synth: Any, tmp_path: Path) -> None:
        path = synth.write_wav(tmp_path / "bird.wav", synth.noise(0.1), sample_rate=48_000)
        with pytest.raises(UnsupportedSampleRateError, match="48000"):
            read_spectrogram(path)

    def test_memory_does_not_hold_the_samples(self, synth: Any, tmp_path: Path) -> None:
        """60 s at 384 kHz: 92 MB as float32, about 15 MB as spectrogram.

        Reading the whole file and padding it took 210 MB at its peak.
        """
        seconds = 60
        path = synth.write_wav(tmp_path / "long.wav", synth.noise(seconds))
        tracemalloc.start()
        try:
            spectrogram = read_spectrogram(path)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        float32_size = seconds * SAMPLE_RATE * 4
        assert spectrogram.n_samples == seconds * SAMPLE_RATE
        assert peak < float32_size / 2


@pytest.mark.unit
class TestReadMono:
    """Reading a recording for the model."""

    def test_reads_a_recorder_segment(self, synth: Any, tmp_path: Path) -> None:
        samples = synth.noise(0.5)
        path = synth.write_wav(tmp_path / "seg.wav", samples)
        read = read_mono(path)
        assert read.dtype == np.float32
        assert read.shape == samples.shape
        # 16-bit quantisation
        np.testing.assert_allclose(read, samples, rtol=0, atol=1 / 32768)

    def test_stereo_is_averaged(self, synth: Any, tmp_path: Path) -> None:
        left = synth.noise(0.2, seed=1)
        right = synth.noise(0.2, seed=2)
        path = synth.write_wav(tmp_path / "stereo.wav", np.stack([left, right], axis=1))
        read = read_mono(path)
        assert read.shape == left.shape
        np.testing.assert_allclose(read, (left + right) / 2, rtol=0, atol=1 / 32768)

    @pytest.mark.parametrize("rate", [48_000, 192_000, 250_000, 256_000, 500_000])
    def test_other_sample_rates_are_refused(self, synth: Any, tmp_path: Path, rate: int) -> None:
        """Not resampled, not analysed: the spectrogram is defined for 384 kHz."""
        path = synth.write_wav(tmp_path / "other.wav", synth.noise(0.1), sample_rate=rate)
        with pytest.raises(UnsupportedSampleRateError, match=str(rate)):
            read_mono(path)

    def test_analyse_file(self, synth: Any, fake_classifier: Any, tmp_path: Path) -> None:
        path = synth.write_wav(tmp_path / "calls.wav", synth.with_calls(3.0, [1.0, 1.1]))
        result = analyse_file(path, fake_classifier({PIPISTRELLE: 0.9}), DEFAULTS)
        assert len(result.passes) == 1


@pytest.mark.unit
class TestAnalysisSteps:
    """The analysis in short steps, as the worker runs it."""

    def test_the_last_step_yields_what_analyse_file_returns(
        self, synth: Any, fake_classifier: Any, tmp_path: Path
    ) -> None:
        path = synth.write_wav(tmp_path / "calls.wav", synth.with_calls(3.0, [1.0, 1.1]))
        model = fake_classifier({PIPISTRELLE: 0.9})
        steps = list(analysis_steps(path, model, DEFAULTS))
        assert steps[:-1] == [None] * (len(steps) - 1)
        assert steps[-1] == analyse_file(path, model, DEFAULTS)

    def test_a_block_of_audio_or_a_batch_of_windows_per_step(
        self, synth: Any, fake_classifier: Any, tmp_path: Path
    ) -> None:
        """No step reads more than one block or runs more than one batch of the model."""
        seconds = 5.0
        path = synth.write_wav(tmp_path / "calls.wav", synth.with_calls(seconds, [1.0, 3.0, 4.5]))
        model = fake_classifier({PIPISTRELLE: 0.9})
        windows_by_step: list[int] = []
        for _ in analysis_steps(path, model, DEFAULTS):
            windows_by_step.append(model.windows)
        blocks = -(-int(seconds * SAMPLE_RATE) // GROUP_SAMPLES)
        batches = -(-model.windows // CHUNK_WINDOWS)
        assert batches > 1
        # One step per block, one for the rest of the spectrogram and the trigger, one per batch
        assert len(windows_by_step) == blocks + 1 + batches
        added = np.diff([0, *windows_by_step])
        assert added.max() <= CHUNK_WINDOWS


@pytest.mark.unit
class TestUnreadableFile:
    """A file without audio is named as such, so the skeleton's policy can tell it apart."""

    @pytest.mark.parametrize("content", [b"", b"RIFF", b"not audio at all" * 64])
    def test_a_file_without_audio_is_unreadable(self, tmp_path: Path, content: bytes) -> None:
        path = tmp_path / "seg.wav"
        path.write_bytes(content)
        with pytest.raises(AudioUnreadableError):
            read_spectrogram(path)
        with pytest.raises(AudioUnreadableError):
            read_mono(path)

    def test_another_sample_rate_is_still_the_analyzer_s_error(self) -> None:
        """The skeleton classifies the bat worker's own error by its base class."""
        assert issubclass(UnsupportedSampleRateError, errors.UnsupportedSampleRateError)
