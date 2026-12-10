//! Typed native Recorder status tracker, single-snapshot atomic writer, `start_count`, and `record-stop` (N-6, A-3, A-4).

use crate::clock::{is_clock_synced, now_utc_parts};
use crate::contracts::{
    is_valid_instance_id, parse_service_status, OutputFormatKind, RecorderConfigDoc, RecorderState,
    RecorderStatus, RecorderStatusReason, ServiceStatusDoc,
};
use crate::durable::RescueReport;
use crate::stats::RecordingStats;
use crate::version::effective_version;
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Instant;

static TMP_SEQ: AtomicU64 = AtomicU64::new(0);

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

#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord)]
enum AwaitingKey {
    Ticket(u64),
    Segment { run_id: String, seq: u64 },
}

#[derive(Debug, Clone)]
struct AwaitingEntry {
    workspace: Option<PathBuf>,
    enqueued_at: Instant,
    pending_streams: u32,
}

fn awaiting_entry_matches_workspace(active: Option<&PathBuf>, entry: &AwaitingEntry) -> bool {
    active.is_none() || entry.workspace.is_none() || entry.workspace.as_ref() == active
}

#[derive(Debug, Clone)]
struct StatusInner {
    state: RecorderState,
    reason: Option<RecorderStatusReason>,
    detail: Option<String>,
    active_cfg: Option<ActiveConfigMeta>,

    // Per-process counters (A-3: never reset across in-process re-initialisation).
    frames_dropped: u64,
    ring_fill_pct: f64,
    ring_overruns: u64,
    dropped_gap_markers: u64,
    next_awaiting_ticket: u64,
    awaiting_promotion: BTreeMap<AwaitingKey, AwaitingEntry>,
    failed_syncs: u64,
    rescued_damaged_segments: u64,
    rescued_replaced_frames: u64,
    rescued_replaced_ms: u64,
    last_promoted_at: Option<Instant>,
    last_segment_at: Option<String>,
    level_dbfs: Option<f64>,
    active_workspace: Option<PathBuf>,
}

/// Thread-safe, single-mutex status state guaranteeing every `status.json` comes from one snapshot (A-4).
pub struct StatusTracker {
    instance_id: String,
    start_count: u64,
    started_at: Instant,
    inner: Mutex<StatusInner>,
}

impl StatusTracker {
    pub fn new(instance_id: String, start_count: u64) -> Arc<Self> {
        Arc::new(Self {
            instance_id,
            start_count: start_count.max(1),
            started_at: Instant::now(),
            inner: Mutex::new(StatusInner {
                state: RecorderState::Standby,
                reason: Some(RecorderStatusReason::NoConfig),
                detail: None,
                active_cfg: None,
                frames_dropped: 0,
                ring_fill_pct: 0.0,
                ring_overruns: 0,
                dropped_gap_markers: 0,
                next_awaiting_ticket: 1,
                awaiting_promotion: BTreeMap::new(),
                failed_syncs: 0,
                rescued_damaged_segments: 0,
                rescued_replaced_frames: 0,
                rescued_replaced_ms: 0,
                last_promoted_at: None,
                last_segment_at: None,
                level_dbfs: None,
                active_workspace: None,
            }),
        })
    }

    pub fn instance_id(&self) -> &str {
        &self.instance_id
    }

    pub fn start_count(&self) -> u64 {
        self.start_count
    }

    pub fn set_standby(
        &self,
        reason: RecorderStatusReason,
        detail: Option<String>,
        active_cfg: Option<ActiveConfigMeta>,
    ) {
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.state = RecorderState::Standby;
        g.reason = Some(reason);
        g.detail = detail;
        g.active_cfg = active_cfg;
        g.level_dbfs = None;
    }

    pub fn set_recording(&self, active_cfg: ActiveConfigMeta) {
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.state = RecorderState::Recording;
        g.reason = None;
        g.detail = None;
        g.active_cfg = Some(active_cfg);
    }

    pub fn set_recording_config_rejected(&self, detail: String) -> bool {
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        if g.state == RecorderState::Recording {
            g.reason = Some(RecorderStatusReason::ConfigRejected);
            g.detail = Some(detail);
            true
        } else {
            false
        }
    }

