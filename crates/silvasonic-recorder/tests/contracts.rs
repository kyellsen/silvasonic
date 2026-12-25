//! Contract schema parity, example validation, and segment-name vector tests.

use serde_json::Value;
use silvasonic_recorder::contracts::{
    format_segment_filename, format_segment_stem, parse_recorder_config, parse_segment_filename,
    parse_segment_journal_entry, parse_segment_stem, parse_service_status, AlsaDeviceSelector,
    AnalysisMeta, ClockReanchor, ComponentHealth, ComponentHealthState, DeviceSelector,
    HealthComponent, OutputFormatKind, ParsedSegmentName, RecorderAudioConfig, RecorderConfigDoc,
    RecorderProcessingConfig, RecorderState, RecorderStatus, RecorderStatusReason,
    RecorderStreamConfig, SegmentFileEntry, SegmentFiles, SegmentJournalEntry, ServiceHealth,
    ServiceMeta, ServiceStatusDoc, UsbPortSelector, UsbSerialSelector,
};
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::{Path, PathBuf};

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .parent()
        .unwrap()
        .to_path_buf()
}

fn read_json(path: &Path) -> Value {
    let raw = fs::read_to_string(path).unwrap_or_else(|e| panic!("read {}: {e}", path.display()));
    serde_json::from_str(&raw).unwrap_or_else(|e| panic!("parse {}: {e}", path.display()))
}

fn object_keys(v: &Value) -> BTreeSet<String> {
    v.as_object()
        .expect("expected JSON object")
        .keys()
        .cloned()
        .collect()
}

fn schema_property_keys(schema_obj: &Value) -> BTreeSet<String> {
    object_keys(
        schema_obj
            .get("properties")
            .expect("schema object must have properties"),
    )
}

fn collect_examples(dir: &Path, prefix: &str) -> Vec<PathBuf> {
    let mut paths: Vec<PathBuf> = fs::read_dir(dir)
        .unwrap_or_else(|e| panic!("read_dir {}: {e}", dir.display()))
        .filter_map(|entry| {
            let p = entry.ok()?.path();
            let name = p.file_name()?.to_str()?;
            if name.starts_with(prefix) && name.ends_with(".json") {
                Some(p)
            } else {
                None
            }
        })
        .collect();
    paths.sort();
    assert!(
        !paths.is_empty(),
        "expected at least one {prefix}*.json in {}",
        dir.display()
    );
    paths
}

