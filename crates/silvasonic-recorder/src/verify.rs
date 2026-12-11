//! Offline verification of promoted audio segments and segment journals (`verify`, N-10, R6).

use crate::contracts::{
    format_unix_secs_utc_date, parse_rfc3339_utc_to_unix_ns, parse_segment_filename,
    parse_segment_journal_entry, OutputFormatKind, SegmentFileEntry, SegmentJournalEntry,
};
use crate::ffi_flac::parse_flac_header;
use crate::journal::list_journal_files;
use crate::sha256::sha256_file;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::ffi::CString;
use std::fs::{self, File};
use std::io::{Read, Seek, SeekFrom};
use std::os::raw::{c_char, c_int, c_uint, c_void};
use std::path::{Path, PathBuf};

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
    pub unjournaled_files: usize,
    pub errors: Vec<VerifyIssue>,
}

/// Verified metadata extracted directly from a FLAC or WAV audio file.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AudioProbe {
    pub format: OutputFormatKind,
    pub sample_rate_hz: u32,
    pub channels: u32,
    pub frames: u64,
    pub size_bytes: u64,
}

// Minimal libFLAC stream decoder FFI for standalone full-file MD5 & frame-count verification
// (kept out of R1's `ffi_flac.rs`).
#[repr(C)]
struct FlacDecoderOpaque {
    _private: [u8; 0],
}

#[repr(C)]
struct FlacFrameHeaderPrefix {
    blocksize: c_uint,
}

const FLAC_DECODER_INIT_STATUS_OK: c_int = 0;
const FLAC_DECODER_WRITE_STATUS_CONTINUE: c_int = 0;

type VerifyWriteCb = extern "C" fn(
    decoder: *const FlacDecoderOpaque,
    frame: *const FlacFrameHeaderPrefix,
    buffer: *const *const i32,
    client_data: *mut c_void,
) -> c_int;

type VerifyErrorCb =
    extern "C" fn(decoder: *const FlacDecoderOpaque, status: c_int, client_data: *mut c_void);

// `ffi_flac.rs` (owned in parallel by R1) declares private FFI types for these same libFLAC
// symbols; keep the standalone verification bindings self-contained without touching `ffi_flac.rs`.
#[allow(clashing_extern_declarations)]
unsafe extern "C" {
    fn FLAC__stream_decoder_new() -> *mut FlacDecoderOpaque;
    fn FLAC__stream_decoder_delete(decoder: *mut FlacDecoderOpaque);
    fn FLAC__stream_decoder_set_md5_checking(
        decoder: *mut FlacDecoderOpaque,
        value: c_int,
    ) -> c_int;
    fn FLAC__stream_decoder_init_file(
        decoder: *mut FlacDecoderOpaque,
        filename: *const c_char,
        write_callback: VerifyWriteCb,
        metadata_callback: Option<
            extern "C" fn(*const FlacDecoderOpaque, *const c_void, *mut c_void),
        >,
        error_callback: VerifyErrorCb,
        client_data: *mut c_void,
    ) -> c_int;
    fn FLAC__stream_decoder_process_until_end_of_stream(decoder: *mut FlacDecoderOpaque) -> c_int;
    fn FLAC__stream_decoder_finish(decoder: *mut FlacDecoderOpaque) -> c_int;
}

struct FlacDecodeAccum {
    frames: u64,
    error_count: u64,
}

extern "C" fn flac_verify_write_cb(
    _decoder: *const FlacDecoderOpaque,
    frame: *const FlacFrameHeaderPrefix,
    _buffer: *const *const i32,
    client_data: *mut c_void,
) -> c_int {
    unsafe {
        let acc = &mut *(client_data as *mut FlacDecodeAccum);
        let hdr = &*frame;
        acc.frames = acc.frames.saturating_add(u64::from(hdr.blocksize));
    }
    FLAC_DECODER_WRITE_STATUS_CONTINUE
}

extern "C" fn flac_verify_error_cb(
    _decoder: *const FlacDecoderOpaque,
    _status: c_int,
    client_data: *mut c_void,
) {
    unsafe {
        let acc = &mut *(client_data as *mut FlacDecodeAccum);
        acc.error_count = acc.error_count.saturating_add(1);
    }
}

