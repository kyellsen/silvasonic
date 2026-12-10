//! Audio capture sources: direct ALSA (`alsa-rs`), deterministic mock sine,
//! and mock WAV file loop.
//!
//! The capture loop runs on its own dedicated thread with pre-allocated buffers
//! and pushes straight into the wait-free `SampleProducer` — zero allocations,
//! zero disk/network I/O, zero stdout locking on the hot path.

use std::f64::consts::PI;
use std::fmt;
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use alsa::pcm::{Access, Format, HwParams, State, PCM};
use alsa::{Direction, ValueOr};

use crate::config::{RecorderConfig, SampleFormat};
use crate::ring::SampleProducer;
use crate::wav::read_wav_file;

/// Classified error returned by a capture source (N-4, N-8).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CaptureError {
    /// Device is present but held exclusively by another process (`EBUSY` -> standby `device_busy`).
    DeviceBusy(String),
    /// Device was unplugged or disappeared (`ENODEV`/`ENOENT` or sysfs vanished -> standby `device_missing`).
    DeviceRemoved(String),
    /// Capture error while device is still present (`capture_failed`, exit 11).
    Fatal(String),
}

impl fmt::Display for CaptureError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::DeviceBusy(m) | Self::DeviceRemoved(m) | Self::Fatal(m) => f.write_str(m),
        }
    }
}

impl std::error::Error for CaptureError {}

/// Poll timeout for non-blocking ALSA `pcm.wait()` so SIGTERM and the stall
/// watchdog can interrupt a hung USB audio device within 250 ms.
const ALSA_WAIT_TIMEOUT_MS: u32 = 250;

/// Shared capture-side counters readable without locking.
#[derive(Debug, Default)]
pub struct CaptureCounters {
    pub overruns: AtomicU64,
    pub captured_frames: AtomicU64,
    /// Monotonically incremented on every capture-loop iteration to prove capture
    /// liveness for the systemd watchdog independent of segment promotion (A1-F7).
    pub heartbeat_seq: AtomicU64,
}

impl CaptureCounters {
    #[inline]
    pub fn tick_heartbeat(&self) {
        self.heartbeat_seq.fetch_add(1, Ordering::Relaxed);
    }
}

/// Deterministic XRUN injection point for mock-source gap tests (A1-F3/F4).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct InjectedXrun {
    /// Capture frame index at which the XRUN occurs.
    pub at_frame: u64,
    /// Number of audio frames lost at the XRUN (mock waveform advances past them).
    pub lost_frames: u64,
}

/// Deterministic 440 Hz sine sample value for channel 0 at `frame_idx`.
/// Used both by `MockSineSource` and by gapless continuity tests.
pub fn mock_sine_sample_i16(frame_idx: u64, sample_rate_hz: u32) -> i16 {
    let t = (frame_idx as f64) / f64::from(sample_rate_hz);
    let amp = 0.25 * 32767.0;
    (2.0 * PI * 440.0 * t).sin().mul_add(amp, 0.0).round() as i16
}

/// Distinct 1000 Hz orthogonal signal for auxiliary capture channels (`c >= 1`)
/// so 2->1 mono downmix tests prove channel 0 is preserved bit-exactly rather
/// than swapped or averaged.
pub fn mock_aux_sample_i16(frame_idx: u64, sample_rate_hz: u32) -> i16 {
    let t = (frame_idx as f64) / f64::from(sample_rate_hz);
    let amp = 0.25 * 32767.0;
    (-((2.0 * PI * 1000.0 * t).sin())).mul_add(amp, 0.0).round() as i16
}

pub fn mock_sine_sample_i24(frame_idx: u64, sample_rate_hz: u32) -> i32 {
    let t = (frame_idx as f64) / f64::from(sample_rate_hz);
    let amp = 0.25 * 8_388_607.0;
    (2.0 * PI * 440.0 * t).sin().mul_add(amp, 0.0).round() as i32
}

pub fn mock_aux_sample_i24(frame_idx: u64, sample_rate_hz: u32) -> i32 {
    let t = (frame_idx as f64) / f64::from(sample_rate_hz);
    let amp = 0.25 * 8_388_607.0;
    (-((2.0 * PI * 1000.0 * t).sin())).mul_add(amp, 0.0).round() as i32
}

pub fn mock_sine_sample_i32(frame_idx: u64, sample_rate_hz: u32) -> i32 {
    let t = (frame_idx as f64) / f64::from(sample_rate_hz);
    let amp = 0.25 * 2_147_483_647.0;
    (2.0 * PI * 440.0 * t).sin().mul_add(amp, 0.0).round() as i32
}

pub fn mock_aux_sample_i32(frame_idx: u64, sample_rate_hz: u32) -> i32 {
    let t = (frame_idx as f64) / f64::from(sample_rate_hz);
    let amp = 0.25 * 2_147_483_647.0;
    (-((2.0 * PI * 1000.0 * t).sin())).mul_add(amp, 0.0).round() as i32
}

/// Unpack packed 24-bit little-endian (`S24_3LE`) bytes into sign-extended `i32` samples.
pub fn unpack_s24_3le(raw: &[u8], out: &mut [i32]) {
    let count = (raw.len() / 3).min(out.len());
    for (i, dst) in out.iter_mut().take(count).enumerate() {
        let b = &raw[i * 3..i * 3 + 3];
        let sign = if b[2] & 0x80 != 0 { 0xFF } else { 0x00 };
        *dst = i32::from_le_bytes([b[0], b[1], b[2], sign]);
    }
}

