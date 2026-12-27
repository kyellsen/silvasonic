//! Dual-stream sample-accurate segment writer, segment journal emitter, and capture-to-disk pipeline.

use std::collections::{BTreeMap, HashMap, VecDeque};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use serde_json::json;

use crate::capture::{
    run_capture_with_opened, shift_s32_to_s24, CaptureCounters, CaptureError, InjectedXrun,
    OpenedCapture,
};
use crate::clock::{format_rfc3339, is_clock_synced, now_wall_and_monotonic_us};
use crate::config::{OutputFormat, RecorderConfig, SampleFormat, PROCESSED_SAMPLE_RATE_HZ};
use crate::contracts::{
    parse_rfc3339_utc_to_unix_ns, ClockReanchor, SegmentFileEntry, SegmentFiles,
    SegmentJournalEntry,
};
use crate::dsp::{select_channels, ProcessedDsp};
use crate::durable::{
    build_segment_filename, generate_run_id, set_target_xattr, ActiveRunGuard, ActiveRunSet,
    CacheAdviceWarningGate, DurableMover, FailedSyncSet, MoverCallback, MoverEvent, MoverHandle,
    PromoteRequest, RenameFn, SyncFn,
};
use crate::ffi_flac::FlacEncoder;
use crate::health::{sd_notify, watchdog_ping_interval_for};
use crate::journal::{append_journal_entry, detect_inter_run_gap_counted, JournalOpenCounts};
use crate::logging;
use crate::ring::{create_sample_ring_with_stride, GapEvent, GapKind, SampleConsumer};
use crate::sha256::sha256_file;
use crate::stats::RecordingStats;
use crate::status::StatusTracker;
use crate::wav::WavWriter;

/// Wall-clock vs sample-counter drift threshold (seconds) above which real-time
/// segment timestamps re-anchor to the capture wall clock as a last resort
/// (covers real NTP wall steps `>= 2 s` and devices beyond `MAX_RATE_OFFSET`).
const REANCHOR_DRIFT_THRESHOLD_S: i64 = 2;

/// Maximum fractional microphone rate offset the estimator will trust (±1,000 ppm, D6).
const MAX_RATE_OFFSET: f64 = 1_000e-6;

/// Base positive delivery-jitter threshold (s) above which an isolated arrival is treated
/// as a late-delivery outlier (D4: delivery can only be late, never early); scaled with
/// `dt_nom` so longer segments (30 s .. 300 s) do not confuse real crystal drift with outliers.
const OUTLIER_POS_BASE_S: f64 = 0.090;

/// Consecutive segments above the positive outlier gate required to treat a residual as a
/// persistent monotonic clock shift (e.g. an NTP slew) rather than an isolated delivery spike.
const POS_OUTLIER_PERSIST_COUNT: u32 = 3;

/// Phase pull-in hysteresis thresholds (s) and per-10s phase pull-in ceiling (s):
/// when a phase re-anchor (segment 0 or post-XRUN) arrives late, or after a persistent
/// monotonic clock slew, phase pulls in at a bounded rate while `rate_offset` stays frozen.
const PHASE_PULL_ENTER_NEG_BASE_S: f64 = 0.055;
const PHASE_PULL_EXIT_S: f64 = 0.002;
const PHASE_PULL_STEP_PER_10S: f64 = 0.012;
/// Total per-10s paper-seam budget (s) available during phase pull-in (keeping seams
/// within R2's 20 ms limit even while a rate offset is active, while letting a late
/// segment-0 anchor up to 0.5 s recover within 10 minutes even at ±500 ppm).
const PHASE_PULL_SEAM_BUDGET_PER_10S: f64 = 0.018;
const PHASE_PULL_STEP_MIN_PER_10S: f64 = 0.008;
const PHASE_ONLY_SETTLE_STEADY: u8 = 8;
const PHASE_ONLY_SETTLE_STARTUP: u8 = 3;
const PHASE_ONLY_SETTLE_ALPHA: f64 = 0.25;

/// Minimum backward shift in `wall - mono` (µs) treated as a genuine backward wall-clock
/// step (at/above the 1 ms `now_wall_and_monotonic_us` bracket tolerance) rather than
/// microsecond clock-read jitter.
const BACKWARD_WALL_STEP_THRESHOLD_US: i128 = 1_000;

/// Second-order loop natural time constant during initial lock (s) and steady state (s).
/// Starts at `TAU_INIT_S` (100 s, floored at `2.2 * dt_nom` for discrete stability) so ±500 ppm
/// locks cleanly within 10 minutes on 10 s segments (R1), then widens smoothly to
/// `TAU_STEADY_S` (900 s, floored at `6.0 * dt_nom`) so steady-state rate noise stays small
/// across both 10 s and 300 s segments (no spurious >20 ppm re-logs in R11) while tracking
/// ±15 ppm/day wander with low lag.
const TAU_INIT_S: f64 = 100.0;
const TAU_STEADY_S: f64 = 900.0;
const TAU_HOLD_S: f64 = 300.0;
const TAU_RAMP_S: f64 = 1_500.0;
const LOOP_DAMPING: f64 = 0.85;

/// Innovation clamp and per-10s phase-correction ceiling keeping 10 s paper seams
/// within ±20 ms (R2) and scaling cleanly for longer segments.
const INNOVATION_CLAMP_STARTUP_S: f64 = 0.045;
const INNOVATION_CLAMP_STEADY_S: f64 = 0.030;
const MAX_PHASE_STEP_STARTUP_S: f64 = 0.010;
const MAX_PHASE_STEP_STEADY_S: f64 = 0.004;

/// Lock & settling thresholds for outlier gates and `clock.rate_estimated` logging (R11).
const SETTLE_ELAPSED_S: f64 = 900.0;
const SETTLE_MIN_UPDATES: u64 = 10;
const RATE_STABLE_BAND_PPM: f64 = 2.5;
const RATE_STABLE_MIN_UPDATES: u32 = 10;
const RATE_LOG_HYSTERESIS_PPM: f64 = 20.0;

/// Second-order delay-locked loop (PI filter on phase and fractional sample-rate offset)
/// mapping written audio frames (in nominal seconds `frames / nominal_rate_hz`) to
/// `CLOCK_MONOTONIC`.
///
/// Why a second-order loop (D2): a first-order filter retains a permanent steady-state
/// phase lag under any constant crystal frequency offset, whereas a Type II (second-order)
/// loop drives steady-state phase error to zero for constant drift up to ±1,000 ppm and
/// tracks slow daily temperature wander (±15 ppm/day) with low lag using O(1)
/// allocation-free `f64` arithmetic independent of nominal sample rate.
#[derive(Debug, Clone)]
struct ClockRateEstimator {
    initialized: bool,
    mono_origin_us: i128,
    est_mono_s: f64,
    rate_offset: f64,
    clean_elapsed_s: f64,
    clean_updates: u64,
    consecutive_pos_outliers: u32,
    /// Non-zero while pulling phase back into lock (`+1` pulling up, `-1` pulling down);
    /// freezes `rate_offset` until `err` crosses zero into the normal jitter band.
    phase_pull_dir: i8,
    /// Remaining phase-only settle segments after a pull-in finishes so `est_mono_s`
    /// centres on the delivery-jitter mean before `rate_offset` updates resume.
    phase_only_remaining: u8,
    /// Moving average of `rate_ppm` and consecutive quiet steady-state updates so the
    /// first `clock.rate_estimated` log waits until the estimate has genuinely settled.
    rate_stable_ema_ppm: f64,
    rate_stable_ema_init: bool,
    rate_stable_updates: u32,
    /// Set once the estimate has settled in this run and never cleared: from then on an
    /// xrun or gap leaves the learned rate and the loop's slow gain alone.
    rate_settled_once: bool,
}

impl ClockRateEstimator {
    fn new() -> Self {
        Self {
            initialized: false,
            mono_origin_us: 0,
            est_mono_s: 0.0,
            rate_offset: 0.0,
            clean_elapsed_s: 0.0,
            clean_updates: 0,
            consecutive_pos_outliers: 0,
            phase_pull_dir: 0,
            phase_only_remaining: 0,
            rate_stable_ema_ppm: 0.0,
            rate_stable_ema_init: false,
            rate_stable_updates: 0,
            rate_settled_once: false,
        }
    }

    fn init(&mut self, mono_origin_us: i128) {
        self.initialized = true;
        self.mono_origin_us = mono_origin_us;
        self.est_mono_s = 0.0;
        self.consecutive_pos_outliers = 0;
        self.phase_pull_dir = 0;
        self.phase_only_remaining = 0;
        self.rate_stable_ema_ppm = 0.0;
        self.rate_stable_ema_init = false;
        self.rate_stable_updates = 0;
    }

    fn rate_offset(&self) -> f64 {
        if self.rate_offset.is_finite() {
            self.rate_offset.clamp(-MAX_RATE_OFFSET, MAX_RATE_OFFSET)
        } else {
            0.0
        }
    }

    fn rate_ppm(&self) -> f64 {
        self.rate_offset() * 1_000_000.0
    }

    fn predict_mono_s(&self, dt_nom: f64) -> f64 {
        let safe_dt = if dt_nom.is_finite() && dt_nom > 0.0 {
            dt_nom
        } else {
            0.0
        };
        let scale = 1.0 + self.rate_offset();
        let next = self.est_mono_s + safe_dt / scale;
        if next.is_finite() {
            next
        } else {
            self.est_mono_s
        }
    }

    fn advance_nominal(&mut self, dt_nom: f64) {
        let safe_dt = if dt_nom.is_finite() && dt_nom > 0.0 {
            dt_nom
        } else {
            0.0
        };
        let next = self.est_mono_s + safe_dt;
        if next.is_finite() {
            self.est_mono_s = next;
        }
    }

    fn update_normal(&mut self, dt_nom: f64, cap_mono_rel_s: f64) {
        let pred = self.predict_mono_s(dt_nom);
        if !dt_nom.is_finite() || dt_nom <= 0.0 || !cap_mono_rel_s.is_finite() {
            self.est_mono_s = pred;
            return;
        }
        let err = cap_mono_rel_s - pred;
        if !err.is_finite() {
            self.est_mono_s = pred;
            return;
        }

        let settled = self.is_settled();
        let pos_outlier_s = if settled {
            (OUTLIER_POS_BASE_S + dt_nom * 100e-6).min(0.200)
        } else {
            (OUTLIER_POS_BASE_S + dt_nom * MAX_RATE_OFFSET).min(0.400)
        };
        let neg_pull_enter_s = if settled {
            (PHASE_PULL_ENTER_NEG_BASE_S + dt_nom * 50e-6).min(0.150)
        } else {
            (PHASE_PULL_ENTER_NEG_BASE_S + dt_nom * MAX_RATE_OFFSET).min(0.360)
        };
        let rate_saturated_pos = self.rate_offset() >= MAX_RATE_OFFSET - 1e-6;
        let rate_saturated_neg = self.rate_offset() <= -MAX_RATE_OFFSET + 1e-6;

        // D4: delivery can only be late, never early. Ignore isolated positive spikes
        // (1..2 consecutive segments); if a positive residual persists for 3+ consecutive
        // segments (e.g. a monotonic NTP slew) and rate is not saturated at -1,000 ppm,
        // enter phase-only pull-in without poisoning `rate_offset`.
        if self.phase_pull_dir == 0 {
            if err > pos_outlier_s {
                if rate_saturated_neg {
                    self.est_mono_s = pred;
                    return;
                }
                self.consecutive_pos_outliers = self.consecutive_pos_outliers.saturating_add(1);
                if self.consecutive_pos_outliers < POS_OUTLIER_PERSIST_COUNT {
                    self.est_mono_s = pred;
                    return;
                }
                self.phase_pull_dir = 1;
            } else {
                self.consecutive_pos_outliers = 0;
                if err < -neg_pull_enter_s && !rate_saturated_pos {
                    // Strongly negative innovation (e.g. segment 0 or post-XRUN anchor was
                    // observed late, or negative monotonic slew): pull phase back in without
                    // poisoning `rate_offset`.
                    self.phase_pull_dir = -1;
                }
            }
        } else if self.phase_pull_dir < 0 && err > pos_outlier_s {
            // While pulling down from a late anchor, still ignore isolated positive delivery spikes.
            self.est_mono_s = pred;
            return;
        }

        let dt_scale = (dt_nom / 10.0).max(1.0);
        let rate_seam = dt_nom * self.rate_offset() / (1.0 + self.rate_offset());
        let seam_budget = PHASE_PULL_SEAM_BUDGET_PER_10S * dt_scale;
        let min_pull = PHASE_PULL_STEP_MIN_PER_10S * dt_scale;
        let pull_step = if self.phase_pull_dir < 0 {
            (seam_budget - rate_seam.max(0.0)).max(min_pull)
        } else if self.phase_pull_dir > 0 {
            (seam_budget - (-rate_seam).max(0.0)).max(min_pull)
        } else {
            PHASE_PULL_STEP_PER_10S * dt_scale
        }
        .min(0.45 * dt_nom);
        if self.phase_pull_dir != 0 {
            let crossed =
                (self.phase_pull_dir > 0 && err <= 0.0) || (self.phase_pull_dir < 0 && err >= 0.0);
            if crossed {
                self.phase_pull_dir = 0;
                self.consecutive_pos_outliers = 0;
                self.phase_only_remaining = if settled {
                    PHASE_ONLY_SETTLE_STEADY
                } else {
                    PHASE_ONLY_SETTLE_STARTUP
                };
            } else {
                // Glide smoothly at full pull_step while far away and 0.5 * err near
                // the jitter band so exit lands near the mean rather than an extreme edge.
                let step = if err.abs() > pull_step {
                    err.clamp(-pull_step, pull_step)
                } else {
                    0.5 * err
                };
                let next_mono = pred + step;
                self.est_mono_s = if next_mono.is_finite() {
                    next_mono
                } else {
                    pred
                };
                let rem_err = cap_mono_rel_s - self.est_mono_s;
                if rem_err.abs() <= PHASE_PULL_EXIT_S {
                    self.phase_pull_dir = 0;
                    self.consecutive_pos_outliers = 0;
                    self.phase_only_remaining = if settled {
                        PHASE_ONLY_SETTLE_STEADY
                    } else {
                        PHASE_ONLY_SETTLE_STARTUP
                    };
                }
                return;
            }
        }

        if self.phase_only_remaining > 0 {
            self.phase_only_remaining -= 1;
            let step = (PHASE_ONLY_SETTLE_ALPHA * err).clamp(-pull_step, pull_step);
            let next_mono = pred + step;
            self.est_mono_s = if next_mono.is_finite() {
                next_mono
            } else {
                pred
            };
            return;
        }

        let tau_hold = TAU_HOLD_S.max(8.0 * dt_nom);
        let tau_ramp = TAU_RAMP_S.max(20.0 * dt_nom);
        let progress = ((self.clean_elapsed_s - tau_hold) / tau_ramp).clamp(0.0, 1.0);
        let tau_init = (2.2 * dt_nom).max(TAU_INIT_S);
        let tau_steady = (6.0 * dt_nom).max(TAU_STEADY_S);
        let tau = tau_init + progress * (tau_steady - tau_init);
        let omega = 1.0 / tau;
        let wd = (omega * dt_nom).clamp(0.0, 0.48);
        let alpha = (2.0 * LOOP_DAMPING * wd).clamp(0.0, 0.85);
        let e_clamp_init = (INNOVATION_CLAMP_STARTUP_S + dt_nom * 500e-6).min(0.250);
        let e_clamp_steady = (INNOVATION_CLAMP_STEADY_S + dt_nom * 100e-6).min(0.100);
        let e_clamp = e_clamp_init + progress * (e_clamp_steady - e_clamp_init);
        let max_phase_step = ((MAX_PHASE_STEP_STARTUP_S
            + progress * (MAX_PHASE_STEP_STEADY_S - MAX_PHASE_STEP_STARTUP_S))
            * dt_scale)
            .min(0.45 * dt_nom);

        let e_phase = err.clamp(-e_clamp, e_clamp);
        let delta_t = (alpha * e_phase).clamp(-max_phase_step, max_phase_step);
        let next_mono = pred + delta_t;
        self.est_mono_s = if next_mono.is_finite() {
            next_mono
        } else {
            pred
        };

        let e_rate = err.clamp(-e_clamp, e_clamp);
        let delta_r = -(omega * wd) * e_rate;
        let next_r = self.rate_offset() + delta_r;
        self.rate_offset = if next_r.is_finite() {
            next_r.clamp(-MAX_RATE_OFFSET, MAX_RATE_OFFSET)
        } else {
            0.0
        };

        self.clean_elapsed_s = (self.clean_elapsed_s + dt_nom).min(1e12);
        self.clean_updates = self.clean_updates.saturating_add(1);

        // Track steady-state rate stability once the startup ramp has finished so
        // `clock.rate_estimated` waits for a genuinely settled estimate (R11).
        let ppm_now = self.rate_ppm();
        if progress >= 1.0 {
            if !self.rate_stable_ema_init {
                self.rate_stable_ema_ppm = ppm_now;
                self.rate_stable_ema_init = true;
                self.rate_stable_updates = 1;
            } else {
                if (ppm_now - self.rate_stable_ema_ppm).abs() <= RATE_STABLE_BAND_PPM {
                    self.rate_stable_updates = self.rate_stable_updates.saturating_add(1);
                } else {
                    self.rate_stable_updates = 0;
                }
                self.rate_stable_ema_ppm += 0.1 * (ppm_now - self.rate_stable_ema_ppm);
            }
            self.rate_settled_once |= self.is_rate_settled();
        } else {
            self.rate_stable_ema_ppm = ppm_now;
            self.rate_stable_ema_init = false;
            self.rate_stable_updates = 0;
        }
    }

    fn reanchor_phase(&mut self, cap_mono_rel_s: f64, keep_monotonic: bool) {
        if !cap_mono_rel_s.is_finite() {
            return;
        }
        let prev = self.est_mono_s;
        self.est_mono_s = if keep_monotonic && cap_mono_rel_s <= prev {
            prev + 1e-6
        } else {
            cap_mono_rel_s
        };
        self.consecutive_pos_outliers = 0;
        self.phase_pull_dir = 0;
        // The new phase rests on one observation from anywhere in the delivery band. Centre it
        // before `rate_offset` learns again, or its error is read as a rate.
        self.phase_only_remaining = PHASE_ONLY_SETTLE_STEADY;
        if !self.rate_settled_once {
            // The gain falls with the elapsed time. A rate that has not settled yet keeps its
            // value but starts that schedule over, or the slow gain holds its error for hours.
            self.clean_elapsed_s = 0.0;
            self.clean_updates = 0;
        }
    }

    fn is_settled(&self) -> bool {
        self.clean_elapsed_s >= SETTLE_ELAPSED_S && self.clean_updates >= SETTLE_MIN_UPDATES
    }

    fn is_rate_settled(&self) -> bool {
        self.is_settled() && self.rate_stable_updates >= RATE_STABLE_MIN_UPDATES
    }
}

/// Injectable wall-clock + sync-state callback for deterministic tests (`seq -> (secs, micros, synced)`).
pub type ClockFn = Arc<dyn Fn(u64) -> (i64, u32, bool) + Send + Sync>;

/// Injectable dual-clock callback providing `(wall_secs, wall_micros, mono_us, synced)` for tests.
pub type DualClockFn = Arc<dyn Fn(u64) -> (i64, u32, i128, bool) + Send + Sync>;

#[derive(Clone)]
enum ClockSource {
    WallOnly(ClockFn),
    Dual(DualClockFn),
}

impl ClockSource {
    fn sample(&self, seq: u64) -> (i64, u32, Option<i128>, bool) {
        match self {
            Self::WallOnly(f) => {
                let (s, us, synced) = f(seq);
                (s, us, None, synced)
            }
            Self::Dual(f) => {
                let (s, us, mono_us, synced) = f(seq);
                (s, us, Some(mono_us), synced)
            }
        }
    }
}

fn i128_us_to_parts(us: i128) -> (i64, u32) {
    let secs = us
        .div_euclid(1_000_000)
        .clamp(i128::from(i64::MIN), i128::from(i64::MAX)) as i64;
    let micros = us.rem_euclid(1_000_000) as u32;
    (secs, micros)
}

/// Shared per-sequence segment metadata registry ensuring `raw` and `processed`
/// streams always receive identical microsecond-precision timestamps,
/// `_unsynced` flags, and initial NTP re-anchor offset.
///
/// Maps actual written frames to `CLOCK_MONOTONIC` via a per-session second-order
/// loop (`ClockRateEstimator`) and adds the live `CLOCK_REALTIME - CLOCK_MONOTONIC`
/// offset beside it so crystal drift is tracked smoothly while wall-clock steps
/// (NTP steps) move segment starts without disturbing the rate estimate.
pub struct SegmentMetaRegistry {
    anchor: Option<(i64, u32)>,
    anchor_seq: u64,
    last_seq: u64,
    last_synced: bool,
    had_unsynced: bool,
    reanchor_emitted: bool,
    fast_mock: bool,
    device: String,
    nominal_rate_hz: u32,
    estimator: ClockRateEstimator,
    tracked_offset_us: i128,
    last_emitted_us: Option<i128>,
    wall_drift_reanchors: u64,
    rate_estimated_logs: u64,
    last_logged_rate_ppm: Option<f64>,
    closed_duration_s: Option<(u64, f64, bool)>,
    prev_closed_end_us: Option<(u64, i128)>,
    by_seq: HashMap<u64, (i64, u32, bool, Option<f64>)>,
}

impl SegmentMetaRegistry {
    pub fn new(anchor_unix_secs: i64, initial_synced: bool, fast_mock: bool) -> Self {
        Self {
            anchor: Some((anchor_unix_secs, 0)),
            anchor_seq: 0,
            last_seq: 0,
            last_synced: initial_synced,
            had_unsynced: false,
            reanchor_emitted: initial_synced,
            fast_mock,
            device: String::new(),
            nominal_rate_hz: 0,
            estimator: ClockRateEstimator::new(),
            tracked_offset_us: 0,
            last_emitted_us: None,
            wall_drift_reanchors: 0,
            rate_estimated_logs: 0,
            last_logged_rate_ppm: None,
            closed_duration_s: None,
            prev_closed_end_us: None,
            by_seq: HashMap::new(),
        }
    }

    /// Create a registry whose first anchor is deferred until the first audio
    /// frames arrive at the writer (`wall_now - buffered_s`, C-6).
    pub fn new_deferred(fast_mock: bool) -> Self {
        Self {
            anchor: None,
            anchor_seq: 0,
            last_seq: 0,
            last_synced: false,
            had_unsynced: false,
            reanchor_emitted: false,
            fast_mock,
            device: String::new(),
            nominal_rate_hz: 0,
            estimator: ClockRateEstimator::new(),
            tracked_offset_us: 0,
            last_emitted_us: None,
            wall_drift_reanchors: 0,
            rate_estimated_logs: 0,
            last_logged_rate_ppm: None,
            closed_duration_s: None,
            prev_closed_end_us: None,
            by_seq: HashMap::new(),
        }
    }

    /// Attach the capture device label and nominal sample rate for rate-estimate logs.
    pub fn with_device_and_rate(mut self, device: impl Into<String>, nominal_rate_hz: u32) -> Self {
        self.device = device.into();
        self.nominal_rate_hz = nominal_rate_hz;
        self
    }

    /// Estimated rate offset in parts per million relative to nominal sample rate.
    pub fn estimated_ppm(&self) -> f64 {
        self.estimator.rate_ppm()
    }

    /// Estimated real frame delivery rate in frames per second.
    pub fn estimated_rate_hz(&self) -> f64 {
        f64::from(self.nominal_rate_hz) * (1.0 + self.estimator.rate_offset())
    }

    /// Number of `wall_drift` re-anchors triggered during this session.
    pub fn wall_drift_reanchor_count(&self) -> u64 {
        self.wall_drift_reanchors
    }

    /// Number of `clock.rate_estimated` log lines emitted during this session.
    pub fn rate_estimated_log_count(&self) -> u64 {
        self.rate_estimated_logs
    }

    /// Record the actual written frame count and sample rate of a closed segment
    /// so the next segment advances the frame-to-time mapping by the frames really
    /// written rather than assuming `segment_duration_s` (R8).
    pub fn record_closed_frames(
        &mut self,
        seq: u64,
        frames: u64,
        sample_rate_hz: u32,
        is_primary: bool,
    ) {
        if sample_rate_hz == 0 {
            return;
        }
        if self.nominal_rate_hz == 0 && is_primary {
            self.nominal_rate_hz = sample_rate_hz;
        }
        let dur_s = frames as f64 / f64::from(sample_rate_hz);
        if !dur_s.is_finite() || dur_s < 0.0 {
            return;
        }
        if let Some((stored_seq, _, stored_primary)) = self.closed_duration_s {
            if seq < stored_seq || (seq == stored_seq && stored_primary && !is_primary) {
                return;
            }
        }
        self.closed_duration_s = Some((seq, dur_s, is_primary));
        let duration_us = (dur_s * 1_000_000.0).round() as i128;
        if let Some(&(seg_secs, seg_micros, _, _)) = self.by_seq.get(&seq) {
            let start_us = i128::from(seg_secs)
                .saturating_mul(1_000_000)
                .saturating_add(i128::from(seg_micros));
            self.prev_closed_end_us = Some((seq, start_us.saturating_add(duration_us.max(0))));
        }
    }

    /// Record the actual audio duration of a just-closed segment so that an
    /// NTP re-anchor at `seq + 1` measures pure clock shift rather than a
    /// short-segment deficit (for example after an XRUN cut).
    pub fn record_closed_duration_us(&mut self, seq: u64, duration_us: i128) {
        let clamped_us = duration_us.max(0);
        let dur_s = clamped_us as f64 / 1_000_000.0;
        if let Some((stored_seq, _, _)) = self.closed_duration_s {
            if seq <= stored_seq {
                return;
            }
        }
        self.closed_duration_s = Some((seq, dur_s, true));
        if let Some(&(seg_secs, seg_micros, _, _)) = self.by_seq.get(&seq) {
            let start_us = i128::from(seg_secs)
                .saturating_mul(1_000_000)
                .saturating_add(i128::from(seg_micros));
            self.prev_closed_end_us = Some((seq, start_us.saturating_add(clamped_us)));
        }
    }

    fn maybe_log_rate_estimated(&mut self) {
        if self.fast_mock || !self.estimator.is_rate_settled() {
            return;
        }
        let ppm = self.estimator.rate_ppm();
        let should_log = match self.last_logged_rate_ppm {
            None => true,
            Some(prev_ppm) => (ppm - prev_ppm).abs() > RATE_LOG_HYSTERESIS_PPM,
        };
        if !should_log {
            return;
        }
        let ppm_rounded = (ppm * 10.0).round() / 10.0;
        let fps_rounded = if self.nominal_rate_hz > 0 {
            let fps = f64::from(self.nominal_rate_hz) * (1.0 + self.estimator.rate_offset());
            (fps * 1000.0).round() / 1000.0
        } else {
            0.0
        };
        logging::info(
            "clock.rate_estimated",
            &[
                ("device", json!(self.device)),
                ("ppm", json!(ppm_rounded)),
                ("frames_per_second", json!(fps_rounded)),
            ],
        );
        self.last_logged_rate_ppm = Some(ppm);
        self.rate_estimated_logs += 1;
    }

