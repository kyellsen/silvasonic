#![allow(dead_code)]

use std::f64::consts::PI;
use std::fs;
use std::path::{Path, PathBuf};

use serde::Deserialize;
use silvasonic_dsp::SAMPLE_RATE;

#[derive(Debug, Deserialize)]
pub struct GoldenSuite {
    pub schema_version: u32,
    pub sample_rate: u32,
    pub filterbank: FilterbankChecks,
    pub cases: Vec<GoldenCase>,
}

#[derive(Debug, Deserialize)]
pub struct FilterbankChecks {
    pub mel_frequencies_128: Vec<f64>,
    pub mel_edges_130: Vec<f64>,
    pub row_sums: Vec<f32>,
    pub sampled_weights: Vec<(usize, usize, f32)>,
}

#[derive(Debug, Deserialize)]
pub struct GoldenCase {
    pub name: String,
    pub n_samples: usize,
    pub n_frames: usize,
    pub input_checks: Vec<(usize, f32)>,
    pub mel_cells: Vec<(usize, usize, f32)>,
    pub window_starts: Vec<usize>,
    pub segment_start: usize,
    pub segment_bin_mean: Vec<f32>,
    pub segment_cells: Vec<(usize, usize, f32)>,
    pub peak_bin_periodicity: PeakPeriodicity,
    pub noise_floor_sample: Vec<f32>,
    pub plain_floor_sample: Vec<f32>,
    pub averaged_floor_sample: Vec<f32>,
    pub triggers: Vec<TriggerGolden>,
}

#[derive(Debug, Deserialize)]
pub struct PeakPeriodicity {
    pub bin: usize,
    pub plain_floor: f64,
    pub periodicity: f64,
}

#[derive(Debug, Deserialize)]
pub struct TriggerGolden {
    pub min_frequency_hz: f64,
    pub threshold_db: f64,
    pub band_start: usize,
    pub background_floor: Vec<f32>,
    pub background_held: Vec<f32>,
    pub frame_levels_db: Vec<f32>,
    pub window_levels_db: Vec<f64>,
    pub active_windows: Vec<bool>,
}

#[derive(Debug, Deserialize)]
pub struct ReferenceGoldenJson {
    pub segment_start_frame: usize,
    pub segment_bin_mean: Vec<f32>,
    pub segment_frame_mean: Vec<f32>,
    pub segment_cells: Vec<(usize, usize, f32)>,
    pub trigger_window_starts: Vec<usize>,
    pub trigger_levels_db: Vec<f64>,
}

pub fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("crates dir")
        .parent()
        .expect("repo root")
        .to_path_buf()
}

pub fn load_golden_suite() -> GoldenSuite {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("tests")
        .join("golden")
        .join("cases.json");
    let raw = fs::read_to_string(&path).expect("read tests/golden/cases.json");
    serde_json::from_str(&raw).expect("parse tests/golden/cases.json")
}

pub fn reference_golden_dir() -> PathBuf {
    repo_root()
        .join("services")
        .join("bats")
        .join("src")
        .join("silvasonic")
        .join("bats")
        .join("golden")
}

pub fn load_reference_golden_json() -> ReferenceGoldenJson {
    let path = reference_golden_dir().join("golden_bsgbat_r1.json");
    let raw = fs::read_to_string(&path).expect("read golden_bsgbat_r1.json");
    serde_json::from_str(&raw).expect("parse golden_bsgbat_r1.json")
}

pub fn read_reference_flac() -> Vec<f32> {
    let path = reference_golden_dir().join("pipistrellus_pipistrellus_xc1195920_1100ms.flac");
    let mut reader = claxon::FlacReader::open(&path).expect("open reference FLAC");
    let info = reader.streaminfo();
    assert_eq!(info.sample_rate, SAMPLE_RATE);
    assert_eq!(info.channels, 1);
    assert_eq!(info.bits_per_sample, 16);
    let scale = 1.0_f32 / 32_768.0_f32;
    reader
        .samples()
        .map(|s| (s.expect("decode FLAC sample") as f32) * scale)
        .collect()
}

pub fn lcg_noise(n_samples: usize, seed: u64, level: f64) -> Vec<f32> {
    let mut out = Vec::with_capacity(n_samples);
    let mut state = seed;
    let inv_2p31 = 1.0_f64 / ((1_u64 << 31) as f64);
    for _ in 0..n_samples {
        state = state
            .wrapping_mul(6364136223846793005)
            .wrapping_add(1442695040888963407);
        let u = ((state >> 32) as f64) * inv_2p31 - 1.0;
        out.push((u * level) as f32);
    }
    out
}

fn hann(length: usize) -> Vec<f64> {
    let denom = (length - 1) as f64;
    (0..length)
        .map(|i| 0.5 - 0.5 * (2.0 * PI * (i as f64) / denom).cos())
        .collect()
}