    /// Clear `config_rejected` warning only while still in `Recording(ConfigRejected)`.
    ///
    /// Guarded so a delayed `silva-cfgwatch` thread can never overwrite `Standby` or
    /// `Stopped` back to `Recording` (Finding 5).
    pub fn clear_recording_config_rejected(&self) -> bool {
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        if g.state == RecorderState::Recording
            && g.reason == Some(RecorderStatusReason::ConfigRejected)
        {
            g.reason = None;
            g.detail = None;
            true
        } else {
            false
        }
    }

    pub fn set_stopped(&self, reason: RecorderStatusReason, detail: Option<String>) {
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.state = RecorderState::Stopped;
        g.reason = Some(reason);
        g.detail = detail;
        g.level_dbfs = None;
    }

    pub fn record_segment_promoted(&self, started_at_rfc3339: Option<String>) {
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.last_promoted_at = Some(Instant::now());
        if let Some(ts) = started_at_rfc3339 {
            g.last_segment_at = Some(ts);
        }
    }

    pub fn add_frames_dropped(&self, frames: u64) {
        if frames == 0 {
            return;
        }
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.frames_dropped = g.frames_dropped.saturating_add(frames);
    }

    pub fn set_ring_fill_pct(&self, fill_pct: f32) {
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.ring_fill_pct = (f64::from(fill_pct) * 10.0).round().max(0.0) / 10.0;
    }

    pub fn add_ring_overruns(&self, delta: u64) {
        if delta == 0 {
            return;
        }
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.ring_overruns = g.ring_overruns.saturating_add(delta);
    }

    pub fn add_dropped_gap_markers(&self, delta: u64) {
        if delta == 0 {
            return;
        }
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.dropped_gap_markers = g.dropped_gap_markers.saturating_add(delta);
    }

    pub fn set_ring_metrics(&self, fill_pct: f32, ring_overruns: u64) {
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.ring_fill_pct = (f64::from(fill_pct) * 10.0).round().max(0.0) / 10.0;
        g.ring_overruns = g.ring_overruns.max(ring_overruns);
    }

    pub fn set_dropped_gap_markers(&self, dropped: u64) {
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.dropped_gap_markers = g.dropped_gap_markers.max(dropped);
    }

    pub fn set_active_workspace(&self, workspace: Option<PathBuf>) {
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.active_workspace = workspace;
    }

    pub fn active_workspace(&self) -> Option<PathBuf> {
        let g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.active_workspace.clone()
    }

    /// Record a closed segment handed to a mover and awaiting promotion into `data/` (R9).
    /// Returns a ticket id to pass to [`complete_awaiting_promotion`] once the mover finishes with it.
    pub fn register_awaiting_promotion(&self) -> u64 {
        self.register_awaiting_promotion_at(Instant::now())
    }

    pub fn register_awaiting_promotion_at(&self, enqueued_at: Instant) -> u64 {
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        let ticket = g.next_awaiting_ticket;
        g.next_awaiting_ticket = g.next_awaiting_ticket.wrapping_add(1).max(1);
        g.awaiting_promotion.insert(
            AwaitingKey::Ticket(ticket),
            AwaitingEntry {
                workspace: None,
                enqueued_at,
                pending_streams: 1,
            },
        );
        ticket
    }

    /// Remove a previously registered awaiting-promotion ticket once the mover has promoted
    /// or finished handling that segment (R9).
    pub fn complete_awaiting_promotion(&self, ticket: u64) {
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.awaiting_promotion.remove(&AwaitingKey::Ticket(ticket));
    }

    /// Record one enabled stream of closed segment `(run_id, seq)` handed to a mover (R9 / F7).
    ///
    /// Dual-stream segments (`raw` + `processed`) share a single `(run_id, seq)` entry so
    /// `awaiting_promotion` counts distinct closed segments, not individual files, and keeps
    /// the earliest enqueue instant until every enabled stream of that segment finishes.
    pub fn register_segment_awaiting_promotion(
        &self,
        workspace: Option<PathBuf>,
        run_id: &str,
        seq: u64,
    ) {
        let now = Instant::now();
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        let key = AwaitingKey::Segment {
            run_id: run_id.to_string(),
            seq,
        };
        match g.awaiting_promotion.get_mut(&key) {
            Some(entry) => {
                entry.pending_streams = entry.pending_streams.saturating_add(1);
                if entry.workspace.is_none() {
                    entry.workspace = workspace;
                }
            }
            None => {
                g.awaiting_promotion.insert(
                    key,
                    AwaitingEntry {
                        workspace,
                        enqueued_at: now,
                        pending_streams: 1,
                    },
                );
            }
        }
    }