#[test]
fn schema_property_parity_recorder_config() {
    let schema = read_json(&repo_root().join("contracts/recorder-config/schema.json"));
    let defs = schema["$defs"].as_object().expect("$defs object");

    let expected_defs: BTreeSet<String> = [
        "AlsaDeviceSelector",
        "RecorderAudioConfig",
        "RecorderProcessingConfig",
        "RecorderStreamConfig",
        "UsbPortSelector",
        "UsbSerialSelector",
    ]
    .into_iter()
    .map(String::from)
    .collect();
    let actual_defs: BTreeSet<String> = defs.keys().cloned().collect();
    assert_eq!(
        actual_defs, expected_defs,
        "recorder-config $defs changed; update contracts.rs parity check"
    );

    let full_doc = RecorderConfigDoc {
        contract_version: 1,
        revision: 1,
        instance_id: "0869-0389-00000000CAFE".to_string(),
        profile_slug: "ultramic_384_evo".to_string(),
        workspace_name: "ultramic-384-evo-cafe".to_string(),
        device: DeviceSelector::UsbSerial(UsbSerialSelector {
            usb_vendor_id: "0869".to_string(),
            usb_product_id: "0389".to_string(),
            usb_serial: "00000000CAFE".to_string(),
            alsa_subdevice: 0,
        }),
        audio: RecorderAudioConfig {
            sample_rate_hz: 384000,
            channels: 1,
            sample_format: "S16LE".to_string(),
        },
        processing: RecorderProcessingConfig { gain_db: 0.0 },
        stream: RecorderStreamConfig {
            raw_enabled: true,
            processed_enabled: true,
            segment_duration_s: 10,
        },
        output_format: OutputFormatKind::Flac,
        flac_compression_level: 5,
        heartbeat_interval_s: 10.0,
        ring_buffer_s: 25,
        stall_timeout_s: 10.0,
    };

    assert_eq!(
        object_keys(&serde_json::to_value(&full_doc).unwrap()),
        schema_property_keys(&schema),
        "RecorderConfigDoc properties must match schema.json"
    );
    assert_eq!(
        object_keys(&serde_json::to_value(&full_doc.device).unwrap()),
        schema_property_keys(&defs["UsbSerialSelector"]),
        "UsbSerialSelector properties must match schema.json"
    );
    let usb_port = DeviceSelector::UsbPort(UsbPortSelector {
        usb_vendor_id: "19f7".to_string(),
        usb_product_id: "0003".to_string(),
        usb_bus_path: "1-3.2".to_string(),
        alsa_subdevice: 0,
    });
    assert_eq!(
        object_keys(&serde_json::to_value(&usb_port).unwrap()),
        schema_property_keys(&defs["UsbPortSelector"]),
        "UsbPortSelector properties must match schema.json"
    );
    let alsa = DeviceSelector::Alsa(AlsaDeviceSelector {
        alsa_device: "hw:0,0".to_string(),
    });
    assert_eq!(
        object_keys(&serde_json::to_value(&alsa).unwrap()),
        schema_property_keys(&defs["AlsaDeviceSelector"]),
        "AlsaDeviceSelector properties must match schema.json"
    );
    assert_eq!(
        object_keys(&serde_json::to_value(&full_doc.audio).unwrap()),
        schema_property_keys(&defs["RecorderAudioConfig"]),
        "RecorderAudioConfig properties must match schema.json"
    );
    assert_eq!(
        object_keys(&serde_json::to_value(&full_doc.processing).unwrap()),
        schema_property_keys(&defs["RecorderProcessingConfig"]),
        "RecorderProcessingConfig properties must match schema.json"
    );
    assert_eq!(
        object_keys(&serde_json::to_value(&full_doc.stream).unwrap()),
        schema_property_keys(&defs["RecorderStreamConfig"]),
        "RecorderStreamConfig properties must match schema.json"
    );
}

