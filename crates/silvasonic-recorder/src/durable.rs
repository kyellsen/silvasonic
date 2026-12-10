//! Durable segment promotion (`fsync` + atomic `rename` + `fsync(dir)`),
//! workspace layout, xattr target tagging, and startup orphan rescue.
//!
//! Mirrors `services/recorder/src/silvasonic/recorder/durable.py` and
//! `workspace.py`:
//! - One persistent helper thread per stream (never unbounded `thread::spawn`).
//! - Bounded wait (`SYNC_TIMEOUT_S`): a slow disk costs durability, never
//!   recording and never creates phantom promotions (`rename` always completes
//!   before `Ok` is returned).
//! - Sync failures never abort the recording pipeline (Data Capture Integrity).
//! - Strict xattr validation and non-overwriting orphan rescue (`.collision`).

use std::collections::{HashMap, HashSet, VecDeque};
use std::ffi::CString;
use std::fs::{self, File, OpenOptions};
use std::io::{ErrorKind, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering as AtomicOrdering};
use std::sync::{Arc, Condvar, Mutex, OnceLock};
use std::thread;
use std::time::{Duration, Instant, UNIX_EPOCH};

use serde_json::json;

use crate::clock::{format_segment_stamp, now_utc_parts, parse_rfc3339_unix_secs};
use crate::config::OutputFormat;
use crate::ffi_flac::{
    open_file_reader, verify_or_rescue_flac_with_opener, FlacHeaderInfo, FlacRescueDamage,
    FlacRescueResult, ReaderOpener, TailLoss,
};
use crate::logging;

/// Maximum time a promotion waits for `fsync(file)` + `rename` + `fsync(dir)`
/// before falling back to non-blocking background catch-up (matches `durable.py`).
pub const SYNC_TIMEOUT_S: f64 = 5.0;

/// Maximum number of deferred files kept in the catch-up sync queue per stream.
pub const DEBT_MAX: usize = 256;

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

/// Return `<workspace>/.buffer/pending_sync/<stream>` where durability markers live (C-2).
pub fn pending_sync_dir(workspace: &Path, stream: &str) -> PathBuf {
    workspace.join(".buffer").join("pending_sync").join(stream)
}

static IN_FLIGHT_RENAMES: OnceLock<Mutex<HashSet<PathBuf>>> = OnceLock::new();
static VERIFY_TMP_SEQ: AtomicU64 = AtomicU64::new(0);

fn in_flight_renames() -> &'static Mutex<HashSet<PathBuf>> {
    IN_FLIGHT_RENAMES.get_or_init(|| Mutex::new(HashSet::new()))
}

struct InFlightRenameGuard(PathBuf);

impl InFlightRenameGuard {
    fn enter(marker: &Path) -> Self {
        let path = marker.to_path_buf();
        in_flight_renames()
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .insert(path.clone());
        Self(path)
    }
}

impl Drop for InFlightRenameGuard {
    fn drop(&mut self) {
        in_flight_renames()
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .remove(&self.0);
    }
}

fn is_in_flight_rename(marker: &Path) -> bool {
    in_flight_renames()
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .contains(marker)
}

/// Count segment files currently awaiting durable sync confirmation across all streams (O(M)).
pub fn count_pending_sync_markers(workspace: &Path) -> u64 {
    let mut total = 0u64;
    for stream in ["raw", "processed"] {
        let dir = pending_sync_dir(workspace, stream);
        let Ok(entries) = fs::read_dir(&dir) else {
            continue;
        };
        for entry in entries.flatten() {
            let is_dot = entry
                .file_name()
                .to_str()
                .map(|s| s.starts_with('.'))
                .unwrap_or(false);
            if !is_dot && entry.file_type().map(|ft| ft.is_file()).unwrap_or(false) {
                total = total.saturating_add(1);
            }
        }
    }
    total
}

fn marker_path_for_promotion(data_dir: &Path, final_name: &str) -> Option<PathBuf> {
    let stream = data_dir.file_name()?.to_str()?;
    let data_parent = data_dir.parent()?;
    if data_parent.file_name()?.to_str()? != "data" {
        return None;
    }
    let workspace = data_parent.parent()?;
    Some(pending_sync_dir(workspace, stream).join(final_name))
}

fn create_pending_sync_marker(marker: &Path) -> Result<(), std::io::Error> {
    if let Some(parent) = marker.parent() {
        if !parent.is_dir() {
            if let Err(err) = fs::create_dir_all(parent) {
                logging::warning(
                    "durable.pending_sync_marker_failed",
                    &[
                        ("marker", json!(marker.display().to_string())),
                        ("error", json!(err.to_string())),
                    ],
                );
                return Err(err);
            }
        }
    }
    match OpenOptions::new()
        .create(true)
        .write(true)
        .truncate(true)
        .open(marker)
    {
        Ok(_) => Ok(()),
        Err(err) => {
            logging::warning(
                "durable.pending_sync_marker_failed",
                &[
                    ("marker", json!(marker.display().to_string())),
                    ("error", json!(err.to_string())),
                ],
            );
            Err(err)
        }
    }
}

/// Ensure `<workspace>/.buffer/{raw,processed,pending_sync/{raw,processed}}` and
/// `<workspace>/data/{raw,processed}` exist.
pub fn init_workspace(workspace: &Path) -> Result<(), String> {
    for sub in [
        ".buffer/raw",
        ".buffer/processed",
        ".buffer/pending_sync/raw",
        ".buffer/pending_sync/processed",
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

struct RescueSyncRequest {
    path: PathBuf,
    is_dir: bool,
}

struct RescueSyncState {
    pending: Option<RescueSyncRequest>,
    result: Option<Result<(), String>>,
    shutdown: bool,
}

/// Single-thread bounded-wait fsync helper scoped to one rescue / verification pass (M-3).
/// Never spawns unbounded threads if storage stalls, and never deletes an orphan before
/// its replacement copy and destination directory have finished syncing.
struct RescueSyncer {
    sync_fn: SyncFn,
    timeout: Duration,
    shared: Option<Arc<(Mutex<RescueSyncState>, Condvar)>>,
    worker: Option<thread::JoinHandle<()>>,
    wedged: bool,
}

impl RescueSyncer {
    fn new(sync_fn: SyncFn, timeout: Duration) -> Self {
        Self {
            sync_fn,
            timeout,
            shared: None,
            worker: None,
            wedged: false,
        }
    }

    fn ensure_worker(&mut self) -> Arc<(Mutex<RescueSyncState>, Condvar)> {
        if let Some(ref s) = self.shared {
            return Arc::clone(s);
        }
        let shared = Arc::new((
            Mutex::new(RescueSyncState {
                pending: None,
                result: None,
                shutdown: false,
            }),
            Condvar::new(),
        ));
        let bg = Arc::clone(&shared);
        let sync_fn = Arc::clone(&self.sync_fn);
        let handle = thread::Builder::new()
            .name("silva-rescue-sync".to_string())
            .spawn(move || {
                let (lock, cv) = &*bg;
                loop {
                    let req = {
                        let mut g = lock.lock().unwrap_or_else(|e| e.into_inner());
                        while g.pending.is_none() && !g.shutdown {
                            g = cv.wait(g).unwrap_or_else(|e| e.into_inner());
                        }
                        if g.pending.is_none() && g.shutdown {
                            return;
                        }
                        g.pending.take()
                    };
                    if let Some(req) = req {
                        let res = (sync_fn)(&req.path, req.is_dir);
                        let mut g = lock.lock().unwrap_or_else(|e| e.into_inner());
                        g.result = Some(res);
                        cv.notify_all();
                    }
                }
            })
            .ok();
        self.shared = Some(Arc::clone(&shared));
        self.worker = handle;
        shared
    }

    fn sync(&mut self, path: &Path, is_dir: bool) -> Result<(), String> {
        if self.wedged {
            return Err(format!(
                "fsync {} skipped: rescue sync helper still stalled",
                path.display()
            ));
        }
        if self.timeout.is_zero() {
            return (self.sync_fn)(path, is_dir);
        }
        let shared = self.ensure_worker();
        if self.worker.is_none() {
            return (self.sync_fn)(path, is_dir);
        }
        let (lock, cv) = &*shared;
        let deadline = Instant::now() + self.timeout;
        let mut g = lock.lock().unwrap_or_else(|e| e.into_inner());
        g.result = None;
        g.pending = Some(RescueSyncRequest {
            path: path.to_path_buf(),
            is_dir,
        });
        cv.notify_all();
        while g.result.is_none() {
            let rem = deadline.saturating_duration_since(Instant::now());
            if rem.is_zero() {
                self.wedged = true;
                return Err(format!(
                    "fsync {} timed out after {:.2}s",
                    path.display(),
                    self.timeout.as_secs_f64()
                ));
            }
            let (ng, wait_res) = cv.wait_timeout(g, rem).unwrap_or_else(|e| e.into_inner());
            g = ng;
            if wait_res.timed_out() && g.result.is_none() {
                self.wedged = true;
                return Err(format!(
                    "fsync {} timed out after {:.2}s",
                    path.display(),
                    self.timeout.as_secs_f64()
                ));
            }
        }
        g.result
            .take()
            .unwrap_or_else(|| Err("rescue sync returned no result".to_string()))
    }
}

impl Drop for RescueSyncer {
    fn drop(&mut self) {
        if let Some(ref shared) = self.shared {
            let (lock, cv) = &**shared;
            if let Ok(mut g) = lock.lock() {
                g.shutdown = true;
                cv.notify_all();
            }
        }
        if !self.wedged {
            if let Some(h) = self.worker.take() {
                let _ = h.join();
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

/// Move `src` into `<workspace>/data/recovered/` under a guaranteed-unique name,
/// syncing both destination file and `recovered_dir` before removing `src` (M-3).
fn move_to_recovered(
    src: &Path,
    recovered_dir: &Path,
    stream: &str,
    orig_name: &str,
    ext_override: Option<&str>,
    syncer: &mut RescueSyncer,
) -> Result<PathBuf, std::io::Error> {
    fs::create_dir_all(recovered_dir)?;
    syncer.sync(src, false).map_err(std::io::Error::other)?;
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
                if let Err(err) = syncer.sync(recovered_dir, true) {
                    let _ = fs::remove_file(&dst);
                    return Err(std::io::Error::other(err));
                }
                let _ = fs::remove_file(src);
                return Ok(dst);
            }
            LinkMoveOutcome::Renamed => {
                if let Err(err) = syncer.sync(recovered_dir, true) {
                    let _ = fs::rename(&dst, src);
                    return Err(std::io::Error::other(err));
                }
                return Ok(dst);
            }
            LinkMoveOutcome::AlreadyExists => continue,
            LinkMoveOutcome::Error(err) => return Err(err),
        }
    }
    Err(std::io::Error::new(
        ErrorKind::AlreadyExists,
        "exhausted unique names in recovered/",
    ))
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
    syncer: &mut RescueSyncer,
) -> Result<PathBuf, std::io::Error> {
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
                    if let Err(err) = syncer.sync(dir, true) {
                        let _ = fs::remove_file(&candidate);
                        return Err(std::io::Error::other(err));
                    }
                }
                let _ = fs::remove_file(src);
                return Ok(candidate);
            }
            LinkMoveOutcome::Renamed => {
                if let Some(dir) = candidate.parent() {
                    if let Err(err) = syncer.sync(dir, true) {
                        let _ = fs::rename(&candidate, src);
                        return Err(std::io::Error::other(err));
                    }
                }
                return Ok(candidate);
            }
            LinkMoveOutcome::AlreadyExists => continue,
            LinkMoveOutcome::Error(err) => return Err(err),
        }
    }
    Err(std::io::Error::new(
        std::io::ErrorKind::AlreadyExists,
        format!("exhausted unique .collision names for {file_name}"),
    ))
}

/// Summary of startup/restart orphan rescue and pending-sync verification (C-1 / C-2 / H-1 / M-2).
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct RescueReport {
    pub rescued_damaged_segments: u64,
    pub rescued_replaced_frames: u64,
    pub rescued_replaced_ms: u64,
    pub rescued_dropped_tail_frames: u64,
    pub rescued_dropped_tail_ms: u64,
    pub rescue_io_errors: u64,
}