    /// Mark one enabled stream of closed segment `(run_id, seq)` finished in its mover (R9 / F7).
    pub fn complete_segment_awaiting_promotion(&self, run_id: &str, seq: u64) {
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        let key = AwaitingKey::Segment {
            run_id: run_id.to_string(),
            seq,
        };
        let remove = match g.awaiting_promotion.get_mut(&key) {
            Some(entry) => {
                entry.pending_streams = entry.pending_streams.saturating_sub(1);
                entry.pending_streams == 0
            }
            None => false,
        };
        if remove {
            g.awaiting_promotion.remove(&key);
        }
    }

    /// Clear unscoped awaiting-promotion tickets (e.g. legacy ticket callers).
    pub fn clear_awaiting_promotion(&self) {
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.awaiting_promotion.retain(|_, e| e.workspace.is_some());
    }

    /// Current number of closed segments awaiting promotion into `data/` in the active workspace (R9).
    pub fn awaiting_promotion_count(&self) -> u64 {
        let g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.awaiting_promotion
            .values()
            .filter(|e| awaiting_entry_matches_workspace(g.active_workspace.as_ref(), e))
            .count() as u64
    }

    /// Increment the monotonic count of failed syncs since process start (R5 / R9).
    pub fn inc_failed_syncs(&self) {
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.failed_syncs = g.failed_syncs.saturating_add(1);
    }

    /// Total count of failed syncs since process start (R9).
    pub fn failed_syncs(&self) -> u64 {
        let g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.failed_syncs
    }

    pub fn set_level_dbfs(&self, level_dbfs: Option<f64>) {
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.level_dbfs = level_dbfs.filter(|v| v.is_finite());
    }

    pub fn record_rescue_report(&self, report: &RescueReport) {
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.rescued_damaged_segments = g
            .rescued_damaged_segments
            .saturating_add(report.rescued_damaged_segments);
        g.rescued_replaced_frames = g
            .rescued_replaced_frames
            .saturating_add(report.rescued_replaced_frames);
        g.rescued_replaced_ms = g
            .rescued_replaced_ms
            .saturating_add(report.rescued_replaced_ms);
    }

    pub fn heartbeat_interval_s(&self) -> f64 {
        let g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.active_cfg
            .as_ref()
            .map(|c| c.heartbeat_interval_s)
            .unwrap_or(10.0)
    }

    /// Snapshot all state atomically under one mutex and build a contract-valid `ServiceStatusDoc`.
    pub fn build_status_doc(
        &self,
        stats: &RecordingStats,
        resources: Value,
        now_unix_s: f64,
        clock_synced: bool,
        version_override: Option<&str>,
    ) -> ServiceStatusDoc {
        self.build_status_doc_internal(
            stats,
            resources,
            now_unix_s,
            clock_synced,
            version_override,
            None,
            None,
        )
    }