/// Sign-extend Linux ALSA `S24_LE` samples (24-bit signed in the low 3 bytes
/// of a 32-bit word with zero-padded top byte) into valid signed `i32`.
pub fn normalize_s24_le(samples: &mut [i32]) {
    for s in samples {
        *s = (*s << 8) >> 8;
    }
}

/// Extract the top 24 significant bits from `S32_LE` USB audio into right-justified `i32`.
pub fn shift_s32_to_s24(samples: &mut [i32]) {
    for s in samples {
        *s >>= 8;
    }
}

/// Scale right-justified signed 24-bit samples up to full 32-bit `S32LE` range.
pub fn shift_s24_to_s32(samples: &mut [i32]) {
    for s in samples {
        *s = ((*s << 8) >> 8) << 8;
    }
}

fn wait_for_ring_slots(producer: &SampleProducer, needed: usize, stop: &Arc<AtomicBool>) {
    while !stop.load(Ordering::Relaxed) {
        if producer.slots() >= needed {
            break;
        }
        thread::sleep(Duration::from_millis(1));
    }
}

/// Run the configured audio capture source until `stop` is set, `max_frames` is
/// reached (if `Some`), or an error occurs.
pub fn run_capture(
    cfg: &RecorderConfig,
    producer: &mut SampleProducer,
    stop: &Arc<AtomicBool>,
    counters: &Arc<CaptureCounters>,
    max_frames: Option<u64>,
) -> Result<(), CaptureError> {
    run_capture_with_hooks(cfg, producer, stop, counters, max_frames, &[], None)
}

/// Like [`run_capture`], injecting deterministic XRUNs in mock-sine mode for testing.
pub fn run_capture_with_xruns(
    cfg: &RecorderConfig,
    producer: &mut SampleProducer,
    stop: &Arc<AtomicBool>,
    counters: &Arc<CaptureCounters>,
    max_frames: Option<u64>,
    injected_xruns: &[InjectedXrun],
) -> Result<(), CaptureError> {
    run_capture_with_hooks(
        cfg,
        producer,
        stop,
        counters,
        max_frames,
        injected_xruns,
        None,
    )
}

/// Capture handle opened and prepared before acquiring workspace/announcing `recording`.
///
/// Holding the open ALSA `PCM` across startup guarantees no other process (such as a legacy
/// container Recorder during Stage 1 handover) owns the microphone before `.buffer/` orphan
/// rescue runs or `status.json` transitions to `recording` (Finding 1).
pub enum OpenedCapture {
    Alsa { pcm: PCM, negotiated_fmt: Format },
    Mock,
}

/// Open and prepare the configured capture source before entering `recording` (Finding 1).
///
/// Both production ALSA (`PCM::new` + `HwParams` + `prepare`) and mock mode (`busy_file` /
/// `capture_error_file`) go through this single entry point so busy or unavailable devices
/// fail cleanly in `standby` before `.buffer/` rescue, ring allocation, or watchdog narrowing.
pub fn open_capture(cfg: &RecorderConfig) -> Result<OpenedCapture, CaptureError> {
    if cfg.mock_source {
        if let Some(ref busy) = cfg.busy_file {
            if busy.exists() {
                return Err(CaptureError::DeviceBusy(format!(
                    "mock capture device {} busy ({})",
                    cfg.device,
                    busy.display()
                )));
            }
        }
        if let Some(ref err_file) = cfg.capture_error_file {
            if err_file.exists() {
                return Err(CaptureError::Fatal(format!(
                    "injected capture error ({})",
                    err_file.display()
                )));
            }
        }
        Ok(OpenedCapture::Mock)
    } else {
        let (pcm, negotiated_fmt) = open_alsa_pcm(cfg)?;
        Ok(OpenedCapture::Alsa {
            pcm,
            negotiated_fmt,
        })
    }
}

/// Like [`run_capture_with_xruns`], with an optional mock-mode device-presence callback
/// used by lifecycle tests (`SILVASONIC_RECORDER_TEST_SYSFS_ROOT`) to simulate hot-unplug.
pub fn run_capture_with_hooks(
    cfg: &RecorderConfig,
    producer: &mut SampleProducer,
    stop: &Arc<AtomicBool>,
    counters: &Arc<CaptureCounters>,
    max_frames: Option<u64>,
    injected_xruns: &[InjectedXrun],
    presence_check: Option<&(dyn Fn() -> bool + Sync)>,
) -> Result<(), CaptureError> {
    run_capture_with_opened(
        cfg,
        None,
        producer,
        stop,
        counters,
        max_frames,
        injected_xruns,
        presence_check,
    )
}

