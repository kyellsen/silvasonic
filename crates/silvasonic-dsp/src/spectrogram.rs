//! Log-mel spectrogram of 384 kHz mono audio, matching `silvasonic.bats.spectrogram`.
//!
//! Computes a centred, zero-padded STFT with a periodic Hann window in double precision,
//! rounds the complex spectrum to `f32`, projects power through a Slaney-normalised
//! triangular mel filter bank, and applies the model's per-segment normalisation.

use std::f64::consts::PI;
use std::sync::{Arc, OnceLock};

use realfft::num_complex::Complex;
use realfft::{RealFftPlanner, RealToComplex};

use crate::error::DspError;

/// The only sample rate the model's spectrogram is defined for (Hz).
pub const SAMPLE_RATE: u32 = 384_000;
/// FFT size in samples.
pub const N_FFT: usize = 1024;
/// Number of one-sided FFT bins (`N_FFT / 2 + 1`).
pub const N_FFT_BINS: usize = N_FFT / 2 + 1;
/// Hop size between consecutive STFT frames in samples (2 ms at 384 kHz).
pub const HOP: usize = 768;
/// Number of mel frequency bins.
pub const N_MELS: usize = 128;
/// Lower frequency bound of the mel filter bank (Hz).
pub const F_MIN: f64 = 9_000.0;
/// Upper frequency bound of the mel filter bank (Hz).
pub const F_MAX: f64 = 150_000.0;
/// Frames in one model analysis window (`512 * 768 / 384_000 = 1.024 s`).
pub const WINDOW_FRAMES: usize = 512;
/// Default frame advance between consecutive analysis windows (`250 * 768 / 384_000 = 0.5 s`).
pub const STEP_FRAMES: usize = 250;
/// Floor added to mel power before `log10` (and minimum trigger background floor).
pub const LOG_FLOOR: f32 = 1e-6;
/// Duration between consecutive spectrogram frames in seconds.
pub const FRAME_S: f64 = HOP as f64 / SAMPLE_RATE as f64;
/// Reference streaming group size in frames (matches Python's `GROUP_FRAMES`).
pub const GROUP_FRAMES: usize = 512;
/// Reference streaming group advance in samples (`GROUP_FRAMES * HOP`).
pub const GROUP_SAMPLES: usize = GROUP_FRAMES * HOP;

// Slaney mel scale constants: linear below 1 kHz, logarithmic above.
const F_SP: f64 = 200.0 / 3.0;
const MIN_LOG_HZ: f64 = 1000.0;
const MIN_LOG_MEL: f64 = MIN_LOG_HZ / F_SP;

#[inline]
fn logstep() -> f64 {
    6.4_f64.ln() / 27.0
}

/// Convert a frequency in Hz to the Slaney mel scale (`librosa` with `htk=False`).
///
/// Non-finite inputs follow IEEE-754 propagation without panicking:
/// `NaN` returns `NaN`, `+inf` returns `+inf`, and `-inf` returns `-inf`.
#[must_use]
pub fn hz_to_mel(hz: f64) -> f64 {
    if hz >= MIN_LOG_HZ {
        MIN_LOG_MEL + (hz / MIN_LOG_HZ).ln() / logstep()
    } else {
        hz / F_SP
    }
}

/// Convert a Slaney mel value back to Hz.
///
/// Non-finite inputs follow IEEE-754 propagation without panicking:
/// `NaN` returns `NaN`, `+inf` returns `+inf`, and `-inf` returns `-inf`.
#[must_use]
pub fn mel_to_hz(mel: f64) -> f64 {
    if mel >= MIN_LOG_MEL {
        MIN_LOG_HZ * (logstep() * (mel - MIN_LOG_MEL)).exp()
    } else {
        F_SP * mel
    }
}

/// Return `n` frequencies evenly spaced on the Slaney mel scale across `[F_MIN, F_MAX]`.
#[must_use]
pub fn mel_frequencies(n: usize) -> Vec<f64> {
    if n == 0 {
        return Vec::new();
    }
    let low = hz_to_mel(F_MIN);
    if n == 1 {
        return vec![mel_to_hz(low)];
    }
    let high = hz_to_mel(F_MAX);
    let denom = (n - 1) as f64;
    let mut freqs = Vec::with_capacity(n);
    for i in 0..n {
        let m = if i == n - 1 {
            high
        } else {
            low + (high - low) * (i as f64) / denom
        };
        freqs.push(mel_to_hz(m));
    }
    freqs
}