/// Strictly verify a FLAC file using `libFLAC`: `fLaC` magic, non-zero `STREAMINFO.total_samples`,
/// non-zero MD5 signature, full bitstream decode with MD5 checking enabled, and exact frame count.
pub fn verify_flac_strict(path: &Path) -> Result<AudioProbe, String> {
    let meta = fs::metadata(path).map_err(|e| format!("stat {}: {e}", path.display()))?;
    let size_bytes = meta.len();
    if size_bytes < 42 {
        return Err(format!(
            "file too small ({size_bytes} bytes) to be a valid FLAC stream"
        ));
    }

    let mut magic = [0u8; 4];
    {
        let mut f = File::open(path).map_err(|e| format!("open {}: {e}", path.display()))?;
        f.read_exact(&mut magic)
            .map_err(|e| format!("read magic {}: {e}", path.display()))?;
    }
    if &magic != b"fLaC" {
        return Err(format!(
            "format mismatch: expected FLAC ('fLaC' magic), found {magic:?}"
        ));
    }

    let hdr = parse_flac_header(path)
        .ok_or_else(|| "missing or invalid FLAC STREAMINFO block".to_string())?;
    if hdr.total_samples == 0 {
        return Err(
            "FLAC STREAMINFO.total_samples is 0 (unfinished or truncated stream)".to_string(),
        );
    }
    if hdr.md5 == [0u8; 16] {
        return Err("FLAC STREAMINFO MD5 signature is all zeros".to_string());
    }

    let c_path = CString::new(path.to_string_lossy().as_bytes())
        .map_err(|_| "path contains interior NUL byte".to_string())?;
    let mut acc = FlacDecodeAccum {
        frames: 0,
        error_count: 0,
    };

    let (proc_ok, finish_ok) = unsafe {
        let dec = FLAC__stream_decoder_new();
        if dec.is_null() {
            return Err("FLAC__stream_decoder_new returned NULL".to_string());
        }
        let _ = FLAC__stream_decoder_set_md5_checking(dec, 1);
        let init_status = FLAC__stream_decoder_init_file(
            dec,
            c_path.as_ptr(),
            flac_verify_write_cb,
            None,
            flac_verify_error_cb,
            (&mut acc as *mut FlacDecodeAccum) as *mut c_void,
        );
        if init_status != FLAC_DECODER_INIT_STATUS_OK {
            FLAC__stream_decoder_delete(dec);
            return Err(format!(
                "libFLAC failed to initialize decoder (status={init_status})"
            ));
        }
        let p = FLAC__stream_decoder_process_until_end_of_stream(dec) != 0;
        let f = FLAC__stream_decoder_finish(dec) != 0;
        FLAC__stream_decoder_delete(dec);
        (p, f)
    };

    if acc.error_count > 0 {
        return Err(format!(
            "libFLAC reported {} decode error(s) while decoding stream",
            acc.error_count
        ));
    }
    if !proc_ok {
        return Err(
            "libFLAC process_until_end_of_stream failed (truncated or corrupt)".to_string(),
        );
    }
    if !finish_ok {
        return Err("libFLAC finish failed (PCM MD5 checksum mismatch)".to_string());
    }
    if acc.frames != hdr.total_samples {
        return Err(format!(
            "decoded frame count {} disagrees with STREAMINFO.total_samples {}",
            acc.frames, hdr.total_samples
        ));
    }

    Ok(AudioProbe {
        format: OutputFormatKind::Flac,
        sample_rate_hz: hdr.sample_rate_hz,
        channels: hdr.channels,
        frames: hdr.total_samples,
        size_bytes,
    })
}

