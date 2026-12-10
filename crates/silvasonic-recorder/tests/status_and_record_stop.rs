//! Status snapshot atomicity (A-4), `start_count`, counter persistence (A-3), `record-stop`, and R4 golden tests.

use serde_json::{json, Value};
use silvasonic_recorder::contracts::{
    parse_service_status, OutputFormatKind, RecorderState, RecorderStatusReason,
};
use silvasonic_recorder::durable::RescueReport;
use silvasonic_recorder::stats::RecordingStats;
use silvasonic_recorder::status::{
    build_golden_status_docs, bump_start_count, map_systemd_stop_reason, read_start_count,
    record_stop, write_status_doc, ActiveConfigMeta, StatusTracker,
};
use std::fs;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::thread;

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .parent()
        .unwrap()
        .to_path_buf()
}

fn sample_cfg_meta(rev: u64) -> ActiveConfigMeta {
    ActiveConfigMeta {
        revision: rev,
        profile_slug: "ultramic_384_evo".to_string(),
        device: "hw:2,0".to_string(),
        sample_rate_hz: 384_000,
        channels: 1,
        sample_format: "S16LE".to_string(),
        segment_duration_s: 10,
        raw_enabled: true,
        processed_enabled: true,
        output_format: OutputFormatKind::Flac,
        heartbeat_interval_s: 10.0,
    }
}

#[test]
fn start_count_persists_across_restarts_and_requires_existing_runtime_root() {
    let tmp = tempfile::tempdir().unwrap();
    let missing_root = tmp.path().join("does-not-exist");
    assert!(bump_start_count(&missing_root, "0869-0389-00000000CAFE").is_err());
    assert!(!missing_root.exists(), "must never create runtime root");

    let runtime = tmp.path().join("run-silvasonic");
    fs::create_dir(&runtime).unwrap();

    assert_eq!(read_start_count(&runtime, "0869-0389-00000000CAFE"), 0);
    assert_eq!(
        bump_start_count(&runtime, "0869-0389-00000000CAFE").unwrap(),
        1
    );
    assert_eq!(
        bump_start_count(&runtime, "0869-0389-00000000CAFE").unwrap(),
        2
    );
    assert_eq!(
        bump_start_count(&runtime, "0869-0389-00000000CAFE").unwrap(),
        3
    );
    assert_eq!(read_start_count(&runtime, "0869-0389-00000000CAFE"), 3);

    // Unsafe instance_id is rejected
    assert!(bump_start_count(&runtime, "../escape").is_err());
}

#[test]
fn a4_concurrent_state_flipper_never_produces_mixed_status_document() {
    let tmp = tempfile::tempdir().unwrap();
    let runtime = tmp.path().to_path_buf();
    let id = "0869-0389-00000000CAFE";
    let start_count = bump_start_count(&runtime, id).unwrap();

    let tracker = StatusTracker::new(id.to_string(), start_count);
    let stats = Arc::new(RecordingStats::new(60.0, 60.0));
    tracker.set_standby(RecorderStatusReason::NoConfig, None, None);

    // Write initial document before starting reader
    let initial = tracker.build_status_doc(&stats, json!({}), 1_798_785_000.0, true, None);
    write_status_doc(&runtime, &initial).unwrap();

    let done = Arc::new(AtomicBool::new(false));
    let t_flip = Arc::clone(&tracker);
    let s_flip = Arc::clone(&stats);
    let r_flip = runtime.clone();
    let d_flip = Arc::clone(&done);

    // Fixed iteration count, zero sleeps (A-4).
    let flipper = thread::spawn(move || {
        for i in 0u64..250 {
            match i % 5 {
                0 => t_flip.set_standby(RecorderStatusReason::NoConfig, None, None),
                1 => t_flip.set_recording(sample_cfg_meta(3)),
                2 => {
                    t_flip.set_recording(sample_cfg_meta(3));
                    t_flip.set_recording_config_rejected("bad field".to_string());
                }
                3 => t_flip.set_standby(
                    RecorderStatusReason::DeviceMissing,
                    Some("unplugged".to_string()),
                    Some(sample_cfg_meta(3)),
                ),
                _ => t_flip.set_stopped(
                    RecorderStatusReason::Signal,
                    Some("Received SIGTERM".to_string()),
                ),
            }
            let doc = t_flip.build_status_doc(
                &s_flip,
                json!({"num_threads": 2}),
                1_798_785_000.0 + i as f64,
                true,
                None,
            );
            write_status_doc(&r_flip, &doc).unwrap();
        }
        d_flip.store(true, Ordering::Release);
    });

    let status_path = runtime.join(id).join("status.json");
    let mut verified_reads = 0usize;
    while !done.load(Ordering::Acquire) || verified_reads < 200 {
        let raw = fs::read_to_string(&status_path).unwrap();
        let doc = parse_service_status(&raw)
            .unwrap_or_else(|e| panic!("corrupt status.json read #{verified_reads}: {e}\n{raw}"));
        let rec = doc.recorder.as_ref().expect("recorder block required");

        // Invariant 1: activity matches recorder.state
        assert_eq!(doc.activity, rec.state.as_str());

        // Invariant 2: health.live == (state != stopped)
        let live = doc.health["live"].as_bool().unwrap();
        assert_eq!(live, rec.state != RecorderState::Stopped);

        // Invariant 3: meta.recording.active == (state == recording), and NO forbidden keys
        let rec_meta = doc.meta["recording"].as_object().unwrap();
        assert_eq!(
            rec_meta["active"].as_bool().unwrap(),
            rec.state == RecorderState::Recording
        );
        for key in rec_meta.keys() {
            assert!(!key.starts_with("watchdog_"), "forbidden key {key}");
            assert_ne!(key, "oom_score_adj", "forbidden key oom_score_adj");
        }

        // Invariant 4: state-specific consistency (never mixed!)
        match rec.state {
            RecorderState::Standby => {
                let reason = rec.reason.expect("standby must carry reason");
                if reason == RecorderStatusReason::NoConfig {
                    assert!(rec.config_revision.is_none());
                    assert_eq!(doc.health["status"].as_str(), Some("ok"));
                } else {
                    assert_eq!(doc.health["status"].as_str(), Some("error"));
                }
            }
            RecorderState::Recording => {
                assert!(rec.config_revision.is_some());
                assert!(rec.profile_slug.is_some());
                assert_eq!(doc.health["status"].as_str(), Some("ok"));
            }
            RecorderState::Stopped => {
                assert!(rec.reason.is_some());
                assert!(!live);
            }
        }

        verified_reads += 1;
        if verified_reads >= 500 && done.load(Ordering::Acquire) {
            break;
        }
    }

    flipper.join().unwrap();
    assert!(verified_reads >= 200);
}

