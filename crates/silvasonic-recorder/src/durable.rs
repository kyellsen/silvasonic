//! Durable segment promotion (`fsync(file)` -> atomic `rename` -> `fsync(dir)`),
//! workspace layout, xattr target tagging, and startup orphan rescue (Ruling S-1).
//!
//! Design invariants:
//! - A file is renamed into `data/<stream>/` ONLY after `fsync` of that file
//!   returned success in this process; then `data/<stream>/` is synced.
//! - One persistent mover thread per stream (`silva-mover-<stream>`) takes closed
//!   segments from an unbounded FIFO queue and promotes them in order, blocking as
//!   long as storage takes (no sync timeout, no cap, no queue drops, no leaked thread).
//! - The writer thread hands a closed segment to the mover and returns at once.
//! - A failed `fsync` leaves the file in `.buffer/<stream>/`, logs once, counts it,
//!   and moves on; this run never syncs that file again.
//! - Orphan rescue at the next start is the one way leftover files in `.buffer/`
//!   reach `data/`; files and scratch files of the active `run_id` are never touched.

use std::collections::{HashMap, HashSet, VecDeque};
use std::ffi::CString;
use std::fs::{self, File, OpenOptions};
use std::io::{ErrorKind, Read, Seek, SeekFrom, Write};
use std::os::fd::AsRawFd;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant, UNIX_EPOCH};

use serde_json::json;

use crate::clock::{format_segment_stamp, now_utc_parts, parse_rfc3339_unix_secs};
use crate::config::OutputFormat;
use crate::contracts::{parse_segment_filename, OutputFormatKind};
use crate::ffi_flac::{
    open_file_reader, verify_or_rescue_flac_with_opener, FlacHeaderInfo, FlacRescueDamage,
    FlacRescueResult, ReaderOpener, TailLoss,
};
use crate::logging;

const XATTR_TARGET: &str = "user.silvasonic.target";

/// Build the collision-proof v0.6+ segment filename:
/// `YYYY-MM-DDTHH-MM-SSZ_{dur}s_{run_id}_{seq:08d}[_unsynced].{flac|wav}`.
pub fn build_segment_filename(
    start_unix_secs: i64,
    segment_duration_s: u32,
    run_id: &str,
    seq: u64,
    clock_synced: bool,
    format: OutputFormat,
) -> String {
    let stamp = format_segment_stamp(start_unix_secs);
    let unsynced = if clock_synced { "" } else { "_unsynced" };
    let ext = format.extension();
    format!("{stamp}_{segment_duration_s}s_{run_id}_{seq:08}{unsynced}.{ext}")
}

/// Strictly validate a Silvasonic segment filename (ASCII, no path separators,
/// exact v0.6+ pattern `YYYY-MM-DDTHH-MM-SSZ_<dur>s_<8hex>_<8digits>[_unsynced].(flac|wav)`).
pub fn is_valid_segment_filename(name: &str) -> bool {
    if !name.is_ascii() || name.contains('/') || name.contains('\\') || name.contains('\0') {
        return false;
    }
    let stem = if let Some(s) = name.strip_suffix(".flac") {
        s
    } else if let Some(s) = name.strip_suffix(".wav") {
        s
    } else {
        return false;
    };
    let core = stem.strip_suffix("_unsynced").unwrap_or(stem);
    let parts: Vec<&str> = core.split('_').collect();
    if parts.len() != 4 {
        return false;
    }
    let (stamp, dur, run_id, seq) = (parts[0], parts[1], parts[2], parts[3]);

    // YYYY-MM-DDTHH-MM-SSZ (20 bytes)
    let sb = stamp.as_bytes();
    if sb.len() != 20
        || sb[4] != b'-'
        || sb[7] != b'-'
        || sb[10] != b'T'
        || sb[13] != b'-'
        || sb[16] != b'-'
        || sb[19] != b'Z'
    {
        return false;
    }
    for &idx in &[0, 1, 2, 3, 5, 6, 8, 9, 11, 12, 14, 15, 17, 18] {
        if !sb[idx].is_ascii_digit() {
            return false;
        }
    }

    // <digits>s
    let Some(dur_digits) = dur.strip_suffix('s') else {
        return false;
    };
    if dur_digits.is_empty() || !dur_digits.bytes().all(|b| b.is_ascii_digit()) {
        return false;
    }

    // 8 lowercase hex chars
    if run_id.len() != 8
        || !run_id
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return false;
    }

    // 8 decimal digits
    if seq.len() != 8 || !seq.bytes().all(|b| b.is_ascii_digit()) {
        return false;
    }

    true
}

/// Parse `{run_id}_{seq:08}.part.{ext}` or `{run_id}_{seq:08}.{ext}` buffer filenames.
fn parse_buffer_run_seq(file_name: &str) -> Option<(String, u64, OutputFormat)> {
    let (stem, fmt) = if let Some(s) = file_name.strip_suffix(".part.flac") {
        (s, OutputFormat::Flac)
    } else if let Some(s) = file_name.strip_suffix(".part.wav") {
        (s, OutputFormat::Wav)
    } else if let Some(s) = file_name.strip_suffix(".flac") {
        (s, OutputFormat::Flac)
    } else {
        (file_name.strip_suffix(".wav")?, OutputFormat::Wav)
    };
    let (run_id, seq_str) = stem.split_once('_')?;
    if run_id.len() != 8
        || !run_id
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return None;
    }
    if seq_str.is_empty() || !seq_str.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let seq = seq_str.parse::<u64>().ok()?;
    Some((run_id.to_string(), seq, fmt))
}

/// Check that a recorded target filename belongs to `part_file_name` when the
/// orphan carries the `{run_id}_{seq}[.part].{ext}` buffer naming scheme.
fn orphan_matches_target(part_file_name: &str, target_name: &str) -> bool {
    let Some((run_id, seq, _)) = parse_buffer_run_seq(part_file_name) else {
        return false;
    };
    let stem = target_name
        .strip_suffix(".flac")
        .or_else(|| target_name.strip_suffix(".wav"))
        .unwrap_or(target_name);
    let core = stem.strip_suffix("_unsynced").unwrap_or(stem);
    core.ends_with(&format!("_{run_id}_{seq:08}"))
}

/// Ensure `<workspace>/.buffer/{raw,processed}` and `<workspace>/data/{raw,processed}` exist.
pub fn init_workspace(workspace: &Path) -> Result<(), String> {
    for sub in [
        ".buffer/raw",
        ".buffer/processed",
        "data/raw",
        "data/processed",
    ] {
        let dir = workspace.join(sub);
        fs::create_dir_all(&dir).map_err(|e| format!("failed to create {}: {e}", dir.display()))?;
    }
    Ok(())
}

/// Set `user.silvasonic.target` xattr on a buffered segment (best-effort).
pub fn set_target_xattr(path: &Path, target_name: &str) -> bool {
    let Ok(c_path) = CString::new(path.to_string_lossy().as_bytes()) else {
        return false;
    };
    let Ok(c_name) = CString::new(XATTR_TARGET) else {
        return false;
    };
    let val = target_name.as_bytes();
    // SAFETY: valid C strings and byte buffer passed to Linux `setxattr(2)`.
    let rc = unsafe {
        libc::setxattr(
            c_path.as_ptr(),
            c_name.as_ptr(),
            val.as_ptr() as *const libc::c_void,
            val.len(),
            0,
        )
    };
    rc == 0
}

/// Read `user.silvasonic.target` xattr if present and valid.
pub fn get_target_xattr(path: &Path) -> Option<String> {
    let c_path = CString::new(path.to_string_lossy().as_bytes()).ok()?;
    let c_name = CString::new(XATTR_TARGET).ok()?;
    let mut buf = [0u8; 512];
    // SAFETY: valid pointers and buffer length passed to `getxattr(2)`.
    let n = unsafe {
        libc::getxattr(
            c_path.as_ptr(),
            c_name.as_ptr(),
            buf.as_mut_ptr() as *mut libc::c_void,
            buf.len(),
        )
    };
    if n <= 0 {
        return None;
    }
    let raw = std::str::from_utf8(&buf[..n as usize]).ok()?;
    if is_valid_segment_filename(raw) {
        Some(raw.to_string())
    } else {
        None
    }
}

enum LinkMoveOutcome {
    /// Hard-linked `dst` to `src`; `src` still exists until caller removes it after dir sync.
    Linked,
    /// Fallback `fs::rename(src, dst)` when filesystem does not support hard links.
    Renamed,
    AlreadyExists,
    Error(std::io::Error),
}

fn link_or_move_without_overwrite(src: &Path, dst: &Path) -> LinkMoveOutcome {
    match fs::hard_link(src, dst) {
        Ok(()) => LinkMoveOutcome::Linked,
        Err(e) if e.kind() == ErrorKind::AlreadyExists => LinkMoveOutcome::AlreadyExists,
        Err(_) => {
            if dst.exists() {
                return LinkMoveOutcome::AlreadyExists;
            }
            match fs::rename(src, dst) {
                Ok(()) => LinkMoveOutcome::Renamed,
                Err(e) => LinkMoveOutcome::Error(e),
            }
        }
    }
}

fn read_magic4_with_opener(
    path: &Path,
    open_reader: &ReaderOpener,
) -> Result<[u8; 4], std::io::Error> {
    let mut magic = [0u8; 4];
    let mut f = open_reader(path)?;
    match f.read_exact(&mut magic) {
        Ok(()) => Ok(magic),
        Err(e) if e.kind() == ErrorKind::UnexpectedEof => Ok([0u8; 4]),
        Err(e) => Err(e),
    }
}

fn meta_mtime_unix_s(meta: &fs::Metadata) -> f64 {
    meta.modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_secs_f64())
        .unwrap_or_else(|| now_utc_parts().0 as f64)
}

/// Inspect a RIFF/WAVE file; if it holds at least one PCM frame, verify or repair
/// its RIFF/data chunk sizes against the actual payload size. Returns
/// `Ok(Some((sample_rate_hz, frames, was_repaired)))`, `Ok(None)` if corrupt/empty,
/// or `Err(msg)` on I/O errors (C-2, C-3).
fn verify_or_finalize_wav(path: &Path) -> Result<Option<(u32, u64, bool)>, String> {
    let mut ro = File::open(path).map_err(|e| format!("open {}: {e}", path.display()))?;
    let file_len = ro
        .metadata()
        .map_err(|e| format!("stat {}: {e}", path.display()))?
        .len();
    if file_len < 44 {
        return Ok(None);
    }
    let header_read = file_len.min(4096) as usize;
    let mut buf = vec![0u8; header_read];
    match ro.read_exact(&mut buf) {
        Ok(()) => {}
        Err(e) if e.kind() == ErrorKind::UnexpectedEof => return Ok(None),
        Err(e) => return Err(format!("read {}: {e}", path.display())),
    }
    drop(ro);
    if &buf[0..4] != b"RIFF" || &buf[8..12] != b"WAVE" {
        return Ok(None);
    }

    let mut offset = 12usize;
    let mut sample_rate_hz = 0u32;
    let mut channels = 0u32;
    let mut bits_per_sample = 0u16;
    let mut data_size_offset: Option<usize> = None;

    while offset + 8 <= buf.len() {
        let id = &buf[offset..offset + 4];
        let size = u32::from_le_bytes(buf[offset + 4..offset + 8].try_into().unwrap()) as usize;
        let body_start = offset + 8;
        if id == b"fmt " && body_start + 16 <= buf.len() {
            let fmt = &buf[body_start..body_start + 16];
            if u16::from_le_bytes([fmt[0], fmt[1]]) != 1 {
                return Ok(None);
            }
            channels = u32::from(u16::from_le_bytes([fmt[2], fmt[3]]));
            sample_rate_hz = u32::from_le_bytes([fmt[4], fmt[5], fmt[6], fmt[7]]);
            bits_per_sample = u16::from_le_bytes([fmt[14], fmt[15]]);
        } else if id == b"data" {
            data_size_offset = Some(offset + 4);
            break;
        }
        let next = body_start.saturating_add(size).saturating_add(size & 1);
        if next <= offset {
            break;
        }
        offset = next;
    }

    let Some(data_sz_off) = data_size_offset else {
        return Ok(None);
    };
    if sample_rate_hz == 0 || channels == 0 || !matches!(bits_per_sample, 16 | 24 | 32) {
        return Ok(None);
    }
    let data_start = (data_sz_off + 4) as u64;
    if file_len <= data_start {
        return Ok(None);
    }
    let frame_bytes = u64::from(channels) * u64::from(bits_per_sample / 8);
    let raw_pcm_bytes = file_len - data_start;
    let whole_frames = raw_pcm_bytes / frame_bytes;
    if whole_frames == 0 {
        return Ok(None);
    }
    let whole_bytes = whole_frames * frame_bytes;
    let target_len = data_start + whole_bytes;
    let data_u32 = u32::try_from(whole_bytes).unwrap_or(u32::MAX);
    let riff_u32 = u32::try_from(target_len.saturating_sub(8)).unwrap_or(u32::MAX);
    let recorded_riff = u32::from_le_bytes(buf[4..8].try_into().unwrap());
    let recorded_data = u32::from_le_bytes(buf[data_sz_off..data_sz_off + 4].try_into().unwrap());

    let needs_truncate = target_len < file_len;
    let needs_header = recorded_riff != riff_u32 || recorded_data != data_u32;
    if !needs_truncate && !needs_header {
        return Ok(Some((sample_rate_hz, whole_frames, false)));
    }

    let mut file = OpenOptions::new()
        .read(true)
        .write(true)
        .open(path)
        .map_err(|e| format!("open {}: {e}", path.display()))?;
    if needs_truncate {
        file.set_len(target_len)
            .map_err(|e| format!("truncate {}: {e}", path.display()))?;
    }
    if needs_header {
        file.seek(SeekFrom::Start(4))
            .map_err(|e| format!("seek {}: {e}", path.display()))?;
        file.write_all(&riff_u32.to_le_bytes())
            .map_err(|e| format!("write RIFF size {}: {e}", path.display()))?;
        file.seek(SeekFrom::Start(data_sz_off as u64))
            .map_err(|e| format!("seek data size {}: {e}", path.display()))?;
        file.write_all(&data_u32.to_le_bytes())
            .map_err(|e| format!("write data size {}: {e}", path.display()))?;
        file.flush()
            .map_err(|e| format!("flush {}: {e}", path.display()))?;
    }
    Ok(Some((sample_rate_hz, whole_frames, true)))
}

/// Inspect a RIFF/WAVE orphan; if it holds at least one PCM frame, patch
/// unfinalized RIFF/data chunk sizes in place and return `Ok(Some((sample_rate_hz, frames)))`.
/// Returns `Ok(None)` if unrecoverable/corrupt, or `Err(msg)` on I/O errors so the orphan
/// stays in `.buffer/` for retry on the next start (C-3).
fn finalize_partial_wav(path: &Path) -> Result<Option<(u32, u64)>, String> {
    verify_or_finalize_wav(path).map(|opt| opt.map(|(sr, frames, _)| (sr, frames)))
}

fn sanitize_recovered_name(orig_name: &str, ext_override: Option<&str>) -> String {
    let base = Path::new(orig_name)
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_else(|| "orphan".to_string());
    let rewritten = match ext_override {
        Some("flac") => {
            if let Some(stem) = base.strip_suffix(".part.flac") {
                format!("{stem}.flac")
            } else if base.ends_with(".flac") {
                base
            } else {
                format!("{base}.flac")
            }
        }
        Some("wav") => {
            if let Some(stem) = base.strip_suffix(".part.wav") {
                format!("{stem}.wav")
            } else if base.ends_with(".wav") {
                base
            } else {
                format!("{base}.wav")
            }
        }
        _ => base,
    };
    let clean: String = rewritten
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-') {
                c
            } else {
                '_'
            }
        })
        .collect();
    let trimmed = clean.trim_start_matches('.');
    if trimmed.is_empty() {
        "orphan".to_string()
    } else {
        trimmed.to_string()
    }
}

enum RescueMoveErr {
    Sync(String),
    Io(std::io::Error),
}

impl std::fmt::Display for RescueMoveErr {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Sync(msg) => f.write_str(msg),
            Self::Io(err) => err.fmt(f),
        }
    }
}

/// Move `src` into `<workspace>/data/recovered/` under a guaranteed-unique name,
/// syncing both destination file and `recovered_dir` before removing `src` (R1 / M-3).
fn move_to_recovered(
    src: &Path,
    recovered_dir: &Path,
    stream: &str,
    orig_name: &str,
    ext_override: Option<&str>,
    sync_fn: &dyn Fn(&Path, bool) -> Result<(), String>,
) -> Result<PathBuf, RescueMoveErr> {
    fs::create_dir_all(recovered_dir).map_err(RescueMoveErr::Io)?;
    sync_fn(src, false).map_err(RescueMoveErr::Sync)?;
    let clean = sanitize_recovered_name(orig_name, ext_override);
    let stamp = format_segment_stamp(now_utc_parts().0);
    for attempt in 0..10_000u32 {
        let candidate = if attempt == 0 {
            format!("{stamp}_{stream}_{clean}")
        } else {
            format!("{stamp}_{stream}_{attempt}_{clean}")
        };
        let dst = recovered_dir.join(&candidate);
        match link_or_move_without_overwrite(src, &dst) {
            LinkMoveOutcome::Linked => {
                if let Err(err) = sync_fn(recovered_dir, true) {
                    let _ = fs::remove_file(&dst);
                    return Err(RescueMoveErr::Sync(err));
                }
                let _ = fs::remove_file(src);
                return Ok(dst);
            }
            LinkMoveOutcome::Renamed => {
                if let Err(err) = sync_fn(recovered_dir, true) {
                    let _ = fs::rename(&dst, src);
                    return Err(RescueMoveErr::Sync(err));
                }
                return Ok(dst);
            }
            LinkMoveOutcome::AlreadyExists => continue,
            LinkMoveOutcome::Error(err) => return Err(RescueMoveErr::Io(err)),
        }
    }
    Err(RescueMoveErr::Io(std::io::Error::new(
        ErrorKind::AlreadyExists,
        "exhausted unique names in recovered/",
    )))
}

#[allow(clippy::too_many_arguments)]
fn derive_rescued_target_name(
    orig_mtime_s: f64,
    file_name: &str,
    valid_xattr: Option<&str>,
    format: OutputFormat,
    sample_rate_hz: u32,
    decoded_frames: u64,
    flac_info: Option<&FlacHeaderInfo>,
    configured_segment_duration_s: Option<u32>,
    shared_stamps: &mut HashMap<(String, u64), (i64, bool)>,
    _host_clock_synced: &dyn Fn() -> bool,
) -> Option<String> {
    let expected_suffix = format!(".{}", format.extension());
    if let Some(xattr) = valid_xattr {
        if xattr.ends_with(&expected_suffix) {
            return Some(xattr.to_string());
        }
    }

    let (run_id, seq, _) = parse_buffer_run_seq(file_name)?;
    let audio_dur_s = if sample_rate_hz > 0 {
        (decoded_frames as f64) / f64::from(sample_rate_hz)
    } else {
        0.0
    };

    let tag_start = flac_info
        .and_then(|i| i.tag("SILVASONIC_STARTED_AT"))
        .and_then(parse_rfc3339_unix_secs);
    let tag_synced = flac_info
        .and_then(|i| i.tag("SILVASONIC_CLOCK_SYNCED"))
        .and_then(|v| match v {
            "true" => Some(true),
            "false" => Some(false),
            _ => None,
        });

    let key = (run_id.clone(), seq);
    let (start_unix_secs, clock_synced) = if let (Some(ts), Some(sy)) = (tag_start, tag_synced) {
        shared_stamps.entry(key).or_insert((ts, sy));
        (ts, sy)
    } else if let Some(&cached) = shared_stamps.get(&key) {
        cached
    } else {
        let start = tag_start.unwrap_or_else(|| (orig_mtime_s - audio_dur_s).round() as i64);
        // Unknown capture-time clock sync fails closed as `_unsynced` (C-5):
        // never label an orphan by the rescue-time host clock state.
        let synced = tag_synced.unwrap_or(false);
        shared_stamps.insert(key, (start, synced));
        (start, synced)
    };

    let duration_s = configured_segment_duration_s
        .or_else(|| {
            flac_info.and_then(|i| {
                if i.total_samples > 0 && i.sample_rate_hz > 0 {
                    let est = ((i.total_samples as f64) / f64::from(i.sample_rate_hz)).round();
                    if est >= 1.0 && est <= f64::from(u32::MAX) {
                        Some(est as u32)
                    } else {
                        None
                    }
                } else {
                    None
                }
            })
        })
        .unwrap_or_else(|| audio_dur_s.ceil().max(1.0) as u32);

    Some(build_segment_filename(
        start_unix_secs,
        duration_s,
        &run_id,
        seq,
        clock_synced,
        format,
    ))
}

