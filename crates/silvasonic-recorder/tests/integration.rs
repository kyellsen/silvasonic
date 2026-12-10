#![allow(clippy::field_reassign_with_default)]
//! Comprehensive integration and stress tests for `silvasonic-recorder`.

use std::io::{Read, Write};
use std::net::TcpStream;
use std::os::unix::net::UnixDatagram;
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::Duration;

use silvasonic_recorder::capture::{
    mock_sine_sample_i16, mock_sine_sample_i24, mock_sine_sample_i32, InjectedXrun,
};
use silvasonic_recorder::config::{OutputFormat, RecorderConfig, SampleFormat};
use silvasonic_recorder::durable::{init_workspace, is_valid_segment_filename, rescue_orphans};
use silvasonic_recorder::ffi_flac::FlacEncoder;
use silvasonic_recorder::health::{spawn_health_server_bound, spawn_heartbeat_thread, HealthState};
use silvasonic_recorder::pipeline::{run_pipeline_once, run_pipeline_once_with_hooks};
use silvasonic_recorder::stats::RecordingStats;
use silvasonic_recorder::wav::read_wav_file;

fn bin_path() -> &'static str {
    env!("CARGO_BIN_EXE_silvasonic-recorder")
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
    cfg.redis_url = None;

    let health = HealthState::new(cfg.output_format);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));

    run_pipeline_once(&cfg, &health, &stats, &stop).expect("pipeline run");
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
    cfg.redis_url = None;

    let health = HealthState::new(cfg.output_format);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));

    run_pipeline_once(&cfg, &health, &stats, &stop).expect("pipeline run");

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
    cfg_wav.redis_url = None;

    let health = HealthState::new(cfg_wav.output_format);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));
    run_pipeline_once(&cfg_wav, &health, &stats, &stop).expect("s32 wav run");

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
    run_pipeline_once(&cfg_flac, &health, &stats, &stop).expect("s32 flac run");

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
    cfg.redis_url = None;

    let health = HealthState::new(cfg.output_format);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));

    run_pipeline_once(&cfg, &health, &stats, &stop).expect("pipeline run");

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
    cfg.redis_url = None;

    let health = HealthState::new(cfg.output_format);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));

    run_pipeline_once(&cfg, &health, &stats, &stop).expect("pipeline run");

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
    cfg.redis_url = None;

    let health = HealthState::new(cfg.output_format);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));

    run_pipeline_once(&cfg, &health, &stats, &stop).expect("pipeline survived write stall");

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
fn health_endpoint_and_status_json_match_contract() {
    let dir = tempfile::tempdir().expect("tempdir");
    let rt_dir = dir.path().join("runtime");
    std::fs::create_dir(&rt_dir).expect("create runtime mount root");
    let health = HealthState::new(OutputFormat::Flac);
    health.set_pipeline_status(true, "recording");
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));

    let (port, srv) =
        spawn_health_server_bound("127.0.0.1", 0, Arc::clone(&health), Arc::clone(&stop))
            .expect("bind health server");
    let hb = spawn_heartbeat_thread(
        "mic-test-01".to_string(),
        dir.path().to_path_buf(),
        Some(rt_dir.clone()),
        None,
        1.0,
        Arc::clone(&health),
        Arc::clone(&stats),
        Arc::clone(&stop),
    );

    thread::sleep(Duration::from_millis(350));

    // Check GET /healthy
    let mut stream = TcpStream::connect(("127.0.0.1", port)).expect("connect /healthy");
    stream
        .write_all(b"GET /healthy HTTP/1.1\r\nHost: localhost\r\n\r\n")
        .unwrap();
    let mut resp = String::new();
    stream.read_to_string(&mut resp).unwrap();
    assert!(resp.starts_with("HTTP/1.1 200 OK"), "resp={resp}");
    let body = resp.split("\r\n\r\n").nth(1).unwrap();
    let v: serde_json::Value = serde_json::from_str(body).unwrap();
    assert_eq!(v["status"], "ok");
    assert_eq!(v["live"], true);
    assert_eq!(v["components"]["pipeline"]["healthy"], true);

    // Check status.json
    let status_path = rt_dir.join("mic-test-01").join("status.json");
    assert!(status_path.is_file(), "status.json not written");
    let status_val: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(&status_path).unwrap()).unwrap();
    assert_eq!(status_val["service"], "recorder");
    assert_eq!(status_val["instance_id"], "mic-test-01");
    assert!(status_val["timestamp"].is_number());
    assert_eq!(status_val["health"]["status"], "ok");
    assert_eq!(status_val["activity"], "recording");
    assert_eq!(status_val["meta"]["recording"]["engine"], "rust");
    assert_eq!(status_val["meta"]["recording"]["format"], "flac");
    assert_eq!(status_val["meta"]["recording"]["active"], true);
    assert_eq!(status_val["meta"]["recording"]["segments_promoted"], 0);
    assert_eq!(status_val["meta"]["recording"]["raw_enabled"], true);
    assert_eq!(status_val["meta"]["recording"]["processed_enabled"], true);
    assert_eq!(status_val["meta"]["recording"]["watchdog_restarts"], 0);
    assert_eq!(status_val["meta"]["recording"]["watchdog_max_restarts"], 5);
    assert_eq!(status_val["meta"]["recording"]["watchdog_giving_up"], false);
    assert!(status_val["meta"]["recording"]["watchdog_last_failure"].is_null());
    assert!(status_val["meta"]["recording"]["clock_synchronized"].is_boolean());

    stop.store(true, Ordering::Relaxed);
    let _ = srv.join();
    let _ = hb.join();
}