#[test]
fn a3_process_counters_survive_in_process_reinitialization() {
    let tracker = StatusTracker::new("0869-0389-00000000CAFE".to_string(), 1);
    let stats = RecordingStats::new(60.0, 60.0);

    tracker.set_recording(sample_cfg_meta(1));
    stats.record_promotion("raw", "seg0.flac", 10_000, 0.01, true);
    stats.record_promotion("processed", "seg0.flac", 2_000, 0.01, false);
    stats.record_overrun(2);
    stats.record_short("raw", 0.25);
    tracker.record_segment_promoted(Some("2027-01-01T06:30:00Z".to_string()));
    tracker.add_frames_dropped(480);
    tracker.set_ring_metrics(12.5, 3);
    tracker.set_dropped_gap_markers(1);
    tracker.inc_pending_sync_files();
    tracker.record_rescue_report(&RescueReport {
        rescued_damaged_segments: 1,
        rescued_replaced_frames: 1024,
        rescued_replaced_ms: 21,
    });

    // Simulate N-5 config reload & standby -> recording cycle inside same process
    tracker.set_standby(
        RecorderStatusReason::DeviceMissing,
        Some("brief unplug".to_string()),
        Some(sample_cfg_meta(1)),
    );
    tracker.set_recording(sample_cfg_meta(2));

    let doc = tracker.build_status_doc(&stats, json!({}), 1_798_785_100.0, true, None);
    let rec = doc.recorder.as_ref().unwrap();
    assert_eq!(rec.config_revision, Some(2));
    assert_eq!(rec.segments_promoted, 2);
    assert_eq!(rec.frames_dropped, 480);

    let meta_rec = doc.meta["recording"].as_object().unwrap();
    assert_eq!(meta_rec["segments_promoted"], 2);
    assert_eq!(meta_rec["overruns"], 2);
    assert_eq!(meta_rec["ring_overruns"], 3);
    assert_eq!(meta_rec["dropped_gap_markers"], 1);
    assert_eq!(meta_rec["not_durable_promotions"], 1);
    assert_eq!(meta_rec["pending_sync_files"], 1);
    assert_eq!(meta_rec["rescued_damaged_segments"], 1);
    assert_eq!(meta_rec["rescued_replaced_frames"], 1024);
    assert_eq!(meta_rec["short_segments"]["raw"]["count"], 1);
}

