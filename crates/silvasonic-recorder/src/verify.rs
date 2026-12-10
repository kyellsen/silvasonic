//! Offline verification of promoted audio segments and segment journals (`verify`, N-10, R6).

use crate::contracts::OutputFormatKind;
use serde::{Deserialize, Serialize};
use std::path::PathBuf;

/// Maximum tolerated difference between expected and recorded consecutive segment start times.
///
/// Accounts for `REANCHOR_DRIFT_THRESHOLD_S` (2.0 s) before clock re-anchoring plus 0.5 s for
/// whole-second filename fallback rounding on crash-rescued segments.
pub const TIMELINE_TOLERANCE_S: f64 = 2.5;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct VerifyIssue {
    pub code: String,
    pub path: String,
    pub message: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct VerifyReport {
    pub ok: bool,
    pub expected_format: OutputFormatKind,
    pub timeline_tolerance_s: f64,
    pub files_checked: usize,
    pub journal_entries_checked: usize,
    pub errors: Vec<VerifyIssue>,
}

pub fn verify_paths(_expected_format: OutputFormatKind, _paths: &[PathBuf]) -> VerifyReport {
    VerifyReport {
        ok: false,
        expected_format: _expected_format,
        timeline_tolerance_s: TIMELINE_TOLERANCE_S,
        files_checked: 0,
        journal_entries_checked: 0,
        errors: vec![VerifyIssue {
            code: "not_implemented".to_string(),
            path: String::new(),
            message: "not implemented".to_string(),
        }],
    }
}
