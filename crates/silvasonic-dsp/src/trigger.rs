//! Ultrasonic activity trigger (rule 3), matching `silvasonic.bats.trigger`.
//!
//! Computes each frame's and each analysis window's excess in decibels above the
//! per-bin background floor (bounded averaged floor, gap-bounded plain floor,
//! periodicity detection for electronic pulse trains, and sustained-call opening).

use std::sync::OnceLock;

use crate::error::DspError;
use crate::spectrogram::{LOG_FLOOR, MelSpectrogram, N_MELS, WINDOW_FRAMES, mel_frequencies};

/// Trigger rule version (`TRIGGER_RULE` in `silvasonic.core.schemas.bats`).
pub const TRIGGER_RULE: u32 = 3;
/// Lower quantile used as each mel bin's plain noise floor.
pub const FLOOR_QUANTILE: f64 = 0.25;
/// Quietest-frame quantile used to bound the plain floor over gaps between calls.
pub const GAP_QUANTILE: f64 = 0.02;
/// Maximum dB the plain floor may lie above the bin's quietest frames (`GAP_QUANTILE`).
pub const GAP_RISE_DB: f64 = 12.0;
/// Block length in frames (40 ms) averaged over for the averaged floor.
pub const FLOOR_BLOCK_FRAMES: usize = 20;
/// Maximum dB the averaged floor may lie above the plain floor outside periodic bins.
pub const AVERAGED_RISE_DB: f64 = 8.0;
/// Inclusive lag range in frames (4 to 20 ms, 50 to 250 Hz) checked for pulse trains.
pub const PERIOD_FRAMES: (usize, usize) = (2, 10);
/// Minimum normalised autocorrelation peak for a bin to be treated as a periodic pulse train.
pub const PERIODICITY_MIN: f64 = 0.5;
/// Consecutive frames (16 ms) a cell must stay above the plain floor to count as sustained.
pub const SUSTAINED_FRAMES: usize = 8;
/// Minimum number of mel bins per frame that must reach the frame's level.
pub const MIN_BINS: usize = 2;
/// Minimum number of frames per window that must reach the window's level.
pub const MIN_FRAMES: usize = 2;
/// Floor level in dB returned in place of `-infinity` for silent frames or short windows.
pub const LEVEL_FLOOR_DB: f64 = -120.0;
/// Frames whose bins all have power below this threshold are digital silence.
pub const SILENT_POWER: f32 = 1e-20;

const RATIO_FLOOR: f32 = 1e-12; // 10^(LEVEL_FLOOR_DB / 10)
const ENVELOPE_FLOOR: f64 = 1e-20; // SILENT_POWER in f64

const _: () = assert!(MIN_BINS == 2);
const _: () = assert!(MIN_FRAMES == 2);

#[inline]
fn gap_rise_factor() -> f32 {
    10.0_f64.powf(GAP_RISE_DB / 10.0) as f32
}

#[inline]
fn averaged_rise_factor() -> f32 {
    10.0_f64.powf(AVERAGED_RISE_DB / 10.0) as f32
}

fn mel_centres() -> &'static [f64] {
    static CENTRES: OnceLock<Vec<f64>> = OnceLock::new();
    CENTRES.get_or_init(|| mel_frequencies(N_MELS + 2)[1..=N_MELS].to_vec())
}

/// Return the index of the first mel bin whose centre frequency is at or above
/// `min_frequency_hz`, always leaving at least `MIN_BINS` bins.
///
/// # Errors
/// Returns [`DspError::InvalidParameter`] if `min_frequency_hz` is `NaN` or infinite.
pub fn band_start(min_frequency_hz: f64) -> Result<usize, DspError> {
    if !min_frequency_hz.is_finite() {
        return Err(DspError::InvalidParameter(
            "min_frequency_hz must be finite",
        ));
    }
    let centres = mel_centres();
    let first = centres.partition_point(|&c| c < min_frequency_hz);
    Ok(first.min(N_MELS - MIN_BINS))
}