    /// Resolve `(start_unix_secs, start_micros, clock_synced, reanchor_offset_s)` using
    /// both wall-clock and optional monotonic-clock observations.
    #[allow(clippy::too_many_arguments)]
    pub fn resolve_with_clocks(
        &mut self,
        seq: u64,
        segment_duration_s: u32,
        wall_now_secs: i64,
        wall_now_micros: u32,
        mono_now_us: Option<i128>,
        buffered_s: f64,
        clock_synced: bool,
        gap_occurred: bool,
        gap_lost_s: f64,
    ) -> (i64, u32, bool, Option<f64>) {
        if let Some(&cached) = self.by_seq.get(&seq) {
            return cached;
        }

        let wall_us = i128::from(wall_now_secs)
            .saturating_mul(1_000_000)
            .saturating_add(i128::from(wall_now_micros.min(999_999)));
        let has_separate_mono = mono_now_us.is_some();
        let mono_us = mono_now_us.unwrap_or(wall_us);
        let obs_offset_us = wall_us.saturating_sub(mono_us);

        let safe_buffered_s = if buffered_s.is_finite() {
            buffered_s.clamp(0.0, 86_400.0)
        } else {
            0.0
        };
        let safe_gap_lost_s = if gap_lost_s.is_finite() {
            gap_lost_s.clamp(0.0, 1e9)
        } else {
            0.0
        };

        let scale = 1.0 + self.estimator.rate_offset();
        let buffered_true_s = safe_buffered_s / scale;
        let buf_us = (buffered_true_s * 1_000_000.0).round() as i128;
        let cap_mono_us = mono_us.saturating_sub(buf_us);
        let cap_wall_us = wall_us.saturating_sub(buf_us);

        // First segment initialization (deferred or pre-anchored).
        if !self.estimator.initialized {
            match self.anchor {
                None => {
                    self.estimator.init(cap_mono_us);
                    self.tracked_offset_us = obs_offset_us;
                    self.last_seq = seq;
                    let (cap_secs, cap_micros) = i128_us_to_parts(cap_wall_us);
                    self.anchor = Some((cap_secs, cap_micros));
                    self.anchor_seq = seq;
                    self.last_emitted_us = Some(cap_wall_us);
                    if clock_synced {
                        self.reanchor_emitted = true;
                    } else {
                        self.had_unsynced = true;
                    }
                    self.last_synced = clock_synced;
                    self.by_seq
                        .insert(seq, (cap_secs, cap_micros, clock_synced, None));
                    return (cap_secs, cap_micros, clock_synced, None);
                }
                Some((anchor_secs, anchor_micros)) => {
                    let anchor_us = i128::from(anchor_secs)
                        .saturating_mul(1_000_000)
                        .saturating_add(i128::from(anchor_micros));
                    self.estimator.init(if has_separate_mono {
                        cap_mono_us
                    } else {
                        anchor_us
                    });
                    self.tracked_offset_us = if has_separate_mono {
                        anchor_us.saturating_sub(cap_mono_us)
                    } else {
                        0
                    };
                    self.last_seq = self.anchor_seq;
                    self.last_emitted_us = Some(anchor_us);
                    if seq == self.anchor_seq {
                        if !clock_synced {
                            self.had_unsynced = true;
                        } else {
                            self.reanchor_emitted = true;
                        }
                        self.last_synced = clock_synced;
                        self.by_seq
                            .insert(seq, (anchor_secs, anchor_micros, clock_synced, None));
                        return (anchor_secs, anchor_micros, clock_synced, None);
                    }
                }
            }
        }

        let dt_nom = match self.closed_duration_s {
            Some((closed_seq, dur_s, _)) if closed_seq.saturating_add(1) == seq => dur_s,
            _ => {
                let step_segs = seq.saturating_sub(self.last_seq);
                (step_segs as f64) * f64::from(segment_duration_s)
            }
        };
        let dt_nom = if dt_nom.is_finite() && dt_nom > 0.0 {
            dt_nom
        } else {
            0.0
        };

        let prev_offset_us = self.tracked_offset_us;
        let offset_step_us = obs_offset_us.saturating_sub(prev_offset_us);
        let wall_stepped_backward =
            has_separate_mono && offset_step_us <= -BACKWARD_WALL_STEP_THRESHOLD_US;

        let cap_mono_rel_s =
            (cap_mono_us.saturating_sub(self.estimator.mono_origin_us)) as f64 / 1_000_000.0;
        let pred_mono_s = self.estimator.predict_mono_s(dt_nom);
        let pred_mono_us = self
            .estimator
            .mono_origin_us
            .saturating_add((pred_mono_s * 1_000_000.0).round() as i128);
        let pred_wall_us = pred_mono_us.saturating_add(prev_offset_us);
        let mono_err_us = cap_mono_us.saturating_sub(pred_mono_us);

        let drift_threshold_us = i128::from(REANCHOR_DRIFT_THRESHOLD_S) * 1_000_000;
        let ntp_just_synced = !self.last_synced && clock_synced;
        let gap_reanchor = !self.fast_mock && gap_occurred;
        let wall_step_reanchor =
            !self.fast_mock && has_separate_mono && offset_step_us.abs() >= drift_threshold_us;
        let mono_drift_reanchor = !self.fast_mock && mono_err_us.abs() >= drift_threshold_us;

        if self.fast_mock {
            if ntp_just_synced && !has_separate_mono {
                self.estimator.reanchor_phase(cap_mono_rel_s, false);
            } else {
                self.estimator.advance_nominal(dt_nom);
            }
        } else if gap_reanchor {
            // D5: after an xrun or audio gap, restart phase from the clock and keep the rate
            // (one that has not settled yet goes on learning from where it is).
            self.estimator
                .reanchor_phase(cap_mono_rel_s, !wall_stepped_backward);
        } else if ntp_just_synced && !has_separate_mono {
            self.estimator.reanchor_phase(cap_mono_rel_s, false);
        } else if mono_drift_reanchor {
            // D6: last resort for a device beyond ±1,000 ppm (or wall-only >= 2 s step).
            self.estimator
                .reanchor_phase(cap_mono_rel_s, !wall_stepped_backward);
        } else {
            self.estimator.update_normal(dt_nom, cap_mono_rel_s);
        }

        if !self.fast_mock || ntp_just_synced {
            self.tracked_offset_us = obs_offset_us;
        }

        let est_mono_us = self
            .estimator
            .mono_origin_us
            .saturating_add((self.estimator.est_mono_s * 1_000_000.0).round() as i128);
        let mut seg_us = est_mono_us.saturating_add(self.tracked_offset_us);

        // Enforce strict monotonicity whenever no real backward wall-clock step occurred (R2, R9).
        let allow_backward = wall_stepped_backward || (ntp_just_synced && !has_separate_mono);
        if !allow_backward {
            if let Some(prev_us) = self.last_emitted_us {
                if seg_us <= prev_us && dt_nom > 0.0 {
                    seg_us = prev_us.saturating_add(1);
                    let adj_mono_us = seg_us.saturating_sub(self.tracked_offset_us);
                    self.estimator.est_mono_s =
                        (adj_mono_us.saturating_sub(self.estimator.mono_origin_us)) as f64
                            / 1_000_000.0;
                }
            }
        }

        let (seg_secs, seg_micros) = i128_us_to_parts(seg_us);
        let reanchor_offset_s =
            if ntp_just_synced || gap_reanchor || wall_step_reanchor || mono_drift_reanchor {
                let reason = if ntp_just_synced {
                    "ntp_synced"
                } else if gap_reanchor {
                    "audio_gap"
                } else {
                    self.wall_drift_reanchors += 1;
                    "wall_drift"
                };
                let (nominal_secs, _) = i128_us_to_parts(pred_wall_us);
                let drift_us = seg_us.saturating_sub(pred_wall_us);
                let drift_s = ((drift_us as f64 / 1_000_000.0) * 1000.0).round() / 1000.0;
                logging::info(
                    "clock.reanchored",
                    &[
                        ("reason", json!(reason)),
                        ("seq", json!(seq)),
                        ("nominal_unix_s", json!(nominal_secs)),
                        ("reanchored_unix_s", json!(seg_secs)),
                        ("drift_s", json!(drift_s)),
                    ],
                );
                if ntp_just_synced && self.had_unsynced && !self.reanchor_emitted && seq >= 1 {
                    self.reanchor_emitted = true;
                    let clock_offset_us = if has_separate_mono {
                        offset_step_us
                    } else {
                        let base_unsynced_us = match self.prev_closed_end_us {
                            Some((prev_seq, prev_end_us)) if prev_seq.saturating_add(1) == seq => {
                                prev_end_us
                            }
                            _ => pred_wall_us,
                        };
                        let gap_lost_us = (safe_gap_lost_s * 1_000_000.0).round() as i128;
                        seg_us.saturating_sub(base_unsynced_us.saturating_add(gap_lost_us))
                    };
                    let offset_s = clock_offset_us as f64 / 1_000_000.0;
                    if offset_s.is_finite() {
                        Some(offset_s)
                    } else {
                        None
                    }
                } else {
                    if clock_synced {
                        self.reanchor_emitted = true;
                    } else {
                        self.had_unsynced = true;
                    }
                    None
                }
            } else {
                if !clock_synced {
                    self.had_unsynced = true;
                } else {
                    self.reanchor_emitted = true;
                }
                None
            };

        self.maybe_log_rate_estimated();

        self.last_seq = seq;
        self.last_synced = clock_synced;
        self.last_emitted_us = Some(seg_us);
        self.by_seq
            .insert(seq, (seg_secs, seg_micros, clock_synced, reanchor_offset_s));
        if self.by_seq.len() > 64 {
            let cutoff = seq.saturating_sub(16);
            self.by_seq.retain(|&k, _| k >= cutoff);
        }
        (seg_secs, seg_micros, clock_synced, reanchor_offset_s)
    }

    /// Resolve `(start_unix_secs, start_micros, clock_synced, reanchor_offset_s)` for `seq`.
    ///
    /// `reanchor_offset_s` is `Some(offset_s)` at most once per run, on the first
    /// synchronised segment (`seq >= 1`) following one or more unsynchronised
    /// segments, carrying the exact measured wall-clock shift in seconds
    /// (excluding any audio lost immediately before `seq` and any short-segment
    /// deficit of `seq - 1`).
    #[allow(clippy::too_many_arguments)]
    pub fn resolve_with_reanchor(
        &mut self,
        seq: u64,
        segment_duration_s: u32,
        wall_now_secs: i64,
        wall_now_micros: u32,
        buffered_s: f64,
        clock_synced: bool,
        gap_occurred: bool,
    ) -> (i64, u32, bool, Option<f64>) {
        self.resolve_with_clocks(
            seq,
            segment_duration_s,
            wall_now_secs,
            wall_now_micros,
            None,
            buffered_s,
            clock_synced,
            gap_occurred,
            0.0,
        )
    }

    /// Like [`Self::resolve_with_reanchor`], subtracting `gap_lost_s` (audio
    /// dropped immediately before `seq`) from the reported `clock_reanchor`
    /// offset so lost audio is never folded into the wall-clock shift.
    #[allow(clippy::too_many_arguments)]
    pub fn resolve_with_reanchor_and_gap(
        &mut self,
        seq: u64,
        segment_duration_s: u32,
        wall_now_secs: i64,
        wall_now_micros: u32,
        buffered_s: f64,
        clock_synced: bool,
        gap_occurred: bool,
        gap_lost_s: f64,
    ) -> (i64, u32, bool, Option<f64>) {
        self.resolve_with_clocks(
            seq,
            segment_duration_s,
            wall_now_secs,
            wall_now_micros,
            None,
            buffered_s,
            clock_synced,
            gap_occurred,
            gap_lost_s,
        )
    }

    /// Resolve `(start_unix_secs, start_micros, clock_synced)` for `seq`.
    #[allow(clippy::too_many_arguments)]
    pub fn resolve_precise(
        &mut self,
        seq: u64,
        segment_duration_s: u32,
        wall_now_secs: i64,
        wall_now_micros: u32,
        buffered_s: f64,
        clock_synced: bool,
        gap_occurred: bool,
    ) -> (i64, u32, bool) {
        let (secs, micros, synced, _reanchor) = self.resolve_with_reanchor(
            seq,
            segment_duration_s,
            wall_now_secs,
            wall_now_micros,
            buffered_s,
            clock_synced,
            gap_occurred,
        );
        (secs, micros, synced)
    }

    /// Resolve whole-second `(start_unix_secs, clock_synced)` for `seq`.
    pub fn resolve(
        &mut self,
        seq: u64,
        segment_duration_s: u32,
        wall_now_secs: i64,
        buffered_s: f64,
        clock_synced: bool,
        gap_occurred: bool,
    ) -> (i64, bool) {
        let (secs, _micros, synced) = self.resolve_precise(
            seq,
            segment_duration_s,
            wall_now_secs,
            0,
            buffered_s,
            clock_synced,
            gap_occurred,
        );
        (secs, synced)
    }
}

enum SegmentEncoder {
    Flac(FlacEncoder),
    Wav(WavWriter),
}

impl SegmentEncoder {
    fn write_interleaved(&mut self, samples: &[i32]) -> Result<(), String> {
        match self {
            Self::Flac(enc) => enc.write_interleaved(samples),
            Self::Wav(wav) => wav.write_interleaved(samples),
        }
    }

    fn finish(self) -> Result<u64, String> {
        match self {
            Self::Flac(enc) => enc.finish(),
            Self::Wav(wav) => wav.finish(),
        }
    }

    fn frames_written(&self) -> u64 {
        match self {
            Self::Flac(enc) => enc.frames_written(),
            Self::Wav(wav) => wav.frames_written(),
        }
    }
}

/// Injectable writer fault kinds for deterministic fail-fast testing (A1-F2).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WriterFaultKind {
    NoSpace,
    IoError,
    RenameFailed,
    FinishFailed,
    MoverSpawnFailed,
}

/// Fault target for [`run_pipeline_once_with_fault`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PipelineFault {
    pub stream: &'static str,
    pub kind: WriterFaultKind,
}

/// Classified result of one recording session (N-4, N-5, N-8).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PipelineOutcome {
    /// Ended cleanly on `stop` signal or `oneshot_segments` target.
    CleanStop,
    /// Capture device returned `EBUSY` (standby `device_busy`, no exit).
    DeviceBusy(String),
    /// Capture device was unplugged / vanished (standby `device_missing`, no exit).
    DeviceRemoved(String),
    /// No audio frames arrived for `stall_timeout_s` (exit 10).
    Stall(String),
    /// Capture error while device remained present (exit 11).
    CaptureFailed(String),
    /// Writer/storage error (exit 12).
    WriteFailed(String),
    /// Internal error or thread panic (exit 13).
    InternalError(String),
}

impl PipelineOutcome {
    pub fn is_ok(&self) -> bool {
        matches!(self, Self::CleanStop)
    }

    pub fn message(&self) -> Option<&str> {
        match self {
            Self::CleanStop => None,
            Self::DeviceBusy(m)
            | Self::DeviceRemoved(m)
            | Self::Stall(m)
            | Self::CaptureFailed(m)
            | Self::WriteFailed(m)
            | Self::InternalError(m) => Some(m),
        }
    }
}

#[derive(Debug)]
struct WriterError {
    stream: Option<&'static str>,
    message: String,
    internal: bool,
}

impl WriterError {
    fn stream(stream: &'static str, message: String) -> Self {
        Self {
            stream: Some(stream),
            message,
            internal: false,
        }
    }

    fn general(message: String) -> Self {
        Self {
            stream: None,
            message,
            internal: false,
        }
    }

    fn internal(message: String) -> Self {
        Self {
            stream: None,
            message,
            internal: true,
        }
    }
}

struct ThreadExitState {
    cap_done: bool,
    writer_done: bool,
}

struct ExitNotify {
    shared: Arc<(Mutex<ThreadExitState>, Condvar)>,
    is_writer: bool,
}

impl Drop for ExitNotify {
    fn drop(&mut self) {
        let mut g = self.shared.0.lock().unwrap_or_else(|e| e.into_inner());
        if self.is_writer {
            g.writer_done = true;
        } else {
            g.cap_done = true;
        }
        self.shared.1.notify_all();
    }
}

#[derive(Debug, Clone, Copy)]
enum CloseReason {
    FullSegment,
    FinalPartial,
    Gap { lost_s: f64 },
}

struct OpenSegment {
    encoder: SegmentEncoder,
    part_path: PathBuf,
    final_name: String,
    stem: String,
    started_at_rfc3339: String,
    clock_synced: bool,
    reanchor_offset_s: Option<f64>,
    target_frames: u64,
    frames_lost_before: u64,
}

struct EnqueuedStreamMeta {
    seq: u64,
    stem: String,
    started_at_rfc3339: String,
    clock_synced: bool,
    reanchor_offset_s: Option<f64>,
    frames_lost_before: u64,
    entry: SegmentFileEntry,
}

#[derive(Debug, Clone)]
enum StreamResolution {
    Pending,
    Promoted,
    SyncFailed,
    Skipped,
    Fatal,
}

struct PendingSegmentJournal {
    stem: String,
    started_at_rfc3339: String,
    clock_synced: bool,
    reanchor_offset_s: Option<f64>,
    frames_lost_before: u64,
    raw_entry: Option<SegmentFileEntry>,
    proc_entry: Option<SegmentFileEntry>,
    raw_state: StreamResolution,
    proc_state: StreamResolution,
}

pub(crate) struct SessionFatal {
    flag: AtomicBool,
    err: Mutex<Option<WriterError>>,
    run_stop: Arc<AtomicBool>,
    exit_notify: Arc<(Mutex<ThreadExitState>, Condvar)>,
}

impl SessionFatal {
    fn new(
        run_stop: Arc<AtomicBool>,
        exit_notify: Arc<(Mutex<ThreadExitState>, Condvar)>,
    ) -> Arc<Self> {
        Arc::new(Self {
            flag: AtomicBool::new(false),
            err: Mutex::new(None),
            run_stop,
            exit_notify,
        })
    }

    fn has_error(&self) -> bool {
        self.flag.load(Ordering::Acquire)
    }

    fn record(&self, err: WriterError) {
        {
            let mut g = self.err.lock().unwrap_or_else(|e| e.into_inner());
            if g.is_none() {
                *g = Some(err);
            }
        }
        self.flag.store(true, Ordering::Release);
        self.run_stop.store(true, Ordering::Release);
        let _g = self.exit_notify.0.lock().unwrap_or_else(|e| e.into_inner());
        self.exit_notify.1.notify_all();
    }

    fn take(&self) -> Option<WriterError> {
        self.err.lock().unwrap_or_else(|e| e.into_inner()).take()
    }
}

pub(crate) enum JournalWork {
    Append {
        workspace: PathBuf,
        entry: Box<SegmentJournalEntry>,
        check_inter_run_gap: bool,
        journal_counts: Option<Arc<JournalOpenCounts>>,
        status: Arc<StatusTracker>,
        fatal: Arc<SessionFatal>,
        _run_guard: Option<ActiveRunGuard>,
    },
    RecordPromotedOnly {
        started_at_rfc3339: String,
        status: Arc<StatusTracker>,
    },
}

struct JournalWriterState {
    queue: VecDeque<JournalWork>,
    worker_busy: bool,
    shutdown: bool,
}

struct JournalWriterShared {
    state: Mutex<JournalWriterState>,
    work_cv: Condvar,
    idle_cv: Condvar,
}

#[derive(Clone)]
pub(crate) struct JournalWriterHandle {
    shared: Arc<JournalWriterShared>,
}

impl JournalWriterHandle {
    pub(crate) fn enqueue(&self, items: Vec<JournalWork>) {
        if items.is_empty() {
            return;
        }
        let mut g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        g.queue.extend(items);
        self.shared.work_cv.notify_one();
    }
}

/// Single ordered background thread (`silva-journal-wr`) that appends segment journal lines
/// and runs inter-run gap detection off the capture, writer, and mover hot paths (F3).
pub(crate) struct JournalWriter {
    shared: Arc<JournalWriterShared>,
    worker: Option<thread::JoinHandle<()>>,
}

impl JournalWriter {
    pub(crate) fn try_new() -> std::io::Result<Self> {
        let shared = Arc::new(JournalWriterShared {
            state: Mutex::new(JournalWriterState {
                queue: VecDeque::new(),
                worker_busy: false,
                shutdown: false,
            }),
            work_cv: Condvar::new(),
            idle_cv: Condvar::new(),
        });
        let bg = Arc::clone(&shared);
        let worker = thread::Builder::new()
            .name("silva-journal-wr".to_string())
            .spawn(move || journal_writer_loop(bg))?;
        Ok(Self {
            shared,
            worker: Some(worker),
        })
    }

    pub(crate) fn handle(&self) -> JournalWriterHandle {
        JournalWriterHandle {
            shared: Arc::clone(&self.shared),
        }
    }

    pub(crate) fn is_idle(&self) -> bool {
        let g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        !g.worker_busy && g.queue.is_empty()
    }

    pub(crate) fn begin_shutdown(&self) {
        let mut g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        g.shutdown = true;
        self.shared.work_cv.notify_one();
    }

    pub(crate) fn try_join_if_idle(&mut self) -> bool {
        let ready = {
            let g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
            g.shutdown && !g.worker_busy && g.queue.is_empty()
        };
        if !ready {
            return false;
        }
        if let Some(h) = self.worker.take() {
            let _ = h.join();
        }
        true
    }

    pub(crate) fn finish_and_wait_until(&mut self, deadline: Instant) -> bool {
        let drained = {
            let mut g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
            g.shutdown = true;
            self.shared.work_cv.notify_one();
            while g.worker_busy || !g.queue.is_empty() {
                let rem = deadline.saturating_duration_since(Instant::now());
                if rem.is_zero() {
                    break;
                }
                let (ng, res) = self
                    .shared
                    .idle_cv
                    .wait_timeout(g, rem)
                    .unwrap_or_else(|e| e.into_inner());
                g = ng;
                if res.timed_out() && (g.worker_busy || !g.queue.is_empty()) {
                    break;
                }
            }
            !g.worker_busy && g.queue.is_empty()
        };
        if drained {
            if let Some(h) = self.worker.take() {
                let _ = h.join();
            }
        }
        drained
    }
}

impl Drop for JournalWriter {
    fn drop(&mut self) {
        let mut g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        g.shutdown = true;
        self.shared.work_cv.notify_one();
    }
}

fn journal_writer_loop(shared: Arc<JournalWriterShared>) {
    loop {
        let item = {
            let mut g = shared.state.lock().unwrap_or_else(|e| e.into_inner());
            while g.queue.is_empty() && !g.shutdown {
                g.worker_busy = false;
                shared.idle_cv.notify_all();
                g = shared.work_cv.wait(g).unwrap_or_else(|e| e.into_inner());
            }
            if g.queue.is_empty() && g.shutdown {
                g.worker_busy = false;
                shared.idle_cv.notify_all();
                return;
            }
            g.worker_busy = true;
            g.queue.pop_front()
        };

        let Some(work) = item else {
            continue;
        };

        match work {
            JournalWork::RecordPromotedOnly {
                started_at_rfc3339,
                status,
            } => {
                status.record_segment_promoted(Some(started_at_rfc3339));
            }
            JournalWork::Append {
                workspace,
                entry,
                check_inter_run_gap,
                journal_counts,
                status,
                fatal,
                _run_guard,
            } => {
                if check_inter_run_gap {
                    if let Ok(start_ns) = parse_rfc3339_utc_to_unix_ns(&entry.started_at) {
                        if let Some(gap) = detect_inter_run_gap_counted(
                            &workspace,
                            start_ns,
                            &entry.run_id,
                            journal_counts.as_deref(),
                        ) {
                            logging::warning(
                                "recorder.inter_run_gap",
                                &[
                                    ("run_id", json!(entry.run_id)),
                                    ("previous_run_id", json!(gap.previous_run_id)),
                                    ("previous_segment", json!(gap.previous_segment)),
                                    ("lost_s", json!((gap.lost_s * 1000.0).round() / 1000.0)),
                                ],
                            );
                        }
                    }
                }
                if let Err(err) = append_journal_entry(&workspace, &entry) {
                    logging::error(
                        "journal.append_failed",
                        &[
                            ("run_id", json!(entry.run_id)),
                            ("segment", json!(entry.segment)),
                            ("error", json!(err)),
                        ],
                    );
                    fatal.record(WriterError::general(err));
                } else {
                    status.record_segment_promoted(Some(entry.started_at));
                }
            }
        }
    }
}

/// Coordinates ordered per-segment journal emission across `raw` and optional `processed`
/// mover threads (N-10, R1, R2, R5, F3).
///
/// Guarantees:
/// - Pure in-memory coordination under `Mutex`: performs ZERO disk I/O while locked so
///   `silva-writer` and movers are never blocked by journal reads or appends (F3).
/// - Every journal line is queued strictly AFTER all enabled streams of that segment
///   have been synced, renamed into `data/<stream>/`, and directory-synced.
/// - Lines are emitted in strict ascending `sequence` order on `silva-journal-wr`.
/// - A segment whose sync failed (R5) gets no journal line in this run and NEVER blocks
///   any later segment's journal line.
struct SegmentJournalAccumulator {
    workspace: PathBuf,
    run_id: String,
    raw_enabled: bool,
    processed_enabled: bool,
    next_emit_seq: u64,
    pending: BTreeMap<u64, PendingSegmentJournal>,
    inter_run_checked: bool,
    journal_counts: Option<Arc<JournalOpenCounts>>,
    active_runs: Option<Arc<ActiveRunSet>>,
}

impl SegmentJournalAccumulator {
    fn new(
        workspace: PathBuf,
        run_id: String,
        raw_enabled: bool,
        processed_enabled: bool,
        check_inter_run_gap: bool,
        journal_counts: Option<Arc<JournalOpenCounts>>,
        active_runs: Option<Arc<ActiveRunSet>>,
    ) -> Self {
        Self {
            workspace,
            run_id,
            raw_enabled,
            processed_enabled,
            next_emit_seq: 0,
            pending: BTreeMap::new(),
            inter_run_checked: !check_inter_run_gap,
            journal_counts,
            active_runs,
        }
    }

    /// Pre-register segment metadata when the writer hands a closed segment to a stream mover.
    fn register_enqueued(&mut self, stream: &str, meta: EnqueuedStreamMeta) {
        let slot = self
            .pending
            .entry(meta.seq)
            .or_insert_with(|| PendingSegmentJournal {
                stem: meta.stem.clone(),
                started_at_rfc3339: meta.started_at_rfc3339.clone(),
                clock_synced: meta.clock_synced,
                reanchor_offset_s: meta.reanchor_offset_s,
                frames_lost_before: meta.frames_lost_before,
                raw_entry: None,
                proc_entry: None,
                raw_state: StreamResolution::Pending,
                proc_state: StreamResolution::Pending,
            });
        if slot.reanchor_offset_s.is_none() {
            slot.reanchor_offset_s = meta.reanchor_offset_s;
        }
        match stream {
            "raw" => {
                slot.frames_lost_before = meta.frames_lost_before;
                slot.raw_entry = Some(meta.entry);
            }
            "processed" => {
                slot.proc_entry = Some(meta.entry);
            }
            _ => {}
        }
    }

    /// Record stream promotion resolution and return any ordered journal work ready to be
    /// enqueued onto `silva-journal-wr` AFTER dropping the accumulator lock (F3).
    fn on_stream_resolved(
        &mut self,
        stream: &'static str,
        seq: u64,
        resolution: StreamResolution,
        status: &Arc<StatusTracker>,
        fatal: &Arc<SessionFatal>,
    ) -> Vec<JournalWork> {
        let slot = self
            .pending
            .entry(seq)
            .or_insert_with(|| PendingSegmentJournal {
                stem: String::new(),
                started_at_rfc3339: String::new(),
                clock_synced: false,
                reanchor_offset_s: None,
                frames_lost_before: 0,
                raw_entry: None,
                proc_entry: None,
                raw_state: StreamResolution::Pending,
                proc_state: StreamResolution::Pending,
            });
        match stream {
            "raw" => slot.raw_state = resolution,
            "processed" => slot.proc_state = resolution,
            _ => {}
        }
        self.collect_ready(status, fatal)
    }

    fn collect_ready(
        &mut self,
        status: &Arc<StatusTracker>,
        fatal: &Arc<SessionFatal>,
    ) -> Vec<JournalWork> {
        let mut ready = Vec::new();
        loop {
            let seq = self.next_emit_seq;
            let Some(slot) = self.pending.get(&seq) else {
                break;
            };
            let raw_done =
                !self.raw_enabled || !matches!(slot.raw_state, StreamResolution::Pending);
            let proc_done =
                !self.processed_enabled || !matches!(slot.proc_state, StreamResolution::Pending);
            if !(raw_done && proc_done) {
                break;
            }
            let done = self.pending.remove(&seq).unwrap();
            self.next_emit_seq = seq.saturating_add(1);

            if !self.raw_enabled {
                if matches!(done.proc_state, StreamResolution::Promoted) {
                    ready.push(JournalWork::RecordPromotedOnly {
                        started_at_rfc3339: done.started_at_rfc3339,
                        status: Arc::clone(status),
                    });
                }
                continue;
            }

            // R5: a segment whose sync (or rename) failed on either enabled stream gets no
            // journal line in this run and never blocks subsequent sequences.
            let raw_ok = matches!(done.raw_state, StreamResolution::Promoted);
            let proc_ok = !self.processed_enabled
                || matches!(
                    done.proc_state,
                    StreamResolution::Promoted | StreamResolution::Skipped
                );
            if !raw_ok || !proc_ok {
                continue;
            }
            let Some(raw) = done.raw_entry else {
                continue;
            };
            let processed = if matches!(done.proc_state, StreamResolution::Promoted) {
                done.proc_entry
            } else {
                None
            };

            let check_inter_run_gap = !self.inter_run_checked;
            self.inter_run_checked = true;
            let clock_reanchor = done.reanchor_offset_s.map(|offset_s| ClockReanchor {
                run_id: self.run_id.clone(),
                at_sequence: seq,
                offset_s,
            });
            let entry = SegmentJournalEntry {
                v: 1,
                segment: done.stem,
                run_id: self.run_id.clone(),
                sequence: seq,
                started_at: done.started_at_rfc3339,
                clock_synced: done.clock_synced,
                frames_lost_before: done.frames_lost_before,
                files: SegmentFiles { raw, processed },
                clock_reanchor,
            };
            let run_guard = self.active_runs.as_ref().map(|s| s.acquire(&self.run_id));
            ready.push(JournalWork::Append {
                workspace: self.workspace.clone(),
                entry: Box::new(entry),
                check_inter_run_gap,
                journal_counts: self.journal_counts.clone(),
                status: Arc::clone(status),
                fatal: Arc::clone(fatal),
                _run_guard: run_guard,
            });
        }
        ready
    }
}

/// Workspace-scoped movers and ordered journal writer that outlive individual recording
/// sessions across config reloads and device unplug/replugs (F1, F3, F8).
pub(crate) struct WorkspaceMovers {
    active_runs: Arc<ActiveRunSet>,
    failed_syncs: Arc<FailedSyncSet>,
    raw_mover: Option<DurableMover>,
    proc_mover: Option<DurableMover>,
    journal_writer: JournalWriter,
    session_fatals: Vec<Arc<SessionFatal>>,
}

pub(crate) type SessionFatalSlot = Arc<Mutex<Option<Arc<SessionFatal>>>>;

/// `'static` handles cloned from [`WorkspaceMovers`] into one recording session's writer thread.
pub(crate) struct SessionMoverHandles {
    raw_mover: Option<MoverHandle>,
    proc_mover: Option<MoverHandle>,
    journal_writer: JournalWriterHandle,
    active_runs: Arc<ActiveRunSet>,
    failed_syncs: Arc<FailedSyncSet>,
    cache_advice_warned: Arc<CacheAdviceWarningGate>,
    session_fatal_slot: SessionFatalSlot,
}

impl WorkspaceMovers {
    pub(crate) fn try_new(failed_syncs: Arc<FailedSyncSet>) -> std::io::Result<Self> {
        Ok(Self {
            active_runs: ActiveRunSet::new(),
            failed_syncs,
            raw_mover: None,
            proc_mover: None,
            journal_writer: JournalWriter::try_new()?,
            session_fatals: Vec::new(),
        })
    }

    pub(crate) fn active_runs(&self) -> &Arc<ActiveRunSet> {
        &self.active_runs
    }

    pub(crate) fn prepare_session(
        &mut self,
        raw_enabled: bool,
        processed_enabled: bool,
        sync_fn: Option<SyncFn>,
        cache_advice_warned: Arc<CacheAdviceWarningGate>,
    ) -> std::io::Result<(SessionMoverHandles, SessionFatalSlot)> {
        let raw_mover = if raw_enabled {
            if self.raw_mover.is_none() {
                self.raw_mover = Some(DurableMover::try_with_all_hooks(
                    "raw",
                    sync_fn.clone(),
                    None,
                    None,
                    None,
                    None,
                    false,
                )?);
            }
            self.raw_mover.as_ref().map(DurableMover::handle)
        } else {
            None
        };
        let proc_mover = if processed_enabled {
            if self.proc_mover.is_none() {
                self.proc_mover = Some(DurableMover::try_with_all_hooks(
                    "processed",
                    sync_fn,
                    None,
                    None,
                    None,
                    None,
                    false,
                )?);
            }
            self.proc_mover.as_ref().map(DurableMover::handle)
        } else {
            None
        };
        let slot = Arc::new(Mutex::new(None));
        Ok((
            SessionMoverHandles {
                raw_mover,
                proc_mover,
                journal_writer: self.journal_writer.handle(),
                active_runs: Arc::clone(&self.active_runs),
                failed_syncs: Arc::clone(&self.failed_syncs),
                cache_advice_warned,
                session_fatal_slot: Arc::clone(&slot),
            },
            slot,
        ))
    }

