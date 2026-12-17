mod common;
#[allow(dead_code)]
#[path = "../examples/segment.rs"]
mod segment_example;

use std::fs::File;
use std::io::Write;
use std::path::PathBuf;

use serde::Deserialize;
use silvasonic_dsp::{
    SAMPLE_RATE, STEP_FRAMES, TRIGGER_RULE, active_windows, frame_levels, mel_power, window_levels,
    window_starts,
};

#[derive(Debug, Deserialize)]
struct SegmentOutput {
    file: String,
    sample_rate: u32,
    n_samples: usize,
    n_frames: usize,
    windows: usize,
    windows_active: usize,
    ultrasonic_activity: bool,
    activity_db: f64,
    min_frequency_hz: f64,
    threshold_db: f64,
    trigger_rule: u32,
    spectrogram_ms: f64,
    trigger_ms: f64,
    total_ms: f64,
    window_starts: Vec<usize>,
    window_levels_db: Vec<f64>,
    active_windows: Vec<bool>,
}

fn write_test_wav_with_list_chunk(path: &PathBuf, pcm: &[i16]) {
    let data_len = (pcm.len() * 2) as u32;
    // Include an odd-length LIST chunk between fmt and data to verify chunk skipping + padding.
    let list_payload = b"INFOISFT\x05\x00\x00\x00test\x00";
    let list_len = list_payload.len() as u32;
    let list_padded = list_len + (list_len & 1);
    let riff_size = 4 + (8 + 16) + (8 + list_padded) + (8 + data_len);

    let mut f = File::create(path).expect("create temp wav");
    f.write_all(b"RIFF").unwrap();
    f.write_all(&riff_size.to_le_bytes()).unwrap();
    f.write_all(b"WAVE").unwrap();

    // fmt chunk: PCM mono 384 kHz 16-bit
    f.write_all(b"fmt ").unwrap();
    f.write_all(&16_u32.to_le_bytes()).unwrap();
    f.write_all(&1_u16.to_le_bytes()).unwrap(); // PCM
    f.write_all(&1_u16.to_le_bytes()).unwrap(); // mono
    f.write_all(&SAMPLE_RATE.to_le_bytes()).unwrap();
    f.write_all(&(SAMPLE_RATE * 2).to_le_bytes()).unwrap(); // byte rate
    f.write_all(&2_u16.to_le_bytes()).unwrap(); // block align
    f.write_all(&16_u16.to_le_bytes()).unwrap(); // bits per sample

    // LIST chunk (odd size -> 1 pad byte)
    f.write_all(b"LIST").unwrap();
    f.write_all(&list_len.to_le_bytes()).unwrap();
    f.write_all(list_payload).unwrap();
    if list_len % 2 == 1 {
        f.write_all(&[0_u8]).unwrap();
    }

    // data chunk
    f.write_all(b"data").unwrap();
    f.write_all(&data_len.to_le_bytes()).unwrap();
    for &s in pcm {
        f.write_all(&s.to_le_bytes()).unwrap();
    }
}

