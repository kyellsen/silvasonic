//! Bounded-memory regression test for the compiled `segment` example binary.
//!
//! Spawns the compiled `examples/segment` executable in its own child process under a
//! per-child address-space limit (`RLIMIT_AS` via `ulimit -v`) so the check cannot be
//! perturbed by sibling test threads or allocations in parallel `cargo test` runs.

mod common;

use std::fs::File;
use std::io::Write;
use std::path::Path;
use std::process::{Command, Output};

use serde::Deserialize;
use silvasonic_dsp::SAMPLE_RATE;

/// Virtual address-space limit for each child `segment` invocation (128 MiB in KiB).
///
/// The bounded `segment` binary maps ~15 MiB on x86-64 for a 44-byte truncated WAV
/// (and its `LC_ALL=C` shell wrapper maps ~3.6 MiB), leaving ample headroom across
/// architectures and toolchains while failing immediately on infallible upfront
/// allocations such as an unbounded `raw_buf` (~4.29 GiB / ~8.59 GiB). The fallible
/// `MelStream::with_capacity_samples` pre-allocation cap is guarded directly by the
/// unit test `spectrogram::tests::with_capacity_samples_caps_output_preallocation`.
#[cfg(unix)]
const CHILD_AS_LIMIT_KIB: &str = "131072";

#[derive(Debug, Deserialize)]
struct SegmentOutput {
    n_samples: usize,
    n_frames: usize,
}

fn write_header_only_wav(path: &Path, channels: u16, data_size: u32) {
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

fn run_segment_bounded(bin: &Path, wav_path: &Path) -> Output {
    #[cfg(unix)]
    {
        let mut cmd = Command::new("sh");
        cmd.env_clear().env("LC_ALL", "C");
        for var in ["PATH", "LD_LIBRARY_PATH"] {
            if let Some(val) = std::env::var_os(var) {
                cmd.env(var, val);
            }
        }
        cmd.args(["-c", r#"ulimit -v "$1" && shift && exec "$@""#, "_"])
            .arg(CHILD_AS_LIMIT_KIB)
            .arg(bin)
            .arg(wav_path)
            .output()
            .expect("spawn bounded segment child process")
    }
    #[cfg(not(unix))]
    {
        let _ = (bin, wav_path);
        unreachable!("per-child RLIMIT_AS check is ignored on non-unix targets")
    }
}

#[test]
#[cfg_attr(not(unix), ignore = "per-child RLIMIT_AS requires Unix ulimit -v")]
fn truncated_wav_with_max_data_size_and_huge_channels_do_not_oom() {
    let bin = common::segment_example_bin();

    for (label, channels) in [("maxdata", 1_u16), ("maxch", u16::MAX)] {
        let wav = common::TempFileGuard(std::env::temp_dir().join(format!(
            "silvasonic_dsp_trunc_{label}_{}.wav",
            std::process::id()
        )));
        write_header_only_wav(&wav.0, channels, u32::MAX);

        let output = run_segment_bounded(&bin, &wav.0);
        assert!(
            output.status.success(),
            "case {label} (channels={channels}, data_size=u32::MAX) failed under bounded child address space: status={:?}, stderr={}",
            output.status,
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(
            output.stderr.is_empty(),
            "case {label} unexpected stderr: {}",
            String::from_utf8_lossy(&output.stderr)
        );

        let stdout = String::from_utf8(output.stdout).expect("valid UTF-8 stdout");
        let lines: Vec<&str> = stdout.lines().collect();
        assert_eq!(
            lines.len(),
            1,
            "case {label} expected 1 JSON line: {stdout}"
        );
        let parsed: SegmentOutput = serde_json::from_str(lines[0]).expect("valid JSON");
        assert_eq!(parsed.n_samples, 0, "case {label}");
        assert_eq!(parsed.n_frames, 1, "case {label}");
    }
}

#[test]
#[cfg_attr(not(unix), ignore = "per-child RLIMIT_AS requires Unix ulimit -v")]
fn bounded_oom_check_succeeds_under_utf8_locale() {
    let self_bin = std::env::current_exe().expect("locate current test binary");
    for locale in ["en_US.UTF-8", "de_DE.UTF-8"] {
        let output = Command::new(&self_bin)
            .env("LC_ALL", locale)
            .args([
                "--exact",
                "truncated_wav_with_max_data_size_and_huge_channels_do_not_oom",
                "--nocapture",
            ])
            .output()
            .expect("spawn OOM test under UTF-8 LC_ALL");
        assert!(
            output.status.success(),
            "OOM test failed with LC_ALL={locale}: status={:?}\nstdout={}\nstderr={}",
            output.status,
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
    }
}