    pub(crate) fn register_session_fatal_slot(&mut self, slot: &SessionFatalSlot) {
        if let Some(f) = slot.lock().unwrap_or_else(|e| e.into_inner()).take() {
            self.session_fatals.push(f);
            // Keep only sessions that still have an error or the most recent few.
            if self.session_fatals.len() > 16 {
                let keep_from = self.session_fatals.len() - 16;
                let mut i = 0;
                self.session_fatals.retain(|sf| {
                    let keep = i >= keep_from || sf.has_error();
                    i += 1;
                    keep
                });
            }
        }
    }

    pub(crate) fn is_idle(&self) -> bool {
        self.raw_mover.as_ref().is_none_or(DurableMover::is_idle)
            && self.proc_mover.as_ref().is_none_or(DurableMover::is_idle)
            && self.journal_writer.is_idle()
    }

    pub(crate) fn begin_shutdown(&self) {
        // Shut down movers first; `journal_writer` must stay alive until every mover has
        // finished draining and been joined in `try_join_if_idle`, so `FinalPartial` can
        // never enqueue into an already-exited `journal_writer`.
        if let Some(ref m) = self.raw_mover {
            m.begin_shutdown();
        }
        if let Some(ref m) = self.proc_mover {
            m.begin_shutdown();
        }
    }

    pub(crate) fn try_join_if_idle(&mut self) -> bool {
        let raw_ok = self
            .raw_mover
            .as_mut()
            .is_none_or(DurableMover::try_join_if_idle);
        let proc_ok = self
            .proc_mover
            .as_mut()
            .is_none_or(DurableMover::try_join_if_idle);
        if raw_ok && proc_ok {
            self.journal_writer.begin_shutdown();
            self.journal_writer.try_join_if_idle()
        } else {
            false
        }
    }

    pub(crate) fn take_fatal_error(&self) -> Option<String> {
        for sf in &self.session_fatals {
            if let Some(err) = sf.take() {
                return Some(err.message);
            }
        }
        None
    }
}

enum StreamMover {
    Owned(DurableMover),
    Shared {
        handle: MoverHandle,
        on_complete: MoverCallback,
        active_runs: Arc<ActiveRunSet>,
        cache_advice_warned: Arc<CacheAdviceWarningGate>,
    },
}

impl StreamMover {
    fn enqueue(&self, req: PromoteRequest, run_id: &str) {
        match self {
            Self::Owned(m) => m.enqueue(req),
            Self::Shared {
                handle,
                on_complete,
                active_runs,
                cache_advice_warned,
            } => {
                let guard = active_runs.acquire(run_id);
                handle.enqueue_with_callback_and_gate(
                    req,
                    Some(Arc::clone(on_complete)),
                    Some(guard),
                    Some(Arc::clone(cache_advice_warned)),
                );
            }
        }
    }

    fn enqueue_skip(&self, seq: u64) {
        match self {
            Self::Owned(m) => m.enqueue_skip(seq),
            Self::Shared {
                handle,
                on_complete,
                ..
            } => handle.enqueue_skip_with_callback(seq, Some(Arc::clone(on_complete))),
        }
    }

    fn finish_until(&mut self, deadline: Instant) -> bool {
        match self {
            Self::Owned(m) => m.finish_and_wait_until(deadline),
            Self::Shared { .. } => true,
        }
    }
}

struct StreamWriter {
    stream_name: &'static str,
    sample_rate_hz: u32,
    channels: u32,
    sample_format: SampleFormat,
    output_format: OutputFormat,
    flac_level: u32,
    segment_duration_s: u32,
    run_id: String,
    workspace: PathBuf,
    buffer_dir: PathBuf,
    data_dir: PathBuf,
    seq: u64,
    open: Option<OpenSegment>,
    pending_frames_lost_before: u64,
    registry: Arc<Mutex<SegmentMetaRegistry>>,
    clock_source: Option<ClockSource>,
    mover: StreamMover,
    inject_write_delay_ms: u64,
    delay_injected: bool,
    injected_fault: Option<WriterFaultKind>,
    s24_scratch: Vec<i32>,
    written_frames: Arc<AtomicU64>,
}

impl StreamWriter {
    #[allow(clippy::too_many_arguments)]
    fn new(
        stream_name: &'static str,
        sample_rate_hz: u32,
        channels: u32,
        sample_format: SampleFormat,
        output_format: OutputFormat,
        flac_level: u32,
        segment_duration_s: u32,
        run_id: String,
        workspace: &Path,
        registry: Arc<Mutex<SegmentMetaRegistry>>,
        inject_write_delay_ms: u64,
        injected_fault: Option<WriterFaultKind>,
        sync_fn: Option<SyncFn>,
        cache_advice_warned: Arc<CacheAdviceWarningGate>,
        shared_mover: Option<(MoverHandle, Arc<ActiveRunSet>)>,
        failed_syncs: Option<Arc<FailedSyncSet>>,
        stats: Arc<RecordingStats>,
        status: Arc<StatusTracker>,
        journal_acc: Arc<Mutex<SegmentJournalAccumulator>>,
        journal_writer: JournalWriterHandle,
        session_fatal: Arc<SessionFatal>,
        written_frames: Arc<AtomicU64>,
        clock_source: Option<ClockSource>,
    ) -> Result<Self, WriterError> {
        let rename_fn: Option<RenameFn> = if injected_fault == Some(WriterFaultKind::RenameFailed) {
            Some(Arc::new(|_src, _dst| {
                Err(std::io::Error::other("injected rename failure"))
            }))
        } else {
            None
        };
        let mover_run_id = run_id.clone();
        let on_complete: MoverCallback = Arc::new(move |ev| {
            let ready = match ev {
                MoverEvent::Promoted {
                    seq,
                    final_name,
                    size_bytes,
                    sync_s,
                    ..
                } => {
                    status.complete_segment_awaiting_promotion(&mover_run_id, seq);
                    stats.record_promotion(stream_name, &final_name, size_bytes, sync_s);
                    let mut acc = journal_acc.lock().unwrap_or_else(|e| e.into_inner());
                    acc.on_stream_resolved(
                        stream_name,
                        seq,
                        StreamResolution::Promoted,
                        &status,
                        &session_fatal,
                    )
                }
                MoverEvent::SyncFailed {
                    seq,
                    src,
                    directory,
                    ..
                } => {
                    if !directory {
                        if let Some(ref failed) = failed_syncs {
                            failed.record(src);
                        }
                    }
                    status.complete_segment_awaiting_promotion(&mover_run_id, seq);
                    status.inc_failed_syncs();
                    let mut acc = journal_acc.lock().unwrap_or_else(|e| e.into_inner());
                    acc.on_stream_resolved(
                        stream_name,
                        seq,
                        StreamResolution::SyncFailed,
                        &status,
                        &session_fatal,
                    )
                }
                MoverEvent::RenameFailed {
                    seq,
                    final_name,
                    error,
                    ..
                } => {
                    status.complete_segment_awaiting_promotion(&mover_run_id, seq);
                    stats.record_error(stream_name, &final_name, &error);
                    session_fatal.record(WriterError::stream(stream_name, error));
                    let mut acc = journal_acc.lock().unwrap_or_else(|e| e.into_inner());
                    acc.on_stream_resolved(
                        stream_name,
                        seq,
                        StreamResolution::Fatal,
                        &status,
                        &session_fatal,
                    )
                }
                MoverEvent::Skipped { seq } => {
                    let mut acc = journal_acc.lock().unwrap_or_else(|e| e.into_inner());
                    acc.on_stream_resolved(
                        stream_name,
                        seq,
                        StreamResolution::Skipped,
                        &status,
                        &session_fatal,
                    )
                }
            };
            // Drop `journal_acc` BEFORE queuing onto `silva-journal-wr` (F3).
            journal_writer.enqueue(ready);
        });

        let fail_spawn = injected_fault == Some(WriterFaultKind::MoverSpawnFailed);
        let mover = if let Some((handle, active_runs)) = shared_mover {
            StreamMover::Shared {
                handle,
                on_complete,
                active_runs,
                cache_advice_warned,
            }
        } else {
            StreamMover::Owned(
                DurableMover::try_with_all_hooks(
                    stream_name,
                    sync_fn,
                    None,
                    rename_fn,
                    Some(on_complete),
                    Some(cache_advice_warned),
                    fail_spawn,
                )
                .map_err(|e| {
                    WriterError::internal(format!(
                        "failed to spawn {stream_name} mover thread: {e}"
                    ))
                })?,
            )
        };

        Ok(Self {
            stream_name,
            sample_rate_hz,
            channels,
            sample_format,
            output_format,
            flac_level,
            segment_duration_s,
            run_id,
            workspace: workspace.to_path_buf(),
            buffer_dir: workspace.join(".buffer").join(stream_name),
            data_dir: workspace.join("data").join(stream_name),
            seq: 0,
            open: None,
            pending_frames_lost_before: 0,
            registry,
            clock_source,
            mover,
            inject_write_delay_ms,
            delay_injected: false,
            injected_fault,
            s24_scratch: Vec::new(),
            written_frames,
        })
    }

    fn enqueue_skip(&self, seq: u64) {
        self.mover.enqueue_skip(seq);
    }

    fn finish_mover_until(&mut self, deadline: Instant) -> bool {
        self.mover.finish_until(deadline)
    }

    fn note_frames_lost_before_next(&mut self, capture_frames: u64) {
        self.pending_frames_lost_before = self
            .pending_frames_lost_before
            .saturating_add(capture_frames);
    }

    fn open_next(&mut self, buffered_s: f64, gap_occurred: bool) -> Result<(), WriterError> {
        let (wall_now_secs, wall_now_micros, mono_now_us, clock_synced) = match &self.clock_source {
            Some(src) => src.sample(self.seq),
            None => {
                let (secs, micros, mono_us) = now_wall_and_monotonic_us();
                (secs, micros, Some(mono_us), is_clock_synced())
            }
        };
        let gap_lost_s = (self.pending_frames_lost_before as f64) / f64::from(self.sample_rate_hz);
        let (seg_start_secs, seg_start_micros, synced, reanchor_offset_s) = {
            let mut reg = self.registry.lock().unwrap_or_else(|e| e.into_inner());
            reg.resolve_with_clocks(
                self.seq,
                self.segment_duration_s,
                wall_now_secs,
                wall_now_micros,
                mono_now_us,
                buffered_s,
                clock_synced,
                gap_occurred,
                gap_lost_s,
            )
        };
        let final_name = build_segment_filename(
            seg_start_secs,
            self.segment_duration_s,
            &self.run_id,
            self.seq,
            synced,
            self.output_format,
        );
        let ext = self.output_format.extension();
        let stem = final_name
            .strip_suffix(&format!(".{ext}"))
            .unwrap_or(&final_name)
            .to_string();
        let started_at_rfc3339 = format_rfc3339(seg_start_secs, seg_start_micros);
        let part_path = self
            .buffer_dir
            .join(format!("{}_{:08}.part.{ext}", self.run_id, self.seq));
        let target_frames = u64::from(self.sample_rate_hz) * u64::from(self.segment_duration_s);

        let encoder = match self.output_format {
            OutputFormat::Flac => {
                let seq_str = self.seq.to_string();
                let synced_str = if synced { "true" } else { "false" };
                let recorder_tag = format!(
                    "silvasonic-recorder/{}",
                    crate::version::effective_version()
                );
                let tags = [
                    ("SILVASONIC_RECORDER", recorder_tag.as_str()),
                    ("SILVASONIC_STREAM", self.stream_name),
                    ("SILVASONIC_RUN_ID", self.run_id.as_str()),
                    ("SILVASONIC_SEQ", seq_str.as_str()),
                    ("SILVASONIC_STARTED_AT", started_at_rfc3339.as_str()),
                    ("SILVASONIC_CLOCK_SYNCED", synced_str),
                ];
                SegmentEncoder::Flac(
                    FlacEncoder::create(
                        &part_path,
                        self.sample_rate_hz,
                        self.channels,
                        self.sample_format.bits_per_sample(),
                        self.flac_level,
                        target_frames,
                        &tags,
                    )
                    .map_err(|e| WriterError::stream(self.stream_name, e))?,
                )
            }
            OutputFormat::Wav => SegmentEncoder::Wav(
                WavWriter::create(
                    &part_path,
                    self.sample_rate_hz,
                    self.channels,
                    self.sample_format,
                )
                .map_err(|e| WriterError::stream(self.stream_name, e))?,
            ),
        };

        // Tag the in-progress `.part` with its intended target name immediately so even
        // an abrupt SIGKILL/power cut before `promote()` retains its target name on xattr FS.
        let _ = set_target_xattr(&part_path, &final_name);

        let frames_lost_before = self.pending_frames_lost_before;
        self.pending_frames_lost_before = 0;

        self.open = Some(OpenSegment {
            encoder,
            part_path,
            final_name,
            stem,
            started_at_rfc3339,
            clock_synced: synced,
            reanchor_offset_s,
            target_frames,
            frames_lost_before,
        });
        Ok(())
    }

    #[allow(clippy::too_many_arguments)]
    fn write_samples(
        &mut self,
        samples: &[i32],
        buffered_s_fn: &impl Fn() -> f64,
        gap_occurred: &mut bool,
        stats: &RecordingStats,
        status: &StatusTracker,
        journal_acc: &Arc<Mutex<SegmentJournalAccumulator>>,
    ) -> Result<u64, WriterError> {
        let ch = self.channels as usize;
        let mut offset_frames = 0usize;
        let total_frames = samples.len() / ch;
        let mut promoted = 0u64;

        while offset_frames < total_frames {
            if self.open.is_none() {
                let had_gap = *gap_occurred;
                *gap_occurred = false;
                let rem_batch_s =
                    ((total_frames - offset_frames) as f64) / f64::from(self.sample_rate_hz);
                self.open_next(buffered_s_fn() + rem_batch_s, had_gap)?;
            }
            if let Some(WriterFaultKind::NoSpace) = self.injected_fault {
                let err = format!(
                    "write failed on {} stream: No space left on device (os error 28)",
                    self.stream_name
                );
                return Err(WriterError::stream(self.stream_name, err));
            }
            if let Some(WriterFaultKind::IoError) = self.injected_fault {
                let err = format!(
                    "write failed on {} stream: Input/output error (os error 5)",
                    self.stream_name
                );
                return Err(WriterError::stream(self.stream_name, err));
            }
            let seg = self.open.as_mut().unwrap();
            let remaining_in_seg = (seg.target_frames - seg.encoder.frames_written()) as usize;
            let take_frames = (total_frames - offset_frames).min(remaining_in_seg);
            let slice = &samples[offset_frames * ch..(offset_frames + take_frames) * ch];
            let write_res = if self.sample_format == SampleFormat::S32LE
                && self.output_format == OutputFormat::Flac
            {
                self.s24_scratch.clear();
                self.s24_scratch.extend_from_slice(slice);
                shift_s32_to_s24(&mut self.s24_scratch);
                seg.encoder.write_interleaved(&self.s24_scratch)
            } else {
                seg.encoder.write_interleaved(slice)
            };
            if let Err(err) = write_res {
                return Err(WriterError::stream(self.stream_name, err));
            }
            // Track frames accepted by the writer (independent of mover promotion sync) so
            // the supervisor detects a writer blocked beyond the ring buffer's capacity.
            self.written_frames
                .fetch_add(take_frames as u64, Ordering::Relaxed);
            offset_frames += take_frames;

            if seg.encoder.frames_written() >= seg.target_frames {
                self.close_and_promote(CloseReason::FullSegment, stats, status, journal_acc)?;
                promoted += 1;
            }
        }
        Ok(promoted)
    }

    fn close_and_promote(
        &mut self,
        reason: CloseReason,
        stats: &RecordingStats,
        status: &StatusTracker,
        journal_acc: &Arc<Mutex<SegmentJournalAccumulator>>,
    ) -> Result<bool, WriterError> {
        let Some(seg) = self.open.take() else {
            if let CloseReason::Gap { lost_s } = reason {
                if lost_s > 0.0 {
                    stats.record_short(self.stream_name, lost_s);
                }
            }
            return Ok(false);
        };
        let frames = if let Some(WriterFaultKind::FinishFailed) = self.injected_fault {
            drop(seg.encoder);
            let err = format!(
                "FLAC finish failed on {} stream ({}): injected finish I/O error",
                self.stream_name, seg.final_name
            );
            return Err(WriterError::stream(self.stream_name, err));
        } else {
            match seg.encoder.finish() {
                Ok(n) => n,
                Err(err) => {
                    return Err(WriterError::stream(self.stream_name, err));
                }
            }
        };
        if frames == 0 {
            let _ = std::fs::remove_file(&seg.part_path);
            if let CloseReason::Gap { lost_s } = reason {
                if lost_s > 0.0 {
                    stats.record_short(self.stream_name, lost_s);
                }
            }
            return Ok(false);
        }

        if self.inject_write_delay_ms > 0 && !self.delay_injected {
            self.delay_injected = true;
            thread::sleep(Duration::from_millis(self.inject_write_delay_ms));
        }

        if let CloseReason::Gap { lost_s } = reason {
            if lost_s > 0.0 || frames < seg.target_frames {
                logging::warning(
                    "segment.short",
                    &[
                        ("stream", json!(self.stream_name)),
                        ("filename", json!(seg.final_name)),
                        ("missing_s", json!((lost_s * 1000.0).round() / 1000.0)),
                    ],
                );
                stats.record_short(self.stream_name, lost_s);
            }
        }

        let size_bytes = std::fs::metadata(&seg.part_path)
            .map_err(|e| {
                WriterError::stream(
                    self.stream_name,
                    format!("stat {} failed: {e}", seg.part_path.display()),
                )
            })?
            .len();

        // Hash finished `.part` while hot in page cache before handing off to mover (B-7, R2).
        let sha256 = sha256_file(&seg.part_path).map_err(|e| {
            WriterError::stream(
                self.stream_name,
                format!("hash {} failed: {e}", seg.part_path.display()),
            )
        })?;

        let promoted_seq = self.seq;
        self.seq += 1;
        {
            let mut reg = self.registry.lock().unwrap_or_else(|e| e.into_inner());
            reg.record_closed_frames(
                promoted_seq,
                frames,
                self.sample_rate_hz,
                self.stream_name == "raw",
            );
        }

        let file_entry = SegmentFileEntry {
            name: seg.final_name.clone(),
            sample_rate_hz: self.sample_rate_hz,
            channels: self.channels,
            frames,
            size_bytes,
            sha256,
        };

        {
            let mut acc = journal_acc.lock().unwrap_or_else(|e| e.into_inner());
            acc.register_enqueued(
                self.stream_name,
                EnqueuedStreamMeta {
                    seq: promoted_seq,
                    stem: seg.stem,
                    started_at_rfc3339: seg.started_at_rfc3339,
                    clock_synced: seg.clock_synced,
                    reanchor_offset_s: seg.reanchor_offset_s,
                    frames_lost_before: seg.frames_lost_before,
                    entry: file_entry,
                },
            );
        }

        // Hand closed segment to this stream's mover and return immediately (R2, F7).
        status.register_segment_awaiting_promotion(
            Some(self.workspace.clone()),
            &self.run_id,
            promoted_seq,
        );
        self.mover.enqueue(
            PromoteRequest {
                src: seg.part_path,
                data_dir: self.data_dir.clone(),
                final_name: seg.final_name,
                size_bytes,
                seq: promoted_seq,
            },
            &self.run_id,
        );
        Ok(true)
    }
}

fn compute_level_dbfs(samples: &[i32], fmt: SampleFormat) -> Option<f64> {
    if samples.is_empty() {
        return None;
    }
    let full_scale: f64 = match fmt {
        SampleFormat::S16LE => 32_768.0,
        SampleFormat::S24LE => 8_388_608.0,
        SampleFormat::S32LE => 2_147_483_648.0,
    };
    let mut sum_sq = 0.0f64;
    for &s in samples {
        let norm = f64::from(s) / full_scale;
        sum_sq += norm * norm;
    }
    let rms = (sum_sq / (samples.len() as f64)).sqrt();
    let dbfs = if rms <= 1e-12 {
        -120.0
    } else {
        (20.0 * rms.log10()).clamp(-120.0, 0.0)
    };
    Some((dbfs * 10.0).round() / 10.0)
}

/// Callback invoked once capture has delivered its first audio frames and the first
/// `WATCHDOG=1` ping has been sent, receiving the active session's `run_id`.
pub type OnCaptureStarted = Box<dyn FnOnce(&str)>;

/// Execute one recording session (Capture thread + Writer/DSP thread) with frame-based
/// watchdog feeding (N-8), frame-arrival stall detection, and a single bounded exit deadline (A-2).
#[allow(clippy::too_many_arguments)]
pub fn run_pipeline_session(
    cfg: &RecorderConfig,
    status: &Arc<StatusTracker>,
    stats: &Arc<RecordingStats>,
    session_stop: &Arc<AtomicBool>,
    global_stop: Option<&Arc<AtomicBool>>,
    stopping_sent: Option<&Arc<AtomicBool>>,
    on_capture_started: Option<Box<dyn FnOnce()>>,
    presence_check: Option<Arc<dyn Fn() -> bool + Send + Sync>>,
    fault: Option<PipelineFault>,
    injected_xruns: &[InjectedXrun],
) -> PipelineOutcome {
    run_pipeline_session_with_opened(
        cfg,
        status,
        stats,
        session_stop,
        global_stop,
        stopping_sent,
        None,
        on_capture_started.map(|f| Box::new(move |_run_id: &str| f()) as OnCaptureStarted),
        presence_check,
        fault,
        injected_xruns,
        true,
        None,
    )
}

/// Like [`run_pipeline_session`], taking an already-opened [`OpenedCapture`] handle so
/// capture can begin without reopening ALSA after pre-open validation (Finding 1).
#[allow(clippy::too_many_arguments)]
pub fn run_pipeline_session_with_opened(
    cfg: &RecorderConfig,
    status: &Arc<StatusTracker>,
    stats: &Arc<RecordingStats>,
    session_stop: &Arc<AtomicBool>,
    global_stop: Option<&Arc<AtomicBool>>,
    stopping_sent: Option<&Arc<AtomicBool>>,
    opened_capture: Option<OpenedCapture>,
    on_capture_started: Option<OnCaptureStarted>,
    presence_check: Option<Arc<dyn Fn() -> bool + Send + Sync>>,
    fault: Option<PipelineFault>,
    injected_xruns: &[InjectedXrun],
    check_inter_run_gap: bool,
    journal_counts: Option<Arc<JournalOpenCounts>>,
) -> PipelineOutcome {
    run_pipeline_session_with_options(
        cfg,
        status,
        stats,
        session_stop,
        global_stop,
        stopping_sent,
        opened_capture,
        on_capture_started,
        presence_check,
        fault,
        injected_xruns,
        check_inter_run_gap,
        journal_counts,
        None,
        None,
    )
}

/// Full recording session entrypoint accepting an optional pre-generated `run_id` (R4)
/// and injectable `sync_fn` (R1, R5, R6, R7, R8 tests).
#[allow(clippy::too_many_arguments)]
pub fn run_pipeline_session_with_options(
    cfg: &RecorderConfig,
    status: &Arc<StatusTracker>,
    stats: &Arc<RecordingStats>,
    session_stop: &Arc<AtomicBool>,
    global_stop: Option<&Arc<AtomicBool>>,
    stopping_sent: Option<&Arc<AtomicBool>>,
    opened_capture: Option<OpenedCapture>,
    on_capture_started: Option<OnCaptureStarted>,
    presence_check: Option<Arc<dyn Fn() -> bool + Send + Sync>>,
    fault: Option<PipelineFault>,
    injected_xruns: &[InjectedXrun],
    check_inter_run_gap: bool,
    journal_counts: Option<Arc<JournalOpenCounts>>,
    run_id_override: Option<String>,
    sync_fn_override: Option<SyncFn>,
) -> PipelineOutcome {
    run_pipeline_session_with_workspace(
        cfg,
        status,
        stats,
        session_stop,
        global_stop,
        stopping_sent,
        opened_capture,
        on_capture_started,
        presence_check,
        fault,
        injected_xruns,
        check_inter_run_gap,
        journal_counts,
        run_id_override,
        sync_fn_override,
        None,
        None,
        None,
    )
}

/// Like [`run_pipeline_session_with_options`], sharing workspace-lived movers / journal writer
/// (`shared_movers`, F1) and an optional process exit deadline slot (`shared_exit_deadline`, F2/R7).
#[allow(clippy::too_many_arguments)]
pub(crate) fn run_pipeline_session_with_workspace(
    cfg: &RecorderConfig,
    status: &Arc<StatusTracker>,
    stats: &Arc<RecordingStats>,
    session_stop: &Arc<AtomicBool>,
    global_stop: Option<&Arc<AtomicBool>>,
    stopping_sent: Option<&Arc<AtomicBool>>,
    opened_capture: Option<OpenedCapture>,
    on_capture_started: Option<OnCaptureStarted>,
    presence_check: Option<Arc<dyn Fn() -> bool + Send + Sync>>,
    fault: Option<PipelineFault>,
    injected_xruns: &[InjectedXrun],
    check_inter_run_gap: bool,
    journal_counts: Option<Arc<JournalOpenCounts>>,
    run_id_override: Option<String>,
    sync_fn_override: Option<SyncFn>,
    shared_movers: Option<SessionMoverHandles>,
    shared_exit_deadline: Option<Arc<Mutex<Option<Instant>>>>,
    clock_fn: Option<ClockFn>,
) -> PipelineOutcome {
    run_pipeline_session_with_clock_source(
        cfg,
        status,
        stats,
        session_stop,
        global_stop,
        stopping_sent,
        opened_capture,
        on_capture_started,
        presence_check,
        fault,
        injected_xruns,
        check_inter_run_gap,
        journal_counts,
        run_id_override,
        sync_fn_override,
        shared_movers,
        shared_exit_deadline,
        clock_fn.map(ClockSource::WallOnly),
    )
}