#[test]
fn segment_example_reads_wav_and_emits_valid_json_line() {
    // Convert the reference FLAC samples into a 16-bit PCM WAV file in temp dir.
    let samples = common::read_reference_flac();
    let pcm: Vec<i16> = samples
        .iter()
        .map(|&s| (s * 32_768.0_f32).round().clamp(-32768.0, 32767.0) as i16)
        .collect();

    let wav_path = std::env::temp_dir().join(format!(
        "silvasonic_dsp_example_test_{}.wav",
        std::process::id()
    ));
    write_test_wav_with_list_chunk(&wav_path, &pcm);

    let line = segment_example::process_file(&wav_path.to_string_lossy(), 15_000.0, 23.0)
        .expect("segment example process_file");
    let _ = std::fs::remove_file(&wav_path);

    assert!(!line.contains('\n'), "expected single JSON line: {line}");

    let parsed: SegmentOutput = serde_json::from_str(&line).expect("valid JSON line");
    assert_eq!(parsed.file, wav_path.to_string_lossy());
    assert_eq!(parsed.sample_rate, SAMPLE_RATE);
    assert_eq!(parsed.n_samples, samples.len());
    assert_eq!(parsed.trigger_rule, TRIGGER_RULE);
    assert_eq!(parsed.min_frequency_hz, 15_000.0);
    assert_eq!(parsed.threshold_db, 23.0);
    assert!(parsed.spectrogram_ms >= 0.0);
    assert!(parsed.trigger_ms >= 0.0);
    assert!(parsed.total_ms >= 0.0);

    // Compare against direct library invocation on the same PCM samples.
    let direct_samples: Vec<f32> = pcm.iter().map(|&s| f32::from(s) / 32_768.0_f32).collect();
    let mel = mel_power(&direct_samples).unwrap();
    let starts = window_starts(mel.n_frames(), STEP_FRAMES).unwrap();
    let fl = frame_levels(&mel, 15_000.0).unwrap();
    let wl = window_levels(&fl, &starts).unwrap();
    let active = active_windows(&wl, 23.0).unwrap();

    assert_eq!(parsed.n_frames, mel.n_frames());
    assert_eq!(parsed.windows, starts.len());
    assert_eq!(parsed.window_starts, starts);
    assert_eq!(parsed.active_windows, active);
    assert_eq!(parsed.windows_active, active.iter().filter(|&&x| x).count());
    assert!(parsed.ultrasonic_activity);
    for (got, exp) in parsed.window_levels_db.iter().zip(&wl) {
        assert!((got - exp).abs() < 1e-5, "got {got}, exp {exp}");
    }
    let exp_max = wl.iter().copied().fold(f64::NEG_INFINITY, f64::max);
    assert!((parsed.activity_db - exp_max).abs() < 1e-5);
}

fn write_header_only_wav(path: &PathBuf, channels: u16, data_size: u32) {
    let byte_rate = SAMPLE_RATE
        .saturating_mul(u32::from(channels))
        .saturating_mul(2);
    let block_align = channels.saturating_mul(2);
    let mut f = File::create(path).expect("create header-only wav");
    f.write_all(b"RIFF").unwrap();
    f.write_all(&u32::MAX.to_le_bytes()).unwrap();
    f.write_all(b"WAVE").unwrap();
    f.write_all(b"fmt ").unwrap();
    f.write_all(&16_u32.to_le_bytes()).unwrap();
    f.write_all(&1_u16.to_le_bytes()).unwrap();
    f.write_all(&channels.to_le_bytes()).unwrap();
    f.write_all(&SAMPLE_RATE.to_le_bytes()).unwrap();
    f.write_all(&byte_rate.to_le_bytes()).unwrap();
    f.write_all(&block_align.to_le_bytes()).unwrap();
    f.write_all(&16_u16.to_le_bytes()).unwrap();
    f.write_all(b"data").unwrap();
    f.write_all(&data_size.to_le_bytes()).unwrap();
}

fn write_data_before_fmt_wav(path: &PathBuf, pcm: &[i16]) {
    let data_len = (pcm.len() * 2) as u32;
    let riff_size = 4 + (8 + data_len) + (8 + 16);
    let mut f = File::create(path).expect("create data-before-fmt wav");
    f.write_all(b"RIFF").unwrap();
    f.write_all(&riff_size.to_le_bytes()).unwrap();
    f.write_all(b"WAVE").unwrap();

    // data chunk FIRST
    f.write_all(b"data").unwrap();
    f.write_all(&data_len.to_le_bytes()).unwrap();
    for &s in pcm {
        f.write_all(&s.to_le_bytes()).unwrap();
    }

    // fmt chunk AFTER data
    f.write_all(b"fmt ").unwrap();
    f.write_all(&16_u32.to_le_bytes()).unwrap();
    f.write_all(&1_u16.to_le_bytes()).unwrap();
    f.write_all(&1_u16.to_le_bytes()).unwrap();
    f.write_all(&SAMPLE_RATE.to_le_bytes()).unwrap();
    f.write_all(&(SAMPLE_RATE * 2).to_le_bytes()).unwrap();
    f.write_all(&2_u16.to_le_bytes()).unwrap();
    f.write_all(&16_u16.to_le_bytes()).unwrap();
}