/// Decode a mono FLAC file in-process using `libFLAC` with MD5 checking enabled (no child
/// process spawned in `--lib` unit tests, avoiding fork/exec FD inheritance races with
/// concurrent `flock` tests).
#[cfg(test)]
pub(crate) fn decode_flac_mono_i32(path: &Path) -> Result<Vec<i32>, String> {
    struct FlacSampleAccum {
        samples: Vec<i32>,
        error_count: u64,
    }

    extern "C" fn write_cb(
        _decoder: *const FlacDecoderOpaque,
        frame: *const FlacFrameHeaderPrefix,
        buffer: *const *const i32,
        client_data: *mut c_void,
    ) -> c_int {
        unsafe {
            let acc = &mut *(client_data as *mut FlacSampleAccum);
            let n = (*frame).blocksize as usize;
            let ch0 = *buffer;
            if !ch0.is_null() && n > 0 {
                acc.samples
                    .extend_from_slice(std::slice::from_raw_parts(ch0, n));
            }
        }
        FLAC_DECODER_WRITE_STATUS_CONTINUE
    }

    extern "C" fn error_cb(
        _decoder: *const FlacDecoderOpaque,
        _status: c_int,
        client_data: *mut c_void,
    ) {
        unsafe {
            let acc = &mut *(client_data as *mut FlacSampleAccum);
            acc.error_count = acc.error_count.saturating_add(1);
        }
    }

    let hdr = parse_flac_header(path)
        .ok_or_else(|| "missing or invalid FLAC STREAMINFO block".to_string())?;
    if hdr.channels != 1 {
        return Err(format!("expected mono FLAC, got {} channels", hdr.channels));
    }
    let c_path = CString::new(path.to_string_lossy().as_bytes())
        .map_err(|_| "path contains interior NUL byte".to_string())?;
    let mut acc = FlacSampleAccum {
        samples: Vec::with_capacity(hdr.total_samples as usize),
        error_count: 0,
    };

    let (proc_ok, finish_ok) = unsafe {
        let dec = FLAC__stream_decoder_new();
        if dec.is_null() {
            return Err("FLAC__stream_decoder_new returned NULL".to_string());
        }
        let _ = FLAC__stream_decoder_set_md5_checking(dec, 1);
        let init_status = FLAC__stream_decoder_init_file(
            dec,
            c_path.as_ptr(),
            write_cb,
            None,
            error_cb,
            (&mut acc as *mut FlacSampleAccum) as *mut c_void,
        );
        if init_status != FLAC_DECODER_INIT_STATUS_OK {
            FLAC__stream_decoder_delete(dec);
            return Err(format!(
                "libFLAC failed to initialize decoder (status={init_status})"
            ));
        }
        let p = FLAC__stream_decoder_process_until_end_of_stream(dec) != 0;
        let f = FLAC__stream_decoder_finish(dec) != 0;
        FLAC__stream_decoder_delete(dec);
        (p, f)
    };

    if acc.error_count > 0 {
        return Err(format!(
            "libFLAC reported {} decode error(s)",
            acc.error_count
        ));
    }
    if !proc_ok || !finish_ok {
        return Err("libFLAC decode/MD5 verification failed".to_string());
    }
    if acc.samples.len() as u64 != hdr.total_samples {
        return Err(format!(
            "decoded {} samples, expected {}",
            acc.samples.len(),
            hdr.total_samples
        ));
    }
    Ok(acc.samples)
}

