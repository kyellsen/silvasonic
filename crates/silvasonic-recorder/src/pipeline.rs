//! Dual-stream sample-accurate segment writer and capture-to-disk pipeline.

use std::collections::{HashMap, VecDeque};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use serde_json::json;

use crate::capture::{run_capture_with_xruns, shift_s32_to_s24, CaptureCounters, InjectedXrun};
use crate::clock::{format_rfc3339, is_clock_synced, now_utc_parts};
use crate::config::{OutputFormat, RecorderConfig, SampleFormat, PROCESSED_SAMPLE_RATE_HZ};
use crate::dsp::{select_channels, ProcessedDsp};
use crate::durable::{build_segment_filename, generate_run_id, set_target_xattr, DurableMover};
use crate::ffi_flac::FlacEncoder;
use crate::health::{sd_notify, sd_watchdog_ping_interval, HealthState};
use crate::logging;
use crate::ring::{create_sample_ring_with_stride, GapEvent, GapKind, SampleConsumer};
use crate::stats::RecordingStats;
use crate::wav::WavWriter;

/// Wall-clock vs sample-counter drift threshold (seconds) above which real-time
/// segment timestamps re-anchor to the capture wall clock (covers NTP steps,
/// ALSA XRUNs, and long-term USB crystal drift while ignoring write stalls
/// compensated by `buffered_s`).
const REANCHOR_DRIFT_THRESHOLD_S: i64 = 2;

/// Shared per-sequence segment metadata registry ensuring `raw` and `processed`
/// streams always receive identical microsecond-precision timestamps and
/// `_unsynced` flags, anchoring lazily when the first audio frames arrive (C-6)
/// and re-anchoring on NTP sync transitions, XRUN/overrun gaps, or wall drift
/// `>= REANCHOR_DRIFT_THRESHOLD_S` (2 s).
pub struct SegmentMetaRegistry {
    anchor: Option<(i64, u32)>,
    anchor_seq: u64,
    last_synced: bool,
    fast_mock: bool,
    by_seq: HashMap<u64, (i64, u32, bool)>,
}

impl SegmentMetaRegistry {
    pub fn new(anchor_unix_secs: i64, initial_synced: bool, fast_mock: bool) -> Self {
        Self {
            anchor: Some((anchor_unix_secs, 0)),
            anchor_seq: 0,
            last_synced: initial_synced,
            fast_mock,
            by_seq: HashMap::new(),
        }
    }

    /// Create a registry whose first anchor is deferred until the first audio
    /// frames arrive at the writer (`wall_now - buffered_s`, C-6).
    pub fn new_deferred(fast_mock: bool) -> Self {
        Self {
            anchor: None,
            anchor_seq: 0,
            last_synced: false,
            fast_mock,
            by_seq: HashMap::new(),
        }
    }

    /// Resolve `(start_unix_secs, start_micros, clock_synced)` for `seq`.
    ///
    /// - Returns the cached value if the sibling stream already opened `seq`.
    /// - When deferred (`anchor == None`), anchors cleanly to `wall_now - buffered_s`
    ///   at first-frame arrival without logging a bogus drift re-anchor.
    /// - Re-anchors to `wall_now - buffered_s` on `false -> true` NTP sync
    ///   transition so synced filenames never inherit stale pre-NTP boot times.
    /// - In real-time mode (`!fast_mock`), re-anchors after an XRUN/ring-drop gap
    ///   or when capture-time drift reaches `REANCHOR_DRIFT_THRESHOLD_S` (2 s).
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
        if let Some(&cached) = self.by_seq.get(&seq) {
            return cached;
        }

        let wall_us =
            i128::from(wall_now_secs) * 1_000_000 + i128::from(wall_now_micros.min(999_999));
        let buf_us = (buffered_s.max(0.0) * 1_000_000.0).round() as i128;
        let cap_us = wall_us - buf_us;
        let cap_secs = cap_us.div_euclid(1_000_000) as i64;
        let cap_micros = cap_us.rem_euclid(1_000_000) as u32;

        let (seg_secs, seg_micros) = match self.anchor {
            None => {
                self.anchor = Some((cap_secs, cap_micros));
                self.anchor_seq = seq;
                (cap_secs, cap_micros)
            }
            Some((anchor_secs, anchor_micros)) => {
                let nominal_secs = anchor_secs
                    + (seq as i64 - self.anchor_seq as i64) * i64::from(segment_duration_s);
                let nominal_us = i128::from(nominal_secs) * 1_000_000 + i128::from(anchor_micros);
                let drift_us = cap_us - nominal_us;

                let ntp_just_synced = !self.last_synced && clock_synced;
                let drift_exceeded = !self.fast_mock
                    && drift_us.abs() >= i128::from(REANCHOR_DRIFT_THRESHOLD_S) * 1_000_000;
                let gap_reanchor = !self.fast_mock && gap_occurred;

                if ntp_just_synced || gap_reanchor || drift_exceeded {
                    let reason = if ntp_just_synced {
                        "ntp_synced"
                    } else if gap_reanchor {
                        "audio_gap"
                    } else {
                        "wall_drift"
                    };
                    let drift_s = ((drift_us as f64 / 1_000_000.0) * 1000.0).round() / 1000.0;
                    logging::info(
                        "clock.reanchored",
                        &[
                            ("reason", json!(reason)),
                            ("seq", json!(seq)),
                            ("nominal_unix_s", json!(nominal_secs)),
                            ("reanchored_unix_s", json!(cap_secs)),
                            ("drift_s", json!(drift_s)),
                        ],
                    );
                    self.anchor = Some((cap_secs, cap_micros));
                    self.anchor_seq = seq;
                    (cap_secs, cap_micros)
                } else {
                    (nominal_secs, anchor_micros)
                }
            }
        };

        self.last_synced = clock_synced;
        self.by_seq
            .insert(seq, (seg_secs, seg_micros, clock_synced));
        if self.by_seq.len() > 64 {
            let cutoff = seq.saturating_sub(16);
            self.by_seq.retain(|&k, _| k >= cutoff);
        }
        (seg_secs, seg_micros, clock_synced)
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
}

/// Error returned by the writer thread carrying the originating stream when known,
/// so `run_pipeline_once` emits `pipeline.writer_failed` exactly once (rev3-F5).
#[derive(Debug)]
struct WriterError {
    stream: Option<&'static str>,
    message: String,
}

