#![allow(clippy::field_reassign_with_default)]
//! Comprehensive integration and stress tests for `silvasonic-recorder`.

use std::os::unix::net::UnixDatagram;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::AtomicBool;
use std::sync::Arc;
use std::thread;
use std::time::Duration;

use serde_json::json;
use silvasonic_recorder::capture::{
    mock_sine_sample_i16, mock_sine_sample_i24, mock_sine_sample_i32, InjectedXrun,
};
use silvasonic_recorder::config::{OutputFormat, RecorderConfig, SampleFormat};
use silvasonic_recorder::durable::{init_workspace, is_valid_segment_filename, rescue_orphans};
use silvasonic_recorder::ffi_flac::FlacEncoder;
use silvasonic_recorder::pipeline::{run_pipeline_once, run_pipeline_once_with_hooks};
use silvasonic_recorder::stats::RecordingStats;
use silvasonic_recorder::status::StatusTracker;
use silvasonic_recorder::wav::read_wav_file;

fn bin_path() -> &'static str {
    env!("CARGO_BIN_EXE_silvasonic-recorder")
}

#[allow(clippy::too_many_arguments)]
fn write_native_test_config(
    data_root: &Path,
    instance_id: &str,
    workspace_name: &str,
    sample_rate_hz: u32,
    processed_enabled: bool,
    segment_duration_s: u32,
    heartbeat_interval_s: f64,
    stall_timeout_s: f64,
) -> PathBuf {
    let cfg_dir = data_root.join("config/recorder");
    std::fs::create_dir_all(&cfg_dir).expect("create config/recorder dir");
    let cfg_path = cfg_dir.join(format!("{instance_id}.json"));
    let doc = json!({
        "contract_version": 1,
        "revision": 1,
        "instance_id": instance_id,
        "profile_slug": "integration_test",
        "workspace_name": workspace_name,
        "device": {
            "kind": "alsa",
            "alsa_device": "hw:0,0"
        },
        "audio": {
            "sample_rate_hz": sample_rate_hz,
            "channels": 1,
            "sample_format": "S16LE"
        },
        "processing": {
            "gain_db": 0.0
        },
        "stream": {
            "raw_enabled": true,
            "processed_enabled": processed_enabled,
            "segment_duration_s": segment_duration_s
        },
        "output_format": "flac",
        "flac_compression_level": 5,
        "heartbeat_interval_s": heartbeat_interval_s,
        "ring_buffer_s": 5,
        "stall_timeout_s": stall_timeout_s
    });
    std::fs::write(&cfg_path, serde_json::to_vec_pretty(&doc).unwrap())
        .expect("write native test config");
    cfg_path
}

fn verify_flac_with_cli(path: &Path) {
    let out = Command::new("flac")
        .args(["-t", "-s", "--"])
        .arg(path)
        .output()
        .expect("flac CLI must be available on host for test verification");
    assert!(
        out.status.success(),
        "flac -t failed on {}: {}",
        path.display(),
        String::from_utf8_lossy(&out.stderr)
    );
}

fn decode_flac_to_pcm_i16(path: &Path) -> Vec<i16> {
    let out = Command::new("flac")
        .args([
            "-d",
            "-s",
            "-c",
            "--force-raw-format",
            "--endian=little",
            "--sign=signed",
            "--",
        ])
        .arg(path)
        .output()
        .expect("flac decode failed");
    assert!(
        out.status.success(),
        "flac -d failed on {}: {}",
        path.display(),
        String::from_utf8_lossy(&out.stderr)
    );
    out.stdout
        .chunks_exact(2)
        .map(|c| i16::from_le_bytes([c[0], c[1]]))
        .collect()
}

fn decode_flac_to_pcm_i24(path: &Path) -> Vec<i32> {
    let out = Command::new("flac")
        .args([
            "-d",
            "-s",
            "-c",
            "--force-raw-format",
            "--endian=little",
            "--sign=signed",
            "--",
        ])
        .arg(path)
        .output()
        .expect("flac 24-bit decode failed");
    assert!(
        out.status.success(),
        "flac -d failed on {}: {}",
        path.display(),
        String::from_utf8_lossy(&out.stderr)
    );
    out.stdout
        .chunks_exact(3)
        .map(|c| {
            let sign = if c[2] & 0x80 != 0 { 0xFF } else { 0x00 };
            i32::from_le_bytes([c[0], c[1], c[2], sign])
        })
        .collect()
}

fn parse_stamp_secs(filename: &str) -> i64 {
    // Parse YYYY-MM-DDTHH-MM-SSZ prefix into seconds since start of day for delta checks
    let stamp = filename.split('_').next().unwrap();
    let time_part = stamp.split('T').nth(1).unwrap().trim_end_matches('Z');
    let mut parts = time_part.split('-').map(|p| p.parse::<i64>().unwrap());
    let h = parts.next().unwrap();
    let m = parts.next().unwrap();
    let s = parts.next().unwrap();
    h * 3600 + m * 60 + s
}

#[test]
fn gapless_384khz_dual_stream_flac_bit_exact() {
    let dir = tempfile::tempdir().expect("tempdir");
    init_workspace(dir.path()).expect("init workspace");

    let mut cfg = RecorderConfig::default();
    cfg.workspace = dir.path().to_path_buf();
    cfg.mock_source = true;
    cfg.fast_mock = true;
    cfg.sample_rate_hz = 384_000;
    cfg.capture_channels = 1;
    cfg.output_channels = 1;
    cfg.sample_format = SampleFormat::S16LE;
    cfg.gain_db = 12.0;
    cfg.raw_enabled = true;
    cfg.processed_enabled = true;
    cfg.segment_duration_s = 2;
    cfg.output_format = OutputFormat::Flac;
    cfg.oneshot_segments = Some(3);

    let status = StatusTracker::new("mic-test".to_string(), 1);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));

    run_pipeline_once(&cfg, &status, &stats, &stop).expect("pipeline run");
    assert_eq!(stats.total_promoted(), 6, "3 raw + 3 processed promotions");

    let mut raw_files: Vec<_> = std::fs::read_dir(dir.path().join("data/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .collect();
    let mut proc_files: Vec<_> = std::fs::read_dir(dir.path().join("data/processed"))
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .collect();
    raw_files.sort();
    proc_files.sort();

    assert_eq!(raw_files.len(), 3, "expected 3 exact raw segments");
    assert_eq!(proc_files.len(), 3, "expected 3 exact processed segments");
    let raw_names: Vec<String> = raw_files
        .iter()
        .map(|p| p.file_name().unwrap().to_string_lossy().into_owned())
        .collect();
    let proc_names: Vec<String> = proc_files
        .iter()
        .map(|p| p.file_name().unwrap().to_string_lossy().into_owned())
        .collect();
    assert_eq!(
        raw_names, proc_names,
        "raw and processed segment names must match 1:1"
    );

    // Verify filename contract, 8-digit sequence padding, and +2s timestamp progression
    for (seq, name) in raw_names.iter().enumerate() {
        assert!(is_valid_segment_filename(name), "invalid name: {name}");
        assert!(
            name.contains(&format!("_{seq:08}")),
            "expected 8-digit seq {seq:08} in {name}"
        );
    }
    for pair in raw_names.windows(2) {
        let delta = (parse_stamp_secs(&pair[1]) - parse_stamp_secs(&pair[0])).rem_euclid(86_400);
        assert_eq!(
            delta, 2,
            "segment timestamps must advance by 2s: {} -> {}",
            pair[0], pair[1]
        );
    }

    // .buffer must be empty
    for stream in ["raw", "processed"] {
        let left: Vec<_> = std::fs::read_dir(dir.path().join(".buffer").join(stream))
            .unwrap()
            .flatten()
            .collect();
        assert!(left.is_empty(), ".buffer/{stream} not empty: {left:?}");
    }

    // Verify every FLAC with `flac -t` (checks STREAMINFO total_samples + MD5!) and Vorbis tags
    let mut joined_raw = Vec::new();
    for p in &raw_files {
        verify_flac_with_cli(p);
        let bytes = std::fs::read(p).unwrap();
        assert!(
            bytes
                .windows(b"SILVASONIC_STREAM=raw".len())
                .any(|w| w == b"SILVASONIC_STREAM=raw"),
            "missing SILVASONIC_STREAM=raw tag in {}",
            p.display()
        );
        let pcm = decode_flac_to_pcm_i16(p);
        assert_eq!(pcm.len(), 2 * 384_000);
        joined_raw.extend_from_slice(&pcm);
    }

    let mut joined_proc = Vec::new();
    for p in &proc_files {
        verify_flac_with_cli(p);
        let bytes = std::fs::read(p).unwrap();
        assert!(
            bytes
                .windows(b"SILVASONIC_STREAM=processed".len())
                .any(|w| w == b"SILVASONIC_STREAM=processed"),
            "missing SILVASONIC_STREAM=processed tag in {}",
            p.display()
        );
        let pcm = decode_flac_to_pcm_i16(p);
        assert_eq!(pcm.len(), 2 * 48_000);
        joined_proc.extend_from_slice(&pcm);
    }

    // Processed stream has +12 dB gain (3.981x) applied to 0.25*32767 = 8192 -> peak ~32612
    // (0 dB would give ~8192; wrong /10 formula would hard-clip into a square wave)
    let mid_proc = &joined_proc[48_000..96_000];
    let proc_peak = mid_proc.iter().map(|&s| i32::from(s).abs()).max().unwrap();
    assert!(
        proc_peak > 30_000 && proc_peak <= 32_768,
        "expected +12 dB processed peak ~32600, got {proc_peak}"
    );
    let clipped_count = mid_proc
        .iter()
        .filter(|&&s| s == i16::MAX || s == i16::MIN)
        .count();
    assert!(
        clipped_count < 100,
        "processed +12 dB 0.25-FS sine should not hard-clip (clipped={clipped_count})"
    );

    // Bit-exact verification of all 6 seconds (2,304,000 samples) against exact sine formula
    assert_eq!(joined_raw.len(), 3 * 2 * 384_000);
    for (idx, &sample) in joined_raw.iter().enumerate() {
        let expected = mock_sine_sample_i16(idx as u64, 384_000);
        assert_eq!(
            sample, expected,
            "sample mismatch at frame {idx}: got {sample}, expected {expected}"
        );
    }
}

#[test]
fn s24le_384khz_flac_bit_exact() {
    let dir = tempfile::tempdir().expect("tempdir");
    init_workspace(dir.path()).expect("init workspace");

    let mut cfg = RecorderConfig::default();
    cfg.workspace = dir.path().to_path_buf();
    cfg.mock_source = true;
    cfg.fast_mock = true;
    cfg.sample_rate_hz = 384_000;
    cfg.capture_channels = 1;
    cfg.output_channels = 1;
    cfg.sample_format = SampleFormat::S24LE;
    cfg.raw_enabled = true;
    cfg.processed_enabled = false;
    cfg.segment_duration_s = 1;
    cfg.output_format = OutputFormat::Flac;
    cfg.oneshot_segments = Some(1);

    let status = StatusTracker::new("mic-test".to_string(), 1);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));

    run_pipeline_once(&cfg, &status, &stats, &stop).expect("pipeline run");

    let raw_files: Vec<_> = std::fs::read_dir(dir.path().join("data/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .collect();
    assert_eq!(raw_files.len(), 1);
    verify_flac_with_cli(&raw_files[0]);

    let pcm = decode_flac_to_pcm_i24(&raw_files[0]);
    assert_eq!(pcm.len(), 384_000);
    for (idx, &s) in pcm.iter().enumerate() {
        assert_eq!(
            s,
            mock_sine_sample_i24(idx as u64, 384_000),
            "24-bit mismatch at frame {idx}"
        );
    }
}

#[test]
fn s32le_wav_and_flac_preserve_full_amplitude() {
    // 1. S32LE -> WAV must keep full 32-bit amplitude (no -48 dB >>8 shift)
    let dir_wav = tempfile::tempdir().expect("tempdir");
    init_workspace(dir_wav.path()).expect("init workspace");
    let mut cfg_wav = RecorderConfig::default();
    cfg_wav.workspace = dir_wav.path().to_path_buf();
    cfg_wav.mock_source = true;
    cfg_wav.fast_mock = true;
    cfg_wav.sample_rate_hz = 48_000;
    cfg_wav.sample_format = SampleFormat::S32LE;
    cfg_wav.raw_enabled = true;
    cfg_wav.processed_enabled = false;
    cfg_wav.segment_duration_s = 1;
    cfg_wav.output_format = OutputFormat::Wav;
    cfg_wav.oneshot_segments = Some(1);

    let status = StatusTracker::new("mic-test".to_string(), 1);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));
    run_pipeline_once(&cfg_wav, &status, &stats, &stop).expect("s32 wav run");

    let wav_file = std::fs::read_dir(dir_wav.path().join("data/raw"))
        .unwrap()
        .flatten()
        .next()
        .unwrap()
        .path();
    let wav = read_wav_file(&wav_file).unwrap();
    assert_eq!(wav.bits_per_sample, 32);
    assert_eq!(wav.samples.len(), 48_000);
    for (idx, &s) in wav.samples.iter().enumerate() {
        assert_eq!(s, mock_sine_sample_i32(idx as u64, 48_000));
    }

    // 2. S32LE -> FLAC shifts >>8 into 24-bit FLAC cleanly at full 24-bit amplitude
    let dir_flac = tempfile::tempdir().expect("tempdir");
    init_workspace(dir_flac.path()).expect("init workspace");
    let mut cfg_flac = cfg_wav;
    cfg_flac.workspace = dir_flac.path().to_path_buf();
    cfg_flac.output_format = OutputFormat::Flac;
    run_pipeline_once(&cfg_flac, &status, &stats, &stop).expect("s32 flac run");

    let flac_file = std::fs::read_dir(dir_flac.path().join("data/raw"))
        .unwrap()
        .flatten()
        .next()
        .unwrap()
        .path();
    verify_flac_with_cli(&flac_file);
    let pcm24 = decode_flac_to_pcm_i24(&flac_file);
    assert_eq!(pcm24.len(), 48_000);
    for (idx, &s) in pcm24.iter().enumerate() {
        assert_eq!(s, mock_sine_sample_i32(idx as u64, 48_000) >> 8);
    }
}