fn is_confirmed_empty_file(meta: &std::io::Result<fs::Metadata>) -> bool {
    matches!(meta, Ok(m) if m.is_file() && m.len() == 0)
}

fn move_to_unique_collision(
    src: &Path,
    orig_path: &Path,
    file_name: &str,
    sync_fn: &dyn Fn(&Path, bool) -> Result<(), String>,
) -> Result<PathBuf, RescueMoveErr> {
    for n in 0u32..10_000 {
        let candidate_name = if n == 0 {
            format!("{file_name}.collision")
        } else {
            format!("{file_name}.{n}.collision")
        };
        let candidate = orig_path.with_file_name(candidate_name);
        match link_or_move_without_overwrite(src, &candidate) {
            LinkMoveOutcome::Linked => {
                if let Some(dir) = candidate.parent() {
                    if let Err(err) = sync_fn(dir, true) {
                        let _ = fs::remove_file(&candidate);
                        return Err(RescueMoveErr::Sync(err));
                    }
                }
                let _ = fs::remove_file(src);
                return Ok(candidate);
            }
            LinkMoveOutcome::Renamed => {
                if let Some(dir) = candidate.parent() {
                    if let Err(err) = sync_fn(dir, true) {
                        let _ = fs::rename(&candidate, src);
                        return Err(RescueMoveErr::Sync(err));
                    }
                }
                return Ok(candidate);
            }
            LinkMoveOutcome::AlreadyExists => continue,
            LinkMoveOutcome::Error(err) => return Err(RescueMoveErr::Io(err)),
        }
    }
    Err(RescueMoveErr::Io(std::io::Error::new(
        std::io::ErrorKind::AlreadyExists,
        format!("exhausted unique .collision names for {file_name}"),
    )))
}

/// Summary of startup/restart orphan rescue (C-1 / H-1 / M-2 / R4 / R5 / R9).
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct RescueReport {
    pub rescued_damaged_segments: u64,
    pub rescued_replaced_frames: u64,
    pub rescued_replaced_ms: u64,
    pub rescued_dropped_tail_frames: u64,
    pub rescued_dropped_tail_ms: u64,
    pub rescue_io_errors: u64,
    pub failed_syncs: u64,
}

impl RescueReport {
    pub fn record_io_error(&mut self) {
        self.rescue_io_errors = self.rescue_io_errors.saturating_add(1);
    }

    pub fn record_failed_sync(&mut self) {
        self.failed_syncs = self.failed_syncs.saturating_add(1);
        self.rescue_io_errors = self.rescue_io_errors.saturating_add(1);
    }

    pub fn merge(&mut self, other: &RescueReport) {
        self.rescued_damaged_segments = self
            .rescued_damaged_segments
            .saturating_add(other.rescued_damaged_segments);
        self.rescued_replaced_frames = self
            .rescued_replaced_frames
            .saturating_add(other.rescued_replaced_frames);
        self.rescued_replaced_ms = self
            .rescued_replaced_ms
            .saturating_add(other.rescued_replaced_ms);
        self.rescued_dropped_tail_frames = self
            .rescued_dropped_tail_frames
            .saturating_add(other.rescued_dropped_tail_frames);
        self.rescued_dropped_tail_ms = self
            .rescued_dropped_tail_ms
            .saturating_add(other.rescued_dropped_tail_ms);
        self.rescue_io_errors = self.rescue_io_errors.saturating_add(other.rescue_io_errors);
        self.failed_syncs = self.failed_syncs.saturating_add(other.failed_syncs);
    }

    pub fn record_damage(&mut self, damage: FlacRescueDamage, sample_rate_hz: u32) {
        if damage.is_damaged() {
            self.rescued_damaged_segments = self.rescued_damaged_segments.saturating_add(1);
            self.rescued_replaced_frames = self
                .rescued_replaced_frames
                .saturating_add(damage.replaced_frames);
            let ms = ((damage.replaced_frames as f64 * 1000.0) / f64::from(sample_rate_hz.max(1)))
                .round() as u64;
            self.rescued_replaced_ms = self.rescued_replaced_ms.saturating_add(ms);
            if let Some(TailLoss::Exact(dropped)) = damage.dropped_tail {
                self.rescued_dropped_tail_frames =
                    self.rescued_dropped_tail_frames.saturating_add(dropped);
                let tail_ms =
                    ((dropped as f64 * 1000.0) / f64::from(sample_rate_hz.max(1))).round() as u64;
                self.rescued_dropped_tail_ms = self.rescued_dropped_tail_ms.saturating_add(tail_ms);
            }
        }
    }
}

fn dropped_tail_log_fields(
    damage: FlacRescueDamage,
    sr: u32,
) -> (serde_json::Value, serde_json::Value) {
    match damage.dropped_tail {
        Some(TailLoss::Exact(n)) => {
            let s = ((n as f64 / f64::from(sr.max(1))) * 1000.0).round() / 1000.0;
            (json!(n), json!(s))
        }
        Some(TailLoss::Unknown) => (json!("unknown"), json!(null)),
        None => (json!(null), json!(null)),
    }
}

fn files_have_identical_bytes(a: &Path, b: &Path) -> std::io::Result<bool> {
    let ma = fs::metadata(a)?;
    let mb = fs::metadata(b)?;
    if !ma.is_file() || !mb.is_file() || ma.len() != mb.len() {
        return Ok(false);
    }
    let ha = crate::sha256::sha256_file(a)?;
    let hb = crate::sha256::sha256_file(b)?;
    Ok(ha == hb)
}

/// Result of stoppable workspace orphan rescue: damage/error counters plus the set of
/// `(run_id, format)` pairs promoted into `data/` during this pass (F2, F4).
#[derive(Debug, Clone, Default)]
pub struct RescueOutcome {
    pub report: RescueReport,
    pub promoted_runs: Vec<(String, OutputFormatKind)>,
}

fn record_promoted_run(promoted_runs: &mut Vec<(String, OutputFormatKind)>, target_name: &str) {
    if let Ok(parsed) = parse_segment_filename(target_name) {
        if let Some(ext) = parsed.extension {
            let pair = (parsed.run_id, ext);
            if !promoted_runs.contains(&pair) {
                promoted_runs.push(pair);
            }
        }
    }
}

fn record_rescue_failed_sync(
    orig_path: &Path,
    report: &mut RescueReport,
    failed_syncs: Option<&FailedSyncSet>,
) {
    report.record_failed_sync();
    if let Some(fs_set) = failed_syncs {
        fs_set.record(orig_path.to_path_buf());
    }
}

fn record_rescue_move_err(
    orig_path: &Path,
    err: &RescueMoveErr,
    report: &mut RescueReport,
    failed_syncs: Option<&FailedSyncSet>,
) {
    match err {
        RescueMoveErr::Sync(_) => record_rescue_failed_sync(orig_path, report, failed_syncs),
        RescueMoveErr::Io(_) => report.record_io_error(),
    }
}

#[allow(clippy::too_many_arguments)]
fn promote_or_preserve_collision(
    src_to_move: &Path,
    orig_path: &Path,
    data_dir: &Path,
    stream: &str,
    file_name: &str,
    target_name: &str,
    remove_orig_on_success: bool,
    damage: Option<(FlacRescueDamage, u32)>,
    report: &mut RescueReport,
    promoted_runs: &mut Vec<(String, OutputFormatKind)>,
    failed_syncs: Option<&FailedSyncSet>,
    sync_fn: &dyn Fn(&Path, bool) -> Result<(), String>,
) {
    // R1 / M-3 / R5: sync the replacement copy BEFORE linking it into `data/` or removing
    // `orig_path`; count and remember any failed sync so this process does not re-sync it.
    if let Err(err) = sync_fn(src_to_move, false) {
        if remove_orig_on_success && orig_path != src_to_move {
            let _ = fs::remove_file(src_to_move);
        }
        record_rescue_failed_sync(orig_path, report, failed_syncs);
        logging::warning(
            "workspace.orphan_rescue_io_error",
            &[
                ("stream", json!(stream)),
                ("filename", json!(file_name)),
                ("error", json!(err)),
            ],
        );
        return;
    }

    let dst = data_dir.join(target_name);
    match link_or_move_without_overwrite(src_to_move, &dst) {
        outcome @ (LinkMoveOutcome::Linked | LinkMoveOutcome::Renamed) => {
            // R1 / M-3 / R5: sync `data_dir` BEFORE removing the original orphan. If dir sync
            // fails, roll back the link/rename, keep the orphan in `.buffer/`, count the failed
            // sync, and remember the orphan path so this process does not re-sync it.
            if let Err(err) = sync_fn(data_dir, true) {
                match outcome {
                    LinkMoveOutcome::Linked => {
                        let _ = fs::remove_file(&dst);
                        if remove_orig_on_success && orig_path != src_to_move {
                            let _ = fs::remove_file(src_to_move);
                        }
                    }
                    LinkMoveOutcome::Renamed => {
                        if remove_orig_on_success && orig_path != src_to_move {
                            let _ = fs::remove_file(&dst);
                        } else {
                            let _ = fs::rename(&dst, src_to_move);
                        }
                    }
                    _ => {}
                }
                record_rescue_failed_sync(orig_path, report, failed_syncs);
                logging::warning(
                    "workspace.orphan_rescue_io_error",
                    &[
                        ("stream", json!(stream)),
                        ("filename", json!(file_name)),
                        ("error", json!(err)),
                    ],
                );
                return;
            }
            if matches!(outcome, LinkMoveOutcome::Linked) {
                let _ = fs::remove_file(src_to_move);
            }
            if remove_orig_on_success && orig_path != src_to_move {
                let _ = fs::remove_file(orig_path);
            }
            record_promoted_run(promoted_runs, target_name);
            if let Some((dmg, sr)) = damage.filter(|(d, _)| d.is_damaged()) {
                report.record_damage(dmg, sr);
                let replaced_s =
                    ((dmg.replaced_frames as f64 / f64::from(sr.max(1))) * 1000.0).round() / 1000.0;
                let (dropped_tail_val, dropped_tail_s_val) = dropped_tail_log_fields(dmg, sr);
                logging::warning(
                    "workspace.orphan_rescued_damaged",
                    &[
                        ("stream", json!(stream)),
                        ("filename", json!(target_name)),
                        ("decode_errors", json!(dmg.decode_errors)),
                        ("replaced_frames", json!(dmg.replaced_frames)),
                        ("replaced_s", json!(replaced_s)),
                        ("dropped_tail_frames", dropped_tail_val),
                        ("dropped_tail_s", dropped_tail_s_val),
                        ("header_mismatch", json!(dmg.header_mismatch)),
                    ],
                );
            } else if damage.is_some_and(|(d, _)| d.clean_tail_cut) {
                logging::info(
                    "workspace.orphan_rescued",
                    &[
                        ("stream", json!(stream)),
                        ("filename", json!(target_name)),
                        ("tail", json!("truncated")),
                    ],
                );
            } else {
                logging::info(
                    "workspace.orphan_rescued",
                    &[("stream", json!(stream)), ("filename", json!(target_name))],
                );
            }
        }
        LinkMoveOutcome::AlreadyExists => {
            // R8 crash point 5: if a previous rescue already promoted the exact same
            // bytes into `data/<stream>/<target_name>` and crashed before unlinking its
            // `.buffer/` source, confirm `dst` + `data_dir` are synced and clean up the
            // leftover source without creating a duplicate `.collision` file.
            if matches!(files_have_identical_bytes(src_to_move, &dst), Ok(true)) {
                if let Err(err) = sync_fn(&dst, false).and_then(|()| sync_fn(data_dir, true)) {
                    if remove_orig_on_success && orig_path != src_to_move {
                        let _ = fs::remove_file(src_to_move);
                    }
                    record_rescue_failed_sync(orig_path, report, failed_syncs);
                    logging::warning(
                        "workspace.orphan_rescue_io_error",
                        &[
                            ("stream", json!(stream)),
                            ("filename", json!(file_name)),
                            ("error", json!(err)),
                        ],
                    );
                    return;
                }
                let _ = fs::remove_file(src_to_move);
                if remove_orig_on_success && orig_path != src_to_move {
                    let _ = fs::remove_file(orig_path);
                }
                record_promoted_run(promoted_runs, target_name);
                logging::info(
                    "workspace.orphan_already_promoted",
                    &[("stream", json!(stream)), ("filename", json!(target_name))],
                );
                return;
            }
            match move_to_unique_collision(src_to_move, orig_path, file_name, sync_fn) {
                Ok(kept) => {
                    if remove_orig_on_success && orig_path != src_to_move {
                        let _ = fs::remove_file(orig_path);
                    }
                    if let Some((dmg, sr)) = damage.filter(|(d, _)| d.is_damaged()) {
                        report.record_damage(dmg, sr);
                    }
                    logging::warning(
                        "workspace.orphan_name_taken",
                        &[
                            ("stream", json!(stream)),
                            ("filename", json!(target_name)),
                            ("kept", json!(kept.display().to_string())),
                        ],
                    );
                }
                Err(err) => {
                    if remove_orig_on_success && orig_path != src_to_move {
                        let _ = fs::remove_file(src_to_move);
                    }
                    record_rescue_move_err(orig_path, &err, report, failed_syncs);
                    logging::warning(
                        "workspace.orphan_move_failed",
                        &[
                            ("stream", json!(stream)),
                            ("filename", json!(file_name)),
                            ("error", json!(err.to_string())),
                        ],
                    );
                }
            }
        }
        LinkMoveOutcome::Error(err) => {
            if remove_orig_on_success && orig_path != src_to_move {
                let _ = fs::remove_file(src_to_move);
            }
            report.record_io_error();
            logging::warning(
                "workspace.orphan_move_failed",
                &[
                    ("stream", json!(stream)),
                    ("filename", json!(file_name)),
                    ("error", json!(err.to_string())),
                ],
            );
        }
    }
}

/// Parse the creator `run_id` from a rescue scratch filename: `.rescue_<run_id>_<seq>.flac.tmp`.
fn parse_scratch_tmp_run_id(file_name: &str) -> Option<&str> {
    let rest = file_name.strip_prefix(".rescue_")?;
    let body = rest.strip_suffix(".flac.tmp")?;
    let (run_id, seq_str) = body.split_once('_')?;
    if run_id.len() != 8
        || !run_id
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return None;
    }
    if seq_str.is_empty() || !seq_str.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    Some(run_id)
}

/// Rescue leftover files in `.buffer/{raw,processed}` on startup (R4).
///
/// Data Capture Integrity (A1-F1, C-1, C-3, R4):
/// - Never touches files or scratch files belonging to `active_run_id`.
/// - Deletes stale `.rescue_<other_run_id>_*.flac.tmp` scratch files at the start of rescue.
/// - Removes ONLY 0-byte empty files.
/// - Preserves `.collision` files untouched for human inspection.
/// - Any non-empty unfinished FLAC segment is finished (re-encoded into a valid
///   FLAC with exact `STREAMINFO.total_samples` and MD5) and promoted under the
///   segment name it would have had (via xattr, Vorbis tags, or mtime minus
///   decoded audio duration). Already-valid FLACs are promoted without re-encoding.
/// - Every file promoted into `data/` is synced first, then linked/renamed, then
///   `data/<stream>/` is synced before removing the source (R1).
/// - Damaged FLACs keep their exact timeline via zero-filled stretches, carry
///   `SILVASONIC_RESCUED_REPLACED_FRAMES=<N>` / `SILVASONIC_RESCUED_DROPPED_TAIL_FRAMES`,
///   log a warning, and increment the returned [`RescueReport`] damage counters.
/// - Unfinished WAV orphans have their RIFF/data headers finalized and are promoted.
/// - Any non-empty file whose segment name cannot be derived, or that cannot be
///   decoded as audio, is NEVER deleted: it is preserved under a unique name in
///   `<workspace>/data/recovered/` beside the stream data directories.
/// - Storage I/O errors during rescue keep the orphan in `.buffer/` for next start.
pub fn rescue_orphans(workspace: &Path) -> RescueReport {
    rescue_orphans_for_run(workspace, None, None)
}

/// Like [`rescue_orphans`], using `configured_segment_duration_s` when deriving
/// segment names for orphans that carry no target xattr.
pub fn rescue_orphans_with_duration(
    workspace: &Path,
    configured_segment_duration_s: Option<u32>,
) -> RescueReport {
    rescue_orphans_for_run(workspace, None, configured_segment_duration_s)
}

/// Ref-counted set of `run_id`s currently active in a workspace (live recording session
/// and/or segments still queued or in-flight inside a workspace's [`DurableMover`] threads).
///
/// Orphan rescue queries this set so files and scratch files belonging to the running
/// session or an earlier reloaded/unplugged session still queued in a mover are never
/// touched (R4, F1).
#[derive(Debug, Default)]
pub struct ActiveRunSet {
    counts: Mutex<HashMap<String, usize>>,
}

impl ActiveRunSet {
    pub fn new() -> Arc<Self> {
        Arc::new(Self::default())
    }

    /// Pin `run_id` as active until the returned guard is dropped.
    pub fn acquire(self: &Arc<Self>, run_id: impl Into<String>) -> ActiveRunGuard {
        let run_id = run_id.into();
        let mut g = self.counts.lock().unwrap_or_else(|e| e.into_inner());
        *g.entry(run_id.clone()).or_insert(0) += 1;
        ActiveRunGuard {
            set: Arc::clone(self),
            run_id,
        }
    }

    pub fn contains(&self, run_id: &str) -> bool {
        self.counts
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .contains_key(run_id)
    }
}

/// RAII guard keeping one reference to a `run_id` inside an [`ActiveRunSet`].
pub struct ActiveRunGuard {
    set: Arc<ActiveRunSet>,
    run_id: String,
}

impl Drop for ActiveRunGuard {
    fn drop(&mut self) {
        let mut g = self.set.counts.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(count) = g.get_mut(&self.run_id) {
            if *count <= 1 {
                g.remove(&self.run_id);
            } else {
                *count -= 1;
            }
        }
    }
}

/// Process-wide set of `.buffer/<stream>/*.part.*` paths whose `fsync` failed in this
/// process (R5, L2).
///
/// A file whose `fsync` returned an error stays in `.buffer/` and must never be synced again
/// in the same process (even after a device replug or config remove/restore); only a fresh
/// process start rescues and promotes it.
#[derive(Debug, Default)]
pub struct FailedSyncSet {
    paths: Mutex<HashSet<PathBuf>>,
}

impl FailedSyncSet {
    pub fn new() -> Arc<Self> {
        Arc::new(Self::default())
    }

    pub fn record(&self, path: PathBuf) {
        self.paths
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .insert(path);
    }

    pub fn contains(&self, path: &Path) -> bool {
        self.paths
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .contains(path)
    }
}

