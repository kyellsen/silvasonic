//! Per-microphone daily UTC segment journal writer and crash-recovery backfill (N-10, B-7).

use crate::contracts::{
    format_segment_stem, format_unix_secs_utc_date, parse_rfc3339_utc_to_unix_ns,
    parse_segment_filename, parse_segment_journal_entry, validate_segment_journal_entry,
    OutputFormatKind, ParsedSegmentName, SegmentFileEntry, SegmentFiles, SegmentJournalEntry,
};
use crate::durable::ActiveRunSet;
use crate::ffi_flac::parse_flac_header;
use crate::sha256::sha256_file;
use crate::verify::probe_wav_strict;
use std::borrow::Cow;
use std::collections::{BTreeSet, HashMap, HashSet};
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufRead, BufReader, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, OnceLock};

static JOURNAL_WRITE_LOCKS: OnceLock<Mutex<HashMap<PathBuf, Arc<Mutex<()>>>>> = OnceLock::new();

fn journal_lock_for(workspace: &Path) -> Arc<Mutex<()>> {
    let map_mutex = JOURNAL_WRITE_LOCKS.get_or_init(|| Mutex::new(HashMap::new()));
    let mut map = map_mutex.lock().unwrap_or_else(|e| e.into_inner());
    Arc::clone(
        map.entry(workspace.to_path_buf())
            .or_insert_with(|| Arc::new(Mutex::new(()))),
    )
}

/// Deterministic I/O counters and causal event sequence numbers for journal/audio opens
/// and `WATCHDOG=1` pings (D-1 / Finding 7 test seam).
#[derive(Debug, Default)]
pub struct JournalOpenCounts {
    pub journal_reads: AtomicUsize,
    pub audio_opens: AtomicUsize,
    pub dir_listings: AtomicUsize,
    pub watchdog_pings: AtomicUsize,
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
        self.watchdog_pings.store(0, Ordering::Relaxed);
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
        self.watchdog_pings.fetch_add(1, Ordering::Relaxed);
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

