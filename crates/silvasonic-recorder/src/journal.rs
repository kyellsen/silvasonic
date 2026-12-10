//! Per-microphone daily UTC segment journal writer and crash-recovery backfill (N-10, B-7).

use crate::contracts::{
    format_segment_stem, format_unix_secs_utc_date, parse_rfc3339_utc_to_unix_ns,
    parse_segment_filename, parse_segment_journal_entry, validate_segment_journal_entry,
    OutputFormatKind, SegmentFileEntry, SegmentFiles, SegmentJournalEntry,
};
use crate::ffi_flac::parse_flac_header;
use crate::sha256::sha256_file;
use crate::verify::probe_wav_strict;
use std::collections::BTreeSet;
use std::fs::{self, OpenOptions};
use std::io::{self, Write};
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

/// Resolve `<workspace>/journal/segments-YYYY-MM-DD.jsonl` from the UTC date of `started_at`.
pub fn journal_file_for_started_at(workspace: &Path, started_at: &str) -> Result<PathBuf, String> {
    let unix_ns = parse_rfc3339_utc_to_unix_ns(started_at).map_err(|e| e.to_string())?;
    let secs = unix_ns.div_euclid(1_000_000_000) as i64;
    let date = format_unix_secs_utc_date(secs);
    Ok(journal_dir(workspace).join(format!("segments-{date}.jsonl")))
}

/// Append one validated segment journal entry as compact JSON + `\n` using `O_APPEND`.
///
/// Per B-7 / N-10, no extra `fsync` is performed per journal line.
pub fn append_journal_entry(
    workspace: &Path,
    entry: &SegmentJournalEntry,
) -> Result<PathBuf, String> {
    validate_segment_journal_entry(entry).map_err(|e| e.to_string())?;
    let path = journal_file_for_started_at(workspace, &entry.started_at)?;
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)
            .map_err(|e| format!("create journal dir {}: {e}", parent.display()))?;
    }

    let mut line =
        serde_json::to_string(entry).map_err(|e| format!("serialize journal entry: {e}"))?;
    line.push('\n');

    let mut file = OpenOptions::new()
        .create(true)
        .append(true)
        .open(&path)
        .map_err(|e| format!("open journal {}: {e}", path.display()))?;
    file.write_all(line.as_bytes())
        .map_err(|e| format!("append journal {}: {e}", path.display()))?;

    Ok(path)
}

/// List all daily `segments-*.jsonl` files in `<workspace>/journal/` in chronological order.
pub fn list_journal_files(workspace: &Path) -> Result<Vec<PathBuf>, String> {
    let dir = journal_dir(workspace);
    let rd = match fs::read_dir(&dir) {
        Ok(rd) => rd,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(e) => return Err(format!("read_dir {}: {e}", dir.display())),
    };
    let mut files = Vec::new();
    for entry in rd.flatten() {
        let p = entry.path();
        if !p.is_file() {
            continue;
        }
        if let Some(name) = p.file_name().and_then(|n| n.to_str()) {
            if name.starts_with("segments-") && name.ends_with(".jsonl") {
                files.push(p);
            }
        }
    }
    files.sort();
    Ok(files)
}

/// Collect all valid `segment` stems currently recorded in the workspace journal.
///
/// Ignores a trailing incomplete line without a terminating `\n` (crash tolerance per B-7).
fn read_existing_journal_segments(workspace: &Path) -> Result<BTreeSet<String>, String> {
    let mut existing = BTreeSet::new();
    for path in list_journal_files(workspace)? {
        let content = fs::read_to_string(&path)
            .map_err(|e| format!("read journal {}: {e}", path.display()))?;
        let ends_with_nl = content.ends_with('\n');
        let lines: Vec<&str> = content.lines().collect();
        let complete_count = if ends_with_nl {
            lines.len()
        } else {
            lines.len().saturating_sub(1)
        };
        for line in &lines[..complete_count] {
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            if let Ok(entry) = parse_segment_journal_entry(trimmed) {
                existing.insert(entry.segment);
            }
        }
    }
    Ok(existing)
}

fn probe_promoted_file(
    path: &Path,
    ext: OutputFormatKind,
) -> Result<(SegmentFileEntry, Option<String>), String> {
    let name = path
        .file_name()
        .and_then(|n| n.to_str())
        .ok_or_else(|| format!("non-UTF-8 filename {}", path.display()))?
        .to_string();
    let meta = fs::metadata(path).map_err(|e| format!("stat {}: {e}", path.display()))?;
    if meta.len() == 0 {
        return Err(format!("empty promoted file {}", path.display()));
    }

    let (sample_rate_hz, channels, frames, started_at_tag) = match ext {
        OutputFormatKind::Flac => {
            let hdr = parse_flac_header(path)
                .ok_or_else(|| format!("invalid FLAC header in {}", path.display()))?;
            if hdr.total_samples == 0 {
                return Err(format!("FLAC file {} has 0 total_samples", path.display()));
            }
            let started_at_tag = hdr
                .tags
                .iter()
                .find(|(k, _)| k.eq_ignore_ascii_case("SILVASONIC_STARTED_AT"))
                .map(|(_, v)| v.clone());
            (
                hdr.sample_rate_hz,
                hdr.channels,
                hdr.total_samples,
                started_at_tag,
            )
        }
        OutputFormatKind::Wav => {
            let probe = probe_wav_strict(path)?;
            (probe.sample_rate_hz, probe.channels, probe.frames, None)
        }
    };

    let sha256 = sha256_file(path).map_err(|e| format!("hash {}: {e}", path.display()))?;
    Ok((
        SegmentFileEntry {
            name,
            sample_rate_hz,
            channels,
            frames,
            size_bytes: meta.len(),
            sha256,
        },
        started_at_tag,
    ))
}