#[test]
fn binary_watchdog_giving_up_on_invalid_alsa_device() {
    let dir = tempfile::tempdir().expect("tempdir");
    let output = Command::new(bin_path())
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_RECORDER_MOCK_SOURCE", "false")
        .env(
            "SILVASONIC_RECORDER_DEVICE",
            "hw:invalid_device_should_fail,99",
        )
        .env("SILVASONIC_RECORDER_WORKSPACE", dir.path())
        .env("SILVASONIC_RECORDER_PORT", "0")
        .env("SILVASONIC_REDIS_URL", "")
        .env("SILVASONIC_RECORDER_WATCHDOG_MAX_RESTARTS", "2")
        .env("SILVASONIC_RECORDER_WATCHDOG_BASE_BACKOFF_S", "0.05")
        .output()
        .expect("run binary");

    assert!(
        !output.status.success(),
        "must exit non-zero on watchdog exhaustion"
    );
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        stdout.contains("\"watchdog.giving_up\""),
        "expected watchdog.giving_up JSON log, got:\n{stdout}"
    );
    assert!(
        stdout.contains("\"consecutive_failures\":2"),
        "must respect SILVASONIC_RECORDER_WATCHDOG_MAX_RESTARTS=2, got:\n{stdout}"
    );
}

#[test]
fn binary_clean_sigterm_drains_notifies_systemd_and_exits_zero() {
    let dir = tempfile::tempdir().expect("tempdir");
    let notify_sock_path = dir.path().join("systemd-notify.sock");
    let notify_recv = UnixDatagram::bind(&notify_sock_path).expect("bind notify socket");
    notify_recv.set_nonblocking(true).unwrap();

    let child = Command::new(bin_path())
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_RECORDER_MOCK_SOURCE", "true")
        .env("SILVASONIC_RECORDER_WORKSPACE", dir.path())
        .env("SILVASONIC_RECORDER_PORT", "0")
        .env("SILVASONIC_REDIS_URL", "")
        .env("NOTIFY_SOCKET", &notify_sock_path)
        .env(
            "SILVASONIC_RECORDER_CONFIG_JSON",
            r#"{"audio":{"sample_rate_hz":48000,"channels":1,"sample_format":"S16LE"},"stream":{"raw_enabled":true,"processed_enabled":true,"segment_duration_s":1}}"#,
        )
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn recorder");

    // Wait until at least 2 raw FLAC segments exist
    let raw_dir = dir.path().join("data/raw");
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
        let left: Vec<_> = std::fs::read_dir(dir.path().join(".buffer").join(stream))
            .unwrap()
            .flatten()
            .collect();
        assert!(left.is_empty(), ".buffer/{stream} not empty after SIGTERM");
        let files: Vec<_> = std::fs::read_dir(dir.path().join("data").join(stream))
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
        redis_url: None,
        ..Default::default()
    };

    let health = HealthState::new_from_config(&cfg);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));
    run_pipeline_once(&cfg, &health, &stats, &stop).expect("processed-only run");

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
            redis_url: None,
            ..Default::default()
        };
        let health = HealthState::new_from_config(&cfg);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let stop = Arc::new(AtomicBool::new(false));

        let t0 = std::time::Instant::now();
        run_pipeline_once(&cfg, &health, &stats, &stop).expect("real-time mock run");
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
        let dir = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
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
            watchdog_stall_timeout_s: 15.0,
            watchdog_check_interval_s: 0.1,
            redis_url: None,
            ..Default::default()
        };
        let health = HealthState::new_from_config(&cfg);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let stop = Arc::new(AtomicBool::new(false));

        let t0 = std::time::Instant::now();
        let err = run_pipeline_once(&cfg, &health, &stats, &stop)
            .expect_err(&format!("{label}: rename failure must fail the run"));
        let elapsed = t0.elapsed().as_secs_f64();

        assert!(
            elapsed < 2.5,
            "{label}: dead writer must stop run within 1s of failure (took {elapsed:.2}s, err={err})"
        );
        assert!(
            !err.contains("pipeline stalled"),
            "{label}: real rename error must not be masked by stall timeout: {err}"
        );
        assert!(
            err.contains("rename") || err.contains("Not a directory"),
            "{label}: expected real rename error, got: {err}"
        );
        assert!(
            !health.is_healthy(),
            "{label}: health must be unhealthy after writer failure"
        );
    }
}