    pub fn watchdog_pings(&self) -> usize {
        self.watchdog_pings.load(Ordering::Relaxed)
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
    let ws_lock = journal_lock_for(workspace);
    let _guard = ws_lock.lock().unwrap_or_else(|e| e.into_inner());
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

const JOURNAL_STREAM_BUF_BYTES: usize = 64 * 1024;
const MAX_JOURNAL_LINE_BYTES: usize = 1024 * 1024;
const JOURNAL_STOP_CHECK_STRIDE: usize = 1024;

/// Compact sorted set of coalesced inclusive sequence ranges `[start, end]`.
///
/// Stores a contiguous day of 8,640 segments (or a 30-day run of 259,200 segments) in a single
/// `(u64, u64)` interval (16 bytes) instead of heap-allocated per-segment stem strings (M3).
#[derive(Debug, Default, PartialEq, Eq)]
struct SeqRangeSet {
    ranges: Vec<(u64, u64)>,
}

impl SeqRangeSet {
    fn insert(&mut self, seq: u64) {
        if let Some((start, end)) = self.ranges.last_mut() {
            if seq > *end {
                if seq == end.saturating_add(1) {
                    *end = seq;
                } else {
                    self.ranges.push((seq, seq));
                }
                return;
            }
            if seq >= *start {
                return;
            }
        } else {
            self.ranges.push((seq, seq));
            return;
        }

        let idx = self.ranges.partition_point(|&(s, _)| s <= seq);
        if idx > 0 && seq <= self.ranges[idx - 1].1 {
            return;
        }
        let merge_left = idx > 0 && self.ranges[idx - 1].1.saturating_add(1) == seq;
        let merge_right = idx < self.ranges.len() && seq.saturating_add(1) == self.ranges[idx].0;
        match (merge_left, merge_right) {
            (true, true) => {
                self.ranges[idx - 1].1 = self.ranges[idx].1;
                self.ranges.remove(idx);
            }
            (true, false) => {
                self.ranges[idx - 1].1 = seq;
            }
            (false, true) => {
                self.ranges[idx].0 = seq;
            }
            (false, false) => {
                self.ranges.insert(idx, (seq, seq));
            }
        }
    }

    fn contains(&self, seq: u64) -> bool {
        self.ranges
            .binary_search_by(|&(start, end)| {
                if seq < start {
                    std::cmp::Ordering::Greater
                } else if seq > end {
                    std::cmp::Ordering::Less
                } else {
                    std::cmp::Ordering::Equal
                }
            })
            .is_ok()
    }
}

/// Scan complete newline-terminated lines of `file` from `EOF` backward in fixed 64 KiB chunks,
/// discarding any unterminated trailing fragment (crash tolerance per B-7) and stopping on the
/// first line for which `on_line` returns `Some(T)` (M3).
fn scan_journal_tail_from_eof<T, F>(
    file: &mut File,
    jpath: &Path,
    stop: Option<&AtomicBool>,
    mut on_line: F,
) -> Result<Option<T>, String>
where
    F: FnMut(&str) -> Option<T>,
{
    let len = file
        .metadata()
        .map_err(|e| format!("stat journal {}: {e}", jpath.display()))?
        .len();
    if len == 0 {
        return Ok(None);
    }

    let mut pos = len;
    let mut buf = vec![0u8; JOURNAL_STREAM_BUF_BYTES];
    let mut tail_carry: Vec<u8> = Vec::new();
    let mut first_chunk = true;
    let mut dropping_partial = false;
    let mut dropping_oversize = false;

    while pos > 0 {
        if stop.is_some_and(|s| s.load(Ordering::Acquire)) {
            return Ok(None);
        }
        let chunk_len = (pos as usize).min(buf.len());
        pos -= chunk_len as u64;
        file.seek(SeekFrom::Start(pos))
            .map_err(|e| format!("seek journal {}: {e}", jpath.display()))?;
        file.read_exact(&mut buf[..chunk_len])
            .map_err(|e| format!("read journal {}: {e}", jpath.display()))?;

        let slice = &buf[..chunk_len];
        let mut end = chunk_len;
        if first_chunk {
            first_chunk = false;
            if slice[chunk_len - 1] == b'\n' {
                end = chunk_len - 1;
            } else {
                dropping_partial = true;
            }
        }

        while let Some(nl_idx) = slice[..end].iter().rposition(|&b| b == b'\n') {
            if dropping_partial || dropping_oversize {
                dropping_partial = false;
                dropping_oversize = false;
                tail_carry.clear();
            } else {
                let seg = &slice[nl_idx + 1..end];
                let line_bytes: Cow<'_, [u8]> = if tail_carry.is_empty() {
                    Cow::Borrowed(seg)
                } else if seg.len() + tail_carry.len() > MAX_JOURNAL_LINE_BYTES {
                    tail_carry.clear();
                    end = nl_idx;
                    continue;
                } else {
                    let mut full = Vec::with_capacity(seg.len() + tail_carry.len());
                    full.extend_from_slice(seg);
                    full.extend_from_slice(&tail_carry);
                    tail_carry.clear();
                    Cow::Owned(full)
                };
                if let Ok(line_str) = std::str::from_utf8(&line_bytes) {
                    let trimmed = line_str.trim();
                    if !trimmed.is_empty() {
                        if let Some(found) = on_line(trimmed) {
                            return Ok(Some(found));
                        }
                    }
                }
            }
            end = nl_idx;
        }

        if dropping_partial || dropping_oversize {
            tail_carry.clear();
        } else if end > 0 {
            if end + tail_carry.len() > MAX_JOURNAL_LINE_BYTES {
                dropping_oversize = true;
                tail_carry.clear();
            } else if tail_carry.is_empty() {
                tail_carry.extend_from_slice(&slice[..end]);
            } else {
                let mut combined = Vec::with_capacity(end + tail_carry.len());
                combined.extend_from_slice(&slice[..end]);
                combined.extend_from_slice(&tail_carry);
                tail_carry = combined;
            }
        }
    }

    if !dropping_partial && !dropping_oversize && !tail_carry.is_empty() {
        if let Ok(line_str) = std::str::from_utf8(&tail_carry) {
            let trimmed = line_str.trim();
            if !trimmed.is_empty() {
                if let Some(found) = on_line(trimmed) {
                    return Ok(Some(found));
                }
            }
        }
    }

    Ok(None)
}

/// Read one `\n`-terminated line from `reader` into `buf` with a hard byte cap so a corrupted
/// newline-less file can never cause unbounded memory growth. Returns `Ok(None)` at EOF,
/// `Ok(Some(true))` for a complete newline-terminated line within the cap, and `Ok(Some(false))`
/// for an unterminated EOF tail or oversized line to be ignored.
fn read_bounded_journal_line<R: BufRead>(
    reader: &mut R,
    buf: &mut Vec<u8>,
) -> io::Result<Option<bool>> {
    buf.clear();
    let mut saw_any = false;
    let mut oversize = false;
    loop {
        let avail = reader.fill_buf()?;
        if avail.is_empty() {
            return Ok(if saw_any { Some(false) } else { None });
        }
        saw_any = true;
        if let Some(nl_pos) = avail.iter().position(|&b| b == b'\n') {
            if !oversize {
                if buf.len() + nl_pos <= MAX_JOURNAL_LINE_BYTES {
                    buf.extend_from_slice(&avail[..nl_pos]);
                } else {
                    oversize = true;
                    buf.clear();
                }
            }
            reader.consume(nl_pos + 1);
            return Ok(Some(!oversize));
        }
        let n = avail.len();
        if !oversize {
            if buf.len() + n <= MAX_JOURNAL_LINE_BYTES {
                buf.extend_from_slice(avail);
            } else {
                oversize = true;
                buf.clear();
            }
        }
        reader.consume(n);
    }
}

#[derive(serde::Deserialize)]
struct JournalLineSummary<'a> {
    v: u32,
    #[serde(borrow)]
    run_id: Cow<'a, str>,
    sequence: u64,
    #[serde(borrow)]
    segment: Cow<'a, str>,
    #[serde(borrow)]
    files: JournalFilesSummary<'a>,
}