/// Like [`rescue_orphans_with_duration`], identifying orphans against `active_run_id`
/// so files and scratch copies belonging to the running run are never touched (R4).
pub fn rescue_orphans_for_run(
    workspace: &Path,
    active_run_id: Option<&str>,
    configured_segment_duration_s: Option<u32>,
) -> RescueReport {
    let warn_gate = CacheAdviceWarningGate::new_const();
    rescue_orphans_with_hooks(
        workspace,
        active_run_id,
        None,
        None,
        configured_segment_duration_s,
        None,
        &open_file_reader,
        &crate::clock::is_clock_synced,
        None,
        &advise_dontneed_file,
        &warn_gate,
    )
    .report
}

/// Like [`rescue_orphans_for_run`], skipping every `run_id` currently live or queued in
/// `active_runs` (F1).
pub fn rescue_orphans_for_active_runs(
    workspace: &Path,
    active_run_id: Option<&str>,
    active_runs: &ActiveRunSet,
    configured_segment_duration_s: Option<u32>,
) -> RescueReport {
    rescue_orphans_for_active_runs_stoppable(
        workspace,
        active_run_id,
        active_runs,
        configured_segment_duration_s,
        None,
    )
    .report
}

/// Off-capture-path workspace orphan rescue honoring a cooperative `stop` flag between
/// files and returning both damage counters and promoted `(run_id, format)` pairs (F2, F4).
pub fn rescue_orphans_for_active_runs_stoppable(
    workspace: &Path,
    active_run_id: Option<&str>,
    active_runs: &ActiveRunSet,
    configured_segment_duration_s: Option<u32>,
    stop: Option<&AtomicBool>,
) -> RescueOutcome {
    let warn_gate = CacheAdviceWarningGate::new_const();
    rescue_orphans_with_hooks(
        workspace,
        active_run_id,
        Some(active_runs),
        None,
        configured_segment_duration_s,
        stop,
        &open_file_reader,
        &crate::clock::is_clock_synced,
        None,
        &advise_dontneed_file,
        &warn_gate,
    )
}

/// Like [`rescue_orphans_for_active_runs_stoppable`], also skipping any `.buffer/` file whose
/// `fsync` already failed in this process (R5, L2).
pub fn rescue_orphans_for_active_runs_with_failed(
    workspace: &Path,
    active_run_id: Option<&str>,
    active_runs: &ActiveRunSet,
    failed_syncs: &FailedSyncSet,
    configured_segment_duration_s: Option<u32>,
    stop: Option<&AtomicBool>,
) -> RescueOutcome {
    let warn_gate = CacheAdviceWarningGate::new_const();
    rescue_orphans_for_active_runs_with_failed_and_gate(
        workspace,
        active_run_id,
        active_runs,
        failed_syncs,
        configured_segment_duration_s,
        stop,
        &warn_gate,
    )
}

/// Like [`rescue_orphans_for_active_runs_with_failed`], sharing `cache_advice_warned` with
/// the run's live movers so `segment.cache_advice_failed` is emitted at most once per run.
pub fn rescue_orphans_for_active_runs_with_failed_and_gate(
    workspace: &Path,
    active_run_id: Option<&str>,
    active_runs: &ActiveRunSet,
    failed_syncs: &FailedSyncSet,
    configured_segment_duration_s: Option<u32>,
    stop: Option<&AtomicBool>,
    cache_advice_warned: &CacheAdviceWarningGate,
) -> RescueOutcome {
    rescue_orphans_with_hooks(
        workspace,
        active_run_id,
        Some(active_runs),
        Some(failed_syncs),
        configured_segment_duration_s,
        stop,
        &open_file_reader,
        &crate::clock::is_clock_synced,
        None,
        &advise_dontneed_file,
        cache_advice_warned,
    )
}

/// Like [`rescue_orphans_for_run`], accepting an injected `sync_fn` for deterministic testing (R1, R8).
pub fn rescue_orphans_with_sync_fn(
    workspace: &Path,
    active_run_id: Option<&str>,
    configured_segment_duration_s: Option<u32>,
    sync_fn: &dyn Fn(&Path, bool) -> Result<(), String>,
) -> RescueReport {
    let warn_gate = CacheAdviceWarningGate::new_const();
    rescue_orphans_with_hooks(
        workspace,
        active_run_id,
        None,
        None,
        configured_segment_duration_s,
        None,
        &open_file_reader,
        &crate::clock::is_clock_synced,
        Some(sync_fn),
        &advise_dontneed_file,
        &warn_gate,
    )
    .report
}

/// Like [`rescue_orphans_for_run`], accepting an injected page-cache `advise_fn` and warning gate
/// for deterministic fault testing (R1, R3).
pub fn rescue_orphans_with_advise_fn(
    workspace: &Path,
    active_run_id: Option<&str>,
    configured_segment_duration_s: Option<u32>,
    advise_fn: &dyn Fn(&File) -> Result<(), i32>,
    cache_advice_warned: &CacheAdviceWarningGate,
) -> RescueReport {
    rescue_orphans_with_hooks(
        workspace,
        active_run_id,
        None,
        None,
        configured_segment_duration_s,
        None,
        &open_file_reader,
        &crate::clock::is_clock_synced,
        None,
        advise_fn,
        cache_advice_warned,
    )
    .report
}

#[cfg(test)]
pub(crate) fn rescue_orphans_with_opener(
    workspace: &Path,
    configured_segment_duration_s: Option<u32>,
    open_reader: &ReaderOpener,
) -> RescueReport {
    let warn_gate = CacheAdviceWarningGate::new_const();
    rescue_orphans_with_hooks(
        workspace,
        None,
        None,
        None,
        configured_segment_duration_s,
        None,
        open_reader,
        &crate::clock::is_clock_synced,
        None,
        &advise_dontneed_file,
        &warn_gate,
    )
    .report
}

fn is_run_protected(
    run_id: &str,
    active_run_id: Option<&str>,
    active_runs: Option<&ActiveRunSet>,
) -> bool {
    active_run_id == Some(run_id) || active_runs.is_some_and(|set| set.contains(run_id))
}

type SyncHook<'a> = &'a dyn Fn(&Path, bool) -> Result<(), String>;

#[allow(clippy::too_many_arguments)]
fn rescue_orphans_with_hooks(
    workspace: &Path,
    active_run_id: Option<&str>,
    active_runs: Option<&ActiveRunSet>,
    failed_syncs: Option<&FailedSyncSet>,
    configured_segment_duration_s: Option<u32>,
    stop: Option<&AtomicBool>,
    open_reader: &ReaderOpener,
    host_clock_synced: &dyn Fn() -> bool,
    sync_fn: Option<SyncHook<'_>>,
    advise_fn: &dyn Fn(&File) -> Result<(), i32>,
    cache_advice_warned: &CacheAdviceWarningGate,
) -> RescueOutcome {
    let mut outcome = RescueOutcome::default();
    let report = &mut outcome.report;
    let promoted_runs = &mut outcome.promoted_runs;
    let recovered_dir = workspace.join("data").join("recovered");
    let mut shared_stamps: HashMap<(String, u64), (i64, bool)> = HashMap::new();
    let scratch_run_id = active_run_id
        .map(str::to_string)
        .unwrap_or_else(generate_run_id);

    for stream in ["raw", "processed"] {
        if stop.is_some_and(|s| s.load(Ordering::Acquire)) {
            break;
        }
        let stream_sync = |p: &Path, is_dir: bool| -> Result<(), String> {
            if let Some(custom) = sync_fn {
                custom(p, is_dir)
            } else {
                let fname = p
                    .file_name()
                    .map(|n| n.to_string_lossy().into_owned())
                    .unwrap_or_default();
                fsync_path_with_advice(p, is_dir, stream, &fname, advise_fn, cache_advice_warned)
            }
        };
        let sync_fn: &dyn Fn(&Path, bool) -> Result<(), String> = &stream_sync;
        let buf_dir = workspace.join(".buffer").join(stream);
        let data_dir = workspace.join("data").join(stream);
        let Ok(entries) = fs::read_dir(&buf_dir) else {
            continue;
        };
        let mut paths: Vec<PathBuf> = entries
            .flatten()
            .filter(|e| !e.file_type().map(|ft| ft.is_dir()).unwrap_or(false))
            .map(|e| e.path())
            .collect();
        paths.sort();

        // Pass 1 (R4, F1): at rescue start, delete stale scratch files belonging to another run id
        // and never touch scratch files belonging to any protected run.
        let mut orphan_paths: Vec<PathBuf> = Vec::with_capacity(paths.len());
        for path in paths {
            if stop.is_some_and(|s| s.load(Ordering::Acquire)) {
                break;
            }
            let Some(file_name) = path.file_name().map(|n| n.to_string_lossy().into_owned()) else {
                continue;
            };
            if let Some(scratch_run) = parse_scratch_tmp_run_id(&file_name) {
                if is_run_protected(scratch_run, active_run_id, active_runs) {
                    continue;
                }
                match fs::remove_file(&path) {
                    Ok(()) => {
                        logging::info(
                            "workspace.stale_scratch_removed",
                            &[("stream", json!(stream)), ("filename", json!(file_name))],
                        );
                    }
                    Err(err) => {
                        report.record_io_error();
                        logging::warning(
                            "workspace.stale_scratch_remove_failed",
                            &[
                                ("stream", json!(stream)),
                                ("filename", json!(file_name)),
                                ("error", json!(err.to_string())),
                            ],
                        );
                    }
                }
                continue;
            }
            orphan_paths.push(path);
        }

        // Pass 2 (R4, F1): rescue orphans whose run_id is not protected (and unparsable files).
        for (idx, path) in orphan_paths.into_iter().enumerate() {
            if stop.is_some_and(|s| s.load(Ordering::Acquire)) {
                break;
            }
            let Some(file_name) = path.file_name().map(|n| n.to_string_lossy().into_owned()) else {
                continue;
            };
            if file_name.ends_with(".collision") {
                continue;
            }
            if failed_syncs.is_some_and(|fs_set| fs_set.contains(&path)) {
                continue;
            }
            if parse_buffer_run_seq(&file_name)
                .is_some_and(|(run_id, _, _)| is_run_protected(&run_id, active_run_id, active_runs))
            {
                continue;
            }
            let meta_res = fs::metadata(&path);
            if is_confirmed_empty_file(&meta_res) {
                let _ = fs::remove_file(&path);
                logging::info(
                    "workspace.orphan_empty_removed",
                    &[("stream", json!(stream)), ("filename", json!(file_name))],
                );
                continue;
            }
            let meta = match meta_res {
                Ok(m) => m,
                Err(err) => {
                    report.record_io_error();
                    logging::warning(
                        "workspace.orphan_stat_failed",
                        &[
                            ("stream", json!(stream)),
                            ("filename", json!(file_name)),
                            ("error", json!(err.to_string())),
                        ],
                    );
                    continue;
                }
            };
            if !meta.is_file() {
                continue;
            }
            let orig_mtime_s = meta_mtime_unix_s(&meta);

            let valid_xattr = match get_target_xattr(&path) {
                Some(target_name) if orphan_matches_target(&file_name, &target_name) => {
                    Some(target_name)
                }
                Some(target_name) => {
                    logging::warning(
                        "workspace.orphan_recorded_name_foreign",
                        &[
                            ("filename", json!(file_name)),
                            ("recorded", json!(target_name)),
                        ],
                    );
                    None
                }
                None => None,
            };

            let magic = match read_magic4_with_opener(&path, open_reader) {
                Ok(m) => m,
                Err(err) => {
                    report.record_io_error();
                    logging::warning(
                        "workspace.orphan_rescue_io_error",
                        &[
                            ("stream", json!(stream)),
                            ("filename", json!(file_name)),
                            ("error", json!(err.to_string())),
                        ],
                    );
                    continue;
                }
            };
            if &magic == b"fLaC" {
                let tmp_rescued = buf_dir.join(format!(".rescue_{scratch_run_id}_{idx}.flac.tmp"));
                match verify_or_rescue_flac_with_opener(&path, &tmp_rescued, 5, open_reader) {
                    Ok(FlacRescueResult::AlreadyValid { info, frames }) => {
                        if let Some(target_name) = derive_rescued_target_name(
                            orig_mtime_s,
                            &file_name,
                            valid_xattr.as_deref(),
                            OutputFormat::Flac,
                            info.sample_rate_hz,
                            frames,
                            Some(&info),
                            configured_segment_duration_s,
                            &mut shared_stamps,
                            host_clock_synced,
                        ) {
                            promote_or_preserve_collision(
                                &path,
                                &path,
                                &data_dir,
                                stream,
                                &file_name,
                                &target_name,
                                false,
                                None,
                                report,
                                promoted_runs,
                                failed_syncs,
                                sync_fn,
                            );
                        } else {
                            match move_to_recovered(
                                &path,
                                &recovered_dir,
                                stream,
                                &file_name,
                                Some("flac"),
                                sync_fn,
                            ) {
                                Ok(rec) => logging::warning(
                                    "workspace.orphan_recovered",
                                    &[
                                        ("stream", json!(stream)),
                                        ("original", json!(file_name)),
                                        ("recovered", json!(rec.display().to_string())),
                                    ],
                                ),
                                Err(err) => {
                                    record_rescue_move_err(&path, &err, report, failed_syncs);
                                    logging::warning(
                                        "workspace.orphan_move_failed",
                                        &[
                                            ("stream", json!(stream)),
                                            ("filename", json!(file_name)),
                                            ("error", json!(err.to_string())),
                                        ],
                                    );
                                }
                            }
                        }
                        continue;
                    }
                    Ok(FlacRescueResult::Reencoded {
                        info,
                        frames,
                        damage,
                    }) => {
                        if let Some(target_name) = derive_rescued_target_name(
                            orig_mtime_s,
                            &file_name,
                            valid_xattr.as_deref(),
                            OutputFormat::Flac,
                            info.sample_rate_hz,
                            frames,
                            Some(&info),
                            configured_segment_duration_s,
                            &mut shared_stamps,
                            host_clock_synced,
                        ) {
                            promote_or_preserve_collision(
                                &tmp_rescued,
                                &path,
                                &data_dir,
                                stream,
                                &file_name,
                                &target_name,
                                true,
                                Some((damage, info.sample_rate_hz)),
                                report,
                                promoted_runs,
                                failed_syncs,
                                sync_fn,
                            );
                        } else {
                            match move_to_recovered(
                                &tmp_rescued,
                                &recovered_dir,
                                stream,
                                &file_name,
                                Some("flac"),
                                sync_fn,
                            ) {
                                Ok(rec) => {
                                    let _ = fs::remove_file(&path);
                                    if damage.is_damaged() {
                                        report.record_damage(damage, info.sample_rate_hz);
                                    }
                                    logging::warning(
                                        "workspace.orphan_recovered",
                                        &[
                                            ("stream", json!(stream)),
                                            ("original", json!(file_name)),
                                            ("recovered", json!(rec.display().to_string())),
                                            ("decode_errors", json!(damage.decode_errors)),
                                            ("replaced_frames", json!(damage.replaced_frames)),
                                        ],
                                    );
                                }
                                Err(err) => {
                                    let _ = fs::remove_file(&tmp_rescued);
                                    record_rescue_move_err(&path, &err, report, failed_syncs);
                                    logging::warning(
                                        "workspace.orphan_move_failed",
                                        &[
                                            ("stream", json!(stream)),
                                            ("filename", json!(file_name)),
                                            ("error", json!(err.to_string())),
                                        ],
                                    );
                                }
                            }
                        }
                        continue;
                    }
                    Ok(FlacRescueResult::Unrecoverable) => {
                        let _ = fs::remove_file(&tmp_rescued);
                    }
                    Err(err) => {
                        let _ = fs::remove_file(&tmp_rescued);
                        report.record_io_error();
                        logging::warning(
                            "workspace.orphan_rescue_io_error",
                            &[
                                ("stream", json!(stream)),
                                ("filename", json!(file_name)),
                                ("error", json!(err)),
                            ],
                        );
                        continue;
                    }
                }
            } else if &magic == b"RIFF" {
                match finalize_partial_wav(&path) {
                    Ok(Some((sr, frames))) => {
                        if let Some(target_name) = derive_rescued_target_name(
                            orig_mtime_s,
                            &file_name,
                            valid_xattr.as_deref(),
                            OutputFormat::Wav,
                            sr,
                            frames,
                            None,
                            configured_segment_duration_s,
                            &mut shared_stamps,
                            host_clock_synced,
                        ) {
                            promote_or_preserve_collision(
                                &path,
                                &path,
                                &data_dir,
                                stream,
                                &file_name,
                                &target_name,
                                false,
                                None,
                                report,
                                promoted_runs,
                                failed_syncs,
                                sync_fn,
                            );
                        } else {
                            match move_to_recovered(
                                &path,
                                &recovered_dir,
                                stream,
                                &file_name,
                                Some("wav"),
                                sync_fn,
                            ) {
                                Ok(rec) => logging::warning(
                                    "workspace.orphan_recovered",
                                    &[
                                        ("stream", json!(stream)),
                                        ("original", json!(file_name)),
                                        ("recovered", json!(rec.display().to_string())),
                                    ],
                                ),
                                Err(err) => {
                                    record_rescue_move_err(&path, &err, report, failed_syncs);
                                    logging::warning(
                                        "workspace.orphan_move_failed",
                                        &[
                                            ("stream", json!(stream)),
                                            ("filename", json!(file_name)),
                                            ("error", json!(err.to_string())),
                                        ],
                                    );
                                }
                            }
                        }
                        continue;
                    }
                    Ok(None) => {}
                    Err(err) => {
                        report.record_io_error();
                        logging::warning(
                            "workspace.orphan_rescue_io_error",
                            &[
                                ("stream", json!(stream)),
                                ("filename", json!(file_name)),
                                ("error", json!(err)),
                            ],
                        );
                        continue;
                    }
                }
            }

            // Any non-empty file that could not be decoded/finalized or named is preserved in recovered/.
            match move_to_recovered(&path, &recovered_dir, stream, &file_name, None, sync_fn) {
                Ok(rec) => logging::warning(
                    "workspace.orphan_recovered",
                    &[
                        ("stream", json!(stream)),
                        ("original", json!(file_name)),
                        ("recovered", json!(rec.display().to_string())),
                    ],
                ),
                Err(err) => {
                    record_rescue_move_err(&path, &err, report, failed_syncs);
                    logging::warning(
                        "workspace.orphan_move_failed",
                        &[
                            ("stream", json!(stream)),
                            ("filename", json!(file_name)),
                            ("error", json!(err.to_string())),
                        ],
                    );
                }
            }
        }
    }
    outcome
}

/// Test-only sync barrier hook (R7): when `SILVASONIC_RECORDER_TEST_SYNC_BLOCK_FILE`
/// points to an existing file, hold file `fsync` until that file is removed (recording the
/// synced filename to `SILVASONIC_RECORDER_TEST_SYNC_ENTERED_FILE` if set). Zero-cost
/// when unset in production.
fn maybe_test_block_sync(path: &Path, directory: bool) {
    if directory {
        return;
    }
    let Some(block_os) = std::env::var_os("SILVASONIC_RECORDER_TEST_SYNC_BLOCK_FILE") else {
        return;
    };
    let block_path = PathBuf::from(block_os);
    // Optional comma-separated path-substring filter (`match:<s1>[,<s2>...]`) lets tests hold
    // specific files or streams (e.g. `match:/processed/` or `match:f3a10001,/processed/`)
    // and selectively release one while keeping another held.
    let should_block = || -> bool {
        if !block_path.exists() {
            return false;
        }
        if let Ok(content) = fs::read_to_string(&block_path) {
            if let Some(spec) = content.trim().strip_prefix("match:") {
                let path_str = path.to_string_lossy();
                let needles: Vec<&str> = spec.split(',').filter(|s| !s.is_empty()).collect();
                if !needles.is_empty() && !needles.iter().any(|n| path_str.contains(n)) {
                    return false;
                }
            }
        }
        true
    };
    if !should_block() {
        return;
    }
    if let Some(entered_os) = std::env::var_os("SILVASONIC_RECORDER_TEST_SYNC_ENTERED_FILE") {
        let name = path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or_default();
        let _ = fs::write(PathBuf::from(entered_os), name);
    }
    while should_block() {
        thread::sleep(Duration::from_millis(20));
    }
}