impl RescueReport {
    pub fn record_io_error(&mut self) {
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
    syncer: &mut RescueSyncer,
) {
    // M-3: sync the replacement copy BEFORE linking it into `data/` or removing `orig_path`.
    if let Err(err) = syncer.sync(src_to_move, false) {
        if remove_orig_on_success && orig_path != src_to_move {
            let _ = fs::remove_file(src_to_move);
        }
        report.record_io_error();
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
            // M-3: sync `data_dir` BEFORE removing the original orphan. If dir sync fails or
            // times out, remove the copy so the orphan stays intact in `.buffer/` for retry.
            if let Err(err) = syncer.sync(data_dir, true) {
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
                report.record_io_error();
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
            match move_to_unique_collision(src_to_move, orig_path, file_name, syncer) {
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
                    // Collision move failed: preserve `orig_path` untouched and only clean
                    // up any distinct temporary re-encoded file.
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

/// Rescue leftover files in `.buffer/{raw,processed}` on startup.
///
/// Data Capture Integrity (A1-F1, C-1, C-3):
/// - Removes ONLY 0-byte empty files.
/// - Preserves `.collision` files untouched for human inspection.
/// - Any non-empty unfinished FLAC segment is finished (re-encoded into a valid
///   FLAC with exact `STREAMINFO.total_samples` and MD5) and promoted under the
///   segment name it would have had (via xattr, Vorbis tags, or mtime minus
///   decoded audio duration). Already-valid FLACs are promoted without re-encoding.
/// - Damaged FLACs keep their exact timeline via zero-filled stretches, carry
///   `SILVASONIC_RESCUED_REPLACED_FRAMES=<N>`, log a warning, and increment the
///   returned [`RescueReport`] damage counters.
/// - Unfinished WAV orphans have their RIFF/data headers finalized and are promoted.
/// - Any non-empty file whose segment name cannot be derived, or that cannot be
///   decoded as audio, is NEVER deleted: it is preserved under a unique name in
///   `<workspace>/data/recovered/` beside the stream data directories.
/// - Storage I/O errors during rescue keep the orphan in `.buffer/` for next start.
pub fn rescue_orphans(workspace: &Path) -> RescueReport {
    rescue_orphans_with_duration(workspace, None)
}

/// Outcome of checking at most one pending-sync marker (M-1).
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct PendingSyncCheckStep {
    /// True if one pending-sync marker was examined during this call.
    pub checked: bool,
    /// True if the examined marker was verified/repaired/removed cleanly.
    pub resolved: bool,
    /// Damage and I/O error counters observed while checking this single marker.
    pub report: RescueReport,
    /// Pending-sync markers remaining on disk across all streams after this call.
    pub remaining: u64,
}

/// Incremental one-marker-at-a-time checker for `.buffer/pending_sync/{raw,processed}/` (M-1).
///
/// Safe to drive on a background thread after capture has started and while live
/// [`DurableMover`] promotions run concurrently:
/// - Processes at most **one** marked file per [`PendingSyncChecker::step`] call.
/// - Never holds any lock needed by the writer across a decode or an `fsync`.
/// - Skips any marker whose promotion is currently inside the microsecond
///   `create_marker -> rename` window (`IN_FLIGHT_RENAMES`).
/// - Tracks markers that hit a transient I/O error in the current pass so one
///   unreadable sector never starves the rest of the backlog.
pub struct PendingSyncChecker {
    workspace: PathBuf,
    failed_this_pass: HashSet<PathBuf>,
}

impl PendingSyncChecker {
    pub fn new(workspace: impl Into<PathBuf>) -> Self {
        Self {
            workspace: workspace.into(),
            failed_this_pass: HashSet::new(),
        }
    }

    /// Clear remembered transient I/O failures so a later pass can retry them.
    pub fn reset_failed(&mut self) {
        self.failed_this_pass.clear();
    }

    /// Check and resolve at most one pending-sync marker, returning how many markers remain.
    pub fn step(&mut self) -> PendingSyncCheckStep {
        let mut syncer = RescueSyncer::new(
            Arc::new(fsync_path),
            Duration::from_secs_f64(SYNC_TIMEOUT_S),
        );
        self.step_with_hooks(&open_file_reader, &mut syncer)
    }

    fn step_with_hooks(
        &mut self,
        open_reader: &ReaderOpener,
        syncer: &mut RescueSyncer,
    ) -> PendingSyncCheckStep {
        let mut report = RescueReport::default();
        let recovered_dir = self.workspace.join("data").join("recovered");
        let pid = std::process::id();

        for stream in ["raw", "processed"] {
            let marker_dir = pending_sync_dir(&self.workspace, stream);
            let buf_dir = self.workspace.join(".buffer").join(stream);
            let data_dir = self.workspace.join("data").join(stream);
            let Ok(entries) = fs::read_dir(&marker_dir) else {
                continue;
            };
            let mut markers: Vec<PathBuf> = entries
                .flatten()
                .filter(|e| {
                    let is_dot = e
                        .file_name()
                        .to_str()
                        .map(|s| s.starts_with('.'))
                        .unwrap_or(false);
                    !is_dot && e.file_type().map(|ft| ft.is_file()).unwrap_or(false)
                })
                .map(|e| e.path())
                .collect();
            markers.sort();

            for marker_path in markers {
                if self.failed_this_pass.contains(&marker_path) || is_in_flight_rename(&marker_path)
                {
                    continue;
                }
                // Re-check marker existence in case a concurrent `DurableMover` helper
                // already completed syncing and removed it since `read_dir`.
                if !marker_path.is_file() {
                    continue;
                }

                let Some(final_name) = marker_path
                    .file_name()
                    .map(|n| n.to_string_lossy().into_owned())
                else {
                    continue;
                };

                let resolved = verify_single_pending_sync_marker(
                    stream,
                    &marker_path,
                    &final_name,
                    &buf_dir,
                    &data_dir,
                    &recovered_dir,
                    pid,
                    &mut report,
                    open_reader,
                    syncer,
                );
                if !resolved {
                    self.failed_this_pass.insert(marker_path);
                }
                return PendingSyncCheckStep {
                    checked: true,
                    resolved,
                    report,
                    remaining: count_pending_sync_markers(&self.workspace),
                };
            }
        }

        PendingSyncCheckStep {
            checked: false,
            resolved: false,
            report,
            remaining: count_pending_sync_markers(&self.workspace),
        }
    }
}

/// Check at most one pending-sync marker in `<workspace>/.buffer/pending_sync/{raw,processed}/`,
/// safe to call concurrently while capture and [`DurableMover`] promotion run (M-1).
///
/// Returns a [`PendingSyncCheckStep`] containing the per-file [`RescueReport`] and the
/// count of markers still remaining on disk.
pub fn verify_one_pending_sync_marker(workspace: &Path) -> PendingSyncCheckStep {
    PendingSyncChecker::new(workspace).step()
}

#[allow(clippy::too_many_arguments)]
fn verify_single_pending_sync_marker(
    stream: &str,
    marker_path: &Path,
    final_name: &str,
    buf_dir: &Path,
    data_dir: &Path,
    recovered_dir: &Path,
    pid: u32,
    report: &mut RescueReport,
    open_reader: &ReaderOpener,
    syncer: &mut RescueSyncer,
) -> bool {
    if !is_valid_segment_filename(final_name) {
        logging::warning(
            "workspace.pending_sync_invalid_marker",
            &[("stream", json!(stream)), ("marker", json!(final_name))],
        );
        let _ = fs::remove_file(marker_path);
        return true;
    }

    let dst = data_dir.join(final_name);
    let meta = match fs::metadata(&dst) {
        Ok(m) => m,
        Err(e) if e.kind() == ErrorKind::NotFound => {
            // Re-check in-flight rename guard before treating missing destination as stale.
            if is_in_flight_rename(marker_path) {
                return false;
            }
            let _ = fs::remove_file(marker_path);
            logging::info(
                "workspace.pending_sync_stale_removed",
                &[("stream", json!(stream)), ("filename", json!(final_name))],
            );
            return true;
        }
        Err(err) => {
            report.record_io_error();
            logging::warning(
                "workspace.pending_sync_io_error",
                &[
                    ("stream", json!(stream)),
                    ("filename", json!(final_name)),
                    ("error", json!(err.to_string())),
                ],
            );
            return false;
        }
    };

    if !meta.is_file() {
        return false;
    }
    if meta.len() == 0 {
        return match fs::remove_file(&dst) {
            Ok(()) => {
                let _ = syncer.sync(data_dir, true);
                let _ = fs::remove_file(marker_path);
                logging::warning(
                    "workspace.pending_sync_empty_removed",
                    &[("stream", json!(stream)), ("filename", json!(final_name))],
                );
                true
            }
            Err(err) => {
                report.record_io_error();
                logging::warning(
                    "workspace.pending_sync_io_error",
                    &[
                        ("stream", json!(stream)),
                        ("filename", json!(final_name)),
                        ("error", json!(err.to_string())),
                    ],
                );
                false
            }
        };
    }

    if final_name.ends_with(".flac") {
        let seq = VERIFY_TMP_SEQ.fetch_add(1, AtomicOrdering::Relaxed);
        let tmp_rescued = buf_dir.join(format!(".verify_{pid}_{seq}.flac.tmp"));
        match verify_or_rescue_flac_with_opener(&dst, &tmp_rescued, 5, true, open_reader) {
            Ok(FlacRescueResult::AlreadyValid { .. }) => {
                if let Err(err) = syncer
                    .sync(&dst, false)
                    .and_then(|()| syncer.sync(data_dir, true))
                {
                    report.record_io_error();
                    logging::warning(
                        "workspace.pending_sync_io_error",
                        &[
                            ("stream", json!(stream)),
                            ("filename", json!(final_name)),
                            ("error", json!(err)),
                        ],
                    );
                    false
                } else {
                    let _ = fs::remove_file(marker_path);
                    logging::info(
                        "workspace.pending_sync_verified",
                        &[("stream", json!(stream)), ("filename", json!(final_name))],
                    );
                    true
                }
            }
            Ok(FlacRescueResult::Reencoded {
                info,
                frames,
                damage,
            }) => {
                if let Err(err) = syncer
                    .sync(&tmp_rescued, false)
                    .and_then(|()| {
                        fs::rename(&tmp_rescued, &dst).map_err(|e| {
                            format!("rename {} -> {}: {e}", tmp_rescued.display(), dst.display())
                        })
                    })
                    .and_then(|()| syncer.sync(data_dir, true))
                {
                    let _ = fs::remove_file(&tmp_rescued);
                    report.record_io_error();
                    logging::warning(
                        "workspace.pending_sync_io_error",
                        &[
                            ("stream", json!(stream)),
                            ("filename", json!(final_name)),
                            ("error", json!(err)),
                        ],
                    );
                    false
                } else {
                    let _ = fs::remove_file(marker_path);
                    if damage.is_damaged() {
                        report.record_damage(damage, info.sample_rate_hz);
                    }
                    let replaced_s = ((damage.replaced_frames as f64
                        / f64::from(info.sample_rate_hz.max(1)))
                        * 1000.0)
                        .round()
                        / 1000.0;
                    let (dropped_tail_val, dropped_tail_s_val) =
                        dropped_tail_log_fields(damage, info.sample_rate_hz);
                    logging::warning(
                        "workspace.pending_sync_rescued",
                        &[
                            ("stream", json!(stream)),
                            ("filename", json!(final_name)),
                            ("frames", json!(frames)),
                            ("decode_errors", json!(damage.decode_errors)),
                            ("replaced_frames", json!(damage.replaced_frames)),
                            ("replaced_s", json!(replaced_s)),
                            ("dropped_tail_frames", dropped_tail_val),
                            ("dropped_tail_s", dropped_tail_s_val),
                            ("header_mismatch", json!(damage.header_mismatch)),
                        ],
                    );
                    true
                }
            }
            Ok(FlacRescueResult::Unrecoverable) => {
                let _ = fs::remove_file(&tmp_rescued);
                match move_to_recovered(
                    &dst,
                    recovered_dir,
                    stream,
                    final_name,
                    Some("flac"),
                    syncer,
                ) {
                    Ok(rec) => {
                        let _ = syncer.sync(data_dir, true);
                        let _ = fs::remove_file(marker_path);
                        logging::warning(
                            "workspace.pending_sync_recovered",
                            &[
                                ("stream", json!(stream)),
                                ("filename", json!(final_name)),
                                ("recovered", json!(rec.display().to_string())),
                            ],
                        );
                        true
                    }
                    Err(err) => {
                        report.record_io_error();
                        logging::warning(
                            "workspace.pending_sync_io_error",
                            &[
                                ("stream", json!(stream)),
                                ("filename", json!(final_name)),
                                ("error", json!(err.to_string())),
                            ],
                        );
                        false
                    }
                }
            }
            Err(err) => {
                let _ = fs::remove_file(&tmp_rescued);
                report.record_io_error();
                logging::warning(
                    "workspace.pending_sync_io_error",
                    &[
                        ("stream", json!(stream)),
                        ("filename", json!(final_name)),
                        ("error", json!(err)),
                    ],
                );
                false
            }
        }
    } else if final_name.ends_with(".wav") {
        match verify_or_finalize_wav(&dst) {
            Ok(Some((_sr, frames, was_repaired))) => {
                if let Err(err) = syncer
                    .sync(&dst, false)
                    .and_then(|()| syncer.sync(data_dir, true))
                {
                    report.record_io_error();
                    logging::warning(
                        "workspace.pending_sync_io_error",
                        &[
                            ("stream", json!(stream)),
                            ("filename", json!(final_name)),
                            ("error", json!(err)),
                        ],
                    );
                    false
                } else {
                    let _ = fs::remove_file(marker_path);
                    if was_repaired {
                        logging::warning(
                            "workspace.pending_sync_rescued",
                            &[
                                ("stream", json!(stream)),
                                ("filename", json!(final_name)),
                                ("frames", json!(frames)),
                            ],
                        );
                    } else {
                        logging::info(
                            "workspace.pending_sync_verified",
                            &[("stream", json!(stream)), ("filename", json!(final_name))],
                        );
                    }
                    true
                }
            }
            Ok(None) => {
                match move_to_recovered(
                    &dst,
                    recovered_dir,
                    stream,
                    final_name,
                    Some("wav"),
                    syncer,
                ) {
                    Ok(rec) => {
                        let _ = syncer.sync(data_dir, true);
                        let _ = fs::remove_file(marker_path);
                        logging::warning(
                            "workspace.pending_sync_recovered",
                            &[
                                ("stream", json!(stream)),
                                ("filename", json!(final_name)),
                                ("recovered", json!(rec.display().to_string())),
                            ],
                        );
                        true
                    }
                    Err(err) => {
                        report.record_io_error();
                        logging::warning(
                            "workspace.pending_sync_io_error",
                            &[
                                ("stream", json!(stream)),
                                ("filename", json!(final_name)),
                                ("error", json!(err.to_string())),
                            ],
                        );
                        false
                    }
                }
            }
            Err(err) => {
                report.record_io_error();
                logging::warning(
                    "workspace.pending_sync_io_error",
                    &[
                        ("stream", json!(stream)),
                        ("filename", json!(final_name)),
                        ("error", json!(err)),
                    ],
                );
                false
            }
        }
    } else {
        true
    }
}

/// Verify every promoted segment marked in `.buffer/pending_sync/{raw,processed}/`
/// in place without ever walking `data/{raw,processed}/` (O(M) in marked files, C-2).
fn verify_pending_sync_markers(
    workspace: &Path,
    report: &mut RescueReport,
    open_reader: &ReaderOpener,
    syncer: &mut RescueSyncer,
) {
    let mut checker = PendingSyncChecker::new(workspace);
    loop {
        let step = checker.step_with_hooks(open_reader, syncer);
        if !step.checked {
            break;
        }
        report.merge(&step.report);
    }
}

/// Parse the creator PID from an internal rescue/verify scratch filename:
/// `.rescue_<pid>_<seq>.flac.tmp` or `.verify_<pid>_<seq>.flac.tmp`.
fn parse_scratch_tmp_pid(file_name: &str) -> Option<u32> {
    let rest = file_name
        .strip_prefix(".rescue_")
        .or_else(|| file_name.strip_prefix(".verify_"))?;
    let body = rest.strip_suffix(".flac.tmp")?;
    let (pid_str, seq_str) = body.split_once('_')?;
    if pid_str.is_empty()
        || seq_str.is_empty()
        || !pid_str.bytes().all(|b| b.is_ascii_digit())
        || !seq_str.bytes().all(|b| b.is_ascii_digit())
    {
        return None;
    }
    pid_str.parse::<u32>().ok()
}

/// Rescue ONLY `.buffer/{raw,processed}/` orphans without running the pending-sync
/// marker check (M-1). Callers starting capture can run this before `READY=1` and
/// drive [`PendingSyncChecker::step`] / [`verify_one_pending_sync_marker`] on a
/// background thread after capture has started.
pub fn rescue_buffer_orphans(
    workspace: &Path,
    configured_segment_duration_s: Option<u32>,
) -> RescueReport {
    let mut report = RescueReport::default();
    let mut syncer = RescueSyncer::new(
        Arc::new(fsync_path),
        Duration::from_secs_f64(SYNC_TIMEOUT_S),
    );
    rescue_buffer_orphans_with_hooks(
        workspace,
        configured_segment_duration_s,
        &open_file_reader,
        &crate::clock::is_clock_synced,
        &mut syncer,
        &mut report,
    );
    report
}

/// Like [`rescue_orphans`], using `configured_segment_duration_s` when deriving
/// segment names for orphans that carry no target xattr.
pub fn rescue_orphans_with_duration(
    workspace: &Path,
    configured_segment_duration_s: Option<u32>,
) -> RescueReport {
    rescue_orphans_with_opener(workspace, configured_segment_duration_s, &open_file_reader)
}

pub(crate) fn rescue_orphans_with_opener(
    workspace: &Path,
    configured_segment_duration_s: Option<u32>,
    open_reader: &ReaderOpener,
) -> RescueReport {
    rescue_orphans_with_hooks(
        workspace,
        configured_segment_duration_s,
        open_reader,
        &crate::clock::is_clock_synced,
        Arc::new(fsync_path),
        Duration::from_secs_f64(SYNC_TIMEOUT_S),
    )
}

fn rescue_orphans_with_hooks(
    workspace: &Path,
    configured_segment_duration_s: Option<u32>,
    open_reader: &ReaderOpener,
    host_clock_synced: &dyn Fn() -> bool,
    sync_fn: SyncFn,
    sync_timeout: Duration,
) -> RescueReport {
    let mut report = RescueReport::default();
    let mut syncer = RescueSyncer::new(sync_fn, sync_timeout);
    // Verify promoted files whose data sync had not finished before crash first (O(M), C-2).
    verify_pending_sync_markers(workspace, &mut report, open_reader, &mut syncer);
    rescue_buffer_orphans_with_hooks(
        workspace,
        configured_segment_duration_s,
        open_reader,
        host_clock_synced,
        &mut syncer,
        &mut report,
    );
    report
}

fn rescue_buffer_orphans_with_hooks(
    workspace: &Path,
    configured_segment_duration_s: Option<u32>,
    open_reader: &ReaderOpener,
    host_clock_synced: &dyn Fn() -> bool,
    syncer: &mut RescueSyncer,
    report: &mut RescueReport,
) {
    let recovered_dir = workspace.join("data").join("recovered");
    let mut shared_stamps: HashMap<(String, u64), (i64, bool)> = HashMap::new();
    let pid = std::process::id();

    for stream in ["raw", "processed"] {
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

        for (idx, path) in paths.into_iter().enumerate() {
            let Some(file_name) = path.file_name().map(|n| n.to_string_lossy().into_owned()) else {
                continue;
            };
            if file_name.ends_with(".collision") {
                continue;
            }
            if let Some(scratch_pid) = parse_scratch_tmp_pid(&file_name) {
                if scratch_pid == pid {
                    // Active temp file from this process (e.g., concurrent PendingSyncChecker).
                    continue;
                }
                // F3: Stale `.rescue_<old_pid>_*.flac.tmp` / `.verify_<old_pid>_*.flac.tmp`
                // left by an interrupted prior start. The original source segment stayed intact
                // until sync completed (M-3/H-1), so remove this scratch copy instead of
                // misclassifying it as an orphan and polluting `data/recovered/`.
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
                    // Never treat a transient stat() failure (EIO/EACCES) as a 0-byte file (rev1-F6).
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
            // Capture mtime before any in-place WAV header patch can mutate it (rev3-F3).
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
                let tmp_rescued = buf_dir.join(format!(".rescue_{pid}_{idx}.flac.tmp"));
                match verify_or_rescue_flac_with_opener(&path, &tmp_rescued, 5, false, open_reader)
                {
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
                                syncer,
                            );
                        } else {
                            match move_to_recovered(
                                &path,
                                &recovered_dir,
                                stream,
                                &file_name,
                                Some("flac"),
                                syncer,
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
                                syncer,
                            );
                        } else {
                            match move_to_recovered(
                                &tmp_rescued,
                                &recovered_dir,
                                stream,
                                &file_name,
                                Some("flac"),
                                syncer,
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
                        continue;
                    }
                    Ok(FlacRescueResult::Unrecoverable) => {
                        let _ = fs::remove_file(&tmp_rescued);
                        // Undecodable file -> fall through to recovered/ quarantine.
                    }
                    Err(err) => {
                        let _ = fs::remove_file(&tmp_rescued);
                        // I/O error (full disk, EIO, EFBIG) -> keep orphan in `.buffer/`
                        // so the next start retries instead of discarding it to recovered/ (C-3 / H-1).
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
                                syncer,
                            );
                        } else {
                            match move_to_recovered(
                                &path,
                                &recovered_dir,
                                stream,
                                &file_name,
                                Some("wav"),
                                syncer,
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
                        continue;
                    }
                    Ok(None) => {
                        // Corrupt/unrecoverable WAV -> fall through to recovered/.
                    }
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
            match move_to_recovered(&path, &recovered_dir, stream, &file_name, None, syncer) {
                Ok(rec) => logging::warning(
                    "workspace.orphan_recovered",
                    &[
                        ("stream", json!(stream)),
                        ("original", json!(file_name)),
                        ("recovered", json!(rec.display().to_string())),
                    ],
                ),
                Err(err) => {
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
    }
}

pub fn fsync_path(path: &Path, directory: bool) -> Result<(), String> {
    let file = File::open(path).map_err(|e| {
        let kind = if directory { "dir" } else { "file" };
        format!("open {kind} for fsync {}: {e}", path.display())
    })?;
    file.sync_all().map_err(|e| {
        let kind = if directory { "dir" } else { "file" };
        format!("fsync {kind} {}: {e}", path.display())
    })
}

/// Outcome of promoting one finalized buffered segment into `data/<stream>/`.
#[derive(Debug, Clone)]
pub struct PromoteOutcome {
    pub final_path: PathBuf,
    pub size_bytes: u64,
    pub sync_s: f64,
    pub durable: bool,
}

type SyncFn = Arc<dyn Fn(&Path, bool) -> Result<(), String> + Send + Sync>;

struct JobState {
    file_done: bool,
    file_ok: bool,
    renamed: bool,
    rename_failed: bool,
    dir_done: bool,
    dir_ok: bool,
    marker: Option<PathBuf>,
}

struct SyncJob {
    src: PathBuf,
    dst: PathBuf,
    state: Mutex<JobState>,
    cv: Condvar,
}

impl SyncJob {
    fn new(src: PathBuf, dst: PathBuf) -> Arc<Self> {
        Arc::new(Self {
            src,
            dst,
            state: Mutex::new(JobState {
                file_done: false,
                file_ok: false,
                renamed: false,
                rename_failed: false,
                dir_done: false,
                dir_ok: false,
                marker: None,
            }),
            cv: Condvar::new(),
        })
    }
}

struct DebtEntry {
    dst: PathBuf,
    marker: Option<PathBuf>,
}

struct MoverState {
    active_job: Option<Arc<SyncJob>>,
    debt: VecDeque<DebtEntry>,
    worker_busy: bool,
    dropped_debt: u64,
    /// `(marker_dir, data_dir)` recorded when a debt entry is evicted so the
    /// helper thread retries leftover markers one file at a time once room opens (M-1).
    evicted_retry_dir: Option<(PathBuf, PathBuf)>,
    /// Pauses evicted-marker retries after an I/O error until a live sync succeeds.
    evicted_retry_paused: bool,
    shutdown: bool,
}

impl MoverState {
    fn has_runnable_evicted_work(&self) -> bool {
        self.evicted_retry_dir.is_some() && !self.evicted_retry_paused && !self.shutdown
    }
}

struct MoverShared {
    stream_name: String,
    debt_max: usize,
    sync_fn: SyncFn,
    state: Mutex<MoverState>,
    work_cv: Condvar,
    idle_cv: Condvar,
}

/// Bounded durable segment mover: one persistent helper thread + capped debt queue.
///
/// Guarantees:
/// - Never spawns unbounded threads on a stalled SD card.
/// - Always completes `fs::rename(src, dst)` on the caller thread before returning `Ok`
///   (zero phantom promotions).
/// - Never aborts recording when `fsync(file)` or `fsync(dir)` fails or times out,
///   as long as the pending-sync marker can be created (C-2). If marker creation also
///   fails (e.g. `ENOSPC`/`EROFS`), `promote()` returns `Err` within its sync budget and
///   leaves the segment intact in `.buffer/` so no unsynced file reaches `data/` unmarked (L-5, F1).
pub struct DurableMover {
    shared: Arc<MoverShared>,
    timeout: Duration,
}

impl DurableMover {
    pub fn new(stream_name: impl Into<String>) -> Self {
        Self::with_sync_fn(
            stream_name,
            Duration::from_secs_f64(SYNC_TIMEOUT_S),
            DEBT_MAX,
            Arc::new(fsync_path),
        )
    }

    pub fn with_sync_fn(
        stream_name: impl Into<String>,
        timeout: Duration,
        debt_max: usize,
        sync_fn: SyncFn,
    ) -> Self {
        let name = stream_name.into();
        let shared = Arc::new(MoverShared {
            stream_name: name.clone(),
            debt_max: debt_max.max(1),
            sync_fn,
            state: Mutex::new(MoverState {
                active_job: None,
                debt: VecDeque::new(),
                worker_busy: false,
                dropped_debt: 0,
                evicted_retry_dir: None,
                evicted_retry_paused: false,
                shutdown: false,
            }),
            work_cv: Condvar::new(),
            idle_cv: Condvar::new(),
        });

        let worker_shared = Arc::clone(&shared);
        let _ = thread::Builder::new()
            .name(format!("silva-fsync-{name}"))
            .spawn(move || mover_worker_loop(worker_shared));

        Self { shared, timeout }
    }

    /// Wait until the background helper thread has no pending job, debt, or runnable evicted-marker retry.
    pub fn wait_idle(&self, timeout: Duration) -> bool {
        let deadline = Instant::now() + timeout;
        let mut g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        while g.worker_busy
            || g.active_job.is_some()
            || !g.debt.is_empty()
            || g.has_runnable_evicted_work()
        {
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
            if res.timed_out()
                && (g.worker_busy
                    || g.active_job.is_some()
                    || !g.debt.is_empty()
                    || g.has_runnable_evicted_work())
            {
                return false;
            }
        }
        true
    }

    pub fn dropped_debt(&self) -> u64 {
        self.shared
            .state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .dropped_debt
    }

    /// Durably promote `src` (in `.buffer/<stream>/`) to `data_dir/final_name`.
    pub fn promote(
        &self,
        src: &Path,
        data_dir: &Path,
        final_name: &str,
    ) -> Result<PromoteOutcome, String> {
        let dst = data_dir.join(final_name);
        let size_bytes = fs::metadata(src)
            .map_err(|e| format!("stat {}: {e}", src.display()))?
            .len();

        let _ = set_target_xattr(src, final_name);

        let started = Instant::now();
        let job = {
            let mut g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
            if !g.worker_busy && g.active_job.is_none() && !self.timeout.is_zero() {
                let job = SyncJob::new(src.to_path_buf(), dst.clone());
                g.active_job = Some(Arc::clone(&job));
                g.worker_busy = true;
                self.shared.work_cv.notify_one();
                Some(job)
            } else {
                None
            }
        };

        // Fast non-blocking path when helper is busy on an earlier slow sync (or timeout == 0)
        let Some(job) = job else {
            // C-2: create marker BEFORE `rename` so on journalled FS (ext4 `data=ordered`),
            // a crash can never commit the rename without the marker also surviving.
            // L-5: if the marker cannot be created, do not promote an unsynced file unmarked.
            let marker = marker_path_for_promotion(data_dir, final_name);
            let _rename_guard = marker.as_deref().map(InFlightRenameGuard::enter);
            if let Some(ref mp) = marker {
                if let Err(err) = create_pending_sync_marker(mp) {
                    return Err(format!(
                        "cannot promote unsynced {final_name} without pending_sync marker: {err}"
                    ));
                }
            }
            if let Err(err) = fs::rename(src, &dst) {
                if let Some(ref mp) = marker {
                    let _ = fs::remove_file(mp);
                }
                return Err(format!(
                    "rename {} -> {}: {err}",
                    src.display(),
                    dst.display()
                ));
            }
            drop(_rename_guard);
            self.enqueue_debt(DebtEntry {
                dst: dst.clone(),
                marker,
            });
            logging::warning(
                "segment.not_durable",
                &[
                    ("stream", json!(self.shared.stream_name)),
                    ("filename", json!(final_name)),
                    ("reason", json!("sync_pending")),
                ],
            );
            return Ok(PromoteOutcome {
                final_path: dst,
                size_bytes,
                sync_s: started.elapsed().as_secs_f64(),
                durable: false,
            });
        };

        let deadline = started + self.timeout;

        // 1. Wait up to deadline for fsync(src)
        let (file_done_before_rename, file_ok_before_rename) = {
            let mut js = job.state.lock().unwrap_or_else(|e| e.into_inner());
            while !js.file_done {
                let rem = deadline.saturating_duration_since(Instant::now());
                if rem.is_zero() {
                    break;
                }
                let (njs, res) = job
                    .cv
                    .wait_timeout(js, rem)
                    .unwrap_or_else(|e| e.into_inner());
                js = njs;
                if res.timed_out() {
                    break;
                }
            }
            (js.file_done, js.file_ok)
        };

        // C-2: If data sync did not complete successfully before rename (timeout or error),
        // create the pending_sync marker BEFORE `rename`. The helper thread removes it ONLY
        // after both destination file fsync and destination dir fsync succeed.
        // L-5 / F1: If marker creation fails, never promote an unsynced file unmarked and
        // never enter an unbounded wait on a stalled helper (which would overflow the ring
        // and deadlock `writer_handle.join()`). Leave `src` intact in `.buffer/` and fail
        // promptly within the sync budget.
        let mut rename_guard: Option<InFlightRenameGuard> = None;
        let marker = if !(file_done_before_rename && file_ok_before_rename) {
            let m = marker_path_for_promotion(data_dir, final_name);
            if let Some(ref mp) = m {
                let guard = InFlightRenameGuard::enter(mp);
                match create_pending_sync_marker(mp) {
                    Ok(()) => {
                        rename_guard = Some(guard);
                        let mut js = job.state.lock().unwrap_or_else(|e| e.into_inner());
                        js.marker = Some(mp.clone());
                        m
                    }
                    Err(err) => {
                        drop(guard);
                        let mut js = job.state.lock().unwrap_or_else(|e| e.into_inner());
                        js.rename_failed = true;
                        js.renamed = true;
                        job.cv.notify_all();
                        return Err(format!(
                            "cannot promote unsynced {final_name} without pending_sync marker: {err}"
                        ));
                    }
                }
            } else {
                None
            }
        } else {
            None
        };

        // 2. Always perform atomic rename on caller thread so data/ never lacks a promoted file
        if let Err(err) = fs::rename(src, &dst) {
            if let Some(ref mp) = marker {
                let _ = fs::remove_file(mp);
            }
            drop(rename_guard);
            let mut js = job.state.lock().unwrap_or_else(|e| e.into_inner());
            js.rename_failed = true;
            js.renamed = true;
            job.cv.notify_all();
            return Err(format!(
                "rename {} -> {}: {err}",
                src.display(),
                dst.display()
            ));
        }
        drop(rename_guard);
        {
            let mut js = job.state.lock().unwrap_or_else(|e| e.into_inner());
            js.renamed = true;
            job.cv.notify_all();
        }

        // 3. Wait remaining budget for fsync(dir)
        let (dir_done, file_ok, dir_ok) = {
            let mut js = job.state.lock().unwrap_or_else(|e| e.into_inner());
            while !js.dir_done {
                let rem = deadline.saturating_duration_since(Instant::now());
                if rem.is_zero() {
                    break;
                }
                let (njs, res) = job
                    .cv
                    .wait_timeout(js, rem)
                    .unwrap_or_else(|e| e.into_inner());
                js = njs;
                if res.timed_out() {
                    break;
                }
            }
            (js.dir_done, js.file_ok, js.dir_ok)
        };

        let sync_s = started.elapsed().as_secs_f64();
        let durable = dir_done && file_ok && dir_ok;
        if !dir_done {
            logging::warning(
                "durable.sync_timeout",
                &[
                    ("stream", json!(self.shared.stream_name)),
                    ("filename", json!(final_name)),
                    ("timeout_s", json!(self.timeout.as_secs_f64())),
                ],
            );
        } else if !durable {
            logging::warning(
                "segment.not_durable",
                &[
                    ("stream", json!(self.shared.stream_name)),
                    ("filename", json!(final_name)),
                    ("reason", json!("sync_failed")),
                ],
            );
        }

        Ok(PromoteOutcome {
            final_path: dst,
            size_bytes,
            sync_s,
            durable,
        })
    }

    fn enqueue_debt(&self, entry: DebtEntry) {
        let mut g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        if g.debt.len() >= self.shared.debt_max {
            // Note (C-2 / M-1): keep the evicted entry's pending_sync marker on disk and
            // record its `(marker_dir, data_dir)` so the helper retries evicted markers
            // one file at a time once the debt queue has room again.
            if let Some(evicted) = g.debt.pop_front() {
                if let (Some(ref mp), Some(data_dir)) = (evicted.marker, evicted.dst.parent()) {
                    if let Some(marker_dir) = mp.parent() {
                        g.evicted_retry_dir =
                            Some((marker_dir.to_path_buf(), data_dir.to_path_buf()));
                        g.evicted_retry_paused = false;
                    }
                }
            }
            g.dropped_debt += 1;
            let dropped = g.dropped_debt;
            if dropped & (dropped - 1) == 0 {
                logging::warning(
                    "segment.sync_debt_full",
                    &[
                        ("stream", json!(self.shared.stream_name)),
                        ("dropped", json!(dropped)),
                        ("debt_max", json!(self.shared.debt_max)),
                    ],
                );
            }
        }
        g.debt.push_back(entry);
        self.shared.work_cv.notify_one();
    }
}

impl Drop for DurableMover {
    fn drop(&mut self) {
        let mut g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        g.shutdown = true;
        self.shared.work_cv.notify_one();
    }
}

enum EvictedRetryOutcome {
    NoneLeft,
    Progressed,
    IoError,
}

fn retry_one_evicted_marker(
    shared: &MoverShared,
    marker_dir: &Path,
    data_dir: &Path,
) -> EvictedRetryOutcome {
    let Ok(entries) = fs::read_dir(marker_dir) else {
        return EvictedRetryOutcome::NoneLeft;
    };
    let mut markers: Vec<PathBuf> = entries
        .flatten()
        .filter(|e| {
            let is_dot = e
                .file_name()
                .to_str()
                .map(|s| s.starts_with('.'))
                .unwrap_or(false);
            !is_dot && e.file_type().map(|ft| ft.is_file()).unwrap_or(false)
        })
        .map(|e| e.path())
        .collect();
    markers.sort();

    for mp in markers {
        if is_in_flight_rename(&mp) {
            continue;
        }
        let Some(name) = mp.file_name().map(|n| n.to_string_lossy().into_owned()) else {
            continue;
        };
        let dst = data_dir.join(&name);
        match fs::metadata(&dst) {
            Ok(_) => {}
            Err(e) if e.kind() == ErrorKind::NotFound => {
                if !is_in_flight_rename(&mp) {
                    let _ = fs::remove_file(&mp);
                }
                return EvictedRetryOutcome::Progressed;
            }
            Err(_) => {
                // L-4: keep marker on non-NotFound stat errors and pause retry until storage recovers.
                return EvictedRetryOutcome::IoError;
            }
        }
        if (shared.sync_fn)(&dst, false).is_ok() && (shared.sync_fn)(data_dir, true).is_ok() {
            let _ = fs::remove_file(&mp);
            return EvictedRetryOutcome::Progressed;
        }
        return EvictedRetryOutcome::IoError;
    }

    EvictedRetryOutcome::NoneLeft
}

fn mover_worker_loop(shared: Arc<MoverShared>) {
    loop {
        let (job, debt_batch, evicted_dirs) = {
            let mut g = shared.state.lock().unwrap_or_else(|e| e.into_inner());
            while g.active_job.is_none()
                && g.debt.is_empty()
                && !g.has_runnable_evicted_work()
                && !g.shutdown
            {
                g.worker_busy = false;
                shared.idle_cv.notify_all();
                g = shared.work_cv.wait(g).unwrap_or_else(|e| e.into_inner());
            }
            if g.active_job.is_none() && g.debt.is_empty() && g.shutdown {
                g.worker_busy = false;
                shared.idle_cv.notify_all();
                return;
            }
            g.worker_busy = true;
            let job = g.active_job.take();
            let batch = if job.is_none() {
                g.debt.drain(..).collect::<Vec<_>>()
            } else {
                Vec::new()
            };
            let evicted = if job.is_none() && batch.is_empty() && g.has_runnable_evicted_work() {
                g.evicted_retry_dir.clone()
            } else {
                None
            };
            (job, batch, evicted)
        };

        if let Some(job) = job {
            if run_sync_job(&shared, &job) {
                let mut g = shared.state.lock().unwrap_or_else(|e| e.into_inner());
                g.evicted_retry_paused = false;
            }
        } else if !debt_batch.is_empty() {
            if drain_debt_batch(&shared, &debt_batch) {
                let mut g = shared.state.lock().unwrap_or_else(|e| e.into_inner());
                g.evicted_retry_paused = false;
            }
        } else if let Some((marker_dir, data_dir)) = evicted_dirs {
            match retry_one_evicted_marker(&shared, &marker_dir, &data_dir) {
                EvictedRetryOutcome::NoneLeft => {
                    let mut g = shared.state.lock().unwrap_or_else(|e| e.into_inner());
                    g.evicted_retry_dir = None;
                }
                EvictedRetryOutcome::Progressed => {}
                EvictedRetryOutcome::IoError => {
                    let mut g = shared.state.lock().unwrap_or_else(|e| e.into_inner());
                    g.evicted_retry_paused = true;
                }
            }
        }
    }
}

fn run_sync_job(shared: &MoverShared, job: &SyncJob) -> bool {
    let file_res = match (shared.sync_fn)(&job.src, false) {
        Ok(()) => Ok(()),
        Err(first_err) => {
            // If caller already renamed `src -> dst` after timeout, sync `dst`.
            if !job.src.exists() && job.dst.exists() {
                (shared.sync_fn)(&job.dst, false)
            } else {
                Err(first_err)
            }
        }
    };
    let file_ok = match file_res {
        Ok(()) => true,
        Err(err) => {
            logging::error(
                "segment.sync_failed",
                &[
                    ("stream", json!(shared.stream_name)),
                    ("directory", json!(false)),
                    ("error", json!(err)),
                ],
            );
            false
        }
    };

    let (rename_failed, marker) = {
        let mut js = job.state.lock().unwrap_or_else(|e| e.into_inner());
        js.file_ok = file_ok;
        js.file_done = true;
        job.cv.notify_all();
        while !js.renamed {
            js = job.cv.wait(js).unwrap_or_else(|e| e.into_inner());
        }
        (js.rename_failed, js.marker.clone())
    };

    let dir_ok = if file_ok && !rename_failed {
        match job.dst.parent() {
            Some(dir) => match (shared.sync_fn)(dir, true) {
                Ok(()) => true,
                Err(err) => {
                    logging::error(
                        "segment.sync_failed",
                        &[
                            ("stream", json!(shared.stream_name)),
                            ("directory", json!(true)),
                            ("error", json!(err)),
                        ],
                    );
                    false
                }
            },
            None => true,
        }
    } else {
        false
    };

    // C-2: remove pending_sync marker ONLY when both file and dir fsyncs succeeded.
    if file_ok && dir_ok && !rename_failed {
        if let Some(ref mp) = marker {
            let _ = fs::remove_file(mp);
        }
    }

    let mut js = job.state.lock().unwrap_or_else(|e| e.into_inner());
    js.dir_ok = dir_ok;
    js.dir_done = true;
    job.cv.notify_all();
    file_ok && dir_ok && !rename_failed
}

fn drain_debt_batch(shared: &MoverShared, entries: &[DebtEntry]) -> bool {
    let mut any_synced = false;
    let mut synced_by_dir: HashMap<PathBuf, Vec<Option<PathBuf>>> = HashMap::new();
    for entry in entries {
        match fs::metadata(&entry.dst) {
            Ok(_) => {}
            Err(e) if e.kind() == ErrorKind::NotFound => {
                if let Some(ref mp) = entry.marker {
                    let _ = fs::remove_file(mp);
                }
                continue;
            }
            Err(_) => {
                // L-4: non-NotFound stat error (EIO / EACCES) keeps the marker for retry.
                continue;
            }
        }
        if (shared.sync_fn)(&entry.dst, false).is_ok() {
            if let Some(parent) = entry.dst.parent() {
                synced_by_dir
                    .entry(parent.to_path_buf())
                    .or_default()
                    .push(entry.marker.clone());
            } else if let Some(ref mp) = entry.marker {
                let _ = fs::remove_file(mp);
                any_synced = true;
            }
        }
        // On file sync error, leave `entry.marker` on disk so startup verifies it.
    }
    for (dir, markers) in synced_by_dir {
        if (shared.sync_fn)(&dir, true).is_ok() {
            any_synced = true;
            for mp in markers.into_iter().flatten() {
                let _ = fs::remove_file(mp);
            }
        }
        // On dir sync error, leave markers on disk so startup verifies them.
    }
    any_synced
}

/// Convenience one-shot durable promotion wrapper (prefer a shared `DurableMover`
/// per stream in long-running loops).
pub fn promote_segment(
    src: &Path,
    data_dir: &Path,
    final_name: &str,
) -> Result<PromoteOutcome, String> {
    let mover = DurableMover::new("oneshot");
    mover.promote(src, data_dir, final_name)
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
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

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
        let mover = DurableMover::with_sync_fn(
            "raw",
            Duration::from_secs(2),
            16,
            Arc::new(move |p, is_dir| {
                calls_ref.lock().unwrap().push((p.to_path_buf(), is_dir));
                Ok(())
            }),
        );

        let final_name = "2025-12-09T20-00-00Z_10s_1a2b3c4d_00000000.flac";
        let probe = tmp.path().join(".buffer/raw/probe.tmp");
        fs::write(&probe, b"p").unwrap();
        let xattr_supported = set_target_xattr(&probe, final_name);
        let _ = fs::remove_file(&probe);

        let outcome = mover
            .promote(&src, &tmp.path().join("data/raw"), final_name)
            .expect("promote");
        assert!(outcome.durable);
        assert!(outcome.final_path.is_file());
        assert!(!src.exists());
        assert_eq!(outcome.size_bytes, 17);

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
                get_target_xattr(&outcome.final_path).as_deref(),
                Some(final_name),
                "target xattr must be set on promoted file"
            );
        }
    }

    #[test]
    fn durable_mover_timeout_still_renames_and_queues_debt_without_phantom_promotion() {
        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let data_dir = tmp.path().join("data/raw");

        let sync_count = Arc::new(AtomicUsize::new(0));
        let sc = Arc::clone(&sync_count);
        let mover = DurableMover::with_sync_fn(
            "raw",
            Duration::from_millis(60),
            2,
            Arc::new(move |_p, _is_dir| {
                let n = sc.fetch_add(1, Ordering::Relaxed);
                if n == 0 {
                    thread::sleep(Duration::from_millis(200));
                }
                Ok(())
            }),
        );

        let src0 = tmp.path().join(".buffer/raw/1a2b3c4d_00000000.part.flac");
        let src1 = tmp.path().join(".buffer/raw/1a2b3c4d_00000001.part.flac");
        fs::write(&src0, b"seg0").unwrap();
        fs::write(&src1, b"seg1").unwrap();

        let name0 = "2025-12-09T20-00-00Z_10s_1a2b3c4d_00000000.flac";
        let name1 = "2025-12-09T20-00-10Z_10s_1a2b3c4d_00000001.flac";

        // Segment 0 times out waiting for fsync, yet MUST already be renamed into data/
        let out0 = mover.promote(&src0, &data_dir, name0).expect("promote 0");
        assert!(!out0.durable);
        assert!(
            out0.final_path.is_file(),
            "file must be in data/ even after sync timeout"
        );
        assert!(!src0.exists());

        // Segment 1 arrives while helper is still busy -> immediate non-blocking rename + debt
        let out1 = mover.promote(&src1, &data_dir, name1).expect("promote 1");
        assert!(!out1.durable);
        assert!(out1.final_path.is_file());
        assert!(!src1.exists());

        assert!(mover.wait_idle(Duration::from_secs(2)));
        assert!(sync_count.load(Ordering::Relaxed) >= 3);
    }

    #[test]
    fn durable_mover_fsync_error_costs_durability_never_aborts_promotion() {
        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let src = tmp.path().join(".buffer/raw/1a2b3c4d_00000000.part.flac");
        fs::write(&src, b"audio-data").unwrap();

        let mover = DurableMover::with_sync_fn(
            "raw",
            Duration::from_secs(2),
            8,
            Arc::new(|_p, is_dir| {
                if is_dir {
                    Err("EIO on dir fsync".to_string())
                } else {
                    Ok(())
                }
            }),
        );

        let name = "2025-12-09T20-00-00Z_10s_1a2b3c4d_00000000.flac";
        let out = mover
            .promote(&src, &tmp.path().join("data/raw"), name)
            .expect("fsync_dir failure must not fail promotion");
        assert!(!out.durable);
        assert!(out.final_path.is_file());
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
    fn durable_mover_caps_debt_and_recovers_durability_after_hang_clears() {
        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let data_dir = tmp.path().join("data/raw");

        let blocked = Arc::new(AtomicBool::new(true));
        let synced_paths: Arc<Mutex<Vec<PathBuf>>> = Arc::new(Mutex::new(Vec::new()));
        let b_clone = Arc::clone(&blocked);
        let s_clone = Arc::clone(&synced_paths);

        let mover = DurableMover::with_sync_fn(
            "raw",
            Duration::from_millis(40),
            2, // tight debt_max=2 to verify bounded drop
            Arc::new(move |p, _is_dir| {
                while b_clone.load(Ordering::Relaxed) {
                    thread::sleep(Duration::from_millis(5));
                }
                s_clone.lock().unwrap().push(p.to_path_buf());
                Ok(())
            }),
        );

        // Segment 0 hangs inside helper thread (active_job); segments 1..=4 go to debt queue (cap=2)
        for i in 0..5u64 {
            let src = tmp
                .path()
                .join(format!(".buffer/raw/1a2b3c4d_{i:08}.part.flac"));
            fs::write(&src, format!("seg-{i}")).unwrap();
            let name = format!("2025-12-09T20-00-{:02}Z_10s_1a2b3c4d_{i:08}.flac", i * 10);
            let out = mover.promote(&src, &data_dir, &name).expect("promote");
            assert!(!out.durable);
            assert!(out.final_path.is_file());
        }
        // 4 deferred segments pushed into debt_max=2 -> exactly 2 dropped!
        assert_eq!(mover.dropped_debt(), 2);

        // Unblock disk -> helper drains remaining 2 debt files + dir sync
        blocked.store(false, Ordering::Relaxed);
        assert!(mover.wait_idle(Duration::from_secs(2)));
        let synced = synced_paths.lock().unwrap();
        assert!(synced
            .iter()
            .any(|p| p.to_string_lossy().ends_with("00000003.flac")));
        assert!(synced
            .iter()
            .any(|p| p.to_string_lossy().ends_with("00000004.flac")));
        drop(synced);

        // Next segment after hang clears is durable again!
        let src5 = tmp.path().join(".buffer/raw/1a2b3c4d_00000005.part.flac");
        fs::write(&src5, b"seg-5").unwrap();
        let out5 = mover
            .promote(
                &src5,
                &data_dir,
                "2025-12-09T20-00-50Z_10s_1a2b3c4d_00000005.flac",
            )
            .expect("promote after recovery");
        assert!(out5.durable, "must recover to durable once disk answers");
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
        let mut syncer = RescueSyncer::new(Arc::new(fsync_path), Duration::from_secs(2));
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
            &mut syncer,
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
            &mut syncer,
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
                &mut syncer,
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

        rescue_orphans_with_hooks(
            tmp.path(),
            Some(10),
            &open_file_reader,
            &simulated_synced_host,
            Arc::new(fsync_path),
            Duration::from_secs(2),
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
        rescue_orphans_with_hooks(
            tmp2.path(),
            Some(10),
            &open_file_reader,
            &simulated_unsynced_host,
            Arc::new(fsync_path),
            Duration::from_secs(2),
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

    #[test]
    fn c2_stalled_fsync_error_and_debt_leave_marker_until_sync_succeeds() {
        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let buf_raw = tmp.path().join(".buffer/raw");
        let data_raw = tmp.path().join("data/raw");
        let marker_dir = tmp.path().join(".buffer/pending_sync/raw");

        // 1. Stalled fsync leaves a marker immediately upon promotion; marker disappears
        //    once the slow fsync + dir fsync finish.
        let gate = Arc::new((Mutex::new(false), Condvar::new()));
        let gate_bg = Arc::clone(&gate);
        let mover = DurableMover::with_sync_fn(
            "raw",
            Duration::from_millis(40),
            2,
            Arc::new(move |path, is_dir| {
                if !is_dir && path.to_string_lossy().contains("00000000") {
                    let (lock, cv) = &*gate_bg;
                    let mut released = lock.lock().unwrap();
                    while !*released {
                        released = cv.wait(released).unwrap();
                    }
                }
                Ok(())
            }),
        );

        let src0 = buf_raw.join("1a2b3c4d_00000000.part.flac");
        fs::write(&src0, b"seg0").unwrap();
        let name0 = "2025-12-09T20-00-00Z_10s_1a2b3c4d_00000000.flac";
        let out0 = mover.promote(&src0, &data_raw, name0).unwrap();
        assert!(!out0.durable);
        assert!(
            marker_dir.join(name0).is_file(),
            "stalled promotion must leave pending_sync marker on disk"
        );

        // 2. While helper is busy, debt-path promotions also leave markers; evicted debt
        //    entries must keep their markers even after the remaining debt drains.
        for seq in 1..=4u64 {
            let src = buf_raw.join(format!("1a2b3c4d_{seq:08}.part.flac"));
            fs::write(&src, format!("seg{seq}")).unwrap();
            let name = format!(
                "2025-12-09T20-00-{:02}Z_10s_1a2b3c4d_{seq:08}.flac",
                seq * 10
            );
            let out = mover.promote(&src, &data_raw, &name).unwrap();
            assert!(!out.durable);
            assert!(
                marker_dir.join(&name).is_file(),
                "debt promotion {name} must leave pending_sync marker"
            );
        }

        // While stalled: seg1 & seg2 were evicted from debt_max=2 WITHOUT removing their markers.
        assert_eq!(mover.dropped_debt(), 2);
        assert!(
            marker_dir
                .join("2025-12-09T20-00-10Z_10s_1a2b3c4d_00000001.flac")
                .is_file(),
            "evicted unsynced debt entry 1 must retain its pending_sync marker while stalled"
        );
        assert!(
            marker_dir
                .join("2025-12-09T20-00-20Z_10s_1a2b3c4d_00000002.flac")
                .is_file(),
            "evicted unsynced debt entry 2 must retain its pending_sync marker while stalled"
        );

        // Release stall and wait until background helper finishes active job, queued debt,
        // and M-1 in-run retry of evicted markers.
        {
            let (lock, cv) = &*gate;
            *lock.lock().unwrap() = true;
            cv.notify_all();
        }
        assert!(mover.wait_idle(Duration::from_secs(2)));

        // Once storage answers again, active job, debt entries, AND evicted entries are
        // all synced and unmarked (M-1).
        assert_eq!(
            count_pending_sync_markers(tmp.path()),
            0,
            "all markers including evicted ones must clear once storage answers"
        );

        // 3. Fsync error on file must leave the marker behind (never removed on error).
        let err_mover = DurableMover::with_sync_fn(
            "raw",
            Duration::from_secs(1),
            4,
            Arc::new(|_path, is_dir| {
                if !is_dir {
                    Err("EIO on file fsync".to_string())
                } else {
                    Ok(())
                }
            }),
        );
        let src5 = buf_raw.join("1a2b3c4d_00000005.part.flac");
        fs::write(&src5, b"seg5").unwrap();
        let name5 = "2025-12-09T20-00-50Z_10s_1a2b3c4d_00000005.flac";
        let out5 = err_mover.promote(&src5, &data_raw, name5).unwrap();
        assert!(!out5.durable);
        assert!(err_mover.wait_idle(Duration::from_secs(1)));
        assert!(
            marker_dir.join(name5).is_file(),
            "failed file fsync must retain pending_sync marker"
        );
    }

    #[test]
    fn c2_startup_verifies_marked_truncated_flac_and_wav_and_ignores_unmarked() {
        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let data_raw = tmp.path().join("data/raw");
        let marker_dir = tmp.path().join(".buffer/pending_sync/raw");
        fs::create_dir_all(&marker_dir).unwrap();

        // Build a 2 s 48 kHz valid FLAC, then create two truncated copies whose STREAMINFO
        // still claims full 96_000 frames with zeroed MD5 (simulating unsynced promotion + cut).
        let full_flac = tmp.path().join("full.flac");
        let sr = 48_000u32;
        let full_frames = u64::from(sr) * 2;
        let samples: Vec<i32> = (0..full_frames)
            .map(|i| ((i as f64 * 0.05).sin() * 12_000.0) as i32)
            .collect();
        {
            let mut enc = crate::ffi_flac::FlacEncoder::create(
                &full_flac,
                sr,
                1,
                16,
                5,
                full_frames,
                &[
                    ("SILVASONIC_STREAM", "raw"),
                    ("SILVASONIC_RUN_ID", "1a2b3c4d"),
                ],
            )
            .unwrap();
            enc.write_interleaved(&samples).unwrap();
            enc.finish().unwrap();
        }
        let mut trunc_flac = fs::read(&full_flac).unwrap();
        trunc_flac[26..42].fill(0); // zero MD5 like pre-finish header
        trunc_flac.truncate(trunc_flac.len() / 2);

        // Marked truncated FLAC -> MUST be rescued in place and marker removed.
        let marked_flac_name = "2026-12-10T10-00-00Z_2s_1a2b3c4d_00000001.flac";
        let marked_flac_path = data_raw.join(marked_flac_name);
        fs::write(&marked_flac_path, &trunc_flac).unwrap();
        fs::write(marker_dir.join(marked_flac_name), b"").unwrap();

        // Unmarked truncated FLAC -> MUST NEVER be touched (startup does not walk data/).
        let unmarked_flac_name = "2026-12-10T10-00-02Z_2s_1a2b3c4d_00000002.flac";
        let unmarked_flac_path = data_raw.join(unmarked_flac_name);
        fs::write(&unmarked_flac_path, &trunc_flac).unwrap();

        // Marked truncated WAV with full-length RIFF/data header -> MUST be repaired in place.
        let marked_wav_name = "2026-12-10T10-00-04Z_2s_1a2b3c4d_00000003.wav";
        let marked_wav_path = data_raw.join(marked_wav_name);
        {
            let mut wav = crate::wav::WavWriter::create(
                &marked_wav_path,
                sr,
                1,
                crate::config::SampleFormat::S16LE,
            )
            .unwrap();
            wav.write_interleaved(&samples).unwrap();
            wav.finish().unwrap();
        }
        let mut trunc_wav = fs::read(&marked_wav_path).unwrap();
        // Cut to 1 s + 1 odd trailing byte while RIFF/data header still claims 2 s.
        trunc_wav.truncate(44 + (sr as usize * 2) + 1);
        fs::write(&marked_wav_path, &trunc_wav).unwrap();
        fs::write(marker_dir.join(marked_wav_name), b"").unwrap();

        let _report = rescue_orphans_with_duration(tmp.path(), Some(2));

        // 1. Marked FLAC is now complete, MD5-valid, with accurate shorter total_samples.
        assert!(
            !marker_dir.join(marked_flac_name).exists(),
            "marker must be removed after in-place FLAC rescue"
        );
        let verify_tmp = tmp.path().join("verify.tmp");
        match crate::ffi_flac::verify_or_rescue_flac(&marked_flac_path, &verify_tmp, 5).unwrap() {
            FlacRescueResult::AlreadyValid { info, frames } => {
                assert!(frames > 10_000 && frames < full_frames, "frames={frames}");
                assert_eq!(info.total_samples, frames);
                assert_ne!(info.md5, [0u8; 16]);
            }
            other => panic!("marked FLAC must verify AlreadyValid after rescue, got {other:?}"),
        }

        // 2. Unmarked FLAC is completely untouched byte-for-byte.
        assert_eq!(
            fs::read(&unmarked_flac_path).unwrap(),
            trunc_flac,
            "unmarked file in data/raw must NEVER be touched at startup"
        );

        // 3. Marked WAV header now matches actual truncated payload length (1 s, even bytes).
        assert!(
            !marker_dir.join(marked_wav_name).exists(),
            "marker must be removed after in-place WAV repair"
        );
        let repaired_wav = fs::read(&marked_wav_path).unwrap();
        let expected_data_bytes = sr * 2;
        assert_eq!(repaired_wav.len(), 44 + expected_data_bytes as usize);
        assert_eq!(
            u32::from_le_bytes(repaired_wav[4..8].try_into().unwrap()),
            36 + expected_data_bytes
        );
        assert_eq!(
            u32::from_le_bytes(repaired_wav[40..44].try_into().unwrap()),
            expected_data_bytes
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
    fn h1_read_error_during_rescue_or_pending_sync_preserves_source_and_reports_io_error() {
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

        // Case 4: EIO during pending-sync verification must NEVER replace files in data/raw/
        //         with shorter copies and must retain their markers.
        {
            let tmp = tempfile::tempdir().unwrap();
            init_workspace(tmp.path()).unwrap();
            let data_raw = tmp.path().join("data/raw");
            let marker_dir = tmp.path().join(".buffer/pending_sync/raw");

            let name_valid = "2026-12-10T10-00-00Z_10s_1a2b3c4d_00000000.flac";
            let name_unfin = "2026-12-10T10-00-10Z_10s_1a2b3c4d_00000001.flac";
            let bytes_valid = make_10s_flac(&data_raw.join(name_valid), false);
            let bytes_unfin = make_10s_flac(&data_raw.join(name_unfin), true);
            fs::write(marker_dir.join(name_valid), b"").unwrap();
            fs::write(marker_dir.join(name_unfin), b"").unwrap();

            let opener = |p: &Path| -> std::io::Result<Box<dyn ReadSeek>> {
                Ok(Box::new(EioAtOffsetReader {
                    file: File::open(p)?,
                    pos: 0,
                    fail_at: 100_000,
                }))
            };
            let report = rescue_orphans_with_opener(tmp.path(), Some(10), &opener);

            assert_eq!(
                fs::read(data_raw.join(name_valid)).unwrap(),
                bytes_valid,
                "EIO during pending-sync check must NOT replace finished file in data/raw/"
            );
            assert_eq!(
                fs::read(data_raw.join(name_unfin)).unwrap(),
                bytes_unfin,
                "EIO during pending-sync check must NOT replace zero-MD5 file in data/raw/"
            );
            assert_eq!(count_pending_sync_markers(tmp.path()), 2);
            assert!(!tmp.path().join("data/recovered").exists());
            assert_eq!(report.rescue_io_errors, 2);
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

        // Outcome 3c: Finished, marked file cut cleanly at an exact frame boundary (0 decode errors,
        // STREAMINFO.total_samples exceeds decoded frames) -> counted as damage with exact dropped frames!
        {
            let tmp = tempfile::tempdir().unwrap();
            init_workspace(tmp.path()).unwrap();
            let data_raw = tmp.path().join("data/raw");
            let marker_dir = tmp.path().join(".buffer/pending_sync/raw");
            let seg_name = "2026-12-10T10-00-00Z_10s_1a2b3c4d_00000000.flac";
            let dst = data_raw.join(seg_name);
            // Encode 50 full frames (204_800 samples) cleanly so there are 0 decode errors,
            // then set STREAMINFO.total_samples to 480_000 (simulating clean frame-boundary truncation
            // of a finished, marked 10 s file).
            let kept_frames = 50 * 4096u64;
            let mut bytes = make_flac(&dst, kept_frames, full_frames);
            bytes[21] = (bytes[21] & 0xF0) | (((full_frames >> 32) & 0x0F) as u8);
            bytes[22..26].copy_from_slice(&(full_frames as u32).to_be_bytes());
            fs::write(&dst, &bytes).unwrap();
            fs::write(marker_dir.join(seg_name), b"").unwrap();

            let report = rescue_orphans_with_duration(tmp.path(), Some(10));
            assert_eq!(
                report.rescued_damaged_segments, 1,
                "finished marked file cut at a frame boundary must count as tail-loss damage"
            );
            assert_eq!(
                report.rescued_dropped_tail_frames,
                full_frames - kept_frames
            );
            assert_eq!(report.rescued_replaced_frames, 0);
            assert!(!marker_dir.join(seg_name).exists());
            let hdr = parse_flac_header(&dst).unwrap();
            assert_eq!(hdr.total_samples, kept_frames);
            let expected_dropped = (full_frames - kept_frames).to_string();
            assert_eq!(
                hdr.tag("SILVASONIC_RESCUED_DROPPED_TAIL_FRAMES"),
                Some(expected_dropped.as_str()),
                "frame-boundary cut of finished marked file must record exact dropped tail frames"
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

            let report = rescue_orphans_with_hooks(
                tmp.path(),
                Some(1),
                &open_file_reader,
                &|| true,
                Arc::new(|_p, is_dir| {
                    if !is_dir {
                        Err("injected file fsync EIO".to_string())
                    } else {
                        Ok(())
                    }
                }),
                Duration::from_secs(2),
            );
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
            // Only the original orphan remains in .buffer/raw (temp copy cleaned up).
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

            let report = rescue_orphans_with_hooks(
                tmp.path(),
                Some(1),
                &open_file_reader,
                &|| true,
                Arc::new(|_p, is_dir| {
                    if is_dir {
                        Err("injected dir fsync EIO".to_string())
                    } else {
                        Ok(())
                    }
                }),
                Duration::from_secs(2),
            );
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
        }

        // Case 3: Sync stalls past wait timeout -> orphan stays, copy removed; next start succeeds!
        {
            let tmp = tempfile::tempdir().unwrap();
            init_workspace(tmp.path()).unwrap();
            let part = tmp.path().join(".buffer/raw/1a2b3c4d_00000000.part.flac");
            let orig = make_unfinished_orphan(&part);

            let gate = Arc::new((Mutex::new(false), Condvar::new()));
            let gate_bg = Arc::clone(&gate);
            let report = rescue_orphans_with_hooks(
                tmp.path(),
                Some(1),
                &open_file_reader,
                &|| true,
                Arc::new(move |_p, _is_dir| {
                    let (lock, cv) = &*gate_bg;
                    let mut g = lock.lock().unwrap();
                    while !*g {
                        g = cv.wait(g).unwrap();
                    }
                    Ok(())
                }),
                Duration::from_millis(40),
            );
            assert_eq!(
                fs::read(&part).expect("orphan must remain when sync exceeds wait"),
                orig
            );
            assert!(fs::read_dir(tmp.path().join("data/raw"))
                .unwrap()
                .next()
                .is_none());
            assert_eq!(report.rescue_io_errors, 1);

            // Release the stalled sync thread cleanly before verifying retry on next start.
            {
                let (lock, cv) = &*gate;
                *lock.lock().unwrap() = true;
                cv.notify_all();
            }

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
    fn l4_debt_drain_keeps_marker_on_stat_error_and_removes_only_on_not_found() {
        use std::os::unix::fs::PermissionsExt;

        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let data_raw = tmp.path().join("data/raw");
        let marker_dir = tmp.path().join(".buffer/pending_sync/raw");

        let shared = MoverShared {
            stream_name: "raw".to_string(),
            debt_max: 8,
            sync_fn: Arc::new(|_p, _is_dir| Ok(())),
            state: Mutex::new(MoverState {
                active_job: None,
                debt: VecDeque::new(),
                worker_busy: false,
                dropped_debt: 0,
                evicted_retry_dir: None,
                evicted_retry_paused: false,
                shutdown: false,
            }),
            work_cv: Condvar::new(),
            idle_cv: Condvar::new(),
        };

        // 1. Genuine NotFound: destination removed -> marker IS removed.
        let missing_name = "2026-12-10T10-00-00Z_10s_1a2b3c4d_00000000.flac";
        let missing_marker = marker_dir.join(missing_name);
        fs::write(&missing_marker, b"").unwrap();
        drain_debt_batch(
            &shared,
            &[DebtEntry {
                dst: data_raw.join(missing_name),
                marker: Some(missing_marker.clone()),
            }],
        );
        assert!(
            !missing_marker.exists(),
            "NotFound destination must remove its pending_sync marker"
        );

        // 2. Non-NotFound stat error (EACCES via chmod 000 on data/raw; same non-NotFound
        //    branch as EIO): marker MUST be kept!
        if unsafe { libc::geteuid() } != 0 {
            let blocked_name = "2026-12-10T10-00-10Z_10s_1a2b3c4d_00000001.flac";
            let blocked_dst = data_raw.join(blocked_name);
            let blocked_marker = marker_dir.join(blocked_name);
            fs::write(&blocked_dst, b"audio").unwrap();
            fs::write(&blocked_marker, b"").unwrap();

            struct RestoreDir(PathBuf);
            impl Drop for RestoreDir {
                fn drop(&mut self) {
                    let _ = fs::set_permissions(&self.0, fs::Permissions::from_mode(0o755));
                }
            }
            fs::set_permissions(&data_raw, fs::Permissions::from_mode(0o000)).unwrap();
            let _restore = RestoreDir(data_raw.clone());

            drain_debt_batch(
                &shared,
                &[DebtEntry {
                    dst: blocked_dst,
                    marker: Some(blocked_marker.clone()),
                }],
            );
            assert!(
                blocked_marker.is_file(),
                "non-NotFound stat error (EACCES/EIO) must NEVER remove pending_sync marker"
            );
        }
    }

    #[test]
    fn l5_marker_creation_failure_never_promotes_unsynced_file() {
        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let buf_raw = tmp.path().join(".buffer/raw");
        let data_raw = tmp.path().join("data/raw");
        let marker_dir = tmp.path().join(".buffer/pending_sync/raw");

        // Replace `.buffer/pending_sync/raw` with a regular file so marker creation fails
        // deterministically (ENOTDIR) regardless of uid/permissions.
        fs::remove_dir_all(&marker_dir).unwrap();
        fs::write(&marker_dir, b"not-a-dir").unwrap();

        // Scenario A: File fsync fails + marker creation fails -> must NOT rename into data/.
        {
            let mover = DurableMover::with_sync_fn(
                "raw",
                Duration::from_secs(1),
                4,
                Arc::new(|_p, is_dir| {
                    if !is_dir {
                        Err("EIO on file fsync".to_string())
                    } else {
                        Ok(())
                    }
                }),
            );
            let src = buf_raw.join("1a2b3c4d_00000000.part.flac");
            fs::write(&src, b"seg0-payload").unwrap();
            let name = "2026-12-10T10-00-00Z_10s_1a2b3c4d_00000000.flac";
            let res = mover.promote(&src, &data_raw, name);
            assert!(
                res.is_err(),
                "promotion must fail when sync fails and pending_sync marker cannot be created"
            );
            assert_eq!(
                fs::read(&src).expect("unsynced segment must remain in .buffer/raw"),
                b"seg0-payload"
            );
            assert!(
                !data_raw.join(name).exists(),
                "unsynced file must NEVER reach data/raw without a marker"
            );
        }

        // Scenario B: Busy-helper / timeout=0 debt path + marker creation fails -> stays in .buffer/.
        {
            let mover = DurableMover::with_sync_fn(
                "raw",
                Duration::ZERO,
                4,
                Arc::new(|_p, _is_dir| Ok(())),
            );
            let src = buf_raw.join("1a2b3c4d_00000001.part.flac");
            fs::write(&src, b"seg1-payload").unwrap();
            let name = "2026-12-10T10-00-10Z_10s_1a2b3c4d_00000001.flac";
            let res = mover.promote(&src, &data_raw, name);
            assert!(
                res.is_err(),
                "debt-path promotion must fail when pending_sync marker cannot be created"
            );
            assert_eq!(fs::read(&src).unwrap(), b"seg1-payload");
            assert!(
                !data_raw.join(name).exists(),
                "unsynced debt file must NEVER reach data/raw without a marker"
            );
        }

        // Scenario C: Slow sync exceeds budget + marker creation fails -> promotion MUST
        // fail within the sync budget (never waiting unboundedly, F1) and leave the unsynced
        // segment intact in `.buffer/` instead of promoting it unmarked to `data/`.
        {
            let name2 = "2026-12-10T10-00-20Z_10s_1a2b3c4d_00000002.flac";
            let gate = Arc::new((Mutex::new(false), Condvar::new()));
            let gate_bg = Arc::clone(&gate);

            let mover = DurableMover::with_sync_fn(
                "raw",
                Duration::from_millis(20),
                4,
                Arc::new(move |_p, is_dir| {
                    if !is_dir {
                        let (m, cv) = &*gate_bg;
                        let mut released = m.lock().unwrap();
                        while !*released {
                            released = cv.wait(released).unwrap();
                        }
                    }
                    Ok(())
                }),
            );
            let src = buf_raw.join("1a2b3c4d_00000002.part.flac");
            fs::write(&src, b"seg2-payload").unwrap();
            let started = Instant::now();
            let res = mover.promote(&src, &data_raw, name2);
            assert!(
                res.is_err(),
                "stalled fsync with failed marker creation must return Err boundedly (F1)"
            );
            assert!(
                started.elapsed() < Duration::from_millis(250),
                "promote must not wait unboundedly on stalled sync"
            );
            assert_eq!(fs::read(&src).unwrap(), b"seg2-payload");
            assert!(
                !data_raw.join(name2).exists(),
                "unsynced file must NEVER reach data/raw without a marker"
            );

            let (m, cv) = &*gate;
            *m.lock().unwrap() = true;
            cv.notify_all();
            assert!(mover.wait_idle(Duration::from_secs(2)));
        }
    }

    #[test]
    fn m1_evicted_debt_markers_are_retried_during_run_once_storage_answers() {
        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let buf_raw = tmp.path().join(".buffer/raw");
        let data_raw = tmp.path().join("data/raw");

        let gate = Arc::new((Mutex::new(false), Condvar::new()));
        let gate_bg = Arc::clone(&gate);
        let synced_files: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
        let synced_bg = Arc::clone(&synced_files);

        let mover = DurableMover::with_sync_fn(
            "raw",
            Duration::from_millis(30),
            2, // tight debt cap so segments 1, 2, 3 get evicted during stall
            Arc::new(move |path, is_dir| {
                let (lock, cv) = &*gate_bg;
                let mut released = lock.lock().unwrap();
                while !*released {
                    released = cv.wait(released).unwrap();
                }
                drop(released);
                if !is_dir {
                    if let Some(name) = path.file_name().map(|n| n.to_string_lossy().into_owned()) {
                        synced_bg.lock().unwrap().push(name);
                    }
                }
                Ok(())
            }),
        );

        for seq in 0..6u64 {
            let src = buf_raw.join(format!("1a2b3c4d_{seq:08}.part.flac"));
            fs::write(&src, format!("seg-{seq}")).unwrap();
            let name = format!(
                "2026-12-10T10-00-{:02}Z_10s_1a2b3c4d_{seq:08}.flac",
                seq * 10
            );
            let out = mover.promote(&src, &data_raw, &name).unwrap();
            assert!(!out.durable);
            assert!(out.final_path.is_file());
        }
        // During stall: 3 evicted from debt_max=2, and ALL 6 markers exist on disk.
        assert_eq!(mover.dropped_debt(), 3);
        assert_eq!(count_pending_sync_markers(tmp.path()), 6);

        // Storage recovers -> writer helper retries remaining debt AND evicted markers one by one.
        {
            let (lock, cv) = &*gate;
            *lock.lock().unwrap() = true;
            cv.notify_all();
        }
        assert!(mover.wait_idle(Duration::from_secs(3)));

        assert_eq!(
            count_pending_sync_markers(tmp.path()),
            0,
            "evicted markers must be retried during the run once storage answers so marker count falls to 0"
        );
        let synced = synced_files.lock().unwrap();
        for seq in 1..6u64 {
            let expected = format!(
                "2026-12-10T10-00-{:02}Z_10s_1a2b3c4d_{seq:08}.flac",
                seq * 10
            );
            assert!(
                synced.contains(&expected),
                "evicted/debt segment {expected} must have been synced during run: {synced:?}"
            );
        }
    }

    #[test]
    fn m1_single_marker_checker_handles_one_per_call_concurrently_with_live_promotions() {
        use crate::ffi_flac::{parse_flac_header, FlacEncoder};

        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let buf_raw = tmp.path().join(".buffer/raw");
        let data_raw = tmp.path().join("data/raw");
        let marker_dir = tmp.path().join(".buffer/pending_sync/raw");

        let write_1s_flac = |path: &Path| {
            let v: Vec<i32> = (0..48_000).map(|i| (i % 100) * 80).collect();
            let mut enc = FlacEncoder::create(path, 48_000, 1, 16, 5, 48_000, &[]).unwrap();
            enc.write_interleaved(&v).unwrap();
            enc.finish().unwrap();
        };

        // 1. Seed 3 marked files from a previous run (1 valid, 1 truncated, 1 valid) + 1 buffer orphan.
        let m0 = "2026-12-10T09-00-00Z_1s_aaaa0000_00000000.flac";
        let m1 = "2026-12-10T09-00-01Z_1s_aaaa0000_00000001.flac";
        let m2 = "2026-12-10T09-00-02Z_1s_aaaa0000_00000002.flac";
        write_1s_flac(&data_raw.join(m0));
        write_1s_flac(&data_raw.join(m1));
        {
            // Truncate m1 to half length to force in-place FLAC rescue during step().
            let mut b = fs::read(data_raw.join(m1)).unwrap();
            b.truncate(b.len() / 2);
            fs::write(data_raw.join(m1), &b).unwrap();
        }
        write_1s_flac(&data_raw.join(m2));
        for m in [m0, m1, m2] {
            fs::write(marker_dir.join(m), b"").unwrap();
        }

        // `rescue_buffer_orphans` must rescue `.buffer/` orphans WITHOUT touching the 3 markers!
        let buf_orphan = buf_raw.join("aaaa0000_00000009.part.flac");
        write_1s_flac(&buf_orphan);
        let _ = set_target_xattr(
            &buf_orphan,
            "2026-12-10T09-00-09Z_1s_aaaa0000_00000009.flac",
        );
        let buf_rep = rescue_buffer_orphans(tmp.path(), Some(1));
        assert_eq!(buf_rep.rescue_io_errors, 0);
        assert!(!buf_orphan.exists());
        assert_eq!(
            count_pending_sync_markers(tmp.path()),
            3,
            "rescue_buffer_orphans must leave pending-sync markers for background step verification"
        );

        // 2. Verify `verify_one_pending_sync_marker` handles strictly ONE marker per call
        //    and returns exact remaining count.
        let s1 = verify_one_pending_sync_marker(tmp.path());
        assert!(s1.checked && s1.resolved);
        assert_eq!(s1.remaining, 2);
        assert!(!marker_dir.join(m0).exists());
        assert!(marker_dir.join(m1).is_file());
        assert!(marker_dir.join(m2).is_file());

        let s2 = verify_one_pending_sync_marker(tmp.path());
        assert!(s2.checked && s2.resolved);
        assert_eq!(s2.remaining, 1);
        assert_eq!(s2.report.rescued_damaged_segments, 1);
        let hdr1 = parse_flac_header(&data_raw.join(m1)).unwrap();
        assert!(hdr1.tag("SILVASONIC_RESCUED_DROPPED_TAIL_FRAMES").is_some());

        // 3. Run concurrent live `DurableMover` promotions while `PendingSyncChecker::step`
        //    checks remaining markers on a background thread (verifies zero lock contention
        //    or premature removal of in-flight promotions).
        let ws = tmp.path().to_path_buf();
        let bg = thread::spawn(move || {
            let mut checker = PendingSyncChecker::new(&ws);
            let mut steps = 0usize;
            for _ in 0..32 {
                let st = checker.step();
                if st.checked {
                    steps += 1;
                }
                if st.remaining == 0 && !st.checked {
                    break;
                }
                thread::sleep(Duration::from_millis(2));
            }
            steps
        });

        let mover = DurableMover::with_sync_fn(
            "raw",
            Duration::from_millis(10),
            8,
            Arc::new(|p, is_dir| {
                if !is_dir {
                    thread::sleep(Duration::from_millis(15));
                }
                fsync_path(p, is_dir)
            }),
        );
        let mut promoted_names = Vec::new();
        for seq in 0..8u64 {
            let src = buf_raw.join(format!("bbbb1111_{seq:08}.part.flac"));
            write_1s_flac(&src);
            let name = format!("2026-12-10T10-00-{:02}Z_1s_bbbb1111_{seq:08}.flac", seq);
            let out = mover
                .promote(&src, &data_raw, &name)
                .expect("live promotion must succeed concurrently with background checker");
            assert!(out.final_path.is_file());
            promoted_names.push(name);
        }
        assert!(mover.wait_idle(Duration::from_secs(3)));
        let _bg_steps = bg.join().unwrap();

        // Drain any last marker cleanly.
        let mut final_checker = PendingSyncChecker::new(tmp.path());
        while final_checker.step().checked {}
        assert_eq!(count_pending_sync_markers(tmp.path()), 0);
        // Every single live-promoted segment + all 3 startup segments must exist and decode valid!
        assert!(data_raw.join(m2).is_file());
        for name in promoted_names {
            let p = data_raw.join(&name);
            assert!(p.is_file(), "promoted segment {name} missing");
            let hdr = parse_flac_header(&p).expect("valid promoted FLAC");
            assert_eq!(hdr.total_samples, 48_000);
        }
    }

    #[test]
    fn rev4_f1_stalled_fsync_with_marker_failure_returns_err_bounded_without_deadlock() {
        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let buf_raw = tmp.path().join(".buffer/raw");
        let data_raw = tmp.path().join("data/raw");
        let marker_dir = pending_sync_dir(tmp.path(), "raw");

        // Block marker creation deterministically (ENOTDIR) as happens under ENOSPC/EROFS.
        fs::remove_dir_all(&marker_dir).unwrap();
        fs::write(&marker_dir, b"not-a-directory").unwrap();

        let gate = Arc::new((Mutex::new(false), Condvar::new()));
        let gate_bg = Arc::clone(&gate);
        let mover = Arc::new(DurableMover::with_sync_fn(
            "raw",
            Duration::from_millis(40),
            4,
            Arc::new(move |_p, _is_dir| {
                let (m, cv) = &*gate_bg;
                let mut released = m.lock().unwrap();
                while !*released {
                    released = cv.wait(released).unwrap();
                }
                Ok(())
            }),
        ));

        let src = buf_raw.join("1a2b3c4d_00000000.part.flac");
        fs::write(&src, b"stalled-payload").unwrap();
        let name = "2026-12-10T10-00-00Z_10s_1a2b3c4d_00000000.flac";

        let (tx, rx) = std::sync::mpsc::channel();
        let mover_w = Arc::clone(&mover);
        let src_w = src.clone();
        let data_w = data_raw.clone();
        let started = Instant::now();
        let writer_handle = thread::spawn(move || {
            let res = mover_w.promote(&src_w, &data_w, name);
            let _ = tx.send(res);
        });

        // Always release the gate before panicking so cleanup cannot hang on failure.
        let promote_res = match rx.recv_timeout(Duration::from_millis(300)) {
            Ok(res) => res,
            Err(_) => {
                let (m, cv) = &*gate;
                *m.lock().unwrap() = true;
                cv.notify_all();
                let _ = writer_handle.join();
                panic!(
                    "promote() hung past 300 ms (7.5x timeout) while fsync was stalled and marker creation failed (F1)"
                );
            }
        };
        let elapsed = started.elapsed();
        assert!(
            promote_res.is_err(),
            "promote() must return Err when fsync stalls past budget and marker creation fails, got: {promote_res:?}"
        );
        assert!(
            elapsed < Duration::from_millis(300),
            "promote() took too long: {elapsed:?}"
        );

        // Writer thread must be joinable immediately while the sync gate is STILL blocked.
        writer_handle
            .join()
            .expect("writer thread must exit cleanly without deadlocking");
        assert_eq!(
            fs::read(&src).expect("unsynced segment must stay intact in .buffer/raw"),
            b"stalled-payload"
        );
        assert!(
            !data_raw.join(name).exists(),
            "unsynced file must never enter data/raw unmarked"
        );

        // Release the stalled helper and confirm DurableMover drains cleanly without promoting dst.
        {
            let (m, cv) = &*gate;
            *m.lock().unwrap() = true;
            cv.notify_all();
        }
        assert!(mover.wait_idle(Duration::from_secs(2)));
        assert!(!data_raw.join(name).exists());
        assert_eq!(fs::read(&src).unwrap(), b"stalled-payload");

        // Fast-path check: when fsync completes within budget, promotion still succeeds without needing a marker.
        let fast_mover = DurableMover::with_sync_fn(
            "raw",
            Duration::from_secs(1),
            4,
            Arc::new(|_p, _is_dir| Ok(())),
        );
        let src2 = buf_raw.join("1a2b3c4d_00000001.part.flac");
        fs::write(&src2, b"fast-synced").unwrap();
        let name2 = "2026-12-10T10-00-10Z_10s_1a2b3c4d_00000001.flac";
        let out = fast_mover
            .promote(&src2, &data_raw, name2)
            .expect("within-budget fsync does not need a pending_sync marker");
        assert!(out.durable);
        assert_eq!(fs::read(data_raw.join(name2)).unwrap(), b"fast-synced");
    }

    #[test]
    fn rev4_f3_stale_rescue_and_verify_tmp_from_dead_pid_are_cleaned_not_recovered() {
        use crate::ffi_flac::FlacEncoder;

        let tmp = tempfile::tempdir().unwrap();
        init_workspace(tmp.path()).unwrap();
        let buf_raw = tmp.path().join(".buffer/raw");
        let data_raw = tmp.path().join("data/raw");
        let recovered = tmp.path().join("data/recovered");

        let make_flac = |path: &Path, seq: &str| -> Vec<u8> {
            let v: Vec<i32> = (0..48_000u64).map(|i| ((i % 200) as i32) * 50).collect();
            let mut enc = FlacEncoder::create(
                path,
                48_000,
                1,
                16,
                5,
                48_000,
                &[
                    ("SILVASONIC_STREAM", "raw"),
                    ("SILVASONIC_RUN_ID", "1a2b3c4d"),
                    ("SILVASONIC_SEQ", seq),
                    ("SILVASONIC_STARTED_AT", "2026-12-10T10-00-00.000000Z"),
                    ("SILVASONIC_CLOCK_SYNCED", "true"),
                ],
            )
            .unwrap();
            enc.write_interleaved(&v).unwrap();
            enc.finish().unwrap();
            fs::read(path).unwrap()
        };

        // Real orphan with valid target xattr
        let real_part = buf_raw.join("1a2b3c4d_00000000.part.flac");
        let full_bytes = make_flac(&real_part, "0");
        let target_name = "2026-12-10T10-00-00Z_1s_1a2b3c4d_00000000.flac";
        assert!(set_target_xattr(&real_part, target_name));

        // Partial non-empty FLAC bytes simulating a killed mid-encode scratch file
        let mut partial_bytes = full_bytes.clone();
        partial_bytes[26..42].fill(0);
        partial_bytes.truncate(partial_bytes.len() / 2);

        let cur_pid = std::process::id();
        let stale_pid = if cur_pid == 999_999 { 999_998 } else { 999_999 };
        let stale_rescue = buf_raw.join(format!(".rescue_{stale_pid}_0.flac.tmp"));
        let stale_verify = buf_raw.join(format!(".verify_{stale_pid}_0.flac.tmp"));
        let active_verify = buf_raw.join(format!(".verify_{cur_pid}_7.flac.tmp"));
        let active_rescue = buf_raw.join(format!(".rescue_{cur_pid}_7.flac.tmp"));

        fs::write(&stale_rescue, &partial_bytes).unwrap();
        fs::write(&stale_verify, &partial_bytes).unwrap();
        fs::write(&active_verify, &partial_bytes).unwrap();
        fs::write(&active_rescue, &partial_bytes).unwrap();

        let report = rescue_orphans_with_duration(tmp.path(), Some(1));
        assert_eq!(report.rescue_io_errors, 0);
        assert_eq!(report.rescued_damaged_segments, 0);

        // (a) Real orphan promoted to data/raw/
        let promoted: Vec<PathBuf> = fs::read_dir(&data_raw)
            .unwrap()
            .flatten()
            .map(|e| e.path())
            .collect();
        assert_eq!(promoted, vec![data_raw.join(target_name)]);

        // (b) Stale scratch files from prior PID are unlinked and NEVER dumped into data/recovered/
        assert!(
            !stale_rescue.exists(),
            "stale .rescue_<old_pid>_*.flac.tmp must be unlinked (F3)"
        );
        assert!(
            !stale_verify.exists(),
            "stale .verify_<old_pid>_*.flac.tmp must be unlinked (F3)"
        );
        let recovered_files: Vec<PathBuf> = fs::read_dir(&recovered)
            .map(|rd| rd.flatten().map(|e| e.path()).collect())
            .unwrap_or_default();
        assert!(
            recovered_files.is_empty(),
            "stale scratch files must never pollute data/recovered/: {recovered_files:?}"
        );

        // (c) Current PID's active scratch files remain skipped untouched
        assert_eq!(
            fs::read(&active_verify).expect("active .verify_<cur_pid>_* must stay untouched"),
            partial_bytes
        );
        assert_eq!(
            fs::read(&active_rescue).expect("active .rescue_<cur_pid>_* must stay untouched"),
            partial_bytes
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

        let mover = DurableMover::with_sync_fn(
            "raw",
            Duration::from_millis(50),
            16,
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

        let src1_c = src1.clone();
        let data_dir_c = data_dir.clone();
        let promote_handle = thread::spawn(move || mover.promote(&src1_c, &data_dir_c, name1));

        // Wait until sync_fn is entered and blocked.
        let _ = entered_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("sync_fn entered");
        // Wait past the old 50 ms budget while sync_fn is STILL blocked: dst1 MUST NOT exist!
        thread::sleep(Duration::from_millis(120));
        let promoted_while_blocked = dst1.exists();
        let _ = release_tx.send(());
        let _ = promote_handle.join().unwrap();

        assert!(
            !promoted_while_blocked,
            "R1 violation: file was renamed into data/raw/ before fsync returned Ok"
        );
        let log = events.lock().unwrap().clone();
        let file_ev = log
            .iter()
            .find(|(_, is_dir, _)| !*is_dir)
            .expect("file sync recorded");
        assert!(
            !file_ev.2,
            "R1 violation: dst already existed in data/ when file fsync returned: {log:?}"
        );

        // Case 2: Failing fsync on live path must NEVER rename into data/raw/.
        let src2 = buf_dir.join("aaaa1111_00000001.part.flac");
        let name2 = "2026-12-10T10-00-01Z_1s_aaaa1111_00000001.flac";
        let dst2 = data_dir.join(name2);
        fs::write(&src2, b"audio-payload-2").unwrap();
        let err_mover = DurableMover::with_sync_fn(
            "raw",
            Duration::from_secs(2),
            16,
            Arc::new(|_p, _is_dir| Err("injected EIO".to_string())),
        );
        let _ = err_mover.promote(&src2, &data_dir, name2);
        assert!(
            !dst2.exists(),
            "R1 violation: file with failed fsync must NEVER be renamed into data/raw/"
        );
        assert!(
            src2.is_file(),
            "R1: file with failed fsync must stay in .buffer/raw/"
        );
    }
}
