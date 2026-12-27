//! End-to-end pipeline tests for microphone clock rate tracking (clk1: R4, R5, R7).

use std::fs;
use std::path::Path;
use std::sync::atomic::AtomicBool;
use std::sync::Arc;

use serde_json::{json, Value};
use silvasonic_recorder::capture::InjectedXrun;
use silvasonic_recorder::config::{OutputFormat, RecorderConfig, SampleFormat};
use silvasonic_recorder::contracts::{
    parse_rfc3339_utc_to_unix_ns, parse_segment_journal_entry, OutputFormatKind,
    SegmentJournalEntry,
};
use silvasonic_recorder::durable::init_workspace;
use silvasonic_recorder::ffi_flac::parse_flac_header;
use silvasonic_recorder::journal::list_journal_files;
use silvasonic_recorder::pipeline::{
    run_pipeline_once_with_dual_clock, DualClockFn, SegmentMetaRegistry,
};
use silvasonic_recorder::stats::RecordingStats;
use silvasonic_recorder::status::StatusTracker;
use silvasonic_recorder::verify::verify_paths;

#[test]
fn r4_unsynced_to_synced_real_pipeline_with_drifting_mic() {
    let tmp = tempfile::tempdir().unwrap();
    let ws = tmp.path().join("ws");
    init_workspace(&ws).unwrap();

    // 48 kHz, 1 s segments, +500 ppm microphone, starting 167.876 s behind real UTC.
    // Seq 0..3 unsynced, seq 4..6 synced.
    let rate_hz = 48_000.0_f64;
    let real_rate = rate_hz * (1.0 + 500e-6);
    let mono_origin_us: i128 = 100_000_000_000;
    let true_wall_origin_us: i128 = 1_798_131_000_000_000;
    let lag_us: i128 = 167_876_000;

    let clock_fn: DualClockFn = Arc::new(move |seq: u64| {
        let true_elapsed_s = (seq as f64) * rate_hz / real_rate;
        let obs_us = (true_elapsed_s * 1_000_000.0).round() as i128;
        let mono_us = mono_origin_us + obs_us;
        let synced = seq >= 4;
        let wall_us = true_wall_origin_us + obs_us - if synced { 0 } else { lag_us };
        (
            wall_us.div_euclid(1_000_000) as i64,
            wall_us.rem_euclid(1_000_000) as u32,
            mono_us,
            synced,
        )
    });

    let cfg = RecorderConfig {
        workspace: ws.clone(),
        device: "mock".to_string(),
        mock_source: true,
        fast_mock: false,
        sample_rate_hz: 48_000,
        capture_channels: 1,
        output_channels: 1,
        sample_format: SampleFormat::S16LE,
        output_format: OutputFormat::Flac,
        flac_compression_level: 0,
        segment_duration_s: 1,
        raw_enabled: true,
        processed_enabled: false,
        oneshot_segments: Some(6),
        ring_buffer_s: 4,
        ..RecorderConfig::default()
    };

    let status = StatusTracker::new("clk1-r4-mic".to_string(), 1);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));
    run_pipeline_once_with_dual_clock(
        &cfg,
        &status,
        &stats,
        &stop,
        Some("c1c40001".to_string()),
        &[],
        clock_fn,
    )
    .expect("pipeline should succeed");

    let jfiles = list_journal_files(&ws).unwrap();
    assert_eq!(jfiles.len(), 1);
    let entries: Vec<SegmentJournalEntry> = fs::read_to_string(&jfiles[0])
        .unwrap()
        .lines()
        .map(|l| parse_segment_journal_entry(l).expect("valid journal entry"))
        .collect();
    assert_eq!(entries.len(), 6);

    let reanchors: Vec<_> = entries
        .iter()
        .filter_map(|e| e.clock_reanchor.as_ref())
        .collect();
    assert_eq!(reanchors.len(), 1, "R4: exactly one clock_reanchor entry");
    assert_eq!(reanchors[0].at_sequence, 4);
    assert!(
        (reanchors[0].offset_s - 167.876).abs() <= 0.050,
        "R4: expected offset_s within 50 ms of 167.876, got {}",
        reanchors[0].offset_s
    );

    let report = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
    assert!(report.ok && report.errors.is_empty(), "verify: {report:#?}");
}

