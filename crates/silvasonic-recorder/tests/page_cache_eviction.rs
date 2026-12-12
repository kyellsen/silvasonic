//! Integration tests proving post-sync page-cache eviction (R2) and cache-advice
//! failure injection (R3) for the native Rust Recorder.

use std::ffi::CString;
use std::fs::{self, File};
use std::mem::MaybeUninit;
use std::os::fd::AsRawFd;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::AtomicBool;
use std::sync::Arc;

use silvasonic_recorder::config::{OutputFormat, RecorderConfig, SampleFormat};
use silvasonic_recorder::durable::{
    init_workspace, rescue_orphans_with_duration, set_target_xattr,
};
use silvasonic_recorder::ffi_flac::FlacEncoder;
use silvasonic_recorder::pipeline::{run_pipeline_session_with_options, PipelineOutcome};
use silvasonic_recorder::stats::RecordingStats;
use silvasonic_recorder::status::StatusTracker;
use silvasonic_recorder::wav::WavWriter;

const ONE_MIB: u64 = 1024 * 1024;
const REQUIRE_NATIVE_TOOLS_ENV: &str = "SILVASONIC_REQUIRE_NATIVE_TOOLS";

fn bin_path() -> &'static str {
    env!("CARGO_BIN_EXE_silvasonic-recorder")
}

fn require_native_tools() -> bool {
    std::env::var(REQUIRE_NATIVE_TOOLS_ENV).as_deref() == Ok("1")
}

/// Decide whether an unavailable host capability (`tmpfs` or missing `mincore`) should
/// skip (`Ok(())`) or fail (`Err(msg)`) under `SILVASONIC_REQUIRE_NATIVE_TOOLS`.
fn check_host_capability(reason: &str, require_native: bool) -> Result<(), String> {
    if require_native {
        Err(format!("{REQUIRE_NATIVE_TOOLS_ENV}=1 but {reason}"))
    } else {
        Ok(())
    }
}

fn skip_or_fail(reason: &str) {
    if let Err(msg) = check_host_capability(reason, require_native_tools()) {
        panic!("{msg}");
    }
    eprintln!("SKIP: {reason}");
}

fn is_memory_backed_fs(path: &Path) -> Result<bool, String> {
    let c_path = CString::new(path.to_string_lossy().as_bytes())
        .map_err(|e| format!("invalid path {}: {e}", path.display()))?;
    let mut stat = MaybeUninit::<libc::statfs>::uninit();
    // SAFETY: `c_path` is a valid NUL-terminated path and `stat.as_mut_ptr()` points to
    // writable storage for a `libc::statfs` struct.
    let rc = unsafe { libc::statfs(c_path.as_ptr(), stat.as_mut_ptr()) };
    if rc != 0 {
        return Err(format!(
            "statfs({}) failed: {}",
            path.display(),
            std::io::Error::last_os_error()
        ));
    }
    // SAFETY: `statfs(2)` returned 0 and initialized `stat`.
    let stat = unsafe { stat.assume_init() };
    let fs_type = stat.f_type as i64;
    let tmpfs_magic = libc::TMPFS_MAGIC as i64;
    // Linux `<linux/magic.h>` RAMFS_MAGIC (not re-exported by `libc` 0.2).
    const RAMFS_MAGIC: i64 = 0x8584_58f6;
    Ok(fs_type == tmpfs_magic || fs_type == RAMFS_MAGIC)
}

/// Create a temporary directory strictly below `CARGO_TARGET_TMPDIR` (never `/tmp`),
/// skipping or failing if that directory lies on a memory-backed filesystem (`tmpfs`/`ramfs`).
fn disk_tempdir() -> Option<tempfile::TempDir> {
    let base = PathBuf::from(env!("CARGO_TARGET_TMPDIR"));
    fs::create_dir_all(&base).expect("create CARGO_TARGET_TMPDIR");
    let tmp = tempfile::tempdir_in(&base).expect("create tempdir below CARGO_TARGET_TMPDIR");
    match is_memory_backed_fs(tmp.path()) {
        Ok(true) => {
            skip_or_fail(&format!(
                "CARGO_TARGET_TMPDIR ({}) is on tmpfs/ramfs; mincore proof requires a disk filesystem",
                tmp.path().display()
            ));
            None
        }
        Ok(false) => Some(tmp),
        Err(reason) => {
            skip_or_fail(&reason);
            None
        }
    }
}