    #[allow(clippy::too_many_arguments)]
    fn build_status_doc_internal(
        &self,
        stats: &RecordingStats,
        resources: Value,
        now_unix_s: f64,
        clock_synced: bool,
        version_override: Option<&str>,
        uptime_override_s: Option<f64>,
        last_promoted_age_override_s: Option<Option<f64>>,
    ) -> ServiceStatusDoc {
        // Capture the entire mutable status state, RecordingStats counters, and observation
        // instant atomically in one critical section (strict lock order: StatusTracker.inner ->
        // RecordingStats.inner, A-4 / R1 G-1).
        let (snap, stats_snap, snap_now) = {
            let g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            let ss = stats.snapshot();
            (g.clone(), ss, Instant::now())
        };

        let uptime_s = uptime_override_s.unwrap_or_else(|| {
            (snap_now
                .saturating_duration_since(self.started_at)
                .as_secs_f64()
                * 10.0)
                .round()
                / 10.0
        });
        let last_promoted_age_s = last_promoted_age_override_s.unwrap_or_else(|| {
            snap.last_promoted_at.map(|t| {
                (snap_now.saturating_duration_since(t).as_secs_f64() * 10.0).round() / 10.0
            })
        });
        let awaiting_promotion = snap
            .awaiting_promotion
            .values()
            .filter(|e| awaiting_entry_matches_workspace(snap.active_workspace.as_ref(), e))
            .count() as u64;
        let oldest_awaiting_promotion_s = snap
            .awaiting_promotion
            .values()
            .filter(|e| awaiting_entry_matches_workspace(snap.active_workspace.as_ref(), e))
            .map(|e| e.enqueued_at)
            .min()
            .map(|t| (snap_now.saturating_duration_since(t).as_secs_f64() * 10.0).round() / 10.0);

        let segments_promoted = stats_snap.total_promoted;
        let overruns = stats_snap.total_overruns;
        let not_durable = stats_snap.total_not_durable;
        let short_segments = stats_snap.short_segments_json;

        let (healthy, live, component_details) = match snap.state {
            RecorderState::Recording => {
                let details = match snap.reason {
                    Some(RecorderStatusReason::ConfigRejected) => {
                        let rev = snap.active_cfg.as_ref().map(|c| c.revision).unwrap_or(0);
                        format!("recording on revision {rev}; rejected updated config")
                    }
                    _ => "recording".to_string(),
                };
                (true, true, details)
            }
            RecorderState::Standby => {
                let reason = snap.reason.unwrap_or(RecorderStatusReason::NoConfig);
                let is_ok = reason == RecorderStatusReason::NoConfig;
                (is_ok, true, format!("standby: {}", reason.as_str()))
            }
            RecorderState::Stopped => {
                let reason = snap.reason.unwrap_or(RecorderStatusReason::Signal);
                let is_ok = reason == RecorderStatusReason::Signal;
                (is_ok, false, format!("stopped: {}", reason.as_str()))
            }
        };

        let mut health = BTreeMap::new();
        health.insert(
            "status".to_string(),
            json!(if healthy { "ok" } else { "error" }),
        );
        health.insert("live".to_string(), json!(live));
        health.insert(
            "components".to_string(),
            json!({
                "recorder": {
                    "healthy": healthy,
                    "details": component_details,
                    "required": true,
                }
            }),
        );

        let mut recording_meta = Map::new();
        recording_meta.insert("engine".to_string(), json!("rust"));
        recording_meta.insert(
            "active".to_string(),
            json!(snap.state == RecorderState::Recording),
        );
        recording_meta.insert("segments_promoted".to_string(), json!(segments_promoted));
        recording_meta.insert("total_promoted".to_string(), json!(segments_promoted));
        recording_meta.insert("clock_synchronized".to_string(), json!(clock_synced));
        recording_meta.insert("overruns".to_string(), json!(overruns));
        recording_meta.insert("ring_overruns".to_string(), json!(snap.ring_overruns));
        recording_meta.insert("ring_fill_pct".to_string(), json!(snap.ring_fill_pct));
        recording_meta.insert("short_segments".to_string(), short_segments);
        recording_meta.insert("not_durable_promotions".to_string(), json!(not_durable));
        recording_meta.insert("awaiting_promotion".to_string(), json!(awaiting_promotion));
        recording_meta.insert(
            "oldest_awaiting_promotion_s".to_string(),
            json!(oldest_awaiting_promotion_s),
        );
        recording_meta.insert("failed_syncs".to_string(), json!(snap.failed_syncs));
        recording_meta.insert(
            "rescued_damaged_segments".to_string(),
            json!(snap.rescued_damaged_segments),
        );
        recording_meta.insert(
            "rescued_replaced_frames".to_string(),
            json!(snap.rescued_replaced_frames),
        );
        let rescued_replaced_s =
            ((snap.rescued_replaced_ms as f64 / 1000.0) * 1000.0).round() / 1000.0;
        recording_meta.insert("rescued_replaced_s".to_string(), json!(rescued_replaced_s));
        recording_meta.insert(
            "dropped_gap_markers".to_string(),
            json!(snap.dropped_gap_markers),
        );
        recording_meta.insert(
            "last_promoted_age_s".to_string(),
            json!(last_promoted_age_s),
        );

        if let Some(cfg) = &snap.active_cfg {
            recording_meta.insert("format".to_string(), json!(cfg.output_format.as_str()));
            recording_meta.insert("device".to_string(), json!(cfg.device));
            recording_meta.insert("sample_rate_hz".to_string(), json!(cfg.sample_rate_hz));
            recording_meta.insert("channels".to_string(), json!(cfg.channels));
            recording_meta.insert("sample_format".to_string(), json!(cfg.sample_format));
            recording_meta.insert(
                "segment_duration_s".to_string(),
                json!(cfg.segment_duration_s),
            );
            recording_meta.insert("raw_enabled".to_string(), json!(cfg.raw_enabled));
            recording_meta.insert(
                "processed_enabled".to_string(),
                json!(cfg.processed_enabled),
            );
        }

        let mut meta = BTreeMap::new();
        meta.insert("uptime_s".to_string(), json!(uptime_s));
        meta.insert("resources".to_string(), resources);
        meta.insert("recording".to_string(), Value::Object(recording_meta));

        let interval_s = snap
            .active_cfg
            .as_ref()
            .map(|c| c.heartbeat_interval_s)
            .unwrap_or(10.0);
        let version = version_override.unwrap_or(effective_version()).to_string();

        let recorder = RecorderStatus {
            state: snap.state,
            reason: snap.reason,
            detail: snap.detail,
            start_count: self.start_count,
            frames_dropped: snap.frames_dropped,
            segments_promoted,
            config_revision: snap.active_cfg.as_ref().map(|c| c.revision),
            profile_slug: snap.active_cfg.as_ref().map(|c| c.profile_slug.clone()),
            clock_synchronized: Some(clock_synced),
            last_segment_at: snap.last_segment_at,
            level_dbfs: snap.level_dbfs,
        };

        ServiceStatusDoc {
            contract_version: 1,
            service: "recorder".to_string(),
            instance_id: self.instance_id.clone(),
            timestamp: now_unix_s,
            health,
            activity: snap.state.as_str().to_string(),
            meta,
            interval_s: Some(interval_s),
            version: Some(version),
            recorder: Some(recorder),
        }
    }
}