#[test]
fn r5_pipeline_xrun_preserves_frames_lost_before_and_gap() {
    let tmp = tempfile::tempdir().unwrap();
    let ws = tmp.path().join("ws");
    init_workspace(&ws).unwrap();

    // 48 kHz, 1 s segments, XRUN after 2.0 s losing 0.5 s (24_000 frames).
    let rate_hz = 48_000.0_f64;
    let real_rate = rate_hz * (1.0 + 178e-6);
    let mono_origin_us: i128 = 200_000_000_000;
    let wall_origin_us: i128 = 1_798_131_000_000_000;
    let lost_frames = 24_000u64;
    let lost_s = lost_frames as f64 / rate_hz;

    let clock_fn: DualClockFn = Arc::new(move |seq: u64| {
        let mut true_elapsed_s = (seq as f64) * rate_hz / real_rate;
        if seq >= 2 {
            true_elapsed_s += lost_s;
        }
        let obs_us = (true_elapsed_s * 1_000_000.0).round() as i128;
        let mono_us = mono_origin_us + obs_us;
        let wall_us = wall_origin_us + obs_us;
        (
            wall_us.div_euclid(1_000_000) as i64,
            wall_us.rem_euclid(1_000_000) as u32,
            mono_us,
            true,
        )
    });

    let cfg = RecorderConfig {
        workspace: ws.clone(),
        device: "mock".to_string(),
        mock_source: true,
        fast_mock: false,
        sample_rate_hz: 48_000,
        capture_channels: 1,
        output_channels: 1,
        sample_format: SampleFormat::S16LE,
        output_format: OutputFormat::Flac,
        flac_compression_level: 0,
        segment_duration_s: 1,
        raw_enabled: true,
        processed_enabled: false,
        oneshot_segments: Some(4),
        ring_buffer_s: 4,
        ..RecorderConfig::default()
    };

    let status = StatusTracker::new("clk1-r5-mic".to_string(), 1);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));
    let xruns = [InjectedXrun {
        at_frame: 2 * 48_000,
        lost_frames,
    }];
    run_pipeline_once_with_dual_clock(
        &cfg,
        &status,
        &stats,
        &stop,
        Some("c1c50001".to_string()),
        &xruns,
        clock_fn,
    )
    .expect("pipeline should succeed");

    let jfiles = list_journal_files(&ws).unwrap();
    let entries: Vec<SegmentJournalEntry> = fs::read_to_string(&jfiles[0])
        .unwrap()
        .lines()
        .map(|l| parse_segment_journal_entry(l).expect("valid journal entry"))
        .collect();
    assert!(entries.len() >= 3);
    assert_eq!(
        entries[2].frames_lost_before, lost_frames,
        "R5: frames_lost_before must stay exact"
    );

    let s1_ns = parse_rfc3339_utc_to_unix_ns(&entries[1].started_at).unwrap();
    let s2_ns = parse_rfc3339_utc_to_unix_ns(&entries[2].started_at).unwrap();
    let s1_dur_s =
        entries[1].files.raw.frames as f64 / f64::from(entries[1].files.raw.sample_rate_hz);
    let paper_gap_s = (s2_ns - s1_ns) as f64 / 1e9 - s1_dur_s;
    assert!(
        (paper_gap_s - lost_s).abs() <= 0.050,
        "R5: expected 0.5 s gap on paper within 50 ms, got {paper_gap_s:+.4} s"
    );
}