pub fn build_case_samples(name: &str) -> Vec<f32> {
    let sr = f64::from(SAMPLE_RATE);
    match name {
        "digital_silence" => vec![0.0_f32; 576_000],
        "zero_stretches_in_noise" => {
            let mut samples = lcg_noise(768_000, 2, 0.017);
            for start in [76_800, 268_800, 460_800, 652_800] {
                samples[start..start + 4_608].fill(0.0_f32);
            }
            samples
        }
        "white_noise" => lcg_noise(768_000, 3, 0.017),
        "steady_40khz_carrier" => {
            let mut samples = lcg_noise(768_000, 4, 0.017);
            for (i, s) in samples.iter_mut().enumerate() {
                let t = (i as f64) / sr;
                *s += (0.1 * (2.0 * PI * 40_000.0 * t).sin()) as f32;
            }
            samples
        }
        "pulse_train_100hz_37khz" => {
            let mut samples = lcg_noise(768_000, 5, 0.017);
            let pulse_len = 1_536_usize;
            let w = hann(pulse_len);
            let pulse: Vec<f32> = (0..pulse_len)
                .map(|j| {
                    let t = (j as f64) / sr;
                    (0.1 * (2.0 * PI * 37_000.0 * t).sin() * w[j]) as f32
                })
                .collect();
            let period = 3_840_usize;
            let mut start = 0_usize;
            while start + pulse_len <= samples.len() {
                for (dst, &p) in samples[start..start + pulse_len].iter_mut().zip(&pulse) {
                    *dst += p;
                }
                start += period;
            }
            samples
        }
        "downward_sweeps_80_to_35khz" => {
            let mut samples = lcg_noise(1_344_000, 6, 0.0008);
            let pulse_len = 1_920_usize;
            let duration = (pulse_len as f64) / sr;
            let f0 = 80_000.0;
            let f1 = 35_000.0;
            let w = hann(pulse_len);
            let sweep: Vec<f32> = (0..pulse_len)
                .map(|j| {
                    let t = (j as f64) / sr;
                    let phase = 2.0 * PI * (f0 * t + 0.5 * (f1 - f0) / duration * t * t);
                    (0.05 * phase.sin() * w[j]) as f32
                })
                .collect();
            let first_start = 422_400_usize;
            let period = 38_400_usize;
            for k in 0..10 {
                let start = first_start + k * period;
                for (dst, &p) in samples[start..start + pulse_len].iter_mut().zip(&sweep) {
                    *dst += p;
                }
            }
            samples
        }
        "cf_call_80khz_90pct" => {
            let mut samples = lcg_noise(768_000, 7, 0.0008);
            for (i, s) in samples.iter_mut().enumerate() {
                if i % 19_200 < 17_280 {
                    let t = (i as f64) / sr;
                    *s += (0.02 * (2.0 * PI * 80_000.0 * t).sin()) as f32;
                }
            }
            samples
        }
        "burst_12khz_below_edge" => {
            let mut samples = lcg_noise(768_000, 8, 0.017);
            let burst_len = 3_840_usize;
            for start in [307_200, 345_600, 384_000] {
                for j in 0..burst_len {
                    let idx = start + j;
                    let t = (idx as f64) / sr;
                    samples[idx] += (0.08 * (2.0 * PI * 12_000.0 * t).sin()) as f32;
                }
            }
            samples
        }
        "shorter_than_one_frame" => {
            let mut samples = lcg_noise(500, 9, 0.01);
            for (i, s) in samples.iter_mut().enumerate() {
                let t = (i as f64) / sr;
                *s += (0.05 * (2.0 * PI * 40_000.0 * t).sin()) as f32;
            }
            samples
        }
        "reference_pipistrellus_xc1195920" => read_reference_flac(),
        other => panic!("unknown golden case: {other}"),
    }
}

pub struct TempFileGuard(pub PathBuf);

impl Drop for TempFileGuard {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

fn cargo_profile_dir() -> PathBuf {
    let exe = std::env::current_exe().expect("locate current test executable");
    for ancestor in exe.ancestors().skip(1) {
        if let Some(name) = ancestor.file_name().and_then(|n| n.to_str())
            && (name == "deps" || name == "build")
            && let Some(profile_dir) = ancestor.parent()
        {
            return profile_dir.to_path_buf();
        }
    }
    let profile = if cfg!(debug_assertions) {
        "debug"
    } else {
        "release"
    };
    repo_root().join("target").join(profile)
}

fn example_binary_is_fresh(bin_path: &Path) -> bool {
    let Ok(bin_mtime) = fs::metadata(bin_path).and_then(|m| m.modified()) else {
        return false;
    };
    let manifest_dir = Path::new(env!("CARGO_MANIFEST_DIR"));
    let mut watched = vec![
        manifest_dir.join("Cargo.toml"),
        manifest_dir.join("examples").join("segment.rs"),
    ];
    if let Ok(entries) = fs::read_dir(manifest_dir.join("src")) {
        for entry in entries.flatten() {
            watched.push(entry.path());
        }
    }
    for src in watched {
        if let Ok(src_mtime) = fs::metadata(&src).and_then(|m| m.modified())
            && src_mtime > bin_mtime
        {
            return false;
        }
    }
    true
}

/// Return the path to the compiled `segment` example binary for this Cargo profile,
/// building it offline if a single-target `cargo test --test ...` invocation skipped examples.
pub fn segment_example_bin() -> PathBuf {
    static BIN: std::sync::OnceLock<PathBuf> = std::sync::OnceLock::new();
    BIN.get_or_init(|| {
        let profile_dir = cargo_profile_dir();
        let bin_path = profile_dir
            .join("examples")
            .join(format!("segment{}", std::env::consts::EXE_SUFFIX));
        if example_binary_is_fresh(&bin_path) {
            return bin_path;
        }

        let target_dir = profile_dir
            .parent()
            .expect("profile directory has target parent");
        let mut cmd = std::process::Command::new(env!("CARGO"));
        cmd.args([
            "build",
            "--manifest-path",
            &Path::new(env!("CARGO_MANIFEST_DIR"))
                .join("Cargo.toml")
                .to_string_lossy(),
            "--example",
            "segment",
            "--locked",
            "--offline",
            "--target-dir",
            &target_dir.to_string_lossy(),
        ]);
        if profile_dir.file_name().and_then(|n| n.to_str()) == Some("release") {
            cmd.arg("--release");
        }
        let output = cmd.output().expect("invoke cargo to build segment example");
        assert!(
            output.status.success(),
            "failed to build segment example: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(
            bin_path.is_file(),
            "compiled segment example missing at {}",
            bin_path.display()
        );
        bin_path
    })
    .clone()
}
