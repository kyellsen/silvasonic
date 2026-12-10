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

use std::collections::{HashSet, VecDeque};
use std::ffi::CString;
use std::fs::{self, File};
use std::io::ErrorKind;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use serde_json::json;

use crate::clock::format_segment_stamp;
use crate::config::OutputFormat;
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

/// Check that a recorded target filename belongs to `part_file_name` when the
/// orphan carries the `{run_id}_{seq:08}.part.{ext}` buffer naming scheme.
fn orphan_matches_target(part_file_name: &str, target_name: &str) -> bool {
    let Some((prefix, _)) = part_file_name.split_once(".part.") else {
        return false;
    };
    let stem = target_name
        .strip_suffix(".flac")
        .or_else(|| target_name.strip_suffix(".wav"))
        .unwrap_or(target_name);
    let core = stem.strip_suffix("_unsynced").unwrap_or(stem);
    core.ends_with(&format!("_{prefix}"))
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

enum MoveNoOverwrite {
    Moved,
    AlreadyExists,
    Error(std::io::Error),
}

fn move_without_overwrite(src: &Path, dst: &Path) -> MoveNoOverwrite {
    match fs::hard_link(src, dst) {
        Ok(()) => {
            let _ = fs::remove_file(src);
            MoveNoOverwrite::Moved
        }
        Err(e) if e.kind() == ErrorKind::AlreadyExists => MoveNoOverwrite::AlreadyExists,
        Err(_) => {
            // Fallback for filesystems without hard links
            if dst.exists() {
                return MoveNoOverwrite::AlreadyExists;
            }
            match fs::rename(src, dst) {
                Ok(()) => MoveNoOverwrite::Moved,
                Err(e) => MoveNoOverwrite::Error(e),
            }
        }
    }
}

/// Clean up leftover files in `.buffer/{raw,processed}` on startup.
///
/// - Preserves `.collision` files untouched for human inspection.
/// - Deletes 0-byte empty files.
/// - Rescues non-empty files carrying a valid, matching `user.silvasonic.target`
///   xattr into `data/<stream>/` WITHOUT ever overwriting an existing file in
///   `data/` (on collision, renames the orphan to `<name>.collision` in `.buffer/`).
/// - Removes unfinished `.part.*` files without a valid target xattr.
pub fn rescue_orphans(workspace: &Path) {
    for stream in ["raw", "processed"] {
        let buf_dir = workspace.join(".buffer").join(stream);
        let data_dir = workspace.join("data").join(stream);
        let Ok(entries) = fs::read_dir(&buf_dir) else {
            continue;
        };
        for entry in entries.flatten() {
            let path = entry.path();
            if !path.is_file() {
                continue;
            }
            let file_name = entry.file_name().to_string_lossy().into_owned();
            if file_name.ends_with(".collision") {
                continue;
            }
            let size = fs::metadata(&path).map(|m| m.len()).unwrap_or(0);
            if size == 0 {
                let _ = fs::remove_file(&path);
                logging::info(
                    "workspace.orphan_empty_removed",
                    &[("stream", json!(stream)), ("filename", json!(file_name))],
                );
                continue;
            }

            if let Some(target_name) = get_target_xattr(&path) {
                if orphan_matches_target(&file_name, &target_name) {
                    let dst = data_dir.join(&target_name);
                    match move_without_overwrite(&path, &dst) {
                        MoveNoOverwrite::Moved => {
                            let _ = fsync_path(&data_dir, true);
                            logging::info(
                                "workspace.orphan_rescued",
                                &[("stream", json!(stream)), ("filename", json!(target_name))],
                            );
                            continue;
                        }
                        MoveNoOverwrite::AlreadyExists => {
                            let kept = path.with_file_name(format!("{file_name}.collision"));
                            let _ = fs::rename(&path, &kept);
                            logging::warning(
                                "workspace.orphan_name_taken",
                                &[
                                    ("stream", json!(stream)),
                                    ("filename", json!(target_name)),
                                    ("kept", json!(kept.display().to_string())),
                                ],
                            );
                            continue;
                        }
                        MoveNoOverwrite::Error(err) => {
                            logging::warning(
                                "workspace.orphan_move_failed",
                                &[
                                    ("stream", json!(stream)),
                                    ("filename", json!(file_name)),
                                    ("error", json!(err.to_string())),
                                ],
                            );
                            continue;
                        }
                    }
                } else {
                    logging::warning(
                        "workspace.orphan_recorded_name_foreign",
                        &[
                            ("filename", json!(file_name)),
                            ("recorded", json!(target_name)),
                        ],
                    );
                }
            }

            let _ = fs::remove_file(&path);
            logging::warning(
                "workspace.orphan_removed",
                &[
                    ("stream", json!(stream)),
                    ("path", json!(path.display().to_string())),
                ],
            );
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
            }),
            cv: Condvar::new(),
        })
    }
}