#[test]
fn rode_2_to_1_mono_downmix_preserves_channel_zero() {
    // Stereo mock puts 440 Hz on ch 0 and 1000 Hz inverted on ch 1, so picking
    // ch 1 or averaging would fail the exact 440 Hz sample comparison below.
    let dir = tempfile::tempdir().expect("tempdir");
    init_workspace(dir.path()).expect("init workspace");

    let mut cfg = RecorderConfig::default();
    cfg.workspace = dir.path().to_path_buf();
    cfg.mock_source = true;
    cfg.fast_mock = true;
    cfg.sample_rate_hz = 48_000;
    cfg.capture_channels = 2;
    cfg.output_channels = 1;
    cfg.sample_format = SampleFormat::S16LE;
    cfg.raw_enabled = true;
    cfg.processed_enabled = false;
    cfg.segment_duration_s = 2;
    cfg.output_format = OutputFormat::Flac;
    cfg.oneshot_segments = Some(1);

    let status = StatusTracker::new("mic-test".to_string(), 1);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));

    run_pipeline_once(&cfg, &status, &stats, &stop).expect("pipeline run");

    let raw_files: Vec<_> = std::fs::read_dir(dir.path().join("data/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .collect();
    assert_eq!(raw_files.len(), 1);
    verify_flac_with_cli(&raw_files[0]);
    let pcm = decode_flac_to_pcm_i16(&raw_files[0]);
    // Output must be 1 channel * 2 s * 48_000 = 96_000 samples
    assert_eq!(pcm.len(), 96_000);
    for (idx, &s) in pcm.iter().enumerate() {
        assert_eq!(s, mock_sine_sample_i16(idx as u64, 48_000));
    }
}

#[test]
fn wav_format_fallback_produces_finalized_riff() {
    let dir = tempfile::tempdir().expect("tempdir");
    init_workspace(dir.path()).expect("init workspace");

    let mut cfg = RecorderConfig::default();
    cfg.workspace = dir.path().to_path_buf();
    cfg.mock_source = true;
    cfg.fast_mock = true;
    cfg.sample_rate_hz = 48_000;
    cfg.capture_channels = 1;
    cfg.output_channels = 1;
    cfg.sample_format = SampleFormat::S16LE;
    cfg.raw_enabled = true;
    cfg.processed_enabled = false;
    cfg.segment_duration_s = 1;
    cfg.output_format = OutputFormat::Wav;
    cfg.oneshot_segments = Some(2);

    let status = StatusTracker::new("mic-test".to_string(), 1);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));

    run_pipeline_once(&cfg, &status, &stats, &stop).expect("pipeline run");

    let mut raw_files: Vec<_> = std::fs::read_dir(dir.path().join("data/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .collect();
    raw_files.sort();
    assert_eq!(raw_files.len(), 2);
    let mut global_idx = 0u64;
    for p in &raw_files {
        assert_eq!(p.extension().and_then(|e| e.to_str()), Some("wav"));
        let wav = read_wav_file(p).expect("valid wav");
        assert_eq!(wav.sample_rate_hz, 48_000);
        assert_eq!(wav.channels, 1);
        assert_eq!(wav.samples.len(), 48_000);
        for &s in &wav.samples {
            assert_eq!(
                s,
                i32::from(mock_sine_sample_i16(global_idx, 48_000)),
                "WAV sample mismatch at frame {global_idx}"
            );
            global_idx += 1;
        }
    }
}

#[test]
fn write_stall_absorbed_by_ring_buffer_zero_drops() {
    // Real-time 384 kHz capture with a 3-second artificial disk stall on segment 0
    // inside a 10-second ring buffer: must lose ZERO samples and produce gapless FLAC.
    let dir = tempfile::tempdir().expect("tempdir");
    init_workspace(dir.path()).expect("init workspace");

    let mut cfg = RecorderConfig::default();
    cfg.workspace = dir.path().to_path_buf();
    cfg.mock_source = true;
    cfg.fast_mock = false; // Real-time 384 kHz pacing!
    cfg.sample_rate_hz = 384_000;
    cfg.capture_channels = 1;
    cfg.output_channels = 1;
    cfg.sample_format = SampleFormat::S16LE;
    cfg.raw_enabled = true;
    cfg.processed_enabled = false;
    cfg.segment_duration_s = 1;
    cfg.ring_buffer_s = 10;
    cfg.output_format = OutputFormat::Flac;
    cfg.oneshot_segments = Some(5);
    cfg.inject_write_delay_ms = 3_000; // 3 s disk stall while 384 kHz keeps streaming!

    let status = StatusTracker::new("mic-test".to_string(), 1);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));

    run_pipeline_once(&cfg, &status, &stats, &stop).expect("pipeline survived write stall");

    let mut raw_files: Vec<_> = std::fs::read_dir(dir.path().join("data/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .collect();
    raw_files.sort();
    assert_eq!(raw_files.len(), 5);
    let stall_names: Vec<String> = raw_files
        .iter()
        .map(|p| p.file_name().unwrap().to_string_lossy().into_owned())
        .collect();
    for pair in stall_names.windows(2) {
        let delta = (parse_stamp_secs(&pair[1]) - parse_stamp_secs(&pair[0])).rem_euclid(86_400);
        assert_eq!(
            delta, 1,
            "write stall carried by ring buffer must keep monotonic +1s timestamps: {} -> {}",
            pair[0], pair[1]
        );
    }

    let mut joined = Vec::new();
    for p in &raw_files {
        verify_flac_with_cli(p);
        joined.extend_from_slice(&decode_flac_to_pcm_i16(p));
    }
    assert_eq!(joined.len(), 5 * 384_000);
    for (idx, &sample) in joined.iter().enumerate() {
        assert_eq!(
            sample,
            mock_sine_sample_i16(idx as u64, 384_000),
            "sample lost/shifted during write stall at frame {idx}"
        );
    }
}

#[test]
fn binary_clean_sigterm_drains_notifies_systemd_and_exits_zero() {
    let dir = tempfile::tempdir().expect("tempdir");
    let data_root = dir.path().join("data-root");
    let rt_dir = dir.path().join("runtime");
    std::fs::create_dir_all(&data_root).unwrap();
    std::fs::create_dir_all(&rt_dir).unwrap();
    let cfg_path = write_native_test_config(
        &data_root,
        "mic-sigterm",
        "ws-sigterm",
        48_000,
        true,
        1,
        1.0,
        5.0,
    );
    let ws = data_root.join("recorder/ws-sigterm");

    let notify_sock_path = dir.path().join("systemd-notify.sock");
    let notify_recv = UnixDatagram::bind(&notify_sock_path).expect("bind notify socket");
    notify_recv.set_nonblocking(true).unwrap();

    let child = Command::new(bin_path())
        .args([
            "run",
            "--instance",
            "mic-sigterm",
            "--config",
            cfg_path.to_str().unwrap(),
        ])
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_DATA_ROOT", &data_root)
        .env("SILVASONIC_RUNTIME_PATH", &rt_dir)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150")
        .env("NOTIFY_SOCKET", &notify_sock_path)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn recorder");

    // Wait until at least 2 raw FLAC segments exist
    let raw_dir = ws.join("data/raw");
    let deadline = std::time::Instant::now() + Duration::from_secs(10);
    while std::time::Instant::now() < deadline {
        let count = std::fs::read_dir(&raw_dir)
            .map(|rd| rd.flatten().count())
            .unwrap_or(0);
        if count >= 2 {
            break;
        }
        thread::sleep(Duration::from_millis(100));
    }

    // Send SIGTERM
    unsafe {
        libc::kill(child.id() as libc::pid_t, libc::SIGTERM);
    }
    let output = child.wait_with_output().expect("wait child");
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        output.status.success(),
        "expected exit 0 on SIGTERM, got {:?}:\n{stdout}",
        output.status
    );
    assert!(
        stdout.contains("\"recording.final_summary\""),
        "expected final_summary in stdout:\n{stdout}"
    );

    // Collect sd_notify datagrams: must see READY=1, WATCHDOG=1, STOPPING=1
    let mut notifications = Vec::new();
    let mut buf = [0u8; 128];
    while let Ok(n) = notify_recv.recv(&mut buf) {
        notifications.push(String::from_utf8_lossy(&buf[..n]).into_owned());
    }
    assert!(
        notifications.iter().any(|m| m == "READY=1"),
        "missing READY=1 in {notifications:?}"
    );
    assert!(
        notifications.iter().any(|m| m == "WATCHDOG=1"),
        "missing WATCHDOG=1 in {notifications:?}"
    );
    assert!(
        notifications.iter().any(|m| m == "STOPPING=1"),
        "missing STOPPING=1 in {notifications:?}"
    );

    // Every line on stdout must be valid JSON
    for line in stdout.lines().filter(|l| !l.trim().is_empty()) {
        let parsed: serde_json::Value = serde_json::from_str(line)
            .unwrap_or_else(|e| panic!("non-JSON stdout line ({e}): {line}"));
        assert!(parsed.get("event").is_some());
        assert!(parsed.get("level").is_some());
        assert!(parsed.get("timestamp").is_some());
    }

    // Buffer must be empty and all promoted FLAC files must pass `flac -t`
    for stream in ["raw", "processed"] {
        let left: Vec<_> = std::fs::read_dir(ws.join(".buffer").join(stream))
            .unwrap()
            .flatten()
            .collect();
        assert!(left.is_empty(), ".buffer/{stream} not empty after SIGTERM");
        let files: Vec<_> = std::fs::read_dir(ws.join("data").join(stream))
            .unwrap()
            .flatten()
            .map(|e| e.path())
            .collect();
        assert!(files.len() >= 2, "expected >=2 {stream} segments");
        for p in &files {
            verify_flac_with_cli(p);
        }
    }
}

#[test]
fn processed_only_mode_with_mock_file_leaves_raw_empty() {
    // Migrated from services/recorder/tests/integration/test_pipeline_e2e.py::test_processed_only_mode
    // and mirrors tests/system/test_birdnet_full_pipeline.py.
    let dir = tempfile::tempdir().expect("tempdir");
    init_workspace(dir.path()).expect("init workspace");

    let fixture_wav = dir.path().join("loop_input.wav");
    {
        let mut w = silvasonic_recorder::wav::WavWriter::create(
            &fixture_wav,
            48_000,
            1,
            SampleFormat::S16LE,
        )
        .expect("create fixture wav");
        let samples: Vec<i32> = (0..24_000)
            .map(|i| i32::from(mock_sine_sample_i16(i, 48_000)))
            .collect();
        w.write_interleaved(&samples).expect("write fixture");
        w.finish().expect("finish fixture");
    }

    let cfg = RecorderConfig {
        workspace: dir.path().to_path_buf(),
        mock_source: true,
        mock_file: Some(fixture_wav),
        fast_mock: true,
        sample_rate_hz: 48_000,
        capture_channels: 1,
        output_channels: 1,
        sample_format: SampleFormat::S16LE,
        raw_enabled: false,
        processed_enabled: true,
        segment_duration_s: 1,
        output_format: OutputFormat::Flac,
        oneshot_segments: Some(2),
        ..Default::default()
    };

    let status = StatusTracker::new("mic-test".to_string(), 1);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));
    run_pipeline_once(&cfg, &status, &stats, &stop).expect("processed-only run");

    let raw_files: Vec<_> = std::fs::read_dir(dir.path().join("data/raw"))
        .unwrap()
        .flatten()
        .collect();
    assert!(
        raw_files.is_empty(),
        "data/raw must be empty in processed-only mode"
    );

    let proc_files: Vec<_> = std::fs::read_dir(dir.path().join("data/processed"))
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .collect();
    assert_eq!(proc_files.len(), 2);
    for p in &proc_files {
        verify_flac_with_cli(p);
        let pcm = decode_flac_to_pcm_i16(p);
        assert_eq!(pcm.len(), 48_000);
    }
    for stream in ["raw", "processed"] {
        assert_eq!(
            std::fs::read_dir(dir.path().join(".buffer").join(stream))
                .unwrap()
                .flatten()
                .count(),
            0
        );
    }
}

#[test]
fn mock_sine_and_mock_file_pace_in_real_time() {
    // Migrated from services/recorder/tests/integration/test_mock_real_time.py (gate run 32):
    // Without --fast-mock, both synthetic sine and looped mock WAV files must pace at ~1x
    // real time rather than bursting segments as fast as CPU/disk allows.
    let dir = tempfile::tempdir().expect("tempdir");
    let fixture_wav = dir.path().join("loop.wav");
    {
        let mut w = silvasonic_recorder::wav::WavWriter::create(
            &fixture_wav,
            48_000,
            1,
            SampleFormat::S16LE,
        )
        .expect("create fixture wav");
        let samples: Vec<i32> = (0..12_000)
            .map(|i| i32::from(mock_sine_sample_i16(i, 48_000)))
            .collect();
        w.write_interleaved(&samples).expect("write");
        w.finish().expect("finish");
    }

    for (label, mock_file) in [("sine", None), ("file", Some(fixture_wav))] {
        let ws = dir.path().join(label);
        init_workspace(&ws).expect("init workspace");
        let cfg = RecorderConfig {
            workspace: ws.clone(),
            mock_source: true,
            mock_file,
            fast_mock: false, // real-time pacing!
            sample_rate_hz: 48_000,
            segment_duration_s: 1,
            raw_enabled: false,
            processed_enabled: true,
            oneshot_segments: Some(2),
            ..Default::default()
        };
        let status = StatusTracker::new("mic-test".to_string(), 1);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let stop = Arc::new(AtomicBool::new(false));

        let t0 = std::time::Instant::now();
        run_pipeline_once(&cfg, &status, &stats, &stop).expect("real-time mock run");
        let elapsed_s = t0.elapsed().as_secs_f64();
        assert!(
            (1.6..=4.0).contains(&elapsed_s),
            "mock '{label}' for 2x1s segments must pace near real time (~2.0s), took {elapsed_s:.2}s"
        );
        let proc_files: Vec<_> = std::fs::read_dir(ws.join("data/processed"))
            .unwrap()
            .flatten()
            .collect();
        assert_eq!(
            proc_files.len(),
            2,
            "mock '{label}' produced wrong segment count"
        );
    }
}