#[test]
fn data_before_fmt_wav_parses_identically() {
    let samples = common::lcg_noise(40_000, 303, 0.02);
    let pcm: Vec<i16> = samples
        .iter()
        .map(|&s| (s * 32_768.0_f32).round().clamp(-32768.0, 32767.0) as i16)
        .collect();
    let wav_path = std::env::temp_dir().join(format!(
        "silvasonic_dsp_data_before_fmt_{}.wav",
        std::process::id()
    ));
    write_data_before_fmt_wav(&wav_path, &pcm);

    let line = segment_example::process_file(&wav_path.to_string_lossy(), 15_000.0, 23.0)
        .expect("valid RIFF/WAVE with data before fmt must parse");
    let _ = std::fs::remove_file(&wav_path);

    let parsed: SegmentOutput = serde_json::from_str(&line).expect("valid JSON");
    assert_eq!(parsed.n_samples, pcm.len());
    let direct_samples: Vec<f32> = pcm.iter().map(|&s| f32::from(s) / 32_768.0_f32).collect();
    let mel = mel_power(&direct_samples).unwrap();
    let starts = window_starts(mel.n_frames(), STEP_FRAMES).unwrap();
    let fl = frame_levels(&mel, 15_000.0).unwrap();
    let wl = window_levels(&fl, &starts).unwrap();
    for (got, exp) in parsed.window_levels_db.iter().zip(&wl) {
        assert!((got - exp).abs() < 1e-5, "got {got}, exp {exp}");
    }
}