/// Strictly verify a PCM RIFF/WAVE file's header fields against its actual size on disk.
pub fn probe_wav_strict(path: &Path) -> Result<AudioProbe, String> {
    let mut f = File::open(path).map_err(|e| format!("open {}: {e}", path.display()))?;
    let size_bytes = f
        .metadata()
        .map_err(|e| format!("stat {}: {e}", path.display()))?
        .len();
    if size_bytes < 44 {
        return Err(format!(
            "file too small ({size_bytes} bytes) to be a valid RIFF/WAVE file"
        ));
    }

    let mut riff_hdr = [0u8; 12];
    f.read_exact(&mut riff_hdr)
        .map_err(|e| format!("read RIFF header: {e}"))?;
    if &riff_hdr[0..4] != b"RIFF" || &riff_hdr[8..12] != b"WAVE" {
        return Err(format!(
            "format mismatch: expected RIFF/WAVE magic, found {:?}/{:?}",
            &riff_hdr[0..4],
            &riff_hdr[8..12]
        ));
    }

    let riff_size = u32::from_le_bytes(riff_hdr[4..8].try_into().unwrap());
    let expected_size = u64::from(riff_size).saturating_add(8);
    if expected_size != size_bytes {
        return Err(format!(
            "WAV RIFF size mismatch: header declares {expected_size} bytes, disk has {size_bytes} bytes"
        ));
    }

    let mut offset: u64 = 12;
    let mut fmt_info: Option<(u32, u32, u16, u16)> = None;
    let mut data_size: Option<u64> = None;

    while offset + 8 <= size_bytes {
        let mut ch_hdr = [0u8; 8];
        f.seek(SeekFrom::Start(offset))
            .map_err(|e| format!("seek chunk: {e}"))?;
        f.read_exact(&mut ch_hdr)
            .map_err(|e| format!("read chunk header: {e}"))?;
        let chunk_id = &ch_hdr[0..4];
        let chunk_size = u64::from(u32::from_le_bytes(ch_hdr[4..8].try_into().unwrap()));
        let body_start = offset + 8;
        let body_end = body_start.saturating_add(chunk_size);
        if body_end > size_bytes {
            return Err(format!(
                "WAV chunk {:?} claims {chunk_size} bytes past EOF (file is {size_bytes} bytes)",
                String::from_utf8_lossy(chunk_id)
            ));
        }

        if chunk_id == b"fmt " {
            if chunk_size < 16 {
                return Err(format!("WAV fmt chunk too small ({chunk_size} bytes)"));
            }
            let mut fmt_buf = [0u8; 16];
            f.read_exact(&mut fmt_buf)
                .map_err(|e| format!("read fmt chunk: {e}"))?;
            let audio_fmt = u16::from_le_bytes([fmt_buf[0], fmt_buf[1]]);
            if audio_fmt != 1 {
                return Err(format!(
                    "unsupported WAV audio format {audio_fmt} (PCM=1 only)"
                ));
            }
            let channels = u32::from(u16::from_le_bytes([fmt_buf[2], fmt_buf[3]]));
            let sample_rate_hz =
                u32::from_le_bytes([fmt_buf[4], fmt_buf[5], fmt_buf[6], fmt_buf[7]]);
            let byte_rate = u32::from_le_bytes([fmt_buf[8], fmt_buf[9], fmt_buf[10], fmt_buf[11]]);
            let block_align = u16::from_le_bytes([fmt_buf[12], fmt_buf[13]]);
            let bits_per_sample = u16::from_le_bytes([fmt_buf[14], fmt_buf[15]]);
            if channels == 0 || sample_rate_hz == 0 {
                return Err("WAV fmt chunk has zero channels or sample rate".to_string());
            }
            if !matches!(bits_per_sample, 16 | 24 | 32) {
                return Err(format!("unsupported WAV bits_per_sample {bits_per_sample}"));
            }
            let expected_block_align = (channels as u16).saturating_mul(bits_per_sample / 8);
            let expected_byte_rate = sample_rate_hz.saturating_mul(u32::from(expected_block_align));
            if block_align != expected_block_align || byte_rate != expected_byte_rate {
                return Err(format!(
                    "WAV fmt header inconsistent: block_align={block_align} (expected {expected_block_align}), byte_rate={byte_rate} (expected {expected_byte_rate})"
                ));
            }
            fmt_info = Some((sample_rate_hz, channels, block_align, bits_per_sample));
        } else if chunk_id == b"data" {
            data_size = Some(chunk_size);
        }

        let padded = chunk_size.saturating_add(chunk_size & 1);
        offset = body_start.saturating_add(padded);
    }

    let (sample_rate_hz, channels, block_align, _bps) =
        fmt_info.ok_or_else(|| "WAV file missing fmt chunk".to_string())?;
    let ds = data_size.ok_or_else(|| "WAV file missing data chunk".to_string())?;
    if ds == 0 {
        return Err("WAV data chunk is empty (0 bytes)".to_string());
    }
    if ds % u64::from(block_align) != 0 {
        return Err(format!(
            "WAV data size {ds} is not a multiple of block_align {block_align}"
        ));
    }
    let frames = ds / u64::from(block_align);

    Ok(AudioProbe {
        format: OutputFormatKind::Wav,
        sample_rate_hz,
        channels,
        frames,
        size_bytes,
    })
}