/// Build the Slaney-normalised mel filter bank as a row-major flat `Vec<f32>`
/// of shape `(N_MELS, N_FFT_BINS)`.
#[must_use]
pub fn mel_filterbank() -> Vec<f32> {
    let edges = mel_frequencies(N_MELS + 2);
    let bin_hz = f64::from(SAMPLE_RATE) / (N_FFT as f64);
    let mut weights = vec![0.0_f32; N_MELS * N_FFT_BINS];

    for m in 0..N_MELS {
        let lower_edge = edges[m];
        let centre = edges[m + 1];
        let upper_edge = edges[m + 2];
        let lower_width = centre - lower_edge;
        let upper_width = upper_edge - centre;
        let enorm = 2.0 / (upper_edge - lower_edge);
        let row = &mut weights[m * N_FFT_BINS..(m + 1) * N_FFT_BINS];

        for (j, slot) in row.iter_mut().enumerate() {
            let f = (j as f64) * bin_hz;
            let lower = (f - lower_edge) / lower_width;
            let upper = (upper_edge - f) / upper_width;
            let w = lower.min(upper).max(0.0) * enorm;
            *slot = w as f32;
        }
    }
    weights
}

/// Return how many frames the spectrogram of `n_samples` samples has.
#[must_use]
pub const fn frame_count(n_samples: usize) -> usize {
    1 + n_samples / HOP
}

/// Row-major mel power spectrogram of shape `(n_frames, n_mels)`.
///
/// Element `(frame, bin)` lies at `as_slice()[frame * n_mels + bin]`.
#[derive(Debug, Clone, PartialEq)]
pub struct MelSpectrogram {
    data: Vec<f32>,
    n_frames: usize,
    n_mels: usize,
}

impl MelSpectrogram {
    /// Wrap a flat row-major buffer after validating its dimensions.
    ///
    /// # Errors
    /// Returns [`DspError::InvalidParameter`] if `n_frames * n_mels` overflows `usize`,
    /// or [`DspError::ShapeMismatch`] if `data.len() != n_frames * n_mels`.
    pub fn new(data: Vec<f32>, n_frames: usize, n_mels: usize) -> Result<Self, DspError> {
        let expected = n_frames
            .checked_mul(n_mels)
            .ok_or(DspError::InvalidParameter(
                "spectrogram dimensions overflow usize",
            ))?;
        if data.len() != expected {
            return Err(DspError::ShapeMismatch {
                expected,
                actual: data.len(),
            });
        }
        Ok(Self {
            data,
            n_frames,
            n_mels,
        })
    }

    pub(crate) fn from_raw(data: Vec<f32>, n_frames: usize, n_mels: usize) -> Self {
        debug_assert_eq!(data.len(), n_frames * n_mels);
        Self {
            data,
            n_frames,
            n_mels,
        }
    }

    /// Number of time frames (rows).
    #[must_use]
    pub fn n_frames(&self) -> usize {
        self.n_frames
    }

    /// Number of mel frequency bins (columns).
    #[must_use]
    pub fn n_mels(&self) -> usize {
        self.n_mels
    }

    /// Returns `true` when the spectrogram has zero frames.
    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.n_frames == 0
    }

    /// Underlying row-major slice of length `n_frames * n_mels`.
    #[must_use]
    pub fn as_slice(&self) -> &[f32] {
        &self.data
    }

    /// Consume the spectrogram and return its underlying row-major buffer.
    #[must_use]
    pub fn into_vec(self) -> Vec<f32> {
        self.data
    }

    /// Return frame `index` as a slice of length `n_mels`, if in bounds.
    #[must_use]
    pub fn frame(&self, index: usize) -> Option<&[f32]> {
        if index >= self.n_frames {
            return None;
        }
        let start = index * self.n_mels;
        Some(&self.data[start..start + self.n_mels])
    }

    /// Return the mel power at `(frame, mel_bin)`, if in bounds.
    #[must_use]
    pub fn get(&self, frame: usize, mel_bin: usize) -> Option<f32> {
        if frame >= self.n_frames || mel_bin >= self.n_mels {
            return None;
        }
        Some(self.data[frame * self.n_mels + mel_bin])
    }

    /// Returns `true` if every cell is finite (neither `NaN` nor infinite).
    #[must_use]
    pub fn is_finite(&self) -> bool {
        self.data.iter().all(|v| v.is_finite())
    }
}