#[test]
fn r2_rlimit_fsize_fails_fast_with_real_error_and_nonzero_exit() {
    let dir = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let mut cmd = Command::new(bin_path());
    cmd.args(["--fast-mock"])
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_RECORDER_MOCK_SOURCE", "true")
        .env("SILVASONIC_RECORDER_WORKSPACE", dir.path())
        .env("SILVASONIC_RECORDER_PORT", "0")
        .env("SILVASONIC_REDIS_URL", "")
        .env("SILVASONIC_RECORDER_WATCHDOG_MAX_RESTARTS", "1")
        .env("SILVASONIC_RECORDER_WATCHDOG_STALL_TIMEOUT_S", "20")
        .env(
            "SILVASONIC_RECORDER_CONFIG_JSON",
            r#"{"audio":{"sample_rate_hz":384000,"channels":1,"sample_format":"S16LE"},"stream":{"raw_enabled":true,"processed_enabled":false,"segment_duration_s":1}}"#,
        );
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

    assert!(
        elapsed < 2.0,
        "RLIMIT_FSIZE failure must end within 1s (took {elapsed:.2}s)\nstdout:\n{stdout}"
    );
    assert!(
        !output.status.success(),
        "process must exit non-zero on RLIMIT_FSIZE\nstdout:\n{stdout}"
    );
    assert!(
        output.status.code().is_some(),
        "process must handle EFBIG cleanly instead of dying to unhandled SIGXFSZ: {:?}\nstdout:\n{stdout}",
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
}

#[test]
fn r2_health_and_status_turn_unhealthy_after_segment_plus_ten_seconds() {
    let dir = tempfile::tempdir().expect("tempdir");
    let rt_dir = dir.path().join("runtime");
    std::fs::create_dir(&rt_dir).expect("create runtime root");

    let cfg = RecorderConfig {
        segment_duration_s: 1, // freshness limit = 1 + 10 = 11.0 s
        ..Default::default()
    };
    let health = HealthState::new_from_config(&cfg);
    health.set_pipeline_status(true, "recording");
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));

    let (port, srv) =
        spawn_health_server_bound("127.0.0.1", 0, Arc::clone(&health), Arc::clone(&stop))
            .expect("bind health server");
    let hb = spawn_heartbeat_thread(
        "mic-stale-01".to_string(),
        dir.path().to_path_buf(),
        Some(rt_dir.clone()),
        None,
        0.5,
        Arc::clone(&health),
        Arc::clone(&stats),
        Arc::clone(&stop),
    );

    assert!(
        health.is_healthy(),
        "initially healthy within first segment window"
    );

    // Wait past segment_duration_s (1s) + 10s = 11s without any promotion.
    thread::sleep(Duration::from_millis(11_600));

    assert!(
        !health.is_healthy(),
        "health must turn unhealthy once no segment promoted for > segment + 10s"
    );
    assert!(
        !health.is_active(),
        "active must turn false once promotion is stale"
    );

    // Check GET /healthy returns 503 and names the age of the last promoted segment
    let mut stream = TcpStream::connect(("127.0.0.1", port)).expect("connect /healthy");
    stream
        .write_all(b"GET /healthy HTTP/1.1\r\nHost: localhost\r\n\r\n")
        .unwrap();
    let mut resp = String::new();
    stream.read_to_string(&mut resp).unwrap();
    assert!(
        resp.starts_with("HTTP/1.1 503"),
        "expected 503 Service Unavailable, got: {resp}"
    );
    let body = resp.split("\r\n\r\n").nth(1).unwrap();
    let v: serde_json::Value = serde_json::from_str(body).unwrap();
    assert_eq!(v["status"], "error");
    assert_eq!(v["components"]["pipeline"]["healthy"], false);
    let details = v["components"]["pipeline"]["details"]
        .as_str()
        .unwrap_or("");
    assert!(
        details.contains("promoted") && details.contains("11."),
        "health details must report age of last promoted segment, got: {details:?}"
    );

    // Wait one heartbeat cycle for status.json to reflect unhealthy state
    thread::sleep(Duration::from_millis(700));
    let status_path = rt_dir.join("mic-stale-01").join("status.json");
    let status_val: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(&status_path).unwrap()).unwrap();
    assert_eq!(status_val["health"]["status"], "error");
    assert_eq!(status_val["meta"]["recording"]["active"], false);
    let age = status_val["meta"]["recording"]["last_promoted_age_s"]
        .as_f64()
        .expect("status.json must include meta.recording.last_promoted_age_s");
    assert!(
        age >= 11.0,
        "expected last_promoted_age_s >= 11.0, got {age}"
    );

    stop.store(true, Ordering::Relaxed);
    let _ = srv.join();
    let _ = hb.join();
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
        watchdog_stall_timeout_s: 20.0,
        redis_url: None,
        ..Default::default()
    };

    let health = HealthState::new_from_config(&cfg);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));
    run_pipeline_once(&cfg, &health, &stats, &stop).expect("pipeline run");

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
        redis_url: None,
        ..Default::default()
    };

    let health = HealthState::new_from_config(&cfg);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));
    run_pipeline_once_with_hooks(
        &cfg,
        &health,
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
            redis_url: None,
            ..Default::default()
        };

        let health = HealthState::new_from_config(&cfg);
        let stats = Arc::new(RecordingStats::new(300.0, 300.0));
        let stop = Arc::new(AtomicBool::new(false));
        run_pipeline_once_with_hooks(
            &cfg,
            &health,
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

fn parse_unit_directives(content: &str) -> std::collections::HashMap<String, Vec<String>> {
    let mut map: std::collections::HashMap<String, Vec<String>> = std::collections::HashMap::new();
    for raw_line in content.lines() {
        let line = raw_line.trim();
        if line.is_empty()
            || line.starts_with('#')
            || line.starts_with(';')
            || line.starts_with('[')
        {
            continue;
        }
        if let Some((k, v)) = line.split_once('=') {
            map.entry(k.trim().to_string())
                .or_default()
                .push(v.trim().to_string());
        }
    }
    map
}

fn parse_systemd_seconds(val: &str) -> u64 {
    if let Some(s) = val.strip_suffix('s') {
        s.parse::<u64>().expect("valid seconds")
    } else if let Some(m) = val.strip_suffix("min") {
        m.parse::<u64>().expect("valid minutes") * 60
    } else {
        val.parse::<u64>().expect("valid integer seconds")
    }
}

#[test]
fn r4_systemd_unit_enforces_adr0020_limits_watchdog_timing_and_verifies() {
    let unit_path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../deploy/recorder/silvasonic-recorder@.service");
    let content = std::fs::read_to_string(&unit_path)
        .unwrap_or_else(|e| panic!("failed to read {}: {e}", unit_path.display()));
    let dirs = parse_unit_directives(&content);

    // ADR-0020 resource limits & QoS for the Recorder
    assert_eq!(
        dirs.get("OOMScoreAdjust")
            .and_then(|v| v.last())
            .map(String::as_str),
        Some("-999"),
        "ADR-0020 requires OOMScoreAdjust=-999 for the Recorder"
    );
    assert_eq!(
        dirs.get("MemoryMax")
            .and_then(|v| v.last())
            .map(String::as_str),
        Some("256M"),
        "ADR-0020 requires MemoryMax=256M for the Recorder"
    );
    assert!(
        dirs.contains_key("MemoryLow") || dirs.contains_key("MemoryMin"),
        "unit must protect Recorder working set with MemoryLow or MemoryMin"
    );
    assert_eq!(
        dirs.get("CPUWeight")
            .and_then(|v| v.last())
            .map(String::as_str),
        Some("1000"),
        "unit must set high CPUWeight=1000"
    );
    assert_eq!(
        dirs.get("CPUQuota")
            .and_then(|v| v.last())
            .map(String::as_str),
        Some("100%"),
        "ADR-0020 sets Recorder CPU limit to 1.0 core (CPUQuota=100%)"
    );

    // TimeoutStopSec must exceed full 25 s ring drain + fsync margin
    let stop_sec = dirs
        .get("TimeoutStopSec")
        .and_then(|v| v.last())
        .map(|s| parse_systemd_seconds(s))
        .expect("TimeoutStopSec must be set");
    assert!(
        stop_sec >= 45,
        "TimeoutStopSec ({stop_sec}s) must cover draining a 25s ring + fsync cleanly"
    );

    // Watchdog timing must strictly exceed the full default internal restart back-off sequence
    // (2 + 4 + 8 + 16 = 30 s for max_restarts=5, base_backoff_s=2.0).
    let cfg = RecorderConfig::default();
    let full_backoff_s: f64 = (0..cfg.watchdog_max_restarts.saturating_sub(1))
        .map(|i| cfg.watchdog_base_backoff_s * 2.0f64.powi(i.min(8) as i32))
        .sum();
    let watchdog_sec = dirs
        .get("WatchdogSec")
        .and_then(|v| v.last())
        .map(|s| parse_systemd_seconds(s))
        .expect("WatchdogSec must be set");
    assert!(
        (watchdog_sec as f64) >= full_backoff_s * 2.0,
        "WatchdogSec ({watchdog_sec}s) must comfortably exceed full back-off ({full_backoff_s}s)"
    );

    // Host hardening and localhost-only health bind
    assert_eq!(
        dirs.get("ProtectClock")
            .and_then(|v| v.last())
            .map(String::as_str),
        Some("no")
    );
    assert_eq!(
        dirs.get("MemoryDenyWriteExecute")
            .and_then(|v| v.last())
            .map(String::as_str),
        Some("yes")
    );
    assert!(
        dirs.contains_key("RestrictAddressFamilies"),
        "unit must restrict address families"
    );
    assert!(
        dirs.contains_key("SystemCallFilter"),
        "unit must declare SystemCallFilter"
    );
    let env_entries = dirs.get("Environment").cloned().unwrap_or_default();
    assert!(
        env_entries
            .iter()
            .any(|e| e == "SILVASONIC_RECORDER_HOST=127.0.0.1"),
        "host unit must bind health server to 127.0.0.1, envs={env_entries:?}"
    );

    // Run `systemd-analyze verify` when the tool is installed on the host.
    if Command::new("systemd-analyze")
        .arg("--version")
        .output()
        .is_ok_and(|o| o.status.success())
    {
        let root = tempfile::tempdir().expect("temp root for systemd-analyze");
        let unit_dir = root.path().join("etc/systemd/system");
        let bin_dir = root.path().join("usr/local/bin");
        std::fs::create_dir_all(&unit_dir).unwrap();
        std::fs::create_dir_all(&bin_dir).unwrap();
        let stub_bin = bin_dir.join("silvasonic-recorder");
        std::fs::write(&stub_bin, "#!/bin/sh\nexit 0\n").unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&stub_bin, std::fs::Permissions::from_mode(0o755)).unwrap();
        }
        std::fs::copy(&unit_path, unit_dir.join("silvasonic-recorder@.service")).unwrap();

        let out = Command::new("systemd-analyze")
            .arg(format!("--root={}", root.path().display()))
            .args(["verify", "silvasonic-recorder@test.service"])
            .output()
            .expect("run systemd-analyze verify");
        assert!(
            out.status.success(),
            "systemd-analyze verify failed:\nstdout: {}\nstderr: {}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
    }
}