/// Like [`run_capture_with_hooks`], taking an already-opened [`OpenedCapture`] handle so
/// capture can start immediately without reopening ALSA.
#[allow(clippy::too_many_arguments)]
pub fn run_capture_with_opened(
    cfg: &RecorderConfig,
    opened: Option<OpenedCapture>,
    producer: &mut SampleProducer,
    stop: &Arc<AtomicBool>,
    counters: &Arc<CaptureCounters>,
    max_frames: Option<u64>,
    injected_xruns: &[InjectedXrun],
    presence_check: Option<&(dyn Fn() -> bool + Sync)>,
) -> Result<(), CaptureError> {
    if cfg.mock_source {
        if opened.is_none() {
            if let Some(ref busy) = cfg.busy_file {
                if busy.exists() {
                    return Err(CaptureError::DeviceBusy(format!(
                        "mock capture device {} busy ({})",
                        cfg.device,
                        busy.display()
                    )));
                }
            }
        }
        if let Some(ref path) = cfg.mock_file {
            run_mock_file(
                cfg,
                path,
                producer,
                stop,
                counters,
                max_frames,
                presence_check,
            )
        } else {
            run_mock_sine(
                cfg,
                producer,
                stop,
                counters,
                max_frames,
                injected_xruns,
                presence_check,
            )
        }
    } else {
        let opened_alsa = match opened {
            Some(OpenedCapture::Alsa {
                pcm,
                negotiated_fmt,
            }) => Some((pcm, negotiated_fmt)),
            _ => None,
        };
        run_alsa_capture_with_opened(cfg, opened_alsa, producer, stop, counters, max_frames)
    }
}

fn check_mock_test_conditions(
    cfg: &RecorderConfig,
    stop: &Arc<AtomicBool>,
    presence_check: Option<&(dyn Fn() -> bool + Sync)>,
    last_presence_check: &mut Instant,
) -> Result<bool, CaptureError> {
    if let Some(ref err_file) = cfg.capture_error_file {
        if err_file.exists() {
            return Err(CaptureError::Fatal(format!(
                "injected capture error ({})",
                err_file.display()
            )));
        }
    }
    if let Some(check) = presence_check {
        if last_presence_check.elapsed() >= Duration::from_millis(50) {
            *last_presence_check = Instant::now();
            if !check() {
                return Err(CaptureError::DeviceRemoved(format!(
                    "capture device {} disappeared from sysfs",
                    cfg.device
                )));
            }
        }
    }
    if let Some(ref stall_file) = cfg.stall_file {
        if stall_file.exists() {
            // Freeze frame emission without advancing `captured_frames` or `heartbeat_seq`
            // so frame-based watchdog/stall detection (N-8) triggers deterministically.
            thread::sleep(Duration::from_millis(25));
            return Ok(stop.load(Ordering::Relaxed));
        }
    }
    Ok(false)
}

fn run_mock_sine(
    cfg: &RecorderConfig,
    producer: &mut SampleProducer,
    stop: &Arc<AtomicBool>,
    counters: &Arc<CaptureCounters>,
    max_frames: Option<u64>,
    injected_xruns: &[InjectedXrun],
    presence_check: Option<&(dyn Fn() -> bool + Sync)>,
) -> Result<(), CaptureError> {
    let sr = cfg.sample_rate_hz;
    let ch = cfg.capture_channels as usize;
    let chunk_frames = cfg.chunk_frames;
    let mut frame_idx = 0u64;
    let mut xrun_cursor = 0usize;
    let mut sorted_xruns = injected_xruns.to_vec();
    sorted_xruns.sort_by_key(|x| x.at_frame);
    let started = Instant::now();
    let mut last_presence_check = Instant::now();

    let mut buf_i16 = vec![0i16; chunk_frames * ch];
    let mut buf_i32 = vec![0i32; chunk_frames * ch];

    while !stop.load(Ordering::Relaxed) {
        if let Some(ref stall_file) = cfg.stall_file {
            if stall_file.exists() {
                let _ = check_mock_test_conditions(
                    cfg,
                    stop,
                    presence_check,
                    &mut last_presence_check,
                )?;
                continue;
            }
        }
        let _ = check_mock_test_conditions(cfg, stop, presence_check, &mut last_presence_check)?;

        // Trigger any injected XRUN scheduled at `frame_idx`.
        while xrun_cursor < sorted_xruns.len() && frame_idx >= sorted_xruns[xrun_cursor].at_frame {
            let lost = sorted_xruns[xrun_cursor].lost_frames;
            xrun_cursor += 1;
            counters.overruns.fetch_add(1, Ordering::Relaxed);
            producer.record_xrun(lost * (ch as u64));
            frame_idx += lost;
            counters.captured_frames.store(frame_idx, Ordering::Relaxed);
        }

        let mut remaining = match max_frames {
            Some(limit) if frame_idx >= limit => break,
            Some(limit) => (limit - frame_idx).min(chunk_frames as u64) as usize,
            None => chunk_frames,
        };
        if xrun_cursor < sorted_xruns.len() {
            let until_xrun = sorted_xruns[xrun_cursor].at_frame.saturating_sub(frame_idx);
            remaining = remaining.min(until_xrun as usize);
        }
        if remaining == 0 {
            continue;
        }

        if cfg.fast_mock {
            wait_for_ring_slots(producer, remaining * ch, stop);
            if stop.load(Ordering::Relaxed) {
                break;
            }
        }

        match cfg.sample_format {
            SampleFormat::S16LE => {
                for f in 0..remaining {
                    let idx = frame_idx + f as u64;
                    let s0 = mock_sine_sample_i16(idx, sr);
                    let base = f * ch;
                    buf_i16[base] = s0;
                    if ch > 1 {
                        let s_aux = mock_aux_sample_i16(idx, sr);
                        for c in 1..ch {
                            buf_i16[base + c] = s_aux;
                        }
                    }
                }
                producer.push_i16(&buf_i16[..remaining * ch]);
            }
            SampleFormat::S24LE => {
                for f in 0..remaining {
                    let idx = frame_idx + f as u64;
                    let s0 = mock_sine_sample_i24(idx, sr);
                    let base = f * ch;
                    buf_i32[base] = s0;
                    if ch > 1 {
                        let s_aux = mock_aux_sample_i24(idx, sr);
                        for c in 1..ch {
                            buf_i32[base + c] = s_aux;
                        }
                    }
                }
                producer.push_i32(&buf_i32[..remaining * ch]);
            }
            SampleFormat::S32LE => {
                for f in 0..remaining {
                    let idx = frame_idx + f as u64;
                    let s0 = mock_sine_sample_i32(idx, sr);
                    let base = f * ch;
                    buf_i32[base] = s0;
                    if ch > 1 {
                        let s_aux = mock_aux_sample_i32(idx, sr);
                        for c in 1..ch {
                            buf_i32[base + c] = s_aux;
                        }
                    }
                }
                producer.push_i32(&buf_i32[..remaining * ch]);
            }
        }

        frame_idx += remaining as u64;
        counters.captured_frames.store(frame_idx, Ordering::Relaxed);
        counters.tick_heartbeat();

        if !cfg.fast_mock {
            let target = Duration::from_secs_f64((frame_idx as f64) / f64::from(sr));
            while !stop.load(Ordering::Relaxed) {
                let elapsed = started.elapsed();
                if elapsed >= target {
                    break;
                }
                let sleep_for = (target - elapsed).min(Duration::from_millis(20));
                thread::sleep(sleep_for);
                if check_mock_test_conditions(cfg, stop, presence_check, &mut last_presence_check)?
                {
                    break;
                }
            }
        }
    }
    Ok(())
}

