//! Exclusive non-blocking advisory locks (`flock`) for Recorder instances and workspaces (N-8).
//!
//! Moved here from the retired startup sync-check module under Ruling S-1.

use std::fs::{self, File, OpenOptions};
use std::io;
use std::os::fd::AsRawFd;
use std::path::{Path, PathBuf};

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

#[cfg(test)]
mod tests {
    use super::*;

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
}
