//! Standalone 16-bit PCM WAV runner for the spectrogram and activity trigger.
//!
//! Reads one (or more) 384 kHz 16-bit PCM WAV files without any audio I/O crate,
//! streams samples through [`MelStream`], runs the rule-3 activity trigger, and
//! prints timing and results as one JSON line per file.
//!
//! Usage:
//! `cargo run --release --manifest-path crates/silvasonic-dsp/Cargo.toml --example segment -- [--min-frequency-hz 15000] [--threshold-db 23] <file.wav> [...]`

#![forbid(unsafe_code)]

use std::env;
use std::ffi::OsStr;
use std::fmt::Write as _;
use std::fs::File;
use std::io::{self, BufReader, Read, Seek, SeekFrom, Write};
use std::path::Path;
use std::process::ExitCode;
use std::time::Instant;

use silvasonic_dsp::{
    LEVEL_FLOOR_DB, MelSpectrogram, MelStream, SAMPLE_RATE, STEP_FRAMES, TRIGGER_RULE,
    active_windows, frame_levels, window_levels, window_starts,
};

const DEFAULT_MIN_FREQUENCY_HZ: f64 = 15_000.0;
const DEFAULT_THRESHOLD_DB: f64 = 23.0;
/// Upper bound in bytes on the PCM read chunk buffer, independent of channel count.
const MAX_RAW_BUF_BYTES: usize = 256 * 1024;
const PCM_SUBFORMAT_GUID: [u8; 16] = [
    0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x10, 0x00, 0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71,
];

struct WavFormat {
    channels: usize,
    sample_rate: u32,
    bits_per_sample: u16,
}

fn read_exact_or_err<R: Read>(r: &mut R, buf: &mut [u8], ctx: &str) -> Result<(), String> {
    r.read_exact(buf).map_err(|e| format!("{ctx}: {e}"))
}

/// Fill `buf` from `r` until `buf` is full or EOF is reached, retrying on `EINTR`.
pub fn read_up_to<R: Read>(r: &mut R, buf: &mut [u8]) -> io::Result<usize> {
    let mut filled = 0_usize;
    while filled < buf.len() {
        match r.read(&mut buf[filled..]) {
            Ok(0) => break,
            Ok(n) => filled += n,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(e),
        }
    }
    Ok(filled)
}

fn parse_fmt_chunk<R: Read + Seek>(r: &mut R, chunk_size: u32) -> Result<WavFormat, String> {
    if chunk_size < 16 {
        return Err(format!("WAV fmt chunk too short ({chunk_size} bytes)"));
    }
    let mut fmt_head = [0_u8; 16];
    read_exact_or_err(r, &mut fmt_head, "read fmt chunk")?;
    let audio_format = u16::from_le_bytes([fmt_head[0], fmt_head[1]]);
    let channels = u16::from_le_bytes([fmt_head[2], fmt_head[3]]);
    let sample_rate = u32::from_le_bytes([fmt_head[4], fmt_head[5], fmt_head[6], fmt_head[7]]);
    let bits_per_sample = u16::from_le_bytes([fmt_head[14], fmt_head[15]]);

    let remaining = chunk_size - 16;
    if audio_format == 0xFFFE {
        if remaining < 24 {
            return Err("WAV extensible fmt chunk too short".to_string());
        }
        let mut ext = [0_u8; 24];
        read_exact_or_err(r, &mut ext, "read extensible fmt")?;
        if ext[8..24] != PCM_SUBFORMAT_GUID {
            return Err("WAV extensible subformat is not PCM".to_string());
        }
        let extra = i64::from(remaining - 24);
        if extra > 0 {
            r.seek(SeekFrom::Current(extra))
                .map_err(|e| format!("seek past fmt extension: {e}"))?;
        }
    } else if audio_format == 1 {
        if remaining > 0 {
            r.seek(SeekFrom::Current(i64::from(remaining)))
                .map_err(|e| format!("seek past fmt padding: {e}"))?;
        }
    } else {
        return Err(format!(
            "unsupported WAV format tag {audio_format} (expected PCM = 1)"
        ));
    }

    if chunk_size % 2 == 1 {
        r.seek(SeekFrom::Current(1))
            .map_err(|e| format!("seek fmt pad byte: {e}"))?;
    }

    if channels == 0 {
        return Err("WAV has 0 channels".to_string());
    }
    if bits_per_sample != 16 {
        return Err(format!(
            "unsupported WAV bit depth {bits_per_sample} (expected 16-bit PCM)"
        ));
    }
    if sample_rate != SAMPLE_RATE {
        return Err(format!(
            "unsupported sample rate {sample_rate} Hz (expected {SAMPLE_RATE} Hz)"
        ));
    }

    Ok(WavFormat {
        channels: usize::from(channels),
        sample_rate,
        bits_per_sample,
    })
}