#[test]
fn record_stop_maps_every_systemd_result_and_preserves_same_start_stopped_status() {
    assert_eq!(
        map_systemd_stop_reason("watchdog", "killed", "ABRT").0,
        RecorderStatusReason::Stall
    );
    assert_eq!(
        map_systemd_stop_reason("timeout", "killed", "KILL").0,
        RecorderStatusReason::Stall
    );
    assert_eq!(
        map_systemd_stop_reason("oom-kill", "killed", "KILL").0,
        RecorderStatusReason::Crashed
    );
    assert_eq!(
        map_systemd_stop_reason("core-dump", "dumped", "SEGV").0,
        RecorderStatusReason::Crashed
    );
    assert_eq!(
        map_systemd_stop_reason("signal", "killed", "TERM").0,
        RecorderStatusReason::Signal
    );
    assert_eq!(
        map_systemd_stop_reason("signal", "killed", "KILL").0,
        RecorderStatusReason::Crashed
    );
    assert_eq!(
        map_systemd_stop_reason("exit-code", "exited", "10").0,
        RecorderStatusReason::Stall
    );
    assert_eq!(
        map_systemd_stop_reason("exit-code", "exited", "11").0,
        RecorderStatusReason::CaptureFailed
    );
    assert_eq!(
        map_systemd_stop_reason("exit-code", "exited", "12").0,
        RecorderStatusReason::Crashed
    );
    assert_eq!(
        map_systemd_stop_reason("success", "exited", "0").0,
        RecorderStatusReason::Signal
    );

    let tmp = tempfile::tempdir().unwrap();
    let runtime = tmp.path();
    let id = "0869-0389-00000000CAFE";

    // Start 1: Recorder wrote `recording` then got SIGKILLed -> record-stop MUST write `stopped`
    let sc1 = bump_start_count(runtime, id).unwrap();
    let tracker = StatusTracker::new(id.to_string(), sc1);
    let stats = RecordingStats::new(60.0, 60.0);
    stats.record_promotion("raw", "seg0.flac", 1000, 0.01, true);
    tracker.set_recording(sample_cfg_meta(5));
    let rec_doc = tracker.build_status_doc(&stats, json!({}), 1_798_785_010.0, true, None);
    write_status_doc(runtime, &rec_doc).unwrap();

    let wrote = record_stop(runtime, id, "signal", "killed", "KILL", None).unwrap();
    assert!(wrote, "record-stop must overwrite non-stopped status");

    let status_path = runtime.join(id).join("status.json");
    let after = parse_service_status(&fs::read_to_string(&status_path).unwrap()).unwrap();
    let after_rec = after.recorder.unwrap();
    assert_eq!(after_rec.state, RecorderState::Stopped);
    assert_eq!(after_rec.reason, Some(RecorderStatusReason::Crashed));
    assert_eq!(after_rec.start_count, sc1);
    assert_eq!(after_rec.segments_promoted, 1);
    assert_eq!(after_rec.config_revision, Some(5));

    // Same start 1: calling record-stop again MUST NOT overwrite an existing `stopped` status
    let wrote_again = record_stop(runtime, id, "watchdog", "killed", "ABRT", None).unwrap();
    assert!(
        !wrote_again,
        "record-stop must never overwrite stopped status of same start"
    );
    let unchanged = parse_service_status(&fs::read_to_string(&status_path).unwrap()).unwrap();
    assert_eq!(
        unchanged.recorder.unwrap().reason,
        Some(RecorderStatusReason::Crashed)
    );

    // Start 2: Recorder crashed before writing anything -> start_count=2 > old stopped start_count=1
    let sc2 = bump_start_count(runtime, id).unwrap();
    assert_eq!(sc2, 2);
    let wrote_s2 = record_stop(runtime, id, "watchdog", "killed", "ABRT", None).unwrap();
    assert!(
        wrote_s2,
        "record-stop must overwrite stopped status from an older start_count"
    );
    let s2_doc = parse_service_status(&fs::read_to_string(&status_path).unwrap()).unwrap();
    assert_eq!(s2_doc.recorder.as_ref().unwrap().start_count, 2);
    assert_eq!(
        s2_doc.recorder.as_ref().unwrap().reason,
        Some(RecorderStatusReason::Stall)
    );
}

#[test]
fn r4_golden_status_files_match_rust_output_without_drift() {
    let examples_dir = repo_root().join("contracts/service-status/examples");
    let goldens = build_golden_status_docs();
    let update = std::env::var("SILVASONIC_UPDATE_GOLDEN").as_deref() == Ok("1");

    for (filename, expected_doc) in goldens {
        let expected_json: Value = serde_json::to_value(&expected_doc).unwrap();
        let expected_pretty = format!(
            "{}\n",
            serde_json::to_string_pretty(&expected_json).unwrap()
        );
        let parsed = parse_service_status(&expected_pretty).unwrap();
        assert_eq!(parsed.version.as_deref(), Some("0.13.0+01234567"));

        let path = examples_dir.join(&filename);
        if update {
            fs::write(&path, &expected_pretty).unwrap();
        }
        let disk_raw = fs::read_to_string(&path)
            .unwrap_or_else(|e| panic!("missing R4 golden file {}: {e}", path.display()));
        let disk_json: Value = serde_json::from_str(&disk_raw).unwrap();
        assert_eq!(
            disk_json,
            expected_json,
            "R4 golden file {} drifted from Rust status output",
            path.display()
        );
    }
}
