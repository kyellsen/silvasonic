//! Per-microphone daily UTC segment journal writer and crash-recovery backfill (N-10, B-7).

use crate::contracts::{
    format_segment_stem, format_unix_secs_utc_date, parse_rfc3339_utc_to_unix_ns,
    parse_segment_filename, parse_segment_journal_entry, validate_segment_journal_entry,
    OutputFormatKind, ParsedSegmentName, SegmentFileEntry, SegmentFiles, SegmentJournalEntry,
};
use crate::ffi_flac::parse_flac_header;
use crate::sha256::sha256_file;
use crate::verify::probe_wav_strict;
use std::collections::{BTreeSet, HashMap};
use std::fs::{self, OpenOptions};
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Mutex, OnceLock};

static JOURNAL_WRITE_LOCK: OnceLock<Mutex<HashMap<PathBuf, u64>>> = OnceLock::new();
static JOURNAL_TMP_SEQ: AtomicU64 = AtomicU64::new(0);

fn journal_lock() -> &'static Mutex<HashMap<PathBuf, u64>> {
    JOURNAL_WRITE_LOCK.get_or_init(|| Mutex::new(HashMap::new()))
}

fn workspace_epoch(epochs: &HashMap<PathBuf, u64>, workspace: &Path) -> u64 {
    epochs.get(workspace).copied().unwrap_or(0)
}

fn bump_workspace_epoch(epochs: &mut HashMap<PathBuf, u64>, workspace: &Path) -> u64 {
    let next = epochs.get(workspace).copied().unwrap_or(0).wrapping_add(1);
    epochs.insert(workspace.to_path_buf(), next);
    next
}

/// Deterministic I/O counters and causal event sequence numbers for journal/audio opens
/// and `WATCHDOG=1` pings (D-1 / Finding 7 test seam).
#[derive(Debug, Default)]
pub struct JournalOpenCounts {
    pub journal_reads: AtomicUsize,
    pub audio_opens: AtomicUsize,
    pub dir_listings: AtomicUsize,
    event_seq: AtomicUsize,
    first_watchdog_ping_seq: AtomicUsize,
    first_journal_read_seq: AtomicUsize,
    first_audio_open_seq: AtomicUsize,
}

impl JournalOpenCounts {
    pub fn reset(&self) {
        self.journal_reads.store(0, Ordering::Relaxed);
        self.audio_opens.store(0, Ordering::Relaxed);
        self.dir_listings.store(0, Ordering::Relaxed);
        self.event_seq.store(0, Ordering::Relaxed);
        self.first_watchdog_ping_seq.store(0, Ordering::Relaxed);
        self.first_journal_read_seq.store(0, Ordering::Relaxed);
        self.first_audio_open_seq.store(0, Ordering::Relaxed);
    }

    pub fn record_watchdog_ping(&self) {
        let seq = self.event_seq.fetch_add(1, Ordering::AcqRel) + 1;
        let _ = self.first_watchdog_ping_seq.compare_exchange(
            0,
            seq,
            Ordering::AcqRel,
            Ordering::Acquire,
        );
    }

    pub fn record_journal_read(&self) {
        let seq = self.event_seq.fetch_add(1, Ordering::AcqRel) + 1;
        let _ = self.first_journal_read_seq.compare_exchange(
            0,
            seq,
            Ordering::AcqRel,
            Ordering::Acquire,
        );
        self.journal_reads.fetch_add(1, Ordering::Relaxed);
    }

    pub fn record_audio_open(&self) {
        let seq = self.event_seq.fetch_add(1, Ordering::AcqRel) + 1;
        let _ =
            self.first_audio_open_seq
                .compare_exchange(0, seq, Ordering::AcqRel, Ordering::Acquire);
        self.audio_opens.fetch_add(1, Ordering::Relaxed);
    }

    pub fn journal_reads(&self) -> usize {
        self.journal_reads.load(Ordering::Relaxed)
    }

    pub fn audio_opens(&self) -> usize {
        self.audio_opens.load(Ordering::Relaxed)
    }

    pub fn dir_listings(&self) -> usize {
        self.dir_listings.load(Ordering::Relaxed)
    }

    pub fn first_watchdog_ping_seq(&self) -> usize {
        self.first_watchdog_ping_seq.load(Ordering::Acquire)
    }