#[allow(clippy::too_many_arguments)]
fn run_pipeline_session_with_clock_source(
    cfg: &RecorderConfig,
    status: &Arc<StatusTracker>,
    stats: &Arc<RecordingStats>,
    session_stop: &Arc<AtomicBool>,
    global_stop: Option<&Arc<AtomicBool>>,
    stopping_sent: Option<&Arc<AtomicBool>>,
    opened_capture: Option<OpenedCapture>,
    mut on_capture_started: Option<OnCaptureStarted>,
    presence_check: Option<Arc<dyn Fn() -> bool + Send + Sync>>,
    fault: Option<PipelineFault>,
    injected_xruns: &[InjectedXrun],
    check_inter_run_gap: bool,
    journal_counts: Option<Arc<JournalOpenCounts>>,
    run_id_override: Option<String>,
    sync_fn_override: Option<SyncFn>,
    shared_movers: Option<SessionMoverHandles>,
    shared_exit_deadline: Option<Arc<Mutex<Option<Instant>>>>,
    clock_source: Option<ClockSource>,
) -> PipelineOutcome {
    let run_id = run_id_override.unwrap_or_else(generate_run_id);
    let sync_fn = sync_fn_override;
    let run_stop = Arc::new(AtomicBool::new(false));
    let counters = Arc::new(CaptureCounters::default());
    let written_frames = Arc::new(AtomicU64::new(0));
    let drain_deadline: Arc<Mutex<Option<Instant>>> = Arc::new(Mutex::new(None));
    let exit_notify = Arc::new((
        Mutex::new(ThreadExitState {
            cap_done: false,
            writer_done: false,
        }),
        Condvar::new(),
    ));

    logging::info(
        "pipeline.starting",
        &[
            ("engine", json!("rust")),
            ("run_id", json!(run_id)),
            ("format", json!(cfg.output_format.as_str())),
            ("device", json!(cfg.device)),
            ("mock_source", json!(cfg.mock_source)),
            ("sample_rate_hz", json!(cfg.sample_rate_hz)),
            ("capture_channels", json!(cfg.capture_channels)),
            ("channels", json!(cfg.output_channels)),
            ("sample_format", json!(cfg.sample_format.as_str())),
            ("gain_db", json!(cfg.gain_db)),
            ("segment_duration_s", json!(cfg.segment_duration_s)),
            ("raw_enabled", json!(cfg.raw_enabled)),
            ("processed_enabled", json!(cfg.processed_enabled)),
            ("ring_buffer_s", json!(cfg.ring_buffer_s)),
            ("stall_timeout_s", json!(cfg.stall_timeout_s)),
        ],
    );

    let ring_capacity = (cfg.sample_rate_hz as usize)
        * (cfg.capture_channels as usize)
        * (cfg.ring_buffer_s as usize);
    let (mut producer, consumer) = create_sample_ring_with_stride(
        cfg.sample_format,
        ring_capacity,
        cfg.capture_channels as usize,
    );
    let ring_metrics = consumer.metrics();

    let max_frames = cfg
        .oneshot_segments
        .map(|segs| segs * u64::from(cfg.sample_rate_hz) * u64::from(cfg.segment_duration_s));

    // Spawn dedicated capture thread FIRST (A-1).
    let cap_cfg = cfg.clone();
    let cap_stop = Arc::clone(&run_stop);
    let cap_counters = Arc::clone(&counters);
    let cap_exit = Arc::clone(&exit_notify);
    let cap_xruns = injected_xruns.to_vec();
    let cap_presence = presence_check;
    let cap_handle = match thread::Builder::new()
        .name("silva-capture".to_string())
        .spawn(move || -> Result<(), CaptureError> {
            let _guard = ExitNotify {
                shared: cap_exit,
                is_writer: false,
            };
            let check_ref: Option<&(dyn Fn() -> bool + Sync)> = cap_presence
                .as_deref()
                .map(|f| f as &(dyn Fn() -> bool + Sync));
            run_capture_with_opened(
                &cap_cfg,
                opened_capture,
                &mut producer,
                &cap_stop,
                &cap_counters,
                max_frames,
                &cap_xruns,
                check_ref,
            )
        }) {
        Ok(h) => h,
        Err(e) => {
            return PipelineOutcome::InternalError(format!("failed to spawn capture thread: {e}"));
        }
    };

    // Spawn writer + DSP thread
    let writer_cfg = cfg.clone();
    let writer_run_id = run_id.clone();
    let writer_stats = Arc::clone(stats);
    let writer_status = Arc::clone(status);
    let writer_counters = Arc::clone(&counters);
    let writer_written_frames = Arc::clone(&written_frames);
    let writer_drain_deadline = Arc::clone(&drain_deadline);
    let writer_exit = Arc::clone(&exit_notify);
    let writer_run_stop = Arc::clone(&run_stop);
    let writer_sync_fn = sync_fn;
    let supervisor_counts = journal_counts.clone();
    let writer_handle = match thread::Builder::new()
        .name("silva-writer".to_string())
        .spawn(move || -> Result<(), WriterError> {
            let _guard = ExitNotify {
                shared: Arc::clone(&writer_exit),
                is_writer: true,
            };
            run_writer_loop_with_opts(
                &writer_cfg,
                consumer,
                writer_run_id,
                None,
                &writer_stats,
                &writer_status,
                &writer_counters,
                fault,
                check_inter_run_gap,
                journal_counts,
                writer_sync_fn,
                writer_run_stop,
                writer_exit,
                writer_written_frames,
                writer_drain_deadline,
                shared_movers,
                clock_source,
            )
        }) {
        Ok(h) => h,
        Err(e) => {
            run_stop.store(true, Ordering::Release);
            let _ = cap_handle.join();
            return PipelineOutcome::InternalError(format!("failed to spawn writer thread: {e}"));
        }
    };

    // Supervisor loop (N-8, R6, M3):
    // - Capture progress (`captured_frames`) drives both systemd `WATCHDOG=1` and the
    //   `stall_timeout_s` capture stall timer, so a writer stall that `ring_buffer_s` can
    //   carry never drops samples and never triggers a restart.
    // - Writer progress (`written_frames`, independent of mover promotion sync) is guarded
    //   by the ring's capacity: a blocked writer ends the recording with `EXIT_STALL` only
    //   once the stall exceeds what `ring_buffer_s` can hold (either `write_idle >=
    //   max(stall_timeout_s, ring_buffer_s)` or the ring starts overflowing while idle for
    //   at least `stall_timeout_s`).
    // - Invokes `on_capture_started` (D-1 background journal completion) ONLY after frames
    //   have been captured and the first `WATCHDOG=1` ping has been sent.
    // - Wakes immediately when either thread exits or `session_stop` is set.
    let capture_stall_limit = Duration::from_secs_f64(cfg.stall_timeout_s.max(0.05));
    let writer_stall_limit = Duration::from_secs_f64(
        cfg.stall_timeout_s
            .max(f64::from(cfg.ring_buffer_s))
            .max(0.05),
    );
    let wd_timeout = Duration::from_secs_f64((cfg.stall_timeout_s * 2.0).max(0.2));
    let wd_interval = watchdog_ping_interval_for(wd_timeout);
    let check_step = Duration::from_millis(50);

    let mut last_captured_seen = counters.captured_frames.load(Ordering::Relaxed);
    let mut last_capture_at = Instant::now();
    let mut last_written_seen = written_frames.load(Ordering::Relaxed);
    let mut last_write_at = Instant::now();
    let mut ring_dropped_at_last_write = ring_metrics.dropped_samples.load(Ordering::Relaxed);
    let mut last_wd_frames = last_captured_seen;
    let mut last_wd_ping: Option<Instant> = None;
    let mut stalled_err: Option<String> = None;

    let notify_stopping_once = || {
        let already = stopping_sent
            .map(|flag| flag.swap(true, Ordering::AcqRel))
            .unwrap_or(false);
        if !already {
            sd_notify("STOPPING=1");
        }
    };

    // R7 / M1: Reserve a small join/flush margin below `exit_deadline` so the writer's
    // mover drain returns cleanly and joins BEFORE `wait_both_threads_until` hits
    // `exit_deadline`. Only write into `shared_exit_deadline` on actual process exit
    // (`global_stop` / fatal stall), never on an in-process reload, unplug, or config removal.
    let mover_join_margin = Duration::from_millis((cfg.exit_deadline_ms / 10).clamp(15, 250));
    let mut exit_deadline_slot: Option<Instant> = None;
    let mut publish_exit_deadline = |for_process_exit: bool| -> Instant {
        if for_process_exit {
            if let Some(ref shared_d) = shared_exit_deadline {
                let mut g = shared_d.lock().unwrap_or_else(|e| e.into_inner());
                if g.is_none() {
                    *g = Some(Instant::now() + Duration::from_millis(cfg.exit_deadline_ms));
                }
            }
        }
        if let Some(d) = exit_deadline_slot {
            return d;
        }
        let d = Instant::now() + Duration::from_millis(cfg.exit_deadline_ms);
        exit_deadline_slot = Some(d);
        let mover_d = d.checked_sub(mover_join_margin).unwrap_or(d);
        *drain_deadline.lock().unwrap_or_else(|e| e.into_inner()) = Some(mover_d);
        d
    };

    loop {
        if global_stop.is_some_and(|g| g.load(Ordering::Acquire)) {
            notify_stopping_once();
            let _ = publish_exit_deadline(true);
            run_stop.store(true, Ordering::Release);
        }
        if session_stop.load(Ordering::Acquire) {
            let _ = publish_exit_deadline(false);
            run_stop.store(true, Ordering::Release);
        }

        let cur_captured = counters.captured_frames.load(Ordering::Relaxed);
        if cur_captured != last_captured_seen {
            last_captured_seen = cur_captured;
            last_capture_at = Instant::now();
        }
        let cur_written = written_frames.load(Ordering::Relaxed);
        if cur_written != last_written_seen {
            last_written_seen = cur_written;
            last_write_at = Instant::now();
            ring_dropped_at_last_write = ring_metrics.dropped_samples.load(Ordering::Relaxed);
        }

        // Send the first WATCHDOG=1 ping BEFORE firing `on_capture_started` so off-capture-path
        // background tasks (D-1 last-run journal completion) never begin until audio frames
        // are actively being captured AND the first watchdog ping is sent.
        if should_ping_capture_watchdog(cur_captured, last_wd_frames, last_wd_ping, wd_interval) {
            last_wd_frames = cur_captured;
            last_wd_ping = Some(Instant::now());
            sd_notify("WATCHDOG=1");
            if let Some(ref c) = supervisor_counts {
                c.record_watchdog_ping();
            }
        }

        if cur_captured > 0 && last_wd_ping.is_some() {
            if let Some(cb) = on_capture_started.take() {
                cb(&run_id);
            }
        }

        let (cap_done, writer_done) = {
            let g = exit_notify.0.lock().unwrap_or_else(|e| e.into_inner());
            (g.cap_done, g.writer_done)
        };
        if writer_done {
            run_stop.store(true, Ordering::Release);
            break;
        }
        if cap_done {
            break;
        }

        if !run_stop.load(Ordering::Acquire) {
            if last_capture_at.elapsed() >= capture_stall_limit {
                let err = format!(
                    "capture stalled: no audio frames received for {:.1}s",
                    last_capture_at.elapsed().as_secs_f64()
                );
                logging::error("pipeline.stalled", &[("error", json!(err))]);
                stalled_err = Some(err);
                let _ = publish_exit_deadline(true);
                run_stop.store(true, Ordering::Release);
                break;
            }
            let write_idle = last_write_at.elapsed();
            let ring_overflowing_while_idle = write_idle >= capture_stall_limit
                && ring_metrics.dropped_samples.load(Ordering::Relaxed)
                    > ring_dropped_at_last_write;
            if write_idle >= writer_stall_limit || ring_overflowing_while_idle {
                let err = format!(
                    "writer stalled: no audio frames written for {:.1}s (ring_buffer_s={})",
                    write_idle.as_secs_f64(),
                    cfg.ring_buffer_s,
                );
                logging::error("pipeline.stalled", &[("error", json!(err))]);
                stalled_err = Some(err);
                let _ = publish_exit_deadline(true);
                run_stop.store(true, Ordering::Release);
                break;
            }
        }

        let g = exit_notify.0.lock().unwrap_or_else(|e| e.into_inner());
        if !g.cap_done && !g.writer_done {
            let _ = exit_notify.1.wait_timeout(g, check_step);
        }
    }

    // A-2 + Finding 2 + R7: Before draining the ring buffer and mover queues (bounded by
    // `exit_deadline_ms`, up to 35 s), release systemd's narrowed recording watchdog
    // (`2 * stall_timeout_s`, down to 10 s):
    // - On termination signal or fatal stall, announce `STOPPING=1` immediately before drain.
    // - On in-process reload, config removal, or device unplug/busy, restore the 60 s standby
    //   watchdog and emit `WATCHDOG=1` immediately before drain.
    const DRAIN_WATCHDOG_USEC: u64 = 60_000_000;
    let is_process_exit =
        global_stop.is_some_and(|g| g.load(Ordering::Acquire)) || stalled_err.is_some();
    let exit_deadline = publish_exit_deadline(is_process_exit);
    run_stop.store(true, Ordering::Release);
    if is_process_exit {
        notify_stopping_once();
    } else {
        sd_notify(&format!("WATCHDOG_USEC={DRAIN_WATCHDOG_USEC}"));
        sd_notify("WATCHDOG=1");
    }

    let (cap_finished, writer_finished) = wait_both_threads_until(
        &exit_notify,
        exit_deadline,
        global_stop,
        stopping_sent,
        shared_exit_deadline.as_ref(),
        cfg.exit_deadline_ms,
    );

    // If capture finished before the supervisor loop observed the first captured frames
    // (e.g. a fast oneshot session where `cap_done` woke the loop immediately), still fire
    // `on_capture_started` once frames were captured.
    if counters.captured_frames.load(Ordering::Relaxed) > 0
        && !global_stop.is_some_and(|g| g.load(Ordering::Acquire))
    {
        if last_wd_ping.is_none() {
            sd_notify("WATCHDOG=1");
            if let Some(ref c) = supervisor_counts {
                c.record_watchdog_ping();
            }
        }
        if let Some(cb) = on_capture_started.take() {
            cb(&run_id);
        }
    }

    let cap_res = if cap_finished {
        match cap_handle.join() {
            Ok(r) => Some(r),
            Err(_) => {
                return PipelineOutcome::InternalError("capture thread panicked".to_string());
            }
        }
    } else {
        logging::warning(
            "pipeline.stop_deadline_exceeded",
            &[
                ("thread", json!("capture")),
                ("deadline_ms", json!(cfg.exit_deadline_ms)),
            ],
        );
        None
    };

    let writer_res = if writer_finished {
        match writer_handle.join() {
            Ok(r) => Some(r),
            Err(_) => {
                return PipelineOutcome::InternalError("writer thread panicked".to_string());
            }
        }
    } else {
        logging::warning(
            "pipeline.stop_deadline_exceeded",
            &[
                ("thread", json!("writer")),
                ("deadline_ms", json!(cfg.exit_deadline_ms)),
            ],
        );
        None
    };

    // Surface real writer/capture errors before stall fallback (A1-F2), and NEVER return
    // CleanStop (or allow an in-process restart/rescue) if the writer thread could not be
    // joined within the bounded stop deadline (N-8, A-2).
    if let Some(Err(err)) = writer_res {
        if err.internal {
            logging::error("pipeline.internal_error", &[("error", json!(err.message))]);
            return PipelineOutcome::InternalError(err.message);
        }
        if let Some(stream) = err.stream {
            logging::error(
                "pipeline.writer_failed",
                &[("stream", json!(stream)), ("error", json!(err.message))],
            );
        } else {
            logging::error("pipeline.writer_failed", &[("error", json!(err.message))]);
        }
        return PipelineOutcome::WriteFailed(err.message);
    }
    if let Some(err) = stalled_err {
        return PipelineOutcome::Stall(err);
    }
    if !writer_finished {
        return PipelineOutcome::WriteFailed(format!(
            "writer thread did not finish within {}ms stop deadline",
            cfg.exit_deadline_ms
        ));
    }
    if let Some(Err(err)) = cap_res {
        return match err {
            CaptureError::DeviceBusy(msg) => {
                logging::warning("pipeline.device_busy", &[("error", json!(msg))]);
                PipelineOutcome::DeviceBusy(msg)
            }
            CaptureError::DeviceRemoved(msg) => {
                logging::warning("pipeline.device_removed", &[("error", json!(msg))]);
                PipelineOutcome::DeviceRemoved(msg)
            }
            CaptureError::Fatal(msg) => {
                logging::error("pipeline.capture_failed", &[("error", json!(msg))]);
                PipelineOutcome::CaptureFailed(msg)
            }
        };
    }
    if !cap_finished {
        return PipelineOutcome::CaptureFailed(format!(
            "capture thread did not finish within {}ms stop deadline",
            cfg.exit_deadline_ms
        ));
    }
    PipelineOutcome::CleanStop
}

fn wait_both_threads_until(
    exit_notify: &Arc<(Mutex<ThreadExitState>, Condvar)>,
    deadline: Instant,
    global_stop: Option<&Arc<AtomicBool>>,
    stopping_sent: Option<&Arc<AtomicBool>>,
    shared_exit_deadline: Option<&Arc<Mutex<Option<Instant>>>>,
    exit_deadline_ms: u64,
) -> (bool, bool) {
    const DRAIN_PING_INTERVAL: Duration = Duration::from_secs(10);
    let mut last_ping = Instant::now();
    let mut g = exit_notify.0.lock().unwrap_or_else(|e| e.into_inner());
    while !(g.cap_done && g.writer_done) {
        if global_stop.is_some_and(|gs| gs.load(Ordering::Acquire)) {
            if let Some(shared_d) = shared_exit_deadline {
                let mut sg = shared_d.lock().unwrap_or_else(|e| e.into_inner());
                if sg.is_none() {
                    *sg = Some(Instant::now() + Duration::from_millis(exit_deadline_ms));
                }
            }
            let already = stopping_sent
                .map(|flag| flag.swap(true, Ordering::AcqRel))
                .unwrap_or(false);
            if !already {
                sd_notify("STOPPING=1");
            }
        } else if last_ping.elapsed() >= DRAIN_PING_INTERVAL
            && !stopping_sent.is_some_and(|flag| flag.load(Ordering::Acquire))
        {
            sd_notify("WATCHDOG=1");
            last_ping = Instant::now();
        }
        let now = Instant::now();
        if now >= deadline {
            break;
        }
        let rem = deadline.saturating_duration_since(now);
        let (guard, timeout) = exit_notify
            .1
            .wait_timeout(g, rem.min(Duration::from_millis(50)))
            .unwrap_or_else(|e| e.into_inner());
        g = guard;
        if timeout.timed_out() && Instant::now() >= deadline {
            break;
        }
    }
    (g.cap_done, g.writer_done)
}

/// Convenience wrapper for unit/integration tests executing one recording run.
pub fn run_pipeline_once(
    cfg: &RecorderConfig,
    status: &Arc<StatusTracker>,
    stats: &Arc<RecordingStats>,
    global_stop: &Arc<AtomicBool>,
) -> Result<(), String> {
    run_pipeline_once_with_hooks(cfg, status, stats, global_stop, None, &[])
}

/// Like [`run_pipeline_once`], with an optional injectable writer fault for tests.
pub fn run_pipeline_once_with_fault(
    cfg: &RecorderConfig,
    status: &Arc<StatusTracker>,
    stats: &Arc<RecordingStats>,
    global_stop: &Arc<AtomicBool>,
    fault: Option<PipelineFault>,
) -> Result<(), String> {
    run_pipeline_once_with_hooks(cfg, status, stats, global_stop, fault, &[])
}

/// Like [`run_pipeline_once`], with an injectable clock source (`seq -> (secs, micros, synced)`)
/// and optional `run_id_override` for deterministic clock-reanchor tests.
pub fn run_pipeline_once_with_clock(
    cfg: &RecorderConfig,
    status: &Arc<StatusTracker>,
    stats: &Arc<RecordingStats>,
    global_stop: &Arc<AtomicBool>,
    run_id_override: Option<String>,
    clock_fn: ClockFn,
) -> Result<(), String> {
    match run_pipeline_session_with_workspace(
        cfg,
        status,
        stats,
        global_stop,
        Some(global_stop),
        None,
        None,
        None,
        None,
        None,
        &[],
        true,
        None,
        run_id_override,
        None,
        None,
        None,
        Some(clock_fn),
    ) {
        PipelineOutcome::CleanStop => Ok(()),
        other => Err(other
            .message()
            .unwrap_or("pipeline stopped unexpectedly")
            .to_string()),
    }
}

/// Like [`run_pipeline_once_with_clock`], accepting an injectable dual clock
/// `(wall_secs, wall_micros, mono_us, synced)` and optional injected XRUNs.
pub fn run_pipeline_once_with_dual_clock(
    cfg: &RecorderConfig,
    status: &Arc<StatusTracker>,
    stats: &Arc<RecordingStats>,
    global_stop: &Arc<AtomicBool>,
    run_id_override: Option<String>,
    injected_xruns: &[InjectedXrun],
    clock_fn: DualClockFn,
) -> Result<(), String> {
    match run_pipeline_session_with_clock_source(
        cfg,
        status,
        stats,
        global_stop,
        Some(global_stop),
        None,
        None,
        None,
        None,
        None,
        injected_xruns,
        true,
        None,
        run_id_override,
        None,
        None,
        None,
        Some(ClockSource::Dual(clock_fn)),
    ) {
        PipelineOutcome::CleanStop => Ok(()),
        other => Err(other
            .message()
            .unwrap_or("pipeline stopped unexpectedly")
            .to_string()),
    }
}

/// Like [`run_pipeline_once`], with injectable writer faults and/or deterministic mock XRUNs.
pub fn run_pipeline_once_with_hooks(
    cfg: &RecorderConfig,
    status: &Arc<StatusTracker>,
    stats: &Arc<RecordingStats>,
    global_stop: &Arc<AtomicBool>,
    fault: Option<PipelineFault>,
    injected_xruns: &[InjectedXrun],
) -> Result<(), String> {
    match run_pipeline_session(
        cfg,
        status,
        stats,
        global_stop,
        None,
        None,
        None,
        None,
        fault,
        injected_xruns,
    ) {
        PipelineOutcome::CleanStop => Ok(()),
        other => Err(other.message().unwrap_or("pipeline failed").to_string()),
    }
}

fn should_ping_capture_watchdog(
    cur_frames: u64,
    last_wd_frames: u64,
    last_wd_ping: Option<Instant>,
    wd_interval: Duration,
) -> bool {
    cur_frames != last_wd_frames && last_wd_ping.is_none_or(|t| t.elapsed() >= wd_interval)
}

#[cfg(test)]
#[allow(clippy::too_many_arguments)]
fn run_writer_loop(
    cfg: &RecorderConfig,
    consumer: SampleConsumer,
    run_id: String,
    initial_anchor: Option<(i64, bool)>,
    stats: &Arc<RecordingStats>,
    status: &Arc<StatusTracker>,
    counters: &CaptureCounters,
    fault: Option<PipelineFault>,
) -> Result<(), WriterError> {
    let run_stop = Arc::new(AtomicBool::new(false));
    let exit_notify = Arc::new((
        Mutex::new(ThreadExitState {
            cap_done: false,
            writer_done: false,
        }),
        Condvar::new(),
    ));
    run_writer_loop_with_opts(
        cfg,
        consumer,
        run_id,
        initial_anchor,
        stats,
        status,
        counters,
        fault,
        true,
        None,
        None,
        run_stop,
        exit_notify,
        Arc::new(AtomicU64::new(0)),
        Arc::new(Mutex::new(None)),
        None,
        None,
    )
}