#[test]
fn stereo_extensible_empty_and_invalid_wavs_are_handled() {
    // 1. 0-byte data WAV
    let empty_path = std::env::temp_dir().join(format!(
        "silvasonic_dsp_empty_data_{}.wav",
        std::process::id()
    ));
    write_header_only_wav(&empty_path, 1, 0);
    let line = segment_example::process_file(&empty_path.to_string_lossy(), 15_000.0, 23.0)
        .expect("0-byte data WAV succeeds");
    let _ = std::fs::remove_file(&empty_path);
    let parsed: SegmentOutput = serde_json::from_str(&line).expect("valid JSON");
    assert_eq!(parsed.n_samples, 0);
    assert_eq!(parsed.n_frames, 1);
    assert_eq!(parsed.activity_db, -120.0);

    // 2. Stereo 16-bit PCM downmix matches mel_power on channel mean
    let left = common::lcg_noise(20_000, 401, 0.05);
    let right = common::lcg_noise(20_000, 402, 0.05);
    let left_i16: Vec<i16> = left
        .iter()
        .map(|&s| (s * 32_768.0_f32).round().clamp(-32768.0, 32767.0) as i16)
        .collect();
    let right_i16: Vec<i16> = right
        .iter()
        .map(|&s| (s * 32_768.0_f32).round().clamp(-32768.0, 32767.0) as i16)
        .collect();
    let stereo_path =
        std::env::temp_dir().join(format!("silvasonic_dsp_stereo_{}.wav", std::process::id()));
    {
        let data_len = (left_i16.len() * 4) as u32;
        let riff_size = 4 + 24 + 8 + data_len;
        let mut f = File::create(&stereo_path).unwrap();
        f.write_all(b"RIFF").unwrap();
        f.write_all(&riff_size.to_le_bytes()).unwrap();
        f.write_all(b"WAVE").unwrap();
        f.write_all(b"fmt ").unwrap();
        f.write_all(&16_u32.to_le_bytes()).unwrap();
        f.write_all(&1_u16.to_le_bytes()).unwrap();
        f.write_all(&2_u16.to_le_bytes()).unwrap();
        f.write_all(&SAMPLE_RATE.to_le_bytes()).unwrap();
        f.write_all(&(SAMPLE_RATE * 4).to_le_bytes()).unwrap();
        f.write_all(&4_u16.to_le_bytes()).unwrap();
        f.write_all(&16_u16.to_le_bytes()).unwrap();
        f.write_all(b"data").unwrap();
        f.write_all(&data_len.to_le_bytes()).unwrap();
        for (&l, &r) in left_i16.iter().zip(&right_i16) {
            f.write_all(&l.to_le_bytes()).unwrap();
            f.write_all(&r.to_le_bytes()).unwrap();
        }
    }
    let stereo_line = segment_example::process_file(&stereo_path.to_string_lossy(), 15_000.0, 23.0)
        .expect("stereo WAV succeeds");
    let _ = std::fs::remove_file(&stereo_path);
    let stereo_out: SegmentOutput = serde_json::from_str(&stereo_line).unwrap();
    let mono_expected: Vec<f32> = left_i16
        .iter()
        .zip(&right_i16)
        .map(|(&l, &r)| (f32::from(l) / 32_768.0 + f32::from(r) / 32_768.0) * 0.5)
        .collect();
    let mel = mel_power(&mono_expected).unwrap();
    let starts = window_starts(mel.n_frames(), STEP_FRAMES).unwrap();
    let wl = window_levels(&frame_levels(&mel, 15_000.0).unwrap(), &starts).unwrap();
    assert_eq!(stereo_out.n_samples, mono_expected.len());
    assert!((stereo_out.window_levels_db[0] - wl[0]).abs() < 1e-5);

    // 3. WAVE_FORMAT_EXTENSIBLE (0xFFFE) with PCM subformat GUID
    let ext_path = std::env::temp_dir().join(format!(
        "silvasonic_dsp_extensible_{}.wav",
        std::process::id()
    ));
    {
        let pcm = &left_i16[..4096];
        let data_len = (pcm.len() * 2) as u32;
        let riff_size = 4 + (8 + 40) + (8 + data_len);
        let pcm_guid: [u8; 16] = [
            0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x10, 0x00, 0x80, 0x00, 0x00, 0xAA, 0x00, 0x38,
            0x9B, 0x71,
        ];
        let mut f = File::create(&ext_path).unwrap();
        f.write_all(b"RIFF").unwrap();
        f.write_all(&riff_size.to_le_bytes()).unwrap();
        f.write_all(b"WAVE").unwrap();
        f.write_all(b"fmt ").unwrap();
        f.write_all(&40_u32.to_le_bytes()).unwrap();
        f.write_all(&0xFFFE_u16.to_le_bytes()).unwrap();
        f.write_all(&1_u16.to_le_bytes()).unwrap();
        f.write_all(&SAMPLE_RATE.to_le_bytes()).unwrap();
        f.write_all(&(SAMPLE_RATE * 2).to_le_bytes()).unwrap();
        f.write_all(&2_u16.to_le_bytes()).unwrap();
        f.write_all(&16_u16.to_le_bytes()).unwrap();
        f.write_all(&22_u16.to_le_bytes()).unwrap(); // cbSize
        f.write_all(&16_u16.to_le_bytes()).unwrap(); // valid bits
        f.write_all(&4_u32.to_le_bytes()).unwrap(); // channel mask
        f.write_all(&pcm_guid).unwrap();
        f.write_all(b"data").unwrap();
        f.write_all(&data_len.to_le_bytes()).unwrap();
        for &s in pcm {
            f.write_all(&s.to_le_bytes()).unwrap();
        }
    }
    let ext_line = segment_example::process_file(&ext_path.to_string_lossy(), 15_000.0, 23.0)
        .expect("extensible PCM WAV succeeds");
    let _ = std::fs::remove_file(&ext_path);
    let ext_out: SegmentOutput = serde_json::from_str(&ext_line).unwrap();
    assert_eq!(ext_out.n_samples, 4096);

    // 4. Error paths: wrong sample rate, wrong bit depth, non-RIFF file
    let bad_sr =
        std::env::temp_dir().join(format!("silvasonic_dsp_bad_sr_{}.wav", std::process::id()));
    {
        let mut f = File::create(&bad_sr).unwrap();
        f.write_all(b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00")
            .unwrap();
        f.write_all(&1_u16.to_le_bytes()).unwrap();
        f.write_all(&1_u16.to_le_bytes()).unwrap();
        f.write_all(&48_000_u32.to_le_bytes()).unwrap();
        f.write_all(&96_000_u32.to_le_bytes()).unwrap();
        f.write_all(&2_u16.to_le_bytes()).unwrap();
        f.write_all(&16_u16.to_le_bytes()).unwrap();
        f.write_all(b"data\x00\x00\x00\x00").unwrap();
    }
    let err_sr = segment_example::process_file(&bad_sr.to_string_lossy(), 15_000.0, 23.0)
        .expect_err("48 kHz WAV must be rejected");
    let _ = std::fs::remove_file(&bad_sr);
    assert!(err_sr.contains("48000"), "unexpected error: {err_sr}");

    let bad_bits = std::env::temp_dir().join(format!(
        "silvasonic_dsp_bad_bits_{}.wav",
        std::process::id()
    ));
    {
        let mut f = File::create(&bad_bits).unwrap();
        f.write_all(b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00")
            .unwrap();
        f.write_all(&1_u16.to_le_bytes()).unwrap();
        f.write_all(&1_u16.to_le_bytes()).unwrap();
        f.write_all(&SAMPLE_RATE.to_le_bytes()).unwrap();
        f.write_all(&(SAMPLE_RATE * 3).to_le_bytes()).unwrap();
        f.write_all(&3_u16.to_le_bytes()).unwrap();
        f.write_all(&24_u16.to_le_bytes()).unwrap();
        f.write_all(b"data\x00\x00\x00\x00").unwrap();
    }
    let err_bits = segment_example::process_file(&bad_bits.to_string_lossy(), 15_000.0, 23.0)
        .expect_err("24-bit WAV must be rejected");
    let _ = std::fs::remove_file(&bad_bits);
    assert!(err_bits.contains("24"), "unexpected error: {err_bits}");

    let non_riff = std::env::temp_dir().join(format!(
        "silvasonic_dsp_non_riff_{}.wav",
        std::process::id()
    ));
    std::fs::write(&non_riff, b"NOT_A_WAV_FILE_HEADER").unwrap();
    let err_riff = segment_example::process_file(&non_riff.to_string_lossy(), 15_000.0, 23.0)
        .expect_err("non-RIFF file must be rejected");
    let _ = std::fs::remove_file(&non_riff);
    assert!(err_riff.contains("RIFF"), "unexpected error: {err_riff}");
}

#[test]
fn read_up_to_retries_on_eintr() {
    use std::io::{self, Read};

    struct FlakyReader<'a> {
        data: &'a [u8],
        pos: usize,
        calls: usize,
    }

    impl Read for FlakyReader<'_> {
        fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
            self.calls += 1;
            if self.calls % 2 == 1 {
                return Err(io::Error::new(
                    io::ErrorKind::Interrupted,
                    "simulated EINTR",
                ));
            }
            if self.pos >= self.data.len() {
                return Ok(0);
            }
            let n = (self.data.len() - self.pos).min(buf.len()).min(3);
            buf[..n].copy_from_slice(&self.data[self.pos..self.pos + n]);
            self.pos += n;
            Ok(n)
        }
    }

    let payload = b"0123456789abcdef";
    let mut reader = FlakyReader {
        data: payload,
        pos: 0,
        calls: 0,
    };
    let mut out = [0_u8; 16];
    let n = segment_example::read_up_to(&mut reader, &mut out).expect("EINTR must be retried");
    assert_eq!(n, payload.len());
    assert_eq!(&out, payload);
}