fn stream_wav_to_mel(path: &Path) -> Result<(MelSpectrogram, usize, u32), String> {
    let file = File::open(path).map_err(|e| format!("open {}: {e}", path.display()))?;
    let mut reader = BufReader::with_capacity(256 * 1024, file);

    let mut riff = [0_u8; 12];
    read_exact_or_err(&mut reader, &mut riff, "read RIFF header")?;
    if &riff[0..4] != b"RIFF" || &riff[8..12] != b"WAVE" {
        return Err("not a RIFF/WAVE file".to_string());
    }

    let mut fmt: Option<WavFormat> = None;
    let mut data_chunk: Option<(u64, u32)> = None;

    loop {
        let mut hdr = [0_u8; 8];
        match reader.read_exact(&mut hdr) {
            Ok(()) => {}
            Err(e) if e.kind() == io::ErrorKind::UnexpectedEof => break,
            Err(e) => return Err(format!("read chunk header: {e}")),
        }
        let id = [hdr[0], hdr[1], hdr[2], hdr[3]];
        let size = u32::from_le_bytes([hdr[4], hdr[5], hdr[6], hdr[7]]);

        match &id {
            b"fmt " => {
                fmt = Some(parse_fmt_chunk(&mut reader, size)?);
                if data_chunk.is_some() {
                    break;
                }
            }
            b"data" => {
                let offset = reader
                    .stream_position()
                    .map_err(|e| format!("tell data offset: {e}"))?;
                data_chunk = Some((offset, size));
                if fmt.is_some() {
                    break;
                }
                // `data` appeared before `fmt `; skip past payload to locate `fmt `.
                let skip = i64::from(size) + i64::from(size & 1);
                reader
                    .seek(SeekFrom::Current(skip))
                    .map_err(|e| format!("skip data chunk while looking for fmt: {e}"))?;
            }
            _ => {
                let skip = i64::from(size) + i64::from(size & 1);
                reader
                    .seek(SeekFrom::Current(skip))
                    .map_err(|e| format!("skip chunk: {e}"))?;
            }
        }
    }

    let fmt = fmt.ok_or_else(|| "WAV missing fmt chunk".to_string())?;
    let (data_offset, data_bytes) =
        data_chunk.ok_or_else(|| "WAV missing data chunk".to_string())?;
    let bytes_per_frame = fmt.channels * usize::from(fmt.bits_per_sample / 8);

    // Seek back to the start of PCM data when `fmt ` appeared after `data`.
    if reader
        .stream_position()
        .map_err(|e| format!("tell {}: {e}", path.display()))?
        != data_offset
    {
        reader
            .seek(SeekFrom::Start(data_offset))
            .map_err(|e| format!("seek data start: {e}"))?;
    }

    // Clamp untrusted header `data_size` against the actual remaining bytes in the file so
    // truncated/power-cut headers (e.g. `data_size = 0xFFFF_FFFF`) never trigger huge allocations.
    let file_len = reader
        .get_ref()
        .metadata()
        .map_err(|e| format!("stat {}: {e}", path.display()))?
        .len();
    let actual_remaining = file_len.saturating_sub(data_offset);
    let clamped_bytes = u64::from(data_bytes).min(actual_remaining);

    let mut remaining = usize::try_from(clamped_bytes).unwrap_or(usize::MAX);
    let expected_samples = remaining / bytes_per_frame;
    let block_frames = (MAX_RAW_BUF_BYTES / bytes_per_frame).max(1);
    let buf_frames = expected_samples.min(block_frames);
    let mut raw_buf = vec![0_u8; buf_frames * bytes_per_frame];
    let mut mono_buf = Vec::with_capacity(buf_frames);
    let mut stream = MelStream::with_capacity_samples(expected_samples);
    let scale = 1.0_f32 / 32_768.0_f32;
    let inv_channels = 1.0_f32 / (fmt.channels as f32);

    while remaining >= bytes_per_frame {
        let want_frames = (remaining / bytes_per_frame).min(buf_frames);
        let want_bytes = want_frames * bytes_per_frame;
        let filled = read_up_to(&mut reader, &mut raw_buf[..want_bytes])
            .map_err(|e| format!("read PCM data: {e}"))?;
        let complete_frames = filled / bytes_per_frame;
        if complete_frames == 0 {
            break;
        }

        mono_buf.clear();
        if fmt.channels == 1 {
            let (chunks, _) = raw_buf[..complete_frames * 2].as_chunks::<2>();
            for &chunk in chunks {
                let s = i16::from_le_bytes(chunk);
                mono_buf.push(f32::from(s) * scale);
            }
        } else {
            for frame_bytes in
                raw_buf[..complete_frames * bytes_per_frame].chunks_exact(bytes_per_frame)
            {
                let mut sum = 0.0_f32;
                let (channels, _) = frame_bytes.as_chunks::<2>();
                for &ch in channels {
                    sum += f32::from(i16::from_le_bytes(ch)) * scale;
                }
                mono_buf.push(sum * inv_channels);
            }
        }

        stream
            .add(&mono_buf)
            .map_err(|e| format!("spectrogram add: {e}"))?;
        remaining = remaining.saturating_sub(complete_frames * bytes_per_frame);
        if filled < want_bytes {
            break;
        }
    }

    let n_samples = stream.n_samples();
    let mel = stream
        .finish()
        .map_err(|e| format!("spectrogram finish: {e}"))?;
    Ok((mel, n_samples, fmt.sample_rate))
}