fn ensure_instance_runtime_dir(
    runtime_path: &Path,
    instance_id: &str,
) -> Result<std::path::PathBuf, String> {
    if !is_valid_instance_id(instance_id) {
        return Err(format!("invalid instance_id '{instance_id}'"));
    }
    if !runtime_path.is_dir() {
        return Err(format!(
            "runtime root {} does not exist (refusing to create it)",
            runtime_path.display()
        ));
    }
    let dir = runtime_path.join(instance_id);
    if !dir.is_dir() {
        fs::create_dir(&dir)
            .map_err(|e| format!("create instance runtime dir {}: {e}", dir.display()))?;
    }
    Ok(dir)
}

fn atomic_write_bytes(dir: &Path, final_name: &str, bytes: &[u8]) -> Result<(), String> {
    let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
    let tmp = dir.join(format!(".{final_name}.{}.{seq}.tmp", std::process::id()));
    let final_path = dir.join(final_name);
    if let Err(e) = fs::write(&tmp, bytes) {
        let _ = fs::remove_file(&tmp);
        return Err(format!("write temp {}: {e}", tmp.display()));
    }
    if let Err(e) = fs::rename(&tmp, &final_path) {
        let _ = fs::remove_file(&tmp);
        return Err(format!(
            "rename {} -> {}: {e}",
            tmp.display(),
            final_path.display()
        ));
    }
    Ok(())
}

/// Read `<runtime_path>/<instance_id>/start_count`, returning `0` if absent or unreadable.
pub fn read_start_count(runtime_path: &Path, instance_id: &str) -> u64 {
    if !is_valid_instance_id(instance_id) {
        return 0;
    }
    let path = runtime_path.join(instance_id).join("start_count");
    fs::read_to_string(&path)
        .ok()
        .and_then(|s| s.trim().parse::<u64>().ok())
        .unwrap_or(0)
}

/// Increment and atomically persist `<runtime_path>/<instance_id>/start_count`.
///
/// Never creates `runtime_path` itself; creates `<runtime_path>/<instance_id>/` inside it.
pub fn bump_start_count(runtime_path: &Path, instance_id: &str) -> Result<u64, String> {
    let dir = ensure_instance_runtime_dir(runtime_path, instance_id)?;
    let prev = read_start_count(runtime_path, instance_id);
    let next = prev.saturating_add(1);
    atomic_write_bytes(&dir, "start_count", format!("{next}\n").as_bytes())?;
    Ok(next)
}

/// Read `<runtime_path>/<instance_id>/invocation_id`, returning `None` if absent or empty.
pub fn read_invocation_id(runtime_path: &Path, instance_id: &str) -> Option<String> {
    if !is_valid_instance_id(instance_id) {
        return None;
    }
    let path = runtime_path.join(instance_id).join("invocation_id");
    fs::read_to_string(&path)
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
}