/// Return the frames of `mel` that are not digital silence (at least one bin `>= SILENT_POWER`).
///
/// If no frame reaches `SILENT_POWER`, all frames are returned unchanged.
///
/// # Errors
/// Returns [`DspError::NonFiniteInput`] if `mel` contains `NaN` or infinity.
pub fn sounding(mel: &MelSpectrogram) -> Result<MelSpectrogram, DspError> {
    if !mel.is_finite() {
        return Err(DspError::NonFiniteInput);
    }
    let n_frames = mel.n_frames();
    let n_mels = mel.n_mels();
    if n_frames == 0 || n_mels == 0 {
        return Ok(mel.clone());
    }

    let data = mel.as_slice();
    let mut heard_indices = Vec::with_capacity(n_frames);
    for f in 0..n_frames {
        let row = &data[f * n_mels..(f + 1) * n_mels];
        if row.iter().any(|&v| v >= SILENT_POWER) {
            heard_indices.push(f);
        }
    }

    if heard_indices.is_empty() || heard_indices.len() == n_frames {
        return Ok(mel.clone());
    }

    let mut out = Vec::with_capacity(heard_indices.len() * n_mels);
    for f in heard_indices {
        out.extend_from_slice(&data[f * n_mels..(f + 1) * n_mels]);
    }
    let out_frames = out.len() / n_mels;
    Ok(MelSpectrogram::from_raw(out, out_frames, n_mels))
}

fn background_band_from_mel(mel: &MelSpectrogram, start_bin: usize) -> (Vec<f32>, Vec<f32>) {
    let n_frames = mel.n_frames();
    let n_mels = mel.n_mels();
    let n_band = n_mels - start_bin;
    let data = mel.as_slice();

    // Collect non-silent frame indices in the trigger band.
    let mut heard_indices = Vec::with_capacity(n_frames);
    for f in 0..n_frames {
        let row = &data[f * n_mels + start_bin..(f + 1) * n_mels];
        if row.iter().any(|&v| v >= SILENT_POWER) {
            heard_indices.push(f);
        }
    }
    let all_heard = heard_indices.is_empty() || heard_indices.len() == n_frames;
    let n_heard = if all_heard {
        n_frames
    } else {
        heard_indices.len()
    };

    // Transpose the band's heard frames into column-major layout (n_band x n_heard) in
    // cache-friendly tiles so every bin's quantile, running-sum, and periodicity run
    // over contiguous L1-resident slices.
    let mut cols = vec![0.0_f32; n_band * n_heard];
    const TILE: usize = 64;
    if all_heard {
        for f0 in (0..n_frames).step_by(TILE) {
            let f1 = (f0 + TILE).min(n_frames);
            for b in 0..n_band {
                let dst = &mut cols[b * n_heard + f0..b * n_heard + f1];
                for (df, slot) in dst.iter_mut().enumerate() {
                    *slot = data[(f0 + df) * n_mels + start_bin + b];
                }
            }
        }
    } else {
        for i0 in (0..n_heard).step_by(TILE) {
            let i1 = (i0 + TILE).min(n_heard);
            for b in 0..n_band {
                let dst = &mut cols[b * n_heard + i0..b * n_heard + i1];
                for (di, slot) in dst.iter_mut().enumerate() {
                    let f = heard_indices[i0 + di];
                    *slot = data[f * n_mels + start_bin + b];
                }
            }
        }
    }

    let k_floor = (FLOOR_QUANTILE * ((n_heard - 1) as f64)) as usize;
    let k_gap = (GAP_QUANTILE * ((n_heard - 1) as f64)) as usize;
    let gap_factor = gap_rise_factor();
    let avg_factor = averaged_rise_factor();

    let block = FLOOR_BLOCK_FRAMES.min(n_heard);
    let n_runs = n_heard - block + 1;
    let k_avg = (FLOOR_QUANTILE * ((n_runs - 1) as f64)) as usize;
    let block_f64 = block as f64;

    let mut scratch = vec![0.0_f32; n_heard];
    let mut cumsum = vec![0.0_f64; n_heard];
    let mut runs = vec![0.0_f64; n_runs];

    let mut floor = Vec::with_capacity(n_band);
    let mut held = Vec::with_capacity(n_band);

    for b in 0..n_band {
        let col = &cols[b * n_heard..(b + 1) * n_heard];

        // Plain floor (lower quartile bounded above GAP_QUANTILE).
        scratch.copy_from_slice(col);
        let (left, q_floor_ref, _) = scratch.select_nth_unstable_by(k_floor, f32::total_cmp);
        let q_floor = *q_floor_ref;
        let q_gap = if k_gap == k_floor {
            q_floor
        } else {
            let (_, q_gap_ref, _) = left.select_nth_unstable_by(k_gap, f32::total_cmp);
            *q_gap_ref
        };
        let plain_b = q_floor.min(q_gap * gap_factor);

        // Averaged floor (running sums in f64 over FLOOR_BLOCK_FRAMES).
        let mut acc = 0.0_f64;
        for (dst, &v) in cumsum.iter_mut().zip(col.iter()) {
            acc += f64::from(v);
            *dst = acc;
        }
        runs[0] = cumsum[block - 1];
        for r in 1..n_runs {
            runs[r] = cumsum[r + block - 1] - cumsum[r - 1];
        }
        let (_, kth, _) = runs.select_nth_unstable_by(k_avg, f64::total_cmp);
        let avg_b = (*kth / block_f64) as f32;

        let mut fl_b = avg_b.min(plain_b * avg_factor);
        let mut hd_b = plain_b;
        if fl_b < avg_b && periodicity_unchecked(col, f64::from(plain_b)) >= PERIODICITY_MIN {
            fl_b = avg_b;
            hd_b = avg_b;
        }

        floor.push(fl_b.max(LOG_FLOOR));
        held.push(hd_b.max(LOG_FLOOR));
    }

    (floor, held)
}