struct SparseFilter {
    start: usize,
    weights: Vec<f32>,
}

struct SpectrogramKernel {
    window: [f64; N_FFT],
    fft: Arc<dyn RealToComplex<f64>>,
    sparse_filters: Vec<SparseFilter>,
}

fn kernel() -> &'static SpectrogramKernel {
    static KERNEL: OnceLock<SpectrogramKernel> = OnceLock::new();
    KERNEL.get_or_init(|| {
        let mut window = [0.0_f64; N_FFT];
        for (i, slot) in window.iter_mut().enumerate() {
            *slot = 0.5 - 0.5 * (2.0 * PI * (i as f64) / (N_FFT as f64)).cos();
        }
        let mut planner = RealFftPlanner::<f64>::new();
        let fft = planner.plan_fft_forward(N_FFT);

        let dense = mel_filterbank();
        let mut sparse_filters = Vec::with_capacity(N_MELS);
        for m in 0..N_MELS {
            let row = &dense[m * N_FFT_BINS..(m + 1) * N_FFT_BINS];
            let first = row.iter().position(|&w| w > 0.0).unwrap_or(0);
            let last = row.iter().rposition(|&w| w > 0.0).unwrap_or(first);
            let weights = if row[first] > 0.0 {
                row[first..=last].to_vec()
            } else {
                Vec::new()
            };
            sparse_filters.push(SparseFilter {
                start: first,
                weights,
            });
        }

        SpectrogramKernel {
            window,
            fft,
            sparse_filters,
        }
    })
}

/// Streaming mel power spectrogram over consecutive blocks of 384 kHz mono audio.
///
/// Any block boundaries produce the exact same spectrogram as a single [`mel_power`]
/// call. Only the unfinished frame tail (fewer than `N_FFT` samples) is retained
/// between [`MelStream::add`] calls, so memory beside the output spectrogram stays
/// constant regardless of recording length.
pub struct MelStream {
    kernel: &'static SpectrogramKernel,
    pending: Vec<f32>,
    output: Vec<f32>,
    n_samples: usize,
    fft_in: Vec<f64>,
    fft_out: Vec<Complex<f64>>,
    fft_scratch: Vec<Complex<f64>>,
    power: Vec<f32>,
    frame_buf: [f32; N_FFT],
}

impl Default for MelStream {
    fn default() -> Self {
        Self::new()
    }
}

/// Upper bound on advisory upfront output pre-allocation in `MelStream`
/// (`32_768` frames ≈ 65.5 s at 384 kHz ≈ 16 MiB of `f32` mel power).
const MAX_PREALLOC_FRAMES: usize = 32_768;

impl MelStream {
    /// Start an empty stream, pre-padded by `N_FFT / 2` leading zeros.
    #[must_use]
    pub fn new() -> Self {
        Self::with_capacity_frames(0)
    }

    /// Start an empty stream with an advisory output pre-allocation for `expected_samples`.
    ///
    /// Pre-allocation is capped at `32_768` frames (16 MiB) and uses fallible reservation,
    /// so arbitrary hints (including `usize::MAX`) never panic or abort; the output buffer
    /// still grows normally if more audio is streamed.
    #[must_use]
    pub fn with_capacity_samples(expected_samples: usize) -> Self {
        Self::with_capacity_frames(frame_count(expected_samples))
    }

    fn with_capacity_frames(expected_frames: usize) -> Self {
        let k = kernel();
        // Maximum pending length occurs in `finish()` when up to `N_FFT - 1` leftover
        // samples receive `N_FFT / 2` trailing zeros.
        let mut pending = Vec::with_capacity(N_FFT + N_FFT / 2);
        pending.resize(N_FFT / 2, 0.0_f32);

        let mut output = Vec::new();
        let cap_elems = expected_frames
            .min(MAX_PREALLOC_FRAMES)
            .saturating_mul(N_MELS);
        let _ = output.try_reserve_exact(cap_elems);

        Self {
            kernel: k,
            pending,
            output,
            n_samples: 0,
            fft_in: k.fft.make_input_vec(),
            fft_out: k.fft.make_output_vec(),
            fft_scratch: k.fft.make_scratch_vec(),
            power: vec![0.0_f32; N_FFT_BINS],
            frame_buf: [0.0_f32; N_FFT],
        }
    }

    /// Number of audio samples added so far.
    #[must_use]
    pub fn n_samples(&self) -> usize {
        self.n_samples
    }

