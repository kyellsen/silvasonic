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

fn assert_status_invariants(doc: &silvasonic_recorder::contracts::ServiceStatusDoc) {
    let rec = doc.recorder.as_ref().expect("recorder block required");

    // Invariant 1: activity matches recorder.state
    assert_eq!(doc.activity, rec.state.as_str());

    // Invariant 2: health.live == (state != stopped)
    let live = doc.health["live"].as_bool().unwrap();
    assert_eq!(live, rec.state != RecorderState::Stopped);

    // Invariant 3: meta.recording.active == (state == recording), NO forbidden or retired keys,
    // and RecordingStats counters never tear across locks (overruns <= segments_promoted,
    // last_segment_at.is_some() ==> segments_promoted >= 1).
    let rec_meta = doc.meta["recording"].as_object().unwrap();
    assert_eq!(
        rec_meta["active"].as_bool().unwrap(),
        rec.state == RecorderState::Recording
    );
    let promoted = rec_meta["segments_promoted"].as_u64().unwrap();
    let overruns = rec_meta["overruns"].as_u64().unwrap();
    assert_eq!(promoted, rec.segments_promoted);
    assert!(
        overruns <= promoted,
        "torn RecordingStats snapshot: overruns ({overruns}) > segments_promoted ({promoted})"
    );
    assert!(
        !rec_meta.contains_key("not_durable_promotions"),
        "retired key not_durable_promotions must not appear in status.json"
    );
    if rec.last_segment_at.is_some() {
        assert!(
            promoted >= 1,
            "torn StatusTracker/RecordingStats snapshot: last_segment_at={:?} while segments_promoted=0",
            rec.last_segment_at
        );
    }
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
}

#[test]
fn a4_concurrent_state_flipper_never_produces_mixed_status_document() {
    let tmp = tempfile::tempdir().unwrap();
    let runtime = tmp.path().to_path_buf();
    let id = "0869-0389-00000000CAFE";
    let start_count = bump_start_count(&runtime, id).unwrap();

    let tracker = StatusTracker::new(id.to_string(), start_count);
    let stats = Arc::new(RecordingStats::new(0.0, 3600.0));
    tracker.set_standby(RecorderStatusReason::NoConfig, None, None);

    // Write initial document before starting concurrent threads
    let initial = tracker.build_status_doc(&stats, json!({}), 1_798_785_000.0, true, None);
    write_status_doc(&runtime, &initial).unwrap();

    let done = Arc::new(AtomicBool::new(false));
    let barrier = Arc::new(std::sync::Barrier::new(3));

    // Thread 1 (Mutator): rapidly flips StatusTracker state and records promotions + overruns
    // concurrently while Thread 2 builds snapshots (fixed iteration count, zero sleeps, A-4).
    let t_mut = Arc::clone(&tracker);
    let s_mut = Arc::clone(&stats);
    let d_mut = Arc::clone(&done);
    let b_mut = Arc::clone(&barrier);
    let mutator = thread::spawn(move || {
        b_mut.wait();
        for i in 0u64..8_000 {
            match i % 5 {
                0 => t_mut.set_standby(RecorderStatusReason::NoConfig, None, None),
                1 => {
                    t_mut.set_recording(sample_cfg_meta(3));
                    s_mut.record_promotion("raw", "seg.flac", 1024, 0.01);
                    s_mut.record_overrun(1);
                    t_mut.record_segment_promoted(Some("2027-01-01T06:30:00Z".to_string()));
                }
                2 => {
                    t_mut.set_recording(sample_cfg_meta(3));
                    t_mut.set_recording_config_rejected("bad field".to_string());
                }
                3 => t_mut.set_standby(
                    RecorderStatusReason::DeviceMissing,
                    Some("unplugged".to_string()),
                    Some(sample_cfg_meta(3)),
                ),
                _ => t_mut.set_stopped(
                    RecorderStatusReason::Signal,
                    Some("Received SIGTERM".to_string()),
                ),
            }
        }
        d_mut.store(true, Ordering::Release);
    });

    // Thread 2 (Builder/Writer): concurrently snapshots StatusTracker + RecordingStats and writes status.json.
    let t_bld = Arc::clone(&tracker);
    let s_bld = Arc::clone(&stats);
    let r_bld = runtime.clone();
    let d_bld = Arc::clone(&done);
    let b_bld = Arc::clone(&barrier);
    let builder = thread::spawn(move || {
        b_bld.wait();
        let mut built = 0u64;
        while !d_bld.load(Ordering::Acquire) || built < 1_000 {
            let doc = t_bld.build_status_doc(
                &s_bld,
                json!({"num_threads": 3}),
                1_798_785_000.0 + built as f64,
                true,
                None,
            );
            assert_status_invariants(&doc);
            if built % 8 == 0 {
                write_status_doc(&r_bld, &doc).unwrap();
            }
            built += 1;
            if built >= 20_000 && d_bld.load(Ordering::Acquire) {
                break;
            }
        }
        built
    });

    // Thread 3 (Disk Reader): concurrently parses status.json from disk.
    let status_path = runtime.join(id).join("status.json");
    barrier.wait();
    let mut verified_reads = 0usize;
    while !done.load(Ordering::Acquire) || verified_reads < 200 {
        let raw = fs::read_to_string(&status_path).unwrap();
        let doc = parse_service_status(&raw)
            .unwrap_or_else(|e| panic!("corrupt status.json read #{verified_reads}: {e}\n{raw}"));
        assert_status_invariants(&doc);
        verified_reads += 1;
        if verified_reads >= 500 && done.load(Ordering::Acquire) {
            break;
        }
    }

    mutator.join().unwrap();
    let built_count = builder.join().unwrap();
    assert!(built_count >= 1_000);
    assert!(verified_reads >= 200);
}