#[test]
fn schema_property_parity_service_status() {
    let schema = read_json(&repo_root().join("contracts/service-status/schema.json"));
    let defs = schema["$defs"].as_object().expect("$defs object");

    let expected_defs: BTreeSet<String> = [
        "AnalysisMeta",
        "ComponentHealth",
        "ComponentHealthState",
        "HealthComponent",
        "RecorderStatus",
        "ServiceHealth",
        "ServiceMeta",
    ]
    .into_iter()
    .map(String::from)
    .collect();
    let actual_defs: BTreeSet<String> = defs.keys().cloned().collect();
    assert_eq!(
        actual_defs, expected_defs,
        "service-status $defs changed; update contracts.rs parity check"
    );

    let full_component = ComponentHealth {
        healthy: true,
        details: "recording".to_string(),
        required: true,
        state: Some(ComponentHealthState::Running),
    };
    let mut components = BTreeMap::new();
    components.insert(HealthComponent::Recorder, full_component.clone());
    let full_health = ServiceHealth {
        status: "ok".to_string(),
        live: Some(true),
        components,
        extra: BTreeMap::new(),
    };
    let full_analysis = AnalysisMeta {
        backlog_pending: 2,
        total_analyzed: 10,
        total_detections: 4,
        total_errors: 0,
        avg_inference_ms: 120.5,
        total_silent: Some(3),
        total_skipped: Some(1),
        windows_total: Some(50),
        windows_active: Some(7),
    };
    let full_meta = ServiceMeta {
        analysis: Some(full_analysis.clone()),
        extra: BTreeMap::new(),
    };
    let full_recorder = RecorderStatus {
        state: RecorderState::Recording,
        reason: Some(RecorderStatusReason::ConfigRejected),
        detail: Some("detail".to_string()),
        start_count: 1,
        frames_dropped: 0,
        segments_promoted: 10,
        config_revision: Some(2),
        profile_slug: Some("ultramic_384_evo".to_string()),
        clock_synchronized: Some(true),
        last_segment_at: Some("2027-01-01T06:29:50Z".to_string()),
        level_dbfs: Some(-24.5),
    };
    let full_doc = ServiceStatusDoc {
        contract_version: 1,
        service: "recorder".to_string(),
        instance_id: "0869-0389-00000000CAFE".to_string(),
        timestamp: 1798785000.0,
        health: full_health.clone(),
        activity: "recording".to_string(),
        meta: full_meta.clone(),
        interval_s: Some(10.0),
        version: Some("0.13.0+01234567".to_string()),
        recorder: Some(full_recorder.clone()),
    };

    assert_eq!(
        object_keys(&serde_json::to_value(&full_doc).unwrap()),
        schema_property_keys(&schema),
        "ServiceStatusDoc properties must match schema.json"
    );
    assert_eq!(
        object_keys(&serde_json::to_value(&full_health).unwrap()),
        schema_property_keys(&defs["ServiceHealth"]),
        "ServiceHealth properties must match schema.json"
    );
    assert_eq!(
        object_keys(&serde_json::to_value(&full_component).unwrap()),
        schema_property_keys(&defs["ComponentHealth"]),
        "ComponentHealth properties must match schema.json"
    );
    assert_eq!(
        object_keys(&serde_json::to_value(&full_meta).unwrap()),
        schema_property_keys(&defs["ServiceMeta"]),
        "ServiceMeta properties must match schema.json"
    );
    assert_eq!(
        object_keys(&serde_json::to_value(&full_analysis).unwrap()),
        schema_property_keys(&defs["AnalysisMeta"]),
        "AnalysisMeta properties must match schema.json"
    );
    assert_eq!(
        object_keys(&serde_json::to_value(&full_recorder).unwrap()),
        schema_property_keys(&defs["RecorderStatus"]),
        "RecorderStatus properties must match schema.json"
    );

    let schema_components: BTreeSet<String> = defs["HealthComponent"]["enum"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| v.as_str().unwrap().to_string())
        .collect();
    let rust_components: BTreeSet<String> = HealthComponent::ALL
        .iter()
        .map(|c| c.as_str().to_string())
        .collect();
    assert_eq!(rust_components, schema_components);

    let schema_comp_states: BTreeSet<String> = defs["ComponentHealthState"]["enum"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| v.as_str().unwrap().to_string())
        .collect();
    let rust_comp_states: BTreeSet<String> = ComponentHealthState::ALL
        .iter()
        .map(|s| s.as_str().to_string())
        .collect();
    assert_eq!(rust_comp_states, schema_comp_states);

    let schema_states: BTreeSet<String> = defs["RecorderStatus"]["properties"]["state"]["enum"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| v.as_str().unwrap().to_string())
        .collect();
    let rust_states: BTreeSet<String> = [
        RecorderState::Standby,
        RecorderState::Recording,
        RecorderState::Stopped,
    ]
    .iter()
    .map(|s| s.as_str().to_string())
    .collect();
    assert_eq!(rust_states, schema_states);

    let schema_reasons: BTreeSet<String> = defs["RecorderStatus"]["properties"]["reason"]["anyOf"]
        [0]["enum"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| v.as_str().unwrap().to_string())
        .collect();
    let rust_reasons: BTreeSet<String> = RecorderStatusReason::ALL
        .iter()
        .map(|r| r.as_str().to_string())
        .collect();
    assert_eq!(rust_reasons, schema_reasons);
}