fn convert_sample_bit_depth(sample: i32, src_bits: u16, dst_fmt: SampleFormat) -> i32 {
    match (src_bits, dst_fmt) {
        (16, SampleFormat::S16LE) | (24, SampleFormat::S24LE) | (32, SampleFormat::S32LE) => sample,
        (24, SampleFormat::S16LE) => sample >> 8,
        (32, SampleFormat::S16LE) => sample >> 16,
        (16, SampleFormat::S24LE) => sample << 8,
        (32, SampleFormat::S24LE) => sample >> 8,
        (16, SampleFormat::S32LE) => sample << 16,
        (24, SampleFormat::S32LE) => sample << 8,
        _ => sample,
    }
}

fn run_mock_file(
    cfg: &RecorderConfig,
    path: &Path,
    producer: &mut SampleProducer,
    stop: &Arc<AtomicBool>,
    counters: &Arc<CaptureCounters>,
    max_frames: Option<u64>,
    presence_check: Option<&(dyn Fn() -> bool + Sync)>,
) -> Result<(), CaptureError> {
    let wav = read_wav_file(path).map_err(CaptureError::Fatal)?;
    let file_ch = wav.channels as usize;
    let total_file_frames = wav.samples.len() / file_ch;
    if total_file_frames == 0 {
        return Err(CaptureError::Fatal(format!(
            "mock WAV file {} has 0 frames",
            path.display()
        )));
    }

    let sr = cfg.sample_rate_hz;
    let target_ch = cfg.capture_channels as usize;
    let chunk_frames = cfg.chunk_frames;
    let mut frame_idx = 0u64;
    let mut pos = 0usize;
    let started = Instant::now();
    let mut last_presence_check = Instant::now();
    let mut buf_i32 = vec![0i32; chunk_frames * target_ch];

    while !stop.load(Ordering::Relaxed) {
        if let Some(ref stall_file) = cfg.stall_file {
            if stall_file.exists() {
                let _ = check_mock_test_conditions(
                    cfg,
                    stop,
                    presence_check,
                    &mut last_presence_check,
                )?;
                continue;
            }
        }
        let _ = check_mock_test_conditions(cfg, stop, presence_check, &mut last_presence_check)?;

        let remaining = match max_frames {
            Some(limit) if frame_idx >= limit => break,
            Some(limit) => (limit - frame_idx).min(chunk_frames as u64) as usize,
            None => chunk_frames,
        };

        if cfg.fast_mock {
            wait_for_ring_slots(producer, remaining * target_ch, stop);
            if stop.load(Ordering::Relaxed) {
                break;
            }
        }

        for f in 0..remaining {
            let src_base = pos * file_ch;
            let dst_base = f * target_ch;
            for c in 0..target_ch {
                let raw = wav.samples[src_base + (c % file_ch)];
                buf_i32[dst_base + c] =
                    convert_sample_bit_depth(raw, wav.bits_per_sample, cfg.sample_format);
            }
            pos = (pos + 1) % total_file_frames;
        }
        producer.push_i32(&buf_i32[..remaining * target_ch]);
        frame_idx += remaining as u64;
        counters.captured_frames.store(frame_idx, Ordering::Relaxed);
        counters.tick_heartbeat();

        if !cfg.fast_mock {
            let target = Duration::from_secs_f64((frame_idx as f64) / f64::from(sr));
            while !stop.load(Ordering::Relaxed) {
                let elapsed = started.elapsed();
                if elapsed >= target {
                    break;
                }
                thread::sleep((target - elapsed).min(Duration::from_millis(20)));
                if check_mock_test_conditions(cfg, stop, presence_check, &mut last_presence_check)?
                {
                    break;
                }
            }
        }
    }
    Ok(())
}