struct MmapGuard {
    ptr: *mut libc::c_void,
    len: usize,
}

impl Drop for MmapGuard {
    fn drop(&mut self) {
        // SAFETY: `self.ptr` and `self.len` were returned by a successful `mmap(2)` call
        // and have not been unmapped yet.
        unsafe {
            libc::munmap(self.ptr, self.len);
        }
    }
}

/// Query the kernel via `mincore(2)` for how many pages of `path` are currently resident in
/// RAM. Returns `Ok((resident_pages, total_pages))` or `Err(reason)` when `mincore(2)` is
/// unavailable on the host.
fn count_resident_pages(path: &Path) -> Result<(usize, usize), String> {
    let file = File::open(path).map_err(|e| format!("open {}: {e}", path.display()))?;
    let len_u64 = file
        .metadata()
        .map_err(|e| format!("stat {}: {e}", path.display()))?
        .len();
    assert!(len_u64 > 0, "expected non-empty file: {}", path.display());
    let len = usize::try_from(len_u64).expect("file length fits in usize");

    // SAFETY: `sysconf(_SC_PAGESIZE)` has no preconditions and returns the system page size.
    let page_size_raw = unsafe { libc::sysconf(libc::_SC_PAGESIZE) };
    assert!(
        page_size_raw > 0,
        "invalid system page size: {page_size_raw}"
    );
    let page_size = page_size_raw as usize;

    // SAFETY: `file.as_raw_fd()` is a valid open regular-file descriptor and `len > 0`.
    let ptr = unsafe {
        libc::mmap(
            std::ptr::null_mut(),
            len,
            libc::PROT_READ,
            libc::MAP_SHARED,
            file.as_raw_fd(),
            0,
        )
    };
    if ptr == libc::MAP_FAILED {
        let err = std::io::Error::last_os_error();
        return Err(format!("mmap({}) failed: {err}", path.display()));
    }
    let _guard = MmapGuard { ptr, len };

    let total_pages = len.div_ceil(page_size);
    let mut vec = vec![0u8; total_pages];
    // SAFETY: `ptr` is page-aligned from `mmap(2)`, covers `len` mapped bytes, and `vec`
    // has `(len + page_size - 1) / page_size` writable bytes as required by `mincore(2)`.
    let rc = unsafe { libc::mincore(ptr, len, vec.as_mut_ptr()) };
    if rc != 0 {
        let err = std::io::Error::last_os_error();
        if matches!(
            err.raw_os_error(),
            Some(libc::ENOSYS | libc::EPERM | libc::EOPNOTSUPP)
        ) {
            return Err(format!("mincore(2) unavailable: {err}"));
        }
        panic!("mincore({}) failed unexpectedly: {err}", path.display());
    }
    let resident_pages = vec.iter().filter(|&&b| (b & 1) != 0).count();
    Ok((resident_pages, total_pages))
}

/// Deterministic incompressible white noise so FLAC frames stay ~16 bits/sample and a
/// 15-second 48 kHz mono S16LE segment exceeds 1 MiB on both `raw` and `processed`.
fn incompressible_pcm_i16(frames: usize, seed: u64) -> Vec<i16> {
    let mut state = seed.max(1);
    let mut out = Vec::with_capacity(frames);
    for _ in 0..frames {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        out.push((state >> 48) as i16);
    }
    out
}

fn single_promoted_file(dir: &Path) -> PathBuf {
    let files: Vec<PathBuf> = fs::read_dir(dir)
        .expect("read promoted stream dir")
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.is_file())
        .collect();
    assert_eq!(
        files.len(),
        1,
        "expected exactly 1 promoted segment in {}, got {files:?}",
        dir.display()
    );
    files.into_iter().next().unwrap()
}