#[allow(clippy::too_many_arguments)]
fn run_writer_loop_with_opts(
    cfg: &RecorderConfig,
    mut consumer: SampleConsumer,
    run_id: String,
    initial_anchor: Option<(i64, bool)>,
    stats: &Arc<RecordingStats>,
    status: &Arc<StatusTracker>,
    counters: &CaptureCounters,
    fault: Option<PipelineFault>,
    check_inter_run_gap: bool,
    journal_counts: Option<Arc<JournalOpenCounts>>,
    sync_fn: Option<SyncFn>,
    run_stop: Arc<AtomicBool>,
    exit_notify: Arc<(Mutex<ThreadExitState>, Condvar)>,
    written_frames: Arc<AtomicU64>,
    drain_deadline: Arc<Mutex<Option<Instant>>>,
    shared_movers: Option<SessionMoverHandles>,
    clock_source: Option<ClockSource>,
) -> Result<(), WriterError> {
    let cap_ch = cfg.capture_channels as usize;
    let out_ch = cfg.output_channels as usize;
    let samples_per_sec = f64::from(cfg.sample_rate_hz) * (cap_ch as f64);
    let registry = Arc::new(Mutex::new(
        match initial_anchor {
            Some((anchor_unix_secs, initial_synced)) => {
                SegmentMetaRegistry::new(anchor_unix_secs, initial_synced, cfg.fast_mock)
            }
            None => SegmentMetaRegistry::new_deferred(cfg.fast_mock),
        }
        .with_device_and_rate(cfg.device.clone(), cfg.sample_rate_hz),
    ));

    let session_fatal = SessionFatal::new(run_stop, exit_notify);
    let (
        mut owned_journal_writer,
        journal_writer_handle,
        raw_shared,
        proc_shared,
        acc_active_runs,
        failed_syncs,
        session_cache_advice_warned,
        _session_run_guard,
    ) = if let Some(handles) = shared_movers {
        *handles
            .session_fatal_slot
            .lock()
            .unwrap_or_else(|e| e.into_inner()) = Some(Arc::clone(&session_fatal));
        let guard = handles.active_runs.acquire(&run_id);
        let raw_s = handles
            .raw_mover
            .map(|h| (h, Arc::clone(&handles.active_runs)));
        let proc_s = handles
            .proc_mover
            .map(|h| (h, Arc::clone(&handles.active_runs)));
        (
            None,
            handles.journal_writer,
            raw_s,
            proc_s,
            Some(handles.active_runs),
            Some(handles.failed_syncs),
            handles.cache_advice_warned,
            Some(guard),
        )
    } else {
        let jw = JournalWriter::try_new().map_err(|e| {
            WriterError::internal(format!("failed to spawn journal writer thread: {e}"))
        })?;
        let handle = jw.handle();
        (
            Some(jw),
            handle,
            None,
            None,
            None,
            None,
            CacheAdviceWarningGate::for_run(&run_id),
            None,
        )
    };
    let journal_acc = Arc::new(Mutex::new(SegmentJournalAccumulator::new(
        cfg.workspace.clone(),
        run_id.clone(),
        cfg.raw_enabled,
        cfg.processed_enabled,
        check_inter_run_gap,
        journal_counts,
        acc_active_runs,
    )));

    let raw_fault = fault.filter(|f| f.stream == "raw").map(|f| f.kind);
    let proc_fault = fault.filter(|f| f.stream == "processed").map(|f| f.kind);

    let mut raw_writer = if cfg.raw_enabled {
        Some(StreamWriter::new(
            "raw",
            cfg.sample_rate_hz,
            cfg.output_channels,
            cfg.sample_format,
            cfg.output_format,
            cfg.flac_compression_level,
            cfg.segment_duration_s,
            run_id.clone(),
            &cfg.workspace,
            Arc::clone(&registry),
            cfg.inject_write_delay_ms,
            raw_fault,
            sync_fn.clone(),
            Arc::clone(&session_cache_advice_warned),
            raw_shared,
            failed_syncs.clone(),
            Arc::clone(stats),
            Arc::clone(status),
            Arc::clone(&journal_acc),
            journal_writer_handle.clone(),
            Arc::clone(&session_fatal),
            Arc::clone(&written_frames),
            clock_source.clone(),
        )?)
    } else {
        None
    };

    let mut processed_dsp = if cfg.processed_enabled {
        Some(
            ProcessedDsp::new(
                cfg.sample_rate_hz,
                cfg.output_channels,
                cfg.sample_format,
                cfg.gain_db,
            )
            .map_err(|e| WriterError::stream("processed", e))?,
        )
    } else {
        None
    };

    let mut processed_writer = if cfg.processed_enabled {
        Some(StreamWriter::new(
            "processed",
            PROCESSED_SAMPLE_RATE_HZ,
            cfg.output_channels,
            SampleFormat::S16LE,
            cfg.output_format,
            cfg.flac_compression_level,
            cfg.segment_duration_s,
            run_id,
            &cfg.workspace,
            Arc::clone(&registry),
            0,
            proc_fault,
            sync_fn,
            session_cache_advice_warned,
            proc_shared,
            failed_syncs,
            Arc::clone(stats),
            Arc::clone(status),
            Arc::clone(&journal_acc),
            journal_writer_handle,
            Arc::clone(&session_fatal),
            written_frames,
            clock_source,
        )?)
    } else {
        None
    };

    let batch_samples = cfg.chunk_frames * cap_ch;
    let mut raw_in = Vec::with_capacity(batch_samples);
    let mut selected = Vec::with_capacity(cfg.chunk_frames * out_ch);
    let mut proc_out = Vec::with_capacity(cfg.chunk_frames * out_ch);
    let mut consumed_samples = 0u64;
    let mut pending_gaps: VecDeque<GapEvent> = VecDeque::new();
    let mut raw_gap = false;
    let mut proc_gap = false;
    let _ = counters;

    #[allow(clippy::too_many_arguments)]
    let flush_and_cut_at_gap = |gap: GapEvent,
                                consumer: &SampleConsumer,
                                raw_writer: &mut Option<StreamWriter>,
                                processed_dsp: &mut Option<ProcessedDsp>,
                                processed_writer: &mut Option<StreamWriter>,
                                proc_out: &mut Vec<i32>,
                                raw_gap: &mut bool,
                                proc_gap: &mut bool,
                                journal_acc: &Arc<Mutex<SegmentJournalAccumulator>>|
     -> Result<(), WriterError> {
        let missing_s = (gap.lost_samples as f64) / samples_per_sec;
        let lost_capture_frames = gap.lost_samples / (cap_ch as u64);
        status.add_frames_dropped(lost_capture_frames);

        match gap.kind {
            GapKind::AlsaXrun => {
                stats.record_overrun(1);
                logging::warning(
                    "capture.xrun",
                    &[
                        ("delta", json!(1)),
                        ("total_overruns", json!(stats.total_overruns())),
                        ("lost_samples", json!(gap.lost_samples)),
                        ("missing_s", json!((missing_s * 1000.0).round() / 1000.0)),
                    ],
                );
            }
            GapKind::RingOverflow => {
                logging::warning(
                    "ring.overrun",
                    &[
                        ("dropped_samples", json!(gap.lost_samples)),
                        ("missing_s", json!((missing_s * 1000.0).round() / 1000.0)),
                    ],
                );
            }
        }

        let gap_buffered_s = || {
            ((consumer.buffered_samples() as u64 + consumer.pending_gap_samples()) as f64)
                / samples_per_sec
        };
        if let (Some(dsp), Some(pw)) = (processed_dsp.as_mut(), processed_writer.as_mut()) {
            dsp.flush(proc_out)
                .map_err(|e| WriterError::stream("processed", e))?;
            if !proc_out.is_empty() {
                let capped = if let Some(ref rw) = raw_writer {
                    let ch = pw.channels as usize;
                    let max_frames = if rw.open.is_none() {
                        if pw.seq < rw.seq {
                            pw.open
                                .as_ref()
                                .map(|s| (s.target_frames - s.encoder.frames_written()) as usize)
                                .unwrap_or(0)
                        } else {
                            0
                        }
                    } else if pw.seq == rw.seq {
                        pw.open
                            .as_ref()
                            .map(|s| (s.target_frames - s.encoder.frames_written()) as usize)
                            .unwrap_or(proc_out.len() / ch)
                    } else {
                        proc_out.len() / ch
                    };
                    &proc_out[..proc_out.len().min(max_frames * ch)]
                } else {
                    proc_out.as_slice()
                };
                if !capped.is_empty() {
                    pw.write_samples(
                        capped,
                        &gap_buffered_s,
                        proc_gap,
                        stats,
                        status,
                        journal_acc,
                    )?;
                }
            }
            *dsp = ProcessedDsp::new(
                cfg.sample_rate_hz,
                cfg.output_channels,
                cfg.sample_format,
                cfg.gain_db,
            )
            .map_err(|e| WriterError::stream("processed", e))?;
        }

        if let Some(ref mut rw) = raw_writer {
            rw.close_and_promote(
                CloseReason::Gap { lost_s: missing_s },
                stats,
                status,
                journal_acc,
            )?;
        }
        if let Some(ref mut pw) = processed_writer {
            pw.close_and_promote(
                CloseReason::Gap { lost_s: missing_s },
                stats,
                status,
                journal_acc,
            )?;
        }
        if let (Some(rw), Some(pw)) = (raw_writer.as_mut(), processed_writer.as_mut()) {
            let next_seq = rw.seq.max(pw.seq);
            for skipped in rw.seq..next_seq {
                rw.enqueue_skip(skipped);
            }
            for skipped in pw.seq..next_seq {
                pw.enqueue_skip(skipped);
            }
            rw.seq = next_seq;
            pw.seq = next_seq;
        }
        if let Some(ref mut rw) = raw_writer {
            rw.note_frames_lost_before_next(lost_capture_frames);
        }
        *raw_gap = true;
        *proc_gap = true;
        consumer.ack_gap_processed(gap.lost_samples);
        Ok(())
    };

    let mut last_ring_overruns: u64 = 0;
    let mut last_dropped_gap_markers: u64 = 0;

    loop {
        if session_fatal.has_error() {
            break;
        }
        let avail_samples = consumer.buffered_samples();
        while let Some(gap) = consumer.pop_gap() {
            pending_gaps.push_back(gap);
        }
        status.set_ring_fill_pct(consumer.fill_percent());
        let cur_overruns = consumer.dropped_samples();
        if cur_overruns > last_ring_overruns {
            status.add_ring_overruns(cur_overruns - last_ring_overruns);
            last_ring_overruns = cur_overruns;
        }
        let cur_dropped_gaps = consumer.dropped_gap_markers();
        if cur_dropped_gaps > last_dropped_gap_markers {
            status.add_dropped_gap_markers(cur_dropped_gaps - last_dropped_gap_markers);
            last_dropped_gap_markers = cur_dropped_gaps;
        }

        let mut handled_gap = false;
        while let Some(&front) = pending_gaps.front() {
            if front.at_sample <= consumed_samples {
                let mut combined = pending_gaps.pop_front().unwrap();
                while let Some(&next) = pending_gaps.front() {
                    if next.at_sample <= consumed_samples && next.kind == combined.kind {
                        let extra = pending_gaps.pop_front().unwrap();
                        combined.lost_samples =
                            combined.lost_samples.saturating_add(extra.lost_samples);
                    } else {
                        break;
                    }
                }
                flush_and_cut_at_gap(
                    combined,
                    &consumer,
                    &mut raw_writer,
                    &mut processed_dsp,
                    &mut processed_writer,
                    &mut proc_out,
                    &mut raw_gap,
                    &mut proc_gap,
                    &journal_acc,
                )?;
                handled_gap = true;
            } else {
                break;
            }
        }
        if handled_gap {
            continue;
        }

        if avail_samples < cap_ch {
            if consumer.is_abandoned() {
                if consumer.buffered_samples() >= cap_ch {
                    continue;
                }
                while let Some(gap) = consumer.pop_gap() {
                    pending_gaps.push_back(gap);
                }
                let cur_dropped_gaps = consumer.dropped_gap_markers();
                if cur_dropped_gaps > last_dropped_gap_markers {
                    status.add_dropped_gap_markers(cur_dropped_gaps - last_dropped_gap_markers);
                }
                while let Some(gap) = pending_gaps.pop_front() {
                    flush_and_cut_at_gap(
                        gap,
                        &consumer,
                        &mut raw_writer,
                        &mut processed_dsp,
                        &mut processed_writer,
                        &mut proc_out,
                        &mut raw_gap,
                        &mut proc_gap,
                        &journal_acc,
                    )?;
                }
                break;
            }
            thread::sleep(Duration::from_millis(5));
            continue;
        }

        let bounded_avail = batch_samples.min(avail_samples);
        let max_to_pop = match pending_gaps.front() {
            Some(gap) if gap.at_sample > consumed_samples => {
                let until_gap = (gap.at_sample - consumed_samples) as usize;
                bounded_avail.min(until_gap)
            }
            _ => bounded_avail,
        };
        let got = consumer.pop_into_i32(&mut raw_in, max_to_pop, cap_ch);
        if got == 0 {
            continue;
        }
        consumed_samples += got as u64;

        select_channels(&raw_in, cap_ch, out_ch, &mut selected);
        status.set_level_dbfs(compute_level_dbfs(&selected, cfg.sample_format));

        let live_buffered_s = || {
            ((consumer.buffered_samples() as u64 + consumer.pending_gap_samples()) as f64)
                / samples_per_sec
        };
        if let Some(ref mut rw) = raw_writer {
            rw.write_samples(
                &selected,
                &live_buffered_s,
                &mut raw_gap,
                stats,
                status,
                &journal_acc,
            )?;
        }
        if let (Some(ref mut dsp), Some(ref mut pw)) = (&mut processed_dsp, &mut processed_writer) {
            dsp.process(&selected, &mut proc_out)
                .map_err(|e| WriterError::stream("processed", e))?;
            if !proc_out.is_empty() {
                pw.write_samples(
                    &proc_out,
                    &live_buffered_s,
                    &mut proc_gap,
                    stats,
                    status,
                    &journal_acc,
                )?;
            }
        }
    }

    // Drain any remaining resampler filter tail and finalize open partial segments (unless a fatal
    // mover error already aborted the session).
    let already_fatal = session_fatal.has_error();
    if !already_fatal {
        let zero_buffered = || 0.0;
        if let (Some(ref mut dsp), Some(ref mut pw)) = (&mut processed_dsp, &mut processed_writer) {
            dsp.flush(&mut proc_out)
                .map_err(|e| WriterError::stream("processed", e))?;
            if !proc_out.is_empty() {
                pw.write_samples(
                    &proc_out,
                    &zero_buffered,
                    &mut proc_gap,
                    stats,
                    status,
                    &journal_acc,
                )?;
            }
        }
        if let Some(ref mut rw) = raw_writer {
            rw.close_and_promote(CloseReason::FinalPartial, stats, status, &journal_acc)?;
        }
        if let Some(ref mut pw) = processed_writer {
            pw.close_and_promote(CloseReason::FinalPartial, stats, status, &journal_acc)?;
        }
        if let (Some(rw), Some(pw)) = (raw_writer.as_mut(), processed_writer.as_mut()) {
            let next_seq = rw.seq.max(pw.seq);
            for skipped in rw.seq..next_seq {
                rw.enqueue_skip(skipped);
            }
            for skipped in pw.seq..next_seq {
                pw.enqueue_skip(skipped);
            }
            rw.seq = next_seq;
            pw.seq = next_seq;
        }
    }

    // R7 / F1: For standalone sessions (`Owned` movers), give movers + journal writer until the
    // exit deadline. A blocked `fsync` hitting the stop deadline is NOT a fatal error (Ruling S-1):
    // log a warning and return cleanly; unpromoted `.part` files stay in `.buffer/` for rescue.
    // For lifecycle-managed sessions (`Shared` movers), movers and `silva-journal-wr` outlive the
    // session across reloads/unplugs and are drained by `lifecycle.rs` on process exit only.
    if let Some(mut jw) = owned_journal_writer.take() {
        let fallback_margin = Duration::from_millis((cfg.exit_deadline_ms / 10).clamp(15, 250));
        let fallback_limit = Instant::now()
            + Duration::from_millis(cfg.exit_deadline_ms).saturating_sub(fallback_margin);
        let drain_limit = drain_deadline
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .map(|d| d.min(fallback_limit))
            .unwrap_or(fallback_limit);
        let raw_drained = raw_writer
            .as_mut()
            .map(|rw| rw.finish_mover_until(drain_limit))
            .unwrap_or(true);
        let proc_drained = processed_writer
            .as_mut()
            .map(|pw| pw.finish_mover_until(drain_limit))
            .unwrap_or(true);
        if !(raw_drained && proc_drained) {
            logging::warning(
                "pipeline.mover_drain_deadline_exceeded",
                &[("deadline_ms", json!(cfg.exit_deadline_ms))],
            );
        }
        if !jw.finish_and_wait_until(drain_limit) {
            logging::warning(
                "journal.drain_deadline_exceeded",
                &[("deadline_ms", json!(cfg.exit_deadline_ms))],
            );
        }
    }

    if let Some(fatal) = session_fatal.take() {
        return Err(fatal);
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::clock::now_utc_parts;
    use crate::durable::{fsync_path, init_workspace};

    #[test]
    fn meta_registry_reanchors_on_ntp_sync_and_keeps_streams_identical() {
        let mut reg = SegmentMetaRegistry::new(1000, false, false);
        assert_eq!(reg.resolve(0, 10, 1000, 0.0, false, false), (1000, false));
        assert_eq!(reg.resolve(1, 10, 1010, 0.0, false, false), (1010, false));

        let (ts, synced) = reg.resolve(2, 10, 1_765_310_400, 0.0, true, false);
        assert_eq!((ts, synced), (1_765_310_400, true));
        assert_eq!(
            reg.resolve(2, 10, 1_765_310_405, 0.0, true, false),
            (1_765_310_400, true)
        );
        assert_eq!(
            reg.resolve(3, 10, 1_765_310_410, 0.0, true, false),
            (1_765_310_410, true)
        );

        let mut reg2 = SegmentMetaRegistry::new(1_700_000_000, false, false);
        assert_eq!(
            reg2.resolve(0, 10, 1_700_000_000, 0.0, false, false),
            (1_700_000_000, false)
        );
        assert_eq!(
            reg2.resolve(1, 10, 1_700_000_011, 0.0, true, false),
            (1_700_000_011, true)
        );
    }

    #[test]
    fn meta_registry_ignores_write_stall_when_buffered_s_compensates_and_reanchors_on_gap() {
        let mut reg = SegmentMetaRegistry::new(1_700_000_000, true, false);
        assert_eq!(
            reg.resolve(0, 10, 1_700_000_000, 0.0, true, false),
            (1_700_000_000, true)
        );
        assert_eq!(
            reg.resolve(1, 10, 1_700_000_014, 4.0, true, false),
            (1_700_000_010, true)
        );
        assert_eq!(
            reg.resolve(2, 10, 1_700_000_023, 0.0, true, true),
            (1_700_000_023, true)
        );
    }

    #[test]
    fn n8_stall_triggers_when_no_frames_arrive_and_not_when_frames_flow() {
        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let stall_flag = tmp.path().join("stall.flag");
        std::fs::write(&stall_flag, "stall").unwrap();

        let cfg = RecorderConfig {
            workspace: tmp.path().to_path_buf(),
            mock_source: true,
            fast_mock: false,
            sample_rate_hz: 48_000,
            segment_duration_s: 10,
            raw_enabled: true,
            processed_enabled: false,
            stall_timeout_s: 0.25,
            stall_file: Some(stall_flag),
            ..Default::default()
        };

        let status = StatusTracker::new("mic-test".to_string(), 1);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let stop = Arc::new(AtomicBool::new(false));

        let outcome = run_pipeline_session(
            &cfg,
            &status,
            &stats,
            &stop,
            None,
            None,
            None,
            None,
            None,
            &[],
        );
        assert!(
            matches!(outcome, PipelineOutcome::Stall(_)),
            "expected Stall when no frames arrive, got {outcome:?}"
        );
    }

    #[test]
    fn xrun_closes_partial_segment_and_records_short_segment() {
        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();

        let cfg = RecorderConfig {
            workspace: tmp.path().to_path_buf(),
            sample_rate_hz: 48_000,
            capture_channels: 1,
            output_channels: 1,
            segment_duration_s: 2,
            raw_enabled: true,
            processed_enabled: false,
            fast_mock: true,
            ..Default::default()
        };

        let (mut prod, cons) = create_sample_ring_with_stride(SampleFormat::S16LE, 96_000, 1);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let status = StatusTracker::new("mic-test".to_string(), 1);
        let counters = Arc::new(CaptureCounters::default());

        prod.push_i16(&vec![1000i16; 24_000]);
        prod.record_xrun(12_000);
        drop(prod);

        run_writer_loop(
            &cfg,
            cons,
            "1a2b3c4d".to_string(),
            Some((1_765_310_400, true)),
            &stats,
            &status,
            &counters,
            None,
        )
        .expect("writer exits cleanly");
        assert_eq!(stats.total_overruns(), 1);
        assert_eq!(stats.total_promoted(), 1);
        let short = stats.short_segments_json();
        assert_eq!(short["raw"]["count"], 1);
        let missing_s = short["raw"]["missing_s"].as_f64().unwrap();
        assert!(
            (missing_s - 0.25).abs() < 0.005,
            "expected actual lost 0.25s missing, got {missing_s}"
        );
    }

    #[test]
    fn r2_injected_writer_failures_end_within_1s_on_both_streams() {
        for stream in ["raw", "processed"] {
            for (kind, expected_substr) in [
                (WriterFaultKind::NoSpace, "No space left on device"),
                (WriterFaultKind::IoError, "Input/output error"),
                (WriterFaultKind::RenameFailed, "rename"),
                (WriterFaultKind::FinishFailed, "finish"),
            ] {
                // The limit is on the Recorder, not on the machine's load: a delay in the
                // code misses it every time, a scheduling pause does not.
                for attempt in 1..=3 {
                    let tmp = tempfile::tempdir().unwrap();
                    init_workspace(tmp.path()).unwrap();

                    let cfg = RecorderConfig {
                        workspace: tmp.path().to_path_buf(),
                        mock_source: true,
                        fast_mock: false,
                        sample_rate_hz: 48_000,
                        capture_channels: 1,
                        output_channels: 1,
                        sample_format: SampleFormat::S16LE,
                        raw_enabled: true,
                        processed_enabled: true,
                        segment_duration_s: 1,
                        stall_timeout_s: 20.0,
                        ..Default::default()
                    };
                    let status = StatusTracker::new("mic-test".to_string(), 1);
                    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
                    let stop = Arc::new(AtomicBool::new(false));

                    let t0 = Instant::now();
                    let outcome = run_pipeline_session(
                        &cfg,
                        &status,
                        &stats,
                        &stop,
                        None,
                        None,
                        None,
                        None,
                        Some(PipelineFault { stream, kind }),
                        &[],
                    );
                    let elapsed = t0.elapsed().as_secs_f64();

                    let err = match outcome {
                        PipelineOutcome::WriteFailed(m) => m,
                        other => {
                            panic!("expected WriteFailed for {stream}/{kind:?}, got {other:?}")
                        }
                    };

                    let max_elapsed = match kind {
                        WriterFaultKind::NoSpace | WriterFaultKind::IoError => 1.0,
                        WriterFaultKind::RenameFailed
                        | WriterFaultKind::FinishFailed
                        | WriterFaultKind::MoverSpawnFailed => 2.0,
                    };
                    assert!(
                        err.contains(expected_substr),
                        "{stream}/{kind:?} expected {expected_substr:?} in {err:?}"
                    );
                    if elapsed < max_elapsed {
                        break;
                    }
                    assert!(
                    attempt < 3,
                    "{stream}/{kind:?} took {elapsed:.2}s three times over (limit {max_elapsed}s), err={err}"
                );
                }
            }
        }
    }

    #[test]
    fn r3_xrun_with_backlog_cuts_at_gap_not_consumption_time() {
        use crate::capture::mock_sine_sample_i16;
        use crate::wav::read_wav_file;

        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();

        let sr = 48_000u32;
        let cfg = RecorderConfig {
            workspace: tmp.path().to_path_buf(),
            sample_rate_hz: sr,
            capture_channels: 1,
            output_channels: 1,
            segment_duration_s: 2,
            output_format: OutputFormat::Wav,
            raw_enabled: true,
            processed_enabled: false,
            fast_mock: true,
            ..Default::default()
        };

        let pre_frames = 144_000u64;
        let lost_frames = 14_400u64;
        let post_frames = 48_000u64;

        let (mut prod, cons) = create_sample_ring_with_stride(SampleFormat::S16LE, 240_000, 1);
        let pre_samples: Vec<i16> = (0..pre_frames)
            .map(|i| mock_sine_sample_i16(i, sr))
            .collect();
        assert_eq!(prod.push_i16(&pre_samples), 0);

        let counters = Arc::new(CaptureCounters::default());
        counters.overruns.fetch_add(1, Ordering::Relaxed);
        prod.record_xrun(lost_frames);

        let post_samples: Vec<i16> = (pre_frames + lost_frames
            ..pre_frames + lost_frames + post_frames)
            .map(|i| mock_sine_sample_i16(i, sr))
            .collect();
        assert_eq!(prod.push_i16(&post_samples), 0);
        drop(prod);

        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let status = StatusTracker::new("mic-test".to_string(), 1);

        run_writer_loop(
            &cfg,
            cons,
            "1a2b3c4d".to_string(),
            Some((1_765_310_400, true)),
            &stats,
            &status,
            &counters,
            None,
        )
        .expect("writer exits cleanly");

        let mut files: Vec<_> = std::fs::read_dir(tmp.path().join("data/raw"))
            .unwrap()
            .flatten()
            .map(|e| e.path())
            .collect();
        files.sort();
        assert_eq!(files.len(), 3);
        let seg0 = read_wav_file(&files[0]).unwrap();
        let seg1 = read_wav_file(&files[1]).unwrap();
        let seg2 = read_wav_file(&files[2]).unwrap();
        assert_eq!(seg0.samples.len(), 96_000);
        assert_eq!(seg1.samples.len(), 48_000);
        assert_eq!(seg2.samples.len(), 48_000);
        for (i, &s) in seg1.samples.iter().enumerate() {
            assert_eq!(s, i32::from(mock_sine_sample_i16(96_000 + i as u64, sr)));
        }
        for (i, &s) in seg2.samples.iter().enumerate() {
            assert_eq!(
                s,
                i32::from(mock_sine_sample_i16(
                    pre_frames + lost_frames + i as u64,
                    sr
                ))
            );
        }

        // Verify journal captured exact integer frames_lost_before on post-gap segment 2
        let jfiles = crate::journal::list_journal_files(tmp.path()).unwrap();
        assert_eq!(jfiles.len(), 1);
        let jlines: Vec<_> = std::fs::read_to_string(&jfiles[0])
            .unwrap()
            .lines()
            .map(|l| crate::contracts::parse_segment_journal_entry(l).unwrap())
            .collect();
        assert_eq!(jlines.len(), 3);
        assert_eq!(jlines[0].frames_lost_before, 0);
        assert_eq!(jlines[1].frames_lost_before, 0);
        assert_eq!(jlines[2].frames_lost_before, lost_frames);

        let short = stats.short_segments_json();
        assert_eq!(short["raw"]["count"], 1);
        let missing_s = short["raw"]["missing_s"].as_f64().unwrap();
        assert!((missing_s - 0.3).abs() < 0.005);
    }

    #[test]
    fn r4_watchdog_ping_only_fires_when_capture_frames_advance() {
        let interval = Duration::from_millis(20);
        assert!(!should_ping_capture_watchdog(0, 0, None, interval));
        assert!(should_ping_capture_watchdog(1024, 0, None, interval));
        let now = Instant::now();
        assert!(!should_ping_capture_watchdog(
            2048,
            1024,
            Some(now),
            interval
        ));
        thread::sleep(Duration::from_millis(25));
        assert!(!should_ping_capture_watchdog(
            1024,
            1024,
            Some(now),
            interval
        ));
        assert!(should_ping_capture_watchdog(
            2048,
            1024,
            Some(now),
            interval
        ));
    }

    #[test]
    fn f1_stale_avail_does_not_drop_post_gap_audio_on_shutdown() {
        use crate::capture::mock_sine_sample_i16;
        use crate::wav::read_wav_file;

        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();

        let sr = 384_000u32;
        let cfg = RecorderConfig {
            workspace: tmp.path().to_path_buf(),
            sample_rate_hz: sr,
            capture_channels: 1,
            output_channels: 1,
            segment_duration_s: 2,
            output_format: OutputFormat::Wav,
            raw_enabled: true,
            processed_enabled: true,
            fast_mock: true,
            ..Default::default()
        };

        let pre_frames = 24_000usize;
        let lost_frames = 4_800u64;
        let post_frames = 24_000usize;
        let ring_cap = 96_000usize;

        let (mut prod, cons) = create_sample_ring_with_stride(SampleFormat::S16LE, ring_cap, 1);
        let pre_samples: Vec<i16> = (0..pre_frames as u64)
            .map(|i| mock_sine_sample_i16(i, sr))
            .collect();
        let post_samples: Vec<i16> = (pre_frames as u64 + lost_frames
            ..pre_frames as u64 + lost_frames + post_frames as u64)
            .map(|i| mock_sine_sample_i16(i, sr))
            .collect();

        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let status = StatusTracker::new("mic-test".to_string(), 1);
        let counters = Arc::new(CaptureCounters::default());

        let cfg_w = cfg.clone();
        let stats_w = Arc::clone(&stats);
        let status_w = Arc::clone(&status);
        let counters_w = Arc::clone(&counters);

        let writer = thread::spawn(move || {
            run_writer_loop(
                &cfg_w,
                cons,
                "f1000001".to_string(),
                Some((1_765_310_400, true)),
                &stats_w,
                &status_w,
                &counters_w,
                None,
            )
        });

        assert_eq!(prod.push_i16(&pre_samples), 0);
        let deadline = Instant::now() + Duration::from_secs(5);
        while prod.slots() < ring_cap && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(1));
        }
        assert_eq!(prod.slots(), ring_cap);
        thread::sleep(Duration::from_millis(10));

        prod.record_xrun(lost_frames);
        while stats.total_overruns() == 0 && Instant::now() < deadline {
            std::hint::spin_loop();
        }
        assert_eq!(stats.total_overruns(), 1);

        assert_eq!(prod.push_i16(&post_samples), 0);
        drop(prod);

        writer
            .join()
            .expect("writer thread panicked")
            .expect("writer exited with error");

        let mut raw_files: Vec<_> = std::fs::read_dir(tmp.path().join("data/raw"))
            .unwrap()
            .flatten()
            .map(|e| e.path())
            .collect();
        raw_files.sort();
        assert_eq!(raw_files.len(), 2);
        let seg0 = read_wav_file(&raw_files[0]).unwrap();
        let seg1 = read_wav_file(&raw_files[1]).unwrap();
        assert_eq!(seg0.samples.len(), pre_frames);
        assert_eq!(seg1.samples.len(), post_frames);
        for (i, &s) in seg1.samples.iter().enumerate() {
            assert_eq!(s, i32::from(post_samples[i]));
        }
    }

    #[test]
    fn f2_concurrent_gap_during_flush_never_splices_audio() {
        use crate::capture::mock_sine_sample_i16;
        use crate::wav::read_wav_file;

        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();

        let sr = 384_000u32;
        let cfg = RecorderConfig {
            workspace: tmp.path().to_path_buf(),
            sample_rate_hz: sr,
            capture_channels: 1,
            output_channels: 1,
            chunk_frames: 4096,
            segment_duration_s: 2,
            output_format: OutputFormat::Wav,
            raw_enabled: true,
            processed_enabled: true,
            fast_mock: true,
            ..Default::default()
        };

        let seg0_frames = 16_384usize;
        let gap1_lost = 4_800u64;
        let seg1_frames = 1_024usize;
        let gap2_lost = 12_345u64;
        let seg2_frames = 2_048usize;
        let ring_cap = 96_000usize;

        let (mut prod, cons) = create_sample_ring_with_stride(SampleFormat::S16LE, ring_cap, 1);
        let seg0_samples: Vec<i16> = (0..seg0_frames as u64)
            .map(|i| mock_sine_sample_i16(i, sr))
            .collect();
        let seg1_start = seg0_frames as u64 + gap1_lost;
        let seg1_samples: Vec<i16> = (seg1_start..seg1_start + seg1_frames as u64)
            .map(|i| mock_sine_sample_i16(i, sr))
            .collect();
        let seg2_start = seg1_start + seg1_frames as u64 + gap2_lost;
        let seg2_samples: Vec<i16> = (seg2_start..seg2_start + seg2_frames as u64)
            .map(|i| mock_sine_sample_i16(i, sr))
            .collect();

        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let status = StatusTracker::new("mic-test".to_string(), 1);
        let counters = Arc::new(CaptureCounters::default());

        let cfg_w = cfg.clone();
        let stats_w = Arc::clone(&stats);
        let status_w = Arc::clone(&status);
        let counters_w = Arc::clone(&counters);

        let writer = thread::spawn(move || {
            run_writer_loop(
                &cfg_w,
                cons,
                "f2000001".to_string(),
                Some((1_765_310_400, true)),
                &stats_w,
                &status_w,
                &counters_w,
                None,
            )
        });

        assert_eq!(prod.push_i16(&seg0_samples), 0);
        let deadline = Instant::now() + Duration::from_secs(5);
        while prod.slots() < ring_cap && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(1));
        }
        assert_eq!(prod.slots(), ring_cap);
        thread::sleep(Duration::from_millis(10));

        prod.record_xrun(gap1_lost);
        assert_eq!(prod.push_i16(&seg1_samples), 0);
        while stats.total_overruns() == 0 && Instant::now() < deadline {
            std::hint::spin_loop();
        }
        assert_eq!(stats.total_overruns(), 1);

        prod.record_xrun(gap2_lost);
        assert_eq!(prod.push_i16(&seg2_samples), 0);
        drop(prod);

        writer
            .join()
            .expect("writer thread panicked")
            .expect("writer exited with error");

        let mut raw_files: Vec<_> = std::fs::read_dir(tmp.path().join("data/raw"))
            .unwrap()
            .flatten()
            .map(|e| e.path())
            .collect();
        raw_files.sort();
        assert_eq!(raw_files.len(), 3);
        let r0 = read_wav_file(&raw_files[0]).unwrap();
        let r1 = read_wav_file(&raw_files[1]).unwrap();
        let r2 = read_wav_file(&raw_files[2]).unwrap();
        assert_eq!(r0.samples.len(), seg0_frames);
        assert_eq!(r1.samples.len(), seg1_frames);
        assert_eq!(r2.samples.len(), seg2_frames);
        for (i, &s) in r1.samples.iter().enumerate() {
            assert_eq!(s, i32::from(seg1_samples[i]));
        }
        for (i, &s) in r2.samples.iter().enumerate() {
            assert_eq!(s, i32::from(seg2_samples[i]));
        }
    }

    #[test]
    fn c6_started_at_tag_preserves_subsecond_microsecond_precision() {
        let mut saw_subsecond = false;
        for _ in 0..3 {
            let tmp = tempfile::tempdir().unwrap();
            init_workspace(tmp.path()).unwrap();
            let cfg = RecorderConfig {
                workspace: tmp.path().to_path_buf(),
                mock_source: true,
                fast_mock: true,
                sample_rate_hz: 48_000,
                capture_channels: 1,
                output_channels: 1,
                segment_duration_s: 1,
                raw_enabled: true,
                processed_enabled: true,
                oneshot_segments: Some(1),
                ..Default::default()
            };
            let status = StatusTracker::new("mic-test".to_string(), 1);
            let stats = Arc::new(RecordingStats::new(300.0, 300.0));
            let stop = Arc::new(AtomicBool::new(false));
            run_pipeline_once(&cfg, &status, &stats, &stop).expect("pipeline");

            let raw_path = std::fs::read_dir(tmp.path().join("data/raw"))
                .unwrap()
                .flatten()
                .next()
                .expect("raw segment")
                .path();
            let proc_path = std::fs::read_dir(tmp.path().join("data/processed"))
                .unwrap()
                .flatten()
                .next()
                .expect("processed segment")
                .path();
            let raw_hdr = crate::ffi_flac::parse_flac_header(&raw_path).unwrap();
            let proc_hdr = crate::ffi_flac::parse_flac_header(&proc_path).unwrap();
            let raw_started = raw_hdr.tag("SILVASONIC_STARTED_AT").unwrap();
            let proc_started = proc_hdr.tag("SILVASONIC_STARTED_AT").unwrap();
            assert_eq!(raw_started, proc_started);
            if !raw_started.ends_with(".000000Z") {
                saw_subsecond = true;
            }
            thread::sleep(Duration::from_millis(7));
        }
        assert!(saw_subsecond);
    }

    #[test]
    fn c6_deferred_first_frame_anchor_uses_arrival_minus_buffered() {
        let mut reg = SegmentMetaRegistry::new_deferred(false);
        assert_eq!(
            reg.resolve_precise(0, 10, 1_700_000_005, 250_000, 0.5, true, false),
            (1_700_000_004, 750_000, true)
        );
        assert_eq!(
            reg.resolve_precise(0, 10, 1_700_000_006, 999_000, 0.1, true, false),
            (1_700_000_004, 750_000, true)
        );
        assert_eq!(
            reg.resolve_precise(1, 10, 1_700_000_016, 0, 0.0, true, false),
            (1_700_000_014, 750_000, true)
        );
        assert_eq!(
            reg.resolve_precise(2, 10, 1_700_000_027, 123_456, 0.0, true, false),
            (1_700_000_027, 123_456, true)
        );

        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let cfg = RecorderConfig {
            workspace: tmp.path().to_path_buf(),
            sample_rate_hz: 48_000,
            capture_channels: 1,
            output_channels: 1,
            segment_duration_s: 2,
            raw_enabled: true,
            processed_enabled: false,
            fast_mock: false,
            ..Default::default()
        };
        let (mut prod, cons) = create_sample_ring_with_stride(SampleFormat::S16LE, 96_000, 1);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let status = StatusTracker::new("mic-test".to_string(), 1);
        let counters = Arc::new(CaptureCounters::default());

        let (pre_open_s, pre_open_us) = now_utc_parts();
        let pre_open = (pre_open_s as f64) + f64::from(pre_open_us) / 1_000_000.0;

        let cfg_w = cfg.clone();
        let stats_w = Arc::clone(&stats);
        let status_w = Arc::clone(&status);
        let counters_w = Arc::clone(&counters);
        let writer = thread::spawn(move || {
            run_writer_loop(
                &cfg_w,
                cons,
                "c6000001".to_string(),
                None,
                &stats_w,
                &status_w,
                &counters_w,
                None,
            )
        });

        thread::sleep(Duration::from_millis(1100));
        let (arrival_s, arrival_us) = now_utc_parts();
        let arrival = (arrival_s as f64) + f64::from(arrival_us) / 1_000_000.0;
        prod.push_i16(&vec![500i16; 12_000]);
        drop(prod);
        writer.join().unwrap().expect("writer exits cleanly");
        let (post_join_s, post_join_us) = now_utc_parts();
        let post_join = (post_join_s as f64) + f64::from(post_join_us) / 1_000_000.0;

        let raw_path = std::fs::read_dir(tmp.path().join("data/raw"))
            .unwrap()
            .flatten()
            .next()
            .expect("raw segment")
            .path();
        let hdr = crate::ffi_flac::parse_flac_header(&raw_path).unwrap();
        let started_str = hdr.tag("SILVASONIC_STARTED_AT").unwrap();
        let started_whole_s = crate::clock::parse_rfc3339_unix_secs(started_str).unwrap() as f64;
        let frac_us: u32 = started_str
            .split('.')
            .nth(1)
            .and_then(|f| f.strip_suffix('Z'))
            .and_then(|f| f.parse().ok())
            .expect("RFC3339 fractional microseconds");
        let started_s = started_whole_s + f64::from(frac_us) / 1_000_000.0;
        let expected_low = arrival - 0.25 - 0.05;
        let expected_high = post_join - 0.25 + 0.05;
        assert!(
            started_s >= expected_low && started_s <= expected_high && started_s > pre_open + 0.7,
            "first segment must anchor within [{expected_low:.3}, {expected_high:.3}], got {started_str} ({started_s:.6})"
        );
    }

    #[test]
    fn final_partial_close_drains_through_mover_and_clears_awaiting_promotion() {
        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();

        let cfg = RecorderConfig {
            workspace: tmp.path().to_path_buf(),
            sample_rate_hz: 48_000,
            capture_channels: 1,
            output_channels: 1,
            segment_duration_s: 2,
            raw_enabled: true,
            processed_enabled: false,
            fast_mock: true,
            ..Default::default()
        };

        let (mut prod, cons) = create_sample_ring_with_stride(SampleFormat::S16LE, 96_000, 1);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let status = StatusTracker::new("mic-f2-exit".to_string(), 1);
        let counters = Arc::new(CaptureCounters::default());

        // Push 0.25 s (< 2 s segment_duration_s) and close so ONLY CloseReason::FinalPartial runs.
        prod.push_i16(&vec![1000i16; 12_000]);
        drop(prod);

        run_writer_loop(
            &cfg,
            cons,
            "f2000002".to_string(),
            Some((1_765_310_400, true)),
            &stats,
            &status,
            &counters,
            None,
        )
        .expect("writer exits cleanly");

        assert_eq!(stats.total_promoted(), 1);
        assert_eq!(status.awaiting_promotion_count(), 0);
        assert_eq!(status.failed_syncs(), 0);
    }

    #[test]
    fn finding7_on_capture_started_fires_only_after_first_frame_captured() {
        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();

        // Part 1: When capture stalls before delivering any audio frames (`captured_frames == 0`),
        // `on_capture_started` MUST NOT fire.
        let stall_flag = tmp.path().join("stall.flag");
        std::fs::write(&stall_flag, "1").unwrap();
        let cfg_stall = RecorderConfig {
            workspace: tmp.path().to_path_buf(),
            mock_source: true,
            sample_rate_hz: 48_000,
            capture_channels: 1,
            output_channels: 1,
            segment_duration_s: 1,
            raw_enabled: true,
            processed_enabled: false,
            stall_timeout_s: 0.25,
            stall_file: Some(stall_flag),
            ..Default::default()
        };
        let status = StatusTracker::new("mic-f7-stall".to_string(), 1);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let stop = Arc::new(AtomicBool::new(false));
        let fired_on_stall = Arc::new(AtomicBool::new(false));
        let f_cb = Arc::clone(&fired_on_stall);
        let outcome = run_pipeline_session(
            &cfg_stall,
            &status,
            &stats,
            &stop,
            None,
            None,
            Some(Box::new(move || {
                f_cb.store(true, Ordering::Release);
            })),
            None,
            None,
            &[],
        );
        assert!(matches!(outcome, PipelineOutcome::Stall(_)));
        assert!(
            !fired_on_stall.load(Ordering::Acquire),
            "Finding 7: on_capture_started must NOT fire before any audio frame is captured"
        );

        // Part 2: When capture delivers real frames, `on_capture_started` fires cleanly.
        let cfg_ok = RecorderConfig {
            workspace: tmp.path().to_path_buf(),
            mock_source: true,
            sample_rate_hz: 48_000,
            capture_channels: 1,
            output_channels: 1,
            segment_duration_s: 1,
            oneshot_segments: Some(1),
            raw_enabled: true,
            processed_enabled: false,
            ..Default::default()
        };
        let fired_on_ok = Arc::new(AtomicBool::new(false));
        let ok_cb = Arc::clone(&fired_on_ok);
        let outcome_ok = run_pipeline_session(
            &cfg_ok,
            &status,
            &stats,
            &stop,
            None,
            None,
            Some(Box::new(move || {
                ok_cb.store(true, Ordering::Release);
            })),
            None,
            None,
            &[],
        );
        assert!(outcome_ok.is_ok(), "normal capture failed: {outcome_ok:?}");
        assert!(
            fired_on_ok.load(Ordering::Acquire),
            "Finding 7: on_capture_started must fire once capture delivers audio frames"
        );
    }

    #[test]
    fn f8_mover_thread_spawn_failure_returns_internal_error() {
        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let cfg = RecorderConfig {
            workspace: tmp.path().to_path_buf(),
            mock_source: true,
            fast_mock: true,
            sample_rate_hz: 48_000,
            capture_channels: 1,
            output_channels: 1,
            segment_duration_s: 1,
            oneshot_segments: Some(1),
            raw_enabled: true,
            processed_enabled: false,
            exit_deadline_ms: 300,
            ..Default::default()
        };
        let status = StatusTracker::new("0869-0389-00000000F800".to_string(), 1);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let stop = Arc::new(AtomicBool::new(false));
        let outcome = run_pipeline_session(
            &cfg,
            &status,
            &stats,
            &stop,
            None,
            None,
            None,
            None,
            Some(PipelineFault {
                stream: "raw",
                kind: WriterFaultKind::MoverSpawnFailed,
            }),
            &[],
        );
        assert!(
            matches!(outcome, PipelineOutcome::InternalError(_)),
            "F8: failed mover thread spawn must surface InternalError, got {outcome:?}"
        );
    }

    #[test]
    fn r2_writer_close_and_handoff_under_50ms_while_mover_sync_blocks() {
        use crate::contracts::{parse_segment_journal_entry, OutputFormatKind};
        use crate::durable::init_workspace;
        use crate::journal::list_journal_files;
        use crate::verify::verify_paths;

        let tmp = tempfile::tempdir().unwrap();
        let ws = tmp.path();
        init_workspace(ws).unwrap();

        let sr = 48_000u32;
        let run_id = "ab220001".to_string();
        let status = StatusTracker::new("0869-0389-00000000R200".to_string(), 1);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let registry = Arc::new(Mutex::new(SegmentMetaRegistry::new(
            1_765_310_400,
            true,
            true,
        )));
        let run_stop = Arc::new(AtomicBool::new(false));
        let exit_notify = Arc::new((
            Mutex::new(ThreadExitState {
                cap_done: false,
                writer_done: false,
            }),
            Condvar::new(),
        ));
        let session_fatal = SessionFatal::new(run_stop, exit_notify);
        let written_frames = Arc::new(AtomicU64::new(0));
        let mut journal_writer = JournalWriter::try_new().unwrap();
        let journal_acc = Arc::new(Mutex::new(SegmentJournalAccumulator::new(
            ws.to_path_buf(),
            run_id.clone(),
            true,
            false,
            false,
            None,
            None,
        )));

        // Gate seg 0's file fsync until the writer has closed and handed off 5 more segments.
        let gate = Arc::new((Mutex::new((false, false)), Condvar::new()));
        let sync_order: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
        let gate_cb = Arc::clone(&gate);
        let order_cb = Arc::clone(&sync_order);
        let sync_fn: SyncFn = Arc::new(move |path, is_dir| {
            if !is_dir {
                let name = path
                    .file_name()
                    .and_then(|n| n.to_str())
                    .unwrap_or("")
                    .to_string();
                order_cb.lock().unwrap().push(name.clone());
                if name.ends_with("_00000000.part.flac") {
                    let (lock, cv) = &*gate_cb;
                    let mut st = lock.lock().unwrap();
                    st.0 = true; // entered seg 0 sync
                    cv.notify_all();
                    while !st.1 {
                        st = cv.wait(st).unwrap();
                    }
                }
            }
            fsync_path(path, is_dir)
        });

        let mut writer = StreamWriter::new(
            "raw",
            sr,
            1,
            SampleFormat::S16LE,
            OutputFormat::Flac,
            0,
            1,
            run_id.clone(),
            ws,
            registry,
            0,
            None,
            Some(sync_fn),
            CacheAdviceWarningGate::new(),
            None,
            None,
            Arc::clone(&stats),
            Arc::clone(&status),
            Arc::clone(&journal_acc),
            journal_writer.handle(),
            session_fatal,
            written_frames,
            None,
        )
        .expect("spawn StreamWriter");

        let body_samples = vec![1_000i32; (sr as usize) - 1];
        let closing_sample = [1_000i32];
        let mut gap = false;
        let zero_buf = || 0.0f64;

        // Close segment 0 and wait until the mover is actively blocked inside seg 0's fsync.
        writer
            .write_samples(
                &body_samples,
                &zero_buf,
                &mut gap,
                &stats,
                &status,
                &journal_acc,
            )
            .unwrap();
        let closed0 = writer
            .write_samples(
                &closing_sample,
                &zero_buf,
                &mut gap,
                &stats,
                &status,
                &journal_acc,
            )
            .unwrap();
        assert_eq!(closed0, 1);

        {
            let (lock, cv) = &*gate;
            let mut st = lock.lock().unwrap();
            let wait_deadline = Instant::now() + Duration::from_secs(3);
            while !st.0 {
                let rem = wait_deadline.saturating_duration_since(Instant::now());
                assert!(!rem.is_zero(), "L3/R2: mover never entered seg 0 fsync");
                let (next, _) = cv.wait_timeout(st, rem).unwrap();
                st = next;
            }
        }

        // While seg 0's fsync is blocked inside the mover, close 5 more segments through the
        // real StreamWriter. A close-and-handoff MUST return in < 50 ms (R2, L3): one that
        // waits for the mover never returns, one that waits for a limited time is slow on
        // every segment. A busy machine may pause one or two of the five.
        let mut handoffs: Vec<(u64, Duration)> = Vec::new();
        for seq in 1..6u64 {
            writer
                .write_samples(
                    &body_samples,
                    &zero_buf,
                    &mut gap,
                    &stats,
                    &status,
                    &journal_acc,
                )
                .unwrap();
            let t0 = Instant::now();
            let closed = writer
                .write_samples(
                    &closing_sample,
                    &zero_buf,
                    &mut gap,
                    &stats,
                    &status,
                    &journal_acc,
                )
                .unwrap();
            let elapsed = t0.elapsed();
            assert_eq!(closed, 1);
            handoffs.push((seq, elapsed));
        }
        let slow = handoffs
            .iter()
            .filter(|(_, took)| *took >= Duration::from_millis(50))
            .count();
        assert!(
            slow <= 2,
            "L3/R2: {slow} of 5 StreamWriter close+handoffs took 50 ms or more while mover sync was blocked: {handoffs:?}"
        );

        // Still blocked: nothing may have entered data/raw/, all 6 finished parts sit in
        // .buffer/raw/, and awaiting_promotion reports 6.
        assert!(
            std::fs::read_dir(ws.join("data/raw"))
                .unwrap()
                .next()
                .is_none(),
            "L3/R2: data/raw/ must stay empty while seg 0 fsync is blocked"
        );
        assert_eq!(
            std::fs::read_dir(ws.join(".buffer/raw"))
                .unwrap()
                .flatten()
                .count(),
            6,
            "L3/R2: all 6 closed segments must queue in .buffer/raw/"
        );
        assert_eq!(status.awaiting_promotion_count(), 6);

        // Unblock seg 0 and verify strict FIFO promotion + ordered journal emission.
        {
            let (lock, cv) = &*gate;
            let mut st = lock.lock().unwrap();
            st.1 = true;
            cv.notify_all();
        }
        assert!(
            writer.finish_mover_until(Instant::now() + Duration::from_secs(5)),
            "L3/R2: mover must drain cleanly once unblocked (handoffs={handoffs:?})"
        );
        journal_writer.begin_shutdown();
        let j_deadline = Instant::now() + Duration::from_secs(5);
        while !journal_writer.try_join_if_idle() {
            assert!(
                Instant::now() < j_deadline,
                "L3/R2: journal writer did not drain"
            );
            thread::sleep(Duration::from_millis(10));
        }

        let expected_order: Vec<String> = (0..6u64)
            .map(|seq| format!("{run_id}_{seq:08}.part.flac"))
            .collect();
        assert_eq!(
            *sync_order.lock().unwrap(),
            expected_order,
            "L3/R2: mover must promote queued writer segments in strict FIFO order"
        );
        assert_eq!(status.awaiting_promotion_count(), 0);
        assert!(std::fs::read_dir(ws.join(".buffer/raw"))
            .unwrap()
            .next()
            .is_none());

        let jfiles = list_journal_files(ws).unwrap();
        assert_eq!(jfiles.len(), 1);
        let jlines: Vec<u64> = std::fs::read_to_string(&jfiles[0])
            .unwrap()
            .lines()
            .map(|l| parse_segment_journal_entry(l).unwrap().sequence)
            .collect();
        assert_eq!(jlines, vec![0, 1, 2, 3, 4, 5]);

        let v = verify_paths(OutputFormatKind::Flac, &[ws.to_path_buf()]);
        assert!(
            v.ok && v.errors.is_empty()
                && v.journal_entries_checked == 6
                && v.unjournaled_files == 0,
            "L3/R2: verify failed: {v:#?}"
        );
    }

    #[test]
    fn rc5_reanchor_offset_emitted_once_at_first_synced_segment_after_unsynced() {
        // Simulates a Raspberry Pi 5 booting 167.876 s behind real time:
        // seq 0..2 are unsynced, NTP syncs at seq 3 with +167.876 s offset.
        let mut reg = SegmentMetaRegistry::new_deferred(false);
        let t0_secs: i64 = 1_797_546_527; // 2026-12-17T22:28:47Z
        let t0_us: u32 = 114_000;

        let (_, _, s0, r0) = reg.resolve_with_reanchor(0, 10, t0_secs, t0_us, 0.0, false, false);
        assert!(!s0 && r0.is_none());
        let (_, _, s1, r1) =
            reg.resolve_with_reanchor(1, 10, t0_secs + 10, t0_us, 0.0, false, false);
        assert!(!s1 && r1.is_none());
        let (_, _, s2, r2) =
            reg.resolve_with_reanchor(2, 10, t0_secs + 20, t0_us, 0.0, false, false);
        assert!(!s2 && r2.is_none());

        // At seq 3, nominal is t0 + 30.000 s (t0_secs + 30, 114_000 us).
        // Wall clock jumped +167.876 s -> t0_secs + 197, 990_000 us.
        let (sec3, us3, s3, r3) =
            reg.resolve_with_reanchor(3, 10, t0_secs + 197, 990_000, 0.0, true, false);
        assert!(s3);
        assert_eq!((sec3, us3), (t0_secs + 197, 990_000));
        let offset = r3.expect("first synced segment after unsynced must carry reanchor offset");
        assert!((offset - 167.876).abs() < 1e-6, "got offset {offset}");

        // Second stream resolving the same seq gets the exact cached reanchor offset.
        let (sec3_b, us3_b, s3_b, r3_b) =
            reg.resolve_with_reanchor(3, 10, t0_secs + 198, 500_000, 0.0, true, false);
        assert_eq!((sec3_b, us3_b, s3_b, r3_b), (sec3, us3, s3, r3));

        // Subsequent synced segment carries None.
        let (_, _, s4, r4) =
            reg.resolve_with_reanchor(4, 10, t0_secs + 207, 990_000, 0.0, true, false);
        assert!(s4 && r4.is_none());

        // Later flap synced -> unsynced -> synced does NOT emit a second reanchor.
        let (_, _, s5, r5) =
            reg.resolve_with_reanchor(5, 10, t0_secs + 217, 990_000, 0.0, false, false);
        assert!(!s5 && r5.is_none());
        let (_, _, s6, r6) =
            reg.resolve_with_reanchor(6, 10, t0_secs + 228, 990_000, 0.0, true, false);
        assert!(s6 && r6.is_none());
    }

    #[test]
    fn rc5_reanchor_offset_absent_when_run_starts_synced_and_supports_negative_offset() {
        // Run starting synced never emits clock_reanchor, even after a later flap.
        let mut synced_reg = SegmentMetaRegistry::new_deferred(false);
        let (_, _, s0, r0) =
            synced_reg.resolve_with_reanchor(0, 10, 1_797_546_500, 0, 0.0, true, false);
        assert!(s0 && r0.is_none());
        let (_, _, s1, r1) =
            synced_reg.resolve_with_reanchor(1, 10, 1_797_546_510, 0, 0.0, false, false);
        assert!(!s1 && r1.is_none());
        let (_, _, s2, r2) =
            synced_reg.resolve_with_reanchor(2, 10, 1_797_546_525, 0, 0.0, true, false);
        assert!(s2 && r2.is_none());

        // Run starting ahead of real UTC emits a negative offset_s when NTP steps back.
        let mut ahead_reg = SegmentMetaRegistry::new_deferred(false);
        let (_, _, _, r0) =
            ahead_reg.resolve_with_reanchor(0, 10, 1_797_547_000, 0, 0.0, false, false);
        assert!(r0.is_none());
        let (_, _, s1, r1) =
            ahead_reg.resolve_with_reanchor(1, 10, 1_797_546_950, 500_000, 0.0, true, false);
        assert!(s1);
        let offset = r1.expect("negative offset must be emitted on first synced segment");
        assert!((offset - (-59.5)).abs() < 1e-6, "got offset {offset}");
    }

    #[test]
    fn rc5_reanchor_offset_excludes_audio_lost_at_same_boundary() {
        use crate::contracts::parse_segment_journal_entry;
        use crate::journal::list_journal_files;

        let tmp = tempfile::tempdir().unwrap();
        let ws = tmp.path().join("ws");
        init_workspace(&ws).unwrap();

        // 48 kHz, 1 s segments:
        // seq 0 = 1.0 s (frames 0..48_000), seq 1 = 1.0 s (48_000..96_000),
        // seq 2 is cut short at 0.5 s (24_000 frames) by an XRUN losing 4.0 s (192_000 frames),
        // and NTP syncs on the very next segment (seq 3) with a +167.876 s wall-clock jump.
        let base_s: i64 = 1_797_546_527;
        let base_us: u32 = 114_000;
        let clock_fn: ClockFn = Arc::new(move |seq: u64| {
            if seq < 3 {
                (base_s + seq as i64, base_us, false)
            } else {
                // seq 3 true wall-clock start = base + 2.5s (audio) + 4.0s (lost) + 167.876s (NTP)
                // = base_s + 174 s + 490_000 us
                let extra_s = (seq - 3) as i64;
                (base_s + 174 + extra_s, 490_000, true)
            }
        });

        let cfg = RecorderConfig {
            workspace: ws.clone(),
            device: "mock".to_string(),
            mock_source: true,
            fast_mock: true,
            sample_rate_hz: 48_000,
            capture_channels: 1,
            output_channels: 1,
            sample_format: SampleFormat::S16LE,
            output_format: OutputFormat::Flac,
            flac_compression_level: 0,
            segment_duration_s: 1,
            raw_enabled: true,
            processed_enabled: false,
            oneshot_segments: Some(9),
            ring_buffer_s: 4,
            ..RecorderConfig::default()
        };

        let status = StatusTracker::new("test-mic".to_string(), 1);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let stop = Arc::new(AtomicBool::new(false));
        let xruns = [InjectedXrun {
            at_frame: 2 * 48_000 + 24_000,
            lost_frames: 4 * 48_000,
        }];
        let outcome = run_pipeline_session_with_workspace(
            &cfg,
            &status,
            &stats,
            &stop,
            Some(&stop),
            None,
            None,
            None,
            None,
            None,
            &xruns,
            true,
            None,
            Some("9a9b0001".to_string()),
            None,
            None,
            None,
            Some(clock_fn),
        );
        assert_eq!(outcome, PipelineOutcome::CleanStop);

        let jfiles = list_journal_files(&ws).unwrap();
        assert_eq!(jfiles.len(), 1);
        let raw = std::fs::read_to_string(&jfiles[0]).unwrap();
        let entries: Vec<SegmentJournalEntry> = raw
            .lines()
            .map(|l| parse_segment_journal_entry(l).expect("valid journal entry"))
            .collect();
        assert!(entries.len() >= 5);
        assert_eq!(entries[2].files.raw.frames, 24_000);
        assert_eq!(entries[3].frames_lost_before, 4 * 48_000);

        let reanchor = entries[3]
            .clock_reanchor
            .as_ref()
            .expect("seq 3 must carry clock_reanchor");
        let s2_ns = parse_rfc3339_utc_to_unix_ns(&entries[2].started_at).unwrap();
        let s3_ns = parse_rfc3339_utc_to_unix_ns(&entries[3].started_at).unwrap();
        let s2_dur_s =
            entries[2].files.raw.frames as f64 / f64::from(entries[2].files.raw.sample_rate_hz);
        let corrected_s2_end_s = (s2_ns as f64 / 1e9) + reanchor.offset_s + s2_dur_s;
        let gap_between_s2_and_s3_s = (s3_ns as f64 / 1e9) - corrected_s2_end_s;
        assert!(
            (gap_between_s2_and_s3_s - 4.0).abs() < 1e-3,
            "clock_reanchor.offset_s must exclude lost audio and short-segment deficit; expected 4.0 s gap between corrected seq 2 and seq 3, got {gap_between_s2_and_s3_s:.6} s (offset_s={})",
            reanchor.offset_s
        );
    }

    #[test]
    fn rc5_sync_failure_on_reanchor_segment_omits_offset_and_keeps_recording() {
        use crate::contracts::parse_segment_journal_entry;
        use crate::journal::{complete_last_run_journal, list_journal_files};

        let tmp = tempfile::tempdir().unwrap();
        let ws = tmp.path().join("ws");
        init_workspace(&ws).unwrap();

        let base_s: i64 = 1_797_546_527;
        let base_us: u32 = 114_000;
        let clock_fn: ClockFn = Arc::new(move |seq: u64| {
            if seq < 3 {
                (base_s + seq as i64, base_us, false)
            } else {
                (base_s + seq as i64 + 167, 990_000, true)
            }
        });

        // Inject an fsync failure specifically on the at_sequence (seq 3) raw file.
        let sync_fn: SyncFn = Arc::new(|path: &Path, is_dir: bool| {
            if !is_dir
                && path
                    .file_name()
                    .and_then(|n| n.to_str())
                    .is_some_and(|n| n.contains("_00000003."))
            {
                return Err("injected fsync failure on at_sequence".to_string());
            }
            fsync_path(path, is_dir)
        });

        let cfg = RecorderConfig {
            workspace: ws.clone(),
            device: "mock".to_string(),
            mock_source: true,
            fast_mock: true,
            sample_rate_hz: 48_000,
            capture_channels: 1,
            output_channels: 1,
            sample_format: SampleFormat::S16LE,
            output_format: OutputFormat::Flac,
            flac_compression_level: 0,
            segment_duration_s: 1,
            raw_enabled: true,
            processed_enabled: false,
            oneshot_segments: Some(5),
            ring_buffer_s: 4,
            ..RecorderConfig::default()
        };

        let status = StatusTracker::new("test-mic".to_string(), 1);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let stop = Arc::new(AtomicBool::new(false));
        let outcome = run_pipeline_session_with_workspace(
            &cfg,
            &status,
            &stats,
            &stop,
            Some(&stop),
            None,
            None,
            None,
            None,
            None,
            &[],
            true,
            None,
            Some("f51c0001".to_string()),
            Some(sync_fn),
            None,
            None,
            Some(clock_fn),
        );
        assert_eq!(outcome, PipelineOutcome::CleanStop);

        // Live journal skipped seq 3 (R5) without blocking seq 4 and emitted no clock_reanchor.
        let jfiles = list_journal_files(&ws).unwrap();
        assert_eq!(jfiles.len(), 1);
        let raw_before = std::fs::read_to_string(&jfiles[0]).unwrap();
        let entries_before: Vec<SegmentJournalEntry> = raw_before
            .lines()
            .map(|l| parse_segment_journal_entry(l).expect("valid journal entry"))
            .collect();
        let seqs_before: Vec<u64> = entries_before.iter().map(|e| e.sequence).collect();
        assert_eq!(seqs_before, vec![0, 1, 2, 4]);
        assert!(entries_before.iter().all(|e| e.clock_reanchor.is_none()));

        // Startup journal completion leaves the run fail-safe unsynced (no clock_reanchor).
        complete_last_run_journal(&ws).expect("startup completion should succeed");
        let raw_after = std::fs::read_to_string(&jfiles[0]).unwrap();
        let entries_after: Vec<SegmentJournalEntry> = raw_after
            .lines()
            .map(|l| parse_segment_journal_entry(l).expect("valid journal entry"))
            .collect();
        assert!(entries_after.iter().all(|e| e.clock_reanchor.is_none()));
    }
}