fn negotiate_alsa_format(hwp: &HwParams, wanted: SampleFormat) -> Result<Format, String> {
    let candidates: &[Format] = match wanted {
        SampleFormat::S16LE => &[Format::s16()],
        SampleFormat::S24LE => &[Format::s24_3(), Format::s24(), Format::s32()],
        SampleFormat::S32LE => &[Format::s32(), Format::s24()],
    };
    for &fmt in candidates {
        if hwp.set_format(fmt).is_ok() {
            return Ok(fmt);
        }
    }
    Err(format!(
        "ALSA device does not support sample format {}",
        wanted.as_str()
    ))
}

/// Re-anchor `AlsaXrunClock` after this much steady XRUN-free capture so USB
/// microphone crystal drift (±30–100 ppm) stays bounded below ~0.5 ms (rev1-F7).
const XRUN_CLOCK_REANCHOR_INTERVAL: Duration = Duration::from_secs(5);
/// Only re-anchor when the stream is caught up within this tolerance of nominal rate,
/// so a mid-stall ALSA backlog is never prematurely discarded before an imminent XRUN.
const XRUN_CLOCK_STEADY_TOLERANCE_S: f64 = 0.05;

struct AlsaXrunClock {
    sample_rate_hz: u32,
    channels: usize,
    stream_origin: Instant,
    frames_since_origin: u64,
    anchored: bool,
}

impl AlsaXrunClock {
    fn new(sample_rate_hz: u32, channels: usize) -> Self {
        Self::new_at(sample_rate_hz, channels, Instant::now())
    }

    fn new_at(sample_rate_hz: u32, channels: usize, origin: Instant) -> Self {
        Self {
            sample_rate_hz,
            channels,
            stream_origin: origin,
            frames_since_origin: 0,
            anchored: false,
        }
    }

    fn note_frames(&mut self, frames: u64) {
        self.note_frames_at(frames, Instant::now());
    }

    fn note_frames_at(&mut self, frames: u64, now: Instant) {
        if frames == 0 {
            return;
        }
        // Anchor on the first non-zero audio packet after start or XRUN recovery so
        // USB Audio Class startup latency (often 60-150 ms) never permanently disables
        // the 5 s steady-stream crystal-drift re-anchor (rev2-F4).
        if !self.anchored {
            self.stream_origin = now;
            self.frames_since_origin = 0;
            self.anchored = true;
            return;
        }
        self.frames_since_origin = self.frames_since_origin.saturating_add(frames);
        let elapsed = now.duration_since(self.stream_origin);
        if elapsed >= XRUN_CLOCK_REANCHOR_INTERVAL {
            let expected = (elapsed.as_secs_f64() * f64::from(self.sample_rate_hz)).round() as u64;
            let steady_tol =
                (XRUN_CLOCK_STEADY_TOLERANCE_S * f64::from(self.sample_rate_hz)).round() as u64;
            if expected.abs_diff(self.frames_since_origin) <= steady_tol {
                self.stream_origin = now;
                self.frames_since_origin = 0;
            }
        }
    }

    fn estimate_xrun_lost_frames(&mut self, now: Instant) -> u64 {
        let expected_frames = (now.duration_since(self.stream_origin).as_secs_f64()
            * f64::from(self.sample_rate_hz))
        .round() as u64;
        let lost_frames = expected_frames.saturating_sub(self.frames_since_origin);
        self.stream_origin = now;
        self.frames_since_origin = 0;
        self.anchored = false;
        lost_frames
    }

    fn recover_and_record_xrun(
        &mut self,
        pcm: &PCM,
        err: alsa::Error,
        producer: &mut SampleProducer,
        counters: &Arc<CaptureCounters>,
    ) -> Result<(), CaptureError> {
        counters.overruns.fetch_add(1, Ordering::Relaxed);
        pcm.try_recover(err, true)
            .map_err(|e| classify_alsa_error("ALSA XRUN recovery failed", e))?;
        // After ESTRPIPE resume, PCM may already be Running; only start when Prepared (A1-F12).
        if pcm.state() == State::Prepared {
            pcm.start()
                .map_err(|e| classify_alsa_error("ALSA restart after XRUN failed", e))?;
        }
        let lost_frames = self.estimate_xrun_lost_frames(Instant::now());
        producer.record_xrun(lost_frames * (self.channels as u64));
        Ok(())
    }
}

fn classify_alsa_error(context: &str, err: alsa::Error) -> CaptureError {
    let errno = err.errno();
    let msg = format!("{context} (errno={errno}): {err}");
    if errno == libc::EBUSY {
        CaptureError::DeviceBusy(msg)
    } else if errno == libc::ENODEV || errno == libc::ENOENT {
        CaptureError::DeviceRemoved(msg)
    } else {
        CaptureError::Fatal(msg)
    }
}

/// Wait for capture frames to become readable with a bounded timeout so `stop`
/// (SIGTERM or stall detector) is always honored promptly even if the USB device hangs.
/// Returns `Ok(true)` when frames are ready, `Ok(false)` when `stop` was set.
///
/// Per N-8, `pcm.wait()` timeouts do NOT advance `captured_frames` or `heartbeat_seq`:
/// only arriving audio frames prove capture liveness.
fn wait_alsa_ready(
    pcm: &PCM,
    stop: &Arc<AtomicBool>,
    producer: &mut SampleProducer,
    counters: &Arc<CaptureCounters>,
    xrun_clock: &mut AlsaXrunClock,
) -> Result<bool, CaptureError> {
    while !stop.load(Ordering::Relaxed) {
        match pcm.wait(Some(ALSA_WAIT_TIMEOUT_MS)) {
            Ok(true) => return Ok(true),
            Ok(false) => continue,
            Err(err) => {
                let errno = err.errno();
                if errno == libc::EPIPE || errno == libc::ESTRPIPE {
                    xrun_clock.recover_and_record_xrun(pcm, err, producer, counters)?;
                } else if errno == libc::EINTR {
                    continue;
                } else {
                    return Err(classify_alsa_error("ALSA wait error", err));
                }
            }
        }
    }
    Ok(false)
}