#[test]
fn r2_skip_or_fail_policy_honors_require_native_tools() {
    assert!(check_host_capability("directory is on tmpfs", false).is_ok());
    let err = check_host_capability("directory is on tmpfs", true).unwrap_err();
    assert!(err.contains(REQUIRE_NATIVE_TOOLS_ENV), "err={err}");
    assert!(err.contains("tmpfs"), "err={err}");

    assert!(check_host_capability("mincore unavailable", false).is_ok());
    let err2 = check_host_capability("mincore unavailable", true).unwrap_err();
    assert!(err2.contains(REQUIRE_NATIVE_TOOLS_ENV), "err={err2}");
    assert!(err2.contains("mincore"), "err={err2}");
}

#[test]
fn r2_live_pipeline_evicts_page_cache_for_raw_and_processed_segments() {
    let Some(tmp) = disk_tempdir() else {
        return;
    };
    let ws = tmp.path().join("ws-live");
    init_workspace(&ws).expect("init workspace");

    let sr = 48_000u32;
    let duration_s = 15u32;
    let pcm = incompressible_pcm_i16((sr * duration_s) as usize, 0x51a7_c0de_1234_5678);
    let wav_path = tmp.path().join("noise_15s.wav");
    {
        let mut w = WavWriter::create(&wav_path, sr, 1, SampleFormat::S16LE).unwrap();
        let i32_samples: Vec<i32> = pcm.iter().map(|&s| i32::from(s)).collect();
        w.write_interleaved(&i32_samples).unwrap();
        w.finish().unwrap();
    }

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
        segment_duration_s: duration_s,
        raw_enabled: true,
        processed_enabled: true,
        oneshot_segments: Some(1),
        ..Default::default()
    };
    let status = Arc::new(StatusTracker::new("0869-0389-00000000C001".to_string(), 1));
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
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
        Some("aa110001".to_string()),
        None,
    );
    assert_eq!(outcome, PipelineOutcome::CleanStop);

    for stream in ["raw", "processed"] {
        let promoted = single_promoted_file(&ws.join("data").join(stream));
        let size_bytes = fs::metadata(&promoted).unwrap().len();
        assert!(
            size_bytes >= ONE_MIB,
            "R2: {stream} segment must be >= 1 MiB ({ONE_MIB} B), got {size_bytes} B ({})",
            promoted.display()
        );
        let (resident, total) = match count_resident_pages(&promoted) {
            Ok(counts) => counts,
            Err(reason) => {
                skip_or_fail(&reason);
                return;
            }
        };
        assert_eq!(
            resident,
            0,
            "R2: expected 0 resident pages after promotion for {stream} segment ({size_bytes} B, {total} pages), got {resident} resident pages"
        );
    }
}