fn verify_audio_file(path: &Path, expected_format: OutputFormatKind) -> Result<AudioProbe, String> {
    match expected_format {
        OutputFormatKind::Flac => verify_flac_strict(path),
        OutputFormatKind::Wav => probe_wav_strict(path),
    }
}

fn push_err(report: &mut VerifyReport, code: &str, path: &Path, message: impl Into<String>) {
    report.errors.push(VerifyIssue {
        code: code.to_string(),
        path: path.display().to_string(),
        message: message.into(),
    });
}

fn verify_file_against_journal_entry(
    file_path: &Path,
    expected_format: OutputFormatKind,
    expected: &SegmentFileEntry,
    checked_probes: &mut BTreeMap<PathBuf, Result<AudioProbe, String>>,
    report: &mut VerifyReport,
) {
    let ext_suffix = format!(".{}", expected_format.as_str());
    let parsed_ext_mismatch = parse_segment_filename(&expected.name)
        .ok()
        .is_some_and(|parsed| parsed.extension != Some(expected_format));
    if !expected.name.ends_with(&ext_suffix) || parsed_ext_mismatch {
        push_err(
            report,
            "format_mismatch",
            file_path,
            format!(
                "journal lists '{}' but expected format is {}",
                expected.name,
                expected_format.as_str()
            ),
        );
    }

    if !file_path.is_file() {
        push_err(
            report,
            "missing_audio_file",
            file_path,
            "file listed in journal does not exist on disk",
        );
        return;
    }

    let already_probed = checked_probes.contains_key(file_path);
    let probe_res = checked_probes
        .entry(file_path.to_path_buf())
        .or_insert_with(|| {
            report.files_checked += 1;
            verify_audio_file(file_path, expected_format)
        });

    match probe_res {
        Err(e) => {
            if !already_probed {
                push_err(report, "audio_corrupt", file_path, e.clone());
            }
        }
        Ok(probe) => {
            if probe.sample_rate_hz != expected.sample_rate_hz {
                push_err(
                    report,
                    "journal_mismatch",
                    file_path,
                    format!(
                        "sample_rate_hz mismatch: disk={} journal={}",
                        probe.sample_rate_hz, expected.sample_rate_hz
                    ),
                );
            }
            if probe.channels != expected.channels {
                push_err(
                    report,
                    "journal_mismatch",
                    file_path,
                    format!(
                        "channels mismatch: disk={} journal={}",
                        probe.channels, expected.channels
                    ),
                );
            }
            if probe.frames != expected.frames {
                push_err(
                    report,
                    "journal_mismatch",
                    file_path,
                    format!(
                        "frames mismatch: disk={} journal={}",
                        probe.frames, expected.frames
                    ),
                );
            }
            if probe.size_bytes != expected.size_bytes {
                push_err(
                    report,
                    "journal_mismatch",
                    file_path,
                    format!(
                        "size_bytes mismatch: disk={} journal={}",
                        probe.size_bytes, expected.size_bytes
                    ),
                );
            }
        }
    }

    match sha256_file(file_path) {
        Ok(actual_sha) => {
            if actual_sha != expected.sha256 {
                push_err(
                    report,
                    "sha256_mismatch",
                    file_path,
                    format!(
                        "SHA-256 mismatch: disk={} journal={}",
                        actual_sha, expected.sha256
                    ),
                );
            }
        }
        Err(e) => {
            push_err(
                report,
                "io_error",
                file_path,
                format!("failed to hash file: {e}"),
            );
        }
    }
}