#[derive(serde::Deserialize)]
struct JournalFilesSummary<'a> {
    #[serde(borrow)]
    raw: JournalRawFileSummary<'a>,
}

#[derive(serde::Deserialize)]
struct JournalRawFileSummary<'a> {
    #[serde(borrow)]
    name: Cow<'a, str>,
    sample_rate_hz: u32,
    frames: u64,
    #[serde(borrow)]
    sha256: Cow<'a, str>,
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

type PriorRunTail = (String, OutputFormatKind);

fn journal_date_from_path(jpath: &Path) -> Option<String> {
    let fname = jpath.file_name()?.to_str()?;
    let date = fname.strip_prefix("segments-")?.strip_suffix(".jsonl")?;
    if date.len() == 10 {
        Some(date.to_string())
    } else {
        None
    }
}

fn is_run_excluded(
    run_id: &str,
    exclude_run_id: Option<&str>,
    active_runs: Option<&ActiveRunSet>,
) -> bool {
    exclude_run_id == Some(run_id) || active_runs.is_some_and(|set| set.contains(run_id))
}

/// Open a single daily journal file once and scan from `EOF` backward in fixed 64 KiB chunks
/// for the last valid complete entry whose `run_id` is neither `exclude_run_id` nor active in
/// `active_runs` (M3). Returns the open `File` alongside the match so Step 2 can rewind and
/// stream it without opening a second file descriptor or inflating `JournalOpenCounts`.
fn read_journal_tail_for_prior_run(
    jpath: &Path,
    exclude_run_id: Option<&str>,
    active_runs: Option<&ActiveRunSet>,
    stop: Option<&AtomicBool>,
    counts: Option<&JournalOpenCounts>,
) -> Result<(File, Option<PriorRunTail>), String> {
    if let Some(c) = counts {
        c.record_journal_read();
    }
    let mut file =
        File::open(jpath).map_err(|e| format!("open journal {}: {e}", jpath.display()))?;
    let found = scan_journal_tail_from_eof(&mut file, jpath, stop, |trimmed| {
        let entry = parse_segment_journal_entry(trimmed).ok()?;
        if is_run_excluded(&entry.run_id, exclude_run_id, active_runs) {
            return None;
        }
        let last_ext = parse_segment_filename(&entry.files.raw.name)
            .ok()
            .and_then(|p| p.extension)?;
        Some((entry.run_id, last_ext))
    })?;
    Ok((file, found))
}