#[cfg(test)]
mod clock_rate_tests {
    use super::*;

    struct Xorshift64(u64);
    impl Xorshift64 {
        fn new(seed: u64) -> Self {
            Self(if seed == 0 {
                0x9E37_79B9_7F4A_7C15
            } else {
                seed
            })
        }

        fn next_u64(&mut self) -> u64 {
            self.0 ^= self.0 << 13;
            self.0 ^= self.0 >> 7;
            self.0 ^= self.0 << 17;
            self.0
        }

        fn unit_f64(&mut self) -> f64 {
            (self.next_u64() >> 11) as f64 / (1u64 << 53) as f64
        }
    }

    /// Non-negative late delivery jitter in [0, 45 ms], with 0.2% outliers up to +0.4 s.
    fn delivery_jitter_s(rng: &mut Xorshift64) -> f64 {
        let base = 0.045 * rng.unit_f64();
        if rng.unit_f64() < 0.002 {
            base + 0.400 * rng.unit_f64()
        } else {
            base
        }
    }

    fn us_to_parts(us: i128) -> (i64, u32) {
        (
            us.div_euclid(1_000_000) as i64,
            us.rem_euclid(1_000_000) as u32,
        )
    }

    fn parts_to_us(secs: i64, micros: u32) -> i128 {
        i128::from(secs) * 1_000_000 + i128::from(micros)
    }

    struct SimStats {
        max_abs_err_first_10m_ms: f64,
        max_abs_err_after_10m_ms: f64,
        max_paper_seam_abs_ms: f64,
        strictly_increasing: bool,
        wall_drift_reanchors: u64,
        wall_drift_log_count: usize,
        starts_us: Vec<i128>,
    }

    fn simulate_run(
        ppm: f64,
        wander_ppm: f64,
        nominal_rate_hz: u32,
        segment_duration_s: u32,
        segments: u64,
        seed: u64,
    ) -> SimStats {
        let wall_origin_us: i128 = 1_798_131_000_250_000;
        let mono_origin_us: i128 = 500_000_000_000;
        let seg_frames = u64::from(nominal_rate_hz) * u64::from(segment_duration_s);
        let seg_nom_us = i128::from(segment_duration_s) * 1_000_000;
        let mut rng = Xorshift64::new(seed);
        let mut reg = SegmentMetaRegistry::new_deferred(false)
            .with_device_and_rate("hw:1,0", nominal_rate_hz);

        let mut true_elapsed_s = 0.0f64;
        let mut max_first_10m_ms = 0.0f64;
        let mut max_after_10m_ms = 0.0f64;
        let mut max_seam_ms = 0.0f64;
        let mut strictly_increasing = true;
        let mut starts_us = Vec::with_capacity(segments as usize);

        let ((), logs) = logging::capture_thread_logs(|| {
            for k in 0..segments {
                let jitter_s = delivery_jitter_s(&mut rng);
                let buffered_s = 0.004 * rng.unit_f64();
                let inst_ppm =
                    ppm + wander_ppm * (true_elapsed_s / 86_400.0 * std::f64::consts::TAU).sin();
                let real_rate = f64::from(nominal_rate_hz) * (1.0 + inst_ppm * 1e-6);
                let buffered_true_s = buffered_s * f64::from(nominal_rate_hz) / real_rate;
                let obs_offset_us =
                    ((true_elapsed_s + jitter_s + buffered_true_s) * 1_000_000.0).round() as i128;
                let mono_us = mono_origin_us + obs_offset_us;
                let wall_us = wall_origin_us + obs_offset_us;
                let (ws, wus) = us_to_parts(wall_us);

                let (s, us, synced, reanchor) = reg.resolve_with_clocks(
                    k,
                    segment_duration_s,
                    ws,
                    wus,
                    Some(mono_us),
                    buffered_s,
                    true,
                    false,
                    0.0,
                );
                assert!(synced);
                assert!(reanchor.is_none());
                reg.record_closed_frames(k, seg_frames, nominal_rate_hz, true);

                let stated_us = parts_to_us(s, us);
                let true_us = wall_origin_us + (true_elapsed_s * 1_000_000.0).round() as i128;
                let abs_err_ms = (stated_us - true_us).abs() as f64 / 1_000.0;
                if true_elapsed_s < 600.0 {
                    max_first_10m_ms = max_first_10m_ms.max(abs_err_ms);
                } else {
                    max_after_10m_ms = max_after_10m_ms.max(abs_err_ms);
                }
                if let Some(&prev_us) = starts_us.last() {
                    if stated_us <= prev_us {
                        strictly_increasing = false;
                    }
                    let seam_ms = ((prev_us + seg_nom_us) - stated_us).abs() as f64 / 1_000.0;
                    max_seam_ms = max_seam_ms.max(seam_ms);
                }
                starts_us.push(stated_us);

                true_elapsed_s += seg_frames as f64 / real_rate;
            }
        });

        let wall_drift_log_count = logs
            .iter()
            .filter(|e| e["event"] == "clock.reanchored" && e["reason"] == "wall_drift")
            .count();

        SimStats {
            max_abs_err_first_10m_ms: max_first_10m_ms,
            max_abs_err_after_10m_ms: max_after_10m_ms,
            max_paper_seam_abs_ms: max_seam_ms,
            strictly_increasing,
            wall_drift_reanchors: reg.wall_drift_reanchor_count(),
            wall_drift_log_count,
            starts_us,
        }
    }

    #[test]
    fn r1_simulated_days_track_true_start_without_wall_drift_reanchor() {
        // 2 full days = 17,280 x 10 s segments per case.
        let cases = [
            (0.0, 0.0, 384_000),
            (178.0, 0.0, 384_000),
            (-178.0, 0.0, 384_000),
            (500.0, 0.0, 384_000),
            (-500.0, 0.0, 384_000),
            (0.0, 15.0, 384_000),
            (178.0, 15.0, 384_000),
            (-178.0, 15.0, 384_000),
            (500.0, 15.0, 384_000),
            (-500.0, 15.0, 384_000),
            (178.0, 0.0, 48_000),
            (-178.0, 15.0, 48_000),
        ];

        let mut starts_384k = Vec::new();
        let mut starts_48k = Vec::new();

        for (idx, &(ppm, wander, rate_hz)) in cases.iter().enumerate() {
            let stats = simulate_run(
                ppm,
                wander,
                rate_hz,
                10,
                17_280,
                0xD1B5_4A32_0000_0001 + idx as u64,
            );
            eprintln!(
                "R1 case ppm={ppm:+6.0} wander=±{wander:2.0} rate={rate_hz:6}: first_10m_max={:5.2} ms, after_10m_max={:5.2} ms, seam_max={:5.2} ms, wall_drift={}",
                stats.max_abs_err_first_10m_ms,
                stats.max_abs_err_after_10m_ms,
                stats.max_paper_seam_abs_ms,
                stats.wall_drift_reanchors
            );
            assert!(
                stats.max_abs_err_first_10m_ms <= 100.0,
                "R1 first 10 min err exceeded 100 ms for ppm={ppm} wander={wander} rate={rate_hz}: {:.2} ms",
                stats.max_abs_err_first_10m_ms
            );
            assert!(
                stats.max_abs_err_after_10m_ms <= 50.0,
                "R1 steady err exceeded 50 ms for ppm={ppm} wander={wander} rate={rate_hz}: {:.2} ms",
                stats.max_abs_err_after_10m_ms
            );
            assert_eq!(
                stats.wall_drift_reanchors, 0,
                "R1 unexpected wall_drift re-anchor for ppm={ppm} wander={wander} rate={rate_hz}"
            );
            assert_eq!(
                stats.wall_drift_log_count, 0,
                "R1 unexpected wall_drift log for ppm={ppm} wander={wander} rate={rate_hz}"
            );
            if ppm == 178.0 && wander == 0.0 && rate_hz == 384_000 {
                starts_384k = stats.starts_us;
            } else if ppm == 178.0 && wander == 0.0 && rate_hz == 48_000 {
                starts_48k = stats.starts_us;
            }
        }

        // D2: 48 kHz and 384 kHz behave alike under identical seed and ppm.
        let s_384 = simulate_run(178.0, 0.0, 384_000, 10, 1_000, 0xCAFE_BABE_1234_5678);
        let s_48 = simulate_run(178.0, 0.0, 48_000, 10, 1_000, 0xCAFE_BABE_1234_5678);
        assert_eq!(s_384.starts_us, s_48.starts_us);
        assert!(!starts_384k.is_empty() && !starts_48k.is_empty());
    }