fn json_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

fn format_usize_array(values: &[usize]) -> String {
    let mut out = String::from("[");
    for (i, v) in values.iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        let _ = write!(out, "{v}");
    }
    out.push(']');
    out
}

fn format_f64_array(values: &[f64]) -> String {
    let mut out = String::from("[");
    for (i, v) in values.iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        let _ = write!(out, "{v:.6}");
    }
    out.push(']');
    out
}

fn format_bool_array(values: &[bool]) -> String {
    let mut out = String::from("[");
    for (i, &v) in values.iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        out.push_str(if v { "true" } else { "false" });
    }
    out.push(']');
    out
}

pub fn process_file(
    path_str: &str,
    min_frequency_hz: f64,
    threshold_db: f64,
) -> Result<String, String> {
    let t_start = Instant::now();
    let (mel, n_samples, sample_rate) = stream_wav_to_mel(Path::new(path_str))?;
    let t_spec = Instant::now();

    let starts =
        window_starts(mel.n_frames(), STEP_FRAMES).map_err(|e| format!("window_starts: {e}"))?;
    let f_levels =
        frame_levels(&mel, min_frequency_hz).map_err(|e| format!("frame_levels: {e}"))?;
    let w_levels = window_levels(&f_levels, &starts).map_err(|e| format!("window_levels: {e}"))?;
    let active =
        active_windows(&w_levels, threshold_db).map_err(|e| format!("active_windows: {e}"))?;
    let t_end = Instant::now();

    let spectrogram_ms = t_spec.duration_since(t_start).as_secs_f64() * 1000.0;
    let trigger_ms = t_end.duration_since(t_spec).as_secs_f64() * 1000.0;
    let total_ms = t_end.duration_since(t_start).as_secs_f64() * 1000.0;
    let windows_active = active.iter().filter(|&&x| x).count();
    let activity_db = w_levels.iter().copied().fold(LEVEL_FLOOR_DB, f64::max);

    Ok(format!(
        concat!(
            "{{",
            "\"file\":{},",
            "\"sample_rate\":{},",
            "\"n_samples\":{},",
            "\"n_frames\":{},",
            "\"windows\":{},",
            "\"windows_active\":{},",
            "\"ultrasonic_activity\":{},",
            "\"activity_db\":{:.6},",
            "\"min_frequency_hz\":{:.3},",
            "\"threshold_db\":{:.3},",
            "\"trigger_rule\":{},",
            "\"spectrogram_ms\":{:.3},",
            "\"trigger_ms\":{:.3},",
            "\"total_ms\":{:.3},",
            "\"window_starts\":{},",
            "\"window_levels_db\":{},",
            "\"active_windows\":{}",
            "}}"
        ),
        json_escape(path_str),
        sample_rate,
        n_samples,
        mel.n_frames(),
        starts.len(),
        windows_active,
        if windows_active > 0 { "true" } else { "false" },
        activity_db,
        min_frequency_hz,
        threshold_db,
        TRIGGER_RULE,
        spectrogram_ms,
        trigger_ms,
        total_ms,
        format_usize_array(&starts),
        format_f64_array(&w_levels),
        format_bool_array(&active),
    ))
}