fn format_key(ext: OutputFormatKind) -> u8 {
    match ext {
        OutputFormatKind::Flac => 0,
        OutputFormatKind::Wav => 1,
    }
}

/// Stream one daily journal file forward in bounded 64 KiB chunks, recording every valid
/// complete sequence belonging to `target_runs` into compact [`SeqRangeSet`]s (M3).
fn stream_journal_known_sequences(
    mut file: File,
    jpath: &Path,
    date: &str,
    target_runs: &[(String, OutputFormatKind)],
    stop: Option<&AtomicBool>,
    known_by_date_run: &mut HashMap<(String, String, u8), SeqRangeSet>,
) -> Result<(), String> {
    file.seek(SeekFrom::Start(0))
        .map_err(|e| format!("seek journal {}: {e}", jpath.display()))?;
    let mut reader = BufReader::with_capacity(JOURNAL_STREAM_BUF_BYTES, file);
    let mut line_buf = Vec::with_capacity(1024);
    let mut lines_seen: usize = 0;

    while let Some(complete) = read_bounded_journal_line(&mut reader, &mut line_buf)
        .map_err(|e| format!("read journal {}: {e}", jpath.display()))?
    {
        lines_seen += 1;
        if lines_seen % JOURNAL_STOP_CHECK_STRIDE == 0
            && stop.is_some_and(|s| s.load(Ordering::Acquire))
        {
            break;
        }
        if !complete || line_buf.is_empty() {
            continue;
        }
        let Ok(line_str) = std::str::from_utf8(&line_buf) else {
            continue;
        };
        let trimmed = line_str.trim();
        if trimmed.is_empty()
            || !target_runs
                .iter()
                .any(|(run_id, _)| trimmed.contains(run_id.as_str()))
        {
            continue;
        }
        let Ok(summary) = serde_json::from_str::<JournalLineSummary<'_>>(trimmed) else {
            continue;
        };
        if summary.v != 1
            || summary.segment.is_empty()
            || summary.files.raw.sample_rate_hz == 0
            || summary.files.raw.frames == 0
            || summary.files.raw.sha256.len() != 64
        {
            continue;
        }
        let Ok(parsed_raw) = parse_segment_filename(&summary.files.raw.name) else {
            continue;
        };
        let Some(ext) = parsed_raw.extension else {
            continue;
        };
        if parsed_raw.run_id != summary.run_id || parsed_raw.sequence != summary.sequence {
            continue;
        }
        if !target_runs
            .iter()
            .any(|(r, e)| r == summary.run_id.as_ref() && *e == ext)
        {
            continue;
        }
        known_by_date_run
            .entry((
                date.to_string(),
                summary.run_id.into_owned(),
                format_key(ext),
            ))
            .or_default()
            .insert(summary.sequence);
    }

    Ok(())
}

/// Complete missing segment journal lines for **one run only**: the run named by the journal's
/// last valid complete line (D-1, R5).
///
/// Convenience wrapper around [`complete_last_run_journal_counted`] with no exclusion filter,
/// stop flag, or open-count seam.
pub fn complete_last_run_journal(workspace: &Path) -> Result<JournalCompletionReport, String> {
    complete_last_run_journal_counted(workspace, None, None, None)
}