#[test]
fn r1_killed_mid_segment_flac_is_rescued_and_decodes_cleanly() {
    let dir = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    init_workspace(dir.path()).expect("init workspace");

    let part = dir.path().join(".buffer/raw/1a2b3c4d_00000000.part.flac");
    let mut enc = FlacEncoder::create(
        &part,
        48_000,
        1,
        16,
        5,
        480_000,
        &[("SILVASONIC_STREAM", "raw")],
    )
    .expect("create flac encoder");
    // Write 7 s of a 10 s segment, then simulate SIGKILL (no finish, no Drop, no xattr).
    let samples: Vec<i32> = (0..7 * 48_000u64)
        .map(|i| i32::from(mock_sine_sample_i16(i, 48_000)))
        .collect();
    enc.write_interleaved(&samples).expect("write samples");
    std::mem::forget(enc);

    assert!(
        std::fs::metadata(&part).unwrap().len() > 100_000,
        "partial FLAC should hold audio on disk before rescue"
    );

    rescue_orphans(dir.path());

    let buf_left: Vec<_> = std::fs::read_dir(dir.path().join(".buffer/raw"))
        .unwrap()
        .flatten()
        .collect();
    assert!(
        buf_left.is_empty(),
        ".buffer/raw must be drained: {buf_left:?}"
    );

    let promoted: Vec<_> = std::fs::read_dir(dir.path().join("data/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .collect();
    assert_eq!(
        promoted.len(),
        1,
        "killed mid-segment FLAC must be promoted into data/raw"
    );
    let rescued_path = &promoted[0];
    let rescued_name = rescued_path.file_name().unwrap().to_string_lossy();
    assert!(
        is_valid_segment_filename(&rescued_name),
        "rescued filename must match segment contract: {rescued_name}"
    );
    assert!(
        rescued_name.contains("_10s_1a2b3c4d_00000000"),
        "rescued filename must retain duration/run_id/seq: {rescued_name}"
    );

    // Must be finalized as a valid FLAC passing strict `flac -t` and clean `flac -d`.
    verify_flac_with_cli(rescued_path);
    let decoded = decode_flac_to_pcm_i16(rescued_path);
    assert!(
        decoded.len() > 6 * 48_000,
        "rescued audio should retain >6s of frames, got {}",
        decoded.len()
    );
    for (idx, &sample) in decoded.iter().enumerate() {
        assert_eq!(
            sample,
            mock_sine_sample_i16(idx as u64, 48_000),
            "decoded rescued sample mismatch at frame {idx}"
        );
    }
}

#[test]
fn r1_partial_flac_without_derivable_name_is_kept_in_recovered_dir() {
    let dir = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    init_workspace(dir.path()).expect("init workspace");

    let write_unnameable = |workspace: &Path| {
        let part = workspace.join(".buffer/raw/stray_audio.part.flac");
        let mut enc =
            FlacEncoder::create(&part, 48_000, 1, 16, 5, 0, &[]).expect("create unnameable flac");
        let samples: Vec<i32> = (0..3 * 48_000u64)
            .map(|i| i32::from(mock_sine_sample_i16(i, 48_000)))
            .collect();
        enc.write_interleaved(&samples).expect("write samples");
        std::mem::forget(enc);
    };

    write_unnameable(dir.path());
    rescue_orphans(dir.path());

    assert_eq!(
        std::fs::read_dir(dir.path().join(".buffer/raw"))
            .unwrap()
            .flatten()
            .count(),
        0
    );
    assert_eq!(
        std::fs::read_dir(dir.path().join("data/raw"))
            .unwrap()
            .flatten()
            .count(),
        0,
        "unnameable orphan must not be promoted into data/raw"
    );

    let recovered_dir = dir.path().join("data/recovered");
    let first_files: Vec<_> = std::fs::read_dir(&recovered_dir)
        .expect("data/recovered must exist")
        .flatten()
        .map(|e| e.path())
        .collect();
    assert_eq!(first_files.len(), 1);
    verify_flac_with_cli(&first_files[0]);
    let pcm = decode_flac_to_pcm_i16(&first_files[0]);
    assert!(pcm.len() > 2 * 48_000);
    for (idx, &sample) in pcm.iter().enumerate() {
        assert_eq!(sample, mock_sine_sample_i16(idx as u64, 48_000));
    }

    // A second unnameable file with the same original name gets its own unique name.
    write_unnameable(dir.path());
    rescue_orphans(dir.path());
    let second_files: Vec<_> = std::fs::read_dir(&recovered_dir)
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .collect();
    assert_eq!(
        second_files.len(),
        2,
        "second unnameable rescue must not overwrite first"
    );
    for p in &second_files {
        verify_flac_with_cli(p);
    }
}

#[test]
fn r1_partial_file_without_xattr_survives_and_only_empty_is_deleted() {
    let dir = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    init_workspace(dir.path()).expect("init workspace");

    let non_empty = dir
        .path()
        .join(".buffer/processed/ab12cd34_00000005.part.flac");
    let empty = dir
        .path()
        .join(".buffer/processed/ab12cd34_00000006.part.flac");
    std::fs::write(&non_empty, b"truncated-header-bytes").unwrap();
    std::fs::write(&empty, b"").unwrap();

    rescue_orphans(dir.path());

    assert!(!empty.exists(), "0-byte file must be removed");
    assert!(!non_empty.exists(), "rescued file must leave .buffer");
    let recovered_files: Vec<_> = std::fs::read_dir(dir.path().join("data/recovered"))
        .expect("data/recovered must exist")
        .flatten()
        .map(|e| e.path())
        .collect();
    assert_eq!(recovered_files.len(), 1);
    assert_eq!(
        std::fs::read(&recovered_files[0]).unwrap(),
        b"truncated-header-bytes"
    );
}

#[test]
fn r2_writer_rename_failure_ends_fast_with_real_error_on_both_streams() {
    for (label, raw_enabled, processed_enabled, broken_dir) in [
        ("raw", true, false, "data/raw"),
        ("processed", true, true, "data/processed"),
    ] {
        // The limit is on the Recorder, not on the machine's load: a delay in the
        // code misses it every time, a scheduling pause does not.
        let mut measured = Vec::new();
        for attempt in 1..=3 {
            let dir =
                tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
            init_workspace(dir.path()).expect("init workspace");
            std::fs::remove_dir(dir.path().join(broken_dir)).unwrap();
            std::fs::write(dir.path().join(broken_dir), b"not a directory").unwrap();

            let cfg = RecorderConfig {
                workspace: dir.path().to_path_buf(),
                mock_source: true,
                fast_mock: false,
                sample_rate_hz: 48_000,
                capture_channels: 1,
                output_channels: 1,
                sample_format: SampleFormat::S16LE,
                raw_enabled,
                processed_enabled,
                segment_duration_s: 1,
                output_format: OutputFormat::Flac,
                stall_timeout_s: 15.0,
                ..Default::default()
            };
            let status = StatusTracker::new("mic-test".to_string(), 1);
            let stats = Arc::new(RecordingStats::new(300.0, 300.0));
            let stop = Arc::new(AtomicBool::new(false));

            let t0 = std::time::Instant::now();
            let err = run_pipeline_once(&cfg, &status, &stats, &stop)
                .expect_err(&format!("{label}: rename failure must fail the run"));
            let elapsed = t0.elapsed().as_secs_f64();

            assert!(
                !err.contains("pipeline stalled"),
                "{label}: real rename error must not be masked by stall timeout: {err}"
            );
            assert!(
                err.contains("rename") || err.contains("Not a directory"),
                "{label}: expected real rename error, got: {err}"
            );
            measured.push(elapsed);
            if elapsed < 2.5 {
                break;
            }
            assert!(
                attempt < 3,
                "{label}: dead writer must stop run within 1s of failure (took {measured:?}s across 3 attempts, limit 2.5s, err={err})"
            );
        }
    }
}

#[test]
fn r2_rlimit_fsize_fails_fast_with_real_error_and_nonzero_exit() {
    // The limit is on the Recorder, not on the machine's load: a delay in the
    // code misses it every time, a scheduling pause does not.
    let mut measured = Vec::new();
    for attempt in 1..=3 {
        let dir = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
        let data_root = dir.path().join("data-root");
        let rt_dir = dir.path().join("runtime");
        std::fs::create_dir_all(&data_root).unwrap();
        std::fs::create_dir_all(&rt_dir).unwrap();
        let cfg_path = write_native_test_config(
            &data_root,
            "mic-fsize",
            "ws-fsize",
            384_000,
            false,
            1,
            10.0,
            20.0,
        );

        let mut cmd = Command::new(bin_path());
        cmd.args([
            "run",
            "--instance",
            "mic-fsize",
            "--config",
            cfg_path.to_str().unwrap(),
        ])
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_DATA_ROOT", &data_root)
        .env("SILVASONIC_RUNTIME_PATH", &rt_dir)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_FAST_MOCK", "1")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150");
        // Apply a 16 KiB RLIMIT_FSIZE to the child process (requires no root).
        // SAFETY: `setrlimit` is async-signal-safe and operates only on the child before exec.
        unsafe {
            cmd.pre_exec(|| {
                let lim = libc::rlimit {
                    rlim_cur: 16_384,
                    rlim_max: 16_384,
                };
                if libc::setrlimit(libc::RLIMIT_FSIZE, &lim) != 0 {
                    return Err(std::io::Error::last_os_error());
                }
                Ok(())
            });
        }

        let t0 = std::time::Instant::now();
        let output = cmd.output().expect("spawn child under RLIMIT_FSIZE");
        let elapsed = t0.elapsed().as_secs_f64();
        let stdout = String::from_utf8_lossy(&output.stdout);

        assert_eq!(
            output.status.code(),
            Some(12),
            "process must exit 12 (write failure) on RLIMIT_FSIZE: {:?}\nstdout:\n{stdout}",
            output.status
        );
        assert!(
            !stdout.contains("pipeline stalled"),
            "real write error must not be masked by stall timeout:\n{stdout}"
        );
        assert!(
            stdout.contains("\"level\":\"error\"")
                && (stdout.contains("FLAC")
                    || stdout.contains("File too large")
                    || stdout.contains("write")),
            "stdout JSON log must record the real writer error:\n{stdout}"
        );
        let writer_failed_lines: Vec<&str> = stdout
            .lines()
            .filter(|l| l.contains("\"event\":\"pipeline.writer_failed\""))
            .collect();
        assert_eq!(
            writer_failed_lines.len(),
            1,
            "each failed attempt must emit pipeline.writer_failed exactly once (rev3-F5), got {writer_failed_lines:?}\nstdout:\n{stdout}"
        );
        assert!(
            writer_failed_lines[0].contains("\"stream\":\"raw\""),
            "single pipeline.writer_failed log must retain the stream field: {}",
            writer_failed_lines[0]
        );
        measured.push(elapsed);
        if elapsed < 2.0 {
            break;
        }
        assert!(
            attempt < 3,
            "RLIMIT_FSIZE failure must end within 2s (took {measured:?}s across 3 attempts)\nstdout:\n{stdout}"
        );
    }
}

#[test]
fn r3_ring_overflow_cuts_segment_and_never_splices_audio() {
    // 1 s ring buffer with a 2.5 s disk stall on segment 0 (2 s segments at 48 kHz):
    // ring MUST overflow during the stall, and no promoted segment may contain a
    // silent splice across the dropped samples.
    let dir = tempfile::tempdir().expect("tempdir");
    init_workspace(dir.path()).expect("init workspace");

    let cfg = RecorderConfig {
        workspace: dir.path().to_path_buf(),
        mock_source: true,
        fast_mock: false,
        sample_rate_hz: 48_000,
        capture_channels: 1,
        output_channels: 1,
        sample_format: SampleFormat::S16LE,
        raw_enabled: true,
        processed_enabled: false,
        segment_duration_s: 2,
        ring_buffer_s: 1,
        output_format: OutputFormat::Flac,
        oneshot_segments: Some(3), // 6 s total captured (288_000 frames)
        inject_write_delay_ms: 2_500,
        stall_timeout_s: 20.0,
        ..Default::default()
    };

    let status = StatusTracker::new("mic-test".to_string(), 1);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));
    run_pipeline_once(&cfg, &status, &stats, &stop).expect("pipeline run");

    let mut raw_files: Vec<_> = std::fs::read_dir(dir.path().join("data/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .collect();
    raw_files.sort();
    assert!(
        raw_files.len() >= 3,
        "expected overflow to split segment around gap, got {} files",
        raw_files.len()
    );

    let total_captured_frames = 3 * 2 * 48_000usize;
    let mut total_recorded_frames = 0usize;
    let mut search_from = 0usize;

    for p in &raw_files {
        verify_flac_with_cli(p);
        let pcm = decode_flac_to_pcm_i16(p);
        assert!(!pcm.is_empty());
        total_recorded_frames += pcm.len();

        // Find the exact capture frame index where this segment starts, then verify
        // EVERY sample in this segment is contiguous (zero silent splices inside!).
        let probe_len = pcm.len().min(64);
        let base_idx = (search_from..=total_captured_frames.saturating_sub(probe_len))
            .find(|&start| {
                (0..probe_len).all(|k| pcm[k] == mock_sine_sample_i16((start + k) as u64, 48_000))
            })
            .unwrap_or_else(|| {
                panic!(
                    "segment {} does not start with valid mock sine from {search_from}",
                    p.display()
                )
            });

        for (i, &sample) in pcm.iter().enumerate() {
            let expected = mock_sine_sample_i16((base_idx + i) as u64, 48_000);
            assert_eq!(
                sample,
                expected,
                "silent splice / discontinuity inside segment {} at local frame {i} (global {})",
                p.display(),
                base_idx + i
            );
        }
        search_from = base_idx + pcm.len();
    }

    let actually_lost_frames = total_captured_frames - total_recorded_frames;
    assert!(
        actually_lost_frames > 10_000,
        "test must actually trigger ring overflow (lost_frames={actually_lost_frames})"
    );
    let expected_missing_s = (actually_lost_frames as f64) / 48_000.0;
    let short = stats.short_segments_json();
    let reported_missing_s = short["raw"]["missing_s"]
        .as_f64()
        .expect("short_segments.raw.missing_s must be reported");
    assert!(
        (reported_missing_s - expected_missing_s).abs() < 0.05,
        "reported missing_s ({reported_missing_s:.3}s) must equal actual lost audio ({expected_missing_s:.3}s)"
    );
}

#[test]
fn r3_injected_xrun_through_capture_source_cuts_at_exact_sample_both_streams() {
    // 384 kHz dual-stream (raw 384 kHz + processed 48 kHz), 2 s segments:
    // Inject an XRUN at exact frame 1.5 * 384_000 = 576_000 losing 0.25 s (96_000 frames)
    // and verify raw/processed cut at the gap and stay 1:1 paired (boundary-adjacent XRUNs
    // are covered in `f3_boundary_adjacent_xruns_keep_raw_and_processed_paired`).
    let dir = tempfile::tempdir().expect("tempdir");
    init_workspace(dir.path()).expect("init workspace");

    let sr = 384_000u32;
    let xrun_at = 576_000u64; // 1.5 s into segment 0 (2 s target)
    let lost = 96_000u64; // 0.25 s lost
    let cfg = RecorderConfig {
        workspace: dir.path().to_path_buf(),
        mock_source: true,
        fast_mock: true,
        sample_rate_hz: sr,
        capture_channels: 1,
        output_channels: 1,
        sample_format: SampleFormat::S16LE,
        gain_db: 6.0,
        raw_enabled: true,
        processed_enabled: true,
        segment_duration_s: 2,
        output_format: OutputFormat::Flac,
        oneshot_segments: Some(2), // stops when frame_idx reaches 4.0 s = 1_536_000
        ..Default::default()
    };

    let status = StatusTracker::new("mic-test".to_string(), 1);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));
    run_pipeline_once_with_hooks(
        &cfg,
        &status,
        &stats,
        &stop,
        None,
        &[InjectedXrun {
            at_frame: xrun_at,
            lost_frames: lost,
        }],
    )
    .expect("pipeline with injected XRUN");

    let mut raw_files: Vec<_> = std::fs::read_dir(dir.path().join("data/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .collect();
    let mut proc_files: Vec<_> = std::fs::read_dir(dir.path().join("data/processed"))
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .collect();
    raw_files.sort();
    proc_files.sort();

    // Pre-gap: 576_000 frames (1.5s) -> seg 0
    // Post-gap: 1_536_000 - (576_000 + 96_000) = 864_000 frames (2.25s) -> seg 1 (2.0s) + seg 2 (0.25s)
    assert_eq!(raw_files.len(), 3, "raw_files={raw_files:?}");
    let raw_names: Vec<_> = raw_files
        .iter()
        .map(|p| p.file_name().unwrap().to_string_lossy().into_owned())
        .collect();
    let proc_names: Vec<_> = proc_files
        .iter()
        .map(|p| p.file_name().unwrap().to_string_lossy().into_owned())
        .collect();
    assert_eq!(
        raw_names, proc_names,
        "raw and processed segment names must stay 1:1 synchronized across XRUN"
    );

    for p in raw_files.iter().chain(proc_files.iter()) {
        verify_flac_with_cli(p);
    }

    let seg0 = decode_flac_to_pcm_i16(&raw_files[0]);
    let seg1 = decode_flac_to_pcm_i16(&raw_files[1]);
    let seg2 = decode_flac_to_pcm_i16(&raw_files[2]);
    assert_eq!(seg0.len(), xrun_at as usize);
    assert_eq!(seg1.len(), (2 * sr) as usize);
    assert_eq!(seg2.len(), (sr / 4) as usize);

    for (i, &s) in seg0.iter().enumerate() {
        assert_eq!(s, mock_sine_sample_i16(i as u64, sr));
    }
    for (i, &s) in seg1.iter().enumerate() {
        assert_eq!(s, mock_sine_sample_i16(xrun_at + lost + i as u64, sr));
    }
    for (i, &s) in seg2.iter().enumerate() {
        assert_eq!(
            s,
            mock_sine_sample_i16(xrun_at + lost + u64::from(2 * sr) + i as u64, sr)
        );
    }

    // Verify decoded 48 kHz processed segments match the exact cut lengths (1.5 s, 2.0 s,
    // 0.25 s at 48 kHz) and contain no silent splices across any 50 ms window (rev2-F6).
    let proc0 = decode_flac_to_pcm_i16(&proc_files[0]);
    let proc1 = decode_flac_to_pcm_i16(&proc_files[1]);
    let proc2 = decode_flac_to_pcm_i16(&proc_files[2]);
    assert!(
        (proc0.len() as i64 - 72_000).abs() <= 64,
        "processed seg0 expected ~72_000 frames (1.5 s @ 48 kHz), got {}",
        proc0.len()
    );
    assert_eq!(
        proc1.len(),
        96_000,
        "processed seg1 must be exact 2.0 s (96_000 frames @ 48 kHz)"
    );
    assert!(
        (proc2.len() as i64 - 12_000).abs() <= 64,
        "processed seg2 expected ~12_000 frames (0.25 s @ 48 kHz), got {}",
        proc2.len()
    );
    for (idx, pcm) in [&proc0, &proc1, &proc2].into_iter().enumerate() {
        for (win_idx, chunk) in pcm.chunks_exact(2_400).enumerate() {
            let peak = chunk.iter().map(|&s| i32::from(s).abs()).max().unwrap_or(0);
            assert!(
                peak > 5_000,
                "processed seg{idx} window {win_idx} looks silently spliced (peak={peak})"
            );
        }
    }

    // Both streams must report exact missing_s = 0.25 s (96_000 / 384_000), NOT 0.5 s remainder!
    assert_eq!(stats.total_overruns(), 1);
    let short = stats.short_segments_json();
    for stream in ["raw", "processed"] {
        let missing_s = short[stream]["missing_s"]
            .as_f64()
            .expect("missing_s must be reported");
        assert!(
            (missing_s - 0.25).abs() < 0.005,
            "{stream}: expected missing_s=0.25, got {missing_s}"
        );
    }
}

#[test]
fn f3_boundary_adjacent_xruns_keep_raw_and_processed_paired() {
    // Regression test for rev1-F3: XRUNs at `segment_frames`, `segment_frames + 1`,
    // and `segment_frames + 4` on a 384 kHz dual-stream (8:1 libsoxr decimation)
    // pipeline must never desynchronise post-gap raw and processed sequence numbers.
    let sr = 384_000u32;
    let seg_s = 2u32;
    let seg_frames = u64::from(sr) * u64::from(seg_s); // 768_000

    // Deterministic exact counts and two-way pairing per XRUN offset (C-7):
    // - offset 0: XRUN lands right on the seg 0/1 boundary -> 4 full paired segments (seq 0..3).
    // - offset 1: 1 raw frame @ 384 kHz precedes the XRUN (seq 1); 8:1 decimation yields 0
    //   processed frames for that 2.6 us stub, so raw has 5 segments (seq 0..4) and processed
    //   has 4 (seq 0, 2, 3, 4), with seq 1 verified as the sole 1-frame raw-only stub.
    // - offset 4: 4 raw frames @ 384 kHz precede the XRUN (seq 1); libsoxr 8:1 flush yields
    //   1 processed frame (0.5 rounds to 1), so both streams have 5 paired segments (seq 0..4).
    // - offset 8: 8 raw frames @ 384 kHz precede the XRUN (seq 1); exact 1 processed frame,
    //   so both streams have 5 paired segments (seq 0..4).
    for (offset, expected_raw, expected_proc, expected_raw_only_frames) in [
        (0u64, 4usize, 4usize, None),
        (1u64, 5usize, 4usize, Some(1usize)),
        (4u64, 5usize, 5usize, None),
        (8u64, 5usize, 5usize, None),
    ] {
        let dir = tempfile::tempdir().expect("tempdir");
        init_workspace(dir.path()).expect("init workspace");

        let cfg = RecorderConfig {
            workspace: dir.path().to_path_buf(),
            mock_source: true,
            fast_mock: true,
            sample_rate_hz: sr,
            capture_channels: 1,
            output_channels: 1,
            sample_format: SampleFormat::S16LE,
            gain_db: 6.0,
            raw_enabled: true,
            processed_enabled: true,
            segment_duration_s: seg_s,
            output_format: OutputFormat::Flac,
            oneshot_segments: Some(4),
            ..Default::default()
        };

        let status = StatusTracker::new("mic-test".to_string(), 1);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let stop = Arc::new(AtomicBool::new(false));
        run_pipeline_once_with_hooks(
            &cfg,
            &status,
            &stats,
            &stop,
            None,
            &[InjectedXrun {
                at_frame: seg_frames + offset,
                lost_frames: 48_000, // 0.125 s lost
            }],
        )
        .expect("pipeline with boundary-adjacent XRUN");

        let mut raw_files: Vec<_> = std::fs::read_dir(dir.path().join("data/raw"))
            .unwrap()
            .flatten()
            .map(|e| e.path())
            .collect();
        raw_files.sort();
        let mut proc_files: Vec<_> = std::fs::read_dir(dir.path().join("data/processed"))
            .unwrap()
            .flatten()
            .map(|e| e.path())
            .collect();
        proc_files.sort();

        assert_eq!(
            raw_files.len(),
            expected_raw,
            "offset={offset}: expected exact raw segment count {expected_raw}, got raw={raw_files:?} proc={proc_files:?}"
        );
        assert_eq!(
            proc_files.len(),
            expected_proc,
            "offset={offset}: expected exact processed segment count {expected_proc}, got raw={raw_files:?} proc={proc_files:?}"
        );

        let raw_by_name: std::collections::BTreeMap<String, std::path::PathBuf> = raw_files
            .iter()
            .map(|p| {
                (
                    p.file_name().unwrap().to_string_lossy().into_owned(),
                    p.clone(),
                )
            })
            .collect();
        let proc_by_name: std::collections::BTreeMap<String, std::path::PathBuf> = proc_files
            .iter()
            .map(|p| {
                (
                    p.file_name().unwrap().to_string_lossy().into_owned(),
                    p.clone(),
                )
            })
            .collect();

        // Direction 1 (processed -> raw): every processed segment must pair 1:1 with a raw
        // segment of the exact same filename (same seq + timestamp) and matching duration.
        for (name, proc_path) in &proc_by_name {
            let raw_path = raw_by_name.get(name).unwrap_or_else(|| {
                panic!(
                    "offset={offset}: processed {name} has no matching raw file; raw={:?} proc={:?}",
                    raw_by_name.keys().collect::<Vec<_>>(),
                    proc_by_name.keys().collect::<Vec<_>>()
                )
            });
            verify_flac_with_cli(raw_path);
            verify_flac_with_cli(proc_path);
            let raw_frames = decode_flac_to_pcm_i16(raw_path).len();
            let proc_frames = decode_flac_to_pcm_i16(proc_path).len();
            let raw_dur = (raw_frames as f64) / f64::from(sr);
            let proc_dur = (proc_frames as f64) / 48_000.0;
            assert!(
                (raw_dur - proc_dur).abs() < 0.05,
                "offset={offset}: mismatched duration for paired {name}: raw={raw_dur:.4}s ({raw_frames}f) vs proc={proc_dur:.4}s ({proc_frames}f)"
            );
        }

        // Direction 2 (raw -> processed): every raw segment must have a matching processed
        // partner, except a verified sub-decimation (< 8 raw frames) seq-1 stub when expected.
        let raw_only: Vec<(&String, &std::path::PathBuf)> = raw_by_name
            .iter()
            .filter(|(name, _)| !proc_by_name.contains_key(*name))
            .collect();
        match expected_raw_only_frames {
            None => assert!(
                raw_only.is_empty(),
                "offset={offset}: raw segments without processed partner: {raw_only:?}"
            ),
            Some(expected_stub_frames) => {
                assert_eq!(
                    raw_only.len(),
                    1,
                    "offset={offset}: expected exactly one sub-decimation seq-1 raw stub, got {raw_only:?}"
                );
                let (stub_name, stub_path) = raw_only[0];
                assert!(
                    stub_name.contains("_00000001"),
                    "offset={offset}: only seq 1 may be a raw-only stub, got {stub_name}"
                );
                verify_flac_with_cli(stub_path);
                let stub_frames = decode_flac_to_pcm_i16(stub_path).len();
                assert_eq!(
                    stub_frames, expected_stub_frames,
                    "offset={offset}: raw-only stub {stub_name} must have exact {expected_stub_frames} frame(s), got {stub_frames}"
                );
            }
        }

        // Total raw frames across all segments must equal the exact non-lost capture total.
        let total_raw_frames: usize = raw_files
            .iter()
            .map(|p| decode_flac_to_pcm_i16(p).len())
            .sum();
        assert_eq!(
            total_raw_frames,
            (4 * seg_frames - 48_000) as usize,
            "offset={offset}: raw frames across segments must conserve exact capture total minus lost_frames"
        );

        // The last promoted segment (strictly post-gap) must exist in both streams with the same name.
        let last_raw = raw_files
            .last()
            .unwrap()
            .file_name()
            .unwrap()
            .to_string_lossy()
            .into_owned();
        let last_proc = proc_files
            .last()
            .unwrap()
            .file_name()
            .unwrap()
            .to_string_lossy()
            .into_owned();
        assert_eq!(
            last_raw, last_proc,
            "offset={offset}: post-gap tail filenames diverged: raw={last_raw} vs proc={last_proc}"
        );
    }
}

#[test]
fn r4_watchdog_is_fed_by_capture_loop_before_any_segment_promotion() {
    let dir = tempfile::tempdir().expect("tempdir");
    let data_root = dir.path().join("data-root");
    let rt_dir = dir.path().join("runtime");
    std::fs::create_dir_all(&data_root).unwrap();
    std::fs::create_dir_all(&rt_dir).unwrap();
    // 30 s segment duration + 5 s stall_timeout_s (narrowed WATCHDOG_USEC=10_000_000 -> ping
    // interval ~3.33 s): zero segments will be promoted during a 4.0 s run, yet capture
    // liveness must already feed >= 2 WATCHDOG=1 pings!
    let cfg_path =
        write_native_test_config(&data_root, "mic-wd", "ws-wd", 48_000, false, 30, 10.0, 5.0);
    let ws = data_root.join("recorder/ws-wd");

    let notify_sock_path = dir.path().join("systemd-notify.sock");
    let notify_recv = UnixDatagram::bind(&notify_sock_path).expect("bind notify socket");
    notify_recv.set_nonblocking(true).unwrap();

    let child = Command::new(bin_path())
        .args([
            "run",
            "--instance",
            "mic-wd",
            "--config",
            cfg_path.to_str().unwrap(),
        ])
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_DATA_ROOT", &data_root)
        .env("SILVASONIC_RUNTIME_PATH", &rt_dir)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150")
        .env("NOTIFY_SOCKET", &notify_sock_path)
        .env("WATCHDOG_USEC", "60000000")
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn recorder");

    thread::sleep(Duration::from_millis(4_000));

    // Confirm no segment was promoted yet while watchdog pings were expected.
    let promoted_before_stop = std::fs::read_dir(ws.join("data/raw"))
        .map(|rd| rd.flatten().count())
        .unwrap_or(0);
    assert_eq!(
        promoted_before_stop, 0,
        "test requires 0 promotions during the first 4.0s of a 30s segment"
    );

    let mut before_stop_msgs = Vec::new();
    let mut buf = [0u8; 128];
    while let Ok(n) = notify_recv.recv(&mut buf) {
        before_stop_msgs.push(String::from_utf8_lossy(&buf[..n]).into_owned());
    }

    unsafe {
        libc::kill(child.id() as libc::pid_t, libc::SIGTERM);
    }
    let output = child.wait_with_output().expect("wait child");
    assert!(
        output.status.success(),
        "expected clean exit 0 on SIGTERM: {:?}",
        output.status
    );

    let watchdog_pings = before_stop_msgs
        .iter()
        .filter(|m| m.as_str() == "WATCHDOG=1")
        .count();
    assert!(
        watchdog_pings >= 2,
        "capture-loop liveness must feed WATCHDOG=1 before any promotion (got {watchdog_pings}, msgs={before_stop_msgs:?})"
    );
}

#[test]
fn r5_flac_finish_reports_rlimit_fsize_failure_instead_of_promoting_truncated_file() {
    // 1 s @ 8 kHz mono: set RLIMIT_FSIZE to 512 bytes, which is large enough for the FLAC
    // header (~180 bytes) but smaller than a single finalized 1 s FLAC segment (~1.5 KiB).
    // With `init_stream` over a Rust `File`, `finish()` MUST fail and nothing may be promoted
    // into data/raw.
    let dir = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let data_root = dir.path().join("data-root");
    let rt_dir = dir.path().join("runtime");
    std::fs::create_dir_all(&data_root).unwrap();
    std::fs::create_dir_all(&rt_dir).unwrap();
    let cfg_path = write_native_test_config(
        &data_root,
        "mic-flac512",
        "ws-flac512",
        8_000,
        false,
        1,
        10.0,
        20.0,
    );
    let ws = data_root.join("recorder/ws-flac512");

    let mut cmd = Command::new(bin_path());
    cmd.args([
        "run",
        "--instance",
        "mic-flac512",
        "--config",
        cfg_path.to_str().unwrap(),
    ])
    .env("SILVASONIC_DEVELOPMENT_MODE", "false")
    .env("SILVASONIC_DATA_ROOT", &data_root)
    .env("SILVASONIC_RUNTIME_PATH", &rt_dir)
    .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
    .env("SILVASONIC_RECORDER_TEST_FAST_MOCK", "1")
    .env("SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS", "1")
    .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150");
    // 1 s @ 8 kHz sine FLAC is ~1.5 KiB (fits inside glibc's 4 KiB stdio buffer until fclose!).
    // A 512-byte RLIMIT_FSIZE lets header + stdio-buffered finish fail ONLY at flush/fclose!
    unsafe {
        cmd.pre_exec(|| {
            let lim = libc::rlimit {
                rlim_cur: 512,
                rlim_max: 512,
            };
            if libc::setrlimit(libc::RLIMIT_FSIZE, &lim) != 0 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }

    let output = cmd
        .output()
        .expect("spawn child under 512-byte RLIMIT_FSIZE");
    let stdout = String::from_utf8_lossy(&output.stdout);
    let promoted = std::fs::read_dir(ws.join("data/raw"))
        .map(|rd| rd.flatten().count())
        .unwrap_or(0);
    assert_eq!(
        output.status.code(),
        Some(12),
        "FLAC finish exceeding RLIMIT_FSIZE must exit 12, promoted={promoted}\nstdout:\n{stdout}"
    );
    assert_eq!(
        promoted, 0,
        "truncated FLAC from failed finish must NEVER be promoted into data/raw\nstdout:\n{stdout}"
    );
    assert!(
        stdout.contains("File too large") || stdout.contains("os error 27"),
        "init_stream finish must surface the real OS write error (EFBIG), got:\n{stdout}"
    );
}

#[test]
fn rev2_f1_binary_must_exit_nonzero_on_readonly_processed_dir() {
    use std::os::unix::fs::PermissionsExt;
    use std::process::Stdio;

    let dir = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let data_root = dir.path().join("data-root");
    let rt_dir = dir.path().join("runtime");
    std::fs::create_dir_all(&data_root).unwrap();
    std::fs::create_dir_all(&rt_dir).unwrap();
    let ws = data_root.join("recorder/ws-ro-proc");
    init_workspace(&ws).expect("init workspace");
    let proc_dir = ws.join("data/processed");
    std::fs::set_permissions(&proc_dir, std::fs::Permissions::from_mode(0o555))
        .expect("chmod 555 data/processed");
    let cfg_path = write_native_test_config(
        &data_root,
        "mic-ro-proc",
        "ws-ro-proc",
        48_000,
        true,
        1,
        10.0,
        20.0,
    );

    struct RestoreDirMode(std::path::PathBuf);
    impl Drop for RestoreDirMode {
        fn drop(&mut self) {
            let _ = std::fs::set_permissions(&self.0, std::fs::Permissions::from_mode(0o755));
        }
    }
    let _restore = RestoreDirMode(proc_dir.clone());

    let mut child = Command::new(bin_path())
        .args([
            "run",
            "--instance",
            "mic-ro-proc",
            "--config",
            cfg_path.to_str().unwrap(),
        ])
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_DATA_ROOT", &data_root)
        .env("SILVASONIC_RUNTIME_PATH", &rt_dir)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150")
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn silvasonic-recorder");

    let started = std::time::Instant::now();
    let deadline = started + std::time::Duration::from_secs(4);
    let exited = loop {
        if let Some(status) = child.try_wait().expect("try_wait") {
            break Some(status);
        }
        if std::time::Instant::now() >= deadline {
            let _ = child.kill();
            let _ = child.wait();
            break None;
        }
        std::thread::sleep(std::time::Duration::from_millis(25));
    };

    let elapsed = started.elapsed();

    let mut stdout = String::new();
    if let Some(mut out) = child.stdout.take() {
        let _ = std::io::Read::read_to_string(&mut out, &mut stdout);
    }

    let status = exited
        .unwrap_or_else(|| panic!("binary hung on read-only data/processed\nstdout:\n{stdout}"));
    assert_eq!(
        status.code(),
        Some(12),
        "binary must exit 12 immediately when data/processed is unwritable (no internal retry loop, N-8): {status:?}\nstdout:\n{stdout}"
    );
    let failed_events = stdout
        .matches("\"event\":\"pipeline.writer_failed\"")
        .count();
    assert_eq!(
        failed_events, 1,
        "expected exactly 1 pipeline.writer_failed event, got {failed_events}\nstdout:\n{stdout}"
    );
    let leftover_parts = std::fs::read_dir(ws.join(".buffer/processed"))
        .map(|rd| rd.flatten().count())
        .unwrap_or(0);
    // The failed segment and the open one, and one more for each second (= segment) the run took:
    // while a slow disk holds the mover in its sync, the writer goes on.
    let max_parts = 2 + elapsed.as_secs() as usize;
    assert!(
        leftover_parts <= max_parts,
        "orphan buffer parts must remain bounded to <= {max_parts} after {elapsed:?}, got {leftover_parts}"
    );
}

#[test]
fn rev2_f2_ring_overflow_keeps_pre_gap_timestamps_accurate_and_monotonic() {
    // Real-time 3 s ring, 1 s segments, 6 s write stall on seg 0 promotion (~3 s overflow).
    // Pre-gap segments still sitting in the ring (seq 1, 2, 3) must keep their true capture
    // timestamps (+1 s, +2 s, +3 s from seg 0) instead of shifting forward by +3 s and
    // colliding with / jumping backward on the post-gap segment.
    let dir = tempfile::tempdir().expect("tempdir");
    init_workspace(dir.path()).expect("init workspace");

    let sr = 48_000u32;
    let cfg = RecorderConfig {
        workspace: dir.path().to_path_buf(),
        mock_source: true,
        fast_mock: false,
        sample_rate_hz: sr,
        capture_channels: 1,
        output_channels: 1,
        sample_format: SampleFormat::S16LE,
        raw_enabled: true,
        processed_enabled: false,
        segment_duration_s: 1,
        ring_buffer_s: 3,
        inject_write_delay_ms: 6_000,
        stall_timeout_s: 30.0,
        oneshot_segments: Some(8),
        ..Default::default()
    };

    let status = StatusTracker::new("mic-test".to_string(), 1);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));
    run_pipeline_once(&cfg, &status, &stats, &stop).expect("pipeline completes");

    let parse_ts_and_seq = |path: &Path| -> (i64, u64) {
        let name = path.file_name().unwrap().to_string_lossy();
        let stem = name.strip_suffix(".flac").unwrap();
        let core = stem.strip_suffix("_unsynced").unwrap_or(stem);
        let parts: Vec<&str> = core.split('_').collect();
        assert_eq!(parts.len(), 4, "unexpected segment name: {name}");
        let mut stamp_bytes = parts[0].as_bytes().to_vec();
        stamp_bytes[13] = b':';
        stamp_bytes[16] = b':';
        let rfc = String::from_utf8(stamp_bytes).unwrap();
        let unix_s = silvasonic_recorder::clock::parse_rfc3339_unix_secs(&rfc)
            .unwrap_or_else(|| panic!("invalid stamp in {name}"));
        let seq: u64 = parts[3].parse().unwrap();
        (unix_s, seq)
    };

    let mut entries: Vec<(u64, i64, std::path::PathBuf)> =
        std::fs::read_dir(dir.path().join("data/raw"))
            .unwrap()
            .flatten()
            .map(|e| {
                let p = e.path();
                let (ts, seq) = parse_ts_and_seq(&p);
                (seq, ts, p)
            })
            .collect();
    entries.sort_by_key(|(seq, _, _)| *seq);

    assert!(
        entries.len() >= 4,
        "expected >= 4 segments across 3 s ring + 6 s stall, got {entries:?}"
    );
    let short = stats.short_segments_json();
    assert!(
        short["raw"]["count"].as_u64().unwrap_or(0) >= 1,
        "expected ring overflow short segment during 6 s stall on 3 s ring, got {short}"
    );

    // Every segment timestamp must be strictly monotonically increasing with sequence order
    // (no backward jump and no duplicate filename timestamp across the overflow gap).
    for win in entries.windows(2) {
        let (seq_a, ts_a, ref pa) = win[0];
        let (seq_b, ts_b, ref pb) = win[1];
        assert!(
            ts_b > ts_a,
            "timestamp regressed or collided across seq {seq_a} -> {seq_b}: {ts_a} ({}) -> {ts_b} ({})",
            pa.display(),
            pb.display()
        );
    }

    // Check pre-gap contiguous segments (seg 0 -> seg 1 -> seg 2): seg 1 and seg 2 were
    // captured right after seg 0 (before the 3 s overflow gap) and must NOT be mis-stamped
    // forward into the future by the overflow duration.
    let ts0 = entries[0].1;
    let ts1 = entries[1].1;
    let ts2 = entries[2].1;
    assert!(
        (ts1 - ts0 - 1).abs() <= 1,
        "pre-gap seq 1 mis-timestamped relative to seq 0: ts0={ts0}, ts1={ts1} (diff={}s, expected ~1s); entries={entries:?}",
        ts1 - ts0
    );
    assert!(
        (ts2 - ts0 - 2).abs() <= 1,
        "pre-gap seq 2 mis-timestamped relative to seq 0: ts0={ts0}, ts2={ts2} (diff={}s, expected ~2s); entries={entries:?}",
        ts2 - ts0
    );
}

#[test]
fn rev2_f3_unstatable_buffer_orphan_logs_stat_warning_and_survives() {
    use std::os::unix::fs::symlink;

    let dir = tempfile::tempdir().expect("tempdir");
    let data_root = dir.path().join("data-root");
    let rt_dir = dir.path().join("runtime");
    std::fs::create_dir_all(&data_root).unwrap();
    std::fs::create_dir_all(&rt_dir).unwrap();
    let ws = data_root.join("recorder/ws-f3");
    init_workspace(&ws).expect("init workspace");
    let broken_link = ws.join(".buffer/raw/1a2b3c4d_00000009.part.flac");
    symlink("/nonexistent_orphan_target_rev2_f3", &broken_link).expect("create dangling symlink");
    let cfg_path =
        write_native_test_config(&data_root, "mic-f3", "ws-f3", 48_000, false, 1, 10.0, 10.0);

    let output = Command::new(bin_path())
        .args([
            "run",
            "--instance",
            "mic-f3",
            "--config",
            cfg_path.to_str().unwrap(),
        ])
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_DATA_ROOT", &data_root)
        .env("SILVASONIC_RUNTIME_PATH", &rt_dir)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_FAST_MOCK", "1")
        .env("SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS", "1")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150")
        .output()
        .expect("spawn recorder");
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        output.status.success(),
        "recorder must exit 0 with unstatable buffer entry\nstdout:\n{stdout}"
    );
    assert!(
        std::fs::symlink_metadata(&broken_link).is_ok(),
        "unstatable orphan entry must NEVER be unlinked as 0-byte"
    );
    assert!(
        stdout.contains("\"event\":\"workspace.orphan_stat_failed\""),
        "rescue_orphans must reach and log workspace.orphan_stat_failed on metadata() error\nstdout:\n{stdout}"
    );
}