#[test]
fn g1_status_snapshot_is_atomic_across_status_and_promotion_updates() {
    // Adapted from R1's `g1_health_snapshot_is_atomic_across_status_and_promotion_updates` to
    // R2a's single-mutex `StatusTracker`: concurrent transitions between Standby/Recording and
    // promotion timestamp updates must never expose a torn snapshot across `state`, `health.live`,
    // `meta.recording.active`, `last_promoted_age_s`, and `recorder.last_segment_at`.
    let stats = RecordingStats::new(0.0, 3600.0);
    for _ in 0..2_000 {
        let tracker = StatusTracker::new("0869-0389-00000000G100".to_string(), 1);
        let writer = Arc::clone(&tracker);
        let t = thread::spawn(move || {
            writer.set_recording(sample_cfg_meta(1));
            writer.record_segment_promoted(Some("2027-01-01T06:30:00Z".to_string()));
        });
        loop {
            let doc = tracker.build_status_doc(&stats, json!({}), 1_798_785_000.0, true, None);
            let rec = doc.recorder.as_ref().unwrap();
            let rec_meta = doc.meta["recording"].as_object().unwrap();
            let age = rec_meta["last_promoted_age_s"].as_f64();
            let last_seg = rec.last_segment_at.as_deref();
            assert_eq!(
                age.is_some(),
                last_seg.is_some(),
                "torn promotion snapshot: last_promoted_age_s={age:?} vs last_segment_at={last_seg:?}"
            );
            assert_eq!(doc.health["live"].as_bool(), Some(true));
            match rec.state {
                RecorderState::Standby => {
                    assert_eq!(rec_meta["active"].as_bool(), Some(false));
                    assert!(rec.config_revision.is_none());
                    assert!(
                        age.is_none(),
                        "torn snapshot: Standby paired with promoted age {age:?}"
                    );
                }
                RecorderState::Recording => {
                    assert_eq!(rec_meta["active"].as_bool(), Some(true));
                    assert_eq!(rec.config_revision, Some(1));
                    if age.is_some() {
                        break;
                    }
                }
                RecorderState::Stopped => panic!("unexpected Stopped state"),
            }
        }
        t.join().unwrap();
    }
}