    /// Number of unconsumed padded samples currently buffered (always `< N_FFT` after `add`).
    #[must_use]
    pub fn pending_len(&self) -> usize {
        self.pending.len()
    }

    /// Allocated sample capacity of the internal pending buffer.
    #[must_use]
    pub fn pending_capacity(&self) -> usize {
        self.pending.capacity()
    }

    /// Add the next block of mono audio and transform every complete STFT frame.
    ///
    /// On any error (`NonFiniteInput`, `InvalidParameter`, or `NonFiniteOutput`), stream
    /// state (`n_samples`, pending tail, and accumulated output frames) is left unchanged.
    ///
    /// # Errors
    /// Returns [`DspError::NonFiniteInput`] if `block` contains `NaN` or infinity,
    /// [`DspError::InvalidParameter`] on sample-count overflow, or
    /// [`DspError::NonFiniteOutput`] if power computation overflows.
    pub fn add(&mut self, block: &[f32]) -> Result<(), DspError> {
        if !block.iter().all(|s| s.is_finite()) {
            return Err(DspError::NonFiniteInput);
        }
        let next_total = self
            .n_samples
            .checked_add(block.len())
            .ok_or(DspError::InvalidParameter("sample count overflow"))?;
        if block.is_empty() {
            return Ok(());
        }

        let p = self.pending.len();
        let b = block.len();
        let total = p + b;

        if total < N_FFT {
            self.pending.extend_from_slice(block);
            self.n_samples = next_total;
            return Ok(());
        }

        let saved_output_len = self.output.len();

        // First process every frame that starts inside `self.pending`.
        let mut cursor = 0_usize;
        while cursor < p && cursor + N_FFT <= total {
            let from_pending = p - cursor;
            let from_block = N_FFT - from_pending;
            self.frame_buf[..from_pending].copy_from_slice(&self.pending[cursor..]);
            self.frame_buf[from_pending..].copy_from_slice(&block[..from_block]);
            // Copy to local stack array so `&mut self` can process without aliasing `self.frame_buf`.
            let frame = self.frame_buf;
            if let Err(err) = self.process_frame(&frame) {
                self.output.truncate(saved_output_len);
                return Err(err);
            }
            cursor += HOP;
        }

        if cursor < p {
            // Next frame still begins inside `self.pending`, and fewer than `N_FFT` samples remain.
            self.pending.drain(..cursor);
            self.pending.extend_from_slice(block);
        } else {
            // Next frame begins inside `block`: read complete frames directly without copying.
            let mut b_off = cursor - p;
            while b_off + N_FFT <= b {
                if let Err(err) = self.process_frame(&block[b_off..b_off + N_FFT]) {
                    self.output.truncate(saved_output_len);
                    return Err(err);
                }
                b_off += HOP;
            }
            self.pending.clear();
            self.pending.extend_from_slice(&block[b_off..]);
        }

        self.n_samples = next_total;
        Ok(())
    }

    /// Pad the tail with `N_FFT / 2` zeros, transform the remaining frames, and return
    /// the completed spectrogram.
    ///
    /// # Errors
    /// Returns [`DspError::NonFiniteOutput`] if power computation overflows.
    pub fn finish(mut self) -> Result<MelSpectrogram, DspError> {
        self.pending.resize(self.pending.len() + N_FFT / 2, 0.0_f32);
        let mut cursor = 0_usize;
        while cursor + N_FFT <= self.pending.len() {
            let mut frame = [0.0_f32; N_FFT];
            frame.copy_from_slice(&self.pending[cursor..cursor + N_FFT]);
            self.process_frame(&frame)?;
            cursor += HOP;
        }
        let n_frames = self.output.len() / N_MELS;
        Ok(MelSpectrogram::from_raw(self.output, n_frames, N_MELS))
    }