#[test]
fn c3_rescue_io_error_keeps_orphan_in_buffer_and_retries_next_start() {
    // Create a real truncated `.part.flac` (~30 KiB, needing re-encode), then run the
    // recorder under a 4 KiB RLIMIT_FSIZE so re-encoding fails with EFBIG while
    // `data/recovered/` is still writable. C-3 requires leaving the orphan in `.buffer/`,
    // logging a warning, and rescuing it cleanly on the next start once space returns.
    let dir = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let data_root = dir.path().join("data-root");
    let rt_dir = dir.path().join("runtime");
    std::fs::create_dir_all(&data_root).unwrap();
    std::fs::create_dir_all(&rt_dir).unwrap();
    let ws = data_root.join("recorder/ws-c3");
    init_workspace(&ws).expect("init workspace");
    let cfg_path =
        write_native_test_config(&data_root, "mic-c3", "ws-c3", 48_000, false, 2, 10.0, 10.0);

    let sr = 48_000u32;
    let src_full = dir.path().join("full.flac");
    let tags = [
        ("SILVASONIC_STREAM", "raw"),
        ("SILVASONIC_RUN_ID", "1a2b3c4d"),
        ("SILVASONIC_SEQ", "0"),
        ("SILVASONIC_STARTED_AT", "2026-12-10T10:00:00.000000Z"),
        ("SILVASONIC_CLOCK_SYNCED", "true"),
    ];
    let mut enc = FlacEncoder::create(&src_full, sr, 1, 16, 5, u64::from(sr) * 2, &tags).unwrap();
    let samples: Vec<i32> = (0..u64::from(sr) * 2)
        .map(|i| i32::from(mock_sine_sample_i16(i, sr)))
        .collect();
    enc.write_interleaved(&samples).unwrap();
    enc.finish().unwrap();

    // Truncate at 80% so verify_or_rescue_flac must re-encode into a temp file.
    let full_bytes = std::fs::read(&src_full).unwrap();
    let trunc_len = (full_bytes.len() * 8) / 10;
    assert!(trunc_len > 8192);
    let part = ws.join(".buffer/raw/1a2b3c4d_00000000.part.flac");
    std::fs::write(&part, &full_bytes[..trunc_len]).unwrap();
    let _ = std::fs::remove_file(&src_full);

    // Run 1: tight 4 KiB RLIMIT_FSIZE causes EFBIG during re-encode while renames still work.
    // Under F2 orphan rescue runs off the capture path on `silva-rescue` once capture writes its
    // first frames, so use real-time pacing (not FAST_MOCK=1) so `silva-rescue` runs and hits
    // EFBIG before the live writer itself reaches 4 KiB ~170 ms later.
    let mut cmd1 = Command::new(bin_path());
    cmd1.args([
        "run",
        "--instance",
        "mic-c3",
        "--config",
        cfg_path.to_str().unwrap(),
    ])
    .env("SILVASONIC_DEVELOPMENT_MODE", "false")
    .env("SILVASONIC_DATA_ROOT", &data_root)
    .env("SILVASONIC_RUNTIME_PATH", &rt_dir)
    .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
    .env("SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS", "1")
    .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150");
    unsafe {
        cmd1.pre_exec(|| {
            let lim = libc::rlimit {
                rlim_cur: 4_096,
                rlim_max: 4_096,
            };
            if libc::setrlimit(libc::RLIMIT_FSIZE, &lim) != 0 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
    let out1 = cmd1.output().expect("run 1 under RLIMIT_FSIZE");
    let stdout1 = String::from_utf8_lossy(&out1.stdout);

    assert!(
        part.is_file(),
        "orphan must remain in .buffer/raw/ after re-encode I/O error instead of moving to recovered/\nstdout:\n{stdout1}"
    );
    let recovered_count = std::fs::read_dir(ws.join("data/recovered"))
        .map(|rd| rd.flatten().count())
        .unwrap_or(0);
    assert_eq!(
        recovered_count, 0,
        "I/O error during rescue must NOT discard segment into data/recovered/\nstdout:\n{stdout1}"
    );
    assert!(
        stdout1.contains("\"event\":\"workspace.orphan_rescue_io_error\""),
        "must log warning workspace.orphan_rescue_io_error explaining why orphan stayed\nstdout:\n{stdout1}"
    );

    // Run 2: normal start without RLIMIT_FSIZE must retry and rescue the orphan cleanly.
    let out2 = Command::new(bin_path())
        .args([
            "run",
            "--instance",
            "mic-c3",
            "--config",
            cfg_path.to_str().unwrap(),
        ])
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_DATA_ROOT", &data_root)
        .env("SILVASONIC_RUNTIME_PATH", &rt_dir)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_FAST_MOCK", "1")
        .env("SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS", "1")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150")
        .output()
        .expect("run 2 normal start");
    let stdout2 = String::from_utf8_lossy(&out2.stdout);
    assert!(out2.status.success(), "run 2 failed:\n{stdout2}");
    assert!(
        !part.exists(),
        "orphan must be rescued out of .buffer/raw on next start"
    );
    let rescued: Vec<_> = std::fs::read_dir(ws.join("data/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.to_string_lossy().contains("1a2b3c4d_00000000"))
        .collect();
    assert_eq!(
        rescued.len(),
        1,
        "orphan must be promoted to data/raw on retry: {rescued:?}\nstdout:\n{stdout2}"
    );
    verify_flac_with_cli(&rescued[0]);
}

#[test]
fn c1_damaged_middle_flac_rescue_preserves_timeline_reports_warning_status_and_tag() {
    // Reproduces `hole_exp.sh` (C-1): punch a 64 KiB zeroed hole at 40% of a 10 s 48 kHz
    // FLAC segment and verify startup rescue preserves the timeline, logs a warning with
    // error count and seconds replaced, increments the status counter, and writes
    // `SILVASONIC_RESCUED_REPLACED_FRAMES=<frames>` as a Vorbis comment.
    // Also verifies a clean 0-error rescue stays untouched (info log, no tag, counter 0).
    let dir = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let data_root1 = dir.path().join("data_damaged");
    let rt1 = dir.path().join("rt_damaged");
    std::fs::create_dir_all(&data_root1).unwrap();
    std::fs::create_dir(&rt1).expect("create rt1");
    let ws1 = data_root1.join("recorder/ws-damaged");
    init_workspace(&ws1).expect("init ws1");
    let cfg1 = write_native_test_config(
        &data_root1,
        "mic-c1",
        "ws-damaged",
        48_000,
        false,
        1,
        1.0,
        10.0,
    );

    let sr = 48_000u32;
    let total_frames = u64::from(sr) * 10; // 480_000 frames (10 s)
    let src_full = dir.path().join("orig_10s.flac");
    let tags = [
        ("SILVASONIC_STREAM", "raw"),
        ("SILVASONIC_RUN_ID", "1a2b3c4d"),
        ("SILVASONIC_SEQ", "0"),
        ("SILVASONIC_STARTED_AT", "2026-12-10T10:00:00.000000Z"),
        ("SILVASONIC_CLOCK_SYNCED", "true"),
    ];
    let orig_samples: Vec<i16> = (0..total_frames)
        .map(|i| mock_sine_sample_i16(i, sr))
        .collect();
    {
        let mut enc = FlacEncoder::create(&src_full, sr, 1, 16, 5, total_frames, &tags).unwrap();
        let i32_samples: Vec<i32> = orig_samples.iter().map(|&s| i32::from(s)).collect();
        enc.write_interleaved(&i32_samples).unwrap();
        enc.finish().unwrap();
    }

    // Zero 64 KiB at 40% offset (simulating unwritten SD blocks mid-file after power cut).
    let mut holed = std::fs::read(&src_full).unwrap();
    let off = ((holed.len() * 4 / 10) / 4096) * 4096;
    assert!(off + 65_536 < holed.len(), "FLAC smaller than expected");
    holed[off..off + 65_536].fill(0);
    let part = ws1.join(".buffer/raw/1a2b3c4d_00000000.part.flac");
    std::fs::write(&part, &holed).unwrap();

    // Run binary in real-time 1 s oneshot so status.json is flushed before exit.
    let out = Command::new(bin_path())
        .args([
            "run",
            "--instance",
            "mic-c1",
            "--config",
            cfg1.to_str().unwrap(),
        ])
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_DATA_ROOT", &data_root1)
        .env("SILVASONIC_RUNTIME_PATH", &rt1)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS", "1")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150")
        .output()
        .expect("spawn recorder for C-1 damaged rescue");
    let stdout = String::from_utf8_lossy(&out.stdout);
    assert!(out.status.success(), "recorder exited non-zero:\n{stdout}");

    let rescued: Vec<_> = std::fs::read_dir(ws1.join("data/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.to_string_lossy().contains("1a2b3c4d_00000000"))
        .collect();
    assert_eq!(rescued.len(), 1, "expected 1 rescued file: {rescued:?}");
    verify_flac_with_cli(&rescued[0]);

    let decoded = decode_flac_to_pcm_i16(&rescued[0]);
    assert_eq!(
        decoded.len(),
        total_frames as usize,
        "rescued file must keep exact timeline length (480_000 frames)"
    );
    // Audio before and after the damaged hole must match original sample indices bit-for-bit.
    for i in 0..160_000usize {
        assert_eq!(decoded[i], orig_samples[i], "pre-hole mismatch at {i}");
    }
    for i in 400_000..480_000usize {
        assert_eq!(
            decoded[i], orig_samples[i],
            "post-hole timeline shifted at {i}"
        );
    }

    // Vorbis comment must record the exact replaced frame count.
    let hdr = silvasonic_recorder::ffi_flac::parse_flac_header(&rescued[0])
        .expect("parse rescued FLAC header");
    let replaced_tag = hdr
        .tag("SILVASONIC_RESCUED_REPLACED_FRAMES")
        .unwrap_or_else(|| {
            panic!(
                "missing SILVASONIC_RESCUED_REPLACED_FRAMES Vorbis comment on damaged rescued FLAC; tags={:?}",
                hdr.tags
            )
        });
    let replaced_frames: u64 = replaced_tag
        .parse()
        .expect("SILVASONIC_RESCUED_REPLACED_FRAMES must be integer frames");
    assert!(
        (100_000..=240_000).contains(&replaced_frames),
        "expected ~180_224 replaced frames for 64 KiB hole, got {replaced_frames}"
    );
    // Verify the zeroed region in decoded audio matches the reported replaced frame count.
    let diff_count = decoded
        .iter()
        .zip(orig_samples.iter())
        .filter(|(a, b)| a != b)
        .count() as u64;
    assert!(
        diff_count <= replaced_frames && replaced_frames - diff_count <= 4096,
        "reported replaced_frames={replaced_frames} must match actual damaged stretch diff_count={diff_count}"
    );

    // Warning log event must report decode_errors and replaced_s (not silent info orphan_rescued).
    let warn_line = stdout
        .lines()
        .find(|l| l.contains("\"event\":\"workspace.orphan_rescued_damaged\""))
        .unwrap_or_else(|| {
            panic!("expected warning event workspace.orphan_rescued_damaged in stdout:\n{stdout}")
        });
    let warn_val: serde_json::Value = serde_json::from_str(warn_line).expect("parse warning json");
    assert_eq!(warn_val["level"], "warning");
    assert!(warn_val["decode_errors"].as_u64().unwrap_or(0) >= 1);
    assert_eq!(warn_val["replaced_frames"].as_u64(), Some(replaced_frames));
    let expected_s = ((replaced_frames as f64 / f64::from(sr)) * 1000.0).round() / 1000.0;
    assert!(
        (warn_val["replaced_s"].as_f64().unwrap_or(0.0) - expected_s).abs() < 0.005,
        "warn_val={warn_val}, expected_s={expected_s}"
    );

    // Status JSON must report the damaged rescue counter.
    let status_bytes = std::fs::read_to_string(rt1.join("mic-c1/status.json"))
        .expect("status.json must be written");
    let status: serde_json::Value = serde_json::from_str(&status_bytes).expect("parse status.json");
    assert_eq!(
        status["meta"]["recording"]["rescued_damaged_segments"].as_u64(),
        Some(1),
        "status.json must count damaged rescued segments: {status}"
    );
    assert_eq!(
        status["meta"]["recording"]["rescued_replaced_frames"].as_u64(),
        Some(replaced_frames),
        "status.json must report replaced frames: {status}"
    );

    // Part 2: A clean 0-error rescue (unfinalized header with zeroed MD5, zero decoder
    // errors) must stay untouched: info log `workspace.orphan_rescued`, NO
    // `SILVASONIC_RESCUED_REPLACED_FRAMES` tag, and counter 0 in status.json.
    let data_root2 = dir.path().join("data_clean");
    let rt2 = dir.path().join("rt_clean");
    std::fs::create_dir_all(&data_root2).unwrap();
    std::fs::create_dir(&rt2).expect("create rt2");
    let ws2 = data_root2.join("recorder/ws-clean");
    init_workspace(&ws2).expect("init ws2");
    let cfg2 = write_native_test_config(
        &data_root2,
        "mic-c1-clean",
        "ws-clean",
        48_000,
        false,
        1,
        1.0,
        10.0,
    );
    let mut unfinalized = std::fs::read(&src_full).unwrap();
    // Zero the 16-byte STREAMINFO MD5 (bytes 26..42) to force a clean 0-error re-encode.
    unfinalized[26..42].fill(0);
    std::fs::write(
        ws2.join(".buffer/raw/1a2b3c4d_00000001.part.flac"),
        &unfinalized,
    )
    .unwrap();

    let out2 = Command::new(bin_path())
        .args([
            "run",
            "--instance",
            "mic-c1-clean",
            "--config",
            cfg2.to_str().unwrap(),
        ])
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_DATA_ROOT", &data_root2)
        .env("SILVASONIC_RUNTIME_PATH", &rt2)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS", "1")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150")
        .output()
        .expect("spawn recorder for C-1 clean rescue");
    let stdout2 = String::from_utf8_lossy(&out2.stdout);
    assert!(
        out2.status.success(),
        "clean rescue recorder exited non-zero:\n{stdout2}"
    );

    let rescued2: Vec<_> = std::fs::read_dir(ws2.join("data/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.to_string_lossy().contains("1a2b3c4d_00000001"))
        .collect();
    assert_eq!(rescued2.len(), 1);
    verify_flac_with_cli(&rescued2[0]);
    let hdr2 = silvasonic_recorder::ffi_flac::parse_flac_header(&rescued2[0]).unwrap();
    assert!(
        hdr2.tag("SILVASONIC_RESCUED_REPLACED_FRAMES").is_none(),
        "clean 0-error rescue must NOT add SILVASONIC_RESCUED_REPLACED_FRAMES tag: {:?}",
        hdr2.tags
    );
    assert!(
        stdout2.contains("\"event\":\"workspace.orphan_rescued\""),
        "clean rescue must log info workspace.orphan_rescued:\n{stdout2}"
    );
    assert!(
        !stdout2.contains("\"event\":\"workspace.orphan_rescued_damaged\""),
        "clean rescue must NOT log workspace.orphan_rescued_damaged:\n{stdout2}"
    );
    let status2_bytes = std::fs::read_to_string(rt2.join("mic-c1-clean/status.json"))
        .expect("status2.json must be written");
    let status2: serde_json::Value =
        serde_json::from_str(&status2_bytes).expect("parse status2.json");
    assert_eq!(
        status2["meta"]["recording"]["rescued_damaged_segments"].as_u64(),
        Some(0),
        "clean rescue must leave rescued_damaged_segments at 0: {status2}"
    );
    assert_eq!(
        status2["meta"]["recording"]["rescued_replaced_frames"].as_u64(),
        Some(0),
        "clean rescue must leave rescued_replaced_frames at 0: {status2}"
    );
}

#[test]
fn rev3_f2_fatal_watchdog_exit_flushes_final_status_json_immediately() {
    // Reproduces rev3-F2 under N-6/N-8: with heartbeat_interval_s=10.0, a fatal writer
    // failure shortly after a healthy status tick must immediately flush the final
    // `stopped` status.json before exit code 12 so callers never see stale `recording`.
    let dir = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let data_root = dir.path().join("data-root");
    let rt = dir.path().join("rt");
    std::fs::create_dir_all(&data_root).unwrap();
    std::fs::create_dir(&rt).expect("create rt");
    let ws = data_root.join("recorder/ws-fatal");
    init_workspace(&ws).expect("init ws");
    let cfg_path = write_native_test_config(
        &data_root,
        "mic-fatal-01",
        "ws-fatal",
        48_000,
        true,
        1,
        10.0,
        10.0,
    );

    let mut child = Command::new(bin_path())
        .args([
            "run",
            "--instance",
            "mic-fatal-01",
            "--config",
            cfg_path.to_str().unwrap(),
        ])
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_DATA_ROOT", &data_root)
        .env("SILVASONIC_RUNTIME_PATH", &rt)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150")
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn recorder for rev3-F2");

    let status_path = rt.join("mic-fatal-01/status.json");
    let deadline = std::time::Instant::now() + Duration::from_secs(6);
    let mut saw_healthy = false;
    while std::time::Instant::now() < deadline {
        if let Ok(text) = std::fs::read_to_string(&status_path) {
            if let Ok(v) = serde_json::from_str::<serde_json::Value>(&text) {
                if v["health"]["status"] == "ok" && v["meta"]["recording"]["active"] == true {
                    saw_healthy = true;
                    break;
                }
            }
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    assert!(
        saw_healthy,
        "recorder never wrote initial healthy status.json within 6 s"
    );

    // Trigger a permanent processed-stream rename failure (ENOTDIR works for both root and non-root).
    let proc_dir = ws.join("data/processed");
    std::fs::rename(&proc_dir, ws.join("data/processed_moved")).expect("move data/processed");
    std::fs::write(&proc_dir, b"not-a-directory").expect("replace data/processed with file");

    let exit_deadline = std::time::Instant::now() + Duration::from_secs(6);
    let status_code = loop {
        if let Some(st) = child.try_wait().expect("try_wait") {
            break st;
        }
        if std::time::Instant::now() >= exit_deadline {
            let _ = child.kill();
            let _ = child.wait();
            panic!("recorder did not exit within 6 s after permanent processed failure");
        }
        std::thread::sleep(Duration::from_millis(50));
    };
    assert_eq!(
        status_code.code(),
        Some(12),
        "expected exit code 12 (write failure), got {status_code:?}"
    );

    let final_text = std::fs::read_to_string(&status_path).expect("status.json exists after exit");
    let final_status: serde_json::Value =
        serde_json::from_str(&final_text).expect("parse final status.json");
    assert_eq!(
        final_status["health"]["status"], "error",
        "final status.json must reflect fatal error instead of stale ok: {final_status}"
    );
    assert_eq!(
        final_status["meta"]["recording"]["active"], false,
        "final status.json must mark recording inactive: {final_status}"
    );
    assert_eq!(
        final_status["recorder"]["state"], "stopped",
        "final status.json must set recorder.state=stopped on exit: {final_status}"
    );
    assert_eq!(
        final_status["recorder"]["reason"], "crashed",
        "final status.json must set recorder.reason=crashed on write failure: {final_status}"
    );
    assert!(
        final_status["recorder"]["detail"]
            .as_str()
            .is_some_and(|s| !s.is_empty()),
        "final status.json must include detail: {final_status}"
    );
}

#[test]
fn finding3_dropped_gap_markers_and_ring_overruns_survive_consecutive_sessions() {
    let dir = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let ws = dir.path();
    init_workspace(ws).unwrap();

    let tracker = Arc::new(StatusTracker::new("mic-a3-gaps".to_string(), 1));
    let stats = Arc::new(RecordingStats::new(0.0, 3600.0));

    // Simulate non-zero per-process counters accumulated during an earlier session in this process.
    tracker.set_ring_metrics(25.0, 42);
    tracker.set_dropped_gap_markers(7);

    // Run a subsequent clean in-process recording session whose fresh ring buffer has 0 drops.
    let mut cfg = RecorderConfig::default();
    cfg.workspace = ws.to_path_buf();
    cfg.mock_source = true;
    cfg.fast_mock = true;
    cfg.sample_rate_hz = 48_000;
    cfg.capture_channels = 1;
    cfg.output_channels = 1;
    cfg.segment_duration_s = 1;
    cfg.oneshot_segments = Some(1);
    cfg.processed_enabled = false;
    let stop = Arc::new(AtomicBool::new(false));
    run_pipeline_once(&cfg, &tracker, &stats, &stop).expect("session 2 run");

    let after = serde_json::to_value(tracker.build_status_doc(
        &stats,
        json!({}),
        1_798_785_010.0,
        true,
        None,
    ))
    .unwrap();
    assert!(
        after["meta"]["recording"]["ring_overruns"]
            .as_u64()
            .unwrap_or(0)
            >= 42,
        "A-3: ring_overruns must survive across consecutive sessions: {after}"
    );
    assert!(
        after["meta"]["recording"]["dropped_gap_markers"]
            .as_u64()
            .unwrap_or(0)
            >= 7,
        "A-3: dropped_gap_markers must survive across consecutive sessions: {after}"
    );
}

#[test]
fn r5_failed_fsync_leaves_one_of_five_in_buffer_and_restart_completes_journal() {
    use silvasonic_recorder::contracts::OutputFormatKind;
    use silvasonic_recorder::durable::{fsync_path, SyncFn};
    use silvasonic_recorder::pipeline::{run_pipeline_session_with_options, PipelineOutcome};
    use silvasonic_recorder::verify::verify_paths;
    use silvasonic_recorder::wav::WavWriter;
    use std::sync::Mutex;

    let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    std::fs::create_dir_all(&data_root).unwrap();
    std::fs::create_dir_all(&runtime).unwrap();

    let ws_name = "r5-ws";
    let ws = data_root.join("recorder").join(ws_name);
    init_workspace(&ws).expect("init workspace");

    // 5 seconds of deterministic position-encoded audio at 48 kHz mono S16LE.
    let sr = 48_000u32;
    let total_frames = (sr as usize) * 5;
    let expected_pcm: Vec<i16> = (0..total_frames)
        .map(|i| ((i % 29_989) as i32 - 14_994) as i16)
        .collect();
    let wav_path = tmp.path().join("r5_input_5s.wav");
    {
        let mut w = WavWriter::create(&wav_path, sr, 1, SampleFormat::S16LE).unwrap();
        let i32_samples: Vec<i32> = expected_pcm.iter().map(|&s| i32::from(s)).collect();
        w.write_interleaved(&i32_samples).unwrap();
        w.finish().unwrap();
    }

    // Inject an fsync error ONLY on segment 2 (file sync, not directory sync).
    let run1_id = "aa550001";
    let sync_calls: Arc<Mutex<Vec<(String, bool)>>> = Arc::new(Mutex::new(Vec::new()));
    let sync_calls_cb = Arc::clone(&sync_calls);
    let sync_fn: SyncFn = Arc::new(move |path: &Path, is_dir: bool| {
        let name = path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or_default()
            .to_string();
        sync_calls_cb.lock().unwrap().push((name.clone(), is_dir));
        if !is_dir && name == format!("{run1_id}_00000002.part.flac") {
            return Err("injected fsync EIO on seq 2".to_string());
        }
        fsync_path(path, is_dir)
    });

    let mut cfg = RecorderConfig::default();
    cfg.workspace = ws.clone();
    cfg.mock_source = true;
    cfg.mock_file = Some(wav_path.clone());
    cfg.fast_mock = true;
    cfg.sample_rate_hz = sr;
    cfg.capture_channels = 1;
    cfg.output_channels = 1;
    cfg.sample_format = SampleFormat::S16LE;
    cfg.output_format = OutputFormat::Flac;
    cfg.segment_duration_s = 1;
    cfg.raw_enabled = true;
    cfg.processed_enabled = false;
    cfg.oneshot_segments = Some(5);

    let status = Arc::new(StatusTracker::new("0869-0389-00000000R500".to_string(), 1));
    let stats = Arc::new(RecordingStats::new(0.0, 3600.0));
    let stop = Arc::new(AtomicBool::new(false));
    let outcome = run_pipeline_session_with_options(
        &cfg,
        &status,
        &stats,
        &stop,
        None,
        None,
        None,
        None,
        None,
        None,
        &[],
        false,
        None,
        Some(run1_id.to_string()),
        Some(sync_fn),
    );
    assert_eq!(outcome, PipelineOutcome::CleanStop);

    // 1. Exactly 4 segments in data/raw/ (0, 1, 3, 4), 1 in .buffer/raw/ (2).
    let mut raw_after_run1: Vec<String> = std::fs::read_dir(ws.join("data/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .collect();
    raw_after_run1.sort();
    assert_eq!(
        raw_after_run1.len(),
        4,
        "R5: 4 of 5 segments must promote into data/raw/, got {raw_after_run1:?}"
    );
    assert!(
        !raw_after_run1.iter().any(|n| n.contains("_00000002")),
        "R5: seq 2 must NOT be in data/raw/ after failed fsync: {raw_after_run1:?}"
    );

    let buf_after_run1: Vec<String> = std::fs::read_dir(ws.join(".buffer/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .collect();
    assert_eq!(
        buf_after_run1,
        vec![format!("{run1_id}_00000002.part.flac")],
        "R5: failed segment must stay in .buffer/raw/"
    );

    // 2. The failed file was synced exactly ONCE in run 1 (never retried in this run).
    let seg2_sync_attempts = sync_calls
        .lock()
        .unwrap()
        .iter()
        .filter(|(name, is_dir)| !*is_dir && name == &format!("{run1_id}_00000002.part.flac"))
        .count();
    assert_eq!(
        seg2_sync_attempts, 1,
        "R5: run must not sync failed file again (expected 1 attempt, got {seg2_sync_attempts})"
    );

    // 3. Status reports failed_syncs == 1 and awaiting_promotion == 0.
    assert_eq!(status.failed_syncs(), 1, "R5: failed_syncs must be 1");
    assert_eq!(
        status.awaiting_promotion_count(),
        0,
        "R5: awaiting_promotion must be 0 after session drain"
    );
    let doc = serde_json::to_value(status.build_status_doc(
        &stats,
        json!({}),
        1_798_785_100.0,
        true,
        None,
    ))
    .unwrap();
    assert_eq!(doc["meta"]["recording"]["failed_syncs"], 1);
    assert_eq!(doc["meta"]["recording"]["awaiting_promotion"], 0);
    assert!(doc["meta"]["recording"]["oldest_awaiting_promotion_s"].is_null());

    // 4. Journal has exactly 4 lines for run1 (seq 0, 1, 3, 4 — hole at 2 did not block 3 or 4).
    let read_run1_journal_seqs = |ws: &Path| -> Vec<u64> {
        let mut seqs = Vec::new();
        for ent in std::fs::read_dir(ws.join("journal")).unwrap().flatten() {
            let content = std::fs::read_to_string(ent.path()).unwrap();
            for line in content.lines() {
                if line.trim().is_empty() {
                    continue;
                }
                let v: serde_json::Value = serde_json::from_str(line).unwrap();
                if v["run_id"].as_str() == Some(run1_id) {
                    seqs.push(v["sequence"].as_u64().unwrap());
                }
            }
        }
        seqs.sort();
        seqs
    };
    assert_eq!(
        read_run1_journal_seqs(&ws),
        vec![0, 1, 3, 4],
        "R5: seq 2 must have no journal line in run 1 and must not block seq 3 or 4"
    );

    // 5. Restart in a FRESH PROCESS (real binary): rescues seq 2 from .buffer/raw/ into
    //    data/raw/ and completes the journal hole for seq 2.
    let cfg_path = write_native_test_config(
        &data_root,
        "0869-0389-00000000R500",
        ws_name,
        sr,
        false,
        1,
        10.0,
        10.0,
    );
    let out = Command::new(bin_path())
        .args([
            "run",
            "--instance",
            "0869-0389-00000000R500",
            "--config",
            cfg_path.to_str().unwrap(),
        ])
        .env("SILVASONIC_DATA_ROOT", &data_root)
        .env("SILVASONIC_RUNTIME_PATH", &runtime)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS", "1")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "100")
        .output()
        .expect("spawn fresh recorder process");
    assert!(
        out.status.success(),
        "fresh restart process failed: status={:?}\nstdout={}\nstderr={}",
        out.status.code(),
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );

    // .buffer/raw/ must now be empty.
    let buf_after_restart: Vec<_> = std::fs::read_dir(ws.join(".buffer/raw"))
        .unwrap()
        .flatten()
        .collect();
    assert!(
        buf_after_restart.is_empty(),
        "R5: fresh-process rescue must clear .buffer/raw/, got {buf_after_restart:?}"
    );

    // All 5 segments of run1 must now be in data/raw/ and decode sample-exact.
    let mut run1_files: Vec<(u64, PathBuf)> = std::fs::read_dir(ws.join("data/raw"))
        .unwrap()
        .flatten()
        .filter_map(|e| {
            let name = e.file_name().to_string_lossy().into_owned();
            let marker = format!("_{run1_id}_");
            let idx = name.find(&marker)?;
            let rest = &name[idx + marker.len()..];
            let seq: u64 = rest.get(..8)?.parse().ok()?;
            Some((seq, e.path()))
        })
        .collect();
    run1_files.sort_by_key(|(s, _)| *s);
    assert_eq!(
        run1_files.iter().map(|(s, _)| *s).collect::<Vec<_>>(),
        vec![0, 1, 2, 3, 4],
        "R5: all 5 segments of run1 must be in data/raw/ after fresh-process rescue"
    );
    let mut decoded_all = Vec::with_capacity(total_frames);
    for (_, path) in &run1_files {
        decoded_all.extend(decode_flac_to_pcm_i16(path));
    }
    assert_eq!(
        decoded_all, expected_pcm,
        "R5: all 5 rescued+promoted segments must be sample-exact"
    );

    // All 5 lines for run1 must be present in the journal (hole seq 2 completed!).
    assert_eq!(
        read_run1_journal_seqs(&ws),
        vec![0, 1, 2, 3, 4],
        "R5: journal completion after restart must fill the seq 2 hole in the middle"
    );

    // verify must be completely green with 0 unjournaled files.
    let v = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
    assert!(
        v.ok && v.errors.is_empty(),
        "R5: verify must pass after restart rescue + journal completion: {v:#?}"
    );
    assert_eq!(
        v.unjournaled_files, 0,
        "R5: zero unjournaled files expected after completion: {v:#?}"
    );
    assert!(
        v.journal_entries_checked >= 6,
        "R5: expected >= 6 journal entries (5 from run1 + 1 from restart), got {}",
        v.journal_entries_checked
    );
}

#[test]
fn r6_promotion_stall_keeps_recording_and_watchdog_tracks_writer_progress() {
    use silvasonic_recorder::durable::{fsync_path, SyncFn};
    use silvasonic_recorder::journal::JournalOpenCounts;
    use silvasonic_recorder::pipeline::{run_pipeline_session_with_options, PipelineOutcome};
    use silvasonic_recorder::wav::WavWriter;
    use std::sync::{Condvar, Mutex};
    use std::time::Instant;

    let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());

    // -------------------------------------------------------------------------
    // Part A: A promotion sync stall longer than BOTH stall_timeout_s (0.4 s)
    // and wd_timeout (0.8 s) must NOT trigger a stall/restart or drop any sample.
    // Every queued segment promotes in strict FIFO order once sync returns.
    // -------------------------------------------------------------------------
    let ws_a = tmp.path().join("r6-promo-stall");
    init_workspace(&ws_a).unwrap();

    let sr = 48_000u32;
    let total_frames = (sr as usize) * 4;
    let expected_pcm: Vec<i16> = (0..total_frames)
        .map(|i| ((i % 27_103) as i32 - 13_551) as i16)
        .collect();
    let wav_path = tmp.path().join("r6_input_4s.wav");
    {
        let mut w = WavWriter::create(&wav_path, sr, 1, SampleFormat::S16LE).unwrap();
        let i32_samples: Vec<i32> = expected_pcm.iter().map(|&s| i32::from(s)).collect();
        w.write_interleaved(&i32_samples).unwrap();
        w.finish().unwrap();
    }

    let run_id = "aa660001";
    let (entered_tx, entered_rx) = std::sync::mpsc::channel::<()>();
    let gate = Arc::new((Mutex::new(false), Condvar::new()));
    let gate_cb = Arc::clone(&gate);
    let promotion_order: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
    let order_cb = Arc::clone(&promotion_order);

    let sync_fn: SyncFn = Arc::new(move |path: &Path, is_dir: bool| {
        let name = path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or_default()
            .to_string();
        if !is_dir && name == format!("{run_id}_00000000.part.flac") {
            let _ = entered_tx.send(());
            let (m, cv) = &*gate_cb;
            let mut open = m.lock().unwrap();
            while !*open {
                open = cv.wait(open).unwrap();
            }
        }
        let res = fsync_path(path, is_dir);
        if !is_dir && res.is_ok() {
            order_cb.lock().unwrap().push(name);
        }
        res
    });

    let mut cfg_a = RecorderConfig::default();
    cfg_a.workspace = ws_a.clone();
    cfg_a.mock_source = true;
    cfg_a.mock_file = Some(wav_path);
    cfg_a.fast_mock = false;
    cfg_a.sample_rate_hz = sr;
    cfg_a.capture_channels = 1;
    cfg_a.output_channels = 1;
    cfg_a.sample_format = SampleFormat::S16LE;
    cfg_a.output_format = OutputFormat::Flac;
    cfg_a.segment_duration_s = 1;
    cfg_a.raw_enabled = true;
    cfg_a.processed_enabled = false;
    cfg_a.stall_timeout_s = 0.4; // wd_timeout = 0.8 s, wd_interval = 0.267 s
    cfg_a.oneshot_segments = Some(4);

    let status_a = Arc::new(StatusTracker::new("0869-0389-00000000R60A".to_string(), 1));
    let stats_a = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop_a = Arc::new(AtomicBool::new(false));
    let counts_a = Arc::new(JournalOpenCounts::default());

    let status_bg = Arc::clone(&status_a);
    let stats_bg = Arc::clone(&stats_a);
    let stop_bg = Arc::clone(&stop_a);
    let counts_bg = Arc::clone(&counts_a);
    let session_handle = thread::spawn(move || {
        run_pipeline_session_with_options(
            &cfg_a,
            &status_bg,
            &stats_bg,
            &stop_bg,
            None,
            None,
            None,
            None,
            None,
            None,
            &[],
            false,
            Some(counts_bg),
            Some(run_id.to_string()),
            Some(sync_fn),
        )
    });

    // Wait deterministically until the mover enters blocked fsync on seq 0.
    entered_rx
        .recv_timeout(Duration::from_secs(4))
        .expect("mover must enter blocked fsync on seq 0");
    let pings_at_block = counts_a.watchdog_pings();

    // Hold the sync blocked for > 1.3 s (> both stall_timeout_s=0.4s and wd_timeout=0.8s)
    // until at least 2 segments are queued awaiting promotion while recording keeps running.
    let hold_start = Instant::now();
    let deadline = hold_start + Duration::from_secs(4);
    while Instant::now() < deadline {
        if hold_start.elapsed() >= Duration::from_millis(1300)
            && status_a.awaiting_promotion_count() >= 2
        {
            break;
        }
        thread::sleep(Duration::from_millis(25));
    }
    assert!(
        status_a.awaiting_promotion_count() >= 2,
        "R6: expected >= 2 segments awaiting promotion while seg 0 sync is blocked, got {}",
        status_a.awaiting_promotion_count()
    );
    let mid_doc = serde_json::to_value(status_a.build_status_doc(
        &stats_a,
        json!({}),
        1_798_785_100.0,
        true,
        None,
    ))
    .unwrap();
    let oldest_age = mid_doc["meta"]["recording"]["oldest_awaiting_promotion_s"]
        .as_f64()
        .expect("oldest_awaiting_promotion_s must be non-null while blocked");
    assert!(
        oldest_age >= 1.0,
        "R6: oldest_awaiting_promotion_s must reflect blocked age (>= 1.0 s), got {oldest_age}"
    );
    assert!(
        std::fs::read_dir(ws_a.join("data/raw"))
            .unwrap()
            .next()
            .is_none(),
        "R6/R1: nothing may enter data/raw/ while seg 0 sync is still blocked"
    );
    let pings_after_block = counts_a.watchdog_pings();
    assert!(
        pings_after_block >= pings_at_block + 3,
        "R6: WATCHDOG=1 pings must keep firing while promotion sync is blocked (before={pings_at_block}, after={pings_after_block})"
    );

    // Release sync -> session completes cleanly with zero drops, FIFO order, exact PCM.
    {
        let (m, cv) = &*gate;
        *m.lock().unwrap() = true;
        cv.notify_all();
    }

    let outcome_a = session_handle.join().expect("session A join");
    assert_eq!(
        outcome_a,
        PipelineOutcome::CleanStop,
        "R6: a promotion sync stall longer than stall_timeout_s and wd_timeout must NOT stall/restart"
    );
    assert_eq!(
        status_a.awaiting_promotion_count(),
        0,
        "R6: awaiting_promotion must return to 0 after sync unblocks"
    );
    let end_doc = serde_json::to_value(status_a.build_status_doc(
        &stats_a,
        json!({}),
        1_798_785_110.0,
        true,
        None,
    ))
    .unwrap();
    assert_eq!(end_doc["recorder"]["frames_dropped"], 0);
    assert_eq!(end_doc["meta"]["recording"]["ring_overruns"], 0);
    assert_eq!(end_doc["meta"]["recording"]["overruns"], 0);

    let expected_order: Vec<String> = (0..4)
        .map(|i| format!("{run_id}_{i:08}.part.flac"))
        .collect();
    assert_eq!(
        *promotion_order.lock().unwrap(),
        expected_order,
        "R6: all waiting segments must promote in strict FIFO order once sync returns"
    );

    let mut promoted_files: Vec<PathBuf> = std::fs::read_dir(ws_a.join("data/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .collect();
    promoted_files.sort();
    assert_eq!(promoted_files.len(), 4);
    let mut decoded_all = Vec::with_capacity(total_frames);
    for p in &promoted_files {
        decoded_all.extend(decode_flac_to_pcm_i16(p));
    }
    assert_eq!(
        decoded_all, expected_pcm,
        "R6: zero samples may be lost during a promotion sync stall"
    );

    // -------------------------------------------------------------------------
    // Part B: A writer stall that exceeds what `ring_buffer_s` can carry MUST
    // still end the session with `PipelineOutcome::Stall` even while capture
    // keeps feeding the ring.
    // -------------------------------------------------------------------------
    let ws_b = tmp.path().join("r6-writer-stall");
    init_workspace(&ws_b).unwrap();

    let mut cfg_b = RecorderConfig::default();
    cfg_b.workspace = ws_b;
    cfg_b.mock_source = true;
    cfg_b.fast_mock = false;
    cfg_b.sample_rate_hz = 48_000;
    cfg_b.capture_channels = 1;
    cfg_b.output_channels = 1;
    cfg_b.sample_format = SampleFormat::S16LE;
    cfg_b.output_format = OutputFormat::Flac;
    cfg_b.segment_duration_s = 1;
    cfg_b.ring_buffer_s = 1;
    cfg_b.raw_enabled = true;
    cfg_b.processed_enabled = false;
    cfg_b.stall_timeout_s = 0.25;
    cfg_b.inject_write_delay_ms = 1_500; // writer blocks 1.5 s > 1 s ring capacity while capture still runs
    cfg_b.oneshot_segments = Some(4);

    let status_b = Arc::new(StatusTracker::new("0869-0389-00000000R60B".to_string(), 1));
    let stats_b = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop_b = Arc::new(AtomicBool::new(false));

    let outcome_b = run_pipeline_session_with_options(
        &cfg_b,
        &status_b,
        &stats_b,
        &stop_b,
        None,
        None,
        None,
        None,
        None,
        None,
        &[],
        false,
        None,
        None,
        None,
    );
    assert!(
        matches!(outcome_b, PipelineOutcome::Stall(_)),
        "R6/M3: writer blocked beyond ring_buffer_s must end with Stall (expected Stall when writer stalls 1.5 s > 1 s ring while capture still feeds ring), got {outcome_b:?}"
    );
}

#[test]
fn r8_all_five_crash_points_recover_every_segment_once_sample_exact() {
    use silvasonic_recorder::config::{OutputFormat, RecorderConfig, SampleFormat};
    use silvasonic_recorder::contracts::OutputFormatKind;
    use silvasonic_recorder::durable::{
        fsync_path, rescue_orphans_for_active_runs_with_failed, rescue_orphans_with_sync_fn,
        set_target_xattr, ActiveRunSet, DurableMover, FailedSyncSet, PromoteRequest, RenameFn,
        SyncFn,
    };
    use silvasonic_recorder::journal::complete_last_run_journal_counted_with_active_runs;
    use silvasonic_recorder::pipeline::{run_pipeline_session_with_options, PipelineOutcome};
    use silvasonic_recorder::stats::RecordingStats;
    use silvasonic_recorder::status::StatusTracker;
    use silvasonic_recorder::verify::verify_paths;
    use silvasonic_recorder::wav::WavWriter;
    use std::panic::{catch_unwind, AssertUnwindSafe};
    use std::sync::atomic::{AtomicUsize, Ordering};

    struct SimulatedCrash;

    let sr = 48_000u32;
    let make_pcm = |seed: i32, frames: usize| -> Vec<i16> {
        (0..frames)
            .map(|i| (((i as i32 + seed * 137) % 23_003) - 11_501) as i16)
            .collect()
    };

    let write_finished_part =
        |part_path: &Path, run_id: &str, started_at: &str, target_name: &str, pcm: &[i16]| {
            let tags = [
                ("SILVASONIC_RECORDER", "silvasonic-recorder/0.10.0-dev"),
                ("SILVASONIC_STREAM", "raw"),
                ("SILVASONIC_RUN_ID", run_id),
                ("SILVASONIC_SEQ", "0"),
                ("SILVASONIC_STARTED_AT", started_at),
                ("SILVASONIC_CLOCK_SYNCED", "true"),
            ];
            let mut enc =
                FlacEncoder::create(part_path, sr, 1, 16, 5, pcm.len() as u64, &tags).unwrap();
            let i32_samples: Vec<i32> = pcm.iter().map(|&s| i32::from(s)).collect();
            enc.write_interleaved(&i32_samples).unwrap();
            enc.finish().unwrap();
            let _ = set_target_xattr(part_path, target_name);
        };

    // Exact production recovery sequence from `lifecycle.rs`: rescue orphans (skipping
    // active runs and failed-sync paths) then complete the journal using ONLY
    // `outcome.promoted_runs` and the workspace's own journal — never forged test hints (L1).
    let rescue_and_complete = |ws: &Path, next_run_id: &str| {
        let active = ActiveRunSet::new();
        let failed = FailedSyncSet::new();
        let outcome = rescue_orphans_for_active_runs_with_failed(
            ws,
            Some(next_run_id),
            &active,
            &failed,
            Some(1),
            None,
        );
        assert_eq!(outcome.report.rescue_io_errors, 0);
        assert_eq!(outcome.report.rescued_damaged_segments, 0);
        complete_last_run_journal_counted_with_active_runs(
            ws,
            Some(next_run_id),
            Some(&active),
            &outcome.promoted_runs,
            None,
            None,
        )
        .expect("journal completion after rescue");
    };

    let assert_recovered_once_exact = |label: &str,
                                       ws: &Path,
                                       target_name: &str,
                                       expected_pcm: &[i16]| {
        let raw_entries: Vec<String> = std::fs::read_dir(ws.join("data/raw"))
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        assert_eq!(
            raw_entries,
            vec![target_name.to_string()],
            "R8 ({label}): segment must be in data/raw/ exactly once, got {raw_entries:?}"
        );

        let buf_entries: Vec<String> = std::fs::read_dir(ws.join(".buffer/raw"))
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        assert!(
            buf_entries.is_empty(),
            "R8 ({label}): .buffer/raw/ must be empty after restart rescue (no duplicates/collisions), got {buf_entries:?}"
        );

        let recovered_dir = ws.join("data/recovered");
        let recovered_entries: Vec<String> = if recovered_dir.exists() {
            std::fs::read_dir(&recovered_dir)
                .unwrap()
                .flatten()
                .map(|e| e.file_name().to_string_lossy().into_owned())
                .collect()
        } else {
            Vec::new()
        };
        assert!(
            recovered_entries.is_empty(),
            "R8 ({label}): nothing may be in data/recovered/ that is also in data/raw/, got {recovered_entries:?}"
        );

        let decoded = decode_flac_to_pcm_i16(&ws.join("data/raw").join(target_name));
        assert_eq!(
            decoded, expected_pcm,
            "R8 ({label}): decoded audio must be sample-exact"
        );

        let v = verify_paths(
            OutputFormatKind::Flac,
            std::slice::from_ref(&ws.to_path_buf()),
        );
        assert!(
            v.ok && v.errors.is_empty() && v.unjournaled_files == 0,
            "R8 ({label}): verify must pass with 0 unjournaled files: {v:#?}"
        );
    };

    let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());

    // -------------------------------------------------------------------------
    // Crash Point 1 (F6): Real dual-stream recorder pipeline closes segment 0 in
    // `.buffer/{raw,processed}/` and crashes right before `fsync` runs.
    // -------------------------------------------------------------------------
    {
        let ws = tmp.path().join("cp1");
        init_workspace(&ws).unwrap();
        let pcm = make_pcm(1, sr as usize);
        let wav_path = tmp.path().join("cp1_input.wav");
        {
            let mut w = WavWriter::create(&wav_path, sr, 1, SampleFormat::S16LE).unwrap();
            let i32_samples: Vec<i32> = pcm.iter().map(|&s| i32::from(s)).collect();
            w.write_interleaved(&i32_samples).unwrap();
            w.finish().unwrap();
        }
        let run_id = "aa880001";
        let sync_fn: SyncFn = Arc::new(|_p, _is_dir| {
            Err("simulated crash right after segment close before sync".to_string())
        });
        let cfg = RecorderConfig {
            workspace: ws.clone(),
            mock_source: true,
            fast_mock: true,
            mock_file: Some(wav_path),
            sample_rate_hz: sr,
            capture_channels: 1,
            output_channels: 1,
            sample_format: SampleFormat::S16LE,
            output_format: OutputFormat::Flac,
            segment_duration_s: 1,
            raw_enabled: true,
            processed_enabled: true,
            oneshot_segments: Some(1),
            ..Default::default()
        };
        let status = StatusTracker::new("0869-0389-00000000R801".to_string(), 1);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let stop = Arc::new(AtomicBool::new(false));
        let out = run_pipeline_session_with_options(
            &cfg,
            &status,
            &stats,
            &stop,
            None,
            None,
            None,
            None,
            None,
            None,
            &[],
            false,
            None,
            Some(run_id.to_string()),
            Some(sync_fn),
        );
        assert_eq!(out, PipelineOutcome::CleanStop);
        assert!(std::fs::read_dir(ws.join("data/raw"))
            .unwrap()
            .next()
            .is_none());
        assert!(std::fs::read_dir(ws.join("data/processed"))
            .unwrap()
            .next()
            .is_none());
        assert_eq!(
            std::fs::read_dir(ws.join(".buffer/raw"))
                .unwrap()
                .flatten()
                .count(),
            1,
            "CP1: real recorder pipeline must leave closed raw part in .buffer/raw/"
        );
        assert_eq!(
            std::fs::read_dir(ws.join(".buffer/processed"))
                .unwrap()
                .flatten()
                .count(),
            1,
            "CP1: real recorder pipeline must leave closed processed part in .buffer/processed/"
        );

        rescue_and_complete(&ws, "bb880001");
        let raw_entries: Vec<String> = std::fs::read_dir(ws.join("data/raw"))
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        let proc_entries: Vec<String> = std::fs::read_dir(ws.join("data/processed"))
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        assert_eq!(raw_entries.len(), 1);
        assert_eq!(
            proc_entries, raw_entries,
            "CP1: dual-stream rescue must promote matching raw and processed filenames"
        );
        assert!(std::fs::read_dir(ws.join(".buffer/processed"))
            .unwrap()
            .next()
            .is_none());
        assert_recovered_once_exact(
            "CP1 real-pipeline-dual-stream-after-close",
            &ws,
            &raw_entries[0],
            &pcm,
        );
    }

    // -------------------------------------------------------------------------
    // Crash Point 2: During fsync(src) (fault injected inside file sync).
    // -------------------------------------------------------------------------
    {
        let ws = tmp.path().join("cp2");
        init_workspace(&ws).unwrap();
        let pcm = make_pcm(2, sr as usize);
        let run_id = "aa880002";
        let target = format!("2026-12-10T10-00-02Z_1s_{run_id}_00000000.flac");
        let part = ws.join(format!(".buffer/raw/{run_id}_00000000.part.flac"));
        write_finished_part(&part, run_id, "2026-12-10T10:00:02Z", &target, &pcm);

        let sync_fn: SyncFn = Arc::new(|_p, is_dir| {
            if !is_dir {
                return Err("simulated crash during file fsync".to_string());
            }
            Ok(())
        });
        let mut mover = DurableMover::with_hooks("raw", sync_fn, None, None);
        mover.enqueue(PromoteRequest {
            src: part.clone(),
            data_dir: ws.join("data/raw"),
            final_name: target.clone(),
            size_bytes: std::fs::metadata(&part).unwrap().len(),
            seq: 0,
        });
        assert!(mover.finish_and_wait_until(std::time::Instant::now() + Duration::from_secs(5)));
        assert!(std::fs::read_dir(ws.join("data/raw"))
            .unwrap()
            .next()
            .is_none());

        rescue_and_complete(&ws, "bb880002");
        assert_recovered_once_exact("CP2 during-sync", &ws, &target, &pcm);
    }

    // -------------------------------------------------------------------------
    // Crash Point 3: After fsync(src) returns Ok and BEFORE rename(2).
    // -------------------------------------------------------------------------
    {
        let ws = tmp.path().join("cp3");
        init_workspace(&ws).unwrap();
        let pcm = make_pcm(3, sr as usize);
        let run_id = "aa880003";
        let target = format!("2026-12-10T10-00-03Z_1s_{run_id}_00000000.flac");
        let part = ws.join(format!(".buffer/raw/{run_id}_00000000.part.flac"));
        write_finished_part(&part, run_id, "2026-12-10T10:00:03Z", &target, &pcm);

        let file_syncs = Arc::new(AtomicUsize::new(0));
        let fs_cb = Arc::clone(&file_syncs);
        let sync_fn: SyncFn = Arc::new(move |p, is_dir| {
            let res = fsync_path(p, is_dir);
            if !is_dir && res.is_ok() {
                fs_cb.fetch_add(1, Ordering::SeqCst);
            }
            res
        });
        let rename_fn: RenameFn =
            Arc::new(|_src, _dst| Err(std::io::Error::other("simulated crash before rename")));
        let mut mover = DurableMover::with_hooks("raw", sync_fn, Some(rename_fn), None);
        mover.enqueue(PromoteRequest {
            src: part.clone(),
            data_dir: ws.join("data/raw"),
            final_name: target.clone(),
            size_bytes: std::fs::metadata(&part).unwrap().len(),
            seq: 0,
        });
        assert!(mover.finish_and_wait_until(std::time::Instant::now() + Duration::from_secs(5)));
        assert_eq!(file_syncs.load(Ordering::SeqCst), 1);
        assert!(std::fs::read_dir(ws.join("data/raw"))
            .unwrap()
            .next()
            .is_none());

        rescue_and_complete(&ws, "bb880003");
        assert_recovered_once_exact("CP3 after-sync-before-rename", &ws, &target, &pcm);
    }

    // -------------------------------------------------------------------------
    // Crash Point 4 (L1): Real 2-segment pipeline run where segment 0 promotes
    // and journals normally, and segment 1 crashes AFTER `rename(2)` and BEFORE
    // `fsync(data_dir)`. Production recovery (`rescue_and_complete` with no
    // forged hints) discovers the prior run from the journal and backfills seg 1.
    // -------------------------------------------------------------------------
    {
        let ws = tmp.path().join("cp4");
        init_workspace(&ws).unwrap();
        let pcm0 = make_pcm(40, sr as usize);
        let pcm1 = make_pcm(41, sr as usize);
        let wav_path = tmp.path().join("cp4_input.wav");
        {
            let mut w = WavWriter::create(&wav_path, sr, 1, SampleFormat::S16LE).unwrap();
            let i32_samples: Vec<i32> = pcm0
                .iter()
                .chain(pcm1.iter())
                .map(|&s| i32::from(s))
                .collect();
            w.write_interleaved(&i32_samples).unwrap();
            w.finish().unwrap();
        }
        let run_id = "aa880004";
        let dir_sync_calls = Arc::new(AtomicUsize::new(0));
        let dir_sync_cb = Arc::clone(&dir_sync_calls);
        let sync_fn: SyncFn = Arc::new(move |p, is_dir| {
            if is_dir && dir_sync_cb.fetch_add(1, Ordering::SeqCst) >= 1 {
                return Err("simulated crash after rename before dir fsync".to_string());
            }
            fsync_path(p, is_dir)
        });
        let cfg = RecorderConfig {
            workspace: ws.clone(),
            mock_source: true,
            fast_mock: true,
            mock_file: Some(wav_path),
            sample_rate_hz: sr,
            capture_channels: 1,
            output_channels: 1,
            sample_format: SampleFormat::S16LE,
            output_format: OutputFormat::Flac,
            segment_duration_s: 1,
            raw_enabled: true,
            processed_enabled: false,
            oneshot_segments: Some(2),
            ..Default::default()
        };
        let status = StatusTracker::new("0869-0389-00000000R804".to_string(), 1);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let stop = Arc::new(AtomicBool::new(false));
        let out = run_pipeline_session_with_options(
            &cfg,
            &status,
            &stats,
            &stop,
            None,
            None,
            None,
            None,
            None,
            None,
            &[],
            false,
            None,
            Some(run_id.to_string()),
            Some(sync_fn),
        );
        assert_eq!(out, PipelineOutcome::CleanStop);

        let mut raw_before: Vec<String> = std::fs::read_dir(ws.join("data/raw"))
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        raw_before.sort();
        assert_eq!(
            raw_before.len(),
            2,
            "CP4: seg 0 (promoted) and seg 1 (renamed before dir sync) must both be in data/raw/: {raw_before:?}"
        );
        assert!(std::fs::read_dir(ws.join(".buffer/raw"))
            .unwrap()
            .next()
            .is_none());

        // Pre-recovery: seg 0 is journaled, seg 1 is unjournaled.
        let v_before = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
        assert_eq!(v_before.journal_entries_checked, 1);
        assert_eq!(v_before.unjournaled_files, 1);

        // Production recovery with zero forged arguments backfills seg 1 cleanly.
        rescue_and_complete(&ws, "bb880004");

        let mut raw_after: Vec<String> = std::fs::read_dir(ws.join("data/raw"))
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        raw_after.sort();
        assert_eq!(raw_after, raw_before);
        assert!(std::fs::read_dir(ws.join(".buffer/raw"))
            .unwrap()
            .next()
            .is_none());
        let recovered_dir = ws.join("data/recovered");
        if recovered_dir.exists() {
            assert!(std::fs::read_dir(&recovered_dir).unwrap().next().is_none());
        }
        assert_eq!(
            decode_flac_to_pcm_i16(&ws.join("data/raw").join(&raw_after[0])),
            pcm0,
            "R8 (CP4): seg 0 PCM must be sample-exact"
        );
        assert_eq!(
            decode_flac_to_pcm_i16(&ws.join("data/raw").join(&raw_after[1])),
            pcm1,
            "R8 (CP4): seg 1 PCM must be sample-exact"
        );
        let v_after = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
        assert!(
            v_after.ok
                && v_after.errors.is_empty()
                && v_after.journal_entries_checked == 2
                && v_after.unjournaled_files == 0,
            "R8 (CP4): verify must pass with 2 journaled segments and 0 unjournaled: {v_after:#?}"
        );
    }

    // -------------------------------------------------------------------------
    // Crash Point 5a (F6): Real fault injected inside rescue AFTER `fsync(data_dir)`
    // returns Ok and BEFORE unlinking the finished `.buffer/raw/*.part.flac` source.
    // -------------------------------------------------------------------------
    {
        let ws = tmp.path().join("cp5a");
        init_workspace(&ws).unwrap();
        let pcm = make_pcm(5, sr as usize);
        let run_id = "aa88005a";
        let target = format!("2026-12-10T10-00-05Z_1s_{run_id}_00000000.flac");
        let part = ws.join(format!(".buffer/raw/{run_id}_00000000.part.flac"));
        write_finished_part(&part, run_id, "2026-12-10T10:00:05Z", &target, &pcm);

        // Inject real crash inside rescue right after dir sync succeeds, before source unlink.
        let crashed = catch_unwind(AssertUnwindSafe(|| {
            rescue_orphans_with_sync_fn(&ws, Some("cc88005a"), Some(1), &|p, is_dir| {
                fsync_path(p, is_dir)?;
                if is_dir {
                    std::panic::panic_any(SimulatedCrash);
                }
                Ok(())
            });
        }));
        assert!(
            crashed.is_err(),
            "CP5a: injected post-dir-sync crash must abort rescue before unlink"
        );
        assert!(
            ws.join("data/raw").join(&target).is_file(),
            "CP5a: promoted file must already exist in data/raw/ at crash point"
        );
        assert!(
            part.is_file(),
            "CP5a: original source must still exist in .buffer/raw/ before unlink"
        );

        rescue_and_complete(&ws, "bb88005a");
        assert_recovered_once_exact(
            "CP5a rescue-promoted-before-unlink-finished",
            &ws,
            &target,
            &pcm,
        );
    }

    // -------------------------------------------------------------------------
    // Crash Point 5b (F6): Real fault injected inside rescue of an UNFINISHED orphan
    // AFTER re-encoding, syncing, linking into `data/raw/`, and `fsync(data_dir)`
    // return Ok — and BEFORE unlinking the scratch file and original `.part.flac`.
    // -------------------------------------------------------------------------
    {
        let ws = tmp.path().join("cp5b");
        init_workspace(&ws).unwrap();
        let run_id = "aa88005b";
        let target = format!("2026-12-10T10-00-06Z_1s_{run_id}_00000000.flac");
        let part = ws.join(format!(".buffer/raw/{run_id}_00000000.part.flac"));

        // Write 32_768 samples (multiple complete FLAC frames) and drop WITHOUT finish() -> unfinished orphan.
        let pcm = make_pcm(6, 32_768);
        {
            let tags = [
                ("SILVASONIC_RECORDER", "silvasonic-recorder/0.10.0-dev"),
                ("SILVASONIC_STREAM", "raw"),
                ("SILVASONIC_RUN_ID", run_id),
                ("SILVASONIC_SEQ", "0"),
                ("SILVASONIC_STARTED_AT", "2026-12-10T10:00:06Z"),
                ("SILVASONIC_CLOCK_SYNCED", "true"),
            ];
            let mut enc = FlacEncoder::create(&part, sr, 1, 16, 5, sr as u64, &tags).unwrap();
            let i32_samples: Vec<i32> = pcm.iter().map(|&s| i32::from(s)).collect();
            enc.write_interleaved(&i32_samples).unwrap();
            enc.finish().unwrap();
        }
        // Simulate mid-segment power cut (zeroed STREAMINFO MD5 + mid-frame truncation) so rescue
        // genuinely takes the re-encode branch into `.rescue_cc88005b_0.flac.tmp`.
        let mut partial = std::fs::read(&part).unwrap();
        partial[26..42].fill(0);
        partial.truncate(partial.len() * 2 / 3 + 7);
        std::fs::write(&part, &partial).unwrap();
        let _ = set_target_xattr(&part, &target);

        let crashed = catch_unwind(AssertUnwindSafe(|| {
            rescue_orphans_with_sync_fn(&ws, Some("cc88005b"), Some(1), &|p, is_dir| {
                fsync_path(p, is_dir)?;
                if is_dir {
                    std::panic::panic_any(SimulatedCrash);
                }
                Ok(())
            });
        }));
        assert!(
            crashed.is_err(),
            "CP5b: injected post-dir-sync crash must abort re-encoding rescue before unlink"
        );

        let promoted_path = ws.join("data/raw").join(&target);
        assert!(
            promoted_path.is_file(),
            "CP5b: re-encoded file must already exist in data/raw/ at crash point"
        );
        assert!(
            part.is_file(),
            "CP5b: original unfinished orphan must still exist in .buffer/raw/ before unlink"
        );
        let scratch_left: Vec<String> = std::fs::read_dir(ws.join(".buffer/raw"))
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .filter(|n| n.starts_with(".rescue_cc88005b_") && n.ends_with(".flac.tmp"))
            .collect();
        assert_eq!(
            scratch_left.len(),
            1,
            "CP5b: interrupted rescue must leave its own real .rescue_cc88005b_*.flac.tmp scratch file before unlink: {scratch_left:?}"
        );

        let expected_rescued_pcm = decode_flac_to_pcm_i16(&promoted_path);
        assert!(
            expected_rescued_pcm.len() >= 16_384,
            "unfinished orphan must yield >= 16384 decoded frames"
        );
        assert_eq!(
            expected_rescued_pcm,
            pcm[..expected_rescued_pcm.len()],
            "first rescue PCM must match original prefix bit-for-bit"
        );

        // Fresh restart cleans `.rescue_cc88005b_*.flac.tmp`, deterministically re-encodes `part`
        // to byte-identical bytes, deduplicates without `.collision`, and journals the segment.
        rescue_and_complete(&ws, "bb88005b");
        assert_recovered_once_exact(
            "CP5b rescue-promoted-before-unlink-reencoded",
            &ws,
            &target,
            &expected_rescued_pcm,
        );
    }
}

#[test]
fn f7_awaiting_promotion_counts_distinct_dual_stream_segments_not_files() {
    use silvasonic_recorder::config::{OutputFormat, RecorderConfig, SampleFormat};
    use silvasonic_recorder::durable::{fsync_path, SyncFn};
    use silvasonic_recorder::pipeline::{run_pipeline_session_with_options, PipelineOutcome};
    use silvasonic_recorder::stats::RecordingStats;
    use silvasonic_recorder::status::StatusTracker;
    use std::sync::{mpsc, Condvar, Mutex};
    use std::time::Instant;

    let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let ws = tmp.path().join("f7-dual-ws");
    init_workspace(&ws).unwrap();

    let raw_gate = Arc::new((Mutex::new(false), Condvar::new()));
    let proc_gate = Arc::new((Mutex::new(false), Condvar::new()));
    let (raw_entered_tx, raw_entered_rx) = mpsc::channel::<()>();
    let (proc_entered_tx, proc_entered_rx) = mpsc::channel::<()>();
    let (proc_dir_done_tx, proc_dir_done_rx) = mpsc::channel::<()>();

    let rg = Arc::clone(&raw_gate);
    let pg = Arc::clone(&proc_gate);
    let sync_fn: SyncFn = Arc::new(move |path: &Path, is_dir: bool| {
        let p = path.to_string_lossy();
        if !is_dir && p.contains("/.buffer/raw/") && p.contains("_00000000.part.") {
            let _ = raw_entered_tx.send(());
            let (m, cv) = &*rg;
            let mut open = m.lock().unwrap();
            while !*open {
                open = cv.wait(open).unwrap();
            }
        } else if !is_dir && p.contains("/.buffer/processed/") && p.contains("_00000000.part.") {
            let _ = proc_entered_tx.send(());
            let (m, cv) = &*pg;
            let mut open = m.lock().unwrap();
            while !*open {
                open = cv.wait(open).unwrap();
            }
        }
        let res = fsync_path(path, is_dir);
        if is_dir && p.ends_with("/data/processed") {
            let _ = proc_dir_done_tx.send(());
        }
        res
    });

    let cfg = RecorderConfig {
        workspace: ws.clone(),
        mock_source: true,
        fast_mock: true,
        sample_rate_hz: 48_000,
        capture_channels: 1,
        output_channels: 1,
        sample_format: SampleFormat::S16LE,
        output_format: OutputFormat::Flac,
        segment_duration_s: 1,
        raw_enabled: true,
        processed_enabled: true,
        oneshot_segments: Some(1),
        stall_timeout_s: 5.0,
        exit_deadline_ms: 5_000,
        ..Default::default()
    };

    let status = StatusTracker::new("0869-0389-00000000F700".to_string(), 1);
    status.set_active_workspace(Some(ws.clone()));
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));

    let st_bg = Arc::clone(&status);
    let stats_bg = Arc::clone(&stats);
    let stop_bg = Arc::clone(&stop);
    let handle = std::thread::spawn(move || {
        run_pipeline_session_with_options(
            &cfg,
            &st_bg,
            &stats_bg,
            &stop_bg,
            None,
            None,
            None,
            None,
            None,
            None,
            &[],
            false,
            None,
            Some("f7000001".to_string()),
            Some(sync_fn),
        )
    });

    raw_entered_rx
        .recv_timeout(Duration::from_secs(3))
        .expect("raw mover must enter fsync on seg 0");
    proc_entered_rx
        .recv_timeout(Duration::from_secs(3))
        .expect("processed mover must enter fsync on seg 0");

    // Both streams of segment 0 are closed and awaiting promotion: must count as 1 segment, not 2 files.
    let doc_both_blocked = serde_json::to_value(status.build_status_doc(
        &stats,
        serde_json::json!({}),
        1_798_785_200.0,
        true,
        None,
    ))
    .unwrap();
    let awaiting_both = doc_both_blocked["meta"]["recording"]["awaiting_promotion"]
        .as_u64()
        .unwrap();

    // Release ONLY processed: raw of segment 0 is still awaiting promotion -> must stay 1.
    {
        let (m, cv) = &*proc_gate;
        *m.lock().unwrap() = true;
        cv.notify_all();
    }
    proc_dir_done_rx
        .recv_timeout(Duration::from_secs(3))
        .expect("processed mover must finish promoting seg 0");
    // Give callback a brief moment to settle after dir sync.
    let settle_deadline = Instant::now() + Duration::from_millis(500);
    while Instant::now() < settle_deadline && stats.total_promoted() == 0 {
        std::thread::sleep(Duration::from_millis(10));
    }
    let awaiting_one_left = status.awaiting_promotion_count();

    // Release raw so session finishes cleanly before assertions panic.
    {
        let (m, cv) = &*raw_gate;
        *m.lock().unwrap() = true;
        cv.notify_all();
    }
    let outcome = handle.join().expect("join session");
    assert_eq!(outcome, PipelineOutcome::CleanStop);

    assert_eq!(
        awaiting_both, 1,
        "F7: one closed dual-stream segment awaiting promotion must report awaiting_promotion=1, not 2 files"
    );
    assert_eq!(
        awaiting_one_left, 1,
        "F7: segment 0 with processed promoted and raw still blocked must remain awaiting_promotion=1"
    );
    assert_eq!(
        status.awaiting_promotion_count(),
        0,
        "F7: awaiting_promotion must return to 0 once all streams of segment 0 are promoted"
    );
}

#[test]
fn f3_blocked_journal_append_never_stalls_writer_or_blocks_promotion() {
    use silvasonic_recorder::clock::{format_rfc3339, now_utc_parts};
    use silvasonic_recorder::config::{OutputFormat, RecorderConfig, SampleFormat};
    use silvasonic_recorder::pipeline::{run_pipeline_session_with_options, PipelineOutcome};
    use silvasonic_recorder::stats::RecordingStats;
    use silvasonic_recorder::status::StatusTracker;
    use std::ffi::CString;
    use std::os::unix::ffi::OsStrExt;
    use std::sync::atomic::Ordering;
    use std::time::Instant;

    let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let ws = tmp.path().join("f3-journal-fifo-ws");
    init_workspace(&ws).unwrap();
    std::fs::create_dir_all(ws.join("journal")).unwrap();

    // Replace today's daily journal with an unread FIFO so ONLY journal open/write blocks
    // while `.buffer/` and `data/` remain completely healthy.
    let (secs, _) = now_utc_parts();
    let date_utc = &format_rfc3339(secs, 0)[..10];
    let fifo_path = ws.join(format!("journal/segments-{date_utc}.jsonl"));
    let c_path = CString::new(fifo_path.as_os_str().as_bytes()).unwrap();
    let rc = unsafe { libc::mkfifo(c_path.as_ptr(), 0o644) };
    assert_eq!(rc, 0, "mkfifo {} failed", fifo_path.display());

    let cfg = RecorderConfig {
        workspace: ws.clone(),
        mock_source: true,
        fast_mock: false,
        sample_rate_hz: 48_000,
        capture_channels: 1,
        output_channels: 1,
        sample_format: SampleFormat::S16LE,
        output_format: OutputFormat::Flac,
        segment_duration_s: 1,
        raw_enabled: true,
        processed_enabled: false,
        stall_timeout_s: 1.0,
        exit_deadline_ms: 800,
        ..Default::default()
    };

    let status = StatusTracker::new("0869-0389-00000000F300".to_string(), 1);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));

    let st_bg = Arc::clone(&status);
    let stats_bg = Arc::clone(&stats);
    let stop_bg = Arc::clone(&stop);
    let handle = std::thread::spawn(move || {
        run_pipeline_session_with_options(
            &cfg,
            &st_bg,
            &stats_bg,
            &stop_bg,
            None,
            None,
            None,
            None,
            None,
            None,
            &[],
            false,
            None,
            Some("f3000001".to_string()),
            None,
        )
    });

    // Wait up to 4.5 s for >= 3 segments to promote into data/raw/ (well past stall_timeout_s=1.0 s),
    // stopping early if the pipeline unexpectedly exits.
    let wait_deadline = Instant::now() + Duration::from_millis(4500);
    while Instant::now() < wait_deadline && !handle.is_finished() {
        let promoted = std::fs::read_dir(ws.join("data/raw"))
            .map(|rd| rd.flatten().count())
            .unwrap_or(0);
        if promoted >= 3 {
            break;
        }
        std::thread::sleep(Duration::from_millis(40));
    }

    stop.store(true, Ordering::Release);
    let out = handle.join().expect("join F3 session");

    // Unblock the journal writer waiting on FIFO open, then unlink the FIFO while keeping
    // the read/write handle open so any queued journal writes finish cleanly and exit.
    let _unblock = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open(&fifo_path);
    let _ = std::fs::remove_file(&fifo_path);

    let promoted = std::fs::read_dir(ws.join("data/raw"))
        .map(|rd| rd.flatten().count())
        .unwrap_or(0);

    assert!(
        !matches!(out, PipelineOutcome::Stall(_)),
        "F3: blocked journal append must never stall the writer: {out:?}"
    );
    assert!(
        !matches!(out, PipelineOutcome::WriteFailed(_)),
        "F3: blocked journal append must not surface WriteFailed on stop: {out:?}"
    );
    assert!(
        promoted >= 3,
        "F3: writer and mover must keep recording and promoting into data/raw/ while journal blocks (promoted={promoted}, out={out:?})"
    );
}
