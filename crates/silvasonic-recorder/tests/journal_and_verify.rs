//! Segment journal and `verify` subcommand tests (N-10, R6).

use serde_json::{json, Value};
use silvasonic_recorder::config::SampleFormat;
use silvasonic_recorder::contracts::{
    parse_rfc3339_utc_to_unix_ns, validate_segment_journal_entry, OutputFormatKind,
    SegmentFileEntry, SegmentFiles, SegmentJournalEntry,
};
use silvasonic_recorder::ffi_flac::{parse_flac_header, FlacEncoder};
use silvasonic_recorder::journal::{
    append_journal_entry, complete_last_run_journal, complete_last_run_journal_counted,
    detect_inter_run_gap, detect_inter_run_gap_counted, journal_dir, JournalOpenCounts,
};
use silvasonic_recorder::sha256::sha256_file;
use silvasonic_recorder::verify::verify_paths;
use silvasonic_recorder::version::effective_version;
use silvasonic_recorder::wav::WavWriter;
use std::fs;
use std::path::Path;
use std::process::Command;

fn write_valid_flac(
    path: &Path,
    sample_rate_hz: u32,
    channels: u32,
    frames: usize,
    started_at: &str,
) {
    let tags = [("SILVASONIC_STARTED_AT", started_at)];
    let mut enc =
        FlacEncoder::create(path, sample_rate_hz, channels, 16, 5, frames as u64, &tags).unwrap();
    let samples: Vec<i32> = (0..frames * channels as usize)
        .map(|i| ((i as i32 * 37) % 10_000) - 5_000)
        .collect();
    enc.write_interleaved(&samples).unwrap();
    enc.finish().unwrap();
}

fn write_valid_wav(path: &Path, sample_rate_hz: u32, channels: u32, frames: usize) {
    let mut w = WavWriter::create(path, sample_rate_hz, channels, SampleFormat::S16LE).unwrap();
    let samples: Vec<i32> = (0..frames * channels as usize)
        .map(|i| ((i as i32 * 53) % 10_000) - 5_000)
        .collect();
    w.write_interleaved(&samples).unwrap();
    w.finish().unwrap();
}

fn make_file_entry(
    path: &Path,
    sample_rate_hz: u32,
    channels: u32,
    frames: u64,
) -> SegmentFileEntry {
    SegmentFileEntry {
        name: path.file_name().unwrap().to_str().unwrap().to_string(),
        sample_rate_hz,
        channels,
        frames,
        size_bytes: fs::metadata(path).unwrap().len(),
        sha256: sha256_file(path).unwrap(),
    }
}

fn setup_workspace(tmp: &Path) {
    fs::create_dir_all(tmp.join("data/raw")).unwrap();
    fs::create_dir_all(tmp.join("data/processed")).unwrap();
    fs::create_dir_all(tmp.join("journal")).unwrap();
}

#[test]
fn normal_dual_stream_flac_run_and_wrong_format_rejection() {
    let tmp = tempfile::tempdir().unwrap();
    let ws = tmp.path();
    setup_workspace(ws);

    let stem0 = "2027-01-01T06-30-00Z_2s_1a2b3c4d_00000000";
    let stem1 = "2027-01-01T06-30-02Z_2s_1a2b3c4d_00000001";

    for (seq, (stem, ts)) in [
        (stem0, "2027-01-01T06:30:00Z"),
        (stem1, "2027-01-01T06:30:02Z"),
    ]
    .into_iter()
    .enumerate()
    {
        let raw_path = ws.join(format!("data/raw/{stem}.flac"));
        let proc_path = ws.join(format!("data/processed/{stem}.flac"));
        write_valid_flac(&raw_path, 48_000, 1, 96_000, ts);
        write_valid_flac(&proc_path, 48_000, 1, 96_000, ts);

        let entry = SegmentJournalEntry {
            v: 1,
            segment: stem.to_string(),
            run_id: "1a2b3c4d".to_string(),
            sequence: seq as u64,
            started_at: ts.to_string(),
            clock_synced: true,
            frames_lost_before: 0,
            files: SegmentFiles {
                raw: make_file_entry(&raw_path, 48_000, 1, 96_000),
                processed: Some(make_file_entry(&proc_path, 48_000, 1, 96_000)),
            },
            clock_reanchor: None,
        };
        append_journal_entry(ws, &entry).unwrap();
    }

    let ok_report = verify_paths(OutputFormatKind::Flac, &[ws.to_path_buf()]);
    assert!(ok_report.ok, "expected FLAC verify ok, got: {ok_report:?}");
    assert_eq!(ok_report.files_checked, 4);
    assert_eq!(ok_report.journal_entries_checked, 2);

    // Asking for WAV against FLAC workspace must fail!
    let wrong_fmt = verify_paths(OutputFormatKind::Wav, &[ws.to_path_buf()]);
    assert!(!wrong_fmt.ok, "WAV verify must reject FLAC files");
}

#[test]
fn normal_wav_run_and_renamed_file_wrong_format_fails() {
    let tmp = tempfile::tempdir().unwrap();
    let ws = tmp.path();
    setup_workspace(ws);

    let stem = "2027-01-01T06-30-00Z_2s_aabbccdd_00000000";
    let raw_path = ws.join(format!("data/raw/{stem}.wav"));
    write_valid_wav(&raw_path, 48_000, 1, 96_000);

    let entry = SegmentJournalEntry {
        v: 1,
        segment: stem.to_string(),
        run_id: "aabbccdd".to_string(),
        sequence: 0,
        started_at: "2027-01-01T06:30:00Z".to_string(),
        clock_synced: true,
        frames_lost_before: 0,
        files: SegmentFiles {
            raw: make_file_entry(&raw_path, 48_000, 1, 96_000),
            processed: None,
        },
        clock_reanchor: None,
    };
    append_journal_entry(ws, &entry).unwrap();

    let ok_report = verify_paths(OutputFormatKind::Wav, &[ws.to_path_buf()]);
    assert!(ok_report.ok, "expected WAV verify ok, got: {ok_report:?}");
    assert_eq!(ok_report.files_checked, 1);

    // Asking for FLAC against WAV workspace must fail
    let wrong_fmt = verify_paths(OutputFormatKind::Flac, &[ws.to_path_buf()]);
    assert!(!wrong_fmt.ok, "FLAC verify must reject WAV files");

    // A WAV file renamed with .flac extension must still fail FLAC verification!
    let disguised = tmp.path().join("disguised.flac");
    fs::copy(&raw_path, &disguised).unwrap();
    let disguised_report = verify_paths(OutputFormatKind::Flac, &[disguised]);
    assert!(
        !disguised_report.ok,
        "disguised WAV with .flac extension must fail FLAC verify"
    );
}