/// Atomically persist the current systemd `INVOCATION_ID` for `<instance_id>`.
pub fn write_invocation_id(
    runtime_path: &Path,
    instance_id: &str,
    invocation_id: &str,
) -> Result<(), String> {
    let trimmed = invocation_id.trim();
    if trimmed.is_empty() {
        return Ok(());
    }
    let dir = ensure_instance_runtime_dir(runtime_path, instance_id)?;
    atomic_write_bytes(&dir, "invocation_id", format!("{trimmed}\n").as_bytes())
}

/// Atomically write `<runtime_path>/<instance_id>/status.json` from a typed `ServiceStatusDoc`.
pub fn write_status_doc(runtime_path: &Path, doc: &ServiceStatusDoc) -> Result<(), String> {
    let dir = ensure_instance_runtime_dir(runtime_path, &doc.instance_id)?;
    let bytes = serde_json::to_vec(doc).map_err(|e| format!("serialize ServiceStatusDoc: {e}"))?;
    atomic_write_bytes(&dir, "status.json", &bytes)
}

/// Map systemd `ExecStopPost=` variables (`SERVICE_RESULT`, `EXIT_CODE`, `EXIT_STATUS`)
/// to a closed-vocabulary `RecorderStatusReason` and human-readable detail.
pub fn map_systemd_stop_reason(
    service_result: &str,
    exit_code: &str,
    exit_status: &str,
) -> (RecorderStatusReason, String) {
    let sr = service_result.trim();
    let ec = exit_code.trim();
    let es = exit_status.trim();

    let reason = match sr {
        "watchdog" | "timeout" => RecorderStatusReason::Stall,
        "oom-kill" | "core-dump" => RecorderStatusReason::Crashed,
        "signal" => match es {
            "TERM" | "INT" | "15" | "2" => RecorderStatusReason::Signal,
            _ => RecorderStatusReason::Crashed,
        },
        "success" => RecorderStatusReason::Signal,
        "exit-code" => match es {
            "10" => RecorderStatusReason::Stall,
            "11" => RecorderStatusReason::CaptureFailed,
            _ => RecorderStatusReason::Crashed,
        },
        _ => RecorderStatusReason::Crashed,
    };

    let detail = format!(
        "ExecStopPost: SERVICE_RESULT={} EXIT_CODE={} EXIT_STATUS={}",
        if sr.is_empty() { "unknown" } else { sr },
        if ec.is_empty() { "unknown" } else { ec },
        if es.is_empty() { "unknown" } else { es },
    );
    (reason, detail)
}

/// `ExecStopPost=` subcommand implementation (`silvasonic-recorder record-stop --instance <id>`).
///
/// Convenience wrapper without an explicit systemd `INVOCATION_ID`.
pub fn record_stop(
    runtime_path: &Path,
    instance_id: &str,
    service_result: &str,
    exit_code: &str,
    exit_status: &str,
    version_override: Option<&str>,
) -> Result<bool, String> {
    record_stop_with_invocation(
        runtime_path,
        instance_id,
        service_result,
        exit_code,
        exit_status,
        None,
        version_override,
    )
}