struct MoverState {
    active_job: Option<Arc<SyncJob>>,
    debt: VecDeque<PathBuf>,
    worker_busy: bool,
    dropped_debt: u64,
    shutdown: bool,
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
/// - Never aborts recording when `fsync(file)` or `fsync(dir)` fails or times out.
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

    /// Wait until the background helper thread has no pending job or debt.
    pub fn wait_idle(&self, timeout: Duration) -> bool {
        let deadline = Instant::now() + timeout;
        let mut g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        while g.worker_busy || g.active_job.is_some() || !g.debt.is_empty() {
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
            if res.timed_out() && (g.worker_busy || g.active_job.is_some() || !g.debt.is_empty()) {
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
            fs::rename(src, &dst)
                .map_err(|e| format!("rename {} -> {}: {e}", src.display(), dst.display()))?;
            self.enqueue_debt(dst.clone());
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
        {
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
        }

        // 2. Always perform atomic rename on caller thread so data/ never lacks a promoted file
        if let Err(err) = fs::rename(src, &dst) {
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

    fn enqueue_debt(&self, dst: PathBuf) {
        let mut g = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        if g.debt.len() >= self.shared.debt_max {
            g.debt.pop_front();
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
        g.debt.push_back(dst);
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

fn mover_worker_loop(shared: Arc<MoverShared>) {
    loop {
        let (job, debt_batch) = {
            let mut g = shared.state.lock().unwrap_or_else(|e| e.into_inner());
            while g.active_job.is_none() && g.debt.is_empty() && !g.shutdown {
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
            (job, batch)
        };

        if let Some(job) = job {
            run_sync_job(&shared, &job);
        } else if !debt_batch.is_empty() {
            drain_debt_batch(&shared, &debt_batch);
        }
    }
}

fn run_sync_job(shared: &MoverShared, job: &SyncJob) {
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

    let rename_failed = {
        let mut js = job.state.lock().unwrap_or_else(|e| e.into_inner());
        js.file_ok = file_ok;
        js.file_done = true;
        job.cv.notify_all();
        while !js.renamed {
            js = job.cv.wait(js).unwrap_or_else(|e| e.into_inner());
        }
        js.rename_failed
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

    let mut js = job.state.lock().unwrap_or_else(|e| e.into_inner());
    js.dir_ok = dir_ok;
    js.dir_done = true;
    job.cv.notify_all();
}

fn drain_debt_batch(shared: &MoverShared, paths: &[PathBuf]) {
    let mut dirs = HashSet::new();
    for path in paths {
        if !path.exists() {
            continue;
        }
        if (shared.sync_fn)(path, false).is_ok() {
            if let Some(parent) = path.parent() {
                dirs.insert(parent.to_path_buf());
            }
        }
    }
    for dir in dirs {
        let _ = (shared.sync_fn)(&dir, true);
    }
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

        // 4. Finalized orphan with valid matching xattr (when filesystem supports xattr)
        let good = buf_raw.join("1a2b3c4d_00000002.part.flac");
        fs::write(&good, b"good-segment").unwrap();
        let good_name = "2025-12-09T20-00-20Z_10s_1a2b3c4d_00000002.flac";
        let xattr_supported = set_target_xattr(&good, good_name);

        // 5. Finalized orphan whose target already exists in data/ -> never overwrite!
        let colliding = buf_raw.join("1a2b3c4d_00000003.part.flac");
        fs::write(&colliding, b"new-duplicate").unwrap();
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
            assert_eq!(fs::read(data_raw.join(good_name)).unwrap(), b"good-segment");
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
}