#[test]
fn a3_process_counters_survive_in_process_reinitialization() {
    let tracker = StatusTracker::new("0869-0389-00000000CAFE".to_string(), 1);
    let stats = RecordingStats::new(60.0, 60.0);

    tracker.set_recording(sample_cfg_meta(1));
    stats.record_promotion("raw", "seg0.flac", 10_000, 0.01);
    stats.record_promotion("processed", "seg0.flac", 2_000, 0.01);
    stats.record_overrun(2);
    stats.record_short("raw", 0.25);
    tracker.record_segment_promoted(Some("2027-01-01T06:30:00Z".to_string()));
    tracker.add_frames_dropped(480);
    tracker.set_ring_metrics(12.5, 3);
    tracker.set_dropped_gap_markers(1);
    tracker.register_segment_awaiting_promotion(None, "aaaa0001", 0);
    tracker.inc_failed_syncs();
    tracker.record_rescue_report(&RescueReport {
        rescued_damaged_segments: 1,
        rescued_replaced_frames: 1024,
        rescued_replaced_ms: 21,
        ..RescueReport::default()
    });

    // Simulate N-5 config reload & standby -> recording cycle inside same process
    tracker.set_standby(
        RecorderStatusReason::DeviceMissing,
        Some("brief unplug".to_string()),
        Some(sample_cfg_meta(1)),
    );
    tracker.set_recording(sample_cfg_meta(2));
    // Fresh session reports 0 ring fill / 0 overruns / 0 gap markers, then +2 overruns & +1 gap.
    tracker.set_ring_metrics(0.0, 0);
    tracker.set_dropped_gap_markers(0);
    tracker.add_ring_overruns(2);
    tracker.add_dropped_gap_markers(1);

    let doc = tracker.build_status_doc(&stats, json!({}), 1_798_785_100.0, true, None);
    let rec = doc.recorder.as_ref().unwrap();
    assert_eq!(rec.config_revision, Some(2));
    assert_eq!(rec.segments_promoted, 2);
    assert_eq!(rec.frames_dropped, 480);

    let meta_rec = doc.meta["recording"].as_object().unwrap();
    assert_eq!(meta_rec["segments_promoted"], 2);
    assert_eq!(meta_rec["overruns"], 2);
    assert_eq!(meta_rec["ring_overruns"], 5);
    assert_eq!(meta_rec["dropped_gap_markers"], 2);
    assert_eq!(meta_rec["awaiting_promotion"], 1);
    assert!(
        meta_rec["oldest_awaiting_promotion_s"].as_f64().is_some(),
        "oldest_awaiting_promotion_s must be populated when awaiting_promotion > 0: {meta_rec:?}"
    );
    assert_eq!(meta_rec["failed_syncs"], 1);
    let expected_keys: std::collections::BTreeSet<&str> = [
        "active",
        "awaiting_promotion",
        "channels",
        "clock_synchronized",
        "device",
        "dropped_gap_markers",
        "engine",
        "failed_syncs",
        "format",
        "last_promoted_age_s",
        "oldest_awaiting_promotion_s",
        "overruns",
        "processed_enabled",
        "raw_enabled",
        "rescued_damaged_segments",
        "rescued_replaced_frames",
        "rescued_replaced_s",
        "ring_fill_pct",
        "ring_overruns",
        "sample_format",
        "sample_rate_hz",
        "segment_duration_s",
        "segments_promoted",
        "short_segments",
        "total_promoted",
    ]
    .into_iter()
    .collect();
    let actual_keys: std::collections::BTreeSet<&str> =
        meta_rec.keys().map(String::as_str).collect();
    assert_eq!(
        actual_keys, expected_keys,
        "meta.recording keys must match the exact Ruling S-1 R9 set (no retired marker/non-durable keys)"
    );
    assert_eq!(meta_rec["rescued_damaged_segments"], 1);
    assert_eq!(meta_rec["rescued_replaced_frames"], 1024);
    assert_eq!(meta_rec["short_segments"]["raw"]["count"], 1);

    tracker.complete_segment_awaiting_promotion("aaaa0001", 0);
    let doc2 = tracker.build_status_doc(&stats, json!({}), 1_798_785_105.0, true, None);
    let meta_rec2 = doc2.meta["recording"].as_object().unwrap();
    assert_eq!(meta_rec2["awaiting_promotion"], 0);
    assert!(meta_rec2["oldest_awaiting_promotion_s"].is_null());
    assert_eq!(meta_rec2["failed_syncs"], 1);
}

