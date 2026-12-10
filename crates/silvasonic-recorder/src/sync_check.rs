//! Workspace exclusive `flock` (N-8) and A-1 pending-sync background check seam.
//!
//! Because `crates/silvasonic-recorder/src/durable.rs` is owned in parallel by WP-R1,
//! this module isolates all interaction with `durable::rescue_orphans_with_duration`
//! behind two small seam functions:
//! - [`rescue_buffer_orphans_only`] rescues `.buffer/{raw,processed}` partials on
//!   startup/re-init (after any prior writer is joined) without touching `pending_sync`
//!   markers, then backfills missing segment journal lines.
//! - [`verify_one_pending_sync_marker`] / [`spawn_pending_sync_checker`] verifies
//!   pre-existing `pending_sync` markers one at a time on a low-priority background
//!   thread AFTER capture has started (A-1).
//!
//! When R1 merges its public one-marker function in `durable.rs`, replacing the body
//! of [`verify_one_pending_sync_marker`] is a single localized swap.

use crate::durable::{rescue_orphans_with_duration, RescueReport};
use crate::journal::{backfill_missing_journal_entries, reconcile_journal_for_segment};
use crate::logging;
use crate::status::StatusTracker;
use serde_json::json;
use std::collections::HashMap;
use std::fs::{self, File, OpenOptions};
use std::io;
use std::os::fd::AsRawFd;
use std::os::unix::fs::symlink;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::thread::{self, JoinHandle};

static VIEW_SEQ: AtomicU64 = AtomicU64::new(0);
static WORKSPACE_SYNC_LOCKS: OnceLock<Mutex<HashMap<PathBuf, Arc<Mutex<()>>>>> = OnceLock::new();

fn workspace_sync_lock(workspace: &Path) -> Arc<Mutex<()>> {
    let map_mutex = WORKSPACE_SYNC_LOCKS.get_or_init(|| Mutex::new(HashMap::new()));
    let mut map = map_mutex.lock().unwrap_or_else(|e| e.into_inner());
    Arc::clone(
        map.entry(workspace.to_path_buf())
            .or_insert_with(|| Arc::new(Mutex::new(()))),
    )
}

fn unique_buffer_view(workspace: &Path, prefix: &str) -> PathBuf {
    let seq = VIEW_SEQ.fetch_add(1, Ordering::Relaxed);
    workspace
        .join(".buffer")
        .join(format!(".{prefix}_{}_{seq}", std::process::id()))
}

/// Exclusive non-blocking advisory lock held on `<runtime_path>/<instance_id>/.instance.lock`.
///
/// Acquired BEFORE `bump_start_count` or writing `status.json` so a duplicate `run --instance <id>`
/// invocation refuses immediately with exit 2 without corrupting the live instance's runtime state.
pub struct InstanceLock {
    _file: File,
}

impl InstanceLock {
    pub fn acquire(runtime_path: &Path, instance_id: &str) -> Result<Self, String> {
        if !crate::contracts::is_valid_instance_id(instance_id) {
            return Err(format!("invalid instance_id '{instance_id}'"));
        }
        if !runtime_path.is_dir() {
            return Err(format!(
                "runtime root {} does not exist (refusing to create it)",
                runtime_path.display()
            ));
        }
        let dir = runtime_path.join(instance_id);
        if !dir.is_dir() {
            fs::create_dir(&dir)
                .map_err(|e| format!("create instance runtime dir {}: {e}", dir.display()))?;
        }
        let lock_path = dir.join(".instance.lock");
        let file = OpenOptions::new()
            .create(true)
            .read(true)
            .write(true)
            .truncate(false)
            .open(&lock_path)
            .map_err(|e| format!("failed to open instance lock {}: {e}", lock_path.display()))?;

        // SAFETY: valid open file descriptor; flock(2) is thread-safe and non-blocking here.
        let rc = unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) };
        if rc != 0 {
            let err = io::Error::last_os_error();
            return Err(format!(
                "instance '{instance_id}' is already running ({}): {err}",
                lock_path.display()
            ));
        }

        Ok(Self { _file: file })
    }
}

/// Exclusive non-blocking advisory lock held on `<workspace>/.recorder.lock` (N-8).
///
/// Held from workspace acquisition until either the workspace changes (after joining
/// the previous writer) or the Recorder process exits, including across in-process
/// configuration re-initialisation (N-5).
pub struct WorkspaceLock {
    workspace: PathBuf,
    _file: File,
}

