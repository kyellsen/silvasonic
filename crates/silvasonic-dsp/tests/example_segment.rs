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

#[cfg(target_os = "linux")]
fn vm_peak_kib() -> Option<u64> {
    let status = std::fs::read_to_string("/proc/self/status").ok()?;
    for line in status.lines() {
        if let Some(rest) = line.strip_prefix("VmPeak:") {
            return rest.split_whitespace().next()?.parse::<u64>().ok();
        }
    }
    None
}

#[test]
fn truncated_wav_with_max_data_size_and_huge_channels_do_not_oom() {
    #[cfg(target_os = "linux")]
    let peak_before = vm_peak_kib().expect("read VmPeak");

    let max_data_path = std::env::temp_dir().join(format!(
        "silvasonic_dsp_trunc_maxdata_{}.wav",
        std::process::id()
    ));
    write_header_only_wav(&max_data_path, 1, u32::MAX);
    let line = segment_example::process_file(&max_data_path.to_string_lossy(), 15_000.0, 23.0)
        .expect("truncated header-only WAV should yield 0 samples without OOM");
    let _ = std::fs::remove_file(&max_data_path);
    let parsed: SegmentOutput = serde_json::from_str(&line).expect("valid JSON");
    assert_eq!(parsed.n_samples, 0);
    assert_eq!(parsed.n_frames, 1);

    let max_ch_path = std::env::temp_dir().join(format!(
        "silvasonic_dsp_trunc_maxch_{}.wav",
        std::process::id()
    ));
    write_header_only_wav(&max_ch_path, u16::MAX, u32::MAX);
    let line_ch = segment_example::process_file(&max_ch_path.to_string_lossy(), 15_000.0, 23.0)
        .expect("huge-channel header-only WAV should not OOM");
    let _ = std::fs::remove_file(&max_ch_path);
    let parsed_ch: SegmentOutput = serde_json::from_str(&line_ch).expect("valid JSON");
    assert_eq!(parsed_ch.n_samples, 0);

    // Neither 44-byte truncated header may trigger a multi-hundred-MiB upfront allocation.
    #[cfg(target_os = "linux")]
    {
        let peak_after = vm_peak_kib().expect("read VmPeak");
        let growth_kib = peak_after.saturating_sub(peak_before);
        assert!(
            growth_kib < 64 * 1024,
            "header-only truncated WAV grew VmPeak by {growth_kib} KiB (>= 64 MiB)"
        );
    }
}