/// `ExecStopPost=` subcommand implementation with optional systemd `INVOCATION_ID` correlation.
///
/// Writes a `state: stopped` status document if the process did not already record `stopped`
/// for the current start. Also detects early startup crashes that died before `bump_start_count`
/// (first boot `start_count == 0`, distinct `INVOCATION_ID`, or a non-clean failure following a
/// prior clean `stopped(signal)`), bumping `start_count` so the failure is never masked.
pub fn record_stop_with_invocation(
    runtime_path: &Path,
    instance_id: &str,
    service_result: &str,
    exit_code: &str,
    exit_status: &str,
    invocation_id: Option<&str>,
    version_override: Option<&str>,
) -> Result<bool, String> {
    let dir = ensure_instance_runtime_dir(runtime_path, instance_id)?;
    let raw_sc = read_start_count(runtime_path, instance_id);
    let recorded_inv = read_invocation_id(runtime_path, instance_id);
    let current_inv = invocation_id.map(str::trim).filter(|s| !s.is_empty());

    let status_path = dir.join("status.json");
    let existing = fs::read_to_string(&status_path)
        .ok()
        .and_then(|raw| parse_service_status(&raw).ok());

    let (reason, detail) = map_systemd_stop_reason(service_result, exit_code, exit_status);

    let mut new_unrecorded_start = false;
    let start_count = if raw_sc == 0 {
        // First boot died before `run` reached `bump_start_count`: persist 1 so next start gets 2.
        new_unrecorded_start = true;
        bump_start_count(runtime_path, instance_id)?
    } else if let Some(inv) = current_inv {
        if recorded_inv.as_deref() != Some(inv) {
            // Distinct systemd invocation died before reaching `bump_start_count` / `write_invocation_id`.
            new_unrecorded_start = true;
            bump_start_count(runtime_path, instance_id)?
        } else {
            raw_sc
        }
    } else {
        // No INVOCATION_ID (e.g. manual invocation): a non-signal crash arriving after a prior
        // clean `stopped(signal)` at the same start_count indicates a new start crashed early.
        let crash_after_clean_stop = existing
            .as_ref()
            .and_then(|p| p.recorder.as_ref())
            .is_some_and(|r| {
                r.state == RecorderState::Stopped
                    && r.start_count == raw_sc
                    && r.reason == Some(RecorderStatusReason::Signal)
                    && reason != RecorderStatusReason::Signal
            });
        if crash_after_clean_stop {
            new_unrecorded_start = true;
            bump_start_count(runtime_path, instance_id)?
        } else {
            raw_sc
        }
    };

    if !new_unrecorded_start {
        if let Some(ref prev) = existing {
            if let Some(ref rec) = prev.recorder {
                if rec.state == RecorderState::Stopped && rec.start_count == start_count {
                    return Ok(false);
                }
            }
        }
    }

    if let Some(inv) = current_inv {
        let _ = write_invocation_id(runtime_path, instance_id, inv);
    }

    let (secs, micros) = now_utc_parts();
    let now_unix_s = (secs as f64) + (f64::from(micros) / 1_000_000.0);
    let clock_synced = is_clock_synced();

    // Preserve last known counters & config correlation ONLY when existing status was for the same start.
    let same_start_rec = if new_unrecorded_start {
        None
    } else {
        existing
            .as_ref()
            .and_then(|p| p.recorder.as_ref())
            .filter(|r| r.start_count == start_count)
    };
    let same_start_meta_rec = if new_unrecorded_start {
        None
    } else {
        existing
            .as_ref()
            .filter(|p| {
                p.recorder
                    .as_ref()
                    .is_some_and(|r| r.start_count == start_count)
            })
            .and_then(|p| p.meta.get("recording"))
            .and_then(|v| v.as_object())
            .cloned()
    };

    let mut recording_meta = same_start_meta_rec.unwrap_or_default();
    recording_meta.insert("engine".to_string(), json!("rust"));
    recording_meta.insert("active".to_string(), json!(false));
    recording_meta.insert("clock_synchronized".to_string(), json!(clock_synced));
    recording_meta.retain(|k, _| !k.starts_with("watchdog_") && k != "oom_score_adj");

    let healthy = reason == RecorderStatusReason::Signal;
    let mut health = BTreeMap::new();
    health.insert(
        "status".to_string(),
        json!(if healthy { "ok" } else { "error" }),
    );
    health.insert("live".to_string(), json!(false));
    health.insert(
        "components".to_string(),
        json!({
            "recorder": {
                "healthy": healthy,
                "details": format!("stopped: {}", reason.as_str()),
                "required": true,
            }
        }),
    );

    let mut meta = BTreeMap::new();
    meta.insert(
        "resources".to_string(),
        json!({
            "cpu_percent": 0.0,
            "memory_mb": 0.0,
            "num_threads": 0,
        }),
    );
    meta.insert("recording".to_string(), Value::Object(recording_meta));

    let doc = ServiceStatusDoc {
        contract_version: 1,
        service: "recorder".to_string(),
        instance_id: instance_id.to_string(),
        timestamp: now_unix_s,
        health,
        activity: RecorderState::Stopped.as_str().to_string(),
        meta,
        interval_s: existing.as_ref().and_then(|p| p.interval_s).or(Some(10.0)),
        version: Some(version_override.unwrap_or(effective_version()).to_string()),
        recorder: Some(RecorderStatus {
            state: RecorderState::Stopped,
            reason: Some(reason),
            detail: Some(detail),
            start_count,
            frames_dropped: same_start_rec.map(|r| r.frames_dropped).unwrap_or(0),
            segments_promoted: same_start_rec.map(|r| r.segments_promoted).unwrap_or(0),
            config_revision: same_start_rec.and_then(|r| r.config_revision),
            profile_slug: same_start_rec.and_then(|r| r.profile_slug.clone()),
            clock_synchronized: Some(clock_synced),
            last_segment_at: same_start_rec.and_then(|r| r.last_segment_at.clone()),
            level_dbfs: None,
        }),
    };

    write_status_doc(runtime_path, &doc)?;
    Ok(true)
}