impl WorkspaceLock {
    /// Acquire `LOCK_EX | LOCK_NB` on `<workspace>/.recorder.lock`.
    ///
    /// Fails immediately if another Recorder process already holds the lock.
    pub fn acquire(workspace: &Path) -> Result<Self, String> {
        fs::create_dir_all(workspace).map_err(|e| {
            format!(
                "failed to prepare workspace {} for lock: {e}",
                workspace.display()
            )
        })?;
        let lock_path = workspace.join(".recorder.lock");
        let file = OpenOptions::new()
            .create(true)
            .read(true)
            .write(true)
            .truncate(false)
            .open(&lock_path)
            .map_err(|e| format!("failed to open workspace lock {}: {e}", lock_path.display()))?;

        // SAFETY: valid open file descriptor; flock(2) is thread-safe and non-blocking here.
        let rc = unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) };
        if rc != 0 {
            let err = io::Error::last_os_error();
            return Err(format!(
                "workspace {} is already locked ({}): {err}",
                workspace.display(),
                lock_path.display()
            ));
        }

        Ok(Self {
            workspace: workspace.to_path_buf(),
            _file: file,
        })
    }

    pub fn workspace(&self) -> &Path {
        &self.workspace
    }
}

/// Rescue `.buffer/{raw,processed}` orphan files ONLY (never scanning `pending_sync` markers)
/// and backfill missing segment journal lines for promoted files (N-10, A-1).
///
/// Caller MUST ensure no writer is running on `workspace` when invoking this function.
pub fn rescue_buffer_orphans_only(workspace: &Path, seg_dur_s: Option<u32>) -> RescueReport {
    let view = unique_buffer_view(workspace, "orphan_view");
    let _ = fs::remove_dir_all(&view);

    let report = if stage_orphan_view(workspace, &view).is_ok() {
        let r = rescue_orphans_with_duration(&view, seg_dur_s);
        let _ = fs::remove_dir_all(&view);
        r
    } else {
        let _ = fs::remove_dir_all(&view);
        RescueReport::default()
    };

    if let Err(err) = backfill_missing_journal_entries(workspace) {
        logging::warning(
            "journal.backfill_failed",
            &[
                ("workspace", json!(workspace.display().to_string())),
                ("error", json!(err)),
            ],
        );
    }

    report
}

fn stage_orphan_view(workspace: &Path, view: &Path) -> io::Result<()> {
    fs::create_dir_all(view.join(".buffer/pending_sync/raw"))?;
    fs::create_dir_all(view.join(".buffer/pending_sync/processed"))?;

    let data_dir = workspace.join("data");
    fs::create_dir_all(&data_dir)?;
    symlink(&data_dir, view.join("data"))?;

    for stream in ["raw", "processed"] {
        let real_buf = workspace.join(".buffer").join(stream);
        fs::create_dir_all(&real_buf)?;
        symlink(&real_buf, view.join(".buffer").join(stream))?;
    }
    Ok(())
}

/// Snapshot pre-existing `pending_sync` markers `(stream, filename)` before starting a new writer.
pub fn snapshot_pending_sync_markers(workspace: &Path) -> Vec<(String, String)> {
    let mut out = Vec::new();
    for stream in ["raw", "processed"] {
        let dir = workspace.join(".buffer/pending_sync").join(stream);
        let Ok(rd) = fs::read_dir(&dir) else {
            continue;
        };
        let mut names: Vec<String> = rd
            .flatten()
            .filter_map(|e| {
                let p = e.path();
                if p.is_file() {
                    let name = e.file_name().to_str()?.to_string();
                    if !name.starts_with('.') {
                        return Some(name);
                    }
                }
                None
            })
            .collect();
        names.sort();
        for name in names {
            out.push((stream.to_string(), name));
        }
    }
    out
}