/// Per-run (`run_id`) deduplication gate for `segment.cache_advice_failed` warnings (R1, C1).
///
/// A failed `posix_fadvise(POSIX_FADV_DONTNEED)` is never an error of the segment:
/// emit one warning event per run (carrying `run_id` when known and the errno), then silence.
#[derive(Debug, Default)]
pub struct CacheAdviceWarningGate {
    run_id: Option<String>,
    warned: AtomicBool,
    warnings_emitted: AtomicU64,
}

impl CacheAdviceWarningGate {
    pub const fn new_const() -> Self {
        Self {
            run_id: None,
            warned: AtomicBool::new(false),
            warnings_emitted: AtomicU64::new(0),
        }
    }

    pub fn new() -> Arc<Self> {
        Arc::new(Self::default())
    }

    /// Create a fresh warning gate scoped to one recording session's `run_id` (C1).
    pub fn for_run(run_id: impl Into<String>) -> Arc<Self> {
        Arc::new(Self {
            run_id: Some(run_id.into()),
            warned: AtomicBool::new(false),
            warnings_emitted: AtomicU64::new(0),
        })
    }

    /// Optional `run_id` attached to this gate.
    pub fn run_id(&self) -> Option<&str> {
        self.run_id.as_deref()
    }

    /// Emit `segment.cache_advice_failed` at most once for this run's gate. Returns `true`
    /// iff this call emitted the warning.
    pub fn warn_once(&self, stream: &str, filename: &str, errno: i32) -> bool {
        if !self.warned.swap(true, Ordering::AcqRel) {
            self.warnings_emitted.fetch_add(1, Ordering::AcqRel);
            let err_text = std::io::Error::from_raw_os_error(errno).to_string();
            if let Some(ref rid) = self.run_id {
                logging::warning(
                    "segment.cache_advice_failed",
                    &[
                        ("run_id", json!(rid)),
                        ("stream", json!(stream)),
                        ("filename", json!(filename)),
                        ("errno", json!(errno)),
                        ("error", json!(err_text)),
                    ],
                );
            } else {
                logging::warning(
                    "segment.cache_advice_failed",
                    &[
                        ("stream", json!(stream)),
                        ("filename", json!(filename)),
                        ("errno", json!(errno)),
                        ("error", json!(err_text)),
                    ],
                );
            }
            true
        } else {
            false
        }
    }

    /// Number of `segment.cache_advice_failed` warnings emitted through this gate (0 or 1).
    pub fn warnings_emitted(&self) -> u64 {
        self.warnings_emitted.load(Ordering::Acquire)
    }
}

static DEFAULT_CACHE_ADVICE_WARNED: CacheAdviceWarningGate = CacheAdviceWarningGate::new_const();

/// Injectable page-cache advice hook `(synced_file) -> Result<(), i32>` returning `Err(errno)`
/// on failure (R3).
pub type AdviseFn = Arc<dyn Fn(&File) -> Result<(), i32> + Send + Sync>;

/// Test-only cache-advice fault seam (R3): when `SILVASONIC_RECORDER_TEST_FADVISE_ERRNO`
/// holds a positive integer errno (e.g. `22` for `EINVAL`), [`advise_dontneed_file`] returns
/// `Err(errno)` without calling `posix_fadvise(2)`. Zero-cost when unset in production.
fn maybe_test_fadvise_errno() -> Option<i32> {
    let raw = std::env::var_os("SILVASONIC_RECORDER_TEST_FADVISE_ERRNO")?;
    raw.to_str()?.trim().parse::<i32>().ok().filter(|&n| n > 0)
}

/// Advise the kernel that the synced pages of `file` will not be read again
/// (`POSIX_FADV_DONTNEED`).
///
/// `posix_fadvise(2)` returns `0` on success and a positive error number directly on failure
/// (it does not set `errno`).
pub fn advise_dontneed_file(file: &File) -> Result<(), i32> {
    if let Some(errno) = maybe_test_fadvise_errno() {
        return Err(errno);
    }
    // SAFETY: `file.as_raw_fd()` is a valid open regular-file descriptor owned by `file`
    // for the duration of this syscall; `offset = 0` and `len = 0` advise the whole file.
    let rc = unsafe { libc::posix_fadvise(file.as_raw_fd(), 0, 0, libc::POSIX_FADV_DONTNEED) };
    if rc == 0 {
        Ok(())
    } else {
        Err(rc)
    }
}

/// Sync a file or directory to disk and, for regular segment files (`directory == false`),
/// advise the kernel on the **same synced file descriptor** to drop its page cache before
/// promotion (R1).
///
/// Order: `file.sync_all()` MUST return `Ok(())` before `advise_fn` runs. A failed advice
/// is never an error of the segment: it warns once via `warn_gate` and returns `Ok(())`.
pub fn fsync_path_with_advice(
    path: &Path,
    directory: bool,
    stream: &str,
    filename: &str,
    advise_fn: &dyn Fn(&File) -> Result<(), i32>,
    warn_gate: &CacheAdviceWarningGate,
) -> Result<(), String> {
    maybe_test_block_sync(path, directory);
    let file = File::open(path).map_err(|e| {
        let kind = if directory { "dir" } else { "file" };
        format!("open {kind} for fsync {}: {e}", path.display())
    })?;
    file.sync_all().map_err(|e| {
        let kind = if directory { "dir" } else { "file" };
        format!("fsync {kind} {}: {e}", path.display())
    })?;
    if !directory {
        if let Err(errno) = advise_fn(&file) {
            warn_gate.warn_once(stream, filename, errno);
        }
    }
    Ok(())
}

pub fn fsync_path(path: &Path, directory: bool) -> Result<(), String> {
    let filename = path
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_default();
    fsync_path_with_advice(
        path,
        directory,
        "segment",
        &filename,
        &advise_dontneed_file,
        &DEFAULT_CACHE_ADVICE_WARNED,
    )
}

/// Injectable `fsync` hook `(path, is_directory) -> Result<(), String>`.
pub type SyncFn = Arc<dyn Fn(&Path, bool) -> Result<(), String> + Send + Sync>;

/// Injectable `rename` hook `(src, dst) -> io::Result<()>`.
pub type RenameFn = Arc<dyn Fn(&Path, &Path) -> std::io::Result<()> + Send + Sync>;

/// Event callback delivered by a [`DurableMover`] worker thread in strict FIFO order.
pub type MoverCallback = Arc<dyn Fn(MoverEvent) + Send + Sync>;

/// Closed segment handed from the writer thread to a stream's [`DurableMover`] (R2).
#[derive(Debug, Clone)]
pub struct PromoteRequest {
    pub src: PathBuf,
    pub data_dir: PathBuf,
    pub final_name: String,
    pub size_bytes: u64,
    pub seq: u64,
}

/// Ordered completion outcome emitted by a [`DurableMover`] worker thread.
#[derive(Debug, Clone)]
pub enum MoverEvent {
    Promoted {
        seq: u64,
        final_path: PathBuf,
        final_name: String,
        size_bytes: u64,
        sync_s: f64,
    },
    SyncFailed {
        seq: u64,
        src: PathBuf,
        final_name: String,
        directory: bool,
        error: String,
    },
    RenameFailed {
        seq: u64,
        final_name: String,
        error: String,
    },
    Skipped {
        seq: u64,
    },
}

enum MoverTask {
    Promote {
        req: PromoteRequest,
        on_complete: Option<MoverCallback>,
        _run_guard: Option<ActiveRunGuard>,
        warn_gate: Option<Arc<CacheAdviceWarningGate>>,
    },
    Skip {
        seq: u64,
        on_complete: Option<MoverCallback>,
    },
}

/// Cloneable enqueue handle to a persistent [`DurableMover`] owned across sessions (F1).
#[derive(Clone)]
pub struct MoverHandle {
    shared: Arc<MoverShared>,
}

impl MoverHandle {
    pub fn enqueue_with_callback(
        &self,
        req: PromoteRequest,
        on_complete: Option<MoverCallback>,
        run_guard: Option<ActiveRunGuard>,
    ) {
        self.enqueue_with_callback_and_gate(req, on_complete, run_guard, None);
    }

    /// Enqueue a promotion request carrying a per-run [`CacheAdviceWarningGate`] so each
    /// session (`run_id`) warns at most once on cache-advice failure even across reloads (C1).
    pub fn enqueue_with_callback_and_gate(
        &self,
        req: PromoteRequest,
        on_complete: Option<MoverCallback>,
        run_guard: Option<ActiveRunGuard>,
        warn_gate: Option<Arc<CacheAdviceWarningGate>>,
    ) {
        let _ = set_target_xattr(&req.src, &req.final_name);
        let mut g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        g.queue.push_back(MoverTask::Promote {
            req,
            on_complete,
            _run_guard: run_guard,
            warn_gate,
        });
        self.shared.work_cv.notify_one();
    }

    pub fn enqueue_skip_with_callback(&self, seq: u64, on_complete: Option<MoverCallback>) {
        let mut g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        g.queue.push_back(MoverTask::Skip { seq, on_complete });
        self.shared.work_cv.notify_one();
    }
}

struct MoverState {
    queue: VecDeque<MoverTask>,
    worker_busy: bool,
    failed_syncs: u64,
    shutdown: bool,
}

struct MoverShared {
    stream_name: String,
    sync_fn: Option<SyncFn>,
    advise_fn: AdviseFn,
    cache_advice_warned: Arc<CacheAdviceWarningGate>,
    rename_fn: RenameFn,
    on_event: Option<MoverCallback>,
    state: Mutex<MoverState>,
    work_cv: Condvar,
    idle_cv: Condvar,
}

fn default_rename(src: &Path, dst: &Path) -> std::io::Result<()> {
    fs::rename(src, dst)
}

/// Sync-first durable segment mover: one persistent worker thread per stream with an
/// unbounded FIFO queue (Ruling S-1: R1, R2, R3, R5).
///
/// Guarantees:
/// - A file is renamed into `data/<stream>/` ONLY after `fsync(src)` returned `Ok(())`;
///   on the same synced file descriptor `posix_fadvise(POSIX_FADV_DONTNEED)` drops the
///   segment's page cache before rename, and then `fsync(data_dir)` runs.
/// - `enqueue()` never blocks waiting for disk sync (returns immediately to the writer).
/// - The queue has no cap and drops nothing; segments are promoted strictly in order.
/// - A failed `fsync` leaves the file in `.buffer/`, logs once, increments `failed_syncs`,
///   and moves on to the next segment without retrying the failed file in this run.
pub struct DurableMover {
    shared: Arc<MoverShared>,
    worker: Option<thread::JoinHandle<()>>,
}

impl DurableMover {
    pub fn new(stream_name: impl Into<String>) -> Self {
        Self::try_with_all_hooks(stream_name, None, None, None, None, None, false)
            .expect("failed to spawn durable mover thread")
    }

    pub fn with_sync_fn(stream_name: impl Into<String>, sync_fn: SyncFn) -> Self {
        Self::with_hooks(stream_name, sync_fn, None, None)
    }

    pub fn with_advise_fn(
        stream_name: impl Into<String>,
        advise_fn: AdviseFn,
        cache_advice_warned: Arc<CacheAdviceWarningGate>,
        on_event: Option<MoverCallback>,
    ) -> Self {
        Self::try_with_all_hooks(
            stream_name,
            None,
            Some(advise_fn),
            None,
            on_event,
            Some(cache_advice_warned),
            false,
        )
        .expect("failed to spawn durable mover thread")
    }

    pub fn with_hooks(
        stream_name: impl Into<String>,
        sync_fn: SyncFn,
        rename_fn: Option<RenameFn>,
        on_event: Option<MoverCallback>,
    ) -> Self {
        Self::try_with_hooks(stream_name, sync_fn, rename_fn, on_event)
            .expect("failed to spawn durable mover thread")
    }

    /// Spawn a sync-first durable mover thread, returning an error if thread creation fails (F8).
    pub fn try_with_hooks(
        stream_name: impl Into<String>,
        sync_fn: SyncFn,
        rename_fn: Option<RenameFn>,
        on_event: Option<MoverCallback>,
    ) -> std::io::Result<Self> {
        Self::try_with_hooks_spawn_fault(stream_name, sync_fn, rename_fn, on_event, false)
    }

    pub fn try_with_hooks_spawn_fault(
        stream_name: impl Into<String>,
        sync_fn: SyncFn,
        rename_fn: Option<RenameFn>,
        on_event: Option<MoverCallback>,
        fail_spawn: bool,
    ) -> std::io::Result<Self> {
        Self::try_with_all_hooks(
            stream_name,
            Some(sync_fn),
            None,
            rename_fn,
            on_event,
            None,
            fail_spawn,
        )
    }

    /// Full constructor allowing optional overrides for `sync_fn`, `advise_fn`, `rename_fn`,
    /// `on_event`, and a shared `cache_advice_warned` gate (R1, R3, F8).
    ///
    /// When `sync_fn` is `None`, the mover uses [`fsync_path_with_advice`] so `advise_fn`
    /// runs directly on the synced file descriptor immediately after `file.sync_all()`.
    pub fn try_with_all_hooks(
        stream_name: impl Into<String>,
        sync_fn: Option<SyncFn>,
        advise_fn: Option<AdviseFn>,
        rename_fn: Option<RenameFn>,
        on_event: Option<MoverCallback>,
        cache_advice_warned: Option<Arc<CacheAdviceWarningGate>>,
        fail_spawn: bool,
    ) -> std::io::Result<Self> {
        let name = stream_name.into();
        let shared = Arc::new(MoverShared {
            stream_name: name.clone(),
            sync_fn,
            advise_fn: advise_fn.unwrap_or_else(|| Arc::new(advise_dontneed_file)),
            cache_advice_warned: cache_advice_warned.unwrap_or_default(),
            rename_fn: rename_fn.unwrap_or_else(|| Arc::new(default_rename)),
            on_event,
            state: Mutex::new(MoverState {
                queue: VecDeque::new(),
                worker_busy: false,
                failed_syncs: 0,
                shutdown: false,
            }),
            work_cv: Condvar::new(),
            idle_cv: Condvar::new(),
        });

        let worker_shared = Arc::clone(&shared);
        let worker = if fail_spawn {
            return Err(std::io::Error::other("injected mover thread spawn failure"));
        } else {
            thread::Builder::new()
                .name(format!("silva-mover-{name}"))
                .spawn(move || mover_worker_loop(worker_shared))?
        };

        Ok(Self {
            shared,
            worker: Some(worker),
        })
    }

    /// Clone a lightweight enqueue handle for sharing a persistent mover across sessions (F1).
    pub fn handle(&self) -> MoverHandle {
        MoverHandle {
            shared: Arc::clone(&self.shared),
        }
    }

    /// Hand a closed segment over to the mover thread without waiting for sync (R2).
    pub fn enqueue(&self, req: PromoteRequest) {
        self.enqueue_with_callback(req, None, None);
    }

    /// Hand a closed segment over with a per-request completion callback and optional
    /// [`ActiveRunGuard`] keeping its `run_id` protected from rescue until handled (R2, F1).
    pub fn enqueue_with_callback(
        &self,
        req: PromoteRequest,
        on_complete: Option<MoverCallback>,
        run_guard: Option<ActiveRunGuard>,
    ) {
        let _ = set_target_xattr(&req.src, &req.final_name);
        let mut g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        g.queue.push_back(MoverTask::Promote {
            req,
            on_complete,
            _run_guard: run_guard,
            warn_gate: None,
        });
        self.shared.work_cv.notify_one();
    }

    /// Enqueue an ordered skip marker for `seq` so dual-stream journal emission stays aligned.
    pub fn enqueue_skip(&self, seq: u64) {
        self.enqueue_skip_with_callback(seq, None);
    }

    /// Enqueue an ordered skip marker routed to a per-session callback (F1).
    pub fn enqueue_skip_with_callback(&self, seq: u64, on_complete: Option<MoverCallback>) {
        let mut g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        g.queue.push_back(MoverTask::Skip { seq, on_complete });
        self.shared.work_cv.notify_one();
    }

    /// Whether the mover has no queued or in-flight work.
    pub fn is_idle(&self) -> bool {
        let g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        !g.worker_busy && g.queue.is_empty()
    }

    /// Request the worker thread to exit once its current queue drains without blocking.
    pub fn begin_shutdown(&self) {
        let mut g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        g.shutdown = true;
        self.shared.work_cv.notify_one();
    }

    /// If shutdown was requested and the mover is idle, join its worker thread and return `true`.
    pub fn try_join_if_idle(&mut self) -> bool {
        let ready = {
            let g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
            g.shutdown && !g.worker_busy && g.queue.is_empty()
        };
        if !ready {
            return false;
        }
        if let Some(handle) = self.worker.take() {
            let _ = handle.join();
        }
        true
    }

    /// Number of failed `fsync` calls recorded by this mover (R5).
    pub fn failed_syncs(&self) -> u64 {
        self.shared
            .state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .failed_syncs
    }

    /// Number of queued + in-flight tasks currently held by this mover.
    pub fn awaiting_count(&self) -> usize {
        let g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        g.queue.len() + usize::from(g.worker_busy)
    }

    /// Wait until all currently queued segments have been processed or `timeout` elapses.
    pub fn wait_idle(&self, timeout: Duration) -> bool {
        let deadline = Instant::now() + timeout;
        let mut g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        while g.worker_busy || !g.queue.is_empty() {
            let rem = deadline.saturating_duration_since(Instant::now());
            if rem.is_zero() {
                return false;
            }
            let (ng, res) = self
                .shared
                .idle_cv
                .wait_timeout(g, rem)
                .unwrap_or_else(|e| e.into_inner());
            g = ng;
            if res.timed_out() && (g.worker_busy || !g.queue.is_empty()) {
                return false;
            }
        }
        true
    }

    /// Signal no more segments will arrive and wait up to `deadline` for all queued
    /// segments to finish promoting. Joins the mover thread cleanly when finished before
    /// `deadline`; returns `false` at `deadline` without hanging if a sync is still blocked (R7).
    pub fn finish_and_wait_until(&mut self, deadline: Instant) -> bool {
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
            if let Some(handle) = self.worker.take() {
                let _ = handle.join();
            }
        }
        drained
    }
}

impl Drop for DurableMover {
    fn drop(&mut self) {
        let mut g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        g.shutdown = true;
        self.shared.work_cv.notify_one();
    }
}