#[test]
fn crash_between_promotion_and_journal_line_is_backfilled_once() {
    let tmp = tempfile::tempdir().unwrap();
    let ws = tmp.path();
    setup_workspace(ws);

    // D-1: seq 0 of run deadbeef is already in the journal; seq 1 was promoted (raw + processed)
    // right before a power cut took the un-flushed journal line.
    let stem0 = "2027-01-01T06-30-00Z_2s_deadbeef_00000000";
    let raw0 = ws.join(format!("data/raw/{stem0}.flac"));
    let proc0 = ws.join(format!("data/processed/{stem0}.flac"));
    write_valid_flac(&raw0, 48_000, 1, 96_000, "2027-01-01T06:30:00.125000Z");
    write_valid_flac(&proc0, 48_000, 1, 96_000, "2027-01-01T06:30:00.125000Z");
    let e0 = SegmentJournalEntry {
        v: 1,
        segment: stem0.to_string(),
        run_id: "deadbeef".to_string(),
        sequence: 0,
        started_at: "2027-01-01T06:30:00.125000Z".to_string(),
        clock_synced: true,
        frames_lost_before: 0,
        files: SegmentFiles {
            raw: make_file_entry(&raw0, 48_000, 1, 96_000),
            processed: Some(make_file_entry(&proc0, 48_000, 1, 96_000)),
        },
        clock_reanchor: None,
    };
    append_journal_entry(ws, &e0).unwrap();

    let stem1 = "2027-01-01T06-30-02Z_2s_deadbeef_00000001";
    let raw1 = ws.join(format!("data/raw/{stem1}.flac"));
    let proc1 = ws.join(format!("data/processed/{stem1}.flac"));
    write_valid_flac(&raw1, 48_000, 1, 96_000, "2027-01-01T06:30:02.125000Z");
    write_valid_flac(&proc1, 48_000, 1, 96_000, "2027-01-01T06:30:02.125000Z");

    // Before completion, verify judges only journal lines and counts the 2 unjournaled files.
    let before = verify_paths(OutputFormatKind::Flac, &[ws.to_path_buf()]);
    assert!(before.ok, "verify before completion failed: {before:?}");
    assert_eq!(before.unjournaled_files, 2);

    // Last-run completion adds the missing line for seq 1.
    let report1 = complete_last_run_journal(ws).unwrap();
    assert_eq!(report1.added, 1);

    // Second run is idempotent (no duplicate lines, zero candidates > seq 1).
    let report2 = complete_last_run_journal(ws).unwrap();
    assert_eq!(report2.added, 0);

    // Now verify checks all 4 files across both entries with 0 unjournaled files.
    let after = verify_paths(OutputFormatKind::Flac, &[ws.to_path_buf()]);
    assert!(after.ok, "verify after completion failed: {after:?}");
    assert_eq!(after.journal_entries_checked, 2);
    assert_eq!(after.files_checked, 4);
    assert_eq!(after.unjournaled_files, 0);
}

#[test]
fn utc_day_change_splits_daily_journal_files_and_verifies() {
    let tmp = tempfile::tempdir().unwrap();
    let ws = tmp.path();
    setup_workspace(ws);

    let segs = [
        (
            0u64,
            "2027-01-01T23-59-58Z_2s_11223344_00000000",
            "2027-01-01T23:59:58Z",
        ),
        (
            1u64,
            "2027-01-02T00-00-00Z_2s_11223344_00000001",
            "2027-01-02T00:00:00Z",
        ),
    ];

    for (seq, stem, ts) in segs {
        let raw_path = ws.join(format!("data/raw/{stem}.flac"));
        write_valid_flac(&raw_path, 48_000, 1, 96_000, ts);
        let entry = SegmentJournalEntry {
            v: 1,
            segment: stem.to_string(),
            run_id: "11223344".to_string(),
            sequence: seq,
            started_at: ts.to_string(),
            clock_synced: true,
            frames_lost_before: 0,
            files: SegmentFiles {
                raw: make_file_entry(&raw_path, 48_000, 1, 96_000),
                processed: None,
            },
            clock_reanchor: None,
        };
        append_journal_entry(ws, &entry).unwrap();
    }

    assert!(journal_dir(ws).join("segments-2027-01-01.jsonl").is_file());
    assert!(journal_dir(ws).join("segments-2027-01-02.jsonl").is_file());

    let report = verify_paths(OutputFormatKind::Flac, &[ws.to_path_buf()]);
    assert!(report.ok, "UTC midnight rollover verify failed: {report:?}");
    assert_eq!(report.journal_entries_checked, 2);
}

#[test]
fn recorded_gap_is_verified_and_tampered_gap_or_truncated_file_or_edited_line_fails() {
    let tmp = tempfile::tempdir().unwrap();
    let ws = tmp.path();
    setup_workspace(ws);

    // Segment 0 at 06:30:00 (2 s = 96_000 frames), then 5 s gap (240_000 frames),
    // so Segment 1 starts at 06:30:07.
    let stem0 = "2027-01-01T06-30-00Z_2s_55667788_00000000";
    let stem1 = "2027-01-01T06-30-07Z_2s_55667788_00000001";
    let raw0 = ws.join(format!("data/raw/{stem0}.flac"));
    let raw1 = ws.join(format!("data/raw/{stem1}.flac"));
    write_valid_flac(&raw0, 48_000, 1, 96_000, "2027-01-01T06:30:00Z");
    write_valid_flac(&raw1, 48_000, 1, 96_000, "2027-01-01T06:30:07Z");

    let e0 = SegmentJournalEntry {
        v: 1,
        segment: stem0.to_string(),
        run_id: "55667788".to_string(),
        sequence: 0,
        started_at: "2027-01-01T06:30:00Z".to_string(),
        clock_synced: true,
        frames_lost_before: 0,
        files: SegmentFiles {
            raw: make_file_entry(&raw0, 48_000, 1, 96_000),
            processed: None,
        },
        clock_reanchor: None,
    };
    let e1 = SegmentJournalEntry {
        v: 1,
        segment: stem1.to_string(),
        run_id: "55667788".to_string(),
        sequence: 1,
        started_at: "2027-01-01T06:30:07Z".to_string(),
        clock_synced: true,
        frames_lost_before: 240_000,
        files: SegmentFiles {
            raw: make_file_entry(&raw1, 48_000, 1, 96_000),
            processed: None,
        },
        clock_reanchor: None,
    };
    append_journal_entry(ws, &e0).unwrap();
    let jpath = append_journal_entry(ws, &e1).unwrap();

    // Valid recorded gap passes
    let ok = verify_paths(OutputFormatKind::Flac, &[ws.to_path_buf()]);
    assert!(ok.ok, "valid recorded gap should pass: {ok:?}");

    // Inter-run gap detection: a new run starting at 06:30:20 lost 11 seconds (06:30:09 -> 06:30:20)
    let new_start_ns = parse_rfc3339_utc_to_unix_ns("2027-01-01T06:30:20Z").unwrap();
    let inter = detect_inter_run_gap(ws, new_start_ns, "99aabbcc").expect("expected inter-run gap");
    assert_eq!(inter.previous_run_id, "55667788");
    assert!(
        (inter.lost_s - 11.0).abs() < 0.01,
        "lost_s={}",
        inter.lost_s
    );

    // 1) Edited journal line (zeroing frames_lost_before breaks timeline consistency)
    let orig_journal = fs::read_to_string(&jpath).unwrap();
    let edited_gap =
        orig_journal.replace("\"frames_lost_before\":240000", "\"frames_lost_before\":0");
    fs::write(&jpath, &edited_gap).unwrap();
    let bad_timeline = verify_paths(OutputFormatKind::Flac, &[ws.to_path_buf()]);
    assert!(
        !bad_timeline.ok,
        "tampered frames_lost_before must fail verify"
    );

    // 2) Edited journal line (corrupted sha256)
    let edited_sha = orig_journal.replace(&e0.files.raw.sha256, &"f".repeat(64));
    fs::write(&jpath, &edited_sha).unwrap();
    let bad_sha = verify_paths(OutputFormatKind::Flac, &[ws.to_path_buf()]);
    assert!(!bad_sha.ok, "edited journal sha256 must fail verify");

    // Restore journal, then truncate audio file
    fs::write(&jpath, &orig_journal).unwrap();
    let mut raw1_bytes = fs::read(&raw1).unwrap();
    raw1_bytes.truncate(raw1_bytes.len() - 64);
    fs::write(&raw1, &raw1_bytes).unwrap();
    let truncated = verify_paths(OutputFormatKind::Flac, &[ws.to_path_buf()]);
    assert!(!truncated.ok, "truncated FLAC file must fail verify");
}