/// Seam function: verify and repair (if needed) ONE `pending_sync` marker via `durable.rs` (A-1).
///
/// Returns `(cleared, report)`: `cleared == true` iff the marker was verified/repaired and removed.
/// Serialized per workspace and staged under a unique temporary view directory so overlapping
/// background checkers across rapid in-process reloads never collide on `.buffer/` or `data/`.
/// Once the marker is cleared, reconciles the segment journal entry so `verify` sees exact
/// post-repair metadata and SHA-256.
pub fn verify_one_pending_sync_marker(
    workspace: &Path,
    stream: &str,
    filename: &str,
) -> (bool, RescueReport) {
    let ws_lock = workspace_sync_lock(workspace);
    let _guard = ws_lock.lock().unwrap_or_else(|e| e.into_inner());

    let real_marker = workspace
        .join(".buffer/pending_sync")
        .join(stream)
        .join(filename);
    if !real_marker.is_file() {
        return (false, RescueReport::default());
    }

    let view = unique_buffer_view(workspace, "sync_view");
    let _ = fs::remove_dir_all(&view);
    if stage_single_marker_view(workspace, &view, stream, filename).is_err() {
        let _ = fs::remove_dir_all(&view);
        return (false, RescueReport::default());
    }

    let report = rescue_orphans_with_duration(&view, None);
    let staged_marker = view
        .join(".buffer/pending_sync")
        .join(stream)
        .join(filename);
    let cleared = !staged_marker.exists();
    let _ = fs::remove_dir_all(&view);

    if cleared {
        let _ = fs::remove_file(&real_marker);
        if let Err(err) = reconcile_journal_for_segment(workspace, filename) {
            logging::warning(
                "journal.reconcile_failed",
                &[
                    ("workspace", json!(workspace.display().to_string())),
                    ("filename", json!(filename)),
                    ("error", json!(err)),
                ],
            );
        }
    }
    (cleared, report)
}

fn stage_single_marker_view(
    workspace: &Path,
    view: &Path,
    stream: &str,
    filename: &str,
) -> io::Result<()> {
    fs::create_dir_all(view.join(".buffer/raw"))?;
    fs::create_dir_all(view.join(".buffer/processed"))?;
    fs::create_dir_all(view.join(".buffer/pending_sync/raw"))?;
    fs::create_dir_all(view.join(".buffer/pending_sync/processed"))?;

    let data_dir = workspace.join("data");
    symlink(&data_dir, view.join("data"))?;

    let staged_marker = view
        .join(".buffer/pending_sync")
        .join(stream)
        .join(filename);
    fs::write(&staged_marker, b"")?;
    Ok(())
}

/// Spawn the low-priority background pending-sync checker thread AFTER capture has started (A-1).
///
/// Processes `markers` one at a time, checking `stop` between every marker, never touching the
/// capture or main threads, and lowering only its own thread nice value (`+10`).
pub fn spawn_pending_sync_checker(
    workspace: PathBuf,
    markers: Vec<(String, String)>,
    status: Arc<StatusTracker>,
    stop: Arc<AtomicBool>,
) -> Option<JoinHandle<()>> {
    spawn_pending_sync_checker_with_delay(workspace, markers, status, stop, 0)
}