/// Complete missing segment journal lines for **one run only**: the run named by the last valid
/// complete line of the newest daily journal file (D-1, R5).
///
/// Bound (D-1, R5):
/// - Lists `journal/` at most once and opens the newest `segments-*.jsonl` file (plus at most
///   the single immediately preceding daily file if the newest file holds no complete prior-run
///   line, e.g. after a UTC midnight rollover or a crash mid-write of its first line). If no
///   journal exists yet or neither file has a valid prior-run line, returns immediately without
///   listing `data/raw/`.
/// - Performs at most one listing of `data/raw/` and compares filenames purely in memory; opens
///   and hashes **only** promoted files of `last_run_id` matching the last line's format whose
///   stem is not already present in that UTC day's journal (covering both trailing post-crash
///   segments and middle holes left by a failed `fsync` that was rescued on restart, R5), plus
///   their paired `data/processed/` file if present.
/// - Never opens files of another run, already-journaled segments of `last_run_id`, or files in
///   a workspace that has no journal yet.
pub fn complete_last_run_journal_counted(
    workspace: &Path,
    exclude_run_id: Option<&str>,
    stop: Option<&AtomicBool>,
    counts: Option<&JournalOpenCounts>,
) -> Result<JournalCompletionReport, String> {
    complete_last_run_journal_counted_with_extra_runs(workspace, exclude_run_id, &[], stop, counts)
}

/// Like [`complete_last_run_journal_counted`], also completing missing journal lines for
/// `extra_runs` — the `(run_id, format)` pairs whose `.buffer/` orphans were just promoted
/// into `data/` by this workspace entry's rescue pass (F4).
///
/// This covers runs whose sync was blocked from segment 0 (writing zero journal lines before
/// exit) and runs whose failed-sync orphan survived behind a later reloaded run, while still
/// never touching unrelated legacy files in `data/raw/` (D-1).
pub fn complete_last_run_journal_counted_with_extra_runs(
    workspace: &Path,
    exclude_run_id: Option<&str>,
    extra_runs: &[(String, OutputFormatKind)],
    stop: Option<&AtomicBool>,
    counts: Option<&JournalOpenCounts>,
) -> Result<JournalCompletionReport, String> {
    complete_last_run_journal_counted_with_active_runs(
        workspace,
        exclude_run_id,
        None,
        extra_runs,
        stop,
        counts,
    )
}