#[test]
fn truncated_wav_file_is_caught_by_verify() {
    let tmp = tempfile::tempdir().unwrap();
    let wav_path = tmp.path().join("sample.wav");
    write_valid_wav(&wav_path, 48_000, 1, 48_000);
    assert!(verify_paths(OutputFormatKind::Wav, std::slice::from_ref(&wav_path)).ok);

    let mut bytes = fs::read(&wav_path).unwrap();
    bytes.truncate(bytes.len() - 32);
    fs::write(&wav_path, &bytes).unwrap();
    let res = verify_paths(OutputFormatKind::Wav, &[wav_path]);
    assert!(!res.ok, "truncated WAV must fail verify");
}

#[test]
fn finding11_verify_emits_audio_corrupt_once_per_corrupt_file() {
    let tmp = tempfile::tempdir().unwrap();
    let ws = tmp.path();
    setup_workspace(ws);

    let stem = "2027-01-01T06-30-00Z_2s_dead1111_00000000";
    let raw_path = ws.join(format!("data/raw/{stem}.flac"));
    write_valid_flac(&raw_path, 48_000, 1, 96_000, "2027-01-01T06:30:00Z");

    let entry = SegmentJournalEntry {
        v: 1,
        segment: stem.to_string(),
        run_id: "dead1111".to_string(),
        sequence: 0,
        started_at: "2027-01-01T06:30:00Z".to_string(),
        clock_synced: true,
        frames_lost_before: 0,
        files: SegmentFiles {
            raw: make_file_entry(&raw_path, 48_000, 1, 96_000),
            processed: None,
        },
        clock_reanchor: None,
    };
    append_journal_entry(ws, &entry).unwrap();

    let mut bytes = fs::read(&raw_path).unwrap();
    bytes.truncate(bytes.len() - 64);
    fs::write(&raw_path, &bytes).unwrap();

    let report = verify_paths(OutputFormatKind::Flac, &[ws.to_path_buf()]);
    assert!(!report.ok);
    let corrupt_count = report
        .errors
        .iter()
        .filter(|e| e.code == "audio_corrupt")
        .count();
    assert_eq!(
        corrupt_count, 1,
        "each corrupt promoted file must produce exactly 1 audio_corrupt error, got: {:?}",
        report.errors
    );
}

#[test]
fn d3_validate_and_verify_reject_started_at_mismatch_single_and_shifted_pair() {
    let tmp = tempfile::tempdir().unwrap();
    let ws_single = tmp.path().join("single");
    setup_workspace(&ws_single);

    let stem0 = "2027-01-01T06-30-00Z_2s_d3d30001_00000000";
    let p0 = ws_single.join(format!("data/raw/{stem0}.flac"));
    write_valid_flac(&p0, 48_000, 1, 96_000, "2027-01-01T06:30:00.500000Z");

    let mut entry0 = SegmentJournalEntry {
        v: 1,
        segment: stem0.to_string(),
        run_id: "d3d30001".to_string(),
        sequence: 0,
        started_at: "2027-01-01T06:30:00.999999Z".to_string(),
        clock_synced: true,
        frames_lost_before: 0,
        files: SegmentFiles {
            raw: make_file_entry(&p0, 48_000, 1, 96_000),
            processed: None,
        },
        clock_reanchor: None,
    };
    assert!(
        validate_segment_journal_entry(&entry0).is_ok(),
        "sub-second started_at within the same UTC second must validate"
    );

    entry0.started_at = "2027-01-01T08:30:00.123456+02:00".to_string();
    assert!(
        validate_segment_journal_entry(&entry0).is_ok(),
        "offset RFC 3339 timestamp matching the same UTC whole second must validate"
    );

    entry0.started_at = "2027-01-01T06:30:01Z".to_string();
    assert!(
        validate_segment_journal_entry(&entry0).is_err(),
        "D-3: 1-second mismatch between started_at and segment stem must be rejected"
    );

    // Case 1: Single segment edited to another hour on the same UTC date.
    entry0.started_at = "2027-01-01T09:00:00Z".to_string();
    assert!(
        validate_segment_journal_entry(&entry0).is_err(),
        "D-3: edited started_at on same UTC date must fail validate_segment_journal_entry"
    );
    let jpath_single = ws_single.join("journal/segments-2027-01-01.jsonl");
    fs::write(
        &jpath_single,
        format!("{}\n", serde_json::to_string(&entry0).unwrap()),
    )
    .unwrap();

    let report_single = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws_single));
    assert!(
        !report_single.ok,
        "D-3: verify must reject 1-segment journal with edited started_at: {report_single:#?}"
    );
    assert_eq!(
        report_single
            .errors
            .iter()
            .filter(|e| e.code == "started_at_mismatch")
            .count(),
        1,
        "D-3: expected 1 started_at_mismatch error, got {:?}",
        report_single.errors
    );

    // Case 2: Two consecutive segments shifted uniformly (+2 h) on the same UTC date,
    // preserving their 2 s inter-segment delta.
    let ws_pair = tmp.path().join("pair");
    setup_workspace(&ws_pair);
    let stem_a = "2027-01-01T06-30-00Z_2s_d3d30002_00000000";
    let stem_b = "2027-01-01T06-30-02Z_2s_d3d30002_00000001";
    let pa = ws_pair.join(format!("data/raw/{stem_a}.flac"));
    let pb = ws_pair.join(format!("data/raw/{stem_b}.flac"));
    write_valid_flac(&pa, 48_000, 1, 96_000, "2027-01-01T06:30:00Z");
    write_valid_flac(&pb, 48_000, 1, 96_000, "2027-01-01T06:30:02Z");

    let entry_a = SegmentJournalEntry {
        v: 1,
        segment: stem_a.to_string(),
        run_id: "d3d30002".to_string(),
        sequence: 0,
        started_at: "2027-01-01T08:30:00Z".to_string(),
        clock_synced: true,
        frames_lost_before: 0,
        files: SegmentFiles {
            raw: make_file_entry(&pa, 48_000, 1, 96_000),
            processed: None,
        },
        clock_reanchor: None,
    };
    let entry_b = SegmentJournalEntry {
        v: 1,
        segment: stem_b.to_string(),
        run_id: "d3d30002".to_string(),
        sequence: 1,
        started_at: "2027-01-01T08:30:02Z".to_string(),
        clock_synced: true,
        frames_lost_before: 0,
        files: SegmentFiles {
            raw: make_file_entry(&pb, 48_000, 1, 96_000),
            processed: None,
        },
        clock_reanchor: None,
    };
    let jpath_pair = ws_pair.join("journal/segments-2027-01-01.jsonl");
    fs::write(
        &jpath_pair,
        format!(
            "{}\n{}\n",
            serde_json::to_string(&entry_a).unwrap(),
            serde_json::to_string(&entry_b).unwrap()
        ),
    )
    .unwrap();

    let report_pair = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws_pair));
    assert!(
        !report_pair.ok,
        "D-3: verify must reject two uniformly shifted segments: {report_pair:#?}"
    );
    assert_eq!(
        report_pair
            .errors
            .iter()
            .filter(|e| e.code == "started_at_mismatch")
            .count(),
        2,
        "D-3: expected 2 started_at_mismatch errors for shifted pair, got {:?}",
        report_pair.errors
    );
}