#[test]
fn r7_pipeline_raw_and_processed_have_identical_started_at() {
    let tmp = tempfile::tempdir().unwrap();
    let ws = tmp.path().join("ws");
    init_workspace(&ws).unwrap();

    let rate_hz = 384_000.0_f64;
    let real_rate = rate_hz * (1.0 + 178e-6);
    let mono_origin_us: i128 = 300_000_000_000;
    let wall_origin_us: i128 = 1_798_131_000_000_000;

    let clock_fn: DualClockFn = Arc::new(move |seq: u64| {
        let true_elapsed_s = (seq as f64) * rate_hz / real_rate;
        let obs_us = (true_elapsed_s * 1_000_000.0).round() as i128;
        let mono_us = mono_origin_us + obs_us;
        let wall_us = wall_origin_us + obs_us;
        (
            wall_us.div_euclid(1_000_000) as i64,
            wall_us.rem_euclid(1_000_000) as u32,
            mono_us,
            true,
        )
    });

    let cfg = RecorderConfig {
        workspace: ws.clone(),
        device: "mock".to_string(),
        mock_source: true,
        fast_mock: false,
        sample_rate_hz: 384_000,
        capture_channels: 1,
        output_channels: 1,
        sample_format: SampleFormat::S16LE,
        output_format: OutputFormat::Flac,
        flac_compression_level: 0,
        segment_duration_s: 1,
        raw_enabled: true,
        processed_enabled: true,
        oneshot_segments: Some(3),
        ring_buffer_s: 4,
        ..RecorderConfig::default()
    };

    let status = StatusTracker::new("clk1-r7-mic".to_string(), 1);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));
    run_pipeline_once_with_dual_clock(
        &cfg,
        &status,
        &stats,
        &stop,
        Some("c1c70001".to_string()),
        &[],
        clock_fn,
    )
    .expect("dual-stream pipeline should succeed");

    let mut raw_files: Vec<_> = fs::read_dir(ws.join("data/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .collect();
    let mut proc_files: Vec<_> = fs::read_dir(ws.join("data/processed"))
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .collect();
    raw_files.sort();
    proc_files.sort();
    assert_eq!(raw_files.len(), 3);
    assert_eq!(proc_files.len(), 3);

    for (raw_p, proc_p) in raw_files.iter().zip(proc_files.iter()) {
        assert_eq!(raw_p.file_name(), proc_p.file_name());
        let raw_hdr = parse_flac_header(raw_p).unwrap();
        let proc_hdr = parse_flac_header(proc_p).unwrap();
        assert_eq!(
            raw_hdr.tag("SILVASONIC_STARTED_AT"),
            proc_hdr.tag("SILVASONIC_STARTED_AT"),
            "R7: raw and processed FLAC tags must carry identical SILVASONIC_STARTED_AT"
        );
    }
}

fn generate_r10_run_offsets_us(ppm: f64, wall_origin_us: i128) -> Vec<i64> {
    let rate_hz = 384_000u32;
    let seg_dur_s = 10u32;
    let seg_frames = u64::from(rate_hz) * u64::from(seg_dur_s);
    let real_rate = f64::from(rate_hz) * (1.0 + ppm * 1e-6);
    let mono_origin_us: i128 = 500_000_000_000;
    let mut reg = SegmentMetaRegistry::new_deferred(false).with_device_and_rate("hw:1,0", rate_hz);
    let mut rng_state: u64 = 0xC1C1_0010_0000_0001 ^ ppm.to_bits();
    let mut next_unit = || -> f64 {
        let mut x = rng_state;
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        rng_state = x;
        ((x >> 11) as f64) / ((1u64 << 53) as f64)
    };
    let mut true_elapsed_s = 0.0_f64;
    let mut offsets_us = Vec::with_capacity(2_160);
    for k in 0..2_160u64 {
        let u = next_unit();
        let jitter_s = if u < 0.002 {
            0.150 + 0.350 * next_unit()
        } else {
            0.025 * next_unit()
        };
        let obs_us = ((true_elapsed_s + jitter_s) * 1e6).round() as i128;
        let wall_us = wall_origin_us + obs_us;
        let ws = wall_us.div_euclid(1_000_000) as i64;
        let wus = wall_us.rem_euclid(1_000_000) as u32;
        let (s, us, _, _) = reg.resolve_with_clocks(
            k,
            seg_dur_s,
            ws,
            wus,
            Some(mono_origin_us + obs_us),
            0.0,
            true,
            false,
            0.0,
        );
        reg.record_closed_frames(k, seg_frames, rate_hz, true);
        let stated_us = i128::from(s) * 1_000_000 + i128::from(us);
        offsets_us.push((stated_us - wall_origin_us) as i64);
        true_elapsed_s += seg_frames as f64 / real_rate;
    }
    assert_eq!(
        reg.wall_drift_reanchor_count(),
        0,
        "R10 fixture run at {ppm} ppm must have zero wall_drift re-anchors"
    );
    offsets_us
}

#[test]
fn r10_shared_starts_fixture_matches_recorder_output() {
    let wall_origin_us: i128 = 1_794_204_000_000_000; // 2026-11-09T06:00:00Z
    let expected = json!({
        "sample_rate_hz": 384_000,
        "segment_duration_s": 10,
        "segments": 2_160,
        "wall_origin_us": wall_origin_us as i64,
        "runs": {
            "178": generate_r10_run_offsets_us(178.0, wall_origin_us),
            "-178": generate_r10_run_offsets_us(-178.0, wall_origin_us),
        },
    });
    let fixture_path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/fixtures/clk1_r10_starts_178ppm.json");
    if std::env::var_os("SILVASONIC_UPDATE_R10_FIXTURE").is_some() {
        let mut content = serde_json::to_string(&expected).unwrap();
        content.push('\n');
        fs::write(&fixture_path, content).unwrap();
    }
    let raw = fs::read_to_string(&fixture_path).unwrap_or_else(|e| {
        panic!(
            "R10 shared fixture missing at {}: {e}",
            fixture_path.display()
        )
    });
    let actual: Value = serde_json::from_str(&raw).expect("valid R10 fixture JSON");
    assert_eq!(
        actual, expected,
        "tests/fixtures/clk1_r10_starts_178ppm.json is stale vs SegmentMetaRegistry output"
    );
}