fn mover_worker_loop(shared: Arc<MoverShared>) {
    loop {
        let task = {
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

        let Some(task) = task else {
            continue;
        };

        match task {
            MoverTask::Skip { seq, on_complete } => {
                if let Some(cb) = on_complete.as_ref().or(shared.on_event.as_ref()) {
                    cb(MoverEvent::Skipped { seq });
                }
            }
            MoverTask::Promote {
                req,
                on_complete,
                _run_guard,
                warn_gate,
            } => {
                let event = run_sync_first_promote(&shared, req, warn_gate.as_deref());
                if let Some(cb) = on_complete.as_ref().or(shared.on_event.as_ref()) {
                    cb(event);
                }
                drop(_run_guard);
            }
        }
    }
}

fn run_sync_first_promote(
    shared: &MoverShared,
    req: PromoteRequest,
    warn_gate: Option<&CacheAdviceWarningGate>,
) -> MoverEvent {
    let started = Instant::now();
    let dst = req.data_dir.join(&req.final_name);
    let effective_warn_gate = warn_gate.unwrap_or(&shared.cache_advice_warned);

    // Step 1 (R1): fsync file in `.buffer/` BEFORE renaming into `data/`, then advise
    // `POSIX_FADV_DONTNEED` on the same synced file descriptor before releasing it.
    let sync_file_res = match shared.sync_fn {
        Some(ref f) => f(&req.src, false),
        None => fsync_path_with_advice(
            &req.src,
            false,
            &shared.stream_name,
            &req.final_name,
            &*shared.advise_fn,
            effective_warn_gate,
        ),
    };
    if let Err(err) = sync_file_res {
        {
            let mut g = shared.state.lock().unwrap_or_else(|e| e.into_inner());
            g.failed_syncs = g.failed_syncs.saturating_add(1);
        }
        logging::error(
            "segment.sync_failed",
            &[
                ("stream", json!(shared.stream_name)),
                ("filename", json!(req.final_name)),
                ("directory", json!(false)),
                ("error", json!(err)),
            ],
        );
        return MoverEvent::SyncFailed {
            seq: req.seq,
            src: req.src,
            final_name: req.final_name,
            directory: false,
            error: err,
        };
    }

    // Step 2 (R1): atomic rename into `data/<stream>/` ONLY after `fsync(src)` succeeded.
    if let Err(err) = (shared.rename_fn)(&req.src, &dst) {
        let msg = format!("rename {} -> {}: {err}", req.src.display(), dst.display());
        logging::error(
            "segment.promote_failed",
            &[
                ("stream", json!(shared.stream_name)),
                ("filename", json!(req.final_name)),
                ("error", json!(msg)),
            ],
        );
        return MoverEvent::RenameFailed {
            seq: req.seq,
            final_name: req.final_name,
            error: msg,
        };
    }

    // Step 3 (R1): fsync destination directory `data/<stream>/`.
    let sync_dir_res = match shared.sync_fn {
        Some(ref f) => f(&req.data_dir, true),
        None => fsync_path_with_advice(
            &req.data_dir,
            true,
            &shared.stream_name,
            &req.final_name,
            &*shared.advise_fn,
            &shared.cache_advice_warned,
        ),
    };
    if let Err(err) = sync_dir_res {
        {
            let mut g = shared.state.lock().unwrap_or_else(|e| e.into_inner());
            g.failed_syncs = g.failed_syncs.saturating_add(1);
        }
        logging::error(
            "segment.sync_failed",
            &[
                ("stream", json!(shared.stream_name)),
                ("filename", json!(req.final_name)),
                ("directory", json!(true)),
                ("error", json!(err)),
            ],
        );
        return MoverEvent::SyncFailed {
            seq: req.seq,
            src: req.src,
            final_name: req.final_name,
            directory: true,
            error: err,
        };
    }

    MoverEvent::Promoted {
        seq: req.seq,
        final_path: dst,
        final_name: req.final_name,
        size_bytes: req.size_bytes,
        sync_s: started.elapsed().as_secs_f64(),
    }
}

/// Generate an 8-lowercase-hex-char run ID from `/dev/urandom` (fallback: pid+time).
pub fn generate_run_id() -> String {
    use std::io::Read;
    let mut bytes = [0u8; 4];
    if let Ok(mut f) = File::open("/dev/urandom") {
        if f.read_exact(&mut bytes).is_ok() {
            return format!(
                "{:02x}{:02x}{:02x}{:02x}",
                bytes[0], bytes[1], bytes[2], bytes[3]
            );
        }
    }
    let pid = std::process::id();
    let (secs, micros) = crate::clock::now_utc_parts();
    let mixed = pid ^ (secs as u32) ^ micros;
    format!("{mixed:08x}")
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};

    #[test]
    fn segment_filename_synced_unsynced_and_validation() {
        let synced =
            build_segment_filename(1_765_310_400, 10, "1a2b3c4d", 7, true, OutputFormat::Flac);
        assert_eq!(synced, "2025-12-09T20-00-00Z_10s_1a2b3c4d_00000007.flac");
        assert!(is_valid_segment_filename(&synced));

        let unsynced =
            build_segment_filename(1_765_310_400, 30, "deadbeef", 42, false, OutputFormat::Wav);
        assert_eq!(
            unsynced,
            "2025-12-09T20-00-00Z_30s_deadbeef_00000042_unsynced.wav"
        );
        assert!(is_valid_segment_filename(&unsynced));

        // Reject path traversal, wrong padding, uppercase hex, unknown ext
        for bad in [
            "../2025-12-09T20-00-00Z_10s_1a2b3c4d_00000007.flac",
            "2025-12-09T20-00-00Z_10s_1a2b3c4d_000007.flac",
            "2025-12-09T20-00-00Z_10s_DEADBEEF_00000007.flac",
            "2025-12-09T20-00-00Z_10s_1a2b3c4d_00000007.mp3",
            "foo/bar.flac",
            "",
        ] {
            assert!(!is_valid_segment_filename(bad), "expected invalid: {bad}");
        }
    }

    fn xattr_capable_tempdir() -> tempfile::TempDir {
        tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap())
    }

    #[test]
    fn durable_mover_syncs_file_and_dir_and_sets_xattr() {
        let tmp = xattr_capable_tempdir();
        init_workspace(tmp.path()).unwrap();
        let src = tmp.path().join(".buffer/raw/1a2b3c4d_00000000.part.flac");
        fs::write(&src, b"fLaC-test-payload").unwrap();

        let calls: Arc<Mutex<Vec<(PathBuf, bool)>>> = Arc::new(Mutex::new(Vec::new()));
        let calls_ref = Arc::clone(&calls);
        let events: Arc<Mutex<Vec<MoverEvent>>> = Arc::new(Mutex::new(Vec::new()));
        let events_ref = Arc::clone(&events);
        let mut mover = DurableMover::with_hooks(
            "raw",
            Arc::new(move |p, is_dir| {
                calls_ref.lock().unwrap().push((p.to_path_buf(), is_dir));
                Ok(())
            }),
            None,
            Some(Arc::new(move |ev| events_ref.lock().unwrap().push(ev))),
        );

        let final_name = "2025-12-09T20-00-00Z_10s_1a2b3c4d_00000000.flac";
        let probe = tmp.path().join(".buffer/raw/probe.tmp");
        fs::write(&probe, b"p").unwrap();
        let xattr_supported = set_target_xattr(&probe, final_name);
        let _ = fs::remove_file(&probe);

        mover.enqueue(PromoteRequest {
            src: src.clone(),
            data_dir: tmp.path().join("data/raw"),
            final_name: final_name.to_string(),
            size_bytes: 17,
            seq: 0,
        });
        assert!(mover.finish_and_wait_until(Instant::now() + Duration::from_secs(2)));

        let final_path = tmp.path().join("data/raw").join(final_name);
        assert!(final_path.is_file());
        assert!(!src.exists());
        assert_eq!(mover.failed_syncs(), 0);
        assert!(matches!(
            events.lock().unwrap().as_slice(),
            [MoverEvent::Promoted {
                size_bytes: 17,
                seq: 0,
                ..
            }]
        ));

        // Must have synced file first, then target dir
        let recorded = calls.lock().unwrap().clone();
        assert_eq!(
            recorded.len(),
            2,
            "expected file + dir fsync, got {recorded:?}"
        );
        assert!(!recorded[0].1, "first fsync must be the file");
        assert!(recorded[1].1, "second fsync must be the directory");
        assert_eq!(recorded[1].0, tmp.path().join("data/raw"));

        if xattr_supported {
            assert_eq!(
                get_target_xattr(&final_path).as_deref(),
                Some(final_name),
                "target xattr must be set on promoted file"
            );
        }
    }

    #[test]
    fn rescue_orphans_validates_xattr_prevents_overwrite_and_preserves_non_empty() {
        let tmp = xattr_capable_tempdir();
        init_workspace(tmp.path()).unwrap();
        let buf_raw = tmp.path().join(".buffer/raw");
        let data_raw = tmp.path().join("data/raw");
        let recovered = tmp.path().join("data/recovered");

        // 1. Unfinalized part without xattr -> never deleted, preserved in data/recovered/
        let unfinished = buf_raw.join("1a2b3c4d_00000000.part.flac");
        fs::write(&unfinished, b"partial-bytes").unwrap();

        // 2. Empty file -> removed (only 0-byte files may be deleted)
        let empty = buf_raw.join("1a2b3c4d_00000001.part.flac");
        fs::write(&empty, b"").unwrap();

        // 3. Existing .collision file -> preserved untouched
        let existing_collision = buf_raw.join("old.part.flac.collision");
        fs::write(&existing_collision, b"keep-me").unwrap();

        // 4. Finalized valid FLAC orphan with matching xattr (when filesystem supports xattr)
        let write_valid_flac = |path: &Path, sample: i32| {
            let mut enc =
                crate::ffi_flac::FlacEncoder::create(path, 48_000, 1, 16, 5, 4_096, &[]).unwrap();
            enc.write_interleaved(&vec![sample; 4_096]).unwrap();
            enc.finish().unwrap();
        };
        let good = buf_raw.join("1a2b3c4d_00000002.part.flac");
        write_valid_flac(&good, 1234);
        let good_bytes = fs::read(&good).unwrap();
        let good_name = "2025-12-09T20-00-20Z_10s_1a2b3c4d_00000002.flac";
        let xattr_supported = set_target_xattr(&good, good_name);

        // 5. Finalized valid FLAC orphan whose target already exists in data/ -> never overwrite!
        let colliding = buf_raw.join("1a2b3c4d_00000003.part.flac");
        write_valid_flac(&colliding, 5678);
        let col_name = "2025-12-09T20-00-30Z_10s_1a2b3c4d_00000003.flac";
        fs::write(data_raw.join(col_name), b"original-data").unwrap();
        if xattr_supported {
            assert!(set_target_xattr(&colliding, col_name));
        }

        // 6. Malicious path-traversal xattr -> xattr rejected, nothing written outside data/,
        //    and non-empty bytes are preserved safely in data/recovered/ rather than deleted.
        let evil = buf_raw.join("1a2b3c4d_00000004.part.flac");
        fs::write(&evil, b"evil").unwrap();
        if xattr_supported {
            assert!(set_target_xattr(&evil, "../../pwned.flac"));
        }

        rescue_orphans(tmp.path());

        assert!(!unfinished.exists(), "unfinished orphan must leave .buffer");
        assert!(!empty.exists(), "empty orphan must be removed");
        assert!(existing_collision.is_file(), ".collision must be preserved");
        assert!(!evil.exists(), "malicious xattr orphan must leave .buffer");
        assert!(!tmp.path().join("pwned.flac").exists());
        assert_eq!(
            fs::read(data_raw.join(col_name)).unwrap(),
            b"original-data",
            "existing file in data/ must NEVER be overwritten"
        );

        let recovered_contents: Vec<Vec<u8>> = fs::read_dir(&recovered)
            .expect("data/recovered directory must exist for unnameable non-empty orphans")
            .flatten()
            .map(|e| fs::read(e.path()).unwrap())
            .collect();
        assert!(
            recovered_contents
                .iter()
                .any(|b| b.as_slice() == b"partial-bytes"),
            "non-empty partial file without xattr must survive in data/recovered/"
        );
        assert!(
            recovered_contents.iter().any(|b| b.as_slice() == b"evil"),
            "non-empty orphan with rejected xattr must survive safely in data/recovered/"
        );

        if xattr_supported {
            assert_eq!(fs::read(data_raw.join(good_name)).unwrap(), good_bytes);
            assert!(
                buf_raw
                    .join("1a2b3c4d_00000003.part.flac.collision")
                    .is_file(),
                "colliding orphan must be preserved as .collision"
            );
        }
    }

    #[test]
    fn r2_writer_handoff_under_50ms_while_sync_blocks_and_unbounded_fifo_promotes_in_order() {
        use std::sync::mpsc;

        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let buf_dir = tmp.path().join(".buffer/raw");
        let data_dir = tmp.path().join("data/raw");

        let (entered_tx, entered_rx) = mpsc::channel();
        let gate = Arc::new((Mutex::new(false), Condvar::new()));
        let gate_bg = Arc::clone(&gate);
        let promoted_order: Arc<Mutex<Vec<u64>>> = Arc::new(Mutex::new(Vec::new()));
        let promoted_bg = Arc::clone(&promoted_order);

        let mut mover = DurableMover::with_hooks(
            "raw",
            Arc::new(move |p, is_dir| {
                if !is_dir && p.to_string_lossy().contains("00000000") {
                    let _ = entered_tx.send(());
                    let (m, cv) = &*gate_bg;
                    let mut g = m.lock().unwrap();
                    while !*g {
                        g = cv.wait(g).unwrap();
                    }
                }
                Ok(())
            }),
            None,
            Some(Arc::new(move |ev| {
                if let MoverEvent::Promoted { seq, .. } = ev {
                    promoted_bg.lock().unwrap().push(seq);
                }
            })),
        );

        // Enqueue 300 segments (> old cap 256) while segment 0 blocks inside fsync:
        // every enqueue returns and nothing is dropped.  The gate opens only after the
        // loop, so a handoff that waits for the sync never returns.  One that waits for a
        // limited time, on every call or only above a cap, is slow many times over; a
        // busy machine that takes the CPU away is slow once or twice.
        let count = 300u64;
        let mut slow: Vec<(u64, Duration)> = Vec::new();
        for seq in 0..count {
            let src = buf_dir.join(format!("1a2b3c4d_{seq:08}.part.flac"));
            let payload = format!("seg-{seq}");
            fs::write(&src, payload.as_bytes()).unwrap();
            let h = (seq / 3600) % 24;
            let m = (seq / 60) % 60;
            let s = seq % 60;
            let name = format!("2026-12-10T{h:02}-{m:02}-{s:02}Z_1s_1a2b3c4d_{seq:08}.flac");

            let t0 = Instant::now();
            mover.enqueue(PromoteRequest {
                src,
                data_dir: data_dir.clone(),
                final_name: name,
                size_bytes: payload.len() as u64,
                seq,
            });
            let took = t0.elapsed();
            if took >= Duration::from_millis(50) {
                slow.push((seq, took));
            }
            if seq == 0 {
                entered_rx
                    .recv_timeout(Duration::from_secs(30))
                    .expect("mover entered blocked fsync on seq 0");
            }
        }

        assert!(
            slow.len() <= 5,
            "R2: {} of {count} writer handoffs took 50 ms or more: {slow:?}",
            slow.len()
        );

        // While seg 0 is blocked, NOTHING has entered data/raw/ and all 300 await promotion.
        assert_eq!(mover.awaiting_count(), count as usize);
        assert!(fs::read_dir(&data_dir).unwrap().next().is_none());

        // Release sync -> all 300 segments promote in strict FIFO order without dropping items.
        {
            let (m, cv) = &*gate;
            *m.lock().unwrap() = true;
            cv.notify_all();
        }
        assert!(mover.finish_and_wait_until(Instant::now() + Duration::from_secs(60)));
        let order = promoted_order.lock().unwrap().clone();
        let expected: Vec<u64> = (0..count).collect();
        assert_eq!(
            order, expected,
            "R2: segments must promote in strict FIFO order"
        );
        assert_eq!(
            fs::read_dir(&data_dir).unwrap().flatten().count(),
            count as usize
        );
        assert!(fs::read_dir(&buf_dir).unwrap().next().is_none());
    }

    #[test]
    fn f6_second_collision_preserves_both_and_failed_collision_move_keeps_original() {
        use crate::ffi_flac::FlacEncoder;

        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let buf_raw = tmp.path().join(".buffer/raw");
        let data_raw = tmp.path().join("data/raw");

        let target_name = "2025-12-09T20-00-00Z_10s_1a2b3c4d_00000003.flac";
        fs::write(data_raw.join(target_name), b"original-segment").unwrap();

        let write_tagged_flac = |path: &Path, sample_val: i32| {
            let tags = [
                ("SILVASONIC_STREAM", "raw"),
                ("SILVASONIC_RUN_ID", "1a2b3c4d"),
                ("SILVASONIC_SEQ", "3"),
                ("SILVASONIC_STARTED_AT", "2025-12-09T20:00:00.000000Z"),
                ("SILVASONIC_CLOCK_SYNCED", "true"),
            ];
            let mut enc = FlacEncoder::create(path, 48_000, 1, 16, 5, 4_096, &tags).unwrap();
            enc.write_interleaved(&vec![sample_val; 4_096]).unwrap();
            enc.finish().unwrap();
        };

        // First colliding orphan -> preserved as `.collision`
        let part = buf_raw.join("1a2b3c4d_00000003.part.flac");
        write_tagged_flac(&part, 1111);
        let first_bytes = fs::read(&part).unwrap();
        rescue_orphans_with_duration(tmp.path(), Some(10));

        // Second colliding orphan with the exact same `.part.flac` filename ->
        // must be saved under a distinct `.collision` name, NEVER overwriting the first!
        write_tagged_flac(&part, 2222);
        let second_bytes = fs::read(&part).unwrap();
        assert_ne!(first_bytes, second_bytes);
        rescue_orphans_with_duration(tmp.path(), Some(10));

        let collision_files: Vec<PathBuf> = fs::read_dir(&buf_raw)
            .unwrap()
            .flatten()
            .map(|e| e.path())
            .filter(|p| {
                p.file_name()
                    .map(|n| n.to_string_lossy().ends_with(".collision"))
                    .unwrap_or(false)
            })
            .collect();
        assert_eq!(
            collision_files.len(),
            2,
            "both colliding orphans must survive with distinct names, got {collision_files:?}"
        );
        let contents: Vec<Vec<u8>> = collision_files
            .iter()
            .map(|p| fs::read(p).unwrap())
            .collect();
        assert!(
            contents.contains(&first_bytes),
            "first collision audio (1111) was overwritten!"
        );
        assert!(
            contents.contains(&second_bytes),
            "second collision audio (2222) was lost!"
        );

        // Case 2: Blocker directory at `.collision` succeeds on `.1.collision` without losing audio.
        let existing_dst = "2025-12-09T20-00-10Z_10s_1a2b3c4d_00000004.flac";
        fs::write(data_raw.join(existing_dst), b"already-there").unwrap();
        let src_tmp = buf_raw.join("reencoded_0004.tmp");
        fs::write(&src_tmp, b"reencoded-audio").unwrap();
        let orig = buf_raw.join("1a2b3c4d_00000004.part.flac");
        fs::write(&orig, b"precious-original-audio").unwrap();
        let blocker_dir = buf_raw.join("1a2b3c4d_00000004.part.flac.collision");
        fs::create_dir_all(&blocker_dir).unwrap();
        let mut report = RescueReport::default();
        let mut promoted_runs = Vec::new();
        promote_or_preserve_collision(
            &src_tmp,
            &orig,
            &data_raw,
            "raw",
            "1a2b3c4d_00000004.part.flac",
            existing_dst,
            true,
            None,
            &mut report,
            &mut promoted_runs,
            None,
            &fsync_path,
        );
        let fallback_collision = buf_raw.join("1a2b3c4d_00000004.part.flac.1.collision");
        assert!(
            fallback_collision.is_file(),
            "blocker dir at .collision must fall back to .1.collision"
        );
        assert_eq!(fs::read(&fallback_collision).unwrap(), b"reencoded-audio");

        // Case 3: Genuine `Err(err)` collision-move failure in a writable directory must
        // preserve `orig_path` untouched (never unlink `orig` when collision move fails).
        let existing_dst_err = "2025-12-09T20-00-20Z_10s_1a2b3c4d_00000005.flac";
        fs::write(data_raw.join(existing_dst_err), b"already-there-5").unwrap();
        let missing_src = buf_raw.join("missing_reencoded_0005.tmp");
        let orig_err = buf_raw.join("1a2b3c4d_00000005.part.flac");
        fs::write(&orig_err, b"precious-original-0005").unwrap();
        promote_or_preserve_collision(
            &missing_src,
            &orig_err,
            &data_raw,
            "raw",
            "1a2b3c4d_00000005.part.flac",
            existing_dst_err,
            true,
            None,
            &mut report,
            &mut promoted_runs,
            None,
            &fsync_path,
        );
        assert!(
            orig_err.is_file(),
            "orig_path must survive untouched when move_to_unique_collision returns Err"
        );
        assert_eq!(fs::read(&orig_err).unwrap(), b"precious-original-0005");
        assert!(
            !buf_raw
                .join("1a2b3c4d_00000005.part.flac.collision")
                .exists(),
            "no .collision file should be created when collision move fails"
        );

        // Case 4: Read-only collision directory (non-root) fails with EACCES, preserves
        // `orig_path` untouched, and cleans up the distinct temporary re-encoded file.
        if unsafe { libc::geteuid() } != 0 {
            use std::os::unix::fs::PermissionsExt;

            let ro_dir = tmp.path().join("ro_buf");
            fs::create_dir_all(&ro_dir).unwrap();
            let orig_ro = ro_dir.join("1a2b3c4d_00000006.part.flac");
            fs::write(&orig_ro, b"precious-ro-original").unwrap();
            let ext_src = tmp.path().join("reencoded_0006.tmp");
            fs::write(&ext_src, b"reencoded-temp-0006").unwrap();
            let existing_dst_ro = "2025-12-09T20-00-30Z_10s_1a2b3c4d_00000006.flac";
            fs::write(data_raw.join(existing_dst_ro), b"already-there-6").unwrap();

            fs::set_permissions(&ro_dir, fs::Permissions::from_mode(0o555)).unwrap();
            struct RestoreMode(PathBuf);
            impl Drop for RestoreMode {
                fn drop(&mut self) {
                    let _ = fs::set_permissions(&self.0, fs::Permissions::from_mode(0o755));
                }
            }
            let _restore = RestoreMode(ro_dir.clone());

            promote_or_preserve_collision(
                &ext_src,
                &orig_ro,
                &data_raw,
                "raw",
                "1a2b3c4d_00000006.part.flac",
                existing_dst_ro,
                true,
                None,
                &mut report,
                &mut promoted_runs,
                None,
                &fsync_path,
            );
            assert!(
                orig_ro.is_file(),
                "orig_path must survive when collision dir is read-only (EACCES)"
            );
            assert_eq!(fs::read(&orig_ro).unwrap(), b"precious-ro-original");
            assert!(
                !ext_src.exists(),
                "distinct temporary src_to_move must be cleaned up on Err(err)"
            );
        }

        // A transient stat() failure (EIO / EACCES) must NEVER classify an orphan as 0 bytes.
        let io_err: std::io::Result<fs::Metadata> = Err(std::io::Error::other("injected EIO"));
        assert!(!is_confirmed_empty_file(&io_err));
        let non_empty_meta = fs::metadata(data_raw.join(target_name));
        assert!(!is_confirmed_empty_file(&non_empty_meta));
        let empty_probe = tmp.path().join("zero_probe");
        fs::write(&empty_probe, b"").unwrap();
        assert!(is_confirmed_empty_file(&fs::metadata(&empty_probe)));
    }

    #[test]
    fn rev3_f1_zeroed_part_with_valid_xattr_goes_to_recovered_not_data() {
        let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
        init_workspace(tmp.path()).unwrap();
        let buf_raw = tmp.path().join(".buffer/raw");
        let data_raw = tmp.path().join("data/raw");
        let recovered = tmp.path().join("data/recovered");

        // Simulate a `.part.flac` created and xattr-tagged on open, then power-cut
        // leaving 4096 zeroed/corrupt bytes without a valid `fLaC` or `RIFF` header.
        let part = buf_raw.join("1a2b3c4d_00000001.part.flac");
        fs::write(&part, vec![0u8; 4096]).unwrap();
        let target_name = "2026-12-10T10-00-00Z_10s_1a2b3c4d_00000001.flac";
        assert!(
            set_target_xattr(&part, target_name),
            "test filesystem must support user.* xattr to exercise rev3-F1"
        );

        rescue_orphans_with_duration(tmp.path(), Some(10));

        assert!(
            !part.exists(),
            "corrupt orphan must be moved out of .buffer/raw"
        );
        let promoted: Vec<_> = fs::read_dir(&data_raw).unwrap().flatten().collect();
        assert!(
            promoted.is_empty(),
            "corrupt non-FLAC/non-WAV file with valid xattr must NEVER be promoted into data/raw: {promoted:?}"
        );
        let quarantined: Vec<_> = fs::read_dir(&recovered)
            .expect("data/recovered must be created")
            .flatten()
            .collect();
        assert_eq!(
            quarantined.len(),
            1,
            "corrupt file must be quarantined in data/recovered: {quarantined:?}"
        );
        assert_eq!(fs::read(quarantined[0].path()).unwrap(), vec![0u8; 4096]);
    }

    #[test]
    fn c5_wav_orphan_without_xattr_is_marked_unsynced() {
        use crate::ffi_flac::FlacEncoder;

        // Explicitly simulate a host whose clock IS synced (`|| true`), completely independent
        // of the test machine's real NTP/adjtimex state (T-1): any revert to host clock sync
        // fails deterministically even on an unsynced host.
        let simulated_synced_host = || true;

        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let buf_raw = tmp.path().join(".buffer/raw");
        let data_raw = tmp.path().join("data/raw");

        let part_wav = buf_raw.join("1a2b3c4d_00000005.part.wav");
        let mut wav =
            crate::wav::WavWriter::create(&part_wav, 48_000, 1, crate::config::SampleFormat::S16LE)
                .unwrap();
        wav.write_interleaved(&vec![100i32; 48_000]).unwrap();
        wav.finish().unwrap();

        // Also a FLAC orphan carrying NO SILVASONIC_CLOCK_SYNCED Vorbis tag.
        let part_flac_untagged = buf_raw.join("1a2b3c4d_00000006.part.flac");
        let mut enc_u = FlacEncoder::create(
            &part_flac_untagged,
            48_000,
            1,
            16,
            5,
            48_000,
            &[("SILVASONIC_RUN_ID", "1a2b3c4d")],
        )
        .unwrap();
        enc_u.write_interleaved(&vec![200i32; 48_000]).unwrap();
        enc_u.finish().unwrap();

        let warn_gate = CacheAdviceWarningGate::new_const();
        rescue_orphans_with_hooks(
            tmp.path(),
            None,
            None,
            None,
            Some(10),
            None,
            &open_file_reader,
            &simulated_synced_host,
            None,
            &advise_dontneed_file,
            &warn_gate,
        );

        let mut promoted: Vec<String> = fs::read_dir(&data_raw)
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        promoted.sort();
        assert_eq!(promoted.len(), 2, "expected 2 rescued files: {promoted:?}");
        assert!(
            promoted
                .iter()
                .any(|n| n.ends_with("1a2b3c4d_00000005_unsynced.wav")),
            "WAV orphan without xattr must carry _unsynced even on a synced host: {promoted:?}"
        );
        assert!(
            promoted
                .iter()
                .any(|n| n.ends_with("1a2b3c4d_00000006_unsynced.flac")),
            "FLAC orphan without clock-sync tag must carry _unsynced even on a synced host: {promoted:?}"
        );

        // Conversely, a FLAC orphan WITH `SILVASONIC_CLOCK_SYNCED=true` stays synced even
        // when the rescue-time host clock is explicitly simulated as unsynced (`|| false`).
        let tmp2 = tempfile::tempdir().unwrap();
        init_workspace(tmp2.path()).unwrap();
        let part_flac_synced = tmp2.path().join(".buffer/raw/1a2b3c4d_00000007.part.flac");
        let mut enc_s = FlacEncoder::create(
            &part_flac_synced,
            48_000,
            1,
            16,
            5,
            48_000,
            &[
                ("SILVASONIC_RUN_ID", "1a2b3c4d"),
                ("SILVASONIC_STARTED_AT", "2026-12-10T10:00:00.000000Z"),
                ("SILVASONIC_CLOCK_SYNCED", "true"),
            ],
        )
        .unwrap();
        enc_s.write_interleaved(&vec![300i32; 48_000]).unwrap();
        enc_s.finish().unwrap();

        let simulated_unsynced_host = || false;
        let warn_gate2 = CacheAdviceWarningGate::new_const();
        rescue_orphans_with_hooks(
            tmp2.path(),
            None,
            None,
            None,
            Some(10),
            None,
            &open_file_reader,
            &simulated_unsynced_host,
            None,
            &advise_dontneed_file,
            &warn_gate2,
        );
        let promoted2: Vec<String> = fs::read_dir(tmp2.path().join("data/raw"))
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        assert_eq!(
            promoted2,
            vec!["2026-12-10T10-00-00Z_10s_1a2b3c4d_00000007.flac"],
            "FLAC orphan tagged SILVASONIC_CLOCK_SYNCED=true must not gain _unsynced on an unsynced host"
        );
    }

    #[test]
    fn rev3_f3_wav_orphan_preserves_original_mtime_before_in_place_finalize() {
        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let buf_raw = tmp.path().join(".buffer/raw");
        let data_raw = tmp.path().join("data/raw");

        // Create an unfinalized 1 s 48 kHz mono S16 WAV (RIFF/data sizes = 0, no finish()),
        // then backdate its mtime to 2026-01-01T12:00:00Z (1_767_268_800).
        let part = buf_raw.join("1a2b3c4d_00000005.part.wav");
        {
            let mut wav =
                crate::wav::WavWriter::create(&part, 48_000, 1, crate::config::SampleFormat::S16LE)
                    .unwrap();
            wav.write_interleaved(&vec![321i32; 48_000]).unwrap();
            // Intentionally drop without finish() so header sizes remain 0 and need in-place patching.
        }
        let f = OpenOptions::new().write(true).open(&part).unwrap();
        f.set_modified(UNIX_EPOCH + Duration::from_secs(1_767_268_800))
            .unwrap();
        drop(f);

        rescue_orphans_with_duration(tmp.path(), Some(10));

        let promoted: Vec<String> = fs::read_dir(&data_raw)
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        assert_eq!(promoted.len(), 1, "expected 1 rescued wav: {promoted:?}");
        assert_eq!(
            promoted[0], "2026-01-01T11-59-59Z_10s_1a2b3c4d_00000005_unsynced.wav",
            "in-place WAV header finalize must not clobber pre-rescue mtime"
        );
    }

    struct EioAtOffsetReader {
        file: File,
        pos: u64,
        fail_at: u64,
    }

    impl Read for EioAtOffsetReader {
        fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
            if self.pos >= self.fail_at {
                return Err(std::io::Error::from_raw_os_error(libc::EIO));
            }
            let max_ok = (self.fail_at - self.pos) as usize;
            let capped = buf.len().min(max_ok);
            let n = self.file.read(&mut buf[..capped])?;
            self.pos += n as u64;
            Ok(n)
        }
    }

    impl Seek for EioAtOffsetReader {
        fn seek(&mut self, pos: SeekFrom) -> std::io::Result<u64> {
            let p = self.file.seek(pos)?;
            self.pos = p;
            Ok(p)
        }
    }

    #[test]
    fn h1_read_error_during_rescue_preserves_source_and_reports_io_error() {
        use crate::ffi_flac::{FlacEncoder, ReadSeek};

        let make_10s_flac = |path: &Path, zero_md5: bool| -> Vec<u8> {
            let n = 480_000u64;
            let v: Vec<i32> = (0..n)
                .map(|i| ((i as f64 * 0.0576).sin() * 12_000.0) as i32 + 7)
                .collect();
            let mut enc = FlacEncoder::create(
                path,
                48_000,
                1,
                16,
                5,
                n,
                &[
                    ("SILVASONIC_STREAM", "raw"),
                    ("SILVASONIC_RUN_ID", "1a2b3c4d"),
                    ("SILVASONIC_SEQ", "0"),
                    ("SILVASONIC_STARTED_AT", "2026-12-10T10:00:00.000000Z"),
                    ("SILVASONIC_CLOCK_SYNCED", "true"),
                ],
            )
            .unwrap();
            enc.write_interleaved(&v).unwrap();
            enc.finish().unwrap();
            let mut bytes = fs::read(path).unwrap();
            if zero_md5 {
                bytes[26..42].fill(0);
                fs::write(path, &bytes).unwrap();
            }
            bytes
        };

        // Case 1: Persistent EIO in the middle of an unfinished `.part.flac` (offset 100_000).
        {
            let tmp = tempfile::tempdir().unwrap();
            init_workspace(tmp.path()).unwrap();
            let part = tmp.path().join(".buffer/raw/1a2b3c4d_00000000.part.flac");
            let orig_bytes = make_10s_flac(&part, true);
            assert!(orig_bytes.len() > 120_000);

            let opener = |p: &Path| -> std::io::Result<Box<dyn ReadSeek>> {
                Ok(Box::new(EioAtOffsetReader {
                    file: File::open(p)?,
                    pos: 0,
                    fail_at: 100_000,
                }))
            };
            let report = rescue_orphans_with_opener(tmp.path(), Some(10), &opener);

            assert_eq!(
                fs::read(&part).expect("orphan must remain in .buffer/raw"),
                orig_bytes,
                "mid-file EIO must leave original orphan byte-for-byte untouched"
            );
            let data_files: Vec<_> = fs::read_dir(tmp.path().join("data/raw"))
                .unwrap()
                .flatten()
                .collect();
            assert!(
                data_files.is_empty(),
                "mid-file EIO must NOT promote a truncated file into data/raw: {data_files:?}"
            );
            assert!(
                !tmp.path().join("data/recovered").exists(),
                "mid-file EIO must NOT quarantine orphan into data/recovered/"
            );
            assert_eq!(report.rescue_io_errors, 1);
            assert_eq!(report.rescued_damaged_segments, 0);
        }

        // Case 2: Transient EIO in Pass 2 only (Pass 1 succeeds and plans 480_000 frames).
        {
            let tmp = tempfile::tempdir().unwrap();
            init_workspace(tmp.path()).unwrap();
            let part = tmp.path().join(".buffer/raw/1a2b3c4d_00000000.part.flac");
            let orig_bytes = make_10s_flac(&part, true);

            let opens = Arc::new(AtomicUsize::new(0));
            let opens_cb = Arc::clone(&opens);
            let opener = move |p: &Path| -> std::io::Result<Box<dyn ReadSeek>> {
                let n = opens_cb.fetch_add(1, Ordering::Relaxed);
                // Open #0 = read_magic4, #1 = header parse, #2 = Pass 1 inspect, #3 = Pass 2 reencode -> EIO!
                let fail_at = if n >= 3 { 100_000 } else { u64::MAX };
                Ok(Box::new(EioAtOffsetReader {
                    file: File::open(p)?,
                    pos: 0,
                    fail_at,
                }))
            };
            let report = rescue_orphans_with_opener(tmp.path(), Some(10), &opener);

            assert!(
                opens.load(Ordering::Relaxed) >= 4,
                "Case 2 must reach Pass 2 reencode (opens={})",
                opens.load(Ordering::Relaxed)
            );

            assert_eq!(
                fs::read(&part).expect("orphan must remain after Pass 2 EIO"),
                orig_bytes
            );
            assert!(fs::read_dir(tmp.path().join("data/raw"))
                .unwrap()
                .next()
                .is_none());
            assert_eq!(report.rescue_io_errors, 1);
        }

        // Case 3: EIO right at the first audio frame (offset 300) must NOT quarantine to recovered/.
        {
            let tmp = tempfile::tempdir().unwrap();
            init_workspace(tmp.path()).unwrap();
            let part = tmp.path().join(".buffer/raw/1a2b3c4d_00000000.part.flac");
            let orig_bytes = make_10s_flac(&part, true);

            let opener = |p: &Path| -> std::io::Result<Box<dyn ReadSeek>> {
                Ok(Box::new(EioAtOffsetReader {
                    file: File::open(p)?,
                    pos: 0,
                    fail_at: 300,
                }))
            };
            let report = rescue_orphans_with_opener(tmp.path(), Some(10), &opener);

            assert_eq!(
                fs::read(&part).expect("first-frame EIO must keep orphan in .buffer/raw"),
                orig_bytes
            );
            assert!(fs::read_dir(tmp.path().join("data/raw"))
                .unwrap()
                .next()
                .is_none());
            assert!(
                !tmp.path().join("data/recovered").exists(),
                "first-frame EIO must NEVER move orphan to data/recovered/ (C-3 / H-1)"
            );
            assert_eq!(report.rescue_io_errors, 1);
        }
    }

    #[test]
    fn m2_three_rescue_outcomes_distinguish_clean_cut_interior_damage_and_tail_loss() {
        use crate::ffi_flac::{parse_flac_header, FlacEncoder};

        let sr = 48_000u32;
        let full_frames = 480_000u64; // 10 s (117 * 4096 + 768)
        let make_flac = |path: &Path, frames: u64, estimate: u64| -> Vec<u8> {
            let v: Vec<i32> = (0..frames)
                .map(|i| ((i as f64 * 0.0576).sin() * 12_000.0) as i32 + 7)
                .collect();
            let mut enc = FlacEncoder::create(
                path,
                sr,
                1,
                16,
                5,
                estimate,
                &[
                    ("SILVASONIC_STREAM", "raw"),
                    ("SILVASONIC_RUN_ID", "1a2b3c4d"),
                    ("SILVASONIC_SEQ", "0"),
                    ("SILVASONIC_STARTED_AT", "2026-12-10T10:00:00.000000Z"),
                    ("SILVASONIC_CLOCK_SYNCED", "true"),
                ],
            )
            .unwrap();
            enc.write_interleaved(&v).unwrap();
            enc.finish().unwrap();
            fs::read(path).unwrap()
        };

        // Helper to overwrite STREAMINFO total_samples (36-bit BE in payload[13..18], file[21..26])
        // and zero STREAMINFO MD5 (file[26..42]) to simulate an unfinished `.part.flac`.
        let mark_unfinished = |bytes: &mut [u8], est_total: u64| {
            bytes[21] = (bytes[21] & 0xF0) | (((est_total >> 32) & 0x0F) as u8);
            bytes[22..26].copy_from_slice(&(est_total as u32).to_be_bytes());
            bytes[26..42].fill(0);
        };

        // Outcome 1: Clean mid-frame power cut of an unfinished orphan -> NOT counted as damage,
        // tagged SILVASONIC_RESCUED_TAIL=truncated, no REPLACED_FRAMES or DROPPED_TAIL tag.
        {
            let tmp = tempfile::tempdir().unwrap();
            init_workspace(tmp.path()).unwrap();
            let part = tmp.path().join(".buffer/raw/1a2b3c4d_00000000.part.flac");
            let mut bytes = make_flac(&part, full_frames, full_frames);
            mark_unfinished(&mut bytes, full_frames);
            let cut = bytes.len() * 7 / 10 + 13;
            bytes.truncate(cut);
            fs::write(&part, &bytes).unwrap();

            let report = rescue_orphans_with_duration(tmp.path(), Some(10));
            assert_eq!(
                report.rescued_damaged_segments, 0,
                "ordinary mid-frame power cut of an unfinished orphan must NOT count as damage"
            );
            assert_eq!(report.rescued_replaced_frames, 0);
            let promoted: Vec<PathBuf> = fs::read_dir(tmp.path().join("data/raw"))
                .unwrap()
                .flatten()
                .map(|e| e.path())
                .collect();
            assert_eq!(promoted.len(), 1);
            let hdr = parse_flac_header(&promoted[0]).unwrap();
            assert!(hdr.total_samples > 200_000 && hdr.total_samples < full_frames);
            assert_eq!(hdr.tag("SILVASONIC_RESCUED_TAIL"), Some("truncated"));
            assert!(hdr.tag("SILVASONIC_RESCUED_REPLACED_FRAMES").is_none());
            assert!(hdr.tag("SILVASONIC_RESCUED_DROPPED_TAIL_FRAMES").is_none());
        }

        // Outcome 2: Interior damage -> warning, damage counter, SILVASONIC_RESCUED_REPLACED_FRAMES=<N> (>0).
        {
            let tmp = tempfile::tempdir().unwrap();
            init_workspace(tmp.path()).unwrap();
            let part = tmp.path().join(".buffer/raw/1a2b3c4d_00000000.part.flac");
            let mut bytes = make_flac(&part, full_frames, full_frames);
            let o = (bytes.len() / 2) & !4095;
            bytes[o..o + 4096].fill(0);
            fs::write(&part, &bytes).unwrap();

            let report = rescue_orphans_with_duration(tmp.path(), Some(10));
            assert_eq!(report.rescued_damaged_segments, 1);
            assert_eq!(report.rescued_dropped_tail_frames, 0);
            assert!(report.rescued_replaced_frames > 0);
            let promoted: Vec<PathBuf> = fs::read_dir(tmp.path().join("data/raw"))
                .unwrap()
                .flatten()
                .map(|e| e.path())
                .collect();
            assert_eq!(promoted.len(), 1);
            let hdr = parse_flac_header(&promoted[0]).unwrap();
            assert_eq!(hdr.total_samples, full_frames);
            assert_eq!(
                hdr.tag("SILVASONIC_RESCUED_REPLACED_FRAMES"),
                Some(report.rescued_replaced_frames.to_string().as_str())
            );
            assert!(hdr.tag("SILVASONIC_RESCUED_DROPPED_TAIL_FRAMES").is_none());
            assert!(hdr.tag("SILVASONIC_RESCUED_TAIL").is_none());
        }

        // Outcome 3a: Undecodable last frame on a finished file -> drops 768 frames,
        // counted as damage, tag SILVASONIC_RESCUED_DROPPED_TAIL_FRAMES=768 (never "0").
        {
            let tmp = tempfile::tempdir().unwrap();
            init_workspace(tmp.path()).unwrap();
            let part = tmp.path().join(".buffer/raw/1a2b3c4d_00000000.part.flac");
            let mut bytes = make_flac(&part, full_frames, full_frames);
            let idx = bytes.len() - 20;
            bytes[idx] ^= 0x77;
            fs::write(&part, &bytes).unwrap();

            let report = rescue_orphans_with_duration(tmp.path(), Some(10));
            assert_eq!(report.rescued_damaged_segments, 1);
            assert_eq!(report.rescued_dropped_tail_frames, 768);
            assert_eq!(report.rescued_replaced_frames, 0);
            let promoted: Vec<PathBuf> = fs::read_dir(tmp.path().join("data/raw"))
                .unwrap()
                .flatten()
                .map(|e| e.path())
                .collect();
            assert_eq!(promoted.len(), 1);
            let hdr = parse_flac_header(&promoted[0]).unwrap();
            assert_eq!(hdr.total_samples, full_frames - 768);
            assert_eq!(
                hdr.tag("SILVASONIC_RESCUED_DROPPED_TAIL_FRAMES"),
                Some("768"),
                "corrupt last frame of finished file must tag exact dropped tail frames"
            );
            assert!(
                hdr.tag("SILVASONIC_RESCUED_REPLACED_FRAMES").is_none(),
                "must never write SILVASONIC_RESCUED_REPLACED_FRAMES=0 when audio was lost"
            );
        }

        // Outcome 3b: Undecodable last frame on an unfinished orphan whose exact final frame
        // count cannot be known -> counted as damage, tag SILVASONIC_RESCUED_DROPPED_TAIL_FRAMES=unknown.
        {
            let tmp = tempfile::tempdir().unwrap();
            init_workspace(tmp.path()).unwrap();
            let part = tmp.path().join(".buffer/raw/1a2b3c4d_00000000.part.flac");
            let mut bytes = make_flac(&part, 240_000, full_frames);
            mark_unfinished(&mut bytes, full_frames);
            let idx = bytes.len() - 20;
            bytes[idx] ^= 0x77;
            fs::write(&part, &bytes).unwrap();

            let report = rescue_orphans_with_duration(tmp.path(), Some(10));
            assert_eq!(report.rescued_damaged_segments, 1);
            assert_eq!(report.rescued_dropped_tail_frames, 0);
            assert_eq!(report.rescued_replaced_frames, 0);
            let promoted: Vec<PathBuf> = fs::read_dir(tmp.path().join("data/raw"))
                .unwrap()
                .flatten()
                .map(|e| e.path())
                .collect();
            assert_eq!(promoted.len(), 1);
            let hdr = parse_flac_header(&promoted[0]).unwrap();
            assert_eq!(
                hdr.tag("SILVASONIC_RESCUED_DROPPED_TAIL_FRAMES"),
                Some("unknown"),
                "corrupt last frame on unfinished orphan must tag 'unknown', never '0'"
            );
            assert!(hdr.tag("SILVASONIC_RESCUED_REPLACED_FRAMES").is_none());
        }

        // Outcome 3c: Finished orphan in `.buffer/` cut cleanly at an exact frame boundary (0 decode
        // errors, STREAMINFO.total_samples exceeds decoded frames, non-zero MD5) -> counted as
        // tail-loss damage with exact dropped frame count!
        {
            let tmp = tempfile::tempdir().unwrap();
            init_workspace(tmp.path()).unwrap();
            let part = tmp.path().join(".buffer/raw/1a2b3c4d_00000000.part.flac");
            let data_raw = tmp.path().join("data/raw");
            let seg_name = "2026-12-10T10-00-00Z_10s_1a2b3c4d_00000000.flac";
            let kept_frames = 50 * 4096u64;
            let mut bytes = make_flac(&part, kept_frames, full_frames);
            bytes[21] = (bytes[21] & 0xF0) | (((full_frames >> 32) & 0x0F) as u8);
            bytes[22..26].copy_from_slice(&(full_frames as u32).to_be_bytes());
            fs::write(&part, &bytes).unwrap();

            let report = rescue_orphans_with_duration(tmp.path(), Some(10));
            assert_eq!(
                report.rescued_damaged_segments, 1,
                "finished orphan cut at a frame boundary must count as tail-loss damage"
            );
            assert_eq!(
                report.rescued_dropped_tail_frames,
                full_frames - kept_frames
            );
            assert_eq!(report.rescued_replaced_frames, 0);
            assert!(!part.exists());
            let dst = data_raw.join(seg_name);
            let hdr = parse_flac_header(&dst).unwrap();
            assert_eq!(hdr.total_samples, kept_frames);
            let expected_dropped = (full_frames - kept_frames).to_string();
            assert_eq!(
                hdr.tag("SILVASONIC_RESCUED_DROPPED_TAIL_FRAMES"),
                Some(expected_dropped.as_str()),
                "frame-boundary cut of finished orphan must record exact dropped tail frames"
            );
            assert!(hdr.tag("SILVASONIC_RESCUED_REPLACED_FRAMES").is_none());
        }
    }

    #[test]
    fn m3_rescue_never_deletes_orphan_before_copy_and_dir_sync_succeed() {
        use crate::ffi_flac::FlacEncoder;

        let make_unfinished_orphan = |path: &Path| -> Vec<u8> {
            let n = 48_000u64;
            let v: Vec<i32> = (0..n).map(|i| ((i % 200) as i32) * 50).collect();
            let mut enc = FlacEncoder::create(
                path,
                48_000,
                1,
                16,
                5,
                n,
                &[
                    ("SILVASONIC_STREAM", "raw"),
                    ("SILVASONIC_RUN_ID", "1a2b3c4d"),
                    ("SILVASONIC_SEQ", "0"),
                    ("SILVASONIC_STARTED_AT", "2026-12-10T10:00:00.000000Z"),
                    ("SILVASONIC_CLOCK_SYNCED", "true"),
                ],
            )
            .unwrap();
            enc.write_interleaved(&v).unwrap();
            enc.finish().unwrap();
            let mut bytes = fs::read(path).unwrap();
            bytes[26..42].fill(0); // unfinished -> must re-encode into tmp copy
            fs::write(path, &bytes).unwrap();
            bytes
        };

        // Case 1: File fsync fails -> orphan stays in .buffer/raw/, copy removed, data/raw empty.
        {
            let tmp = tempfile::tempdir().unwrap();
            init_workspace(tmp.path()).unwrap();
            let part = tmp.path().join(".buffer/raw/1a2b3c4d_00000000.part.flac");
            let orig = make_unfinished_orphan(&part);

            let warn_gate = CacheAdviceWarningGate::new_const();
            let report = rescue_orphans_with_hooks(
                tmp.path(),
                None,
                None,
                None,
                Some(1),
                None,
                &open_file_reader,
                &|| true,
                Some(&|_p, is_dir| {
                    if !is_dir {
                        Err("injected file fsync EIO".to_string())
                    } else {
                        Ok(())
                    }
                }),
                &advise_dontneed_file,
                &warn_gate,
            )
            .report;
            assert_eq!(
                fs::read(&part).expect("orphan must remain when rescued file fsync fails"),
                orig
            );
            assert!(
                fs::read_dir(tmp.path().join("data/raw"))
                    .unwrap()
                    .next()
                    .is_none(),
                "unsynced rescued copy must NOT remain in data/raw"
            );
            assert_eq!(report.rescue_io_errors, 1);
            let buf_entries: Vec<_> = fs::read_dir(tmp.path().join(".buffer/raw"))
                .unwrap()
                .flatten()
                .collect();
            assert_eq!(buf_entries.len(), 1);
        }

        // Case 2: Dir fsync fails -> copy removed from data/raw, orphan stays in .buffer/raw/.
        {
            let tmp = tempfile::tempdir().unwrap();
            init_workspace(tmp.path()).unwrap();
            let part = tmp.path().join(".buffer/raw/1a2b3c4d_00000000.part.flac");
            let orig = make_unfinished_orphan(&part);

            let warn_gate = CacheAdviceWarningGate::new_const();
            let report = rescue_orphans_with_hooks(
                tmp.path(),
                None,
                None,
                None,
                Some(1),
                None,
                &open_file_reader,
                &|| true,
                Some(&|_p, is_dir| {
                    if is_dir {
                        Err("injected dir fsync EIO".to_string())
                    } else {
                        Ok(())
                    }
                }),
                &advise_dontneed_file,
                &warn_gate,
            )
            .report;
            assert_eq!(
                fs::read(&part).expect("orphan must remain when data/raw dir fsync fails"),
                orig
            );
            assert!(
                fs::read_dir(tmp.path().join("data/raw"))
                    .unwrap()
                    .next()
                    .is_none(),
                "copy must be removed from data/raw when dir fsync fails"
            );
            assert_eq!(report.rescue_io_errors, 1);

            // Next start with healthy sync succeeds and promotes cleanly.
            let report2 = rescue_orphans_with_duration(tmp.path(), Some(1));
            assert_eq!(report2.rescue_io_errors, 0);
            assert!(!part.exists());
            assert_eq!(
                fs::read_dir(tmp.path().join("data/raw"))
                    .unwrap()
                    .flatten()
                    .count(),
                1
            );
        }
    }

    #[test]
    fn r4_rescue_uses_run_id_for_orphans_and_scratch_and_preserves_signal_position() {
        use crate::ffi_flac::{parse_flac_header, FlacEncoder};

        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let buf_raw = tmp.path().join(".buffer/raw");
        let data_raw = tmp.path().join("data/raw");
        let recovered = tmp.path().join("data/recovered");

        let active_run = "cafebabe";
        let old_run = "1a2b3c4d";

        // Build a position-identifiable signal: sample[i] = ((i % 997) as i32) * 23 - 11_000.
        let n_frames = 48_000u64;
        let expected_signal: Vec<i32> = (0..n_frames)
            .map(|i| ((i % 997) as i32) * 23 - 11_000)
            .collect();

        let write_signal_flac = |path: &Path, run_id: &str, seq: &str| -> Vec<u8> {
            let mut enc = FlacEncoder::create(
                path,
                48_000,
                1,
                16,
                5,
                n_frames,
                &[
                    ("SILVASONIC_STREAM", "raw"),
                    ("SILVASONIC_RUN_ID", run_id),
                    ("SILVASONIC_SEQ", seq),
                    ("SILVASONIC_STARTED_AT", "2026-12-10T10:00:00.000000Z"),
                    ("SILVASONIC_CLOCK_SYNCED", "true"),
                ],
            )
            .unwrap();
            enc.write_interleaved(&expected_signal).unwrap();
            enc.finish().unwrap();
            fs::read(path).unwrap()
        };

        // 1. Old run unfinished orphan (mid-frame cut, zeroed MD5) -> MUST be rescued into data/raw/
        let old_part = buf_raw.join(format!("{old_run}_00000000.part.flac"));
        let full_bytes = write_signal_flac(&old_part, old_run, "0");
        let target_name = format!("2026-12-10T10-00-00Z_1s_{old_run}_00000000.flac");
        let mut partial_bytes = full_bytes.clone();
        partial_bytes[26..42].fill(0);
        partial_bytes.truncate(partial_bytes.len() * 2 / 3 + 7);
        fs::write(&old_part, &partial_bytes).unwrap();
        let _ = set_target_xattr(&old_part, &target_name);

        // 2. Active run's live `.part.flac` -> MUST NOT be touched!
        let active_part = buf_raw.join(format!("{active_run}_00000000.part.flac"));
        let active_bytes = write_signal_flac(&active_part, active_run, "0");

        // 3. Stale scratch from old run -> MUST be deleted at start, never moved to data/recovered/
        //    Active scratch from running run -> MUST NOT be touched!
        let stale_scratch = buf_raw.join(format!(".rescue_{old_run}_0.flac.tmp"));
        let active_scratch = buf_raw.join(format!(".rescue_{active_run}_7.flac.tmp"));
        fs::write(&stale_scratch, &partial_bytes).unwrap();
        fs::write(&active_scratch, &partial_bytes).unwrap();

        let report = rescue_orphans_for_run(tmp.path(), Some(active_run), Some(1));
        assert_eq!(report.rescue_io_errors, 0);
        assert_eq!(report.rescued_damaged_segments, 0);

        // Old orphan promoted to data/raw/
        let promoted: Vec<PathBuf> = fs::read_dir(&data_raw)
            .unwrap()
            .flatten()
            .map(|e| e.path())
            .collect();
        assert_eq!(promoted, vec![data_raw.join(&target_name)]);

        // Stale scratch unlinked and nothing in data/recovered/
        assert!(!stale_scratch.exists());
        let recovered_files: Vec<PathBuf> = fs::read_dir(&recovered)
            .map(|rd| rd.flatten().map(|e| e.path()).collect())
            .unwrap_or_default();
        assert!(recovered_files.is_empty(), "got {recovered_files:?}");

        // Active run's part and scratch files are completely untouched!
        assert_eq!(fs::read(&active_part).unwrap(), active_bytes);
        assert_eq!(fs::read(&active_scratch).unwrap(), partial_bytes);

        // Verify rescued audio preserves exact sample values and positions in-process
        // (F6 + rev1 Finding 2: no child process spawned inside `--lib` tests).
        let hdr = parse_flac_header(&promoted[0]).unwrap();
        assert!(hdr.total_samples > 10_000 && hdr.total_samples < n_frames);
        let probe = crate::verify::verify_flac_strict(&promoted[0]).unwrap();
        assert_eq!(probe.frames, hdr.total_samples);
        let decoded = crate::verify::decode_flac_mono_i32(&promoted[0]).unwrap();
        assert_eq!(decoded.len(), hdr.total_samples as usize);
        assert_eq!(
            decoded,
            expected_signal[..decoded.len()],
            "R4/F6: rescued samples must match original signal value-for-value and position-for-position"
        );
    }

    #[test]
    fn r1_never_renames_unsynced_file_into_data_on_live_and_rescue_paths() {
        use std::sync::mpsc;

        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let buf_dir = tmp.path().join(".buffer/raw");
        let data_dir = tmp.path().join("data/raw");

        // Case 1: Slow/blocked sync on live path must NEVER rename into data/ before sync returns Ok.
        let (entered_tx, entered_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let release_rx = Arc::new(Mutex::new(release_rx));
        let events: Arc<Mutex<Vec<(String, bool, bool)>>> = Arc::new(Mutex::new(Vec::new()));
        let events_bg = Arc::clone(&events);
        let data_dir_check = data_dir.clone();
        let name1 = "2026-12-10T10-00-00Z_1s_aaaa1111_00000000.flac";
        let dst1 = data_dir.join(name1);
        let src1 = buf_dir.join("aaaa1111_00000000.part.flac");
        fs::write(&src1, b"audio-payload-1").unwrap();

        let mut mover = DurableMover::with_sync_fn(
            "raw",
            Arc::new(move |p, is_dir| {
                if !is_dir {
                    let _ = entered_tx.send(p.to_path_buf());
                    let _ = release_rx.lock().unwrap().recv();
                }
                let dst_existed_before_ok = data_dir_check.join(name1).exists();
                events_bg.lock().unwrap().push((
                    p.file_name().unwrap().to_string_lossy().into_owned(),
                    is_dir,
                    dst_existed_before_ok,
                ));
                Ok(())
            }),
        );

        mover.enqueue(PromoteRequest {
            src: src1.clone(),
            data_dir: data_dir.clone(),
            final_name: name1.to_string(),
            size_bytes: 15,
            seq: 0,
        });

        // Wait until sync_fn is entered and blocked.
        let _ = entered_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("sync_fn entered");
        // Confirm dst1 does NOT exist while sync_fn is still blocked!
        assert!(
            !dst1.exists(),
            "R1 violation: file was renamed into data/raw/ before fsync returned Ok"
        );
        assert!(src1.is_file());
        let _ = release_tx.send(());
        assert!(mover.finish_and_wait_until(Instant::now() + Duration::from_secs(2)));
        assert!(dst1.is_file());
        assert!(!src1.exists());

        let log = events.lock().unwrap().clone();
        assert_eq!(log.len(), 2, "expected file sync then dir sync: {log:?}");
        assert!(
            !log[0].1 && !log[0].2,
            "file sync must precede rename: {log:?}"
        );
        assert!(log[1].1 && log[1].2, "dir sync must follow rename: {log:?}");

        // Case 2: Failing fsync on live path must NEVER rename into data/raw/.
        let src2 = buf_dir.join("aaaa1111_00000001.part.flac");
        let name2 = "2026-12-10T10-00-01Z_1s_aaaa1111_00000001.flac";
        let dst2 = data_dir.join(name2);
        fs::write(&src2, b"audio-payload-2").unwrap();
        let mut err_mover = DurableMover::with_sync_fn(
            "raw",
            Arc::new(|_p, _is_dir| Err("injected EIO".to_string())),
        );
        err_mover.enqueue(PromoteRequest {
            src: src2.clone(),
            data_dir: data_dir.clone(),
            final_name: name2.to_string(),
            size_bytes: 15,
            seq: 1,
        });
        assert!(err_mover.finish_and_wait_until(Instant::now() + Duration::from_secs(2)));
        assert!(
            !dst2.exists(),
            "R1 violation: file with failed fsync must NEVER be renamed into data/raw/"
        );
        assert!(
            src2.is_file(),
            "R1: file with failed fsync must stay in .buffer/raw/"
        );
        assert_eq!(err_mover.failed_syncs(), 1);

        // Case 3: Rescue path must sync every promoted file BEFORE linking/renaming into data/raw/.
        let tmp_r = tempfile::tempdir().unwrap();
        init_workspace(tmp_r.path()).unwrap();
        let r_part = tmp_r.path().join(".buffer/raw/bbbb2222_00000000.part.flac");
        let r_name = "2026-12-10T10-00-02Z_1s_bbbb2222_00000000.flac";
        let r_dst = tmp_r.path().join("data/raw").join(r_name);
        {
            let mut enc = crate::ffi_flac::FlacEncoder::create(
                &r_part,
                48_000,
                1,
                16,
                5,
                48_000,
                &[
                    ("SILVASONIC_RUN_ID", "bbbb2222"),
                    ("SILVASONIC_SEQ", "0"),
                    ("SILVASONIC_STARTED_AT", "2026-12-10T10:00:02.000000Z"),
                    ("SILVASONIC_CLOCK_SYNCED", "true"),
                ],
            )
            .unwrap();
            enc.write_interleaved(&vec![42i32; 48_000]).unwrap();
            enc.finish().unwrap();
        }
        let rescue_log: Arc<Mutex<Vec<(bool, bool)>>> = Arc::new(Mutex::new(Vec::new()));
        let rescue_log_cb = Arc::clone(&rescue_log);
        let r_dst_check = r_dst.clone();
        let rep =
            rescue_orphans_with_sync_fn(tmp_r.path(), Some("cccc3333"), Some(1), &|_, is_dir| {
                let dst_existed = r_dst_check.exists();
                rescue_log_cb.lock().unwrap().push((is_dir, dst_existed));
                Ok(())
            });
        assert_eq!(rep.rescue_io_errors, 0);
        assert!(r_dst.is_file());
        let rlog = rescue_log.lock().unwrap().clone();
        assert_eq!(
            rlog,
            vec![(false, false), (true, true)],
            "R1 rescue (already-valid): file sync must happen before link/rename into data/ and dir sync after: {rlog:?}"
        );

        // Case 4 (F6): Rescue re-encoded copy path must also sync the `.rescue_*.flac.tmp`
        // replacement copy BEFORE linking/renaming into data/raw/, then sync data/raw/.
        let tmp_re = tempfile::tempdir().unwrap();
        init_workspace(tmp_re.path()).unwrap();
        let re_part = tmp_re
            .path()
            .join(".buffer/raw/dddd4444_00000000.part.flac");
        let re_name = "2026-12-10T10-00-03Z_1s_dddd4444_00000000.flac";
        let re_dst = tmp_re.path().join("data/raw").join(re_name);
        {
            let mut enc = crate::ffi_flac::FlacEncoder::create(
                &re_part,
                48_000,
                1,
                16,
                5,
                48_000,
                &[
                    ("SILVASONIC_RUN_ID", "dddd4444"),
                    ("SILVASONIC_SEQ", "0"),
                    ("SILVASONIC_STARTED_AT", "2026-12-10T10:00:03.000000Z"),
                    ("SILVASONIC_CLOCK_SYNCED", "true"),
                ],
            )
            .unwrap();
            let sig: Vec<i32> = (0..32_768).map(|i| ((i * 31) % 3000) - 1500).collect();
            enc.write_interleaved(&sig).unwrap();
            enc.finish().unwrap();
        }
        // Simulate mid-segment crash (zeroed STREAMINFO MD5 + truncated mid-frame) so rescue
        // MUST re-encode into `.rescue_eeee5555_0.flac.tmp`.
        let mut partial = fs::read(&re_part).unwrap();
        partial[26..42].fill(0);
        partial.truncate(partial.len() * 2 / 3 + 7);
        fs::write(&re_part, &partial).unwrap();
        let _ = set_target_xattr(&re_part, re_name);
        let re_log: Arc<Mutex<Vec<(String, bool, bool)>>> = Arc::new(Mutex::new(Vec::new()));
        let re_log_cb = Arc::clone(&re_log);
        let re_dst_check = re_dst.clone();
        let rep_re =
            rescue_orphans_with_sync_fn(tmp_re.path(), Some("eeee5555"), Some(1), &|p, is_dir| {
                let dst_existed = re_dst_check.exists();
                let fname = p
                    .file_name()
                    .map(|n| n.to_string_lossy().into_owned())
                    .unwrap_or_default();
                re_log_cb.lock().unwrap().push((fname, is_dir, dst_existed));
                Ok(())
            });
        assert_eq!(rep_re.rescue_io_errors, 0);
        assert!(re_dst.is_file());
        let relog = re_log.lock().unwrap().clone();
        assert_eq!(
            relog.len(),
            2,
            "expected scratch file sync then dir sync: {relog:?}"
        );
        assert!(
            relog[0].0.starts_with(".rescue_eeee5555_")
                && relog[0].0.ends_with(".flac.tmp")
                && !relog[0].1
                && !relog[0].2,
            "R1 rescue (re-encoded): replacement scratch file must sync before entering data/: {relog:?}"
        );
        assert!(
            relog[1].1 && relog[1].2,
            "R1 rescue (re-encoded): dir sync must follow link/rename into data/: {relog:?}"
        );
    }

    #[test]
    fn rev1_f1_rescue_failed_sync_remembers_orphan_and_skips_in_same_process() {
        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();

        let make_flac = |path: &Path, run_id: &str, seq: u64, target: &str| {
            let mut enc = crate::ffi_flac::FlacEncoder::create(
                path,
                48_000,
                1,
                16,
                5,
                48_000,
                &[
                    ("SILVASONIC_RUN_ID", run_id),
                    ("SILVASONIC_SEQ", &seq.to_string()),
                    ("SILVASONIC_STARTED_AT", "2026-12-10T10:00:00.000000Z"),
                    ("SILVASONIC_CLOCK_SYNCED", "true"),
                ],
            )
            .unwrap();
            let sig: Vec<i32> = (0..4096).map(|i| ((i * 19) % 2000) - 1000).collect();
            enc.write_interleaved(&sig).unwrap();
            enc.finish().unwrap();
            let _ = set_target_xattr(path, target);
        };

        // Case 1: file fsync fails in rescue -> orphan stays in .buffer/raw and is remembered in FailedSyncSet.
        let p_file_fail = tmp.path().join(".buffer/raw/f1000001_00000000.part.flac");
        make_flac(
            &p_file_fail,
            "f1000001",
            0,
            "2026-12-10T10-00-00Z_1s_f1000001_00000000.flac",
        );
        // Case 2: dir fsync fails in rescue -> rollback leaves orphan in .buffer/processed and remembers it.
        let p_dir_fail = tmp
            .path()
            .join(".buffer/processed/f1000002_00000000.part.flac");
        make_flac(
            &p_dir_fail,
            "f1000002",
            0,
            "2026-12-10T10-00-01Z_1s_f1000002_00000000.flac",
        );

        let failed_syncs = FailedSyncSet::new();
        let active_runs = ActiveRunSet::new();
        let warn_gate = CacheAdviceWarningGate::new_const();
        let out1 = rescue_orphans_with_hooks(
            tmp.path(),
            Some("f1999999"),
            Some(&active_runs),
            Some(&failed_syncs),
            Some(1),
            None,
            &open_file_reader,
            &crate::clock::is_clock_synced,
            Some(&|p, is_dir| {
                if !is_dir && p.to_string_lossy().contains("f1000001") {
                    return Err("injected rescue file fsync EIO".to_string());
                }
                if is_dir && p.to_string_lossy().contains("data/processed") {
                    return Err("injected rescue dir fsync EIO".to_string());
                }
                Ok(())
            }),
            &advise_dontneed_file,
            &warn_gate,
        );
        assert_eq!(out1.report.rescue_io_errors, 2);
        assert_eq!(
            out1.report.failed_syncs, 2,
            "Finding 1: both failed rescue syncs must be counted in RescueReport.failed_syncs"
        );
        assert!(
            p_file_fail.is_file(),
            "file-sync failed orphan stays in .buffer"
        );
        assert!(
            p_dir_fail.is_file(),
            "dir-sync failed orphan stays in .buffer"
        );
        assert!(
            failed_syncs.contains(&p_file_fail),
            "Finding 1: failed file fsync in rescue must record orphan path in FailedSyncSet"
        );
        assert!(
            failed_syncs.contains(&p_dir_fail),
            "Finding 1: failed dir fsync in rescue must record orphan path in FailedSyncSet"
        );

        // Second rescue pass in the SAME process with healthy storage must NOT sync or promote either file.
        let synced_second: Arc<Mutex<Vec<PathBuf>>> = Arc::new(Mutex::new(Vec::new()));
        let synced_cb = Arc::clone(&synced_second);
        let warn_gate2 = CacheAdviceWarningGate::new_const();
        let out2 = rescue_orphans_with_hooks(
            tmp.path(),
            Some("f1999998"),
            Some(&active_runs),
            Some(&failed_syncs),
            Some(1),
            None,
            &open_file_reader,
            &crate::clock::is_clock_synced,
            Some(&|p, _is_dir| {
                synced_cb.lock().unwrap().push(p.to_path_buf());
                Ok(())
            }),
            &advise_dontneed_file,
            &warn_gate2,
        );
        assert_eq!(out2.report.rescue_io_errors, 0);
        assert_eq!(out2.report.failed_syncs, 0);
        assert!(
            synced_second.lock().unwrap().is_empty(),
            "Finding 1: same process must not re-sync orphans after rescue fsync failed: {:?}",
            synced_second.lock().unwrap()
        );
        assert!(p_file_fail.is_file());
        assert!(p_dir_fail.is_file());
    }

    #[test]
    fn r3_durable_mover_injected_advice_failure_warns_once_and_promotes_three_segments() {
        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let buf_dir = tmp.path().join(".buffer/raw");
        let data_dir = tmp.path().join("data/raw");

        let advise_calls = Arc::new(AtomicUsize::new(0));
        let advise_cb = Arc::clone(&advise_calls);
        let warn_gate = CacheAdviceWarningGate::new();
        let events: Arc<Mutex<Vec<MoverEvent>>> = Arc::new(Mutex::new(Vec::new()));
        let events_cb = Arc::clone(&events);

        let mut mover = DurableMover::with_advise_fn(
            "raw",
            Arc::new(move |_file| {
                advise_cb.fetch_add(1, Ordering::SeqCst);
                Err(libc::EINVAL)
            }),
            Arc::clone(&warn_gate),
            Some(Arc::new(move |ev| events_cb.lock().unwrap().push(ev))),
        );

        for seq in 0u64..3 {
            let src = buf_dir.join(format!("aa330001_{seq:08}.part.flac"));
            let payload = format!("segment-payload-{seq}");
            fs::write(&src, payload.as_bytes()).unwrap();
            let final_name = format!("2026-12-12T10-00-0{seq}Z_1s_aa330001_{seq:08}.flac");
            mover.enqueue(PromoteRequest {
                src,
                data_dir: data_dir.clone(),
                final_name,
                size_bytes: payload.len() as u64,
                seq,
            });
        }
        assert!(mover.finish_and_wait_until(Instant::now() + Duration::from_secs(5)));

        assert_eq!(
            advise_calls.load(Ordering::SeqCst),
            3,
            "advise hook must run once per synced segment file (not on directories)"
        );
        assert_eq!(
            warn_gate.warnings_emitted(),
            1,
            "R1/R3: failed cache advice must emit exactly one warning per run"
        );
        assert_eq!(
            mover.failed_syncs(),
            0,
            "R1/R3: failed cache advice must never increment failed_syncs"
        );
        let recorded = events.lock().unwrap();
        assert_eq!(recorded.len(), 3);
        assert!(recorded
            .iter()
            .all(|ev| matches!(ev, MoverEvent::Promoted { .. })));
        assert_eq!(fs::read_dir(&data_dir).unwrap().flatten().count(), 3);
        assert!(fs::read_dir(&buf_dir).unwrap().next().is_none());
    }

    #[test]
    fn r1_advise_uses_same_synced_inode_and_never_runs_on_dir_or_failed_open() {
        use std::os::unix::fs::MetadataExt;

        let tmp = tempfile::tempdir().unwrap();
        let seg = tmp.path().join("seg.part.flac");
        fs::write(&seg, b"payload-for-inode-check").unwrap();
        let expected_ino = fs::metadata(&seg).unwrap().ino();

        let seen_inos: Arc<Mutex<Vec<u64>>> = Arc::new(Mutex::new(Vec::new()));
        let seen_cb = Arc::clone(&seen_inos);
        let gate = CacheAdviceWarningGate::new_const();

        // File sync: advise receives the exact synced File descriptor matching `seg`'s inode.
        fsync_path_with_advice(
            &seg,
            false,
            "raw",
            "seg.flac",
            &|f| {
                seen_cb.lock().unwrap().push(f.metadata().unwrap().ino());
                Ok(())
            },
            &gate,
        )
        .unwrap();
        assert_eq!(*seen_inos.lock().unwrap(), vec![expected_ino]);
        assert_eq!(gate.warnings_emitted(), 0);

        // Directory sync: advise must NOT be called.
        fsync_path_with_advice(
            tmp.path(),
            true,
            "raw",
            "seg.flac",
            &|_f| {
                seen_cb.lock().unwrap().push(0);
                Ok(())
            },
            &gate,
        )
        .unwrap();
        assert_eq!(*seen_inos.lock().unwrap(), vec![expected_ino]);

        // Failed open/sync: advise must NOT be called.
        let missing = tmp.path().join("does-not-exist.flac");
        let err = fsync_path_with_advice(
            &missing,
            false,
            "raw",
            "missing.flac",
            &|_f| {
                seen_cb.lock().unwrap().push(999);
                Err(libc::EIO)
            },
            &gate,
        );
        assert!(err.is_err());
        assert_eq!(*seen_inos.lock().unwrap(), vec![expected_ino]);
        assert_eq!(gate.warnings_emitted(), 0);
    }

    #[test]
    fn r3_rescue_injected_advice_failure_warns_once_and_promotes_valid_reencoded_and_wav() {
        use crate::ffi_flac::FlacEncoder;

        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let buf_raw = tmp.path().join(".buffer/raw");
        let data_raw = tmp.path().join("data/raw");

        let sr = 48_000u32;
        let frames = 16_384u64;
        let samples: Vec<i32> = (0..frames)
            .map(|i| ((i % 251) as i32) * 37 - 4000)
            .collect();

        // 1. Already-valid FLAC orphan
        let valid_part = buf_raw.join("cc330001_00000000.part.flac");
        {
            let mut enc = FlacEncoder::create(
                &valid_part,
                sr,
                1,
                16,
                5,
                frames,
                &[
                    ("SILVASONIC_RUN_ID", "cc330001"),
                    ("SILVASONIC_SEQ", "0"),
                    ("SILVASONIC_STARTED_AT", "2026-12-12T10:00:00.000000Z"),
                    ("SILVASONIC_CLOCK_SYNCED", "true"),
                ],
            )
            .unwrap();
            enc.write_interleaved(&samples).unwrap();
            enc.finish().unwrap();
        }

        // 2. Unfinished FLAC orphan (must re-encode)
        let reenc_part = buf_raw.join("cc330001_00000001.part.flac");
        {
            let mut enc = FlacEncoder::create(
                &reenc_part,
                sr,
                1,
                16,
                5,
                frames,
                &[
                    ("SILVASONIC_RUN_ID", "cc330001"),
                    ("SILVASONIC_SEQ", "1"),
                    ("SILVASONIC_STARTED_AT", "2026-12-12T10:00:01.000000Z"),
                    ("SILVASONIC_CLOCK_SYNCED", "true"),
                ],
            )
            .unwrap();
            enc.write_interleaved(&samples).unwrap();
            enc.finish().unwrap();
        }
        let mut partial = fs::read(&reenc_part).unwrap();
        partial[26..42].fill(0);
        partial.truncate(partial.len() * 3 / 4 + 5);
        fs::write(&reenc_part, &partial).unwrap();

        // 3. Unfinalized WAV orphan
        let wav_part = buf_raw.join("cc330001_00000002.part.wav");
        {
            let mut w =
                crate::wav::WavWriter::create(&wav_part, sr, 1, crate::config::SampleFormat::S16LE)
                    .unwrap();
            w.write_interleaved(&samples).unwrap();
        }

        let advise_calls = Arc::new(AtomicUsize::new(0));
        let advise_cb = Arc::clone(&advise_calls);
        let warn_gate = CacheAdviceWarningGate::new_const();
        let report = rescue_orphans_with_advise_fn(
            tmp.path(),
            Some("dd330001"),
            Some(1),
            &|_f| {
                advise_cb.fetch_add(1, Ordering::SeqCst);
                Err(libc::EINVAL)
            },
            &warn_gate,
        );

        assert_eq!(report.rescue_io_errors, 0);
        assert_eq!(report.failed_syncs, 0);
        assert_eq!(
            advise_calls.load(Ordering::SeqCst),
            3,
            "all 3 rescued segments (valid FLAC, re-encoded FLAC, WAV) must run cache advice"
        );
        assert_eq!(
            warn_gate.warnings_emitted(),
            1,
            "R1/R3: failed cache advice across 3 rescued segments must warn exactly once"
        );
        assert_eq!(fs::read_dir(&data_raw).unwrap().flatten().count(), 3);
        assert!(fs::read_dir(&buf_raw).unwrap().next().is_none());
    }

    #[test]
    fn c1_persistent_mover_warns_once_per_run_id_even_when_interleaved() {
        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let buf_dir = tmp.path().join(".buffer/raw");
        let data_dir = tmp.path().join("data/raw");

        let advise_calls = Arc::new(AtomicUsize::new(0));
        let advise_cb = Arc::clone(&advise_calls);
        let mut mover = DurableMover::with_advise_fn(
            "raw",
            Arc::new(move |_f| {
                advise_cb.fetch_add(1, Ordering::SeqCst);
                Err(libc::EINVAL)
            }),
            CacheAdviceWarningGate::new(),
            None,
        );
        let handle = mover.handle();
        let gate_run1 = CacheAdviceWarningGate::for_run("aa440001");
        let gate_run2 = CacheAdviceWarningGate::for_run("bb440002");

        // Interleave segments from run 1 and run 2 on the same persistent mover.
        for (idx, (run_id, seq, gate)) in [
            ("aa440001", 0u64, &gate_run1),
            ("aa440001", 1u64, &gate_run1),
            ("bb440002", 0u64, &gate_run2),
            ("aa440001", 2u64, &gate_run1),
            ("bb440002", 1u64, &gate_run2),
        ]
        .into_iter()
        .enumerate()
        {
            let src = buf_dir.join(format!("{run_id}_{seq:08}.part.flac"));
            let payload = format!("seg-{idx}");
            fs::write(&src, payload.as_bytes()).unwrap();
            let final_name = format!("2026-12-12T10-00-0{idx}Z_1s_{run_id}_{seq:08}.flac");
            handle.enqueue_with_callback_and_gate(
                PromoteRequest {
                    src,
                    data_dir: data_dir.clone(),
                    final_name,
                    size_bytes: payload.len() as u64,
                    seq,
                },
                None,
                None,
                Some(Arc::clone(gate)),
            );
        }
        assert!(mover.finish_and_wait_until(Instant::now() + Duration::from_secs(5)));

        assert_eq!(advise_calls.load(Ordering::SeqCst), 5);
        assert_eq!(gate_run1.run_id(), Some("aa440001"));
        assert_eq!(gate_run2.run_id(), Some("bb440002"));
        assert_eq!(
            gate_run1.warnings_emitted(),
            1,
            "run 1 must warn exactly once across its 3 segments"
        );
        assert_eq!(
            gate_run2.warnings_emitted(),
            1,
            "run 2 must warn exactly once across its 2 segments"
        );
        assert_eq!(mover.failed_syncs(), 0);
        assert_eq!(fs::read_dir(&data_dir).unwrap().flatten().count(), 5);
    }
}