    fn process_frame(&mut self, frame: &[f32]) -> Result<(), DspError> {
        for ((dst, &s), &w) in self
            .fft_in
            .iter_mut()
            .zip(frame.iter())
            .zip(self.kernel.window.iter())
        {
            *dst = f64::from(s) * w;
        }

        self.kernel
            .fft
            .process_with_scratch(&mut self.fft_in, &mut self.fft_out, &mut self.fft_scratch)
            .map_err(|_| DspError::NonFiniteOutput)?;

        let mut any_non_finite = false;
        for (p, c) in self.power.iter_mut().zip(self.fft_out.iter()) {
            let re = c.re as f32;
            let im = c.im as f32;
            let mag_sq = re * re + im * im;
            any_non_finite |= !mag_sq.is_finite();
            *p = mag_sq;
        }

        let mut out_row = [0.0_f32; N_MELS];
        for (dst, filter) in out_row.iter_mut().zip(self.kernel.sparse_filters.iter()) {
            let slice = &self.power[filter.start..filter.start + filter.weights.len()];
            let mut acc = 0.0_f32;
            for (&p, &w) in slice.iter().zip(filter.weights.iter()) {
                acc += p * w;
            }
            any_non_finite |= !acc.is_finite();
            *dst = acc;
        }
        if any_non_finite {
            return Err(DspError::NonFiniteOutput);
        }
        self.output.extend_from_slice(&out_row);

        Ok(())
    }
}

/// Compute the mel power spectrogram of 384 kHz mono audio in one call.
///
/// Empty input yields one frame of `N_MELS` zeros (`frame_count(0) == 1`),
/// matching `silvasonic.bats.spectrogram.mel_power`.
///
/// # Errors
/// Returns [`DspError::NonFiniteInput`] if `samples` contains `NaN` or infinity,
/// or [`DspError::NonFiniteOutput`] if intermediate power overflows `f32`.
pub fn mel_power(samples: &[f32]) -> Result<MelSpectrogram, DspError> {
    let mut stream = MelStream::with_capacity_frames(frame_count(samples.len()));
    stream.add(samples)?;
    stream.finish()
}

/// Compute the mel power spectrogram from an iterator of consecutive audio blocks.
///
/// Returns `(spectrogram, total_samples)`.
///
/// # Errors
/// Propagates any [`DspError`] from [`MelStream::add`] or [`MelStream::finish`].
pub fn mel_power_stream<'a, I>(blocks: I) -> Result<(MelSpectrogram, usize), DspError>
where
    I: IntoIterator<Item = &'a [f32]>,
{
    let mut stream = MelStream::new();
    for block in blocks {
        stream.add(block)?;
    }
    let n_samples = stream.n_samples();
    let mel = stream.finish()?;
    Ok((mel, n_samples))
}

/// Apply BSG-BAT's per-segment normalisation to a row-major `(n_frames, n_mels)`
/// log-mel spectrogram.
///
/// Standardises over the whole segment, subtracts each mel bin's median over time,
/// and clips to `[0.0, 6.0]`. A segment with zero variance (such as digital silence)
/// returns all zeros.
///
/// # Errors
/// Returns [`DspError::ShapeMismatch`] if `log_mel.len() != n_frames * n_mels`,
/// [`DspError::InvalidParameter`] on dimension overflow, [`DspError::NonFiniteInput`]
/// if `log_mel` contains `NaN` or infinity, or [`DspError::NonFiniteOutput`] if
/// standardisation overflows.
pub fn normalize(log_mel: &[f32], n_frames: usize, n_mels: usize) -> Result<Vec<f32>, DspError> {
    let expected = n_frames
        .checked_mul(n_mels)
        .ok_or(DspError::InvalidParameter(
            "normalize dimensions overflow usize",
        ))?;
    if log_mel.len() != expected {
        return Err(DspError::ShapeMismatch {
            expected,
            actual: log_mel.len(),
        });
    }
    if !log_mel.iter().all(|v| v.is_finite()) {
        return Err(DspError::NonFiniteInput);
    }
    if log_mel.is_empty() {
        return Ok(Vec::new());
    }

    let count = log_mel.len() as f64;
    let mean_f64 = log_mel.iter().map(|&v| f64::from(v)).sum::<f64>() / count;
    let var_f64 = log_mel
        .iter()
        .map(|&v| {
            let d = f64::from(v) - mean_f64;
            d * d
        })
        .sum::<f64>()
        / count;
    let std_f32 = var_f64.sqrt() as f32;
    if !std_f32.is_finite() || std_f32 <= 0.0 {
        return Ok(vec![0.0_f32; log_mel.len()]);
    }

    let mean_f32 = mean_f64 as f32;
    let mut out = Vec::with_capacity(log_mel.len());
    for &v in log_mel {
        let s = (v - mean_f32) / std_f32;
        if !s.is_finite() {
            return Err(DspError::NonFiniteOutput);
        }
        out.push(s);
    }

    let mut col = vec![0.0_f32; n_frames];
    let mid = n_frames / 2;
    for b in 0..n_mels {
        for f in 0..n_frames {
            col[f] = out[f * n_mels + b];
        }
        let median = if n_frames % 2 == 1 {
            let (_, m, _) = col.select_nth_unstable_by(mid, f32::total_cmp);
            *m
        } else {
            let (left, hi, _) = col.select_nth_unstable_by(mid, f32::total_cmp);
            let lo = left.iter().copied().fold(f32::NEG_INFINITY, f32::max);
            (lo + *hi) * 0.5_f32
        };

        for f in 0..n_frames {
            let idx = f * n_mels + b;
            out[idx] = (out[idx] - median).clamp(0.0_f32, 6.0_f32);
        }
    }

    Ok(out)
}