#[test]
fn r9_status_reports_awaiting_promotion_age_and_failed_syncs_from_same_snapshot() {
    use std::time::{Duration, Instant};

    let tracker = StatusTracker::new("0869-0389-00000000R900".to_string(), 1);
    let stats = RecordingStats::new(0.0, 3600.0);
    let now = Instant::now();
    tracker.register_segment_awaiting_promotion_at(
        None,
        "aaaa0009",
        0,
        now - Duration::from_secs(12),
    );
    tracker.register_segment_awaiting_promotion_at(
        None,
        "aaaa0009",
        1,
        now - Duration::from_secs(3),
    );
    tracker.inc_failed_syncs();
    tracker.inc_failed_syncs();

    let doc = tracker.build_status_doc(&stats, json!({}), 1_798_785_200.0, true, None);
    let rec = doc.meta["recording"].as_object().unwrap();
    assert_eq!(rec["awaiting_promotion"], 2);
    let oldest = rec["oldest_awaiting_promotion_s"]
        .as_f64()
        .expect("oldest age present");
    assert!(
        (11.5..=14.0).contains(&oldest),
        "expected oldest_awaiting_promotion_s around 12s, got {oldest}"
    );
    assert_eq!(rec["failed_syncs"], 2);

    // Completing the oldest segment shifts oldest_awaiting_promotion_s to the newer segment (~3s).
    tracker.complete_segment_awaiting_promotion("aaaa0009", 0);
    let doc2 = tracker.build_status_doc(&stats, json!({}), 1_798_785_201.0, true, None);
    let rec2 = doc2.meta["recording"].as_object().unwrap();
    assert_eq!(rec2["awaiting_promotion"], 1);
    let next_oldest = rec2["oldest_awaiting_promotion_s"].as_f64().unwrap();
    assert!(
        (2.5..=5.0).contains(&next_oldest),
        "expected oldest_awaiting_promotion_s around 3s, got {next_oldest}"
    );

    // Completing the last segment returns awaiting_promotion=0 and oldest_awaiting_promotion_s=null.
    tracker.complete_segment_awaiting_promotion("aaaa0009", 1);
    let doc3 = tracker.build_status_doc(&stats, json!({}), 1_798_785_202.0, true, None);
    let rec3 = doc3.meta["recording"].as_object().unwrap();
    assert_eq!(rec3["awaiting_promotion"], 0);
    assert!(rec3["oldest_awaiting_promotion_s"].is_null());
    assert_eq!(rec3["failed_syncs"], 2);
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
    stats.record_promotion("raw", "seg0.flac", 1000, 0.01);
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
fn finding8_record_stop_reports_early_startup_crash_after_clean_stop_and_on_first_boot() {
    let tmp = tempfile::tempdir().unwrap();
    let runtime = tmp.path();

    // Case A: First boot dies before bump_start_count -> record-stop persists start_count=1
    // so the next real start gets start_count=2 instead of reusing 1.
    let id_boot = "0869-0389-00000000B007";
    let wrote_boot = record_stop(runtime, id_boot, "exit-code", "exited", "127", None).unwrap();
    assert!(wrote_boot);
    assert_eq!(
        read_start_count(runtime, id_boot),
        1,
        "early crash on first boot must persist start_count=1"
    );
    let boot_doc = parse_service_status(
        &fs::read_to_string(runtime.join(id_boot).join("status.json")).unwrap(),
    )
    .unwrap();
    assert_eq!(boot_doc.recorder.as_ref().unwrap().start_count, 1);
    assert_eq!(
        boot_doc.recorder.as_ref().unwrap().reason,
        Some(RecorderStatusReason::Crashed)
    );

    // Case B: Run #1 stopped cleanly (start_count=1, reason=signal), then Run #2 dies BEFORE
    // bump_start_count with oom-kill -> record-stop must NOT leave status stuck on signal!
    let id = "0869-0389-00000000F8F8";
    let sc1 = bump_start_count(runtime, id).unwrap();
    assert_eq!(sc1, 1);
    let tracker = StatusTracker::new(id.to_string(), sc1);
    let stats = RecordingStats::new(0.0, 3600.0);
    tracker.set_stopped(
        RecorderStatusReason::Signal,
        Some("Received termination signal".to_string()),
    );
    let clean_doc = tracker.build_status_doc(&stats, json!({}), 1_798_785_000.0, true, None);
    write_status_doc(runtime, &clean_doc).unwrap();

    // Same clean exit calling record-stop with SERVICE_RESULT=success stays untouched.
    assert!(
        !record_stop(runtime, id, "success", "exited", "0", None).unwrap(),
        "clean success record-stop must preserve process-written stopped(signal)"
    );

    // Next start crashes before bump_start_count (oom-kill) -> must bump start_count and report crashed.
    let wrote_crash = record_stop(runtime, id, "oom-kill", "killed", "9", None).unwrap();
    assert!(
        wrote_crash,
        "early startup crash after clean stop must NOT be masked by prior start_count"
    );
    let after =
        parse_service_status(&fs::read_to_string(runtime.join(id).join("status.json")).unwrap())
            .unwrap();
    assert_eq!(
        after.recorder.as_ref().unwrap().reason,
        Some(RecorderStatusReason::Crashed)
    );
    assert_eq!(after.recorder.as_ref().unwrap().start_count, 2);
    assert_eq!(read_start_count(runtime, id), 2);

    // Case C: Under systemd, a distinct INVOCATION_ID proves a new start died before
    // bump_start_count even when the prior start ended in a failure (e.g. stall -> oom-kill).
    let bin = env!("CARGO_BIN_EXE_silvasonic-recorder");
    let id_inv = "0869-0389-000000001122";
    let sc_inv1 = bump_start_count(runtime, id_inv).unwrap();
    let t_inv = StatusTracker::new(id_inv.to_string(), sc_inv1);
    t_inv.set_stopped(RecorderStatusReason::Stall, Some("prior stall".to_string()));
    write_status_doc(
        runtime,
        &t_inv.build_status_doc(&stats, json!({}), 1_798_785_000.0, true, None),
    )
    .unwrap();
    fs::write(runtime.join(id_inv).join("invocation_id"), "inv-run-001\n").unwrap();

    // Same INVOCATION_ID must NOT overwrite the process-written stopped(stall).
    let same_out = std::process::Command::new(bin)
        .args([
            "record-stop",
            "--instance",
            id_inv,
            "--runtime-path",
            runtime.to_str().unwrap(),
        ])
        .env("SERVICE_RESULT", "oom-kill")
        .env("EXIT_CODE", "killed")
        .env("EXIT_STATUS", "9")
        .env("INVOCATION_ID", "inv-run-001")
        .output()
        .unwrap();
    assert!(same_out.status.success());
    let still_stall = parse_service_status(
        &fs::read_to_string(runtime.join(id_inv).join("status.json")).unwrap(),
    )
    .unwrap();
    assert_eq!(
        still_stall.recorder.as_ref().unwrap().reason,
        Some(RecorderStatusReason::Stall)
    );

    // New INVOCATION_ID dying early must bump start_count and overwrite with crashed.
    let next_out = std::process::Command::new(bin)
        .args([
            "record-stop",
            "--instance",
            id_inv,
            "--runtime-path",
            runtime.to_str().unwrap(),
        ])
        .env("SERVICE_RESULT", "oom-kill")
        .env("EXIT_CODE", "killed")
        .env("EXIT_STATUS", "9")
        .env("INVOCATION_ID", "inv-run-002")
        .output()
        .unwrap();
    assert!(next_out.status.success());
    let after_inv2 = parse_service_status(
        &fs::read_to_string(runtime.join(id_inv).join("status.json")).unwrap(),
    )
    .unwrap();
    assert_eq!(
        after_inv2.recorder.as_ref().unwrap().reason,
        Some(RecorderStatusReason::Crashed)
    );
    assert_eq!(after_inv2.recorder.as_ref().unwrap().start_count, 2);
}

#[test]
fn finding5_clear_recording_config_rejected_is_noop_in_standby_and_stopped() {
    let tracker = StatusTracker::new("0869-0389-00000000F500".to_string(), 1);
    let stats = RecordingStats::new(60.0, 60.0);

    // 1. In Recording(ConfigRejected), clearing succeeds and restores healthy Recording.
    tracker.set_recording(sample_cfg_meta(1));
    assert!(tracker.set_recording_config_rejected("bad edit".to_string()));
    assert!(tracker.clear_recording_config_rejected());
    let doc1 = tracker.build_status_doc(&stats, json!({}), 1_798_785_000.0, true, None);
    let rec1 = doc1.recorder.as_ref().unwrap();
    assert_eq!(rec1.state, RecorderState::Recording);
    assert_eq!(rec1.reason, None);
    assert_eq!(rec1.detail, None);
    assert!(
        !tracker.clear_recording_config_rejected(),
        "second clear in clean Recording must return false"
    );

    // 2. In Standby(DeviceMissing), both set_recording_config_rejected and clear_recording_config_rejected are no-ops.
    tracker.set_standby(
        RecorderStatusReason::DeviceMissing,
        Some("unplugged".to_string()),
        Some(sample_cfg_meta(1)),
    );
    assert!(!tracker.set_recording_config_rejected("late cfgwatch".to_string()));
    assert!(!tracker.clear_recording_config_rejected());
    let doc2 = tracker.build_status_doc(&stats, json!({}), 1_798_785_010.0, true, None);
    let rec2 = doc2.recorder.as_ref().unwrap();
    assert_eq!(rec2.state, RecorderState::Standby);
    assert_eq!(rec2.reason, Some(RecorderStatusReason::DeviceMissing));
    assert_eq!(rec2.detail.as_deref(), Some("unplugged"));

    // 3. In Stopped(Signal), both are no-ops and must never clobber Stopped back to Recording.
    tracker.set_stopped(RecorderStatusReason::Signal, Some("SIGTERM".to_string()));
    assert!(!tracker.set_recording_config_rejected("late cfgwatch".to_string()));
    assert!(!tracker.clear_recording_config_rejected());
    let doc3 = tracker.build_status_doc(&stats, json!({}), 1_798_785_020.0, true, None);
    let rec3 = doc3.recorder.as_ref().unwrap();
    assert_eq!(rec3.state, RecorderState::Stopped);
    assert_eq!(rec3.reason, Some(RecorderStatusReason::Signal));
    assert_eq!(rec3.detail.as_deref(), Some("SIGTERM"));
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

#[test]
fn d4_record_stop_cli_exits_1_when_runtime_path_is_unwritable_file() {
    let bin = env!("CARGO_BIN_EXE_silvasonic-recorder");
    let tmp = tempfile::tempdir().unwrap();
    let not_a_dir = tmp.path().join("runtime-is-a-file");
    fs::write(&not_a_dir, b"not a directory").unwrap();

    let out = std::process::Command::new(bin)
        .args([
            "record-stop",
            "--instance",
            "0869-0389-00000000D4RS",
            "--runtime-path",
            not_a_dir.to_str().unwrap(),
        ])
        .env("SERVICE_RESULT", "oom-kill")
        .env("EXIT_CODE", "killed")
        .env("EXIT_STATUS", "9")
        .output()
        .unwrap();
    assert_eq!(
        out.status.code(),
        Some(1),
        "D-4: record-stop must exit 1 when runtime path cannot be created as a directory; stderr={}",
        String::from_utf8_lossy(&out.stderr)
    );
    assert!(
        !String::from_utf8_lossy(&out.stderr).trim().is_empty(),
        "expected diagnostic on stderr when record-stop exits 1"
    );
}
