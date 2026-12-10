//! Dedicated single-test binary for bounded-memory verification of `examples/segment.rs`.
//!
//! Kept in its own integration-test crate so `/proc/self/status` `VmPeak` is measured in a
//! dedicated process with zero sibling test threads competing for virtual address space or
//! triggering glibc per-thread malloc arenas under parallel `cargo test`.

#[allow(dead_code)]
#[path = "../examples/segment.rs"]
mod segment_example;

use std::fs::File;
use std::io::Write;
use std::path::PathBuf;

use serde::Deserialize;
use silvasonic_dsp::SAMPLE_RATE;

#[derive(Debug, Deserialize)]
struct SegmentOutput {
    n_samples: usize,
    n_frames: usize,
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
    // Touch the allocator once on this lone test thread before sampling `VmPeak` so glibc's
    // initial thread-arena reservation is already accounted for in `peak_before`.
    let warm = vec![0_u8; 4096];
    std::hint::black_box(&warm);
    drop(warm);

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
    assert_eq!(parsed_ch.n_frames, 1);

    // Neither 44-byte truncated header may trigger a >= 64 MiB virtual memory allocation.
    #[cfg(target_os = "linux")]
    {
        let peak_after = vm_peak_kib().expect("read VmPeak");
        let growth_kib = peak_after.saturating_sub(peak_before);
        println!("example_segment_oom_vmpeak_growth_kib={growth_kib}");
        assert!(
            growth_kib < 64 * 1024,
            "header-only truncated WAV grew VmPeak by {growth_kib} KiB (>= 64 MiB)"
        );
    }
}