#[test]
fn cli_flags_multi_file_and_error_exit_codes() {
    use std::process::ExitCode;

    let mut out = Vec::new();
    let mut err = Vec::new();
    assert_eq!(
        segment_example::run_cli(["--help"], &mut out, &mut err),
        ExitCode::SUCCESS
    );
    assert!(String::from_utf8_lossy(&err).contains("Usage:"));

    out.clear();
    err.clear();
    assert_eq!(
        segment_example::run_cli(std::iter::empty::<&str>(), &mut out, &mut err),
        ExitCode::FAILURE
    );

    for bad_args in [
        vec!["--min-frequency-hz"],
        vec!["--min-frequency-hz", "NaN", "x.wav"],
        vec!["--min-frequency-hz", "inf", "x.wav"],
        vec!["--threshold-db"],
        vec!["--threshold-db", "notanumber", "x.wav"],
        vec!["/nonexistent/silvasonic_dsp_missing.wav"],
    ] {
        out.clear();
        err.clear();
        assert_eq!(
            segment_example::run_cli(&bad_args, &mut out, &mut err),
            ExitCode::FAILURE,
            "expected failure for {bad_args:?}"
        );
    }

    // Multi-file invocation with custom --min-frequency-hz and --threshold-db.
    let wav_a =
        std::env::temp_dir().join(format!("silvasonic_dsp_cli_a_{}.wav", std::process::id()));
    let wav_b =
        std::env::temp_dir().join(format!("silvasonic_dsp_cli_b_{}.wav", std::process::id()));
    write_header_only_wav(&wav_a, 1, 0);
    write_header_only_wav(&wav_b, 1, 0);

    out.clear();
    err.clear();
    let code = segment_example::run_cli(
        [
            "--min-frequency-hz",
            "9000",
            "--threshold-db",
            "20.5",
            &wav_a.to_string_lossy(),
            &wav_b.to_string_lossy(),
        ],
        &mut out,
        &mut err,
    );
    let _ = std::fs::remove_file(&wav_a);
    let _ = std::fs::remove_file(&wav_b);

    assert_eq!(
        code,
        ExitCode::SUCCESS,
        "stderr: {}",
        String::from_utf8_lossy(&err)
    );
    let stdout = String::from_utf8(out).unwrap();
    let lines: Vec<&str> = stdout.lines().collect();
    assert_eq!(lines.len(), 2);
    for line in lines {
        let parsed: SegmentOutput = serde_json::from_str(line).unwrap();
        assert_eq!(parsed.min_frequency_hz, 9_000.0);
        assert_eq!(parsed.threshold_db, 20.5);
    }
}