#[test]
fn schema_property_parity_segment_journal() {
    let schema = read_json(&repo_root().join("contracts/segment-journal/schema.json"));
    let defs = schema["$defs"].as_object().expect("$defs object");

    let expected_defs: BTreeSet<String> = ["ClockReanchor", "SegmentFileEntry", "SegmentFiles"]
        .into_iter()
        .map(String::from)
        .collect();
    let actual_defs: BTreeSet<String> = defs.keys().cloned().collect();
    assert_eq!(
        actual_defs, expected_defs,
        "segment-journal $defs changed; update contracts.rs parity check"
    );

    let file_entry = SegmentFileEntry {
        name: "2027-01-01T06-30-00Z_10s_1a2b3c4d_00000000.flac".to_string(),
        sample_rate_hz: 384000,
        channels: 1,
        frames: 3840000,
        size_bytes: 123456,
        sha256: "0".repeat(64),
    };
    let files = SegmentFiles {
        raw: file_entry.clone(),
        processed: Some(file_entry.clone()),
    };
    let reanchor = ClockReanchor {
        run_id: "1a2b3c4d".to_string(),
        at_sequence: 3,
        offset_s: 167.876,
    };
    let entry = SegmentJournalEntry {
        v: 1,
        segment: "2027-01-01T06-30-00Z_10s_1a2b3c4d_00000000".to_string(),
        run_id: "1a2b3c4d".to_string(),
        sequence: 0,
        started_at: "2027-01-01T06:30:00Z".to_string(),
        clock_synced: true,
        frames_lost_before: 0,
        files: files.clone(),
        clock_reanchor: Some(reanchor.clone()),
    };

    assert_eq!(
        object_keys(&serde_json::to_value(&entry).unwrap()),
        schema_property_keys(&schema),
        "SegmentJournalEntry properties must match schema.json"
    );
    assert_eq!(
        object_keys(&serde_json::to_value(&reanchor).unwrap()),
        schema_property_keys(&defs["ClockReanchor"]),
        "ClockReanchor properties must match schema.json"
    );
    assert_eq!(
        object_keys(&serde_json::to_value(&files).unwrap()),
        schema_property_keys(&defs["SegmentFiles"]),
        "SegmentFiles properties must match schema.json"
    );
    assert_eq!(
        object_keys(&serde_json::to_value(&file_entry).unwrap()),
        schema_property_keys(&defs["SegmentFileEntry"]),
        "SegmentFileEntry properties must match schema.json"
    );
}

#[test]
fn recorder_config_examples_valid_and_invalid() {
    let dir = repo_root().join("contracts/recorder-config/examples");
    for path in collect_examples(&dir, "valid_") {
        let raw = fs::read_to_string(&path).unwrap();
        let doc = parse_recorder_config(&raw, None)
            .unwrap_or_else(|e| panic!("valid example {} failed: {e}", path.display()));
        // Also verify expected_instance_id matching succeeds and mismatching fails
        parse_recorder_config(&raw, Some(&doc.instance_id)).unwrap();
        assert!(
            parse_recorder_config(&raw, Some("different-instance-id")).is_err(),
            "mismatched instance_id must fail for {}",
            path.display()
        );
    }

    for path in collect_examples(&dir, "invalid_") {
        let raw = fs::read_to_string(&path).unwrap();
        assert!(
            parse_recorder_config(&raw, None).is_err(),
            "invalid example {} was unexpectedly accepted",
            path.display()
        );
    }

    // Higher major contract_version must be rejected
    let valid_raw = fs::read_to_string(dir.join("valid_ultramic_384.json")).unwrap();
    let mut v: Value = serde_json::from_str(&valid_raw).unwrap();
    v["contract_version"] = Value::from(2);
    assert!(parse_recorder_config(&v.to_string(), None).is_err());

    // Unknown field inside device selector (closed union) must be rejected
    let mut v2: Value = serde_json::from_str(&valid_raw).unwrap();
    v2["device"]["unexpected_selector_key"] = Value::from("boom");
    assert!(parse_recorder_config(&v2.to_string(), None).is_err());
}