fn quantile_per_bin(mel: &MelSpectrogram, quantile: f64) -> Vec<f32> {
    let n_frames = mel.n_frames();
    let n_mels = mel.n_mels();
    let data = mel.as_slice();
    let k = (quantile * ((n_frames - 1) as f64)) as usize;
    let mut col = vec![0.0_f32; n_frames];
    let mut out = Vec::with_capacity(n_mels);

    for b in 0..n_mels {
        for f in 0..n_frames {
            col[f] = data[f * n_mels + b];
        }
        let (_, kth, _) = col.select_nth_unstable_by(k, f32::total_cmp);
        out.push(*kth);
    }
    out
}

/// Return each mel bin's lower quartile (`FLOOR_QUANTILE`) of power over time.
///
/// # Errors
/// Returns [`DspError::NonFiniteInput`] if `mel` contains `NaN` or infinity, or
/// [`DspError::InvalidParameter`] if `mel` has zero frames.
pub fn noise_floor(mel: &MelSpectrogram) -> Result<Vec<f32>, DspError> {
    if !mel.is_finite() {
        return Err(DspError::NonFiniteInput);
    }
    if mel.is_empty() {
        return Err(DspError::InvalidParameter(
            "spectrogram must have at least one frame",
        ));
    }
    Ok(quantile_per_bin(mel, FLOOR_QUANTILE))
}

/// Return each mel bin's plain floor: the lower quartile (`FLOOR_QUANTILE`), bounded to
/// at most `GAP_RISE_DB` above its quietest frames (`GAP_QUANTILE`).
///
/// # Errors
/// Returns [`DspError::NonFiniteInput`] if `mel` contains `NaN` or infinity,
/// [`DspError::InvalidParameter`] if `mel` has zero frames, or
/// [`DspError::NonFiniteOutput`] if scaling the gap quantile overflows `f32`.
pub fn plain_floor(mel: &MelSpectrogram) -> Result<Vec<f32>, DspError> {
    if !mel.is_finite() {
        return Err(DspError::NonFiniteInput);
    }
    if mel.is_empty() {
        return Err(DspError::InvalidParameter(
            "spectrogram must have at least one frame",
        ));
    }

    let n_frames = mel.n_frames();
    let n_mels = mel.n_mels();
    let data = mel.as_slice();
    let k_floor = (FLOOR_QUANTILE * ((n_frames - 1) as f64)) as usize;
    let k_gap = (GAP_QUANTILE * ((n_frames - 1) as f64)) as usize;
    let factor = gap_rise_factor();

    let mut col = vec![0.0_f32; n_frames];
    let mut out = Vec::with_capacity(n_mels);

    for b in 0..n_mels {
        for f in 0..n_frames {
            col[f] = data[f * n_mels + b];
        }
        let (left, q_floor_ref, _) = col.select_nth_unstable_by(k_floor, f32::total_cmp);
        let q_floor = *q_floor_ref;
        let q_gap = if k_gap == k_floor {
            q_floor
        } else {
            let (_, q_gap_ref, _) = left.select_nth_unstable_by(k_gap, f32::total_cmp);
            *q_gap_ref
        };
        let bound = q_gap * factor;
        let val = q_floor.min(bound);
        if !val.is_finite() {
            return Err(DspError::NonFiniteOutput);
        }
        out.push(val);
    }
    Ok(out)
}