/// Build the normalised log-mel model input of shape `(WINDOW_FRAMES, N_MELS)`
/// starting at frame `start`.
///
/// Windows extending beyond `mel.n_frames()` are zero-padded in linear mel power
/// before taking `log10(power + LOG_FLOOR)`, matching `silvasonic.bats.spectrogram.segment`.
///
/// # Errors
/// Returns [`DspError::ShapeMismatch`] if `mel.n_mels() != N_MELS`,
/// [`DspError::NonFiniteInput`] if `mel` contains `NaN` or infinity, or
/// [`DspError::NonFiniteOutput`] if any cell satisfies `power + LOG_FLOOR <= 0.0`.
pub fn segment(mel: &MelSpectrogram, start: usize) -> Result<Vec<f32>, DspError> {
    if mel.n_mels() != N_MELS {
        return Err(DspError::ShapeMismatch {
            expected: N_MELS,
            actual: mel.n_mels(),
        });
    }
    if !mel.is_finite() {
        return Err(DspError::NonFiniteInput);
    }

    let pad_log = LOG_FLOOR.log10();
    let mut log_mel = vec![pad_log; WINDOW_FRAMES * N_MELS];
    let avail = mel.n_frames().saturating_sub(start).min(WINDOW_FRAMES);
    if avail > 0 {
        let src_data = mel.as_slice();
        let src_start = start * N_MELS;
        let count = avail * N_MELS;
        for (dst, &v) in log_mel[..count]
            .iter_mut()
            .zip(&src_data[src_start..src_start + count])
        {
            let shifted = v + LOG_FLOOR;
            if !shifted.is_finite() || shifted <= 0.0 {
                return Err(DspError::NonFiniteOutput);
            }
            *dst = shifted.log10();
        }
    }

    normalize(&log_mel, WINDOW_FRAMES, N_MELS)
}

/// Return ascending start frames of the analysis windows for a spectrogram of
/// `n_frames` frames advancing by `step` frames.
///
/// Recordings with `n_frames <= WINDOW_FRAMES` receive a single window `[0]`.
/// When the last regular window ends before `n_frames`, an additional window is
/// aligned to `n_frames - WINDOW_FRAMES` so every frame is covered.
///
/// # Errors
/// Returns [`DspError::InvalidParameter`] if `step == 0`.
pub fn window_starts(n_frames: usize, step: usize) -> Result<Vec<usize>, DspError> {
    if step == 0 {
        return Err(DspError::InvalidParameter("step must be at least 1"));
    }
    if n_frames <= WINDOW_FRAMES {
        return Ok(vec![0]);
    }
    let last = n_frames - WINDOW_FRAMES;
    let mut starts: Vec<usize> = (0..=last).step_by(step).collect();
    if starts.last().copied() != Some(last) {
        starts.push(last);
    }
    Ok(starts)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn with_capacity_samples_caps_output_preallocation() {
        let max_cap = MAX_PREALLOC_FRAMES * N_MELS;
        for hint in [
            4 * MAX_PREALLOC_FRAMES * HOP,
            (u32::MAX as usize) / 2,
            usize::MAX,
        ] {
            let stream = MelStream::with_capacity_samples(hint);
            assert!(
                stream.output.capacity() <= max_cap,
                "hint={hint} reserved {} elements (> {max_cap} cap)",
                stream.output.capacity()
            );
        }

        // Small hints reserve at least the requested frames without exceeding the cap.
        let small = MelStream::with_capacity_samples(10 * HOP);
        assert!(small.output.capacity() >= frame_count(10 * HOP) * N_MELS);
        assert!(small.output.capacity() <= max_cap);
    }
}