    #[test]
    fn r2_starts_strictly_increasing_and_paper_seam_within_20ms() {
        let cases = [
            (0.0, 0.0),
            (178.0, 0.0),
            (-178.0, 0.0),
            (500.0, 0.0),
            (-500.0, 0.0),
            (178.0, 15.0),
            (-500.0, 15.0),
        ];
        for (idx, &(ppm, wander)) in cases.iter().enumerate() {
            let stats = simulate_run(
                ppm,
                wander,
                384_000,
                10,
                17_280,
                0xA5A5_0000_0001 + idx as u64,
            );
            assert!(
                stats.strictly_increasing,
                "R2 starts were not strictly increasing for ppm={ppm} wander={wander}"
            );
            assert!(
                stats.max_paper_seam_abs_ms <= 20.0,
                "R2 paper seam error exceeded 20 ms for ppm={ppm} wander={wander}: {:.3} ms",
                stats.max_paper_seam_abs_ms
            );
        }
    }

    #[test]
    fn r3_wall_clock_steps_follow_wall_without_disturbing_rate() {
        let rate_hz = 384_000u32;
        let seg_frames = u64::from(rate_hz) * 10;
        let real_rate = f64::from(rate_hz) * (1.0 + 178e-6);
        let mono_origin_us: i128 = 100_000_000_000;
        let mut wall_offset_us: i128 = 1_798_131_000_000_000 - mono_origin_us;
        let mut reg =
            SegmentMetaRegistry::new_deferred(false).with_device_and_rate("hw:1,0", rate_hz);
        let mut rng = Xorshift64::new(0x3333_4444_5555_6666);
        let mut true_elapsed_s = 0.0f64;

        // Warm up 1 hour (360 segments) so rate settles near +178 ppm.
        for k in 0..360u64 {
            let jitter_s = 0.020 * rng.unit_f64();
            let mono_us = mono_origin_us + ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
            let wall_us = mono_us + wall_offset_us;
            let (ws, wus) = us_to_parts(wall_us);
            reg.resolve_with_clocks(k, 10, ws, wus, Some(mono_us), 0.0, true, false, 0.0);
            reg.record_closed_frames(k, seg_frames, rate_hz, true);
            true_elapsed_s += seg_frames as f64 / real_rate;
        }

        let settled_ppm = reg.estimated_ppm();
        assert!(
            (settled_ppm - 178.0).abs() < 5.0,
            "R3 rate must settle near +178 ppm before steps, got {settled_ppm:.2}"
        );

        let steps_s = [0.5_f64, -0.5, 3.0, -3.0, 3600.0, -3600.0];
        let mut seq = 360u64;
        for &step_s in &steps_s {
            let ppm_before = reg.estimated_ppm();
            let step_us = (step_s * 1_000_000.0).round() as i128;
            wall_offset_us += step_us;

            let ((s, us, _, _), logs) = logging::capture_thread_logs(|| {
                let jitter_s = 0.020 * rng.unit_f64();
                let mono_us = mono_origin_us + ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
                let wall_us = mono_us + wall_offset_us;
                let (ws, wus) = us_to_parts(wall_us);
                let out =
                    reg.resolve_with_clocks(seq, 10, ws, wus, Some(mono_us), 0.0, true, false, 0.0);
                reg.record_closed_frames(seq, seg_frames, rate_hz, true);
                out
            });
            let stated_us = parts_to_us(s, us);
            let expected_wall_us =
                mono_origin_us + (true_elapsed_s * 1e6).round() as i128 + wall_offset_us;
            let err_ms = (stated_us - expected_wall_us).abs() as f64 / 1_000.0;
            assert!(
                err_ms <= 50.0,
                "R3 step {step_s:+} s: stated start did not follow wall clock (err={err_ms:.2} ms)"
            );
            let wall_drift_logs = logs
                .iter()
                .filter(|e| e["event"] == "clock.reanchored" && e["reason"] == "wall_drift")
                .count();
            if step_s.abs() >= 2.0 {
                assert_eq!(
                    wall_drift_logs, 1,
                    "R3 step {step_s:+} s must emit wall_drift re-anchor"
                );
            } else {
                assert_eq!(
                    wall_drift_logs, 0,
                    "R3 sub-2s step {step_s:+} s must not emit wall_drift re-anchor"
                );
            }
            true_elapsed_s += seg_frames as f64 / real_rate;
            seq += 1;

            // Run 60 more segments after each step and ensure rate never moved >= 5 ppm.
            for _ in 0..60 {
                let jitter_s = 0.020 * rng.unit_f64();
                let mono_us = mono_origin_us + ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
                let wall_us = mono_us + wall_offset_us;
                let (ws, wus) = us_to_parts(wall_us);
                reg.resolve_with_clocks(seq, 10, ws, wus, Some(mono_us), 0.0, true, false, 0.0);
                reg.record_closed_frames(seq, seg_frames, rate_hz, true);
                assert!(
                    (reg.estimated_ppm() - ppm_before).abs() < 5.0,
                    "R3 step {step_s:+} s disturbed rate estimate: before={ppm_before:.2}, now={:.2}",
                    reg.estimated_ppm()
                );
                true_elapsed_s += seg_frames as f64 / real_rate;
                seq += 1;
            }
        }
    }

    #[test]
    fn r4_unsynced_to_synced_with_drifting_mic_emits_accurate_single_reanchor() {
        for &ppm in &[178.0_f64, -500.0, 500.0] {
            let rate_hz = 384_000u32;
            let seg_frames = u64::from(rate_hz) * 10;
            let real_rate = f64::from(rate_hz) * (1.0 + ppm * 1e-6);
            let mono_origin_us: i128 = 200_000_000_000;
            let true_wall_origin_us: i128 = 1_798_131_000_000_000;
            let true_offset_s = 167.876_f64;
            let unsynced_lag_us = (true_offset_s * 1e6).round() as i128;

            let mut reg =
                SegmentMetaRegistry::new_deferred(false).with_device_and_rate("hw:1,0", rate_hz);
            let mut rng = Xorshift64::new(0x4444_0000_0001);
            let mut true_elapsed_s = 0.0f64;
            let mut reanchors = Vec::new();
            let mut starts_us = Vec::new();

            // 180 segments (30 min) unsynced, then synced at seq 180, then 60 synced,
            // plus a later synced->unsynced->synced flap that must not emit a second entry.
            for k in 0..260u64 {
                let synced = !(k < 180 || (220..225).contains(&k));
                let jitter_s = 0.030 * rng.unit_f64();
                let obs_us = ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
                let mono_us = mono_origin_us + obs_us;
                let wall_us =
                    true_wall_origin_us + obs_us - if k < 180 { unsynced_lag_us } else { 0 };
                let (ws, wus) = us_to_parts(wall_us);

                let (s, us, is_synced, offset_opt) =
                    reg.resolve_with_clocks(k, 10, ws, wus, Some(mono_us), 0.0, synced, false, 0.0);
                assert_eq!(is_synced, synced);
                if let Some(off) = offset_opt {
                    reanchors.push((k, off));
                }
                reg.record_closed_frames(k, seg_frames, rate_hz, true);
                starts_us.push(parts_to_us(s, us));
                true_elapsed_s += seg_frames as f64 / real_rate;
            }

            assert_eq!(
                reanchors.len(),
                1,
                "R4 ppm={ppm}: expected exactly one reanchor"
            );
            let (at_seq, offset_s) = reanchors[0];
            assert_eq!(at_seq, 180);
            assert!(
                (offset_s - true_offset_s).abs() <= 0.050,
                "R4 ppm={ppm}: offset_s={offset_s:.6} differs from {true_offset_s} by > 50 ms"
            );

            // Check corrected seq 179 nominal end vs seq 180 start fits inside R2/Indexer 20 ms bound.
            let offset_us = (offset_s * 1e6).round() as i128;
            let corr_179_end_us = starts_us[179] + offset_us + 10_000_000;
            let overlap_us = corr_179_end_us - starts_us[180];
            assert!(
                overlap_us <= 20_000,
                "R4 ppm={ppm}: corrected boundary overlap {overlap_us} us exceeds 20 ms"
            );
            // Also check corrected seq 0 is accurate to true UTC within 50 ms (after settling) / 100 ms.
            let corr_0_us = starts_us[0] + offset_us;
            let err_0_ms = (corr_0_us - true_wall_origin_us).abs() as f64 / 1_000.0;
            assert!(
                err_0_ms <= 100.0,
                "R4 ppm={ppm}: corrected seq 0 error {err_0_ms:.2} ms exceeds 100 ms"
            );
        }
    }

    #[test]
    fn r5_xrun_after_hours_of_drift_preserves_gap_and_rate() {
        for &ppm in &[178.0_f64, -178.0] {
            let rate_hz = 384_000u32;
            let seg_frames = u64::from(rate_hz) * 10;
            let real_rate = f64::from(rate_hz) * (1.0 + ppm * 1e-6);
            let mono_origin_us: i128 = 300_000_000_000;
            let wall_origin_us: i128 = 1_798_131_000_000_000;
            let mut reg =
                SegmentMetaRegistry::new_deferred(false).with_device_and_rate("hw:1,0", rate_hz);
            let mut rng = Xorshift64::new(0x5555_6666_7777_8888);
            let mut true_elapsed_s = 0.0f64;
            let mut prev_start_us = 0i128;

            // 4 hours (1,440 segments) of steady drift before XRUN.
            for k in 0..1_440u64 {
                let jitter_s = 0.025 * rng.unit_f64();
                let obs_us = ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
                let (ws, wus) = us_to_parts(wall_origin_us + obs_us);
                let (s, us, _, _) = reg.resolve_with_clocks(
                    k,
                    10,
                    ws,
                    wus,
                    Some(mono_origin_us + obs_us),
                    0.0,
                    true,
                    false,
                    0.0,
                );
                reg.record_closed_frames(k, seg_frames, rate_hz, true);
                prev_start_us = parts_to_us(s, us);
                true_elapsed_s += seg_frames as f64 / real_rate;
            }

            let ppm_before = reg.estimated_ppm();
            assert!((ppm_before - ppm).abs() < 5.0);

            // Inject XRUN losing 0.5 s of audio right before segment 1440.
            let lost_s = 0.5_f64;
            true_elapsed_s += lost_s;
            let jitter_s = 0.025 * rng.unit_f64();
            let obs_us = ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
            let (ws, wus) = us_to_parts(wall_origin_us + obs_us);
            let (s, us, _, _) = reg.resolve_with_clocks(
                1_440,
                10,
                ws,
                wus,
                Some(mono_origin_us + obs_us),
                0.0,
                true,
                true,
                lost_s,
            );
            reg.record_closed_frames(1_440, seg_frames, rate_hz, true);

            let post_gap_start_us = parts_to_us(s, us);
            let paper_gap_s = (post_gap_start_us - (prev_start_us + 10_000_000)) as f64 / 1e6;
            assert!(
                (paper_gap_s - lost_s).abs() <= 0.050,
                "R5 ppm={ppm}: expected 0.5 s paper gap within 50 ms, got {paper_gap_s:+.4} s"
            );
            assert!(
                (reg.estimated_ppm() - ppm_before).abs() < 1e-6,
                "R5 ppm={ppm}: rate estimate must survive XRUN unchanged (before={ppm_before}, after={})",
                reg.estimated_ppm()
            );

            // Verify continued tracking after the gap.
            true_elapsed_s += seg_frames as f64 / real_rate;
            for k in 1_441..1_500u64 {
                let jitter_s = 0.025 * rng.unit_f64();
                let obs_us = ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
                let (ws, wus) = us_to_parts(wall_origin_us + obs_us);
                let (sk, usk, _, _) = reg.resolve_with_clocks(
                    k,
                    10,
                    ws,
                    wus,
                    Some(mono_origin_us + obs_us),
                    0.0,
                    true,
                    false,
                    0.0,
                );
                reg.record_closed_frames(k, seg_frames, rate_hz, true);
                let stated_us = parts_to_us(sk, usk);
                let true_us = wall_origin_us + (true_elapsed_s * 1e6).round() as i128;
                let err_ms = (stated_us - true_us).abs() as f64 / 1_000.0;
                assert!(
                    err_ms <= 50.0,
                    "R5 ppm={ppm}: post-XRUN seg {k} error {err_ms:.2} ms > 50 ms"
                );
                assert!(
                    (reg.estimated_ppm() - ppm_before).abs() < 5.0,
                    "R5 ppm={ppm}: post-XRUN seg {k} rate drifted by {:.2} ppm ({ppm_before:.2} -> {:.2})",
                    (reg.estimated_ppm() - ppm_before).abs(),
                    reg.estimated_ppm()
                );
                true_elapsed_s += seg_frames as f64 / real_rate;
            }
        }
    }

    #[test]
    fn r6_write_stall_with_large_buffered_s_moves_no_start() {
        let rate_hz = 384_000u32;
        let seg_frames = u64::from(rate_hz) * 10;
        let real_rate = f64::from(rate_hz) * (1.0 + 178e-6);
        let mono_origin_us: i128 = 400_000_000_000;
        let wall_origin_us: i128 = 1_798_131_000_000_000;

        let run = |with_stall: bool| -> Vec<i128> {
            let mut reg =
                SegmentMetaRegistry::new_deferred(false).with_device_and_rate("hw:1,0", rate_hz);
            let mut rng = Xorshift64::new(0x6666_7777_8888_9999);
            let mut true_elapsed_s = 0.0f64;
            let mut out = Vec::new();
            for k in 0..400u64 {
                let jitter_s = 0.020 * rng.unit_f64();
                let buffered_s = if with_stall && (200..215).contains(&k) {
                    8.0
                } else {
                    0.0
                };
                let buffered_true_s = buffered_s * f64::from(rate_hz) / real_rate;
                let obs_us = ((true_elapsed_s + jitter_s + buffered_true_s) * 1e6).round() as i128;
                let (ws, wus) = us_to_parts(wall_origin_us + obs_us);
                let (s, us, _, _) = reg.resolve_with_clocks(
                    k,
                    10,
                    ws,
                    wus,
                    Some(mono_origin_us + obs_us),
                    buffered_s,
                    true,
                    false,
                    0.0,
                );
                reg.record_closed_frames(k, seg_frames, rate_hz, true);
                out.push(parts_to_us(s, us));
                true_elapsed_s += seg_frames as f64 / real_rate;
            }
            out
        };

        let baseline = run(false);
        let stalled = run(true);
        for (k, (&a, &b)) in baseline.iter().zip(stalled.iter()).enumerate() {
            assert!(
                (a - b).abs() <= 1_000,
                "R6 write stall moved segment {k} start by {} us",
                (a - b).abs()
            );
        }
    }

    #[test]
    fn r7_dual_stream_identical_starts_and_independent_microphones() {
        let rate_hz = 384_000u32;
        let seg_frames = u64::from(rate_hz) * 10;
        let mono_origin_us: i128 = 500_000_000_000;
        let wall_origin_us: i128 = 1_798_131_000_000_000;

        let mut reg_fast =
            SegmentMetaRegistry::new_deferred(false).with_device_and_rate("hw:1,0", rate_hz);
        let mut reg_slow =
            SegmentMetaRegistry::new_deferred(false).with_device_and_rate("hw:2,0", rate_hz);

        let real_fast = f64::from(rate_hz) * (1.0 + 500e-6);
        let real_slow = f64::from(rate_hz) * (1.0 - 500e-6);
        let mut t_fast = 0.0f64;
        let mut t_slow = 0.0f64;

        for k in 0..360u64 {
            // Fast mic: raw opens first, processed opens slightly later with different wall/buffered_s.
            let obs_fast_us = ((t_fast + 0.015) * 1e6).round() as i128;
            let (ws_f, wus_f) = us_to_parts(wall_origin_us + obs_fast_us);
            let raw_fast = reg_fast.resolve_with_clocks(
                k,
                10,
                ws_f,
                wus_f,
                Some(mono_origin_us + obs_fast_us),
                0.0,
                true,
                false,
                0.0,
            );
            let (ws_fp, wus_fp) = us_to_parts(wall_origin_us + obs_fast_us + 250_000);
            let proc_fast = reg_fast.resolve_with_clocks(
                k,
                10,
                ws_fp,
                wus_fp,
                Some(mono_origin_us + obs_fast_us + 250_000),
                0.25,
                true,
                false,
                0.0,
            );
            assert_eq!(
                raw_fast, proc_fast,
                "R7 raw and processed must match on seg {k}"
            );
            reg_fast.record_closed_frames(k, seg_frames, rate_hz, true);
            // Processed closes slightly fewer/more frames due to resampler tail — must not overwrite raw.
            reg_fast.record_closed_frames(k, 480_000 - 12, 48_000, false);
            t_fast += seg_frames as f64 / real_fast;

            // Slow mic interleaved on the opposite side.
            let obs_slow_us = ((t_slow + 0.015) * 1e6).round() as i128;
            let (ws_s, wus_s) = us_to_parts(wall_origin_us + obs_slow_us);
            reg_slow.resolve_with_clocks(
                k,
                10,
                ws_s,
                wus_s,
                Some(mono_origin_us + obs_slow_us),
                0.0,
                true,
                false,
                0.0,
            );
            reg_slow.record_closed_frames(k, seg_frames, rate_hz, true);
            t_slow += seg_frames as f64 / real_slow;
        }

        assert!(
            (reg_fast.estimated_ppm() - 500.0).abs() < 5.0,
            "R7 fast mic expected +500 ppm, got {:.2}",
            reg_fast.estimated_ppm()
        );
        assert!(
            (reg_slow.estimated_ppm() - (-500.0)).abs() < 5.0,
            "R7 slow mic expected -500 ppm, got {:.2}",
            reg_slow.estimated_ppm()
        );
    }

    #[test]
    fn r8_variable_segment_lengths_advance_by_written_frames() {
        let rate_hz = 384_000u32;
        let real_rate = f64::from(rate_hz) * (1.0 + 178e-6);
        let mono_origin_us: i128 = 600_000_000_000;
        let wall_origin_us: i128 = 1_798_131_000_000_000;
        let mut reg =
            SegmentMetaRegistry::new_deferred(false).with_device_and_rate("hw:1,0", rate_hz);
        let mut rng = Xorshift64::new(0x8888_1234_5678_9ABC);
        let mut true_elapsed_s = 0.0f64;

        // Pattern of varying written durations (shorter and longer than nominal segment_duration_s = 10).
        let lengths_s = [3.7_f64, 10.0, 15.2, 0.5, 30.0, 7.25, 10.0, 2.0, 18.5, 10.0];
        for k in 0..300u64 {
            let jitter_s = 0.025 * rng.unit_f64();
            let obs_us = ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
            let (ws, wus) = us_to_parts(wall_origin_us + obs_us);
            let (s, us, _, _) = reg.resolve_with_clocks(
                k,
                10, // nominal segment_duration_s deliberately differs from actual written frames
                ws,
                wus,
                Some(mono_origin_us + obs_us),
                0.0,
                true,
                false,
                0.0,
            );
            let stated_us = parts_to_us(s, us);
            let true_us = wall_origin_us + (true_elapsed_s * 1e6).round() as i128;
            let err_ms = (stated_us - true_us).abs() as f64 / 1_000.0;
            let limit_ms = if true_elapsed_s < 600.0 { 100.0 } else { 50.0 };
            assert!(
                err_ms <= limit_ms,
                "R8 seg {k} (elapsed {true_elapsed_s:.1}s): err {err_ms:.2} ms > {limit_ms} ms"
            );

            let seg_len_s = lengths_s[(k as usize) % lengths_s.len()];
            let actual_frames = (seg_len_s * f64::from(rate_hz)).round() as u64;
            reg.record_closed_frames(k, actual_frames, rate_hz, true);
            true_elapsed_s += actual_frames as f64 / real_rate;
        }
        assert_eq!(reg.wall_drift_reanchor_count(), 0);
        assert!(
            (reg.estimated_ppm() - 178.0).abs() < 10.0,
            "R8 expected rate ~178 ppm across variable lengths, got {:.2}",
            reg.estimated_ppm()
        );
    }

    #[test]
    fn r9_property_random_event_sequences_never_panic_or_regress() {
        for seed in 1u64..=50 {
            let mut rng = Xorshift64::new(seed.wrapping_mul(0x9E37_79B9_7F4A_7C15));
            let rate_hz = if seed % 2 == 0 { 384_000 } else { 48_000 };
            let ppm = (rng.unit_f64() * 4_000.0) - 2_000.0; // [-2000, +2000] ppm
            let real_rate = f64::from(rate_hz) * (1.0 + ppm * 1e-6);
            let mono_origin_us: i128 = 700_000_000_000;
            let mut wall_offset_us: i128 = 1_798_131_000_000_000 - mono_origin_us;
            let mut reg =
                SegmentMetaRegistry::new_deferred(false).with_device_and_rate("hw:0,0", rate_hz);

            let mut true_elapsed_s = 0.0f64;
            let mut prev_start_us: Option<i128> = None;
            let mut synced = rng.unit_f64() > 0.3;

            for k in 0..400u64 {
                let roll = rng.unit_f64();
                let mut wall_stepped_back = false;
                let mut gap_occurred = false;
                let mut gap_lost_s = 0.0;

                if roll < 0.03 && k > 0 {
                    // Real wall clock step (forward or backward).
                    let step_s: f64 = match rng.next_u64() % 6 {
                        0 => 0.5,
                        1 => -0.5,
                        2 => 3.0,
                        3 => -3.0,
                        4 => 3600.0,
                        _ => -3600.0,
                    };
                    let step_us = (step_s * 1e6).round() as i128;
                    wall_offset_us += step_us;
                    if step_us < 0 {
                        wall_stepped_back = true;
                    }
                } else if roll < 0.06 && k > 0 {
                    // XRUN gap.
                    gap_occurred = true;
                    gap_lost_s = 0.05 + 4.95 * rng.unit_f64();
                    true_elapsed_s += gap_lost_s;
                } else if roll < 0.08 {
                    // Sync transition.
                    if !synced {
                        let jump_us = ((rng.unit_f64() * 400.0 - 200.0) * 1e6).round() as i128;
                        wall_offset_us += jump_us;
                        if jump_us < 0 {
                            wall_stepped_back = true;
                        }
                    }
                    synced = !synced;
                }

                let jitter_s = delivery_jitter_s(&mut rng);
                let buffered_s = if rng.unit_f64() < 0.05 {
                    15.0 * rng.unit_f64()
                } else if rng.unit_f64() < 0.01 {
                    f64::NAN
                } else {
                    0.0
                };
                let clean_buf_s = if buffered_s.is_finite() {
                    buffered_s
                } else {
                    0.0
                };
                let obs_us = ((true_elapsed_s + jitter_s + clean_buf_s) * 1e6).round() as i128;
                let mono_us = mono_origin_us + obs_us;
                let wall_us = mono_us + wall_offset_us;
                let (ws, wus) = us_to_parts(wall_us);

                let (s, us, _is_synced, reanchor) = reg.resolve_with_clocks(
                    k,
                    10,
                    ws,
                    wus,
                    Some(mono_us),
                    buffered_s,
                    synced,
                    gap_occurred,
                    gap_lost_s,
                );
                assert!(
                    us < 1_000_000,
                    "R9 seed={seed} k={k}: micros out of range: {us}"
                );
                assert!(
                    reg.estimated_ppm().is_finite(),
                    "R9 seed={seed} k={k}: non-finite ppm"
                );
                if let Some(off) = reanchor {
                    assert!(
                        off.is_finite(),
                        "R9 seed={seed} k={k}: non-finite reanchor offset"
                    );
                }

                let start_us = parts_to_us(s, us);
                if let Some(prev) = prev_start_us {
                    if !wall_stepped_back {
                        assert!(
                            start_us >= prev,
                            "R9 seed={seed} k={k}: start went backwards without wall step ({prev} -> {start_us})"
                        );
                    }
                }
                prev_start_us = Some(start_us);

                let seg_frames = if rng.unit_f64() < 0.05 {
                    (1 + (rng.next_u64() % (u64::from(rate_hz) * 15))).max(1)
                } else {
                    u64::from(rate_hz) * 10
                };
                reg.record_closed_frames(k, seg_frames, rate_hz, true);
                true_elapsed_s += seg_frames as f64 / real_rate;
            }
        }

        // Degenerate / adversarial inputs must never panic, divide by zero, or produce NaN.
        let mut edge = SegmentMetaRegistry::new_deferred(false);
        edge.record_closed_frames(0, 0, 0, true);
        let (_, us0, _, r0) = edge.resolve_with_clocks(
            0,
            0,
            1_700_000_000,
            9_999_999,
            Some(1_000_000),
            f64::NAN,
            false,
            false,
            f64::INFINITY,
        );
        assert!(us0 < 1_000_000);
        assert!(r0.is_none());
        let (_, us1, _, r1) = edge.resolve_with_clocks(
            1,
            0,
            1_700_000_010,
            0,
            Some(11_000_000),
            f64::NEG_INFINITY,
            true,
            true,
            f64::NAN,
        );
        assert!(us1 < 1_000_000);
        assert!(edge.estimated_ppm().is_finite());
        assert!(r1.is_none_or(f64::is_finite));
    }

    #[test]
    fn r10_consumer_contiguity_and_gap_bounds_at_plus_minus_178_ppm() {
        for &ppm in &[178.0_f64, -178.0] {
            let stats = simulate_run(ppm, 0.0, 384_000, 10, 8_640, 0x1010_2020_3030_4040);
            for w in stats.starts_us.windows(2) {
                let prev_end_us = w[0] + 10_000_000;
                let diff_s = (w[1] - prev_end_us) as f64 / 1e6;
                // BirdNET CONTIGUITY_TOLERANCE_S = 1.0 s
                assert!(
                    diff_s.abs() <= 1.0,
                    "R10 ppm={ppm}: pair failed BirdNET 1.0 s contiguity (diff={diff_s:+.4} s)"
                );
                // coverage.py GAP_TOLERANCE = 2.0 s
                assert!(
                    diff_s <= 2.0,
                    "R10 ppm={ppm}: pair created a false coverage gap (diff={diff_s:+.4} s)"
                );
            }
        }
    }

    #[test]
    fn r11_logs_rate_estimated_on_settle_and_over_20ppm_shift() {
        let rate_hz = 384_000u32;
        let seg_frames = u64::from(rate_hz) * 10;
        let mono_origin_us: i128 = 800_000_000_000;
        let wall_origin_us: i128 = 1_798_131_000_000_000;
        let mut reg =
            SegmentMetaRegistry::new_deferred(false).with_device_and_rate("hw:2,0", rate_hz);
        let mut rng = Xorshift64::new(0x1111_2222_3333_4444);
        let mut true_elapsed_s = 0.0f64;

        let ((), logs) = logging::capture_thread_logs(|| {
            // 6 hours at constant +178 ppm (2,160 segments): exactly 1 log once settled.
            let rate1 = f64::from(rate_hz) * (1.0 + 178e-6);
            for k in 0..2_160u64 {
                let jitter_s = delivery_jitter_s(&mut rng);
                let obs_us = ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
                let (ws, wus) = us_to_parts(wall_origin_us + obs_us);
                reg.resolve_with_clocks(
                    k,
                    10,
                    ws,
                    wus,
                    Some(mono_origin_us + obs_us),
                    0.0,
                    true,
                    false,
                    0.0,
                );
                reg.record_closed_frames(k, seg_frames, rate_hz, true);
                true_elapsed_s += seg_frames as f64 / rate1;
            }
            assert_eq!(
                reg.rate_estimated_log_count(),
                1,
                "R11 expected exactly 1 clock.rate_estimated log over 6 h constant rate"
            );

            // Shift rate by +35 ppm (to +213 ppm) for 2 hours: must emit 1 additional log (> 20 ppm move).
            let rate2 = f64::from(rate_hz) * (1.0 + 213e-6);
            for k in 2_160..2_880u64 {
                let jitter_s = delivery_jitter_s(&mut rng);
                let obs_us = ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
                let (ws, wus) = us_to_parts(wall_origin_us + obs_us);
                reg.resolve_with_clocks(
                    k,
                    10,
                    ws,
                    wus,
                    Some(mono_origin_us + obs_us),
                    0.0,
                    true,
                    false,
                    0.0,
                );
                reg.record_closed_frames(k, seg_frames, rate_hz, true);
                true_elapsed_s += seg_frames as f64 / rate2;
            }
        });

        let rate_logs: Vec<&serde_json::Value> = logs
            .iter()
            .filter(|e| e["event"] == "clock.rate_estimated")
            .collect();
        assert_eq!(
            rate_logs.len(),
            2,
            "R11 expected 2 clock.rate_estimated logs (settle + >20 ppm shift), got {rate_logs:#?}"
        );
        for entry in &rate_logs {
            assert_eq!(entry["level"], "info");
            assert_eq!(entry["device"], "hw:2,0");
            assert!(entry["ppm"].as_f64().is_some());
            assert!(entry["frames_per_second"].as_f64().is_some());
        }
        let ppm0 = rate_logs[0]["ppm"].as_f64().unwrap();
        let fps0 = rate_logs[0]["frames_per_second"].as_f64().unwrap();
        assert!((ppm0 - 178.0).abs() < 10.0, "R11 first ppm={ppm0}");
        assert!(
            (fps0 - 384_068.352).abs() < 5.0,
            "R11 first frames_per_second={fps0}"
        );
        let ppm1 = rate_logs[1]["ppm"].as_f64().unwrap();
        assert!(
            (ppm1 - ppm0).abs() > 20.0,
            "R11 second log must reflect >20 ppm shift: {ppm0} -> {ppm1}"
        );
    }

    #[test]
    fn d6_extreme_drift_beyond_1000ppm_falls_back_to_wall_drift_reanchor() {
        let rate_hz = 384_000u32;
        let seg_frames = u64::from(rate_hz) * 10;
        let real_rate = f64::from(rate_hz) * (1.0 + 2500e-6); // +2500 ppm, beyond 1000 ppm cap
        let mono_origin_us: i128 = 900_000_000_000;
        let wall_origin_us: i128 = 1_798_131_000_000_000;
        let mut reg =
            SegmentMetaRegistry::new_deferred(false).with_device_and_rate("hw:1,0", rate_hz);
        let mut true_elapsed_s = 0.0f64;

        let ((), logs) = logging::capture_thread_logs(|| {
            for k in 0..400u64 {
                let obs_us = (true_elapsed_s * 1e6).round() as i128;
                let (ws, wus) = us_to_parts(wall_origin_us + obs_us);
                reg.resolve_with_clocks(
                    k,
                    10,
                    ws,
                    wus,
                    Some(mono_origin_us + obs_us),
                    0.0,
                    true,
                    false,
                    0.0,
                );
                reg.record_closed_frames(k, seg_frames, rate_hz, true);
                true_elapsed_s += seg_frames as f64 / real_rate;
            }
        });

        assert!(
            reg.estimated_ppm().abs() <= 1_000.0 + 1e-6,
            "D6 estimator must stay clamped within ±1000 ppm, got {}",
            reg.estimated_ppm()
        );
        let wall_drifts = logs
            .iter()
            .filter(|e| e["event"] == "clock.reanchored" && e["reason"] == "wall_drift")
            .count();
        assert!(
            wall_drifts >= 1,
            "D6 extreme +2500 ppm drift must trigger last-resort wall_drift re-anchor"
        );
    }