#[test]
fn service_status_examples_valid_and_invalid() {
    let dir = repo_root().join("contracts/service-status/examples");
    for path in collect_examples(&dir, "valid_") {
        let raw = fs::read_to_string(&path).unwrap();
        parse_service_status(&raw)
            .unwrap_or_else(|e| panic!("valid service-status {} failed: {e}", path.display()));
    }
    for path in collect_examples(&dir, "invalid_") {
        let raw = fs::read_to_string(&path).unwrap();
        assert!(
            parse_service_status(&raw).is_err(),
            "invalid service-status {} was unexpectedly accepted",
            path.display()
        );
    }

    // Higher major contract_version must be rejected
    let valid_raw = fs::read_to_string(dir.join("valid_recorder_recording.json")).unwrap();
    let mut v: Value = serde_json::from_str(&valid_raw).unwrap();
    v["contract_version"] = Value::from(2);
    assert!(parse_service_status(&v.to_string()).is_err());
}

#[test]
fn segment_journal_examples_valid_and_invalid() {
    let dir = repo_root().join("contracts/segment-journal/examples");
    for path in collect_examples(&dir, "valid_") {
        let raw = fs::read_to_string(&path).unwrap();
        parse_segment_journal_entry(&raw)
            .unwrap_or_else(|e| panic!("valid segment-journal {} failed: {e}", path.display()));
    }
    for path in collect_examples(&dir, "invalid_") {
        let raw = fs::read_to_string(&path).unwrap();
        assert!(
            parse_segment_journal_entry(&raw).is_err(),
            "invalid segment-journal {} was unexpectedly accepted",
            path.display()
        );
    }

    // Higher major version `v` must be rejected
    let valid_raw =
        fs::read_to_string(dir.join("valid_dual_stream_flac_first_segment.json")).unwrap();
    let mut v: Value = serde_json::from_str(&valid_raw).unwrap();
    v["v"] = Value::from(2);
    assert!(parse_segment_journal_entry(&v.to_string()).is_err());

    // Cross-field rules on clock_reanchor (v1.1.0)
    let reanchor_raw = fs::read_to_string(dir.join("valid_clock_reanchor.json")).unwrap();
    let parsed_reanchor = parse_segment_journal_entry(&reanchor_raw).unwrap();
    assert_eq!(
        parsed_reanchor.clock_reanchor,
        Some(ClockReanchor {
            run_id: "1a2b3c4d".to_string(),
            at_sequence: 3,
            offset_s: 167.876,
        })
    );

    // Mismatched run_id in clock_reanchor must fail
    let mut bad_run: Value = serde_json::from_str(&reanchor_raw).unwrap();
    bad_run["clock_reanchor"]["run_id"] = Value::from("deadbeef");
    assert!(parse_segment_journal_entry(&bad_run.to_string()).is_err());

    // Mismatched at_sequence in clock_reanchor must fail
    let mut bad_seq: Value = serde_json::from_str(&reanchor_raw).unwrap();
    bad_seq["clock_reanchor"]["at_sequence"] = Value::from(2);
    assert!(parse_segment_journal_entry(&bad_seq.to_string()).is_err());

    // clock_reanchor on an unsynced entry must fail
    let unsynced_raw =
        fs::read_to_string(dir.join("valid_raw_only_wav_unsynced_with_loss.json")).unwrap();
    let mut unsynced_with_reanchor: Value = serde_json::from_str(&unsynced_raw).unwrap();
    unsynced_with_reanchor["clock_reanchor"] = serde_json::json!({
        "run_id": "1a2b3c4d",
        "at_sequence": 42,
        "offset_s": 167.876,
    });
    assert!(parse_segment_journal_entry(&unsynced_with_reanchor.to_string()).is_err());
}