#[test]
fn unknown_flags_are_rejected_and_double_dash_allows_dash_filenames() {
    use std::process::ExitCode;

    for bad_flag in ["--treshold-db", "-z", "-"] {
        let mut out = Vec::new();
        let mut err = Vec::new();
        let code = segment_example::run_cli([bad_flag, "x.wav"], &mut out, &mut err);
        let stderr = String::from_utf8_lossy(&err);
        assert_eq!(code, ExitCode::FAILURE, "expected failure for {bad_flag}");
        assert!(
            stderr.contains("unrecognized option"),
            "expected unrecognized-option message for {bad_flag}, got: {stderr}"
        );
        assert!(out.is_empty());
    }

    // `--` ends option parsing so filenames starting with `-` are treated as paths.
    let mut out = Vec::new();
    let mut err = Vec::new();
    let code = segment_example::run_cli(["--", "-dash_missing.wav"], &mut out, &mut err);
    let stderr = String::from_utf8_lossy(&err);
    assert_eq!(code, ExitCode::FAILURE);
    assert!(
        stderr.contains("error processing -dash_missing.wav"),
        "expected path error for -dash_missing.wav after `--`, got: {stderr}"
    );
    assert!(!stderr.contains("unrecognized option"));

    // `--` followed by a valid WAV succeeds.
    let wav_ok = std::env::temp_dir().join(format!(
        "silvasonic_dsp_double_dash_{}.wav",
        std::process::id()
    ));
    write_header_only_wav(&wav_ok, 1, 0);
    out.clear();
    err.clear();
    let code_ok = segment_example::run_cli(["--", &wav_ok.to_string_lossy()], &mut out, &mut err);
    let _ = std::fs::remove_file(&wav_ok);
    assert_eq!(
        code_ok,
        ExitCode::SUCCESS,
        "stderr: {}",
        String::from_utf8_lossy(&err)
    );
    assert_eq!(String::from_utf8(out).unwrap().lines().count(), 1);
}

#[cfg(unix)]
#[test]
fn non_utf8_os_arguments_exit_cleanly_without_panicking() {
    use std::ffi::OsStr;
    use std::os::unix::ffi::OsStrExt;
    use std::process::ExitCode;

    let bad = OsStr::from_bytes(b"\xff\xfe");
    let cases: [Vec<&OsStr>; 4] = [
        vec![bad],
        vec![OsStr::new("--min-frequency-hz"), bad, OsStr::new("x.wav")],
        vec![OsStr::new("--threshold-db"), bad, OsStr::new("x.wav")],
        vec![OsStr::new("--"), bad],
    ];
    for args in cases {
        let mut out = Vec::new();
        let mut err = Vec::new();
        let code = segment_example::run_cli(args, &mut out, &mut err);
        let stderr = String::from_utf8_lossy(&err);
        assert_eq!(code, ExitCode::FAILURE);
        assert!(
            stderr.contains("non-UTF-8"),
            "expected non-UTF-8 error message, got: {stderr}"
        );
        assert!(out.is_empty());
    }
}