/// Construct the three deterministic R4 golden status documents emitted by the Rust Recorder.
///
/// Uses canonical release version `"0.13.0+01234567"` matching `contracts/release-manifest/examples/valid_aarch64_release.json`
/// so `tests/unit/test_contracts.py` validates every `valid_recorder_*.json` example uniformly.
pub fn build_golden_status_docs() -> [(String, ServiceStatusDoc); 3] {
    const GOLDEN_VERSION: &str = "0.13.0+01234567";
    let instance_id = "0869-0389-00000000CAFE".to_string();
    let active_cfg = ActiveConfigMeta {
        revision: 3,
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
    };

    // 1. Recording golden
    let t_rec = StatusTracker::new(instance_id.clone(), 1);
    let s_rec = RecordingStats::new(0.0, 3600.0);
    s_rec.record_promotion("raw", "seg0.flac", 3_921_024, 0.012, true);
    s_rec.record_promotion("processed", "seg0.flac", 412_000, 0.006, true);
    t_rec.set_recording(active_cfg.clone());
    t_rec.record_segment_promoted(Some("2027-01-01T06:29:50Z".to_string()));
    t_rec.set_ring_metrics(4.2, 0);
    t_rec.set_level_dbfs(Some(-24.5));
    let doc_rec = t_rec.build_status_doc_internal(
        &s_rec,
        json!({
            "cpu_percent": 3.4,
            "memory_mb": 28.5,
            "num_threads": 4
        }),
        1_798_785_000.125,
        true,
        Some(GOLDEN_VERSION),
        Some(120.5),
        Some(Some(2.0)),
    );

    // 2. Standby golden (device_missing after one restart, operator-resolvable standby)
    let t_standby = StatusTracker::new(instance_id.clone(), 2);
    let s_standby = RecordingStats::new(0.0, 3600.0);
    t_standby.set_standby(
        RecorderStatusReason::DeviceMissing,
        Some("USB serial device 0869:0389 serial '00000000CAFE' not found".to_string()),
        Some(active_cfg.clone()),
    );
    let doc_standby = t_standby.build_status_doc_internal(
        &s_standby,
        json!({
            "cpu_percent": 0.1,
            "memory_mb": 8.4,
            "num_threads": 2
        }),
        1_798_785_010.0,
        true,
        Some(GOLDEN_VERSION),
        Some(15.0),
        Some(None),
    );

    // 3. Stopped golden (stall after recording)
    let t_stopped = StatusTracker::new(instance_id, 3);
    let s_stopped = RecordingStats::new(0.0, 3600.0);
    s_stopped.record_promotion("raw", "seg0.flac", 3_921_024, 0.011, true);
    s_stopped.record_promotion("processed", "seg0.flac", 412_000, 0.005, true);
    s_stopped.record_overrun(1);
    s_stopped.record_short("raw", 0.25);
    t_stopped.set_recording(active_cfg);
    t_stopped.record_segment_promoted(Some("2027-01-01T06:31:50Z".to_string()));
    t_stopped.add_frames_dropped(96_000);
    t_stopped.set_stopped(
        RecorderStatusReason::Stall,
        Some("no audio frames received for 10.0s".to_string()),
    );
    let doc_stopped = t_stopped.build_status_doc_internal(
        &s_stopped,
        json!({
            "cpu_percent": 0.0,
            "memory_mb": 26.2,
            "num_threads": 2
        }),
        1_798_785_120.0,
        false,
        Some(GOLDEN_VERSION),
        Some(300.0),
        Some(Some(10.0)),
    );

    [
        ("valid_recorder_rust_recording.json".to_string(), doc_rec),
        ("valid_recorder_rust_standby.json".to_string(), doc_standby),
        ("valid_recorder_rust_stopped.json".to_string(), doc_stopped),
    ]
}