#[test]
fn segment_name_vectors_produce_and_parse_every_row() {
    let vectors = read_json(
        &repo_root().join("contracts/segment-journal/examples/segment_name_vectors.json"),
    );

    for row in vectors["valid"].as_array().unwrap() {
        let name = row["name"].as_str().unwrap();
        let segment = row["segment"].as_str().unwrap();
        let filename = row["filename"].as_str().unwrap();
        let ext = match row["extension"].as_str().unwrap() {
            "flac" => OutputFormatKind::Flac,
            "wav" => OutputFormatKind::Wav,
            other => panic!("unexpected extension {other}"),
        };
        let expected = ParsedSegmentName {
            started_at: row["started_at"].as_str().unwrap().to_string(),
            duration_s: row["duration_s"].as_u64().unwrap(),
            run_id: row["run_id"].as_str().unwrap().to_string(),
            sequence: row["sequence"].as_u64().unwrap(),
            clock_synced: row["clock_synced"].as_bool().unwrap(),
            extension: None,
        };

        let parsed_stem = parse_segment_stem(segment)
            .unwrap_or_else(|e| panic!("valid stem {name} ({segment}) failed: {e}"));
        assert_eq!(parsed_stem, expected, "parsed stem mismatch for {name}");
        assert_eq!(
            format_segment_stem(&parsed_stem).unwrap(),
            segment,
            "formatted stem mismatch for {name}"
        );

        let parsed_file = parse_segment_filename(filename)
            .unwrap_or_else(|e| panic!("valid filename {name} ({filename}) failed: {e}"));
        let mut expected_file = expected.clone();
        expected_file.extension = Some(ext);
        assert_eq!(
            parsed_file, expected_file,
            "parsed filename mismatch for {name}"
        );
        assert_eq!(
            format_segment_filename(&parsed_stem, ext).unwrap(),
            filename,
            "formatted filename mismatch for {name}"
        );
    }

    for row in vectors["invalid"].as_array().unwrap() {
        let name = row["name"].as_str().unwrap();
        let segment = row["segment"].as_str().unwrap();
        let filename = row["filename"].as_str().unwrap();
        assert!(
            parse_segment_stem(segment).is_err(),
            "invalid stem {name} ({segment}) was accepted"
        );
        assert!(
            parse_segment_filename(filename).is_err(),
            "invalid filename {name} ({filename}) was accepted"
        );
    }
}

#[test]
fn d2_timestamp_parsers_reject_multibyte_utf8_at_every_position_without_panicking() {
    use silvasonic_recorder::clock::parse_rfc3339_unix_secs;
    use silvasonic_recorder::contracts::parse_rfc3339_utc_to_unix_ns;

    let mut hostile: Vec<String> = vec!["2027-01-01T06:30:0éZ".to_string()];
    for template in ["2027-01-01T06:30:00Z", "2027-01-01T06:30:00+02:00"] {
        let chars: Vec<char> = template.chars().collect();
        for pos in 0..chars.len() {
            for repl in ['é', '€'] {
                let mut mutated = chars.clone();
                mutated[pos] = repl;
                hostile.push(mutated.into_iter().collect());
            }
        }
    }

    for ts in &hostile {
        assert!(
            parse_rfc3339_utc_to_unix_ns(ts).is_err(),
            "parse_rfc3339_utc_to_unix_ns must return Err for '{ts}'"
        );
        assert!(
            parse_rfc3339_unix_secs(ts).is_none(),
            "parse_rfc3339_unix_secs must return None for '{ts}'"
        );
        let stem = format!("{}_10s_1a2b3c4d_00000000", ts.replace(':', "-"));
        assert!(
            parse_segment_stem(&stem).is_err(),
            "parse_segment_stem must return Err for '{stem}'"
        );
    }
}
