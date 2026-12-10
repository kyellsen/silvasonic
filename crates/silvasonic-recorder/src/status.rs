//! Typed native Recorder status tracker, single-snapshot atomic writer, `start_count`, and `record-stop` (N-6, A-3, A-4).

use crate::contracts::{
    OutputFormatKind, RecorderConfigDoc, RecorderState, RecorderStatusReason, ServiceStatusDoc,
};
use crate::durable::RescueReport;
use crate::stats::RecordingStats;
use serde_json::Value;
use std::path::Path;
use std::sync::Arc;

/// Configuration summary reflected in `meta.recording` while a config is active.
#[derive(Debug, Clone)]
pub struct ActiveConfigMeta {
    pub revision: u64,
    pub profile_slug: String,
    pub device: String,
    pub sample_rate_hz: u32,
    pub channels: u32,
    pub sample_format: String,
    pub segment_duration_s: u64,
    pub raw_enabled: bool,
    pub processed_enabled: bool,
    pub output_format: OutputFormatKind,
    pub heartbeat_interval_s: f64,
}

impl ActiveConfigMeta {
    pub fn from_config_doc(doc: &RecorderConfigDoc, resolved_device: String) -> Self {
        Self {
            revision: doc.revision,
            profile_slug: doc.profile_slug.clone(),
            device: resolved_device,
            sample_rate_hz: doc.audio.sample_rate_hz,
            channels: doc.audio.channels,
            sample_format: doc.audio.sample_format.clone(),
            segment_duration_s: doc.stream.segment_duration_s,
            raw_enabled: doc.stream.raw_enabled,
            processed_enabled: doc.stream.processed_enabled,
            output_format: doc.output_format,
            heartbeat_interval_s: doc.heartbeat_interval_s,
        }
    }
}

/// Thread-safe, single-mutex status state guaranteeing every `status.json` comes from one snapshot (A-4).
pub struct StatusTracker {
    _private: (),
}

impl StatusTracker {
    pub fn new(_instance_id: String, _start_count: u64) -> Arc<Self> {
        Arc::new(Self { _private: () })
    }

    pub fn start_count(&self) -> u64 {
        0
    }

    pub fn set_standby(
        &self,
        _reason: RecorderStatusReason,
        _detail: Option<String>,
        _active_cfg: Option<ActiveConfigMeta>,
    ) {
    }

    pub fn set_recording(&self, _active_cfg: ActiveConfigMeta) {}

    pub fn set_recording_config_rejected(&self, _detail: String) {}

    pub fn set_stopped(&self, _reason: RecorderStatusReason, _detail: Option<String>) {}

    pub fn record_segment_promoted(&self, _started_at_rfc3339: Option<String>) {}

    pub fn add_frames_dropped(&self, _frames: u64) {}

    pub fn set_ring_metrics(&self, _fill_pct: f32, _ring_overruns: u64) {}

    pub fn set_dropped_gap_markers(&self, _dropped: u64) {}

    pub fn set_pending_sync_files(&self, _count: u64) {}

    pub fn inc_pending_sync_files(&self) {}

    pub fn dec_pending_sync_files(&self) {}

    pub fn set_level_dbfs(&self, _level_dbfs: Option<f64>) {}

    pub fn record_rescue_report(&self, _report: &RescueReport) {}

    pub fn build_status_doc(
        &self,
        _stats: &RecordingStats,
        _resources: Value,
        _now_unix_s: f64,
        _clock_synced: bool,
        _version_override: Option<&str>,
    ) -> ServiceStatusDoc {
        panic!("not implemented")
    }
}

pub fn read_start_count(_runtime_path: &Path, _instance_id: &str) -> u64 {
    0
}

pub fn bump_start_count(_runtime_path: &Path, _instance_id: &str) -> Result<u64, String> {
    Err("not implemented".to_string())
}

pub fn write_status_doc(_runtime_path: &Path, _doc: &ServiceStatusDoc) -> Result<(), String> {
    Err("not implemented".to_string())
}

pub fn map_systemd_stop_reason(
    _service_result: &str,
    _exit_code: &str,
    _exit_status: &str,
) -> (RecorderStatusReason, String) {
    (RecorderStatusReason::Crashed, "not implemented".to_string())
}

pub fn record_stop(
    _runtime_path: &Path,
    _instance_id: &str,
    _service_result: &str,
    _exit_code: &str,
    _exit_status: &str,
    _version_override: Option<&str>,
) -> Result<bool, String> {
    Err("not implemented".to_string())
}

pub fn build_golden_status_docs() -> [(String, ServiceStatusDoc); 3] {
    panic!("not implemented")
}

#[allow(dead_code)]
fn _keep_state_import(_: RecorderState) {}