    pub fn first_journal_read_seq(&self) -> usize {
        self.first_journal_read_seq.load(Ordering::Acquire)
    }

    pub fn first_audio_open_seq(&self) -> usize {
        self.first_audio_open_seq.load(Ordering::Acquire)
    }
}

/// Summary returned by [`complete_last_run_journal`] / [`complete_last_run_journal_counted`].
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct JournalCompletionReport {
    pub added: usize,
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
    let _guard = journal_lock().lock().unwrap_or_else(|e| e.into_inner());
    append_journal_entry_unlocked(workspace, entry)
}

/// Ensure an existing journal file is either empty or ends with `\n` before an `O_APPEND` write.
///
/// Must be called under `JOURNAL_WRITE_LOCK`. On healthy files this performs a single O(1)
/// 1-byte read at `EOF - 1`; only when a crash left an unterminated trailing line does it scan
/// backward in 4 KiB chunks to the last `\n` (or offset 0) and truncate the partial tail.
fn trim_unterminated_journal_tail(path: &Path) -> Result<(), String> {
    let mut file = match OpenOptions::new().read(true).write(true).open(path) {
        Ok(f) => f,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(e) => {
            return Err(format!(
                "open journal {} for tail check: {e}",
                path.display()
            ))
        }
    };
    let len = file
        .metadata()
        .map_err(|e| format!("stat journal {}: {e}", path.display()))?
        .len();
    if len == 0 {
        return Ok(());
    }
    file.seek(SeekFrom::Start(len - 1))
        .map_err(|e| format!("seek journal {}: {e}", path.display()))?;
    let mut last = [0u8; 1];
    file.read_exact(&mut last)
        .map_err(|e| format!("read journal {} tail byte: {e}", path.display()))?;
    if last[0] == b'\n' {
        return Ok(());
    }

    let mut pos = len;
    let mut new_len = 0u64;
    let mut buf = [0u8; 4096];
    while pos > 0 {
        let chunk_len = (pos as usize).min(buf.len());
        pos -= chunk_len as u64;
        file.seek(SeekFrom::Start(pos))
            .map_err(|e| format!("seek journal {}: {e}", path.display()))?;
        file.read_exact(&mut buf[..chunk_len])
            .map_err(|e| format!("read journal {} tail chunk: {e}", path.display()))?;
        if let Some(rel) = buf[..chunk_len].iter().rposition(|&b| b == b'\n') {
            new_len = pos + (rel as u64) + 1;
            break;
        }
    }
    file.set_len(new_len)
        .map_err(|e| format!("truncate unterminated journal tail {}: {e}", path.display()))?;
    Ok(())
}

fn append_journal_entry_unlocked(
    workspace: &Path,
    entry: &SegmentJournalEntry,
) -> Result<PathBuf, String> {
    validate_segment_journal_entry(entry).map_err(|e| e.to_string())?;
    let path = journal_file_for_started_at(workspace, &entry.started_at)?;
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)
            .map_err(|e| format!("create journal dir {}: {e}", parent.display()))?;
    }

    trim_unterminated_journal_tail(&path)?;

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

/// Return true if either `raw` or `processed` still carries an unverified `pending_sync` marker
/// for `filename` (checked by direct `stat`, without listing directories).
fn has_pending_sync_marker(workspace: &Path, filename: &str) -> bool {
    workspace
        .join(".buffer/pending_sync/raw")
        .join(filename)
        .is_file()
        || workspace
            .join(".buffer/pending_sync/processed")
            .join(filename)
            .is_file()
}

/// Return complete newline-terminated lines from a journal file, ignoring any trailing
/// incomplete line without `\n` (crash tolerance per B-7).
fn complete_journal_lines(content: &str) -> Vec<&str> {
    let ends_with_nl = content.ends_with('\n');
    let lines: Vec<&str> = content.lines().collect();
    let complete_count = if ends_with_nl {
        lines.len()
    } else {
        lines.len().saturating_sub(1)
    };
    lines[..complete_count].to_vec()
}