fn verify_workspace(ws: &Path, expected_format: OutputFormatKind, report: &mut VerifyReport) {
    let journal_files = match list_journal_files(ws) {
        Ok(f) => f,
        Err(e) => {
            push_err(report, "journal_read_error", ws, e);
            return;
        }
    };

    let mut entries: Vec<(PathBuf, SegmentJournalEntry)> = Vec::new();
    let mut seen_segments: BTreeSet<String> = BTreeSet::new();
    let mut journal_raw_names: BTreeSet<String> = BTreeSet::new();
    let mut journal_proc_names: BTreeSet<String> = BTreeSet::new();

    for jpath in &journal_files {
        let fname = jpath
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or_default();
        let expected_date = fname
            .strip_prefix("segments-")
            .and_then(|s| s.strip_suffix(".jsonl"));

        let content = match fs::read_to_string(jpath) {
            Ok(c) => c,
            Err(e) => {
                push_err(
                    report,
                    "journal_read_error",
                    jpath,
                    format!("failed to read journal: {e}"),
                );
                continue;
            }
        };

        for (idx, line) in content.lines().enumerate() {
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            report.journal_entries_checked += 1;
            match parse_segment_journal_entry(trimmed) {
                Err(e) => {
                    push_err(
                        report,
                        e.code().unwrap_or("invalid_journal_line"),
                        jpath,
                        format!("line {}: {e}", idx + 1),
                    );
                }
                Ok(entry) => {
                    if let Ok(ns) = parse_rfc3339_utc_to_unix_ns(&entry.started_at) {
                        let actual_date =
                            format_unix_secs_utc_date(ns.div_euclid(1_000_000_000) as i64);
                        if expected_date != Some(actual_date.as_str()) {
                            push_err(
                                report,
                                "journal_date_mismatch",
                                jpath,
                                format!(
                                    "line {}: started_at date {} does not match filename {}",
                                    idx + 1,
                                    actual_date,
                                    fname
                                ),
                            );
                        }
                    }
                    if !seen_segments.insert(entry.segment.clone()) {
                        push_err(
                            report,
                            "duplicate_journal_segment",
                            jpath,
                            format!("duplicate segment '{}' in journal", entry.segment),
                        );
                    }
                    if !journal_raw_names.insert(entry.files.raw.name.clone()) {
                        push_err(
                            report,
                            "duplicate_journal_file",
                            jpath,
                            format!("duplicate raw file '{}' in journal", entry.files.raw.name),
                        );
                    }
                    if let Some(p) = &entry.files.processed {
                        if !journal_proc_names.insert(p.name.clone()) {
                            push_err(
                                report,
                                "duplicate_journal_file",
                                jpath,
                                format!("duplicate processed file '{}' in journal", p.name),
                            );
                        }
                    }
                    entries.push((jpath.clone(), entry));
                }
            }
        }
    }

    let mut checked_probes: BTreeMap<PathBuf, Result<AudioProbe, String>> = BTreeMap::new();

    // D-1: `verify` judges ONLY the journal's lines and the files they name. Any file in
    // `data/raw` or `data/processed` not named by a journal line is counted in `unjournaled_files`
    // and is NOT an error, whatever its format.
    for (subdir, journal_set) in [
        ("data/raw", &journal_raw_names),
        ("data/processed", &journal_proc_names),
    ] {
        let dir = ws.join(subdir);
        let Ok(rd) = fs::read_dir(&dir) else {
            continue;
        };
        for entry in rd.flatten() {
            let Some(name) = entry.file_name().to_str().map(str::to_string) else {
                continue;
            };
            if name.starts_with('.') {
                continue;
            }
            if !entry.path().is_file() {
                continue;
            }
            if !journal_set.contains(&name) {
                report.unjournaled_files += 1;
            }
        }
    }

    // Cross-check every journal entry's metadata and SHA-256 against disk.
    for (_, entry) in &entries {
        let raw_path = ws.join("data/raw").join(&entry.files.raw.name);
        verify_file_against_journal_entry(
            &raw_path,
            expected_format,
            &entry.files.raw,
            &mut checked_probes,
            report,
        );
        if let Some(proc_entry) = &entry.files.processed {
            let proc_path = ws.join("data/processed").join(&proc_entry.name);
            verify_file_against_journal_entry(
                &proc_path,
                expected_format,
                proc_entry,
                &mut checked_probes,
                report,
            );
        }
    }

    // Verify timeline consistency per run_id (frames + frames_lost_before vs started_at).
    let mut by_run: BTreeMap<String, Vec<(PathBuf, SegmentJournalEntry)>> = BTreeMap::new();
    for (jpath, entry) in entries {
        by_run
            .entry(entry.run_id.clone())
            .or_default()
            .push((jpath, entry));
    }

    for (run_id, mut run_entries) in by_run {
        run_entries.sort_by_key(|(_, e)| e.sequence);
        for window in run_entries.windows(2) {
            let (_, prev) = &window[0];
            let (curr_path, curr) = &window[1];
            if curr.sequence == prev.sequence {
                push_err(
                    report,
                    "duplicate_sequence",
                    curr_path,
                    format!("duplicate sequence {} in run '{}'", curr.sequence, run_id),
                );
                continue;
            }
            if curr.sequence != prev.sequence + 1 {
                continue;
            }
            // Allow wall-clock step specifically on an unsynced -> synced NTP jump.
            if !prev.clock_synced && curr.clock_synced {
                continue;
            }
            let (Ok(prev_ns), Ok(curr_ns)) = (
                parse_rfc3339_utc_to_unix_ns(&prev.started_at),
                parse_rfc3339_utc_to_unix_ns(&curr.started_at),
            ) else {
                continue;
            };
            let actual_elapsed_s = (curr_ns - prev_ns) as f64 / 1_000_000_000.0;
            let expected_frames = prev
                .files
                .raw
                .frames
                .saturating_add(curr.frames_lost_before);
            let expected_elapsed_s =
                expected_frames as f64 / f64::from(prev.files.raw.sample_rate_hz);
            let drift_s = (actual_elapsed_s - expected_elapsed_s).abs();
            if drift_s > TIMELINE_TOLERANCE_S {
                push_err(
                    report,
                    "timeline_inconsistent",
                    curr_path,
                    format!(
                        "run '{}' seq {} -> {}: started_at delta {:.3}s disagrees with frames+frames_lost_before {:.3}s (drift {:.3}s > tolerance {:.1}s)",
                        run_id,
                        prev.sequence,
                        curr.sequence,
                        actual_elapsed_s,
                        expected_elapsed_s,
                        drift_s,
                        TIMELINE_TOLERANCE_S
                    ),
                );
            }
        }
    }
}