fn averaged_floor_unchecked(mel: &MelSpectrogram) -> Vec<f32> {
    let n_frames = mel.n_frames();
    let n_mels = mel.n_mels();
    let data = mel.as_slice();
    let block = FLOOR_BLOCK_FRAMES.min(n_frames);
    let n_runs = n_frames - block + 1;
    let k = (FLOOR_QUANTILE * ((n_runs - 1) as f64)) as usize;
    let block_f64 = block as f64;

    let mut cumsum = vec![0.0_f64; n_frames];
    let mut runs = vec![0.0_f64; n_runs];
    let mut out = Vec::with_capacity(n_mels);

    for b in 0..n_mels {
        let mut acc = 0.0_f64;
        for f in 0..n_frames {
            acc += f64::from(data[f * n_mels + b]);
            cumsum[f] = acc;
        }
        runs[0] = cumsum[block - 1];
        for r in 1..n_runs {
            runs[r] = cumsum[r + block - 1] - cumsum[r - 1];
        }
        let (_, kth, _) = runs.select_nth_unstable_by(k, f64::total_cmp);
        out.push((*kth / block_f64) as f32);
    }
    out
}

/// Return each mel bin's floor after averaging over runs of `FLOOR_BLOCK_FRAMES` frames.
///
/// Running sums are accumulated in `f64` one column at a time, matching Python.
///
/// # Errors
/// Returns [`DspError::NonFiniteInput`] if `mel` contains `NaN` or infinity, or
/// [`DspError::InvalidParameter`] if `mel` has zero frames.
pub fn averaged_floor(mel: &MelSpectrogram) -> Result<Vec<f32>, DspError> {
    if !mel.is_finite() {
        return Err(DspError::NonFiniteInput);
    }
    if mel.is_empty() {
        return Err(DspError::InvalidParameter(
            "spectrogram must have at least one frame",
        ));
    }
    Ok(averaged_floor_unchecked(mel))
}

fn periodicity_unchecked(column: &[f32], floor: f64) -> f64 {
    let (lo, hi) = PERIOD_FRAMES;
    let n = column.len();
    if n < 2 * (hi + 1) {
        return -1.0;
    }

    let min_val = floor.max(ENVELOPE_FLOOR);
    let mut envelope = Vec::with_capacity(n);
    let mut sums = Vec::with_capacity(n + 1);
    sums.push(0.0_f64);
    let mut running = 0.0_f64;
    for &v in column {
        let e = f64::from(v).max(min_val).log10();
        envelope.push(e);
        running += e;
        sums.push(running);
    }

    let half = FLOOR_BLOCK_FRAMES / 2;
    let mut sum_env = 0.0_f64;
    for (i, e) in envelope.iter_mut().enumerate() {
        let start = i.saturating_sub(half);
        let end = (i + half + 1).min(n);
        *e -= (sums[end] - sums[start]) / ((end - start) as f64);
        sum_env += *e;
    }

    let mean = sum_env / (n as f64);
    let mut energy = 0.0_f64;
    for e in &mut envelope {
        *e -= mean;
        energy += *e * *e;
    }
    if !energy.is_finite() || energy <= 0.0 {
        return -1.0;
    }

    let mut acf = vec![0.0_f64; hi + 2];
    acf[0] = 1.0;
    for (lag, slot) in acf.iter_mut().enumerate().skip(1) {
        let dot: f64 = envelope[..n - lag]
            .iter()
            .zip(&envelope[lag..])
            .map(|(&a, &b)| a * b)
            .sum();
        *slot = dot / energy;
    }

    let mut best: Option<f64> = None;
    for lag in lo..=hi {
        if acf[lag] >= acf[lag - 1] && acf[lag] >= acf[lag + 1] {
            best = Some(match best {
                Some(prev) => prev.max(acf[lag]),
                None => acf[lag],
            });
        }
    }
    best.unwrap_or(-1.0)
}

/// Return how strongly one mel bin's power repeats with a period in `PERIOD_FRAMES` (4 to 20 ms).
///
/// Returns `-1.0` when the column is too short (`< 2 * (PERIOD_FRAMES.1 + 1)`), has zero
/// envelope variance, or has no autocorrelation peak within `PERIOD_FRAMES`.
///
/// # Errors
/// Returns [`DspError::InvalidParameter`] if `floor` is not finite, or
/// [`DspError::NonFiniteInput`] if `column` contains `NaN` or infinity.
pub fn periodicity(column: &[f32], floor: f64) -> Result<f64, DspError> {
    if !floor.is_finite() {
        return Err(DspError::InvalidParameter("floor must be finite"));
    }
    if !column.iter().all(|v| v.is_finite()) {
        return Err(DspError::NonFiniteInput);
    }
    Ok(periodicity_unchecked(column, floor))
}