/// Write missing journal lines for promoted segments in `data/raw/` (and paired `data/processed/`)
/// that lack an entry in `<workspace>/journal/segments-YYYY-MM-DD.jsonl` (crash recovery, B-7).
pub fn backfill_missing_journal_entries(workspace: &Path) -> Result<JournalBackfillReport, String> {
    let mut report = JournalBackfillReport::default();
    let mut recorded = read_existing_journal_segments(workspace)?;

    let raw_dir = workspace.join("data/raw");
    let proc_dir = workspace.join("data/processed");
    let rd = match fs::read_dir(&raw_dir) {
        Ok(rd) => rd,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(report),
        Err(e) => return Err(format!("read_dir {}: {e}", raw_dir.display())),
    };

    let mut raw_paths: Vec<PathBuf> = rd
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.is_file())
        .collect();
    raw_paths.sort();

    for raw_path in raw_paths {
        let Some(fname) = raw_path.file_name().and_then(|n| n.to_str()) else {
            continue;
        };
        if fname.starts_with('.') {
            continue;
        }
        let Ok(parsed) = parse_segment_filename(fname) else {
            continue;
        };
        let Ok(stem) = format_segment_stem(&parsed) else {
            continue;
        };
        let Some(ext) = parsed.extension else {
            continue;
        };

        if recorded.contains(&stem) {
            report.skipped_existing += 1;
            continue;
        }

        let (raw_entry, started_at_tag) = match probe_promoted_file(&raw_path, ext) {
            Ok(pair) => pair,
            Err(_) => {
                report.skipped_unreadable += 1;
                continue;
            }
        };

        let proc_path = proc_dir.join(fname);
        let processed = if proc_path.is_file() {
            match probe_promoted_file(&proc_path, ext) {
                Ok((entry, _)) => Some(entry),
                Err(_) => None,
            }
        } else {
            None
        };

        let started_at = match started_at_tag {
            Some(ref tag) if parse_rfc3339_utc_to_unix_ns(tag).is_ok() => tag.clone(),
            _ => parsed.started_at.clone(),
        };

        let entry = SegmentJournalEntry {
            v: 1,
            segment: stem.clone(),
            run_id: parsed.run_id,
            sequence: parsed.sequence,
            started_at,
            clock_synced: parsed.clock_synced,
            frames_lost_before: 0,
            files: SegmentFiles {
                raw: raw_entry,
                processed,
            },
        };

        append_journal_entry(workspace, &entry)?;
        recorded.insert(stem);
        report.added += 1;
    }

    Ok(report)
}

/// Detect audio lost between the end of the previous run's last segment and `new_run_start_ns`.
///
/// Because `contracts/segment-journal` v1 has no inter-run loss field (`frames_lost_before` is
/// explicitly within a run), the Recorder logs this gap as a structured event (`recorder.inter_run_gap`).
pub fn detect_inter_run_gap(
    workspace: &Path,
    new_run_start_ns: i128,
    new_run_id: &str,
) -> Option<InterRunGap> {
    let files = list_journal_files(workspace).ok()?;
    let mut latest: Option<(i128, SegmentJournalEntry)> = None;

    for path in files.into_iter().rev() {
        let Ok(content) = fs::read_to_string(&path) else {
            continue;
        };
        for line in content.lines().rev() {
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            let Ok(entry) = parse_segment_journal_entry(trimmed) else {
                continue;
            };
            if entry.run_id == new_run_id {
                continue;
            }
            let Ok(start_ns) = parse_rfc3339_utc_to_unix_ns(&entry.started_at) else {
                continue;
            };
            let dur_ns = (entry.files.raw.frames as i128 * 1_000_000_000)
                / (entry.files.raw.sample_rate_hz as i128);
            let end_ns = start_ns + dur_ns;
            if latest
                .as_ref()
                .is_none_or(|(best_end, _)| end_ns > *best_end)
            {
                latest = Some((end_ns, entry));
            }
        }
        if latest.is_some() {
            break;
        }
    }

    let (prev_end_ns, prev) = latest?;
    if new_run_start_ns > prev_end_ns {
        let lost_s = (new_run_start_ns - prev_end_ns) as f64 / 1_000_000_000.0;
        Some(InterRunGap {
            previous_run_id: prev.run_id,
            previous_segment: prev.segment,
            lost_s,
        })
    } else {
        None
    }
}