/// Verify one or more workspaces, directories, or individual audio files against `expected_format`.
pub fn verify_paths(expected_format: OutputFormatKind, paths: &[PathBuf]) -> VerifyReport {
    let mut report = VerifyReport {
        ok: true,
        expected_format,
        timeline_tolerance_s: TIMELINE_TOLERANCE_S,
        files_checked: 0,
        journal_entries_checked: 0,
        unjournaled_files: 0,
        errors: Vec::new(),
    };

    if paths.is_empty() {
        report.errors.push(VerifyIssue {
            code: "no_paths".to_string(),
            path: String::new(),
            message: "at least one path is required".to_string(),
        });
    }

    for path in paths {
        if !path.exists() {
            push_err(&mut report, "path_not_found", path, "path does not exist");
            continue;
        }
        if path.is_dir() {
            if path.join("data").is_dir() || path.join("journal").is_dir() {
                verify_workspace(path, expected_format, &mut report);
            } else {
                match fs::read_dir(path) {
                    Ok(rd) => {
                        let mut files: Vec<PathBuf> = rd
                            .flatten()
                            .map(|e| e.path())
                            .filter(|p| p.is_file())
                            .collect();
                        files.sort();
                        for f in files {
                            if f.file_name()
                                .and_then(|n| n.to_str())
                                .is_some_and(|n| n.starts_with('.'))
                            {
                                continue;
                            }
                            report.files_checked += 1;
                            if let Err(e) = verify_audio_file(&f, expected_format) {
                                push_err(&mut report, "audio_corrupt", &f, e);
                            }
                        }
                    }
                    Err(e) => {
                        push_err(&mut report, "io_error", path, format!("read_dir: {e}"));
                    }
                }
            }
        } else {
            report.files_checked += 1;
            if let Err(e) = verify_audio_file(path, expected_format) {
                push_err(&mut report, "audio_corrupt", path, e);
            }
        }
    }

    report.ok = report.errors.is_empty();
    report
}