/// Like [`complete_last_run_journal_counted_with_extra_runs`], also skipping every `run_id`
/// still active or queued inside this process's workspace movers or journal writer (M2).
pub fn complete_last_run_journal_counted_with_active_runs(
    workspace: &Path,
    exclude_run_id: Option<&str>,
    active_runs: Option<&ActiveRunSet>,
    extra_runs: &[(String, OutputFormatKind)],
    stop: Option<&AtomicBool>,
    counts: Option<&JournalOpenCounts>,
) -> Result<JournalCompletionReport, String> {
    let mut report = JournalCompletionReport::default();

    // Step 1: Scan the newest daily journal file (and at most the single immediately preceding
    // file if the newest file holds no complete prior-run line) backward from EOF in fixed 64 KiB
    // chunks to identify the last prior run without loading whole files into memory (M3).
    // Reads never acquire `journal_lock()` (only appends hold it), so completion reads never
    // block live journal appends (F3).
    let (last_prior, mut opened_by_date) = {
        if let Some(c) = counts {
            c.dir_listings.fetch_add(1, Ordering::Relaxed);
        }
        let journal_files = list_journal_files(workspace)?;
        let mut by_date: HashMap<String, (PathBuf, File)> = HashMap::new();
        let mut found = None;
        if let Some(newest_journal) = journal_files.last() {
            let (newest_file, newest_found) = read_journal_tail_for_prior_run(
                newest_journal,
                exclude_run_id,
                active_runs,
                stop,
                counts,
            )?;
            if let Some(date) = journal_date_from_path(newest_journal) {
                by_date.insert(date, (newest_journal.clone(), newest_file));
            }
            found = newest_found;
            if found.is_none()
                && journal_files.len() >= 2
                && !stop.is_some_and(|s| s.load(Ordering::Acquire))
            {
                let prev_journal = &journal_files[journal_files.len() - 2];
                let (prev_file, prev_found) = read_journal_tail_for_prior_run(
                    prev_journal,
                    exclude_run_id,
                    active_runs,
                    stop,
                    counts,
                )?;
                if let Some(date) = journal_date_from_path(prev_journal) {
                    by_date.insert(date, (prev_journal.clone(), prev_file));
                }
                found = prev_found;
            }
        }
        (found, by_date)
    };

    if stop.is_some_and(|s| s.load(Ordering::Acquire)) {
        return Ok(report);
    }

    let mut target_runs: Vec<(String, OutputFormatKind)> = Vec::new();
    if let Some(pair) = last_prior {
        target_runs.push(pair);
    }
    for (run_id, ext) in extra_runs {
        if is_run_excluded(run_id, exclude_run_id, active_runs) {
            continue;
        }
        let pair = (run_id.clone(), *ext);
        if !target_runs.contains(&pair) {
            target_runs.push(pair);
        }
    }
    if target_runs.is_empty() {
        return Ok(report);
    }

    // Step 2: List `data/raw/` ONCE and stream each referenced day's journal into a compact
    // `SeqRangeSet` (O(1) memory per contiguous day) instead of buffering raw journal text or
    // per-segment stem strings (M3).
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

    type Candidate = (
        String,
        String,
        u64,
        OutputFormatKind,
        String,
        PathBuf,
        ParsedSegmentName,
        String,
    );
    let mut candidates: Vec<Candidate> = Vec::new();
    let mut seen_stems: BTreeSet<String> = BTreeSet::new();
    let mut scanned_dates: HashSet<String> = HashSet::new();
    let mut known_seqs_by_date_run: HashMap<(String, String, u8), SeqRangeSet> = HashMap::new();
    let mut entries_seen: usize = 0;

    for entry in rd.flatten() {
        entries_seen += 1;
        if entries_seen % JOURNAL_STOP_CHECK_STRIDE == 0
            && stop.is_some_and(|s| s.load(Ordering::Acquire))
        {
            return Ok(report);
        }
        let Some(fname) = entry.file_name().to_str().map(str::to_string) else {
            continue;
        };
        if fname.starts_with('.') {
            continue;
        }
        let Ok(parsed) = parse_segment_filename(&fname) else {
            continue;
        };
        let Some(ext) = parsed.extension else {
            continue;
        };
        if !target_runs
            .iter()
            .any(|(r, e)| r == &parsed.run_id && *e == ext)
        {
            continue;
        }
        let cand_date = match parsed.started_at.get(..10) {
            Some(d) => d.to_string(),
            None => continue,
        };
        if scanned_dates.insert(cand_date.clone()) {
            if let Some((jpath, file)) = opened_by_date.remove(&cand_date) {
                stream_journal_known_sequences(
                    file,
                    &jpath,
                    &cand_date,
                    &target_runs,
                    stop,
                    &mut known_seqs_by_date_run,
                )?;
            } else {
                let jpath = journal_dir(workspace).join(format!("segments-{cand_date}.jsonl"));
                match File::open(&jpath) {
                    Ok(file) => {
                        if let Some(c) = counts {
                            c.record_journal_read();
                        }
                        stream_journal_known_sequences(
                            file,
                            &jpath,
                            &cand_date,
                            &target_runs,
                            stop,
                            &mut known_seqs_by_date_run,
                        )?;
                    }
                    Err(e) if e.kind() == io::ErrorKind::NotFound => {}
                    Err(e) => return Err(format!("open journal {}: {e}", jpath.display())),
                }
            }
            if stop.is_some_and(|s| s.load(Ordering::Acquire)) {
                return Ok(report);
            }
        }
        if known_seqs_by_date_run
            .get(&(cand_date, parsed.run_id.clone(), format_key(ext)))
            .is_some_and(|seqs| seqs.contains(parsed.sequence))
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
        candidates.push((
            parsed.started_at.clone(),
            parsed.run_id.clone(),
            parsed.sequence,
            ext,
            fname,
            path,
            parsed,
            stem,
        ));
    }
    drop(opened_by_date);
    drop(known_seqs_by_date_run);
    drop(scanned_dates);

    candidates.sort_by(|a, b| {
        a.0.cmp(&b.0)
            .then_with(|| a.1.cmp(&b.1))
            .then(a.2.cmp(&b.2))
    });

    // Step 3: Open, probe, and hash ONLY the matching candidates (never holding `journal_lock`
    // while hashing so live segment promotion is never blocked).
    for (_, _, _, ext, fname, raw_path, parsed, stem) in candidates {
        if stop.is_some_and(|s| s.load(Ordering::Acquire)) {
            break;
        }

        let (raw_entry, started_at_tag) = match probe_promoted_file_counted(&raw_path, ext, counts)
        {
            Ok(pair) => pair,
            Err(_) => {
                report.skipped_unreadable += 1;
                continue;
            }
        };

        let proc_path = proc_dir.join(&fname);
        let processed = if proc_path.is_file() {
            match probe_promoted_file_counted(&proc_path, ext, counts) {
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
            clock_reanchor: None,
        };

        {
            let ws_lock = journal_lock_for(workspace);
            let _guard = ws_lock.lock().unwrap_or_else(|e| e.into_inner());
            append_journal_entry_unlocked(workspace, &entry)?;
        }
        report.added += 1;
    }

    Ok(report)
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
    let mut file = File::open(jpath).ok()?;
    scan_journal_tail_from_eof(&mut file, jpath, None, |trimmed| {
        let entry = parse_segment_journal_entry(trimmed).ok()?;
        if entry.run_id == new_run_id {
            return None;
        }
        let start_ns = parse_rfc3339_utc_to_unix_ns(&entry.started_at).ok()?;
        let dur_ns = (entry.files.raw.frames as i128 * 1_000_000_000)
            / (entry.files.raw.sample_rate_hz as i128);
        Some((start_ns + dur_ns, entry))
    })
    .ok()
    .flatten()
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn seq_range_set_coalesces_ascending_out_of_order_and_boundary_values() {
        let mut set = SeqRangeSet::default();
        assert!(!set.contains(0));

        for s in 0..10_000u64 {
            if s != 42 && s != 5_000 {
                set.insert(s);
            }
        }
        assert_eq!(set.ranges, vec![(0, 41), (43, 4_999), (5_001, 9_999)]);
        assert!(!set.contains(42));
        assert!(!set.contains(5_000));
        assert!(set.contains(0));
        assert!(set.contains(41));
        assert!(set.contains(43));

        // Duplicate insertions are no-ops.
        set.insert(41);
        set.insert(43);
        assert_eq!(set.ranges.len(), 3);

        // Bridge left + right intervals.
        set.insert(42);
        set.insert(5_000);
        assert_eq!(set.ranges, vec![(0, 9_999)]);

        // Descending insertions and u64::MAX boundary.
        set.insert(u64::MAX);
        set.insert(u64::MAX - 1);
        assert_eq!(set.ranges, vec![(0, 9_999), (u64::MAX - 1, u64::MAX)]);
        assert!(set.contains(u64::MAX));
        assert!(set.contains(u64::MAX - 1));
    }

    #[test]
    fn tail_scanner_handles_chunk_boundaries_and_unterminated_eof_fragments() {
        let tmp = tempfile::tempdir().unwrap();

        // 1) Multi-chunk file (> 64 KiB) with an unterminated trailing line at EOF.
        let p1 = tmp.path().join("multi.jsonl");
        let mut content = String::new();
        for i in 0..2_000u32 {
            content.push_str(&format!("line-{i:04}-{}\n", "x".repeat(60)));
        }
        content.push_str("unterminated-partial-tail-without-newline");
        fs::write(&p1, &content).unwrap();

        let mut f = File::open(&p1).unwrap();
        let mut seen = Vec::new();
        let _: Option<()> = scan_journal_tail_from_eof(&mut f, &p1, None, |line| {
            seen.push(line.to_string());
            None
        })
        .unwrap();
        assert_eq!(seen.len(), 2_000);
        assert!(seen[0].starts_with("line-1999-"));
        assert!(seen[1_999].starts_with("line-0000-"));

        // 2) File with ONLY an unterminated fragment yields nothing.
        let p2 = tmp.path().join("only-partial.jsonl");
        fs::write(&p2, "only-partial-no-newline").unwrap();
        let mut f2 = File::open(&p2).unwrap();
        let mut count = 0usize;
        let _: Option<()> = scan_journal_tail_from_eof(&mut f2, &p2, None, |_| {
            count += 1;
            None
        })
        .unwrap();
        assert_eq!(count, 0);
    }
}