fn handle_alsa_read_error(
    pcm: &PCM,
    err: alsa::Error,
    producer: &mut SampleProducer,
    counters: &Arc<CaptureCounters>,
    xrun_clock: &mut AlsaXrunClock,
) -> Result<(), CaptureError> {
    let errno = err.errno();
    if errno == libc::EPIPE || errno == libc::ESTRPIPE {
        xrun_clock.recover_and_record_xrun(pcm, err, producer, counters)
    } else if errno == libc::EINTR || errno == libc::EAGAIN || errno == libc::EWOULDBLOCK {
        Ok(())
    } else {
        Err(classify_alsa_error("ALSA readi error", err))
    }
}

fn open_alsa_pcm(cfg: &RecorderConfig) -> Result<(PCM, Format), CaptureError> {
    // Open non-blocking so neither `open()` nor `readi()` can block forever on a hung device.
    let pcm = PCM::new(&cfg.device, Direction::Capture, true)
        .map_err(|e| classify_alsa_error(&format!("ALSA open {} failed", cfg.device), e))?;

    let negotiated_fmt = {
        let hwp =
            HwParams::any(&pcm).map_err(|e| classify_alsa_error("ALSA HwParams::any failed", e))?;
        hwp.set_access(Access::RWInterleaved)
            .map_err(|e| classify_alsa_error("ALSA set_access failed", e))?;
        let fmt = negotiate_alsa_format(&hwp, cfg.sample_format).map_err(CaptureError::Fatal)?;
        hwp.set_channels(cfg.capture_channels).map_err(|e| {
            classify_alsa_error(
                &format!("ALSA set_channels({}) failed", cfg.capture_channels),
                e,
            )
        })?;
        hwp.set_rate(cfg.sample_rate_hz, ValueOr::Nearest)
            .map_err(|e| {
                classify_alsa_error(&format!("ALSA set_rate({}) failed", cfg.sample_rate_hz), e)
            })?;
        let _ = hwp.set_buffer_time_near(500_000, ValueOr::Nearest);
        let _ = hwp.set_period_size_near(cfg.chunk_frames as alsa::pcm::Frames, ValueOr::Nearest);
        pcm.hw_params(&hwp)
            .map_err(|e| classify_alsa_error("ALSA hw_params apply failed", e))?;

        let actual_rate = hwp
            .get_rate()
            .map_err(|e| classify_alsa_error("ALSA get_rate failed", e))?;
        if actual_rate != cfg.sample_rate_hz {
            return Err(CaptureError::Fatal(format!(
                "ALSA device {} negotiated {} Hz instead of requested {} Hz",
                cfg.device, actual_rate, cfg.sample_rate_hz
            )));
        }
        let actual_ch = hwp
            .get_channels()
            .map_err(|e| classify_alsa_error("ALSA get_channels failed", e))?;
        if actual_ch != cfg.capture_channels {
            return Err(CaptureError::Fatal(format!(
                "ALSA device {} negotiated {} channels instead of requested {}",
                cfg.device, actual_ch, cfg.capture_channels
            )));
        }
        fmt
    };

    pcm.prepare()
        .map_err(|e| classify_alsa_error("ALSA prepare failed", e))?;
    Ok((pcm, negotiated_fmt))
}