/// Return each mel bin's `(floor, held)` background floors, raised to at least `LOG_FLOOR`.
///
/// Both floors are estimated over the non-silent frames ([`sounding`]).
///
/// # Errors
/// Returns [`DspError::NonFiniteInput`] if `mel` contains `NaN` or infinity, or
/// [`DspError::InvalidParameter`] if `mel` has zero frames.
pub fn background(mel: &MelSpectrogram) -> Result<(Vec<f32>, Vec<f32>), DspError> {
    if !mel.is_finite() {
        return Err(DspError::NonFiniteInput);
    }
    if mel.is_empty() {
        return Err(DspError::InvalidParameter(
            "spectrogram must have at least one frame",
        ));
    }
    if mel.n_mels() == 0 {
        return Ok((Vec::new(), Vec::new()));
    }
    Ok(background_band_from_mel(mel, 0))
}

/// Return for each frame how far it rises above the per-bin background in decibels.
///
/// Only mel bins from [`band_start`]`(min_frequency_hz)` upward are evaluated.
/// An empty spectrogram (`n_frames == 0`) yields an empty `Vec`.
///
/// # Errors
/// Returns [`DspError::InvalidParameter`] if `min_frequency_hz` is not finite,
/// [`DspError::ShapeMismatch`] if `mel.n_mels() != N_MELS`,
/// [`DspError::NonFiniteInput`] if `mel` contains `NaN` or infinity, or
/// [`DspError::NonFiniteOutput`] if excess ratios overflow `f32`.
pub fn frame_levels(mel: &MelSpectrogram, min_frequency_hz: f64) -> Result<Vec<f32>, DspError> {
    let start_bin = band_start(min_frequency_hz)?;
    if mel.n_mels() != N_MELS {
        return Err(DspError::ShapeMismatch {
            expected: N_MELS,
            actual: mel.n_mels(),
        });
    }
    let data = mel.as_slice();
    let mut all_safe_scale = true;
    for &v in data {
        if !v.is_finite() {
            return Err(DspError::NonFiniteInput);
        }
        all_safe_scale &= v.abs() <= 1e30_f32;
    }

    let n_frames = mel.n_frames();
    if n_frames == 0 {
        return Ok(Vec::new());
    }

    let (floor, held) = background_band_from_mel(mel, start_bin);
    let n_band = N_MELS - start_bin;
    let mut levels = Vec::with_capacity(n_frames);

    if n_frames < SUSTAINED_FRAMES {
        for f in 0..n_frames {
            let row = &data[f * N_MELS + start_bin..(f + 1) * N_MELS];
            let mut max1 = f32::NEG_INFINITY;
            let mut max2 = f32::NEG_INFINITY;
            for b in 0..n_band {
                let raw = row[b] / floor[b];
                if !all_safe_scale && !raw.is_finite() {
                    return Err(DspError::NonFiniteOutput);
                }
                let ratio = raw.max(0.0_f32);
                if ratio >= max1 {
                    max2 = max1;
                    max1 = ratio;
                } else if ratio > max2 {
                    max2 = ratio;
                }
            }
            levels.push(ratio_to_db(max2));
        }
        return Ok(levels);
    }

    // Stack-allocated rolling morphological opening over SUSTAINED_FRAMES (8) frames:
    // keeps extra memory constant (~8 KB in L1 cache) and inner loops contiguous for SIMD.
    const K: usize = SUSTAINED_FRAMES;
    let runs = n_frames - K + 1;
    let mut ratio_ring = [[0.0_f32; N_MELS]; K];
    let mut minima_ring = [[0.0_f32; N_MELS]; K];
    let mut sustained_row = [0.0_f32; N_MELS];
    let mut eff_row = [0.0_f32; N_MELS];

    // Pre-fill the first K - 1 frames of `band / held`.
    for (f, slot) in ratio_ring.iter_mut().enumerate().take(K - 1) {
        let row = &data[f * N_MELS + start_bin..(f + 1) * N_MELS];
        for ((dst, &val), &h) in slot[..n_band].iter_mut().zip(row).zip(&held) {
            *dst = val / h;
        }
        if !all_safe_scale && !slot[..n_band].iter().all(|v| v.is_finite()) {
            return Err(DspError::NonFiniteOutput);
        }
    }

    for t in 0..n_frames {
        if t < runs {
            let f_new = t + K - 1;
            let new_row = &data[f_new * N_MELS + start_bin..(f_new + 1) * N_MELS];
            let dst = &mut ratio_ring[f_new % K][..n_band];
            for ((d, &val), &h) in dst.iter_mut().zip(new_row).zip(&held) {
                *d = val / h;
            }
            if !all_safe_scale && !dst.iter().all(|v| v.is_finite()) {
                return Err(DspError::NonFiniteOutput);
            }

            let min_slot = &mut minima_ring[t % K][..n_band];
            min_slot.copy_from_slice(&ratio_ring[0][..n_band]);
            for ring_row in &ratio_ring[1..] {
                for (m, &val) in min_slot.iter_mut().zip(&ring_row[..n_band]) {
                    *m = m.min(val);
                }
            }
        }

        let r_start = (t + 1).saturating_sub(K);
        let r_end = (t + 1).min(runs);
        let sus = &mut sustained_row[..n_band];
        sus.fill(0.0_f32);
        for r in r_start..r_end {
            let m_row = &minima_ring[r % K][..n_band];
            for (s, &v) in sus.iter_mut().zip(m_row) {
                *s = s.max(v);
            }
        }

        let row = &data[t * N_MELS + start_bin..(t + 1) * N_MELS];
        let eff = &mut eff_row[..n_band];
        if !all_safe_scale {
            for (((dst, &val), &fl), &s) in eff.iter_mut().zip(row).zip(&floor).zip(sus.iter()) {
                let r = val / fl;
                if !r.is_finite() {
                    return Err(DspError::NonFiniteOutput);
                }
                *dst = r.max(s);
            }
        } else {
            for (((dst, &val), &fl), &s) in eff.iter_mut().zip(row).zip(&floor).zip(sus.iter()) {
                *dst = (val / fl).max(s);
            }
        }

        let mut max1 = f32::NEG_INFINITY;
        let mut max2 = f32::NEG_INFINITY;
        for &val in eff.iter() {
            if val >= max1 {
                max2 = max1;
                max1 = val;
            } else if val > max2 {
                max2 = val;
            }
        }
        levels.push(ratio_to_db(max2));
    }

    Ok(levels)
}