/// Like [`spawn_pending_sync_checker`], with an optional test-only interruptible startup delay
/// (`SILVASONIC_RECORDER_TEST_SYNC_CHECK_DELAY_MS`) before processing the first marker.
pub fn spawn_pending_sync_checker_with_delay(
    workspace: PathBuf,
    markers: Vec<(String, String)>,
    status: Arc<StatusTracker>,
    stop: Arc<AtomicBool>,
    initial_delay_ms: u64,
) -> Option<JoinHandle<()>> {
    if markers.is_empty() {
        return None;
    }
    let handle = thread::Builder::new()
        .name("silva-sync-chk".to_string())
        .spawn(move || {
            // Lower priority of this background thread only (Linux NPTL per-thread nice).
            // Best-effort: ignore EPERM under strict sandboxes.
            unsafe {
                let _ = libc::setpriority(libc::PRIO_PROCESS, 0, 10);
            }
            if initial_delay_ms > 0 {
                let deadline =
                    std::time::Instant::now() + std::time::Duration::from_millis(initial_delay_ms);
                while !stop.load(Ordering::Acquire) {
                    let now = std::time::Instant::now();
                    if now >= deadline {
                        break;
                    }
                    let step = deadline
                        .saturating_duration_since(now)
                        .min(std::time::Duration::from_millis(25));
                    thread::sleep(step);
                }
            }
            for (stream, filename) in markers {
                if stop.load(Ordering::Acquire) {
                    break;
                }
                let (cleared, report) =
                    verify_one_pending_sync_marker(&workspace, &stream, &filename);
                status.record_rescue_report(&report);
                if cleared {
                    status.sync_pending_sync_files_from_workspace(&workspace);
                }
            }
        })
        .ok()?;
    Some(handle)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::durable::init_workspace;
    use crate::ffi_flac::FlacEncoder;

    #[test]
    fn workspace_flock_blocks_second_holder_until_dropped() {
        let tmp = tempfile::tempdir().unwrap();
        let ws = tmp.path().join("mic-ws");
        let lock1 = WorkspaceLock::acquire(&ws).expect("first flock must succeed");
        assert!(
            WorkspaceLock::acquire(&ws).is_err(),
            "second flock on same workspace must fail immediately"
        );
        drop(lock1);
        let _lock2 = WorkspaceLock::acquire(&ws).expect("flock must succeed after drop");
    }

    #[test]
    fn orphan_rescue_ignores_pending_sync_markers_and_one_marker_seam_clears_them() {
        let tmp = tempfile::tempdir().unwrap();
        let ws = tmp.path();
        init_workspace(ws).unwrap();

        let seg = "2027-01-01T06-30-00Z_1s_11223344_00000000.flac";
        let promoted = ws.join("data/raw").join(seg);
        let mut enc = FlacEncoder::create(&promoted, 48_000, 1, 16, 1, 48_000, &[]).unwrap();
        enc.write_interleaved(&vec![500i32; 48_000]).unwrap();
        enc.finish().unwrap();

        let marker = ws.join(".buffer/pending_sync/raw").join(seg);
        fs::write(&marker, b"").unwrap();

        // rescue_buffer_orphans_only must NOT touch pending_sync markers (A-1).
        let _ = rescue_buffer_orphans_only(ws, Some(1));
        assert!(
            marker.exists(),
            "startup orphan rescue must leave pending_sync markers for background thread"
        );

        // Journal backfill must defer pending_sync segments until after A-1 verification (Finding 1).
        assert!(
            !ws.join("journal/segments-2027-01-01.jsonl").exists(),
            "startup backfill must skip segments that still have a pending_sync marker"
        );

        // Background one-marker seam verifies, removes the marker, and reconciles the journal.
        let (cleared, _rep) = verify_one_pending_sync_marker(ws, "raw", seg);
        assert!(cleared);
        assert!(!marker.exists());
        assert!(
            ws.join("journal/segments-2027-01-01.jsonl").is_file(),
            "A-1 marker completion must backfill/reconcile the segment journal entry"
        );
    }

    #[test]
    fn finding6_concurrent_sync_checkers_do_not_collide_on_sync_view() {
        let tmp = tempfile::tempdir().unwrap();
        let ws = tmp.path();
        init_workspace(ws).unwrap();

        let mut markers = Vec::new();
        for seq in 0..12u64 {
            let seg = format!("2027-01-01T06-30-{:02}Z_1s_66666666_{seq:08}.flac", seq);
            let promoted = ws.join("data/raw").join(&seg);
            let mut enc = FlacEncoder::create(&promoted, 48_000, 1, 16, 1, 48_000, &[]).unwrap();
            enc.write_interleaved(&vec![400i32; 48_000]).unwrap();
            enc.finish().unwrap();
            let marker = ws.join(".buffer/pending_sync/raw").join(&seg);
            fs::write(&marker, b"").unwrap();
            markers.push(("raw".to_string(), seg));
        }

        // Launch 4 concurrent callers against the same workspace (simulating overlapping
        // background checkers across rapid in-process reloads).
        let barrier = Arc::new(std::sync::Barrier::new(4));
        let mut handles = Vec::new();
        for worker in 0..4usize {
            let ws_c = ws.to_path_buf();
            let my_markers: Vec<_> = markers
                .iter()
                .enumerate()
                .filter(|(i, _)| i % 4 == worker)
                .map(|(_, m)| m.clone())
                .collect();
            let b = Arc::clone(&barrier);
            handles.push(thread::spawn(move || {
                b.wait();
                let mut cleared_count = 0usize;
                for (stream, fname) in my_markers {
                    let (cleared, _) = verify_one_pending_sync_marker(&ws_c, &stream, &fname);
                    if cleared {
                        cleared_count += 1;
                    }
                }
                cleared_count
            }));
        }

        let total_cleared: usize = handles.into_iter().map(|h| h.join().unwrap()).sum();
        assert_eq!(
            total_cleared, 12,
            "concurrent pending_sync verification must not collide on .buffer/.sync_view (cleared {total_cleared}/12)"
        );
        assert!(snapshot_pending_sync_markers(ws).is_empty());
    }
}
