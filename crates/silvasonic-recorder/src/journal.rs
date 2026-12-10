//! Per-microphone daily UTC segment journal writer and crash-recovery backfill (N-10, B-7).

use crate::contracts::SegmentJournalEntry;
use std::path::{Path, PathBuf};

/// Summary returned by [`backfill_missing_journal_entries`].
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct JournalBackfillReport {
    pub added: usize,
    pub skipped_existing: usize,
    pub skipped_unreadable: usize,
}

/// Information about a detected gap between the previous run's last segment and a new run's start.
#[derive(Debug, Clone, PartialEq)]
pub struct InterRunGap {
    pub previous_run_id: String,
    pub previous_segment: String,
    pub lost_s: f64,
}

pub fn journal_dir(workspace: &Path) -> PathBuf {
    workspace.join("journal")
}

pub fn journal_file_for_started_at(
    _workspace: &Path,
    _started_at: &str,
) -> Result<PathBuf, String> {
    Err("not implemented".to_string())
}

pub fn append_journal_entry(
    _workspace: &Path,
    _entry: &SegmentJournalEntry,
) -> Result<PathBuf, String> {
    Err("not implemented".to_string())
}

pub fn backfill_missing_journal_entries(
    _workspace: &Path,
) -> Result<JournalBackfillReport, String> {
    Err("not implemented".to_string())
}

pub fn detect_inter_run_gap(
    _workspace: &Path,
    _new_run_start_ns: i128,
    _new_run_id: &str,
) -> Option<InterRunGap> {
    None
}