#[test]
fn r2_rescue_evicts_page_cache_for_valid_and_reencoded_segments() {
    let Some(tmp) = disk_tempdir() else {
        return;
    };
    let ws = tmp.path().join("ws-rescue");
    init_workspace(&ws).expect("init workspace");

    let sr = 48_000u32;
    let duration_s = 15u32;
    let total_frames = u64::from(sr * duration_s);
    let pcm: Vec<i32> = incompressible_pcm_i16(total_frames as usize, 0x9e37_79b9_7f4a_7c15)
        .into_iter()
        .map(i32::from)
        .collect();

    // 1. Already-valid >= 1 MiB FLAC orphan in `.buffer/raw/`.
    let valid_part = ws.join(".buffer/raw/bb110001_00000000.part.flac");
    let valid_target = "2026-12-12T10-00-00Z_15s_bb110001_00000000.flac";
    {
        let mut enc = FlacEncoder::create(
            &valid_part,
            sr,
            1,
            16,
            5,
            total_frames,
            &[
                ("SILVASONIC_STREAM", "raw"),
                ("SILVASONIC_RUN_ID", "bb110001"),
                ("SILVASONIC_SEQ", "0"),
                ("SILVASONIC_STARTED_AT", "2026-12-12T10:00:00.000000Z"),
                ("SILVASONIC_CLOCK_SYNCED", "true"),
            ],
        )
        .unwrap();
        enc.write_interleaved(&pcm).unwrap();
        enc.finish().unwrap();
    }
    let _ = set_target_xattr(&valid_part, valid_target);

    // 2. Unfinished >= 1.3 MiB FLAC orphan in `.buffer/processed/` (zeroed MD5 + mid-frame
    //    truncation) so rescue MUST re-encode into `.rescue_*.flac.tmp` and promote a >= 1 MiB file.
    let reencode_part = ws.join(".buffer/processed/bb110002_00000000.part.flac");
    let reencode_target = "2026-12-12T10-00-15Z_15s_bb110002_00000000.flac";
    {
        let mut enc = FlacEncoder::create(
            &reencode_part,
            sr,
            1,
            16,
            5,
            total_frames,
            &[
                ("SILVASONIC_STREAM", "processed"),
                ("SILVASONIC_RUN_ID", "bb110002"),
                ("SILVASONIC_SEQ", "0"),
                ("SILVASONIC_STARTED_AT", "2026-12-12T10:00:15.000000Z"),
                ("SILVASONIC_CLOCK_SYNCED", "true"),
            ],
        )
        .unwrap();
        enc.write_interleaved(&pcm).unwrap();
        enc.finish().unwrap();
    }
    let mut partial = fs::read(&reencode_part).unwrap();
    partial[26..42].fill(0);
    let cut = (partial.len() * 9 / 10) + 17;
    partial.truncate(cut);
    fs::write(&reencode_part, &partial).unwrap();
    let _ = set_target_xattr(&reencode_part, reencode_target);

    let report = rescue_orphans_with_duration(&ws, Some(duration_s));
    assert_eq!(report.rescue_io_errors, 0, "report={report:?}");
    assert_eq!(report.failed_syncs, 0, "report={report:?}");

    for (label, path) in [
        (
            "rescued-valid-raw",
            single_promoted_file(&ws.join("data/raw")),
        ),
        (
            "rescued-reencoded-processed",
            single_promoted_file(&ws.join("data/processed")),
        ),
    ] {
        let size_bytes = fs::metadata(&path).unwrap().len();
        assert!(
            size_bytes >= ONE_MIB,
            "R2: {label} segment must be >= 1 MiB ({ONE_MIB} B), got {size_bytes} B ({})",
            path.display()
        );
        let (resident, total) = match count_resident_pages(&path) {
            Ok(counts) => counts,
            Err(reason) => {
                skip_or_fail(&reason);
                return;
            }
        };
        assert_eq!(
            resident,
            0,
            "R2: expected 0 resident pages after rescue for {label} ({size_bytes} B, {total} pages), got {resident} resident pages"
        );
    }
}