#[inline]
fn ratio_to_db(reached: f32) -> f32 {
    if reached <= RATIO_FLOOR {
        LEVEL_FLOOR_DB as f32
    } else {
        10.0_f32 * reached.log10()
    }
}

/// Return each analysis window's level in decibels: the level reached by at least
/// `MIN_FRAMES` frames inside `[start, start + WINDOW_FRAMES)`.
///
/// Windows containing fewer than `MIN_FRAMES` available frames receive `LEVEL_FLOOR_DB`.
///
/// # Errors
/// Returns [`DspError::NonFiniteInput`] if `levels` contains `NaN` or infinity.
pub fn window_levels(levels: &[f32], starts: &[usize]) -> Result<Vec<f64>, DspError> {
    if !levels.iter().all(|v| v.is_finite()) {
        return Err(DspError::NonFiniteInput);
    }

    let mut result = Vec::with_capacity(starts.len());
    for &start in starts {
        let end = start.saturating_add(WINDOW_FRAMES).min(levels.len());
        if end <= start || end - start < MIN_FRAMES {
            result.push(LEVEL_FLOOR_DB);
            continue;
        }
        let mut max1 = f32::NEG_INFINITY;
        let mut max2 = f32::NEG_INFINITY;
        for &val in &levels[start..end] {
            if val >= max1 {
                max2 = max1;
                max1 = val;
            } else if val > max2 {
                max2 = val;
            }
        }
        result.push(f64::from(max2));
    }
    Ok(result)
}

/// Return for each window whether its level reaches `threshold_db` (`level >= threshold_db`).
///
/// # Errors
/// Returns [`DspError::InvalidParameter`] if `threshold_db` is not finite, or
/// [`DspError::NonFiniteInput`] if `levels` contains `NaN` or infinity.
pub fn active_windows(levels: &[f64], threshold_db: f64) -> Result<Vec<bool>, DspError> {
    if !threshold_db.is_finite() {
        return Err(DspError::InvalidParameter("threshold_db must be finite"));
    }
    if !levels.iter().all(|v| v.is_finite()) {
        return Err(DspError::NonFiniteInput);
    }
    Ok(levels.iter().map(|&level| level >= threshold_db).collect())
}