fn run_alsa_capture_with_opened(
    cfg: &RecorderConfig,
    opened: Option<(PCM, Format)>,
    producer: &mut SampleProducer,
    stop: &Arc<AtomicBool>,
    counters: &Arc<CaptureCounters>,
    max_frames: Option<u64>,
) -> Result<(), CaptureError> {
    let (pcm, negotiated_fmt) = match opened {
        Some(pair) => pair,
        None => open_alsa_pcm(cfg)?,
    };
    pcm.start()
        .map_err(|e| classify_alsa_error("ALSA start failed", e))?;

    let ch = cfg.capture_channels as usize;
    let chunk_frames = cfg.chunk_frames;
    let mut frame_idx = 0u64;
    let mut xrun_clock = AlsaXrunClock::new(cfg.sample_rate_hz, ch);

    if negotiated_fmt == Format::s16() {
        let io = pcm
            .io_i16()
            .map_err(|e| classify_alsa_error("ALSA io_i16 failed", e))?;
        let mut buf = vec![0i16; chunk_frames * ch];
        while !stop.load(Ordering::Relaxed) {
            if let Some(limit) = max_frames {
                if frame_idx >= limit {
                    break;
                }
            }
            if !wait_alsa_ready(&pcm, stop, producer, counters, &mut xrun_clock)? {
                break;
            }
            match io.readi(&mut buf) {
                Ok(n) if n > 0 => {
                    producer.push_i16(&buf[..n * ch]);
                    xrun_clock.note_frames(n as u64);
                    frame_idx += n as u64;
                    counters.captured_frames.store(frame_idx, Ordering::Relaxed);
                    counters.tick_heartbeat();
                }
                Ok(_) => {}
                Err(err) => {
                    handle_alsa_read_error(&pcm, err, producer, counters, &mut xrun_clock)?;
                }
            }
        }
    } else if negotiated_fmt == Format::s24_3() {
        let io = pcm.io_bytes();
        let mut raw = vec![0u8; chunk_frames * ch * 3];
        let mut unpacked = vec![0i32; chunk_frames * ch];
        while !stop.load(Ordering::Relaxed) {
            if let Some(limit) = max_frames {
                if frame_idx >= limit {
                    break;
                }
            }
            if !wait_alsa_ready(&pcm, stop, producer, counters, &mut xrun_clock)? {
                break;
            }
            match io.readi(&mut raw) {
                Ok(n) if n > 0 => {
                    let samples = n * ch;
                    unpack_s24_3le(&raw[..samples * 3], &mut unpacked[..samples]);
                    producer.push_i32(&unpacked[..samples]);
                    xrun_clock.note_frames(n as u64);
                    frame_idx += n as u64;
                    counters.captured_frames.store(frame_idx, Ordering::Relaxed);
                    counters.tick_heartbeat();
                }
                Ok(_) => {}
                Err(err) => {
                    handle_alsa_read_error(&pcm, err, producer, counters, &mut xrun_clock)?;
                }
            }
        }
    } else {
        let io = pcm
            .io_i32()
            .map_err(|e| classify_alsa_error("ALSA io_i32 failed", e))?;
        let mut buf = vec![0i32; chunk_frames * ch];
        while !stop.load(Ordering::Relaxed) {
            if let Some(limit) = max_frames {
                if frame_idx >= limit {
                    break;
                }
            }
            if !wait_alsa_ready(&pcm, stop, producer, counters, &mut xrun_clock)? {
                break;
            }
            match io.readi(&mut buf) {
                Ok(n) if n > 0 => {
                    let samples = n * ch;
                    match (cfg.sample_format, negotiated_fmt) {
                        // ALSA S24_LE carries 24-bit signed audio in low 3 bytes with zero top byte.
                        (SampleFormat::S24LE, fmt) if fmt == Format::s24() => {
                            normalize_s24_le(&mut buf[..samples]);
                        }
                        // S24LE mic negotiated S32_LE -> top 24 bits hold the 24-bit audio.
                        (SampleFormat::S24LE, fmt) if fmt == Format::s32() => {
                            shift_s32_to_s24(&mut buf[..samples]);
                        }
                        // S32LE mic fell back to ALSA S24_LE -> sign-extend & scale to 32-bit.
                        (SampleFormat::S32LE, fmt) if fmt == Format::s24() => {
                            shift_s24_to_s32(&mut buf[..samples]);
                        }
                        // S32LE + Format::s32() -> keep full 32-bit PCM intact (FLAC shifts >> 8 later).
                        _ => {}
                    }
                    producer.push_i32(&buf[..samples]);
                    xrun_clock.note_frames(n as u64);
                    frame_idx += n as u64;
                    counters.captured_frames.store(frame_idx, Ordering::Relaxed);
                    counters.tick_heartbeat();
                }
                Ok(_) => {}
                Err(err) => {
                    handle_alsa_read_error(&pcm, err, producer, counters, &mut xrun_clock)?;
                }
            }
        }
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ring::create_sample_ring;
    use crate::wav::WavWriter;

    #[test]
    fn unpacks_s24_3le_positive_and_negative_extremes() {
        // +1, -1 (0xFFFFFF), +8388607 (0x7FFFFF), -8388608 (0x800000)
        let raw: [u8; 12] = [
            0x01, 0x00, 0x00, // +1
            0xFF, 0xFF, 0xFF, // -1
            0xFF, 0xFF, 0x7F, // +8_388_607
            0x00, 0x00, 0x80, // -8_388_608
        ];
        let mut out = [0i32; 4];
        unpack_s24_3le(&raw, &mut out);
        assert_eq!(out, [1, -1, 8_388_607, -8_388_608]);
    }

    #[test]
    fn normalizes_alsa_s24_le_zero_padded_negative_samples() {
        // Linux ALSA S24_LE leaves bits 24..31 as 0x00 for negative values:
        // -1 is 0x00FF_FFFF, -8_388_608 is 0x0080_0000, +1 is 0x0000_0001
        let mut samples = [0x0000_0001, 0x00FF_FFFF, 0x0080_0000, 0x007F_FFFF];
        normalize_s24_le(&mut samples);
        assert_eq!(samples, [1, -1, -8_388_608, 8_388_607]);
    }

    #[test]
    fn shifts_between_s32_and_s24_preserve_sign() {
        let mut s32 = [256, -256, 0x7FFF_FF00, i32::MIN];
        shift_s32_to_s24(&mut s32);
        assert_eq!(s32, [1, -1, 8_388_607, -8_388_608]);

        let mut s24_zero_padded = [0x0000_0001, 0x00FF_FFFF, 0x0080_0000];
        shift_s24_to_s32(&mut s24_zero_padded);
        assert_eq!(s24_zero_padded, [256, -256, i32::MIN]);
    }

    #[test]
    fn stereo_mock_sine_emits_distinct_channels() {
        // Channel 0 (440 Hz) and channel 1 (1000 Hz inverted) must differ significantly
        let diffs = (0..480u64)
            .filter(|&i| mock_sine_sample_i16(i, 48_000) != mock_aux_sample_i16(i, 48_000))
            .count();
        assert!(diffs > 400, "stereo mock channels must be distinct");
    }

    #[test]
    fn run_mock_file_fast_mock_loops_cleanly_without_drops() {
        let tmp = tempfile::tempdir().unwrap();
        let wav_path = tmp.path().join("src.wav");
        let mut w = WavWriter::create(&wav_path, 48_000, 1, SampleFormat::S16LE).unwrap();
        let pattern: Vec<i32> = (0..1024).map(|i| ((i % 200) - 100) * 100).collect();
        w.write_interleaved(&pattern).unwrap();
        w.finish().unwrap();

        let cfg = RecorderConfig {
            mock_source: true,
            mock_file: Some(wav_path),
            fast_mock: true,
            sample_rate_hz: 48_000,
            capture_channels: 1,
            sample_format: SampleFormat::S16LE,
            chunk_frames: 512,
            ..Default::default()
        };

        let (mut prod, mut cons) = create_sample_ring(SampleFormat::S16LE, 4096);
        let stop = Arc::new(AtomicBool::new(false));
        let counters = Arc::new(CaptureCounters::default());

        let stop_c = Arc::clone(&stop);
        let counters_c = Arc::clone(&counters);
        let cfg_c = cfg.clone();
        let handle = thread::spawn(move || {
            run_capture(&cfg_c, &mut prod, &stop_c, &counters_c, Some(10_000))
        });

        let mut received = Vec::new();
        let mut scratch = Vec::new();
        while received.len() < 10_000 {
            let n = cons.pop_into_i32(&mut scratch, 2048, 1);
            if n > 0 {
                received.extend_from_slice(&scratch);
            } else if cons.is_abandoned() {
                break;
            } else {
                thread::sleep(Duration::from_millis(1));
            }
        }
        handle.join().unwrap().expect("run_mock_file");
        assert_eq!(
            cons.dropped_samples(),
            0,
            "fast_mock file must not drop samples"
        );
        assert_eq!(received.len(), 10_000);
        for (i, &s) in received.iter().enumerate() {
            assert_eq!(s, pattern[i % pattern.len()], "mismatch at frame {i}");
        }
    }

    #[test]
    fn f7_xrun_clock_does_not_accumulate_usb_quartz_drift() {
        let sr = 48_000u32;
        let origin = Instant::now();
        // Simulate 10 hours of continuous XRUN-free recording with ±50 ppm USB crystal drift
        // followed by a 100 ms stall before XRUN recovery.
        for ppm in [-50.0f64, 50.0f64] {
            let mut clock = AlsaXrunClock::new_at(sr, 1, origin);
            let actual_rate = f64::from(sr) * (1.0 + ppm * 1e-6);
            let mut total_frames_f = 0.0f64;
            let mut total_frames_u = 0u64;
            // Advance in 1 s ticks for 10 hours (36_000 s)
            for sec in 1u64..=36_000 {
                total_frames_f += actual_rate;
                let target = total_frames_f.round() as u64;
                let chunk = target - total_frames_u;
                total_frames_u = target;
                clock.note_frames_at(chunk, origin + Duration::from_secs(sec));
            }
            // Now a 100 ms stall occurs before XRUN recovery.
            let xrun_at = origin + Duration::from_secs(36_000) + Duration::from_millis(100);
            let lost_frames = clock.estimate_xrun_lost_frames(xrun_at);
            let lost_s = (lost_frames as f64) / f64::from(sr);
            assert!(
                (lost_s - 0.100).abs() < 0.010,
                "ppm={ppm}: expected ~0.100s lost after 10 h steady stream + 100 ms stall, got {lost_s:.4}s ({lost_frames} frames)"
            );
        }
    }

    #[test]
    fn rev2_f4_xrun_clock_handles_usb_startup_latency_above_50ms() {
        let sr = 384_000u32;
        let origin = Instant::now();
        let startup_delay = Duration::from_millis(80);
        // Simulate USB mic taking 80 ms after pcm.start() to deliver its first packet,
        // then streaming steadily for 10 h at ±50 ppm crystal drift before a 250 ms XRUN,
        // and repeating the same 80 ms restart latency after XRUN recovery.
        for ppm in [-50.0f64, 50.0f64] {
            let mut clock = AlsaXrunClock::new_at(sr, 1, origin);
            let actual_rate = f64::from(sr) * (1.0 + ppm * 1e-6);

            let mut phase_start = origin;
            for cycle in 0..2 {
                let first_packet = phase_start + startup_delay;
                let mut total_frames_f = 0.0f64;
                let mut total_frames_u = 0u64;
                // First USB period (~10.67 ms = 4096 frames) arrives after 80 ms startup latency.
                clock.note_frames_at(4096, first_packet);
                for sec in 1u64..=36_000 {
                    total_frames_f += actual_rate;
                    let target = total_frames_f.round() as u64;
                    let chunk = target - total_frames_u;
                    total_frames_u = target;
                    clock.note_frames_at(chunk, first_packet + Duration::from_secs(sec));
                }
                let xrun_at =
                    first_packet + Duration::from_secs(36_000) + Duration::from_millis(250);
                let lost_frames = clock.estimate_xrun_lost_frames(xrun_at);
                let lost_s = (lost_frames as f64) / f64::from(sr);
                assert!(
                    (lost_s - 0.250).abs() < 0.015,
                    "cycle={cycle} ppm={ppm}: 80 ms USB startup latency must not disable 5 s drift re-anchor; expected ~0.250s, got {lost_s:.4}s"
                );
                phase_start = xrun_at;
            }
        }
    }
}