pub fn run_cli<I, S, W, E>(args: I, out: &mut W, err: &mut E) -> ExitCode
where
    I: IntoIterator<Item = S>,
    S: AsRef<OsStr>,
    W: Write,
    E: Write,
{
    let mut min_frequency_hz = DEFAULT_MIN_FREQUENCY_HZ;
    let mut threshold_db = DEFAULT_THRESHOLD_DB;
    let mut files: Vec<String> = Vec::new();
    let mut after_double_dash = false;

    let mut iter = args.into_iter();
    while let Some(raw_arg) = iter.next() {
        let Some(arg) = raw_arg.as_ref().to_str() else {
            let _ = writeln!(err, "invalid argument: non-UTF-8 bytes are not supported");
            return ExitCode::FAILURE;
        };

        if after_double_dash {
            files.push(arg.to_string());
            continue;
        }

        match arg {
            "--" => {
                after_double_dash = true;
            }
            "--min-frequency-hz" => {
                let Some(raw_val) = iter.next() else {
                    let _ = writeln!(err, "missing value for --min-frequency-hz");
                    return ExitCode::FAILURE;
                };
                let Some(val) = raw_val.as_ref().to_str() else {
                    let _ = writeln!(err, "invalid argument: non-UTF-8 bytes are not supported");
                    return ExitCode::FAILURE;
                };
                match val.parse::<f64>() {
                    Ok(v) if v.is_finite() => min_frequency_hz = v,
                    _ => {
                        let _ = writeln!(err, "invalid --min-frequency-hz: {val}");
                        return ExitCode::FAILURE;
                    }
                }
            }
            "--threshold-db" => {
                let Some(raw_val) = iter.next() else {
                    let _ = writeln!(err, "missing value for --threshold-db");
                    return ExitCode::FAILURE;
                };
                let Some(val) = raw_val.as_ref().to_str() else {
                    let _ = writeln!(err, "invalid argument: non-UTF-8 bytes are not supported");
                    return ExitCode::FAILURE;
                };
                match val.parse::<f64>() {
                    Ok(v) if v.is_finite() => threshold_db = v,
                    _ => {
                        let _ = writeln!(err, "invalid --threshold-db: {val}");
                        return ExitCode::FAILURE;
                    }
                }
            }
            "--help" | "-h" => {
                let _ = writeln!(
                    err,
                    "Usage: segment [--min-frequency-hz <Hz>] [--threshold-db <dB>] [--] <file.wav> [...]"
                );
                return ExitCode::SUCCESS;
            }
            opt if opt.starts_with('-') => {
                let _ = writeln!(err, "unrecognized option: {opt}");
                return ExitCode::FAILURE;
            }
            other => files.push(other.to_string()),
        }
    }

    if files.is_empty() {
        let _ = writeln!(
            err,
            "Usage: segment [--min-frequency-hz <Hz>] [--threshold-db <dB>] [--] <file.wav> [...]"
        );
        return ExitCode::FAILURE;
    }

    for path in &files {
        match process_file(path, min_frequency_hz, threshold_db) {
            Ok(line) => {
                if writeln!(out, "{line}").is_err() {
                    return ExitCode::FAILURE;
                }
            }
            Err(msg) => {
                let _ = writeln!(err, "error processing {path}: {msg}");
                return ExitCode::FAILURE;
            }
        }
    }

    ExitCode::SUCCESS
}

fn main() -> ExitCode {
    let mut stdout = io::stdout().lock();
    let mut stderr = io::stderr().lock();
    run_cli(env::args_os().skip(1), &mut stdout, &mut stderr)
}