    #[test]
    fn f1_late_observation_at_segment_zero_recovers_without_latching() {
        for &seg0_late_s in &[0.20_f64, 0.25, 0.30, 0.40] {
            let rate_hz = 384_000u32;
            let seg_frames = u64::from(rate_hz) * 10;
            let real_rate = f64::from(rate_hz) * (1.0 + 178e-6);
            let mono_origin_us: i128 = 100_000_000_000;
            let wall_origin_us: i128 = 1_798_131_000_000_000;
            let mut reg =
                SegmentMetaRegistry::new_deferred(false).with_device_and_rate("hw:1,0", rate_hz);
            let mut rng = Xorshift64::new(0xF100_0000_0001);
            let mut true_elapsed_s = 0.0f64;
            let mut prev_start_us: Option<i128> = None;
            let mut max_after_10m_ms = 0.0f64;
            let mut max_seam_ms = 0.0f64;

            let ((), logs) = logging::capture_thread_logs(|| {
                for k in 0..17_280u64 {
                    let jitter_s = if k == 0 {
                        seg0_late_s
                    } else {
                        0.045 * rng.unit_f64()
                    };
                    let obs_us = ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
                    let (ws, wus) = us_to_parts(wall_origin_us + obs_us);
                    let (s, us, _, _) = reg.resolve_with_clocks(
                        k,
                        10,
                        ws,
                        wus,
                        Some(mono_origin_us + obs_us),
                        0.0,
                        true,
                        false,
                        0.0,
                    );
                    reg.record_closed_frames(k, seg_frames, rate_hz, true);
                    let stated_us = parts_to_us(s, us);
                    let true_us = wall_origin_us + (true_elapsed_s * 1e6).round() as i128;
                    if true_elapsed_s >= 600.0 {
                        let err_ms = (stated_us - true_us).abs() as f64 / 1_000.0;
                        max_after_10m_ms = max_after_10m_ms.max(err_ms);
                    }
                    if let Some(prev) = prev_start_us {
                        assert!(
                            stated_us > prev,
                            "F1 seg0={seg0_late_s}: non-monotonic at k={k}"
                        );
                        let seam_ms = ((prev + 10_000_000) - stated_us).abs() as f64 / 1_000.0;
                        max_seam_ms = max_seam_ms.max(seam_ms);
                    }
                    prev_start_us = Some(stated_us);
                    true_elapsed_s += seg_frames as f64 / real_rate;
                }
            });

            let wall_drifts = logs
                .iter()
                .filter(|e| e["event"] == "clock.reanchored" && e["reason"] == "wall_drift")
                .count();
            assert_eq!(
                wall_drifts, 0,
                "F1 seg0_late={seg0_late_s}s triggered {wall_drifts} wall_drift re-anchors"
            );
            assert!(
                max_after_10m_ms <= 50.0,
                "F1 seg0_late={seg0_late_s}s max error after 10 min was {max_after_10m_ms:.2} ms > 50 ms"
            );
            assert!(
                max_seam_ms <= 20.0,
                "F1 seg0_late={seg0_late_s}s max seam {max_seam_ms:.2} ms > 20 ms"
            );
            assert!(
                (reg.estimated_ppm() - 178.0).abs() < 15.0,
                "F1 seg0_late={seg0_late_s}s poisoned final rate: {:.2} ppm",
                reg.estimated_ppm()
            );
        }
    }

    #[test]
    fn f1_late_observation_after_xrun_recovers_without_poisoning_rate() {
        for &post_xrun_late_s in &[0.15_f64, 0.30, 0.40] {
            let rate_hz = 384_000u32;
            let seg_frames = u64::from(rate_hz) * 10;
            let real_rate = f64::from(rate_hz) * (1.0 + 178e-6);
            let mono_origin_us: i128 = 200_000_000_000;
            let wall_origin_us: i128 = 1_798_131_000_000_000;
            let mut reg =
                SegmentMetaRegistry::new_deferred(false).with_device_and_rate("hw:1,0", rate_hz);
            let mut rng = Xorshift64::new(0xF100_0000_0002);
            let mut true_elapsed_s = 0.0f64;

            // 4 hours steady drift at +178 ppm.
            for k in 0..1_440u64 {
                let jitter_s = 0.025 * rng.unit_f64();
                let obs_us = ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
                let (ws, wus) = us_to_parts(wall_origin_us + obs_us);
                reg.resolve_with_clocks(
                    k,
                    10,
                    ws,
                    wus,
                    Some(mono_origin_us + obs_us),
                    0.0,
                    true,
                    false,
                    0.0,
                );
                reg.record_closed_frames(k, seg_frames, rate_hz, true);
                true_elapsed_s += seg_frames as f64 / real_rate;
            }
            let ppm_before = reg.estimated_ppm();
            let rate_logs_before = reg.rate_estimated_log_count();

            // XRUN loses 0.5 s AND the very first post-XRUN observation arrives late.
            true_elapsed_s += 0.5;
            let ((), logs) = logging::capture_thread_logs(|| {
                for k in 1_440..2_160u64 {
                    let is_gap = k == 1_440;
                    let jitter_s = if is_gap {
                        post_xrun_late_s
                    } else {
                        0.025 * rng.unit_f64()
                    };
                    let obs_us = ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
                    let (ws, wus) = us_to_parts(wall_origin_us + obs_us);
                    let (s, us, _, _) = reg.resolve_with_clocks(
                        k,
                        10,
                        ws,
                        wus,
                        Some(mono_origin_us + obs_us),
                        0.0,
                        true,
                        is_gap,
                        if is_gap { 0.5 } else { 0.0 },
                    );
                    reg.record_closed_frames(k, seg_frames, rate_hz, true);

                    let ppm_now = reg.estimated_ppm();
                    assert!(
                        (ppm_now - ppm_before).abs() < 5.0,
                        "F1 post_xrun_late={post_xrun_late_s}s seg {k}: rate moved by {:.2} ppm ({ppm_before:.2} -> {ppm_now:.2})",
                        (ppm_now - ppm_before).abs()
                    );
                    if k >= 1_440 + 45 {
                        let stated_us = parts_to_us(s, us);
                        let true_us = wall_origin_us + (true_elapsed_s * 1e6).round() as i128;
                        let err_ms = (stated_us - true_us).abs() as f64 / 1_000.0;
                        assert!(
                            err_ms <= 50.0,
                            "F1 post_xrun_late={post_xrun_late_s}s seg {k} did not recover within 45 segs: err={err_ms:.2} ms"
                        );
                    }
                    true_elapsed_s += seg_frames as f64 / real_rate;
                }
            });

            let wall_drifts = logs
                .iter()
                .filter(|e| e["event"] == "clock.reanchored" && e["reason"] == "wall_drift")
                .count();
            assert_eq!(
                wall_drifts, 0,
                "F1 post_xrun_late={post_xrun_late_s}s triggered {wall_drifts} wall_drift"
            );
            assert_eq!(
                reg.rate_estimated_log_count(),
                rate_logs_before,
                "F1 post_xrun_late={post_xrun_late_s}s emitted spurious clock.rate_estimated logs"
            );
        }
    }

    #[test]
    fn f2_persistent_monotonic_clock_slew_recovers_without_poisoning_rate() {
        for &slew_s in &[0.30_f64, -0.30, 0.12] {
            let rate_hz = 384_000u32;
            let seg_frames = u64::from(rate_hz) * 10;
            let real_rate = f64::from(rate_hz) * (1.0 + 178e-6);
            let mono_origin_us: i128 = 300_000_000_000;
            let wall_origin_us: i128 = 1_798_131_000_000_000;
            let mut reg =
                SegmentMetaRegistry::new_deferred(false).with_device_and_rate("hw:1,0", rate_hz);
            let mut rng = Xorshift64::new(0xF200_0000_0001);
            let mut true_elapsed_s = 0.0f64;

            // 4 hours steady tracking at +178 ppm.
            for k in 0..1_440u64 {
                let jitter_s = 0.025 * rng.unit_f64();
                let obs_us = ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
                let (ws, wus) = us_to_parts(wall_origin_us + obs_us);
                reg.resolve_with_clocks(
                    k,
                    10,
                    ws,
                    wus,
                    Some(mono_origin_us + obs_us),
                    0.0,
                    true,
                    false,
                    0.0,
                );
                reg.record_closed_frames(k, seg_frames, rate_hz, true);
                true_elapsed_s += seg_frames as f64 / real_rate;
            }
            let ppm_before = reg.estimated_ppm();

            // Slew both CLOCK_MONOTONIC and CLOCK_REALTIME together over 6 segments (60 s)
            // so `wall - mono` offset does not change, then run 180 more segments.
            let mut slew_accum_s = 0.0f64;
            let ((), logs) = logging::capture_thread_logs(|| {
                for k in 1_440..1_620u64 {
                    if k < 1_446 {
                        slew_accum_s += slew_s / 6.0;
                    }
                    let jitter_s = 0.025 * rng.unit_f64();
                    let obs_us = ((true_elapsed_s + slew_accum_s + jitter_s) * 1e6).round() as i128;
                    let (ws, wus) = us_to_parts(wall_origin_us + obs_us);
                    let (s, us, _, _) = reg.resolve_with_clocks(
                        k,
                        10,
                        ws,
                        wus,
                        Some(mono_origin_us + obs_us),
                        0.0,
                        true,
                        false,
                        0.0,
                    );
                    reg.record_closed_frames(k, seg_frames, rate_hz, true);

                    let ppm_now = reg.estimated_ppm();
                    assert!(
                        (ppm_now - ppm_before).abs() < 5.0,
                        "F2 slew={slew_s:+}s seg {k}: rate moved by {:.2} ppm ({ppm_before:.2} -> {ppm_now:.2})",
                        (ppm_now - ppm_before).abs()
                    );
                    if k >= 1_446 + 50 {
                        let stated_us = parts_to_us(s, us);
                        let expected_us = wall_origin_us
                            + ((true_elapsed_s + slew_accum_s) * 1e6).round() as i128;
                        let err_ms = (stated_us - expected_us).abs() as f64 / 1_000.0;
                        assert!(
                            err_ms <= 50.0,
                            "F2 slew={slew_s:+}s seg {k}: did not converge within 50 ms (err={err_ms:.2} ms)"
                        );
                    }
                    true_elapsed_s += seg_frames as f64 / real_rate;
                }
            });

            let wall_drifts = logs
                .iter()
                .filter(|e| e["event"] == "clock.reanchored" && e["reason"] == "wall_drift")
                .count();
            assert_eq!(wall_drifts, 0, "F2 slew={slew_s:+}s triggered wall_drift");
        }
    }

    #[test]
    fn f3_tracks_rates_across_30s_60s_120s_300s_segments() {
        for &seg_dur_s in &[30u32, 60, 120, 300] {
            for &ppm in &[178.0_f64, -178.0, 500.0, -500.0] {
                let rate_hz = 48_000u32;
                let seg_frames = u64::from(rate_hz) * u64::from(seg_dur_s);
                let real_rate = f64::from(rate_hz) * (1.0 + ppm * 1e-6);
                let segments = (2 * 86_400) / u64::from(seg_dur_s);
                let settle_s = f64::from(seg_dur_s * 10).max(600.0);
                // Scaled paper-seam bound: 2 ms per second of segment length (matches Indexer).
                let seam_limit_ms = (2.0 * f64::from(seg_dur_s)).max(20.0);

                let mono_origin_us: i128 = 400_000_000_000;
                let wall_origin_us: i128 = 1_798_131_000_000_000;
                let mut reg = SegmentMetaRegistry::new_deferred(false)
                    .with_device_and_rate("hw:1,0", rate_hz);
                let mut rng = Xorshift64::new(0xF300_0000_0000 ^ u64::from(seg_dur_s));
                let mut true_elapsed_s = 0.0f64;
                let mut prev_start_us: Option<i128> = None;
                let mut max_after_settle_ms = 0.0f64;
                let mut max_seam_ms = 0.0f64;

                let ((), logs) = logging::capture_thread_logs(|| {
                    for k in 0..segments {
                        let jitter_s = delivery_jitter_s(&mut rng);
                        let obs_us = ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
                        let (ws, wus) = us_to_parts(wall_origin_us + obs_us);
                        let (s, us, _, _) = reg.resolve_with_clocks(
                            k,
                            seg_dur_s,
                            ws,
                            wus,
                            Some(mono_origin_us + obs_us),
                            0.0,
                            true,
                            false,
                            0.0,
                        );
                        reg.record_closed_frames(k, seg_frames, rate_hz, true);
                        let stated_us = parts_to_us(s, us);
                        let true_us = wall_origin_us + (true_elapsed_s * 1e6).round() as i128;
                        if true_elapsed_s >= settle_s {
                            let err_ms = (stated_us - true_us).abs() as f64 / 1_000.0;
                            max_after_settle_ms = max_after_settle_ms.max(err_ms);
                        }
                        if let Some(prev) = prev_start_us {
                            assert!(
                                stated_us > prev,
                                "F3 seg={seg_dur_s}s ppm={ppm}: non-monotonic"
                            );
                            let nom_us = i128::from(seg_dur_s) * 1_000_000;
                            let seam_ms = ((prev + nom_us) - stated_us).abs() as f64 / 1_000.0;
                            max_seam_ms = max_seam_ms.max(seam_ms);
                        }
                        prev_start_us = Some(stated_us);
                        true_elapsed_s += seg_frames as f64 / real_rate;
                    }
                });

                let wall_drifts = logs
                    .iter()
                    .filter(|e| e["event"] == "clock.reanchored" && e["reason"] == "wall_drift")
                    .count();
                assert_eq!(
                    wall_drifts, 0,
                    "F3 seg={seg_dur_s}s ppm={ppm}: unexpected {wall_drifts} wall_drift re-anchors"
                );
                assert!(
                    max_after_settle_ms <= 50.0,
                    "F3 seg={seg_dur_s}s ppm={ppm}: max err after settle {max_after_settle_ms:.2} ms > 50 ms"
                );
                assert!(
                    max_seam_ms <= seam_limit_ms,
                    "F3 seg={seg_dur_s}s ppm={ppm}: max seam {max_seam_ms:.2} ms > {seam_limit_ms:.1} ms"
                );
                assert!(
                    (reg.estimated_ppm() - ppm).abs() < 15.0,
                    "F3 seg={seg_dur_s}s ppm={ppm}: estimated {:.2} ppm",
                    reg.estimated_ppm()
                );
            }
        }
    }

    #[test]
    fn f5_microsecond_offset_jitter_keeps_monotonic_guard_active() {
        // Real CLOCK_REALTIME vs CLOCK_MONOTONIC reads jitter by a few microseconds;
        // a tiny negative offset jitter (-3 us) must NOT disable the monotonic guard
        // when a gap re-anchor lands slightly earlier than the previous segment's start.
        let mono_origin_us: i128 = 500_000_000_000;
        let base_offset_us: i128 = 1_798_131_000_000_000 - mono_origin_us;
        let mut reg =
            SegmentMetaRegistry::new_deferred(false).with_device_and_rate("hw:1,0", 48_000);

        // Segment 0 opens at mono=0, offset=base_offset_us (with 45 ms late delivery).
        let (ws0, wus0) = us_to_parts(mono_origin_us + 45_000 + base_offset_us);
        let (s0, us0, _, _) = reg.resolve_with_clocks(
            0,
            10,
            ws0,
            wus0,
            Some(mono_origin_us + 45_000),
            0.0,
            true,
            false,
            0.0,
        );
        let start0 = parts_to_us(s0, us0);
        // Short segment (10 ms) cut by a tiny gap (5 ms), and segment 1 arrives with 0 ms jitter
        // plus -3 us wall-mono read jitter: raw cap_mono (15 ms) < prev_est_mono (45 ms)!
        reg.record_closed_frames(0, 480, 48_000, true);
        let mono1 = mono_origin_us + 15_000;
        let wall1 = mono1 + base_offset_us - 3; // -3 us read jitter, NOT a wall-clock step
        let (ws1, wus1) = us_to_parts(wall1);
        let (s1, us1, _, _) =
            reg.resolve_with_clocks(1, 10, ws1, wus1, Some(mono1), 0.0, true, true, 0.005);
        let start1 = parts_to_us(s1, us1);
        assert!(
            start1 > start0,
            "F5 microsecond offset jitter (-3 us) must not allow start to go backwards ({start0} -> {start1})"
        );
    }

    #[test]
    fn f2_r3_rate_estimated_first_log_is_settled_across_seeds_and_long_segments() {
        // Review 3 Finding 2: on a constant-rate device, the first clock.rate_estimated log
        // must already be settled (< 10 ppm error) and must not emit spurious extra logs
        // across many seeds or on 300 s segments.
        for &(ppm, seeds) in &[(178.0_f64, 50u64), (500.0, 20), (-500.0, 20)] {
            let rate_hz = 384_000u32;
            let seg_frames = u64::from(rate_hz) * 10;
            let real_rate = f64::from(rate_hz) * (1.0 + ppm * 1e-6);
            let mono_origin_us: i128 = 800_000_000_000;
            let wall_origin_us: i128 = 1_798_131_000_000_000;
            for seed in 0..seeds {
                let mut reg = SegmentMetaRegistry::new_deferred(false)
                    .with_device_and_rate("hw:2,0", rate_hz);
                let mut rng = Xorshift64::new(0x3002_0000_0001 ^ (seed << 16) ^ ppm.to_bits());
                let mut true_elapsed_s = 0.0f64;
                let ((), logs) = logging::capture_thread_logs(|| {
                    for k in 0..2_160u64 {
                        let jitter_s = delivery_jitter_s(&mut rng);
                        let obs_us = ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
                        let (ws, wus) = us_to_parts(wall_origin_us + obs_us);
                        reg.resolve_with_clocks(
                            k,
                            10,
                            ws,
                            wus,
                            Some(mono_origin_us + obs_us),
                            0.0,
                            true,
                            false,
                            0.0,
                        );
                        reg.record_closed_frames(k, seg_frames, rate_hz, true);
                        true_elapsed_s += seg_frames as f64 / real_rate;
                    }
                });
                let rate_logs: Vec<f64> = logs
                    .iter()
                    .filter(|e| e["event"] == "clock.rate_estimated")
                    .map(|e| e["ppm"].as_f64().unwrap())
                    .collect();
                assert_eq!(
                    rate_logs.len(),
                    1,
                    "F2-R3 ppm={ppm} seed={seed}: expected exactly 1 log in 6 h, got {rate_logs:?}"
                );
                assert!(
                    (rate_logs[0] - ppm).abs() < 10.0,
                    "F2-R3 ppm={ppm} seed={seed}: first logged ppm {} is >= 10 ppm from true {ppm}",
                    rate_logs[0]
                );
            }
        }

        // 300 s segments over 2 full days at constant +178 ppm: must emit exactly 1 settled log.
        let rate_hz = 48_000u32;
        let seg_dur_s = 300u32;
        let seg_frames = u64::from(rate_hz) * u64::from(seg_dur_s);
        let real_rate = f64::from(rate_hz) * (1.0 + 178e-6);
        let mono_origin_us: i128 = 800_000_000_000;
        let wall_origin_us: i128 = 1_798_131_000_000_000;
        for seed in 0..10u64 {
            let mut reg =
                SegmentMetaRegistry::new_deferred(false).with_device_and_rate("hw:2,0", rate_hz);
            let mut rng = Xorshift64::new(0x3002_0300_0001 ^ seed);
            let mut true_elapsed_s = 0.0f64;
            let ((), logs) = logging::capture_thread_logs(|| {
                for k in 0..576u64 {
                    let jitter_s = delivery_jitter_s(&mut rng);
                    let obs_us = ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
                    let (ws, wus) = us_to_parts(wall_origin_us + obs_us);
                    reg.resolve_with_clocks(
                        k,
                        seg_dur_s,
                        ws,
                        wus,
                        Some(mono_origin_us + obs_us),
                        0.0,
                        true,
                        false,
                        0.0,
                    );
                    reg.record_closed_frames(k, seg_frames, rate_hz, true);
                    true_elapsed_s += seg_frames as f64 / real_rate;
                }
            });
            let rate_logs: Vec<f64> = logs
                .iter()
                .filter(|e| e["event"] == "clock.rate_estimated")
                .map(|e| e["ppm"].as_f64().unwrap())
                .collect();
            assert_eq!(
                rate_logs.len(),
                1,
                "F2-R3 seg=300s seed={seed}: expected exactly 1 log in 2 days, got {rate_logs:?}"
            );
            assert!(
                (rate_logs[0] - 178.0).abs() < 10.0,
                "F2-R3 seg=300s seed={seed}: first logged ppm {} is >= 10 ppm from 178",
                rate_logs[0]
            );
        }
    }

    struct XrunSim {
        /// `ppm` of every `clock.rate_estimated` line, in order.
        rate_logs: Vec<f64>,
        /// Per segment: |stated − true start| in ms and |estimated − true rate| in ppm.
        errors: Vec<(f64, f64)>,
    }

    /// 10 s segments of a constant-rate microphone that loses 0.5 s before every segment
    /// `is_xrun` names; ordinary 0..45 ms delivery at those segments.
    fn simulate_with_xruns(
        ppm: f64,
        segments: u64,
        seed: u64,
        is_xrun: impl Fn(u64) -> bool,
    ) -> XrunSim {
        const LOST_S: f64 = 0.5;
        let rate_hz = 384_000u32;
        let seg_frames = u64::from(rate_hz) * 10;
        let real_rate = f64::from(rate_hz) * (1.0 + ppm * 1e-6);
        let mono_origin_us: i128 = 800_000_000_000;
        let wall_origin_us: i128 = 1_798_131_000_000_000;
        let mut reg =
            SegmentMetaRegistry::new_deferred(false).with_device_and_rate("hw:2,0", rate_hz);
        let mut rng = Xorshift64::new(seed.wrapping_mul(0x9E37_79B9_7F4A_7C15) ^ 0x4001);
        let mut true_elapsed_s = 0.0f64;
        let mut errors = Vec::with_capacity(segments as usize);
        let ((), logs) = logging::capture_thread_logs(|| {
            for k in 0..segments {
                let gap = is_xrun(k);
                let jitter_s = if gap {
                    true_elapsed_s += LOST_S;
                    0.045 * rng.unit_f64()
                } else {
                    delivery_jitter_s(&mut rng)
                };
                let obs_us = ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
                let (ws, wus) = us_to_parts(wall_origin_us + obs_us);
                let (s, us, _, _) = reg.resolve_with_clocks(
                    k,
                    10,
                    ws,
                    wus,
                    Some(mono_origin_us + obs_us),
                    0.0,
                    true,
                    gap,
                    if gap { LOST_S } else { 0.0 },
                );
                reg.record_closed_frames(k, seg_frames, rate_hz, true);
                let true_us = wall_origin_us + (true_elapsed_s * 1e6).round() as i128;
                errors.push((
                    (parts_to_us(s, us) - true_us).abs() as f64 / 1_000.0,
                    (reg.estimated_ppm() - ppm).abs(),
                ));
                true_elapsed_s += seg_frames as f64 / real_rate;
            }
        });
        XrunSim {
            rate_logs: logs
                .iter()
                .filter(|e| e["event"] == "clock.rate_estimated")
                .map(|e| e["ppm"].as_f64().unwrap())
                .collect(),
            errors,
        }
    }

    #[test]
    fn f1_r4_xrun_before_the_rate_settled_still_logs_one_settled_rate() {
        // Review 4 Finding 1: one xrun at minute 1..29 of a run, before the estimator has
        // settled, must neither falsify the first clock.rate_estimated line nor cause a second.
        for &xrun_at in &[6u64, 30, 60, 90, 120, 150] {
            for &ppm in &[178.0_f64, -500.0] {
                for seed in 1..=100u64 {
                    let sim = simulate_with_xruns(ppm, 1_080, seed, |k| k == xrun_at);
                    assert_eq!(
                        sim.rate_logs.len(),
                        1,
                        "xrun at {xrun_at}, ppm={ppm}, seed={seed}: {:?}",
                        sim.rate_logs
                    );
                    assert!(
                        (sim.rate_logs[0] - ppm).abs() < 10.0,
                        "xrun at {xrun_at}, ppm={ppm}, seed={seed}: logged {} ppm",
                        sim.rate_logs[0]
                    );
                }
            }
        }
    }

    #[test]
    fn f1_r4_rough_start_recovers_within_10m_of_the_last_xrun() {
        // Review 4 Finding 1: xruns throughout the first 20 or 60 minutes. From 10 minutes
        // after the last one every start is within 50 ms, and an hour later the rate is right.
        for &(every, storm_segments) in &[(4u64, 60u64), (9, 120), (20, 360)] {
            for &ppm in &[178.0_f64, -500.0] {
                for seed in 1..=60u64 {
                    let sim = simulate_with_xruns(ppm, storm_segments + 720, seed, |k| {
                        k > 0 && k < storm_segments && k % every == 0
                    });
                    let recovered = storm_segments as usize + 60;
                    let worst_ms = sim.errors[recovered..]
                        .iter()
                        .fold(0.0_f64, |worst, e| worst.max(e.0));
                    assert!(
                        worst_ms <= 50.0,
                        "xrun every {every}, ppm={ppm}, seed={seed}: start {worst_ms} ms off"
                    );
                    let worst_ppm = sim.errors[storm_segments as usize + 360..]
                        .iter()
                        .fold(0.0_f64, |worst, e| worst.max(e.1));
                    assert!(
                        worst_ppm <= 10.0,
                        "xrun every {every}, ppm={ppm}, seed={seed}: rate {worst_ppm} ppm off"
                    );
                }
            }
        }
    }

    #[test]
    fn f1_r4_xrun_after_the_rate_settled_keeps_the_learned_rate() {
        // The other half of the rule: once settled, an xrun does not start the learning over.
        for &ppm in &[178.0_f64, -500.0] {
            for seed in 1..=100u64 {
                let sim = simulate_with_xruns(ppm, 1_800, seed, |k| k >= 1_440 && k % 9 == 0);
                let worst_ppm = sim.errors[1_440..]
                    .iter()
                    .fold(0.0_f64, |worst, e| worst.max(e.1));
                assert!(
                    worst_ppm <= 12.0,
                    "ppm={ppm}, seed={seed}: rate {worst_ppm} ppm off after a settled xrun"
                );
            }
        }
    }

    #[test]
    fn f3_r3_late_segment_zero_up_to_half_second_converges_within_10m_at_500ppm() {
        // Review 3 Finding 3: segment 0 observed up to 0.50 s late at ±500 ppm must still
        // converge within 50 ms by 10 minutes with seams <= 20 ms and zero wall_drift.
        for &ppm in &[500.0_f64, -500.0] {
            for &seg0_late_s in &[0.30_f64, 0.40, 0.475, 0.50] {
                let rate_hz = 384_000u32;
                let seg_frames = u64::from(rate_hz) * 10;
                let real_rate = f64::from(rate_hz) * (1.0 + ppm * 1e-6);
                let mono_origin_us: i128 = 100_000_000_000;
                let wall_origin_us: i128 = 1_798_131_000_000_000;
                let mut reg = SegmentMetaRegistry::new_deferred(false)
                    .with_device_and_rate("hw:1,0", rate_hz);
                let mut rng = Xorshift64::new(0x3003_0000_0001 ^ ppm.to_bits());
                let mut true_elapsed_s = 0.0f64;
                let mut prev_start_us: Option<i128> = None;
                let mut max_after_10m_ms = 0.0f64;
                let mut max_seam_ms = 0.0f64;

                let ((), logs) = logging::capture_thread_logs(|| {
                    for k in 0..2_160u64 {
                        let jitter_s = if k == 0 {
                            seg0_late_s
                        } else {
                            0.025 * rng.unit_f64()
                        };
                        let obs_us = ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
                        let (ws, wus) = us_to_parts(wall_origin_us + obs_us);
                        let (s, us, _, _) = reg.resolve_with_clocks(
                            k,
                            10,
                            ws,
                            wus,
                            Some(mono_origin_us + obs_us),
                            0.0,
                            true,
                            false,
                            0.0,
                        );
                        reg.record_closed_frames(k, seg_frames, rate_hz, true);
                        let stated_us = parts_to_us(s, us);
                        let true_us = wall_origin_us + (true_elapsed_s * 1e6).round() as i128;
                        if true_elapsed_s >= 600.0 {
                            let err_ms = (stated_us - true_us).abs() as f64 / 1_000.0;
                            max_after_10m_ms = max_after_10m_ms.max(err_ms);
                        }
                        if let Some(prev) = prev_start_us {
                            assert!(stated_us > prev);
                            let seam_ms = ((prev + 10_000_000) - stated_us).abs() as f64 / 1_000.0;
                            max_seam_ms = max_seam_ms.max(seam_ms);
                        }
                        prev_start_us = Some(stated_us);
                        true_elapsed_s += seg_frames as f64 / real_rate;
                    }
                });

                let wall_drifts = logs
                    .iter()
                    .filter(|e| e["event"] == "clock.reanchored" && e["reason"] == "wall_drift")
                    .count();
                assert_eq!(
                    wall_drifts, 0,
                    "F3-R3 ppm={ppm} seg0_late={seg0_late_s}s triggered {wall_drifts} wall_drift"
                );
                assert!(
                    max_after_10m_ms <= 50.0,
                    "F3-R3 ppm={ppm} seg0_late={seg0_late_s}s max error after 10 min was {max_after_10m_ms:.2} ms > 50 ms"
                );
                assert!(
                    max_seam_ms <= 20.0,
                    "F3-R3 ppm={ppm} seg0_late={seg0_late_s}s max seam was {max_seam_ms:.2} ms > 20 ms"
                );
                assert!(
                    (reg.estimated_ppm() - ppm).abs() < 15.0,
                    "F3-R3 ppm={ppm} seg0_late={seg0_late_s}s estimated {:.2} ppm",
                    reg.estimated_ppm()
                );
            }
        }
    }
}