#[test]
fn segment_example_binary_cli_end_to_end() {
    use std::process::Command;

    let bin = common::segment_example_bin();

    // 1. Valid 16-bit PCM WAV produces exit 0 and a matching single-line JSON report.
    let samples = common::lcg_noise(40_000, 707, 0.05);
    let pcm: Vec<i16> = samples
        .iter()
        .map(|&s| (s * 32_768.0_f32).round().clamp(-32768.0, 32767.0) as i16)
        .collect();
    let wav_guard = common::TempFileGuard(std::env::temp_dir().join(format!(
        "silvasonic_dsp_subproc_valid_{}.wav",
        std::process::id()
    )));
    write_test_wav_with_list_chunk(&wav_guard.0, &pcm);

    let ok_out = Command::new(&bin)
        .arg(&wav_guard.0)
        .output()
        .expect("spawn segment binary with valid WAV");
    assert!(
        ok_out.status.success(),
        "expected exit 0, got {:?}, stderr: {}",
        ok_out.status,
        String::from_utf8_lossy(&ok_out.stderr)
    );
    assert!(
        ok_out.stderr.is_empty(),
        "expected empty stderr on success, got: {}",
        String::from_utf8_lossy(&ok_out.stderr)
    );
    let stdout = String::from_utf8(ok_out.stdout).expect("valid UTF-8 stdout");
    let lines: Vec<&str> = stdout.lines().collect();
    assert_eq!(lines.len(), 1, "expected 1 JSON line, got: {stdout}");
    let parsed: SegmentOutput = serde_json::from_str(lines[0]).expect("valid JSON line");
    assert_eq!(parsed.file, wav_guard.0.to_string_lossy());
    assert_eq!(parsed.sample_rate, SAMPLE_RATE);
    assert_eq!(parsed.n_samples, pcm.len());
    assert_eq!(parsed.trigger_rule, TRIGGER_RULE);
    assert_eq!(parsed.min_frequency_hz, 15_000.0);
    assert_eq!(parsed.threshold_db, 23.0);

    let direct_samples: Vec<f32> = pcm.iter().map(|&s| f32::from(s) / 32_768.0_f32).collect();
    let mel = mel_power(&direct_samples).unwrap();
    let starts = window_starts(mel.n_frames(), STEP_FRAMES).unwrap();
    let fl = frame_levels(&mel, 15_000.0).unwrap();
    let wl = window_levels(&fl, &starts).unwrap();
    assert_eq!(parsed.n_frames, mel.n_frames());
    assert_eq!(parsed.window_starts, starts);
    for (got, exp) in parsed.window_levels_db.iter().zip(&wl) {
        assert!((got - exp).abs() < 1e-5, "got {got}, exp {exp}");
    }

    // 2. `--help` exits 0 and prints usage to stderr.
    let help_out = Command::new(&bin)
        .arg("--help")
        .output()
        .expect("spawn segment binary with --help");
    assert!(help_out.status.success());
    assert!(help_out.stdout.is_empty());
    let help_err = String::from_utf8_lossy(&help_out.stderr);
    assert!(
        help_err.contains("Usage: segment"),
        "unexpected --help stderr: {help_err}"
    );

    // 3. Unknown flag exits non-zero with unrecognized-option error.
    let bad_flag_out = Command::new(&bin)
        .args(["--unknown-flag", "missing.wav"])
        .output()
        .expect("spawn segment binary with unknown flag");
    assert_eq!(bad_flag_out.status.code(), Some(1));
    assert!(bad_flag_out.stdout.is_empty());
    let bad_flag_err = String::from_utf8_lossy(&bad_flag_out.stderr);
    assert!(
        bad_flag_err.contains("unrecognized option: --unknown-flag"),
        "unexpected unknown-flag stderr: {bad_flag_err}"
    );

    // 4. Non-UTF-8 OS argument exits cleanly with status 1 (no panic in main).
    #[cfg(unix)]
    {
        use std::ffi::OsStr;
        use std::os::unix::ffi::OsStrExt;

        let non_utf8_out = Command::new(&bin)
            .arg(OsStr::from_bytes(b"\xff\xfe"))
            .output()
            .expect("spawn segment binary with non-UTF-8 arg");
        assert_eq!(non_utf8_out.status.code(), Some(1));
        assert!(non_utf8_out.stdout.is_empty());
        let non_utf8_err = String::from_utf8_lossy(&non_utf8_out.stderr);
        assert!(
            non_utf8_err.contains("non-UTF-8"),
            "expected non-UTF-8 error on stderr, got: {non_utf8_err}"
        );
        assert!(
            !non_utf8_err.contains("panicked"),
            "main() panicked on non-UTF-8 argv: {non_utf8_err}"
        );
    }
}