#[test]
fn r4_watchdog_is_fed_by_capture_loop_before_any_segment_promotion() {
    let dir = tempfile::tempdir().expect("tempdir");
    let notify_sock_path = dir.path().join("systemd-notify.sock");
    let notify_recv = UnixDatagram::bind(&notify_sock_path).expect("bind notify socket");
    notify_recv.set_nonblocking(true).unwrap();

    // 30 s segment duration -> zero segments will be promoted during a 2.5 s run,
    // yet capture liveness must already feed WATCHDOG=1 according to WATCHDOG_USEC!
    let child = Command::new(bin_path())
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_RECORDER_MOCK_SOURCE", "true")
        .env("SILVASONIC_RECORDER_WORKSPACE", dir.path())
        .env("SILVASONIC_RECORDER_PORT", "0")
        .env("SILVASONIC_REDIS_URL", "")
        .env("NOTIFY_SOCKET", &notify_sock_path)
        .env("WATCHDOG_USEC", "1500000") // 1.5 s -> ping every ~0.5 s
        .env(
            "SILVASONIC_RECORDER_CONFIG_JSON",
            r#"{"audio":{"sample_rate_hz":48000,"channels":1,"sample_format":"S16LE"},"stream":{"raw_enabled":true,"processed_enabled":false,"segment_duration_s":30}}"#,
        )
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn recorder");

    thread::sleep(Duration::from_millis(2_200));

    // Confirm no segment was promoted yet while watchdog pings were expected.
    let promoted_before_stop = std::fs::read_dir(dir.path().join("data/raw"))
        .map(|rd| rd.flatten().count())
        .unwrap_or(0);
    assert_eq!(
        promoted_before_stop, 0,
        "test requires 0 promotions during the first 2.2s of a 30s segment"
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
fn r5_invalid_json_and_unknown_sample_format_exit_with_code_2() {
    let dir = tempfile::tempdir().expect("tempdir");

    for (label, config_json, expected_substr) in [
        ("invalid_json", "{not-valid-json", "JSON"),
        (
            "unknown_sample_format",
            r#"{"audio":{"sample_rate_hz":384000,"channels":1,"sample_format":"FLOAT32"}}"#,
            "FLOAT32",
        ),
    ] {
        let output = Command::new(bin_path())
            .env("SILVASONIC_RECORDER_MOCK_SOURCE", "true")
            .env("SILVASONIC_RECORDER_WORKSPACE", dir.path())
            .env("SILVASONIC_RECORDER_PORT", "0")
            .env("SILVASONIC_REDIS_URL", "")
            .env("SILVASONIC_RECORDER_CONFIG_JSON", config_json)
            .args(["--oneshot-segments", "1", "--fast-mock"])
            .output()
            .expect("spawn recorder with bad config");

        let stderr = String::from_utf8_lossy(&output.stderr);
        assert_eq!(
            output.status.code(),
            Some(2),
            "{label}: expected exit code 2 on invalid config, got {:?}, stderr={stderr}",
            output.status
        );
        assert!(
            stderr.contains(expected_substr),
            "{label}: expected {expected_substr:?} in stderr, got: {stderr}"
        );
    }
}

#[test]
fn r5_flac_finish_reports_rlimit_fsize_failure_instead_of_promoting_truncated_file() {
    // 1 s @ 8 kHz mono (or 48 kHz with a tiny limit): set RLIMIT_FSIZE to 512 bytes,
    // which is large enough for the FLAC header (~180 bytes) but smaller than a single
    // finalized 1 s FLAC segment (~10 KiB). Under libFLAC's stdio `init_file`, a small
    // block flushed only in `fclose()` can silently return success; with `init_stream`
    // over a Rust `File`, `finish()` MUST fail and nothing may be promoted into data/raw.
    let dir = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let mut cmd = Command::new(bin_path());
    cmd.args(["--fast-mock", "--oneshot-segments", "1"])
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_RECORDER_MOCK_SOURCE", "true")
        .env("SILVASONIC_RECORDER_WORKSPACE", dir.path())
        .env("SILVASONIC_RECORDER_PORT", "0")
        .env("SILVASONIC_REDIS_URL", "")
        .env("SILVASONIC_RECORDER_WATCHDOG_MAX_RESTARTS", "1")
        .env("SILVASONIC_RECORDER_WATCHDOG_STALL_TIMEOUT_S", "20")
        .env(
            "SILVASONIC_RECORDER_CONFIG_JSON",
            r#"{"audio":{"sample_rate_hz":8000,"channels":1,"sample_format":"S16LE"},"stream":{"raw_enabled":true,"processed_enabled":false,"segment_duration_s":1}}"#,
        );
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
    let promoted = std::fs::read_dir(dir.path().join("data/raw"))
        .map(|rd| rd.flatten().count())
        .unwrap_or(0);
    assert!(
        !output.status.success(),
        "FLAC finish exceeding RLIMIT_FSIZE must fail non-zero, promoted={promoted}\nstdout:\n{stdout}"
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
    init_workspace(dir.path()).expect("init workspace");
    let proc_dir = dir.path().join("data/processed");
    std::fs::set_permissions(&proc_dir, std::fs::Permissions::from_mode(0o555))
        .expect("chmod 555 data/processed");

    struct RestoreDirMode(std::path::PathBuf);
    impl Drop for RestoreDirMode {
        fn drop(&mut self) {
            let _ = std::fs::set_permissions(&self.0, std::fs::Permissions::from_mode(0o755));
        }
    }
    let _restore = RestoreDirMode(proc_dir.clone());

    let mut child = Command::new(bin_path())
        .args(["--fast-mock"])
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_RECORDER_MOCK_SOURCE", "true")
        .env("SILVASONIC_RECORDER_WORKSPACE", dir.path())
        .env("SILVASONIC_RECORDER_PORT", "0")
        .env("SILVASONIC_REDIS_URL", "")
        .env("SILVASONIC_RECORDER_WATCHDOG_MAX_RESTARTS", "2")
        .env("SILVASONIC_RECORDER_WATCHDOG_BASE_BACKOFF_S", "0.05")
        .env("SILVASONIC_RECORDER_WATCHDOG_STALL_TIMEOUT_S", "20")
        .env(
            "SILVASONIC_RECORDER_CONFIG_JSON",
            r#"{"audio":{"sample_rate_hz":48000,"channels":1,"sample_format":"S16LE"},"stream":{"raw_enabled":true,"processed_enabled":true,"segment_duration_s":1}}"#,
        )
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn silvasonic-recorder");

    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(4);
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

    let mut stdout = String::new();
    if let Some(mut out) = child.stdout.take() {
        let _ = std::io::Read::read_to_string(&mut out, &mut stdout);
    }

    let status = exited.unwrap_or_else(|| {
        panic!(
            "binary hung in infinite watchdog restart loop on read-only data/processed\nstdout:\n{stdout}"
        )
    });
    assert!(
        !status.success(),
        "binary must exit non-zero when data/processed is unwritable: {status:?}\nstdout:\n{stdout}"
    );
    let failed_events = stdout
        .matches("\"event\":\"watchdog.pipeline_failed\"")
        .count();
    let giving_up_events = stdout.matches("\"event\":\"watchdog.giving_up\"").count();
    assert_eq!(
        failed_events, 2,
        "expected exactly 2 watchdog.pipeline_failed events, got {failed_events}\nstdout:\n{stdout}"
    );
    assert_eq!(
        giving_up_events, 1,
        "expected watchdog.giving_up event, got {giving_up_events}\nstdout:\n{stdout}"
    );
    let leftover_parts = std::fs::read_dir(dir.path().join(".buffer/processed"))
        .map(|rd| rd.flatten().count())
        .unwrap_or(0);
    assert!(
        leftover_parts <= 2,
        "orphan buffer parts must remain bounded to <= max_restarts (2), got {leftover_parts}"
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
        watchdog_stall_timeout_s: 30.0,
        oneshot_segments: Some(8),
        redis_url: None,
        ..Default::default()
    };

    let health = HealthState::new_from_config(&cfg);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));
    run_pipeline_once(&cfg, &health, &stats, &stop).expect("pipeline completes");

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
    init_workspace(dir.path()).expect("init workspace");
    let broken_link = dir.path().join(".buffer/raw/1a2b3c4d_00000009.part.flac");
    symlink("/nonexistent_orphan_target_rev2_f3", &broken_link).expect("create dangling symlink");

    let output = Command::new(bin_path())
        .args(["--fast-mock", "--oneshot-segments", "1"])
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_RECORDER_MOCK_SOURCE", "true")
        .env("SILVASONIC_RECORDER_WORKSPACE", dir.path())
        .env("SILVASONIC_RECORDER_PORT", "0")
        .env("SILVASONIC_REDIS_URL", "")
        .env(
            "SILVASONIC_RECORDER_CONFIG_JSON",
            r#"{"audio":{"sample_rate_hz":48000,"channels":1,"sample_format":"S16LE"},"stream":{"raw_enabled":true,"processed_enabled":false,"segment_duration_s":1}}"#,
        )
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
    init_workspace(dir.path()).expect("init workspace");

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
    let part = dir.path().join(".buffer/raw/1a2b3c4d_00000000.part.flac");
    std::fs::write(&part, &full_bytes[..trunc_len]).unwrap();
    let _ = std::fs::remove_file(&src_full);

    // Run 1: tight 4 KiB RLIMIT_FSIZE causes EFBIG during re-encode while renames still work.
    let mut cmd1 = Command::new(bin_path());
    cmd1.args(["--fast-mock", "--oneshot-segments", "1"])
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_RECORDER_MOCK_SOURCE", "true")
        .env("SILVASONIC_RECORDER_WORKSPACE", dir.path())
        .env("SILVASONIC_RECORDER_PORT", "0")
        .env("SILVASONIC_REDIS_URL", "")
        .env("SILVASONIC_RECORDER_WATCHDOG_MAX_RESTARTS", "1")
        .env(
            "SILVASONIC_RECORDER_CONFIG_JSON",
            r#"{"audio":{"sample_rate_hz":48000,"channels":1,"sample_format":"S16LE"},"stream":{"raw_enabled":true,"processed_enabled":false,"segment_duration_s":2}}"#,
        );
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
    let recovered_count = std::fs::read_dir(dir.path().join("data/recovered"))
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
        .args(["--fast-mock", "--oneshot-segments", "1"])
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_RECORDER_MOCK_SOURCE", "true")
        .env("SILVASONIC_RECORDER_WORKSPACE", dir.path())
        .env("SILVASONIC_RECORDER_PORT", "0")
        .env("SILVASONIC_REDIS_URL", "")
        .env(
            "SILVASONIC_RECORDER_CONFIG_JSON",
            r#"{"audio":{"sample_rate_hz":48000,"channels":1,"sample_format":"S16LE"},"stream":{"raw_enabled":true,"processed_enabled":false,"segment_duration_s":2}}"#,
        )
        .output()
        .expect("run 2 normal start");
    let stdout2 = String::from_utf8_lossy(&out2.stdout);
    assert!(out2.status.success(), "run 2 failed:\n{stdout2}");
    assert!(
        !part.exists(),
        "orphan must be rescued out of .buffer/raw on next start"
    );
    let rescued: Vec<_> = std::fs::read_dir(dir.path().join("data/raw"))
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
    let ws1 = dir.path().join("ws_damaged");
    let rt1 = dir.path().join("rt_damaged");
    init_workspace(&ws1).expect("init ws1");
    std::fs::create_dir(&rt1).expect("create rt1");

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

    // Run binary in real-time 1 s oneshot so heartbeat thread writes status.json before exit.
    let out = Command::new(bin_path())
        .args(["--oneshot-segments", "1"])
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_INSTANCE_ID", "mic-c1")
        .env("SILVASONIC_RECORDER_MOCK_SOURCE", "true")
        .env("SILVASONIC_RECORDER_WORKSPACE", &ws1)
        .env("SILVASONIC_RUNTIME_PATH", &rt1)
        .env("SILVASONIC_HEARTBEAT_INTERVAL_S", "1.0")
        .env("SILVASONIC_RECORDER_PORT", "0")
        .env("SILVASONIC_REDIS_URL", "")
        .env(
            "SILVASONIC_RECORDER_CONFIG_JSON",
            r#"{"audio":{"sample_rate_hz":48000,"channels":1,"sample_format":"S16LE"},"stream":{"raw_enabled":true,"processed_enabled":false,"segment_duration_s":1}}"#,
        )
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
    let ws2 = dir.path().join("ws_clean");
    let rt2 = dir.path().join("rt_clean");
    init_workspace(&ws2).expect("init ws2");
    std::fs::create_dir(&rt2).expect("create rt2");
    let mut unfinalized = std::fs::read(&src_full).unwrap();
    // Zero the 16-byte STREAMINFO MD5 (bytes 26..42) to force a clean 0-error re-encode.
    unfinalized[26..42].fill(0);
    std::fs::write(
        ws2.join(".buffer/raw/1a2b3c4d_00000001.part.flac"),
        &unfinalized,
    )
    .unwrap();

    let out2 = Command::new(bin_path())
        .args(["--oneshot-segments", "1"])
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_INSTANCE_ID", "mic-c1-clean")
        .env("SILVASONIC_RECORDER_MOCK_SOURCE", "true")
        .env("SILVASONIC_RECORDER_WORKSPACE", &ws2)
        .env("SILVASONIC_RUNTIME_PATH", &rt2)
        .env("SILVASONIC_HEARTBEAT_INTERVAL_S", "1.0")
        .env("SILVASONIC_RECORDER_PORT", "0")
        .env("SILVASONIC_REDIS_URL", "")
        .env(
            "SILVASONIC_RECORDER_CONFIG_JSON",
            r#"{"audio":{"sample_rate_hz":48000,"channels":1,"sample_format":"S16LE"},"stream":{"raw_enabled":true,"processed_enabled":false,"segment_duration_s":1}}"#,
        )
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
fn c2_pending_sync_status_counter_and_startup_in_place_rescue_end_to_end() {
    // End-to-end C-2 test:
    // 1. Live `HealthState::heartbeat_json()` counts files still marked in
    //    `.buffer/pending_sync/{raw,processed}/` under `meta.recording.pending_sync_files`.
    // 2. Startup verifies marked files in place, rescues a marked truncated FLAC with a
    //    full-length STREAMINFO header (passing `flac -t`), clears its marker so
    //    `pending_sync_files` drops to 0, and leaves an unmarked corrupt file untouched.
    let dir = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let ws = dir.path().join("ws");
    let rt = dir.path().join("rt");
    init_workspace(&ws).expect("init ws");
    std::fs::create_dir(&rt).expect("create rt");

    let sr = 48_000u32;
    let total_frames = u64::from(sr) * 4;
    let src_full = dir.path().join("full4s.flac");
    let samples: Vec<i32> = (0..total_frames)
        .map(|i| i32::from(mock_sine_sample_i16(i, sr)))
        .collect();
    {
        let mut enc = FlacEncoder::create(
            &src_full,
            sr,
            1,
            16,
            5,
            total_frames,
            &[
                ("SILVASONIC_STREAM", "raw"),
                ("SILVASONIC_RUN_ID", "2b3c4d5e"),
                ("SILVASONIC_SEQ", "0"),
                ("SILVASONIC_STARTED_AT", "2026-12-10T10:00:00.000000Z"),
                ("SILVASONIC_CLOCK_SYNCED", "true"),
            ],
        )
        .unwrap();
        enc.write_interleaved(&samples).unwrap();
        enc.finish().unwrap();
    }

    let mut trunc = std::fs::read(&src_full).unwrap();
    trunc[26..42].fill(0); // zero MD5, STREAMINFO still claims 4 s
    trunc.truncate(trunc.len() / 2);

    let marked_name = "2026-12-10T10-00-00Z_4s_2b3c4d5e_00000000.flac";
    let unmarked_name = "2026-12-10T10-00-04Z_4s_2b3c4d5e_00000001.flac";
    let marked_path = ws.join("data/raw").join(marked_name);
    let unmarked_path = ws.join("data/raw").join(unmarked_name);
    std::fs::write(&marked_path, &trunc).unwrap();
    std::fs::write(&unmarked_path, &trunc).unwrap();

    let marker_dir = ws.join(".buffer/pending_sync/raw");
    std::fs::create_dir_all(&marker_dir).unwrap();
    let marker = marker_dir.join(marked_name);
    std::fs::write(&marker, b"").unwrap();

    // Before startup rescue runs, status must report pending_sync_files == 1.
    let cfg = RecorderConfig {
        workspace: ws.clone(),
        ..Default::default()
    };
    let health = HealthState::new_from_config(&cfg);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let beat_before = health.heartbeat_json("mic-c2", 10.0, &stats, serde_json::json!({}));
    assert_eq!(
        beat_before["meta"]["recording"]["pending_sync_files"].as_u64(),
        Some(1),
        "status must count files still marked in pending_sync: {beat_before}"
    );

    // Run real binary: startup verifies marked file in place, clears marker, writes status.json.
    let out = Command::new(bin_path())
        .args(["--oneshot-segments", "1"])
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_INSTANCE_ID", "mic-c2")
        .env("SILVASONIC_RECORDER_MOCK_SOURCE", "true")
        .env("SILVASONIC_RECORDER_WORKSPACE", &ws)
        .env("SILVASONIC_RUNTIME_PATH", &rt)
        .env("SILVASONIC_HEARTBEAT_INTERVAL_S", "1.0")
        .env("SILVASONIC_RECORDER_PORT", "0")
        .env("SILVASONIC_REDIS_URL", "")
        .env(
            "SILVASONIC_RECORDER_CONFIG_JSON",
            r#"{"audio":{"sample_rate_hz":48000,"channels":1,"sample_format":"S16LE"},"stream":{"raw_enabled":true,"processed_enabled":false,"segment_duration_s":1}}"#,
        )
        .output()
        .expect("spawn recorder for C-2");
    let stdout = String::from_utf8_lossy(&out.stdout);
    assert!(out.status.success(), "recorder failed:\n{stdout}");

    assert!(!marker.exists(), "marker must be cleared after rescue");
    verify_flac_with_cli(&marked_path);
    assert_eq!(
        std::fs::read(&unmarked_path).unwrap(),
        trunc,
        "unmarked corrupt file in data/raw must remain untouched"
    );
    assert!(
        stdout.contains("\"event\":\"workspace.pending_sync_rescued\""),
        "expected workspace.pending_sync_rescued warning log:\n{stdout}"
    );

    let status_text =
        std::fs::read_to_string(rt.join("mic-c2/status.json")).expect("status.json exists");
    let status: serde_json::Value = serde_json::from_str(&status_text).unwrap();
    assert_eq!(
        status["meta"]["recording"]["pending_sync_files"].as_u64(),
        Some(0),
        "pending_sync_files must drop to 0 once marked file is rescued: {status}"
    );
}

#[test]
fn rev3_f2_fatal_watchdog_exit_flushes_final_status_json_immediately() {
    // Reproduces rev3-F2: with heartbeat_interval_s=10.0 and watchdog_max_restarts=1,
    // a fatal writer failure shortly after a healthy heartbeat tick must still flush
    // the final `status.json` before process exit so callers never see stale
    // `status="ok", active=true, watchdog_giving_up=false` after exit code 1.
    let dir = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let ws = dir.path().join("ws");
    let rt = dir.path().join("rt");
    init_workspace(&ws).expect("init ws");
    std::fs::create_dir(&rt).expect("create rt");

    let mut child = Command::new(bin_path())
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_INSTANCE_ID", "mic-fatal-01")
        .env("SILVASONIC_RECORDER_MOCK_SOURCE", "true")
        .env("SILVASONIC_RECORDER_WORKSPACE", &ws)
        .env("SILVASONIC_RUNTIME_PATH", &rt)
        .env("SILVASONIC_HEARTBEAT_INTERVAL_S", "10.0")
        .env("SILVASONIC_RECORDER_WATCHDOG_MAX_RESTARTS", "1")
        .env("SILVASONIC_RECORDER_PORT", "0")
        .env("SILVASONIC_REDIS_URL", "")
        .env(
            "SILVASONIC_RECORDER_CONFIG_JSON",
            r#"{"audio":{"sample_rate_hz":48000,"channels":1,"sample_format":"S16LE"},"stream":{"raw_enabled":true,"processed_enabled":true,"segment_duration_s":1}}"#,
        )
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
    assert!(
        !status_code.success(),
        "expected non-zero fatal exit code, got {status_code:?}"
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
        final_status["meta"]["recording"]["watchdog_giving_up"], true,
        "final status.json must flush watchdog_giving_up=true on exit: {final_status}"
    );
    assert!(
        final_status["meta"]["recording"]["watchdog_last_failure"]
            .as_str()
            .is_some_and(|s| !s.is_empty()),
        "final status.json must record watchdog_last_failure: {final_status}"
    );
}