fn atomic_rewrite_journal_file(path: &Path, lines: &[String]) -> Result<(), String> {
    let parent = path
        .parent()
        .ok_or_else(|| format!("invalid journal path {}", path.display()))?;
    let fname = path
        .file_name()
        .and_then(|n| n.to_str())
        .ok_or_else(|| format!("non-UTF-8 journal filename {}", path.display()))?;
    let seq = JOURNAL_TMP_SEQ.fetch_add(1, Ordering::Relaxed);
    let tmp = parent.join(format!(".{fname}.{}.{seq}.tmp", std::process::id()));

    let mut body = String::new();
    for line in lines {
        body.push_str(line);
        body.push('\n');
    }
    if let Err(e) = fs::write(&tmp, body.as_bytes()) {
        let _ = fs::remove_file(&tmp);
        return Err(format!("write temp journal {}: {e}", tmp.display()));
    }
    if let Err(e) = fs::rename(&tmp, path) {
        let _ = fs::remove_file(&tmp);
        return Err(format!(
            "rename temp journal {} -> {}: {e}",
            tmp.display(),
            path.display()
        ));
    }
    Ok(())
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

fn choose_started_at_matching_stem(started_at_tag: Option<&str>, stem_started_at: &str) -> String {
    if let (Some(tag), Ok(stem_ns)) = (
        started_at_tag,
        parse_rfc3339_utc_to_unix_ns(stem_started_at),
    ) {
        if let Ok(tag_ns) = parse_rfc3339_utc_to_unix_ns(tag) {
            if tag_ns.div_euclid(1_000_000_000) == stem_ns.div_euclid(1_000_000_000) {
                return tag.to_string();
            }
        }
    }
    stem_started_at.to_string()
}

fn probe_promoted_file_counted(
    path: &Path,
    ext: OutputFormatKind,
    counts: Option<&JournalOpenCounts>,
) -> Result<(SegmentFileEntry, Option<String>), String> {
    if let Some(c) = counts {
        c.record_audio_open();
    }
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

/// Read all valid complete segment stems currently recorded in the single daily journal file
/// `jpath`. Must be called under `JOURNAL_WRITE_LOCK`.
fn read_daily_journal_segments(
    jpath: &Path,
    counts: Option<&JournalOpenCounts>,
) -> Result<BTreeSet<String>, String> {
    let mut stems = BTreeSet::new();
    if !jpath.is_file() {
        return Ok(stems);
    }
    if let Some(c) = counts {
        c.record_journal_read();
    }
    let content =
        fs::read_to_string(jpath).map_err(|e| format!("read journal {}: {e}", jpath.display()))?;
    for line in complete_journal_lines(&content) {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        if let Ok(existing) = parse_segment_journal_entry(trimmed) {
            stems.insert(existing.segment);
        }
    }
    Ok(stems)
}

type PriorRunTail = (String, u64, OutputFormatKind);

/// Scan a single daily journal file from the bottom up for the last valid complete line whose
/// `run_id` differs from `exclude_run_id`.
fn scan_last_prior_run(
    jpath: &Path,
    exclude_run_id: Option<&str>,
    counts: Option<&JournalOpenCounts>,
) -> Result<Option<PriorRunTail>, String> {
    if let Some(c) = counts {
        c.record_journal_read();
    }
    let content =
        fs::read_to_string(jpath).map_err(|e| format!("read journal {}: {e}", jpath.display()))?;
    for line in complete_journal_lines(&content).into_iter().rev() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let Ok(entry) = parse_segment_journal_entry(trimmed) else {
            continue;
        };
        if exclude_run_id == Some(entry.run_id.as_str()) {
            continue;
        }
        if let Some(last_ext) = parse_segment_filename(&entry.files.raw.name)
            .ok()
            .and_then(|p| p.extension)
        {
            return Ok(Some((entry.run_id, entry.sequence, last_ext)));
        }
    }
    Ok(None)
}

/// Complete missing segment journal lines for **one run only**: the run named by the journal's
/// last valid complete line (D-1).
///
/// Convenience wrapper around [`complete_last_run_journal_counted`] with no exclusion filter,
/// stop flag, or open-count seam.
pub fn complete_last_run_journal(workspace: &Path) -> Result<JournalCompletionReport, String> {
    complete_last_run_journal_counted(workspace, None, None, None)
}

/// Complete missing segment journal lines for **one run only**: the run named by the last valid
/// complete line of the newest daily journal file (D-1).
///
/// Bound (D-1):
/// - Lists `journal/` at most once and opens the newest `segments-*.jsonl` file (plus at most
///   the single immediately preceding daily file if the newest file holds no complete prior-run
///   line, e.g. after a UTC midnight rollover or a crash mid-write of its first line). Never reads
///   older daily journal files. If no journal exists yet or neither file has a valid prior-run
///   line, returns immediately without listing `data/raw/`.
/// - Performs at most one listing of `data/raw/` and compares filenames purely in memory; opens
///   and hashes **only** the matching candidates (`run_id == last_run_id` and
///   `sequence > last_sequence`, matching the last line's format and not awaiting `pending_sync`),
///   plus their paired `data/processed/` file if present.
/// - Never opens files of another run, sequences `<= last_sequence`, or files in a workspace that
///   has no journal yet.
pub fn complete_last_run_journal_counted(
    workspace: &Path,
    exclude_run_id: Option<&str>,
    stop: Option<&AtomicBool>,
    counts: Option<&JournalOpenCounts>,
) -> Result<JournalCompletionReport, String> {
    let mut report = JournalCompletionReport::default();

    // Step 1: Read the newest daily journal file (and at most the single immediately preceding
    // file if the newest file holds no complete prior-run line) to find the last prior run.
    let (mut last_seen_epoch, last_prior) = {
        let epochs = journal_lock().lock().unwrap_or_else(|e| e.into_inner());
        let epoch = workspace_epoch(&epochs, workspace);
        if let Some(c) = counts {
            c.dir_listings.fetch_add(1, Ordering::Relaxed);
        }
        let journal_files = list_journal_files(workspace)?;
        let Some(newest_journal) = journal_files.last() else {
            return Ok(report);
        };
        let mut found = scan_last_prior_run(newest_journal, exclude_run_id, counts)?;
        if found.is_none() && journal_files.len() >= 2 {
            let prev_journal = &journal_files[journal_files.len() - 2];
            found = scan_last_prior_run(prev_journal, exclude_run_id, counts)?;
        }
        (epoch, found)
    };

    let Some((last_run_id, last_sequence, last_ext)) = last_prior else {
        return Ok(report);
    };

    // Step 2: List `data/raw/` ONCE and compare filenames in memory only.
    let raw_dir = workspace.join("data/raw");
    let proc_dir = workspace.join("data/processed");
    if let Some(c) = counts {
        c.dir_listings.fetch_add(1, Ordering::Relaxed);
    }
    let rd = match fs::read_dir(&raw_dir) {
        Ok(rd) => rd,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(report),
        Err(e) => return Err(format!("read_dir {}: {e}", raw_dir.display())),
    };

    type Candidate = (u64, String, PathBuf, ParsedSegmentName, String);
    let mut candidates: Vec<Candidate> = Vec::new();
    let mut seen_stems: BTreeSet<String> = BTreeSet::new();

    for entry in rd.flatten() {
        let Some(fname) = entry.file_name().to_str().map(str::to_string) else {
            continue;
        };
        if fname.starts_with('.') {
            continue;
        }
        let Ok(parsed) = parse_segment_filename(&fname) else {
            continue;
        };
        if parsed.run_id != last_run_id
            || parsed.sequence <= last_sequence
            || parsed.extension != Some(last_ext)
        {
            continue;
        }
        let Ok(stem) = format_segment_stem(&parsed) else {
            continue;
        };
        if !seen_stems.insert(stem.clone()) {
            continue;
        }
        let path = entry.path();
        if !path.is_file() {
            continue;
        }
        if has_pending_sync_marker(workspace, &fname) {
            continue;
        }
        candidates.push((parsed.sequence, fname, path, parsed, stem));
    }

    candidates.sort_by_key(|(seq, _, _, _, _)| *seq);

    // Step 3: Open, probe, and hash ONLY the matching candidates (never holding `journal_lock`
    // while hashing so live segment promotion is never blocked). If a concurrent
    // `reconcile_journal_for_segment` mutated a journal file since Step 1, cache the affected
    // daily file's stems under `journal_lock` to guarantee zero duplicate lines (Finding 1).
    let mut external_mutation_seen = false;
    let mut known_by_file: HashMap<PathBuf, BTreeSet<String>> = HashMap::new();
    for (_, fname, raw_path, parsed, stem) in candidates {
        if stop.is_some_and(|s| s.load(Ordering::Acquire)) {
            break;
        }

        let (raw_entry, started_at_tag) =
            match probe_promoted_file_counted(&raw_path, last_ext, counts) {
                Ok(pair) => pair,
                Err(_) => {
                    report.skipped_unreadable += 1;
                    continue;
                }
            };

        let proc_path = proc_dir.join(&fname);
        let processed = if proc_path.is_file() {
            match probe_promoted_file_counted(&proc_path, last_ext, counts) {
                Ok((entry, _)) => Some(entry),
                Err(_) => None,
            }
        } else {
            None
        };

        let started_at =
            choose_started_at_matching_stem(started_at_tag.as_deref(), &parsed.started_at);

        let entry = SegmentJournalEntry {
            v: 1,
            segment: stem,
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

        let appended = {
            let mut epochs = journal_lock().lock().unwrap_or_else(|e| e.into_inner());
            let cur_epoch = workspace_epoch(&epochs, workspace);
            if cur_epoch != last_seen_epoch {
                external_mutation_seen = true;
                known_by_file.clear();
                last_seen_epoch = cur_epoch;
            }
            let jpath = journal_file_for_started_at(workspace, &entry.started_at)?;
            let already_present = if external_mutation_seen {
                if !known_by_file.contains_key(&jpath) {
                    let stems = read_daily_journal_segments(&jpath, counts)?;
                    known_by_file.insert(jpath.clone(), stems);
                }
                known_by_file
                    .get(&jpath)
                    .is_some_and(|s| s.contains(&entry.segment))
            } else {
                false
            };
            if already_present {
                false
            } else {
                append_journal_entry_unlocked(workspace, &entry)?;
                if let Some(stems) = known_by_file.get_mut(&jpath) {
                    stems.insert(entry.segment.clone());
                }
                last_seen_epoch = bump_workspace_epoch(&mut epochs, workspace);
                true
            }
        };
        if appended {
            report.added += 1;
        }
    }

    Ok(report)
}

/// Reconcile the segment journal entry for `filename` after the A-1 background pending-sync
/// checker finishes verifying, repairing in place, or quarantining the segment.
///
/// Opens at most the single daily journal file for `filename`'s UTC date (never scanning all
/// daily journal files, D-1).
pub fn reconcile_journal_for_segment(workspace: &Path, filename: &str) -> Result<(), String> {
    let mut epochs = journal_lock().lock().unwrap_or_else(|e| e.into_inner());
    let Ok(parsed) = parse_segment_filename(filename) else {
        return Ok(());
    };
    let Ok(stem) = format_segment_stem(&parsed) else {
        return Ok(());
    };
    let Some(ext) = parsed.extension else {
        return Ok(());
    };

    // Wait until both streams for this segment have finished pending-sync verification.
    if has_pending_sync_marker(workspace, filename) {
        return Ok(());
    }

    let raw_path = workspace.join("data/raw").join(filename);
    let proc_path = workspace.join("data/processed").join(filename);

    let desired_files_and_ts = if raw_path.is_file() {
        let (raw_entry, started_at_tag) = probe_promoted_file_counted(&raw_path, ext, None)?;
        let processed = if proc_path.is_file() {
            probe_promoted_file_counted(&proc_path, ext, None)
                .ok()
                .map(|(e, _)| e)
        } else {
            None
        };
        let started_at =
            choose_started_at_matching_stem(started_at_tag.as_deref(), &parsed.started_at);
        Some((
            SegmentFiles {
                raw: raw_entry,
                processed,
            },
            started_at,
        ))
    } else {
        None
    };

    // Open ONLY the single daily journal file matching `parsed.started_at`'s UTC date.
    let jpath = journal_file_for_started_at(workspace, &parsed.started_at)?;
    let mut found_existing = false;
    if jpath.is_file() {
        let content = fs::read_to_string(&jpath)
            .map_err(|e| format!("read journal {}: {e}", jpath.display()))?;
        let mut out_lines: Vec<String> = Vec::new();
        // Drop any unterminated truncated crash tail (Finding 4 / B-7) instead of cementing it.
        let mut modified = !content.is_empty() && !content.ends_with('\n');

        for raw_line in complete_journal_lines(&content) {
            let trimmed = raw_line.trim();
            if trimmed.is_empty() {
                continue;
            }
            if let Ok(existing) = parse_segment_journal_entry(trimmed) {
                if existing.segment == stem {
                    found_existing = true;
                    match &desired_files_and_ts {
                        Some((new_files, new_started_at)) => {
                            if &existing.files == new_files {
                                out_lines.push(trimmed.to_string());
                            } else {
                                let updated = SegmentJournalEntry {
                                    v: 1,
                                    segment: existing.segment,
                                    run_id: existing.run_id,
                                    sequence: existing.sequence,
                                    started_at: choose_started_at_matching_stem(
                                        Some(&existing.started_at),
                                        new_started_at,
                                    ),
                                    clock_synced: existing.clock_synced,
                                    frames_lost_before: existing.frames_lost_before,
                                    files: new_files.clone(),
                                };
                                validate_segment_journal_entry(&updated)
                                    .map_err(|e| e.to_string())?;
                                out_lines.push(serde_json::to_string(&updated).map_err(|e| {
                                    format!("serialize reconciled journal entry: {e}")
                                })?);
                                modified = true;
                            }
                        }
                        None => {
                            // Unrepairable file moved to data/recovered/ or deleted: drop stale line.
                            modified = true;
                        }
                    }
                    continue;
                }
            }
            out_lines.push(trimmed.to_string());
        }

        if modified {
            atomic_rewrite_journal_file(&jpath, &out_lines)?;
            bump_workspace_epoch(&mut epochs, workspace);
        }
    }

    if !found_existing {
        if let Some((files, started_at)) = desired_files_and_ts {
            let entry = SegmentJournalEntry {
                v: 1,
                segment: stem,
                run_id: parsed.run_id,
                sequence: parsed.sequence,
                started_at,
                clock_synced: parsed.clock_synced,
                frames_lost_before: 0,
                files,
            };
            append_journal_entry_unlocked(workspace, &entry)?;
            bump_workspace_epoch(&mut epochs, workspace);
        }
    }

    Ok(())
}

/// Detect audio lost between the end of the previous run's last segment and `new_run_start_ns`.
///
/// Bound (D-1): lists `journal/` once, reads the newest daily `segments-*.jsonl` file from the
/// bottom up (plus at most the single immediately preceding daily file if the newest holds no
/// complete line from another run), and stops at the first valid complete line belonging to
/// another run (`entry.run_id != new_run_id`). Never reads older daily journal files.
pub fn detect_inter_run_gap(
    workspace: &Path,
    new_run_start_ns: i128,
    new_run_id: &str,
) -> Option<InterRunGap> {
    detect_inter_run_gap_counted(workspace, new_run_start_ns, new_run_id, None)
}

fn scan_last_prior_entry(
    jpath: &Path,
    new_run_id: &str,
    counts: Option<&JournalOpenCounts>,
) -> Option<(i128, SegmentJournalEntry)> {
    if let Some(c) = counts {
        c.record_journal_read();
    }
    let content = fs::read_to_string(jpath).ok()?;
    for line in complete_journal_lines(&content).into_iter().rev() {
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
        return Some((start_ns + dur_ns, entry));
    }
    None
}

/// Like [`detect_inter_run_gap`], recording journal directory listings and opens through
/// `counts` when supplied (D-1 test seam).
pub fn detect_inter_run_gap_counted(
    workspace: &Path,
    new_run_start_ns: i128,
    new_run_id: &str,
    counts: Option<&JournalOpenCounts>,
) -> Option<InterRunGap> {
    if let Some(c) = counts {
        c.dir_listings.fetch_add(1, Ordering::Relaxed);
    }
    let files = list_journal_files(workspace).ok()?;
    let newest = files.last()?;

    let mut prev_found = scan_last_prior_entry(newest, new_run_id, counts);
    if prev_found.is_none() && files.len() >= 2 {
        let prev_journal = &files[files.len() - 2];
        prev_found = scan_last_prior_entry(prev_journal, new_run_id, counts);
    }

    let (prev_end_ns, prev) = prev_found?;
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