#[test]
fn r3_injected_cache_advice_failure_warns_once_promotes_all_and_keeps_error_counters_zero() {
    let base = PathBuf::from(env!("CARGO_TARGET_TMPDIR"));
    fs::create_dir_all(&base).expect("create CARGO_TARGET_TMPDIR");
    let tmp = tempfile::tempdir_in(&base).expect("create tempdir below CARGO_TARGET_TMPDIR");

    let data_root = tmp.path().join("data_root");
    let runtime_dir = tmp.path().join("runtime");
    let instance_id = "0869-0389-00000000F001";
    let ws_name = "ws-fadvise-fault";
    let cfg_dir = data_root.join("config/recorder");
    let ws = data_root.join("recorder").join(ws_name);
    fs::create_dir_all(&cfg_dir).unwrap();
    fs::create_dir_all(&runtime_dir).unwrap();
    init_workspace(&ws).unwrap();

    let cfg_path = cfg_dir.join(format!("{instance_id}.json"));
    let cfg_doc = serde_json::json!({
        "contract_version": 1,
        "revision": 1,
        "instance_id": instance_id,
        "profile_slug": "test_mic",
        "workspace_name": ws_name,
        "device": {"kind": "alsa", "alsa_device": "hw:0,0"},
        "audio": {"sample_rate_hz": 48000, "channels": 1, "sample_format": "S16LE"},
        "processing": {"gain_db": 0.0},
        "stream": {
            "raw_enabled": true,
            "processed_enabled": true,
            "segment_duration_s": 1
        },
        "output_format": "flac",
        "heartbeat_interval_s": 1.0
    });
    fs::write(&cfg_path, serde_json::to_string_pretty(&cfg_doc).unwrap()).unwrap();

    let out = Command::new(bin_path())
        .args([
            "run",
            "--instance",
            instance_id,
            "--config",
            cfg_path.to_str().unwrap(),
        ])
        .env("SILVASONIC_DEVELOPMENT_MODE", "false")
        .env("SILVASONIC_DATA_ROOT", &data_root)
        .env("SILVASONIC_RUNTIME_PATH", &runtime_dir)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_FAST_MOCK", "1")
        .env("SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS", "3")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "100")
        .env(
            "SILVASONIC_RECORDER_TEST_FADVISE_ERRNO",
            libc::EINVAL.to_string(),
        )
        .output()
        .expect("spawn silvasonic-recorder");

    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        out.status.success(),
        "R3: injected cache advice failure must never fail the run (status={:?})\nstdout:\n{stdout}\nstderr:\n{stderr}",
        out.status
    );

    // All 3 segments promoted on both raw and processed; buffer directories drained.
    for stream in ["raw", "processed"] {
        let promoted: Vec<_> = fs::read_dir(ws.join("data").join(stream))
            .unwrap()
            .flatten()
            .collect();
        assert_eq!(
            promoted.len(),
            3,
            "R3: all 3 {stream} segments must promote despite advice failure, got {}",
            promoted.len()
        );
        let leftover: Vec<_> = fs::read_dir(ws.join(".buffer").join(stream))
            .unwrap()
            .flatten()
            .collect();
        assert!(
            leftover.is_empty(),
            "R3: .buffer/{stream} must be empty after promotion, got {leftover:?}"
        );
    }

    let events: Vec<serde_json::Value> = stdout
        .lines()
        .filter(|l| !l.trim().is_empty())
        .map(|l| serde_json::from_str(l).unwrap_or_else(|e| panic!("bad json ({e}): {l}")))
        .collect();

    let advice_warnings: Vec<&serde_json::Value> = events
        .iter()
        .filter(|e| e["event"] == "segment.cache_advice_failed")
        .collect();
    assert_eq!(
        advice_warnings.len(),
        1,
        "R3: expected exactly 1 segment.cache_advice_failed warning in a 3-segment run, got {}:\n{stdout}",
        advice_warnings.len()
    );
    assert_eq!(advice_warnings[0]["level"], "warning");
    assert_eq!(
        advice_warnings[0]["errno"].as_i64(),
        Some(i64::from(libc::EINVAL)),
        "R3: warning must report the errno: {}",
        advice_warnings[0]
    );

    let summary = events
        .iter()
        .find(|e| e["event"] == "recording.final_summary")
        .unwrap_or_else(|| panic!("missing recording.final_summary in stdout:\n{stdout}"));
    assert_eq!(
        summary["total_errors"].as_u64(),
        Some(0),
        "R3: final summary total_errors must remain 0: {summary}"
    );
    assert_eq!(
        summary["pending_errors_since_last_summary"].as_u64(),
        Some(0),
        "R3: final summary pending_errors_since_last_summary must remain 0: {summary}"
    );
    assert_eq!(
        summary["total_promoted"].as_u64(),
        Some(6),
        "R3: all 6 stream files (3 raw + 3 processed) must be promoted: {summary}"
    );

    let status_doc: serde_json::Value = serde_json::from_str(
        &fs::read_to_string(runtime_dir.join(instance_id).join("status.json")).unwrap(),
    )
    .unwrap();
    assert_eq!(
        status_doc["meta"]["recording"]["failed_syncs"].as_u64(),
        Some(0),
        "R3: status failed_syncs must remain 0: {status_doc}"
    );
}