impl WriterError {
    fn stream(stream: &'static str, message: String) -> Self {
        Self {
            stream: Some(stream),
            message,
        }
    }

    fn general(message: String) -> Self {
        Self {
            stream: None,
            message,
        }
    }
}

/// Fault target for [`run_pipeline_once_with_fault`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PipelineFault {
    pub stream: &'static str,
    pub kind: WriterFaultKind,
}

struct ThreadExitState {
    cap_done: bool,
    writer_done: bool,
}

#[derive(Default)]
struct LastPromoTracker {
    raw_ms: AtomicU64,
    processed_ms: AtomicU64,
    any_ms: AtomicU64,
}

impl LastPromoTracker {
    fn record(&self, stream: &str, elapsed_ms: u64) {
        self.any_ms.store(elapsed_ms, Ordering::Relaxed);
        match stream {
            "raw" => self.raw_ms.store(elapsed_ms, Ordering::Relaxed),
            "processed" => self.processed_ms.store(elapsed_ms, Ordering::Relaxed),
            _ => {}
        }
    }

    fn oldest_enabled_ms(&self, raw_enabled: bool, processed_enabled: bool) -> u64 {
        match (raw_enabled, processed_enabled) {
            (true, true) => self
                .raw_ms
                .load(Ordering::Relaxed)
                .min(self.processed_ms.load(Ordering::Relaxed)),
            (true, false) => self.raw_ms.load(Ordering::Relaxed),
            (false, true) => self.processed_ms.load(Ordering::Relaxed),
            (false, false) => self.any_ms.load(Ordering::Relaxed),
        }
    }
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
    target_frames: u64,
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
    buffer_dir: PathBuf,
    data_dir: PathBuf,
    seq: u64,
    open: Option<OpenSegment>,
    registry: Arc<Mutex<SegmentMetaRegistry>>,
    mover: DurableMover,
    inject_write_delay_ms: u64,
    delay_injected: bool,
    injected_fault: Option<WriterFaultKind>,
    s24_scratch: Vec<i32>,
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
        workspace: &std::path::Path,
        registry: Arc<Mutex<SegmentMetaRegistry>>,
        inject_write_delay_ms: u64,
        injected_fault: Option<WriterFaultKind>,
    ) -> Self {
        Self {
            stream_name,
            sample_rate_hz,
            channels,
            sample_format,
            output_format,
            flac_level,
            segment_duration_s,
            run_id,
            buffer_dir: workspace.join(".buffer").join(stream_name),
            data_dir: workspace.join("data").join(stream_name),
            seq: 0,
            open: None,
            registry,
            mover: DurableMover::new(stream_name),
            inject_write_delay_ms,
            delay_injected: false,
            injected_fault,
            s24_scratch: Vec::new(),
        }
    }

    fn open_next(&mut self, buffered_s: f64, gap_occurred: bool) -> Result<(), WriterError> {
        let (wall_now_secs, wall_now_micros) = now_utc_parts();
        let clock_synced = is_clock_synced();
        let (seg_start_secs, seg_start_micros, synced) = {
            let mut reg = self.registry.lock().unwrap_or_else(|e| e.into_inner());
            reg.resolve_precise(
                self.seq,
                self.segment_duration_s,
                wall_now_secs,
                wall_now_micros,
                buffered_s,
                clock_synced,
                gap_occurred,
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
        let part_path = self
            .buffer_dir
            .join(format!("{}_{:08}.part.{ext}", self.run_id, self.seq));
        let target_frames = u64::from(self.sample_rate_hz) * u64::from(self.segment_duration_s);

        let encoder = match self.output_format {
            OutputFormat::Flac => {
                let seq_str = self.seq.to_string();
                let started_str = format_rfc3339(seg_start_secs, seg_start_micros);
                let synced_str = if synced { "true" } else { "false" };
                let recorder_tag = format!("silvasonic-recorder/{}", env!("CARGO_PKG_VERSION"));
                let tags = [
                    ("SILVASONIC_RECORDER", recorder_tag.as_str()),
                    ("SILVASONIC_STREAM", self.stream_name),
                    ("SILVASONIC_RUN_ID", self.run_id.as_str()),
                    ("SILVASONIC_SEQ", seq_str.as_str()),
                    ("SILVASONIC_STARTED_AT", started_str.as_str()),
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

        self.open = Some(OpenSegment {
            encoder,
            part_path,
            final_name,
            target_frames,
        });
        Ok(())
    }

    /// Write interleaved samples, splitting at exact `target_frames` boundaries.
    /// Returns number of segments promoted during this call.
    #[allow(clippy::too_many_arguments)]
    fn write_samples(
        &mut self,
        samples: &[i32],
        buffered_s_fn: &impl Fn() -> f64,
        gap_occurred: &mut bool,
        stats: &RecordingStats,
        health: &HealthState,
        last_promo: &LastPromoTracker,
        epoch: Instant,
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
                // Standard FLAC caps at 24-bit; down-shift full 32-bit PCM only for FLAC
                // while WAV output preserves all 32 bits unchanged.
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
            offset_frames += take_frames;

            if seg.encoder.frames_written() >= seg.target_frames {
                self.close_and_promote(CloseReason::FullSegment, stats, health, last_promo, epoch)?;
                promoted += 1;
            }
        }
        Ok(promoted)
    }

    fn close_and_promote(
        &mut self,
        reason: CloseReason,
        stats: &RecordingStats,
        health: &HealthState,
        last_promo: &LastPromoTracker,
        epoch: Instant,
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

        let promote_res = if let Some(WriterFaultKind::RenameFailed) = self.injected_fault {
            Err(format!(
                "rename {} -> {}: injected rename failure",
                seg.part_path.display(),
                self.data_dir.join(&seg.final_name).display()
            ))
        } else {
            self.mover
                .promote(&seg.part_path, &self.data_dir, &seg.final_name)
        };

        match promote_res {
            Ok(outcome) => {
                stats.record_promotion(
                    self.stream_name,
                    &seg.final_name,
                    outcome.size_bytes,
                    outcome.sync_s,
                    outcome.durable,
                );
                health.record_stream_promoted(self.stream_name);
                last_promo.record(self.stream_name, epoch.elapsed().as_millis() as u64);
                self.seq += 1;
                Ok(true)
            }
            Err(err) => {
                stats.record_error(self.stream_name, &seg.final_name, &err);
                Err(WriterError::stream(self.stream_name, err))
            }
        }
    }
}

/// Execute one recording run (Capture thread + Writer/DSP thread) until `stop`
/// is set, `oneshot_segments` is reached, a stall is detected, or an error occurs.
pub fn run_pipeline_once(
    cfg: &RecorderConfig,
    health: &Arc<HealthState>,
    stats: &Arc<RecordingStats>,
    global_stop: &Arc<AtomicBool>,
) -> Result<(), String> {
    run_pipeline_once_with_hooks(cfg, health, stats, global_stop, None, &[])
}

/// Like [`run_pipeline_once`], with an optional injectable writer fault for tests.
pub fn run_pipeline_once_with_fault(
    cfg: &RecorderConfig,
    health: &Arc<HealthState>,
    stats: &Arc<RecordingStats>,
    global_stop: &Arc<AtomicBool>,
    fault: Option<PipelineFault>,
) -> Result<(), String> {
    run_pipeline_once_with_hooks(cfg, health, stats, global_stop, fault, &[])
}

/// Like [`run_pipeline_once`], with injectable writer faults and/or deterministic mock XRUNs.
pub fn run_pipeline_once_with_hooks(
    cfg: &RecorderConfig,
    health: &Arc<HealthState>,
    stats: &Arc<RecordingStats>,
    global_stop: &Arc<AtomicBool>,
    fault: Option<PipelineFault>,
    injected_xruns: &[InjectedXrun],
) -> Result<(), String> {
    let run_id = generate_run_id();
    let epoch = Instant::now();
    let last_promo = Arc::new(LastPromoTracker::default());
    let run_stop = Arc::new(AtomicBool::new(false));
    let counters = Arc::new(CaptureCounters::default());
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

    let max_frames = cfg
        .oneshot_segments
        .map(|segs| segs * u64::from(cfg.sample_rate_hz) * u64::from(cfg.segment_duration_s));

    // Spawn dedicated capture thread
    let cap_cfg = cfg.clone();
    let cap_stop = Arc::clone(&run_stop);
    let cap_counters = Arc::clone(&counters);
    let cap_exit = Arc::clone(&exit_notify);
    let cap_xruns = injected_xruns.to_vec();
    let cap_handle = thread::Builder::new()
        .name("silva-capture".to_string())
        .spawn(move || -> Result<(), String> {
            let _guard = ExitNotify {
                shared: cap_exit,
                is_writer: false,
            };
            run_capture_with_xruns(
                &cap_cfg,
                &mut producer,
                &cap_stop,
                &cap_counters,
                max_frames,
                &cap_xruns,
            )
        })
        .map_err(|e| format!("failed to spawn capture thread: {e}"))?;

    // Spawn writer + DSP thread
    let writer_cfg = cfg.clone();
    let writer_run_id = run_id.clone();
    let writer_stats = Arc::clone(stats);
    let writer_health = Arc::clone(health);
    let writer_last_promo = Arc::clone(&last_promo);
    let writer_counters = Arc::clone(&counters);
    let writer_exit = Arc::clone(&exit_notify);
    let writer_handle = thread::Builder::new()
        .name("silva-writer".to_string())
        .spawn(move || -> Result<(), WriterError> {
            let _guard = ExitNotify {
                shared: writer_exit,
                is_writer: true,
            };
            run_writer_loop(
                &writer_cfg,
                consumer,
                writer_run_id,
                None,
                epoch,
                &writer_stats,
                &writer_health,
                &writer_last_promo,
                &writer_counters,
                fault,
            )
        })
        .map_err(|e| format!("failed to spawn writer thread: {e}"))?;

    health.set_pipeline_status(true, "recording");

    // Supervisor loop: wake immediately when EITHER thread exits (A1-F2), feed the
    // systemd watchdog from capture-loop liveness rather than segment promotion (A1-F7),
    // propagate SIGTERM, and enforce the stall timeout.
    let stall_limit_ms = (cfg.watchdog_stall_timeout_s * 1000.0) as u64 + cfg.inject_write_delay_ms;
    let check_step = Duration::from_secs_f64(cfg.watchdog_check_interval_s.clamp(0.02, 0.1));
    let wd_interval = sd_watchdog_ping_interval();
    let mut last_cap_hb = counters.heartbeat_seq.load(Ordering::Relaxed);
    let mut last_wd_ping: Option<Instant> = None;
    let mut stalled_err: Option<String> = None;

    loop {
        if global_stop.load(Ordering::Relaxed) {
            run_stop.store(true, Ordering::Relaxed);
        }

        let cur_cap_hb = counters.heartbeat_seq.load(Ordering::Relaxed);
        if should_ping_capture_watchdog(cur_cap_hb, last_cap_hb, last_wd_ping, wd_interval) {
            last_cap_hb = cur_cap_hb;
            last_wd_ping = Some(Instant::now());
            sd_notify("WATCHDOG=1");
        }

        let (cap_done, writer_done) = {
            let g = exit_notify.0.lock().unwrap_or_else(|e| e.into_inner());
            (g.cap_done, g.writer_done)
        };
        if writer_done {
            // Writer exited (error or panic): stop capture immediately instead of waiting for stall.
            run_stop.store(true, Ordering::Relaxed);
            break;
        }
        if cap_done {
            // Capture ended (oneshot complete, stop, or ALSA error): let writer finish draining.
            break;
        }

        if !run_stop.load(Ordering::Relaxed) {
            let now_ms = epoch.elapsed().as_millis() as u64;
            let last_ms = last_promo.oldest_enabled_ms(cfg.raw_enabled, cfg.processed_enabled);
            if now_ms.saturating_sub(last_ms) > stall_limit_ms {
                let err = format!(
                    "pipeline stalled: no segment promoted for {:.1}s",
                    (now_ms.saturating_sub(last_ms)) as f64 / 1000.0
                );
                health.set_pipeline_status(false, &err);
                stalled_err = Some(err);
                run_stop.store(true, Ordering::Relaxed);
                break;
            }
        }

        let g = exit_notify.0.lock().unwrap_or_else(|e| e.into_inner());
        if !g.cap_done && !g.writer_done {
            let _ = exit_notify.1.wait_timeout(g, check_step);
        }
    }

    run_stop.store(true, Ordering::Relaxed);
    let cap_res = cap_handle
        .join()
        .unwrap_or_else(|_| Err("capture thread panicked".to_string()));
    let writer_res = writer_handle
        .join()
        .unwrap_or_else(|_| Err(WriterError::general("writer thread panicked".to_string())));

    // Always surface the real writer/capture error before any stall fallback (A1-F2).
    if let Err(err) = writer_res {
        if let Some(stream) = err.stream {
            logging::error(
                "pipeline.writer_failed",
                &[("stream", json!(stream)), ("error", json!(err.message))],
            );
        } else {
            logging::error("pipeline.writer_failed", &[("error", json!(err.message))]);
        }
        health.set_pipeline_status(false, &err.message);
        return Err(err.message);
    }
    if let Err(err) = cap_res {
        logging::error("pipeline.capture_failed", &[("error", json!(err))]);
        health.set_pipeline_status(false, &err);
        return Err(err);
    }
    if let Some(err) = stalled_err {
        health.set_pipeline_status(false, &err);
        return Err(err);
    }
    health.set_active(false);
    Ok(())
}

fn should_ping_capture_watchdog(
    cur_cap_hb: u64,
    last_cap_hb: u64,
    last_wd_ping: Option<Instant>,
    wd_interval: Duration,
) -> bool {
    cur_cap_hb != last_cap_hb && last_wd_ping.is_none_or(|t| t.elapsed() >= wd_interval)
}

/// Supervise `run_once` with consecutive-failure streak reset and exponential backoff.
///
/// Mirrors `services/recorder/src/silvasonic/recorder/watchdog.py`:
/// - An isolated failure after promoting at least one segment resets the streak so
///   rare USB glitches never exhaust `watchdog_max_restarts`.
/// - A crash loop without promoted segments exhausts `watchdog_max_restarts`, marks
///   `watchdog_giving_up = true` in `HealthState`, logs `watchdog.giving_up`, and
///   returns `Err(last_err)` so the process exits non-zero.
/// - Setting `stop` during backoff exits cleanly (`Ok(())`) immediately.
pub fn run_watchdog_loop<F>(
    cfg: &RecorderConfig,
    health: &Arc<HealthState>,
    stats: &Arc<RecordingStats>,
    stop: &Arc<AtomicBool>,
    mut run_once: F,
) -> Result<(), String>
where
    F: FnMut() -> Result<(), String>,
{
    let mut consecutive_failures = 0u32;

    while !stop.load(Ordering::Relaxed) {
        let (raw_before, proc_before) = stats.stream_promoted_counts();
        let total_before = stats.total_promoted();
        match run_once() {
            Ok(()) => return Ok(()),
            Err(err) => {
                if stop.load(Ordering::Relaxed) {
                    return Ok(());
                }
                let (raw_after, proc_after) = stats.stream_promoted_counts();
                // Reset the consecutive-failure streak only when every enabled stream
                // promoted at least one segment during this run; otherwise a permanent
                // failure on `processed` (after `raw` promotes first) would loop forever.
                let made_progress = match (cfg.raw_enabled, cfg.processed_enabled) {
                    (true, true) => raw_after > raw_before && proc_after > proc_before,
                    (true, false) => raw_after > raw_before,
                    (false, true) => proc_after > proc_before,
                    (false, false) => stats.total_promoted() > total_before,
                };
                if made_progress {
                    consecutive_failures = 0;
                }
                consecutive_failures += 1;
                let giving_up = consecutive_failures >= cfg.watchdog_max_restarts;
                health.record_watchdog_failure(consecutive_failures, giving_up, Some(&err));
                logging::error(
                    "watchdog.pipeline_failed",
                    &[
                        ("attempt", json!(consecutive_failures)),
                        ("max_restarts", json!(cfg.watchdog_max_restarts)),
                        ("error", json!(err)),
                    ],
                );
                if giving_up {
                    logging::error(
                        "watchdog.giving_up",
                        &[
                            ("consecutive_failures", json!(consecutive_failures)),
                            ("error", json!(err)),
                        ],
                    );
                    return Err(err);
                }
                let raw_backoff = cfg.watchdog_base_backoff_s
                    * 2.0f64.powi((consecutive_failures - 1).min(8) as i32);
                let backoff_s = if raw_backoff.is_finite() {
                    raw_backoff.clamp(0.0, 3_600.0)
                } else {
                    3_600.0
                };
                logging::warning(
                    "watchdog.restarting",
                    &[
                        ("attempt", json!(consecutive_failures)),
                        ("backoff_s", json!(backoff_s)),
                    ],
                );
                let deadline = Instant::now() + Duration::from_secs_f64(backoff_s);
                while !stop.load(Ordering::Relaxed) && Instant::now() < deadline {
                    thread::sleep(Duration::from_millis(20));
                }
            }
        }
    }
    Ok(())
}

#[allow(clippy::too_many_arguments)]
fn run_writer_loop(
    cfg: &RecorderConfig,
    mut consumer: SampleConsumer,
    run_id: String,
    initial_anchor: Option<(i64, bool)>,
    epoch: Instant,
    stats: &RecordingStats,
    health: &HealthState,
    last_promo: &LastPromoTracker,
    counters: &CaptureCounters,
    fault: Option<PipelineFault>,
) -> Result<(), WriterError> {
    let cap_ch = cfg.capture_channels as usize;
    let out_ch = cfg.output_channels as usize;
    let samples_per_sec = f64::from(cfg.sample_rate_hz) * (cap_ch as f64);
    let registry = Arc::new(Mutex::new(match initial_anchor {
        Some((anchor_unix_secs, initial_synced)) => {
            SegmentMetaRegistry::new(anchor_unix_secs, initial_synced, cfg.fast_mock)
        }
        None => SegmentMetaRegistry::new_deferred(cfg.fast_mock),
    }));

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
        ))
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
            0, // inject delay on raw only so test measures one deterministic stall
            proc_fault,
        ))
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
    let _ = counters; // Overruns flow sample-accurately via `GapEvent` queue.

    #[allow(clippy::too_many_arguments)]
    let flush_and_cut_at_gap = |gap: GapEvent,
                                consumer: &SampleConsumer,
                                raw_writer: &mut Option<StreamWriter>,
                                processed_dsp: &mut Option<ProcessedDsp>,
                                processed_writer: &mut Option<StreamWriter>,
                                proc_out: &mut Vec<i32>,
                                raw_gap: &mut bool,
                                proc_gap: &mut bool|
     -> Result<(), WriterError> {
        let missing_s = (gap.lost_samples as f64) / samples_per_sec;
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

        // Flush pre-gap resampler filter tail into the pre-gap processed segment
        // without opening a spurious post-gap segment beyond `raw_writer`'s seq.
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
                        health,
                        last_promo,
                        epoch,
                    )?;
                }
            }
            // Reset resampler so pre-gap filter history never bleeds across the gap.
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
                health,
                last_promo,
                epoch,
            )?;
        }
        if let Some(ref mut pw) = processed_writer {
            pw.close_and_promote(
                CloseReason::Gap { lost_s: missing_s },
                stats,
                health,
                last_promo,
                epoch,
            )?;
        }
        // Keep raw and processed sequence numbers aligned after any gap (rev1-F3):
        // if a gap arrives 1..7 raw frames after a segment boundary, `raw_writer` may
        // have promoted a sub-frame segment while `processed_writer` produced 0 frames
        // for that sequence index.
        if let (Some(rw), Some(pw)) = (raw_writer.as_mut(), processed_writer.as_mut()) {
            let next_seq = rw.seq.max(pw.seq);
            rw.seq = next_seq;
            pw.seq = next_seq;
        }
        *raw_gap = true;
        *proc_gap = true;
        consumer.ack_gap_processed(gap.lost_samples);
        Ok(())
    };

    loop {
        // Linearizable ordering: observe sample ring availability BEFORE draining gap
        // queue so any gap published before post-gap samples is guaranteed visible.
        let avail_samples = consumer.buffered_samples();
        while let Some(gap) = consumer.pop_gap() {
            pending_gaps.push_back(gap);
        }
        health.set_ring_metrics(consumer.fill_percent(), consumer.dropped_samples());
        health.set_dropped_gap_markers(consumer.dropped_gap_markers());

        let mut handled_gap = false;
        while let Some(&front) = pending_gaps.front() {
            if front.at_sample <= consumed_samples {
                let mut combined = pending_gaps.pop_front().unwrap();
                // Coalesce any additional gaps of the same kind at the exact same sample.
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
                )?;
                handled_gap = true;
            } else {
                break;
            }
        }
        if handled_gap {
            // Re-observe buffered_samples() and drain any gaps that arrived while flushing.
            continue;
        }

        if avail_samples < cap_ch {
            if consumer.is_abandoned() {
                // Re-check ring availability after observing abandonment: the producer may
                // have pushed samples (e.g. during `flush_and_cut_at_gap`) before dropping.
                if consumer.buffered_samples() >= cap_ch {
                    continue;
                }
                while let Some(gap) = consumer.pop_gap() {
                    pending_gaps.push_back(gap);
                }
                health.set_dropped_gap_markers(consumer.dropped_gap_markers());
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
                    )?;
                }
                break;
            }
            thread::sleep(Duration::from_millis(5));
            continue;
        }

        // Never pop beyond `avail_samples` observed before draining `pop_gap()`:
        // any sample pushed later may follow a gap not yet in `pending_gaps`.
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
                health,
                last_promo,
                epoch,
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
                    health,
                    last_promo,
                    epoch,
                )?;
            }
        }
    }

    // Drain any remaining resampler filter tail and finalize open partial segments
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
                health,
                last_promo,
                epoch,
            )?;
        }
    }
    if let Some(ref mut rw) = raw_writer {
        rw.close_and_promote(CloseReason::FinalPartial, stats, health, last_promo, epoch)?;
    }
    if let Some(ref mut pw) = processed_writer {
        pw.close_and_promote(CloseReason::FinalPartial, stats, health, last_promo, epoch)?;
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::durable::init_workspace;

    #[test]
    fn meta_registry_reanchors_on_ntp_sync_and_keeps_streams_identical() {
        // Station booted with stale clock (1000), unsynced
        let mut reg = SegmentMetaRegistry::new(1000, false, false);
        assert_eq!(reg.resolve(0, 10, 1000, 0.0, false, false), (1000, false));
        assert_eq!(reg.resolve(1, 10, 1010, 0.0, false, false), (1010, false));

        // NTP jumps clock to real time (1_765_310_400) and flips synced -> true
        let (ts, synced) = reg.resolve(2, 10, 1_765_310_400, 0.0, true, false);
        assert_eq!((ts, synced), (1_765_310_400, true));
        // Sibling stream querying seq 2 gets exact same cached metadata
        assert_eq!(
            reg.resolve(2, 10, 1_765_310_405, 0.0, true, false),
            (1_765_310_400, true)
        );
        // Subsequent seq advances cleanly from new anchor
        assert_eq!(
            reg.resolve(3, 10, 1_765_310_410, 0.0, true, false),
            (1_765_310_410, true)
        );

        // Even a small 1 s clock adjustment (below REANCHOR_DRIFT_THRESHOLD_S=2)
        // MUST re-anchor when NTP transitions unsynced -> synced!
        let mut small_ntp = SegmentMetaRegistry::new(1_700_000_000, false, false);
        assert_eq!(
            small_ntp.resolve(0, 10, 1_700_000_000, 0.0, false, false),
            (1_700_000_000, false)
        );
        assert_eq!(
            small_ntp.resolve(1, 10, 1_700_000_011, 0.0, true, false),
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
        // 15 s write stall: wall clock is +25 s, ring holds 15 s -> capture_now = +10 s == nominal!
        assert_eq!(
            reg.resolve(1, 10, 1_700_000_025, 15.0, true, false),
            (1_700_000_010, true)
        );
        // After an ALSA XRUN that dropped 3 s of audio, wall clock is +23 s with 0 buffered -> re-anchor!
        assert_eq!(
            reg.resolve(2, 10, 1_700_000_023, 0.0, true, true),
            (1_700_000_023, true)
        );
    }

    #[test]
    fn supervisor_stall_watchdog_triggers_when_no_segment_is_promoted() {
        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();

        let cfg = RecorderConfig {
            workspace: tmp.path().to_path_buf(),
            mock_source: true,
            fast_mock: false,
            sample_rate_hz: 48_000,
            segment_duration_s: 10, // takes 10 s to promote a segment
            raw_enabled: true,
            processed_enabled: false,
            watchdog_stall_timeout_s: 0.25, // stall timeout fires before first segment
            watchdog_check_interval_s: 0.05,
            redis_url: None,
            ..Default::default()
        };

        let health = HealthState::new(cfg.output_format);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let stop = Arc::new(AtomicBool::new(false));

        let err = run_pipeline_once(&cfg, &health, &stats, &stop)
            .expect_err("stall watchdog must fail stalled pipeline");
        assert!(err.contains("pipeline stalled"), "unexpected err: {err}");
        assert!(!health.is_healthy());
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
            segment_duration_s: 2, // 96_000 frames target
            raw_enabled: true,
            processed_enabled: false,
            fast_mock: true,
            ..Default::default()
        };

        let (mut prod, cons) = create_sample_ring_with_stride(SampleFormat::S16LE, 96_000, 1);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let health = HealthState::new(OutputFormat::Flac);
        let last_promo = Arc::new(LastPromoTracker::default());
        let counters = Arc::new(CaptureCounters::default());

        // Push 0.5 s of audio, record an ALSA XRUN that lost 0.25 s (12_000 samples),
        // then close producer. `missing_s` must report the actual 0.25 s lost, NOT the
        // 1.5 s unused remainder of the truncated 2 s segment (A1-F4).
        prod.push_i16(&vec![1000i16; 24_000]);
        prod.record_xrun(12_000);
        drop(prod);

        run_writer_loop(
            &cfg,
            cons,
            "1a2b3c4d".to_string(),
            Some((1_765_310_400, true)),
            Instant::now(),
            &stats,
            &health,
            &last_promo,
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
    fn watchdog_resets_streak_after_promotion_and_gives_up_on_crash_loop() {
        let cfg = RecorderConfig {
            watchdog_max_restarts: 2,
            watchdog_base_backoff_s: 0.01,
            ..Default::default()
        };
        let health = HealthState::new_from_config(&cfg);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let stop = Arc::new(AtomicBool::new(false));

        // 4 isolated crashes, each after promoting on all enabled streams -> NEVER exhausts max_restarts=2!
        let mut calls = 0u32;
        let res = run_watchdog_loop(&cfg, &health, &stats, &stop, || {
            calls += 1;
            if calls <= 4 {
                stats.record_promotion("raw", "seg.flac", 100, 0.0, true);
                stats.record_promotion("processed", "seg.flac", 100, 0.0, true);
                Err(format!("transient ENODEV #{calls}"))
            } else {
                Ok(())
            }
        });
        assert!(res.is_ok(), "isolated crashes must reset failure streak");
        assert_eq!(calls, 5);
        let hb = health.heartbeat_json("mic", 10.0, &stats, json!({}));
        assert_eq!(hb["meta"]["recording"]["watchdog_giving_up"], false);

        // Now a crash loop with ZERO promotions -> exhausts max_restarts=2 and sets giving_up
        let mut crash_calls = 0u32;
        let err = run_watchdog_loop(&cfg, &health, &stats, &stop, || {
            crash_calls += 1;
            Err(format!("hard failure #{crash_calls}"))
        })
        .expect_err("crash loop without promotions must give up");
        assert_eq!(crash_calls, 2);
        assert!(err.contains("hard failure #2"));
        let hb_fail = health.heartbeat_json("mic", 10.0, &stats, json!({}));
        assert_eq!(hb_fail["meta"]["recording"]["watchdog_restarts"], 2);
        assert_eq!(hb_fail["meta"]["recording"]["watchdog_giving_up"], true);
        assert_eq!(
            hb_fail["meta"]["recording"]["watchdog_last_failure"],
            "hard failure #2"
        );
    }

    #[test]
    fn watchdog_respects_stop_signal_during_backoff() {
        let cfg = RecorderConfig {
            watchdog_max_restarts: 5,
            watchdog_base_backoff_s: 10.0, // long backoff
            ..Default::default()
        };
        let health = HealthState::new_from_config(&cfg);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let stop = Arc::new(AtomicBool::new(false));

        let stop_bg = Arc::clone(&stop);
        let stopper = thread::spawn(move || {
            thread::sleep(Duration::from_millis(80));
            stop_bg.store(true, Ordering::Relaxed);
        });

        let t0 = Instant::now();
        let res = run_watchdog_loop(&cfg, &health, &stats, &stop, || {
            Err("temporary failure".to_string())
        });
        let elapsed = t0.elapsed();
        stopper.join().unwrap();

        assert!(res.is_ok(), "SIGTERM during backoff must exit cleanly");
        assert!(
            elapsed < Duration::from_secs(2),
            "must not wait out 10s backoff after stop (took {elapsed:?})"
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
                    watchdog_stall_timeout_s: 20.0,
                    watchdog_check_interval_s: 0.05,
                    redis_url: None,
                    ..Default::default()
                };
                let health = HealthState::new_from_config(&cfg);
                let stats = Arc::new(RecordingStats::new(300.0, 300.0));
                let stop = Arc::new(AtomicBool::new(false));

                let t0 = Instant::now();
                let err = run_pipeline_once_with_fault(
                    &cfg,
                    &health,
                    &stats,
                    &stop,
                    Some(PipelineFault { stream, kind }),
                )
                .expect_err("injected writer failure must return Err");
                let elapsed = t0.elapsed().as_secs_f64();

                // NoSpace/IoError fire on the first batch (~0.1s); Rename/Finish fire at segment end (~1.0s).
                let max_elapsed = match kind {
                    WriterFaultKind::NoSpace | WriterFaultKind::IoError => 1.0,
                    WriterFaultKind::RenameFailed | WriterFaultKind::FinishFailed => 2.0,
                };
                assert!(
                    elapsed < max_elapsed,
                    "{stream}/{kind:?} took {elapsed:.2}s (limit {max_elapsed}s), err={err}"
                );
                assert!(
                    !err.contains("pipeline stalled"),
                    "{stream}/{kind:?} masked by stall: {err}"
                );
                assert!(
                    err.contains(expected_substr),
                    "{stream}/{kind:?} expected {expected_substr:?} in {err:?}"
                );
                assert!(!health.is_healthy(), "{stream}/{kind:?} must be unhealthy");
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
            segment_duration_s: 2, // 96_000 frames per segment
            output_format: OutputFormat::Wav,
            raw_enabled: true,
            processed_enabled: false,
            fast_mock: true,
            ..Default::default()
        };

        // 3.0 s pre-gap backlog (144_000 frames), then XRUN loses 0.3 s (14_400 frames),
        // then 1.0 s post-gap (48_000 frames starting at phase 158_400).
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
        let health = HealthState::new_from_config(&cfg);
        let last_promo = Arc::new(LastPromoTracker::default());

        run_writer_loop(
            &cfg,
            cons,
            "1a2b3c4d".to_string(),
            Some((1_765_310_400, true)),
            Instant::now(),
            &stats,
            &health,
            &last_promo,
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
        // Expect 3 segments: [0..96_000] (2.0s), [96_000..144_000] (1.0s cut at gap),
        // [158_400..206_400] (1.0s after gap) — NEVER 2 spliced full segments!
        assert_eq!(
            files.len(),
            3,
            "XRUN at 3.0s must cut segment 1 at 1.0s and start segment 2 after gap, got {files:?}"
        );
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
        let short = stats.short_segments_json();
        assert_eq!(short["raw"]["count"], 1);
        let missing_s = short["raw"]["missing_s"].as_f64().unwrap();
        assert!(
            (missing_s - 0.3).abs() < 0.005,
            "missing_s must equal lost duration 0.3s (14_400/48_000), got {missing_s}"
        );
    }

    #[test]
    fn r4_watchdog_ping_only_fires_when_capture_heartbeat_advances() {
        let interval = Duration::from_millis(20);
        // No capture progress -> never pings even with no previous ping
        assert!(!should_ping_capture_watchdog(0, 0, None, interval));
        // Capture advanced and no prior ping -> pings immediately
        assert!(should_ping_capture_watchdog(1, 0, None, interval));
        // Just pinged -> respects interval even if capture keeps advancing
        let now = Instant::now();
        assert!(!should_ping_capture_watchdog(5, 1, Some(now), interval));
        thread::sleep(Duration::from_millis(25));
        // After interval, still no ping if capture stalled (heartbeat stuck at 1)
        assert!(!should_ping_capture_watchdog(1, 1, Some(now), interval));
        // After interval + capture advanced -> pings again
        assert!(should_ping_capture_watchdog(2, 1, Some(now), interval));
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
            segment_duration_s: 2, // 768_000 frames per segment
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
        let health = HealthState::new_from_config(&cfg);
        let last_promo = Arc::new(LastPromoTracker::default());
        let counters = Arc::new(CaptureCounters::default());

        let cfg_w = cfg.clone();
        let stats_w = Arc::clone(&stats);
        let health_w = Arc::clone(&health);
        let last_promo_w = Arc::clone(&last_promo);
        let counters_w = Arc::clone(&counters);

        let writer = thread::spawn(move || {
            run_writer_loop(
                &cfg_w,
                cons,
                "f1000001".to_string(),
                Some((1_765_310_400, true)),
                Instant::now(),
                &stats_w,
                &health_w,
                &last_promo_w,
                &counters_w,
                None,
            )
        });

        // Push pre-gap audio and wait until the writer has drained the ring completely
        // so its next loop iteration observes `avail_samples == 0`.
        assert_eq!(prod.push_i16(&pre_samples), 0);
        let deadline = Instant::now() + Duration::from_secs(5);
        while prod.slots() < ring_cap && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(1));
        }
        assert_eq!(prod.slots(), ring_cap, "writer did not drain pre-gap audio");
        // Let the writer enter its idle loop with `avail_samples == 0`.
        thread::sleep(Duration::from_millis(10));

        // Emit XRUN and spin until the writer enters `flush_and_cut_at_gap`
        // (which calls `stats.record_overrun(1)` before finishing segments + resetting libsoxr).
        prod.record_xrun(lost_frames);
        while stats.total_overruns() == 0 && Instant::now() < deadline {
            std::hint::spin_loop();
        }
        assert_eq!(stats.total_overruns(), 1);

        // While `flush_and_cut_at_gap` is still running (with stale `avail_samples == 0`),
        // push post-gap audio and close the producer (simulating SIGTERM / ENODEV shutdown).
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
        assert_eq!(
            raw_files.len(),
            2,
            "post-gap audio pushed before producer drop must be written as segment 2, got {raw_files:?}"
        );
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
            chunk_frames: 4096, // batch_samples = 16_384 > pre_gap2 (1_024)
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
        let health = HealthState::new_from_config(&cfg);
        let last_promo = Arc::new(LastPromoTracker::default());
        let counters = Arc::new(CaptureCounters::default());

        let cfg_w = cfg.clone();
        let stats_w = Arc::clone(&stats);
        let health_w = Arc::clone(&health);
        let last_promo_w = Arc::clone(&last_promo);
        let counters_w = Arc::clone(&counters);

        let writer = thread::spawn(move || {
            run_writer_loop(
                &cfg_w,
                cons,
                "f2000001".to_string(),
                Some((1_765_310_400, true)),
                Instant::now(),
                &stats_w,
                &health_w,
                &last_promo_w,
                &counters_w,
                None,
            )
        });

        // Drain seg0 completely so the writer enters its idle loop.
        assert_eq!(prod.push_i16(&seg0_samples), 0);
        let deadline = Instant::now() + Duration::from_secs(5);
        while prod.slots() < ring_cap && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(1));
        }
        assert_eq!(prod.slots(), ring_cap);
        thread::sleep(Duration::from_millis(10));

        // Publish Gap 1 followed immediately by seg1 (1_024 frames < batch_samples 16_384).
        // The writer observes `avail_samples = 1_024`, drains Gap 1, and enters
        // `flush_and_cut_at_gap(Gap 1)` (setting `total_overruns == 1`).
        prod.record_xrun(gap1_lost);
        assert_eq!(prod.push_i16(&seg1_samples), 0);
        while stats.total_overruns() == 0 && Instant::now() < deadline {
            std::hint::spin_loop();
        }
        assert_eq!(stats.total_overruns(), 1);

        // While Gap 1 is still being flushed, publish Gap 2 + seg2 and drop producer.
        // Without capping `max_to_pop` by `avail_samples` and re-looping after Gap 1,
        // the writer pops seg1 + seg2 together and splices across Gap 2 into one file.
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
        assert_eq!(
            raw_files.len(),
            3,
            "Gap 2 arriving during Gap 1 flush must split seg1 and seg2, got {raw_files:?}"
        );
        let r0 = read_wav_file(&raw_files[0]).unwrap();
        let r1 = read_wav_file(&raw_files[1]).unwrap();
        let r2 = read_wav_file(&raw_files[2]).unwrap();
        assert_eq!(r0.samples.len(), seg0_frames);
        assert_eq!(r1.samples.len(), seg1_frames);
        assert_eq!(r2.samples.len(), seg2_frames);
        for (i, &s) in r1.samples.iter().enumerate() {
            assert_eq!(s, i32::from(seg1_samples[i]), "seg1 mismatch at {i}");
        }
        for (i, &s) in r2.samples.iter().enumerate() {
            assert_eq!(s, i32::from(seg2_samples[i]), "seg2 mismatch at {i}");
        }
    }

    #[test]
    fn rev2_f1_watchdog_must_give_up_on_permanent_processed_failure() {
        // Dual-stream mode (raw + processed): if `processed` fails permanently at
        // rename() or finish(), `raw` promotes segment 0 first on every restart.
        // The watchdog must NOT reset its failure streak from partial-stream progress;
        // it must give up after `watchdog_max_restarts` attempts and return Err.
        for kind in [WriterFaultKind::RenameFailed, WriterFaultKind::FinishFailed] {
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
                watchdog_max_restarts: 2,
                watchdog_base_backoff_s: 0.01,
                redis_url: None,
                ..Default::default()
            };
            let health = HealthState::new_from_config(&cfg);
            let stats = Arc::new(RecordingStats::new(300.0, 300.0));
            let stop = Arc::new(AtomicBool::new(false));
            let fault = Some(PipelineFault {
                stream: "processed",
                kind,
            });

            let mut attempts = 0u32;
            let res = run_watchdog_loop(&cfg, &health, &stats, &stop, || {
                attempts += 1;
                if attempts >= 6 {
                    // Emergency cap so a buggy infinite-restart loop fails cleanly.
                    stop.store(true, Ordering::Relaxed);
                }
                run_pipeline_once_with_fault(&cfg, &health, &stats, &stop, fault)
            });

            assert!(
                res.is_err(),
                "{kind:?}: dual-stream watchdog must give up with Err on permanent processed failure (attempts={attempts}, total_promoted={})",
                stats.total_promoted()
            );
            assert_eq!(
                attempts, 2,
                "{kind:?}: watchdog must give up after exactly watchdog_max_restarts=2 attempts"
            );
            let hb = health.heartbeat_json("mic-dual", 10.0, &stats, json!({}));
            assert_eq!(
                hb["meta"]["recording"]["watchdog_giving_up"], true,
                "{kind:?}: heartbeat must report watchdog_giving_up=true"
            );
            assert_eq!(
                hb["meta"]["recording"]["watchdog_restarts"], 2,
                "{kind:?}: heartbeat must report watchdog_restarts=2"
            );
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
                redis_url: None,
                ..Default::default()
            };
            let health = HealthState::new_from_config(&cfg);
            let stats = Arc::new(RecordingStats::new(300.0, 300.0));
            let stop = Arc::new(AtomicBool::new(false));
            run_pipeline_once(&cfg, &health, &stats, &stop).expect("pipeline");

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
            let raw_started = raw_hdr
                .tag("SILVASONIC_STARTED_AT")
                .expect("SILVASONIC_STARTED_AT tag");
            let proc_started = proc_hdr
                .tag("SILVASONIC_STARTED_AT")
                .expect("SILVASONIC_STARTED_AT tag on processed");
            assert_eq!(
                raw_started, proc_started,
                "raw and processed streams must share identical microsecond SILVASONIC_STARTED_AT"
            );
            if !raw_started.ends_with(".000000Z") {
                saw_subsecond = true;
            }
            thread::sleep(Duration::from_millis(7));
        }
        assert!(
            saw_subsecond,
            "SILVASONIC_STARTED_AT must preserve real clock microsecond precision instead of hardcoded .000000Z"
        );
    }

    #[test]
    fn c6_deferred_first_frame_anchor_uses_arrival_minus_buffered() {
        // 1. Unit check on `SegmentMetaRegistry::new_deferred`: first frames arrive at
        //    1_700_000_005.250000Z with 0.500 s buffered -> anchored cleanly at
        //    1_700_000_004.750000Z, preserving microsecond fraction on subsequent segments.
        let mut reg = SegmentMetaRegistry::new_deferred(false);
        assert_eq!(
            reg.resolve_precise(0, 10, 1_700_000_005, 250_000, 0.5, true, false),
            (1_700_000_004, 750_000, true)
        );
        // Sibling stream sees exact cached microsecond start time.
        assert_eq!(
            reg.resolve_precise(0, 10, 1_700_000_006, 999_000, 0.1, true, false),
            (1_700_000_004, 750_000, true)
        );
        // Drift < 2.0 s keeps nominal microsecond anchor.
        assert_eq!(
            reg.resolve_precise(1, 10, 1_700_000_016, 0, 0.0, true, false),
            (1_700_000_014, 750_000, true)
        );
        // Drift >= 2.0 s re-anchors cleanly with exact microsecond precision.
        assert_eq!(
            reg.resolve_precise(2, 10, 1_700_000_027, 123_456, 0.0, true, false),
            (1_700_000_027, 123_456, true)
        );

        // 2. End-to-end delayed first-frame arrival on `run_writer_loop(..., None, ...)`:
        //    start writer BEFORE audio arrives, wait 1.1 s (simulating slow ALSA open),
        //    then push 0.25 s of audio. Segment 0 must anchor to arrival - buffered_s
        //    (after the delay), NOT to writer startup time.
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
        let health = HealthState::new_from_config(&cfg);
        let last_promo = Arc::new(LastPromoTracker::default());
        let counters = Arc::new(CaptureCounters::default());

        let (pre_open_s, pre_open_us) = now_utc_parts();
        let pre_open = (pre_open_s as f64) + f64::from(pre_open_us) / 1_000_000.0;

        let cfg_w = cfg.clone();
        let stats_w = Arc::clone(&stats);
        let health_w = Arc::clone(&health);
        let last_promo_w = Arc::clone(&last_promo);
        let counters_w = Arc::clone(&counters);
        let writer = thread::spawn(move || {
            run_writer_loop(
                &cfg_w,
                cons,
                "c6000001".to_string(),
                None,
                Instant::now(),
                &stats_w,
                &health_w,
                &last_promo_w,
                &counters_w,
                None,
            )
        });

        thread::sleep(Duration::from_millis(1100));
        let (arrival_s, arrival_us) = now_utc_parts();
        let arrival = (arrival_s as f64) + f64::from(arrival_us) / 1_000_000.0;
        prod.push_i16(&vec![500i16; 12_000]); // 0.25 s buffered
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
            "first segment must anchor within [{expected_low:.3}, {expected_high:.3}] (arrival - 0.25s), not pre-open ({pre_open:.3}): got {started_str} ({started_s:.6})"
        );
    }
}