#[test]
fn d4_flac_tag_uses_effective_version_and_verify_config_cli_exits_0_and_1() {
    let bin = env!("CARGO_BIN_EXE_silvasonic-recorder");
    let tmp = tempfile::tempdir().unwrap();
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000D400";
    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    fs::create_dir_all(cfg_path.parent().unwrap()).unwrap();
    let cfg = json!({
        "contract_version": 1,
        "revision": 1,
        "instance_id": id,
        "profile_slug": "d4-test",
        "workspace_name": "d4-ws",
        "device": {"kind": "alsa", "alsa_device": "hw:0,0"},
        "audio": {"sample_rate_hz": 48000, "channels": 1, "sample_format": "S16LE"},
        "processing": {"gain_db": 0.0},
        "stream": {"raw_enabled": true, "processed_enabled": false, "segment_duration_s": 1},
        "output_format": "flac",
        "flac_compression_level": 5
    });
    fs::write(&cfg_path, serde_json::to_string_pretty(&cfg).unwrap()).unwrap();

    let run_out = Command::new(bin)
        .args([
            "run",
            "--instance",
            id,
            "--config",
            cfg_path.to_str().unwrap(),
        ])
        .env("SILVASONIC_DATA_ROOT", &data_root)
        .env("SILVASONIC_RUNTIME_PATH", &runtime)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_FAST_MOCK", "1")
        .env("SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS", "1")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "100")
        .output()
        .unwrap();
    assert!(
        run_out.status.success(),
        "oneshot run failed: status={:?}, stderr={}",
        run_out.status.code(),
        String::from_utf8_lossy(&run_out.stderr)
    );

    let ws = data_root.join("recorder/d4-ws");
    let flac_files: Vec<_> = fs::read_dir(ws.join("data/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.extension().and_then(|e| e.to_str()) == Some("flac"))
        .collect();
    assert_eq!(flac_files.len(), 1, "expected 1 promoted FLAC segment");

    // 1. FLAC SILVASONIC_RECORDER Vorbis tag must carry effective_version().
    let hdr = parse_flac_header(&flac_files[0]).expect("valid FLAC header");
    let rec_tag = hdr
        .tags
        .iter()
        .find(|(k, _)| k.eq_ignore_ascii_case("SILVASONIC_RECORDER"))
        .map(|(_, v)| v.as_str());
    let expected_tag = format!("silvasonic-recorder/{}", effective_version());
    assert_eq!(
        rec_tag,
        Some(expected_tag.as_str()),
        "D-4: SILVASONIC_RECORDER Vorbis tag must carry effective_version()"
    );

    // 2. Subprocess `verify --config <cfg> <ws>` -> exit 0 + JSON on stdout.
    let ok_out = Command::new(bin)
        .args([
            "verify",
            "--config",
            cfg_path.to_str().unwrap(),
            ws.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert_eq!(
        ok_out.status.code(),
        Some(0),
        "D-4: verify --config must exit 0 on valid workspace: stdout={} stderr={}",
        String::from_utf8_lossy(&ok_out.stdout),
        String::from_utf8_lossy(&ok_out.stderr)
    );
    let ok_json: Value = serde_json::from_slice(&ok_out.stdout).expect("valid JSON on stdout");
    assert_eq!(ok_json["ok"], json!(true));
    assert_eq!(ok_json["expected_format"], json!("flac"));
    assert_eq!(ok_json["errors"], json!([]));

    // 3. Corrupt promoted FLAC -> `verify --config` exits 1 + JSON on stdout.
    let mut bytes = fs::read(&flac_files[0]).unwrap();
    bytes.truncate(bytes.len() / 2);
    fs::write(&flac_files[0], bytes).unwrap();

    let fail_out = Command::new(bin)
        .args([
            "verify",
            "--config",
            cfg_path.to_str().unwrap(),
            ws.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert_eq!(
        fail_out.status.code(),
        Some(1),
        "D-4: verify --config must exit 1 on corrupt workspace"
    );
    let fail_json: Value = serde_json::from_slice(&fail_out.stdout).expect("valid JSON on stdout");
    assert_eq!(fail_json["ok"], json!(false));
    assert!(
        !fail_json["errors"].as_array().unwrap().is_empty(),
        "expected non-empty errors in verify --config failure JSON"
    );

    // 4. Invalid config passed to `verify --config` -> exits 1 + JSON on stdout.
    let bad_cfg = tmp.path().join("bad-config.json");
    fs::write(&bad_cfg, "{not-valid-json").unwrap();
    let bad_cfg_out = Command::new(bin)
        .args([
            "verify",
            "--config",
            bad_cfg.to_str().unwrap(),
            ws.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert_eq!(
        bad_cfg_out.status.code(),
        Some(1),
        "D-4: verify --config must exit 1 on invalid config file"
    );
    let bad_cfg_json: Value =
        serde_json::from_slice(&bad_cfg_out.stdout).expect("valid JSON on stdout");
    assert_eq!(bad_cfg_json["ok"], json!(false));
}

#[test]
fn d1_workspace_without_journal_backfills_nothing_and_verify_allows_unjournaled() {
    let tmp = tempfile::tempdir().unwrap();
    let ws = tmp.path().join("legacy-ws");
    fs::create_dir_all(ws.join("data/raw")).unwrap();

    for seq in 0..5u64 {
        let stem = format!("2026-12-09T06-30-{seq:02}Z_1s_00001111_{seq:08}");
        let path = ws.join(format!("data/raw/{stem}.wav"));
        write_valid_wav(&path, 48_000, 1, 48_000);
    }

    let counts = JournalOpenCounts::default();
    let report = complete_last_run_journal_counted(&ws, None, None, Some(&counts)).unwrap();
    assert_eq!(
        report.added, 0,
        "D-1: workspace without a journal must not backfill any files"
    );
    assert_eq!(counts.journal_reads(), 0);
    assert_eq!(counts.audio_opens(), 0);
    assert!(
        !journal_dir(&ws).exists(),
        "D-1: workspace without a journal must not create journal/ during rescue"
    );

    let v = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
    assert!(
        v.ok && v.errors.is_empty(),
        "D-1: verify must not fail on unjournaled files of any format: {v:#?}"
    );
    assert_eq!(v.unjournaled_files, 5);
}

#[test]
fn d1_last_run_completion_opens_only_candidates_amid_5000_older_files() {
    let tmp = tempfile::tempdir().unwrap();
    let ws = tmp.path().join("large-ws");
    setup_workspace(&ws);

    // 5,000 older files of another run (stub bytes prove they are never opened or parsed).
    let raw_dir = ws.join("data/raw");
    for seq in 0..5_000u64 {
        let h = (seq / 3600) % 24;
        let m = (seq / 60) % 60;
        let s = seq % 60;
        let fname = format!("2026-12-09T{h:02}-{m:02}-{s:02}Z_1s_00001111_{seq:08}.flac");
        fs::write(raw_dir.join(fname), b"older-run-stub").unwrap();
    }

    // Already-journaled earlier file from the same run (seq 8: must NOT be reopened).
    let stem8 = "2027-01-01T06-30-08Z_1s_abcd1234_00000008";
    let p8 = raw_dir.join(format!("{stem8}.flac"));
    write_valid_flac(&p8, 48_000, 1, 48_000, "2027-01-01T06:30:08Z");
    let e8 = SegmentJournalEntry {
        v: 1,
        segment: stem8.to_string(),
        run_id: "abcd1234".to_string(),
        sequence: 8,
        started_at: "2027-01-01T06:30:08Z".to_string(),
        clock_synced: true,
        frames_lost_before: 0,
        files: SegmentFiles {
            raw: make_file_entry(&p8, 48_000, 1, 48_000),
            processed: None,
        },
        clock_reanchor: None,
    };
    append_journal_entry(&ws, &e8).unwrap();

    // Middle hole from the same run (seq 9, e.g. rescued after a failed fsync under R5:
    // MUST be completed even though seq 10 is already in the journal).
    let stem9 = "2027-01-01T06-30-09Z_1s_abcd1234_00000009";
    let p9 = raw_dir.join(format!("{stem9}.flac"));
    write_valid_flac(&p9, 48_000, 1, 48_000, "2027-01-01T06:30:09Z");

    // Journal's last line: run abcd1234 seq 10.
    let stem10 = "2027-01-01T06-30-10Z_1s_abcd1234_00000010";
    let p10 = raw_dir.join(format!("{stem10}.flac"));
    write_valid_flac(&p10, 48_000, 1, 48_000, "2027-01-01T06:30:10Z");
    let e10 = SegmentJournalEntry {
        v: 1,
        segment: stem10.to_string(),
        run_id: "abcd1234".to_string(),
        sequence: 10,
        started_at: "2027-01-01T06:30:10Z".to_string(),
        clock_synced: true,
        frames_lost_before: 0,
        files: SegmentFiles {
            raw: make_file_entry(&p10, 48_000, 1, 48_000),
            processed: None,
        },
        clock_reanchor: None,
    };
    append_journal_entry(&ws, &e10).unwrap();

    // 2 trailing crash-orphaned candidates from run abcd1234 (seq 11..=12) + middle hole (seq 9)
    // = exactly 3 candidates opened amid 5,000 older-run files + 2 already-journaled files.
    for seq in 11..=12u64 {
        let stem = format!("2027-01-01T06-30-{seq:02}Z_1s_abcd1234_{seq:08}");
        let p = raw_dir.join(format!("{stem}.flac"));
        write_valid_flac(
            &p,
            48_000,
            1,
            48_000,
            &format!("2027-01-01T06:30:{seq:02}Z"),
        );
    }

    let counts = JournalOpenCounts::default();
    let report = complete_last_run_journal_counted(&ws, None, None, Some(&counts)).unwrap();
    assert_eq!(
        report.added, 3,
        "D-1/R5: must add journal lines ONLY for last run's 3 unjournaled segments (seq 9, 11, 12)"
    );
    assert_eq!(
        counts.journal_reads(),
        1,
        "D-1: must open only the single newest journal file"
    );
    assert_eq!(
        counts.audio_opens(),
        3,
        "D-1/R5: with 5,000 older files + 2 already-journaled + 3 missing, exactly 3 audio files must be opened"
    );

    let v = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
    assert!(v.ok && v.errors.is_empty(), "verify failed: {v:#?}");
    assert_eq!(v.journal_entries_checked, 5);
    assert_eq!(v.files_checked, 5);
    assert_eq!(v.unjournaled_files, 5_000);
}

#[test]
fn r4_f2_utc_midnight_rollover_completes_previous_day_run_after_new_run_writes_today() {
    let tmp = tempfile::tempdir().unwrap();
    let ws = tmp.path().join("midnight-ws");
    setup_workspace(&ws);

    // Day -2 (older run, must NEVER be read).
    let stem_old = "2026-12-08T12-00-00Z_1s_aaaa0000_00000000";
    let p_old = ws.join(format!("data/raw/{stem_old}.flac"));
    write_valid_flac(&p_old, 48_000, 1, 48_000, "2026-12-08T12:00:00Z");
    append_journal_entry(
        &ws,
        &SegmentJournalEntry {
            v: 1,
            segment: stem_old.to_string(),
            run_id: "aaaa0000".to_string(),
            sequence: 0,
            started_at: "2026-12-08T12:00:00Z".to_string(),
            clock_synced: true,
            frames_lost_before: 0,
            files: SegmentFiles {
                raw: make_file_entry(&p_old, 48_000, 1, 48_000),
                processed: None,
            },
            clock_reanchor: None,
        },
    )
    .unwrap();

    // Day -1 (yesterday): beef0001 seq 0 journaled, seq 1 promoted right before power cut.
    let stem0 = "2026-12-09T23-59-58Z_1s_beef0001_00000000";
    let p0 = ws.join(format!("data/raw/{stem0}.flac"));
    write_valid_flac(&p0, 48_000, 1, 48_000, "2026-12-09T23:59:58Z");
    append_journal_entry(
        &ws,
        &SegmentJournalEntry {
            v: 1,
            segment: stem0.to_string(),
            run_id: "beef0001".to_string(),
            sequence: 0,
            started_at: "2026-12-09T23:59:58Z".to_string(),
            clock_synced: true,
            frames_lost_before: 0,
            files: SegmentFiles {
                raw: make_file_entry(&p0, 48_000, 1, 48_000),
                processed: None,
            },
            clock_reanchor: None,
        },
    )
    .unwrap();

    let stem1 = "2026-12-09T23-59-59Z_1s_beef0001_00000001";
    let p1 = ws.join(format!("data/raw/{stem1}.flac"));
    write_valid_flac(&p1, 48_000, 1, 48_000, "2026-12-09T23:59:59Z");

    // Day 0 (today): new run cafe0002 already promoted segment 0 into today's journal file
    // before deprioritized silva-journal-chk ran.
    let stem_new = "2026-12-10T00-00-02Z_1s_cafe0002_00000000";
    let p_new = ws.join(format!("data/raw/{stem_new}.flac"));
    write_valid_flac(&p_new, 48_000, 1, 48_000, "2026-12-10T00:00:02Z");
    append_journal_entry(
        &ws,
        &SegmentJournalEntry {
            v: 1,
            segment: stem_new.to_string(),
            run_id: "cafe0002".to_string(),
            sequence: 0,
            started_at: "2026-12-10T00:00:02Z".to_string(),
            clock_synced: true,
            frames_lost_before: 0,
            files: SegmentFiles {
                raw: make_file_entry(&p_new, 48_000, 1, 48_000),
                processed: None,
            },
            clock_reanchor: None,
        },
    )
    .unwrap();

    let counts = JournalOpenCounts::default();
    let report =
        complete_last_run_journal_counted(&ws, Some("cafe0002"), None, Some(&counts)).unwrap();
    assert_eq!(
        report.added, 1,
        "Finding 2: must complete yesterday's beef0001 seq 1 even after cafe0002 wrote today's journal"
    );
    assert!(
        counts.journal_reads() <= 2,
        "Finding 2: must stay O(1) (at most today + single preceding day), got {}",
        counts.journal_reads()
    );
    assert_eq!(counts.audio_opens(), 1);

    let v = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
    assert!(
        v.ok && v.errors.is_empty(),
        "Finding 2: verify must pass after midnight rollover completion: {v:#?}"
    );
    assert_eq!(v.journal_entries_checked, 4);
    assert_eq!(v.unjournaled_files, 0);
}

#[test]
fn r11_1a_completion_trims_unterminated_crash_tail_before_append() {
    use std::io::Write;

    let tmp = tempfile::tempdir().unwrap();
    let ws = tmp.path().join("r11-1a-ws");
    setup_workspace(&ws);

    let stem0 = "2026-12-09T06-30-00Z_1s_beef0001_00000000";
    let stem1 = "2026-12-09T06-30-01Z_1s_beef0001_00000001";
    let p0 = ws.join(format!("data/raw/{stem0}.flac"));
    let p1 = ws.join(format!("data/raw/{stem1}.flac"));
    write_valid_flac(&p0, 48_000, 1, 48_000, "2026-12-09T06:30:00Z");
    write_valid_flac(&p1, 48_000, 1, 48_000, "2026-12-09T06:30:01Z");

    let e0 = SegmentJournalEntry {
        v: 1,
        segment: stem0.to_string(),
        run_id: "beef0001".to_string(),
        sequence: 0,
        started_at: "2026-12-09T06:30:00Z".to_string(),
        clock_synced: true,
        frames_lost_before: 0,
        files: SegmentFiles {
            raw: make_file_entry(&p0, 48_000, 1, 48_000),
            processed: None,
        },
        clock_reanchor: None,
    };
    let jpath = append_journal_entry(&ws, &e0).unwrap();

    // Simulate power cut mid-write of seq 1's journal line (no trailing '\n').
    {
        let mut f = fs::OpenOptions::new().append(true).open(&jpath).unwrap();
        f.write_all(
            br#"{"v":1,"segment":"2026-12-09T06-30-01Z_1s_beef0001_00000001","run_id":"be"#,
        )
        .unwrap();
    }

    let summary = complete_last_run_journal_counted(&ws, Some("cafe0002"), None, None).unwrap();
    assert_eq!(summary.added, 1, "expected seq 1 to be completed");

    let content = fs::read_to_string(&jpath).unwrap();
    assert!(
        content.ends_with('\n'),
        "journal must end with newline:\n{content}"
    );
    let lines: Vec<&str> = content.lines().collect();
    assert_eq!(
        lines.len(),
        2,
        "expected exactly 2 valid lines (seq 0 and seq 1):\n{content}"
    );
    for (idx, line) in lines.iter().enumerate() {
        let parsed: Value = serde_json::from_str(line)
            .unwrap_or_else(|e| panic!("line {} must be valid JSON: {e}: {line}", idx + 1));
        assert_eq!(parsed["sequence"].as_u64(), Some(idx as u64));
    }

    let v = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
    assert!(
        v.ok && v.errors.is_empty(),
        "R11.1a: verify must pass after completion trims unterminated crash tail: {v:#?}"
    );
    assert_eq!(v.journal_entries_checked, 2);
    assert_eq!(v.unjournaled_files, 0);
}

#[test]
fn r11_1b_live_append_trims_unterminated_crash_tail_before_append() {
    let tmp = tempfile::tempdir().unwrap();
    let ws = tmp.path().join("r11-1b-ws");
    setup_workspace(&ws);

    let stem0 = "2026-12-10T06-30-00Z_1s_cafe0002_00000000";
    let p0 = ws.join(format!("data/raw/{stem0}.flac"));
    write_valid_flac(&p0, 48_000, 1, 48_000, "2026-12-10T06:30:00Z");

    // Journal contains only an unterminated partial line (power cut mid-write of first line).
    let jpath = ws.join("journal/segments-2026-12-10.jsonl");
    fs::write(
        &jpath,
        r#"{"v":1,"segment":"2026-12-10T06-29-59Z_1s_beef0001_00000000""#,
    )
    .unwrap();

    let e0 = SegmentJournalEntry {
        v: 1,
        segment: stem0.to_string(),
        run_id: "cafe0002".to_string(),
        sequence: 0,
        started_at: "2026-12-10T06:30:00Z".to_string(),
        clock_synced: true,
        frames_lost_before: 0,
        files: SegmentFiles {
            raw: make_file_entry(&p0, 48_000, 1, 48_000),
            processed: None,
        },
        clock_reanchor: None,
    };
    append_journal_entry(&ws, &e0).unwrap();

    let content = fs::read_to_string(&jpath).unwrap();
    assert!(content.ends_with('\n'));
    let lines: Vec<&str> = content.lines().collect();
    assert_eq!(
        lines.len(),
        1,
        "expected exactly 1 valid line after trimming leading crash tail:\n{content}"
    );
    let v = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
    assert!(
        v.ok && v.errors.is_empty(),
        "R11.1b: verify must pass after live append trims unterminated tail: {v:#?}"
    );
    assert_eq!(v.journal_entries_checked, 1);
    assert_eq!(v.unjournaled_files, 0);
}

#[test]
fn r11_2a_utc_rollover_truncated_only_new_day_journal_completes_and_detects_gap() {
    let tmp = tempfile::tempdir().unwrap();
    let ws = tmp.path().join("r11-2a-ws");
    setup_workspace(&ws);

    // Day -2 (older run; must never be read).
    let stem_old = "2026-12-08T12-00-00Z_1s_aaaa0000_00000000";
    let p_old = ws.join(format!("data/raw/{stem_old}.flac"));
    write_valid_flac(&p_old, 48_000, 1, 48_000, "2026-12-08T12:00:00Z");
    append_journal_entry(
        &ws,
        &SegmentJournalEntry {
            v: 1,
            segment: stem_old.to_string(),
            run_id: "aaaa0000".to_string(),
            sequence: 0,
            started_at: "2026-12-08T12:00:00Z".to_string(),
            clock_synced: true,
            frames_lost_before: 0,
            files: SegmentFiles {
                raw: make_file_entry(&p_old, 48_000, 1, 48_000),
                processed: None,
            },
            clock_reanchor: None,
        },
    )
    .unwrap();

    // Day -1: beef0001 seq 0 journaled, seq 1 promoted across UTC midnight.
    let stem0 = "2026-12-09T23-59-59Z_1s_beef0001_00000000";
    let stem1 = "2026-12-10T00-00-00Z_1s_beef0001_00000001";
    let p0 = ws.join(format!("data/raw/{stem0}.flac"));
    let p1 = ws.join(format!("data/raw/{stem1}.flac"));
    write_valid_flac(&p0, 48_000, 1, 48_000, "2026-12-09T23:59:59Z");
    write_valid_flac(&p1, 48_000, 1, 48_000, "2026-12-10T00:00:00Z");

    append_journal_entry(
        &ws,
        &SegmentJournalEntry {
            v: 1,
            segment: stem0.to_string(),
            run_id: "beef0001".to_string(),
            sequence: 0,
            started_at: "2026-12-09T23:59:59Z".to_string(),
            clock_synced: true,
            frames_lost_before: 0,
            files: SegmentFiles {
                raw: make_file_entry(&p0, 48_000, 1, 48_000),
                processed: None,
            },
            clock_reanchor: None,
        },
    )
    .unwrap();

    // Power cut mid-write of the very first line in 2026-12-10's journal (0 complete lines).
    let j10 = ws.join("journal/segments-2026-12-10.jsonl");
    fs::write(
        &j10,
        r#"{"v":1,"segment":"2026-12-10T00-00-00Z_1s_beef0001_00000001""#,
    )
    .unwrap();

    let gap_counts = JournalOpenCounts::default();
    let new_start_ns = parse_rfc3339_utc_to_unix_ns("2026-12-10T00:00:10Z").unwrap();
    let gap = detect_inter_run_gap_counted(&ws, new_start_ns, "cafe0002", Some(&gap_counts))
        .expect("R11.2: detect_inter_run_gap must look one daily file back across UTC midnight");
    assert_eq!(gap.previous_run_id, "beef0001");
    assert_eq!(gap.previous_segment, stem0);
    assert!((gap.lost_s - 10.0).abs() < 0.01, "lost_s={}", gap.lost_s);
    assert_eq!(
        gap_counts.journal_reads(),
        2,
        "R11.2: gap detection must read at most 2 daily journal files"
    );

    let comp_counts = JournalOpenCounts::default();
    let summary =
        complete_last_run_journal_counted(&ws, Some("cafe0002"), None, Some(&comp_counts)).unwrap();
    assert_eq!(
        summary.added, 1,
        "R11.2: completion must backfill beef0001 seq 1 when today's journal has 0 complete lines"
    );
    assert_eq!(
        comp_counts.journal_reads(),
        2,
        "R11.2: completion must read at most 2 daily journal files"
    );
    assert_eq!(comp_counts.audio_opens(), 1);

    let v = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
    assert!(
        v.ok && v.errors.is_empty(),
        "R11.2: verify must pass after UTC rollover completion: {v:#?}"
    );
    assert_eq!(v.journal_entries_checked, 3);
    assert_eq!(v.unjournaled_files, 0);
}

#[test]
fn r11_2b_utc_rollover_new_run_only_and_stops_at_one_file_back() {
    // Part 1: newest journal holds only lines of the new run -> inter-run gap looks 1 file back.
    let tmp = tempfile::tempdir().unwrap();
    let ws1 = tmp.path().join("r11-2b-new-run");
    setup_workspace(&ws1);

    let stem0 = "2026-12-09T23-59-59Z_1s_beef0001_00000000";
    let p0 = ws1.join(format!("data/raw/{stem0}.flac"));
    write_valid_flac(&p0, 48_000, 1, 48_000, "2026-12-09T23:59:59Z");
    append_journal_entry(
        &ws1,
        &SegmentJournalEntry {
            v: 1,
            segment: stem0.to_string(),
            run_id: "beef0001".to_string(),
            sequence: 0,
            started_at: "2026-12-09T23:59:59Z".to_string(),
            clock_synced: true,
            frames_lost_before: 0,
            files: SegmentFiles {
                raw: make_file_entry(&p0, 48_000, 1, 48_000),
                processed: None,
            },
            clock_reanchor: None,
        },
    )
    .unwrap();

    let stem_new = "2026-12-10T00-00-05Z_1s_cafe0002_00000000";
    let p_new = ws1.join(format!("data/raw/{stem_new}.flac"));
    write_valid_flac(&p_new, 48_000, 1, 48_000, "2026-12-10T00:00:05Z");
    append_journal_entry(
        &ws1,
        &SegmentJournalEntry {
            v: 1,
            segment: stem_new.to_string(),
            run_id: "cafe0002".to_string(),
            sequence: 0,
            started_at: "2026-12-10T00:00:05Z".to_string(),
            clock_synced: true,
            frames_lost_before: 0,
            files: SegmentFiles {
                raw: make_file_entry(&p_new, 48_000, 1, 48_000),
                processed: None,
            },
            clock_reanchor: None,
        },
    )
    .unwrap();

    let counts1 = JournalOpenCounts::default();
    let start_ns = parse_rfc3339_utc_to_unix_ns("2026-12-10T00:00:05Z").unwrap();
    let gap = detect_inter_run_gap_counted(&ws1, start_ns, "cafe0002", Some(&counts1))
        .expect("R11.2: gap detection must fall back 1 file when newest holds only new_run_id");
    assert_eq!(gap.previous_run_id, "beef0001");
    assert_eq!(counts1.journal_reads(), 2);

    // Part 2: 2 empty newest files -> neither completion nor gap looks a 3rd file back.
    let ws2 = tmp.path().join("r11-2b-bound");
    setup_workspace(&ws2);
    let stem_d2 = "2026-12-08T23-59-59Z_1s_aaaa0000_00000000";
    let p_d2 = ws2.join(format!("data/raw/{stem_d2}.flac"));
    write_valid_flac(&p_d2, 48_000, 1, 48_000, "2026-12-08T23:59:59Z");
    append_journal_entry(
        &ws2,
        &SegmentJournalEntry {
            v: 1,
            segment: stem_d2.to_string(),
            run_id: "aaaa0000".to_string(),
            sequence: 0,
            started_at: "2026-12-08T23:59:59Z".to_string(),
            clock_synced: true,
            frames_lost_before: 0,
            files: SegmentFiles {
                raw: make_file_entry(&p_d2, 48_000, 1, 48_000),
                processed: None,
            },
            clock_reanchor: None,
        },
    )
    .unwrap();
    let stem_d2_next = "2026-12-09T00-00-00Z_1s_aaaa0000_00000001";
    write_valid_flac(
        &ws2.join(format!("data/raw/{stem_d2_next}.flac")),
        48_000,
        1,
        48_000,
        "2026-12-09T00:00:00Z",
    );
    fs::write(ws2.join("journal/segments-2026-12-09.jsonl"), "").unwrap();
    fs::write(ws2.join("journal/segments-2026-12-10.jsonl"), "").unwrap();

    let comp_counts = JournalOpenCounts::default();
    let summary =
        complete_last_run_journal_counted(&ws2, Some("cafe0002"), None, Some(&comp_counts))
            .unwrap();
    assert_eq!(summary.added, 0);
    assert_eq!(
        comp_counts.journal_reads(),
        2,
        "R11.2: completion must look at most 1 file back (never 3rd file)"
    );

    let gap_counts = JournalOpenCounts::default();
    assert!(detect_inter_run_gap_counted(&ws2, start_ns, "cafe0002", Some(&gap_counts)).is_none());
    assert_eq!(
        gap_counts.journal_reads(),
        2,
        "R11.2: gap detection must look at most 1 file back (never 3rd file)"
    );
}

#[test]
fn r11_3_verify_emits_single_format_mismatch_per_file() {
    let tmp = tempfile::tempdir().unwrap();
    let ws = tmp.path().join("r11-3-ws");
    setup_workspace(&ws);

    let stem0 = "2026-12-09T06-30-00Z_1s_beef0001_00000000";
    let p0 = ws.join(format!("data/raw/{stem0}.flac"));
    write_valid_flac(&p0, 48_000, 1, 48_000, "2026-12-09T06:30:00Z");
    append_journal_entry(
        &ws,
        &SegmentJournalEntry {
            v: 1,
            segment: stem0.to_string(),
            run_id: "beef0001".to_string(),
            sequence: 0,
            started_at: "2026-12-09T06:30:00Z".to_string(),
            clock_synced: true,
            frames_lost_before: 0,
            files: SegmentFiles {
                raw: make_file_entry(&p0, 48_000, 1, 48_000),
                processed: None,
            },
            clock_reanchor: None,
        },
    )
    .unwrap();

    let report = verify_paths(OutputFormatKind::Wav, std::slice::from_ref(&ws));
    assert!(!report.ok);
    let fmt_errs: Vec<_> = report
        .errors
        .iter()
        .filter(|e| e.code == "format_mismatch")
        .collect();
    assert_eq!(
        fmt_errs.len(),
        1,
        "R11.3: verify must emit exactly one format_mismatch per mismatched file, got: {fmt_errs:#?}"
    );
}

#[test]
fn rc5_fake_clock_ntp_reanchor_writes_offset_once_and_verifies() {
    use silvasonic_recorder::config::{OutputFormat, RecorderConfig, SampleFormat};
    use silvasonic_recorder::contracts::parse_segment_journal_entry;
    use silvasonic_recorder::durable::init_workspace;
    use silvasonic_recorder::journal::list_journal_files;
    use silvasonic_recorder::pipeline::{run_pipeline_once_with_clock, ClockFn};
    use silvasonic_recorder::stats::RecordingStats;
    use silvasonic_recorder::status::StatusTracker;
    use std::sync::atomic::AtomicBool;
    use std::sync::Arc;

    let tmp = tempfile::tempdir().unwrap();
    let ws = tmp.path().join("ws");
    init_workspace(&ws).unwrap();

    // 5 segments of 1 s each (fast_mock) with a deterministic fake clock:
    // seq 0..2 are unsynced 167.876 s behind; seq 3..4 are synced after NTP jump.
    let base_unsynced_s: i64 = 1_797_546_527; // 2026-12-17T22:28:47Z
    let base_unsynced_us: u32 = 114_000;
    let clock_fn: ClockFn = Arc::new(move |seq: u64| {
        if seq < 3 {
            (base_unsynced_s + seq as i64, base_unsynced_us, false)
        } else {
            // Exact +167.876 s jump: (seq + 167) s + (114_000 + 876_000) us = (seq + 167) s + 990_000 us
            (base_unsynced_s + seq as i64 + 167, 990_000, true)
        }
    });

    let cfg = RecorderConfig {
        workspace: ws.clone(),
        device: "mock".to_string(),
        mock_source: true,
        fast_mock: true,
        sample_rate_hz: 48_000,
        capture_channels: 1,
        output_channels: 1,
        sample_format: SampleFormat::S16LE,
        output_format: OutputFormat::Flac,
        flac_compression_level: 0,
        segment_duration_s: 1,
        raw_enabled: true,
        processed_enabled: false,
        oneshot_segments: Some(5),
        ring_buffer_s: 4,
        ..RecorderConfig::default()
    };

    let status = StatusTracker::new("test-mic".to_string(), 1);
    let stats = Arc::new(RecordingStats::new(300.0, 300.0));
    let stop = Arc::new(AtomicBool::new(false));
    run_pipeline_once_with_clock(
        &cfg,
        &status,
        &stats,
        &stop,
        Some("145e560c".to_string()),
        clock_fn,
    )
    .expect("pipeline with fake clock should succeed");

    let jfiles = list_journal_files(&ws).unwrap();
    assert_eq!(jfiles.len(), 1);
    let raw = fs::read_to_string(&jfiles[0]).unwrap();
    let entries: Vec<SegmentJournalEntry> = raw
        .lines()
        .map(|l| parse_segment_journal_entry(l).expect("valid v1.1.0 journal line"))
        .collect();
    assert_eq!(entries.len(), 5);

    // Seq 0..2: unsynced, no clock_reanchor field in JSON
    for (idx, line) in raw.lines().enumerate().take(3) {
        assert!(!entries[idx].clock_synced);
        assert!(entries[idx].clock_reanchor.is_none());
        assert!(!line.contains("clock_reanchor"));
    }

    // Seq 3: first synced segment carries clock_reanchor with run_id, at_sequence=3, offset_s
    assert!(entries[3].clock_synced);
    let reanchor = entries[3]
        .clock_reanchor
        .as_ref()
        .expect("seq 3 must carry clock_reanchor");
    assert_eq!(reanchor.run_id, "145e560c");
    assert_eq!(reanchor.at_sequence, 3);
    // In fast_mock the ring buffer holds up to `ring_buffer_s` (4 s) of pre-filled frames ahead
    // of the writer, so `cap_us = wall_us - buf_us` shifts `offset_s` by the buffered_s delta.
    assert!(
        (reanchor.offset_s - 167.876).abs() < 4.5,
        "unexpected offset_s: {}",
        reanchor.offset_s
    );
    // Exact consistency: seq 0's started_at + offset_s + 3s == seq 3's started_at
    let s0_ns =
        silvasonic_recorder::contracts::parse_rfc3339_utc_to_unix_ns(&entries[0].started_at)
            .unwrap();
    let s3_ns =
        silvasonic_recorder::contracts::parse_rfc3339_utc_to_unix_ns(&entries[3].started_at)
            .unwrap();
    let expected_s3_s = (s0_ns as f64 / 1e9) + 3.0 + reanchor.offset_s;
    assert!(
        (expected_s3_s - (s3_ns as f64 / 1e9)).abs() < 1e-4,
        "seq 0 + 3s + offset_s ({expected_s3_s}) must match seq 3 ({})",
        s3_ns as f64 / 1e9
    );

    // Seq 4: synced, no second clock_reanchor
    assert!(entries[4].clock_synced);
    assert!(entries[4].clock_reanchor.is_none());

    // verify_paths passes cleanly on the whole workspace
    let report = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
    assert!(
        report.ok && report.errors.is_empty(),
        "verify failed: {report:#?}"
    );
}

#[test]
fn rc5_shared_power_cut_journal_fixture_matches_recorder_output() {
    use silvasonic_recorder::clock::format_rfc3339;
    use silvasonic_recorder::config::OutputFormat;
    use silvasonic_recorder::contracts::{ClockReanchor, SegmentFileEntry, SegmentFiles};
    use silvasonic_recorder::durable::{build_segment_filename, init_workspace};
    use silvasonic_recorder::journal::{append_journal_entry, list_journal_files};
    use silvasonic_recorder::pipeline::SegmentMetaRegistry;

    let tmp = tempfile::tempdir().unwrap();
    let ws = tmp.path().join("ws");
    init_workspace(&ws).unwrap();

    let append_from_reg = |reg: &mut SegmentMetaRegistry,
                           run_id: &str,
                           seq: u64,
                           wall_s: i64,
                           wall_us: u32,
                           synced: bool| {
        let (sec, us, is_synced, reanchor_offset) =
            reg.resolve_with_reanchor_and_gap(seq, 10, wall_s, wall_us, 0.0, synced, false, 0.0);
        reg.record_closed_duration_us(seq, 10_000_000);
        let final_name =
            build_segment_filename(sec, 10, run_id, seq, is_synced, OutputFormat::Flac);
        let stem = final_name
            .strip_suffix(".flac")
            .expect("flac suffix")
            .to_string();
        let started_at = format_rfc3339(sec, us);
        let clock_reanchor = reanchor_offset.map(|offset_s| ClockReanchor {
            run_id: run_id.to_string(),
            at_sequence: seq,
            offset_s,
        });
        let entry = SegmentJournalEntry {
            v: 1,
            segment: stem,
            run_id: run_id.to_string(),
            sequence: seq,
            started_at,
            clock_synced: is_synced,
            frames_lost_before: 0,
            files: SegmentFiles {
                raw: SegmentFileEntry {
                    name: final_name,
                    sample_rate_hz: 384_000,
                    channels: 1,
                    frames: 3_840_000,
                    size_bytes: 64,
                    sha256: "a".repeat(64),
                },
                processed: None,
            },
            clock_reanchor,
        };
        append_journal_entry(&ws, &entry).expect("append journal entry");
    };

    // Run A (46207b52): 14 synced 10 s segments, 2026-12-17T22:28:41.560000Z .. 22:31:01.560000Z
    let t_a0_s: i64 = 1_797_546_521;
    let t_a0_us: u32 = 560_000;
    let mut reg_a = SegmentMetaRegistry::new_deferred(false);
    for i in 0..14u64 {
        append_from_reg(
            &mut reg_a,
            "46207b52",
            102 + i,
            t_a0_s + (i as i64) * 10,
            t_a0_us,
            true,
        );
    }

    // Power cut (33.430 s off). Run B (145e560c) boots 167.876 s behind real UTC:
    // seq 0..2 unsynced at 22:28:47.114 / 22:28:57.114 / 22:29:07.114.
    let t_b0_s: i64 = 1_797_546_527;
    let t_b0_us: u32 = 114_000;
    let mut reg_b = SegmentMetaRegistry::new_deferred(false);
    for seq in 0..3u64 {
        append_from_reg(
            &mut reg_b,
            "145e560c",
            seq,
            t_b0_s + (seq as i64) * 10,
            t_b0_us,
            false,
        );
    }

    // NTP syncs at seq 3: true UTC 22:32:04.990000Z (+167.876 s shift), then seq 4..5 synced.
    let t_b3_s: i64 = 1_797_546_724;
    let t_b3_us: u32 = 990_000;
    for offset_idx in 0..3u64 {
        append_from_reg(
            &mut reg_b,
            "145e560c",
            3 + offset_idx,
            t_b3_s + (offset_idx as i64) * 10,
            t_b3_us,
            true,
        );
    }

    let jfiles = list_journal_files(&ws).unwrap();
    assert_eq!(jfiles.len(), 1);
    let generated = fs::read_to_string(&jfiles[0]).unwrap();

    let fixture_path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../services/processor/tests/fixtures/rc5_power_cut_journal.jsonl");
    let committed = fs::read_to_string(&fixture_path)
        .unwrap_or_else(|e| panic!("missing shared fixture {}: {e}", fixture_path.display()));
    assert_eq!(
        generated,
        committed,
        "Recorder journal output drifted from shared Python/Rust fixture {}",
        fixture_path.display()
    );
}
