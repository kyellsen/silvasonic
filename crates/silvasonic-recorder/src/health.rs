//! Health HTTP server (`/healthy`), ADR-0041 atomic `status.json`, best-effort
//! Redis RESP2 heartbeat publisher (ADR-0019), `/proc` resource telemetry, and
//! systemd `sd_notify`.

use std::env;
use std::fs;
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream, ToSocketAddrs};
use std::os::unix::io::AsRawFd;
use std::os::unix::net::UnixDatagram;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use serde_json::{json, Map, Value};

use crate::clock::{is_clock_synced, now_utc_parts};
use crate::config::{OutputFormat, RecorderConfig, STALL_LATENCY_MARGIN_S};
use crate::durable::{count_pending_sync_markers, RescueReport};
use crate::logging;
use crate::stats::RecordingStats;

/// Redis key prefix matching `packages/core/src/silvasonic/core/heartbeat.py`
/// and `services/controller/src/silvasonic/controller/reconciler.py`.
pub const REDIS_STATUS_KEY_PREFIX: &str = "silvasonic:status:";

/// Redis Pub/Sub channel matching `HeartbeatPublisher` (`ADR-0017`, `ADR-0019`).
pub const REDIS_STATUS_CHANNEL: &str = "silvasonic:status";

/// Minimum Redis heartbeat TTL in seconds (`HEARTBEAT_TTL_MIN_S` in `core.schemas.status`).
pub const HEARTBEAT_TTL_MIN_S: u32 = 30;

/// Multiplier applied to `interval_s` for heartbeat TTL (`HEARTBEAT_TTL_MULTIPLIER`).
pub const HEARTBEAT_TTL_MULTIPLIER: f64 = 3.0;

/// Read effective Linux `oom_score_adj` from `/proc/self/oom_score_adj` (ADR-0020).
pub fn read_oom_score_adj() -> Option<i32> {
    fs::read_to_string("/proc/self/oom_score_adj")
        .ok()?
        .trim()
        .parse::<i32>()
        .ok()
}

/// Static recording metadata mirrored into every heartbeat's `meta.recording`.
#[derive(Debug, Clone)]
struct RecorderMetaConfig {
    device: String,
    sample_rate_hz: u32,
    channels: u32,
    sample_format: &'static str,
    segment_duration_s: u32,
    raw_enabled: bool,
    processed_enabled: bool,
    watchdog_max_restarts: u32,
    format: OutputFormat,
    workspace: Option<PathBuf>,
}

impl Default for RecorderMetaConfig {
    fn default() -> Self {
        Self {
            device: "hw:1,0".to_string(),
            sample_rate_hz: 48_000,
            channels: 1,
            sample_format: "S16LE",
            segment_duration_s: 10,
            raw_enabled: true,
            processed_enabled: true,
            watchdog_max_restarts: 5,
            format: OutputFormat::Flac,
            workspace: None,
        }
    }
}

struct PipelineState {
    live: bool,
    healthy: bool,
    active: bool,
    details: String,
    pipeline_started_ms: u64,
    last_promoted_ms: u64,
    last_raw_promoted_ms: u64,
    last_processed_promoted_ms: u64,
    promotion_stale_limit_ms: u64,
}

/// Shared health and telemetry state updated by the pipeline and read by
/// `/healthy` and the heartbeat writer.
pub struct HealthState {
    started_at: Instant,
    pipeline: Mutex<PipelineState>,
    ring_fill_x10: AtomicU64,
    ring_overruns: AtomicU64,
    dropped_gap_markers: AtomicU64,
    watchdog_restarts: AtomicU32,
    watchdog_giving_up: AtomicBool,
    watchdog_last_failure: Mutex<Option<String>>,
    rescued_damaged_segments: AtomicU64,
    rescued_replaced_frames: AtomicU64,
    rescued_replaced_ms: AtomicU64,
    meta_cfg: RecorderMetaConfig,
}

const NO_TIMESTAMP_MS: u64 = u64::MAX;

impl HealthState {
    pub fn new(format: OutputFormat) -> Arc<Self> {
        let meta_cfg = RecorderMetaConfig {
            format,
            ..RecorderMetaConfig::default()
        };
        Self::with_meta(meta_cfg)
    }

    pub fn new_from_config(cfg: &RecorderConfig) -> Arc<Self> {
        Self::with_meta(RecorderMetaConfig {
            device: cfg.device.clone(),
            sample_rate_hz: cfg.sample_rate_hz,
            channels: cfg.output_channels,
            sample_format: cfg.sample_format.as_str(),
            segment_duration_s: cfg.segment_duration_s,
            raw_enabled: cfg.raw_enabled,
            processed_enabled: cfg.processed_enabled,
            watchdog_max_restarts: cfg.watchdog_max_restarts,
            format: cfg.output_format,
            workspace: Some(cfg.workspace.clone()),
        })
    }

    fn with_meta(meta_cfg: RecorderMetaConfig) -> Arc<Self> {
        let stale_limit_ms = ((f64::from(meta_cfg.segment_duration_s) + STALL_LATENCY_MARGIN_S)
            * 1000.0)
            .round() as u64;
        Arc::new(Self {
            started_at: Instant::now(),
            pipeline: Mutex::new(PipelineState {
                live: true,
                healthy: false,
                active: false,
                details: "starting".to_string(),
                pipeline_started_ms: NO_TIMESTAMP_MS,
                last_promoted_ms: NO_TIMESTAMP_MS,
                last_raw_promoted_ms: NO_TIMESTAMP_MS,
                last_processed_promoted_ms: NO_TIMESTAMP_MS,
                promotion_stale_limit_ms: stale_limit_ms,
            }),
            ring_fill_x10: AtomicU64::new(0),
            ring_overruns: AtomicU64::new(0),
            dropped_gap_markers: AtomicU64::new(0),
            watchdog_restarts: AtomicU32::new(0),
            watchdog_giving_up: AtomicBool::new(false),
            watchdog_last_failure: Mutex::new(None),
            rescued_damaged_segments: AtomicU64::new(0),
            rescued_replaced_frames: AtomicU64::new(0),
            rescued_replaced_ms: AtomicU64::new(0),
            meta_cfg,
        })
    }

    fn elapsed_ms(&self) -> u64 {
        self.started_at.elapsed().as_millis() as u64
    }

    pub fn set_pipeline_status(&self, healthy: bool, details: &str) {
        let now = self.elapsed_ms();
        let mut g = self.pipeline.lock().unwrap_or_else(|e| e.into_inner());
        if healthy && g.pipeline_started_ms == NO_TIMESTAMP_MS {
            // Anchor the initial freshness grace window once on first start; never reset
            // `pipeline_started_ms` or `last_promoted_ms` across watchdog restarts (rev1-F4).
            g.pipeline_started_ms = now;
        }
        g.healthy = healthy;
        g.active = healthy;
        g.details.clear();
        g.details.push_str(details);
    }

    /// Record that a segment was successfully promoted right now across all streams.
    pub fn record_segment_promoted(&self) {
        let now = self.elapsed_ms();
        let mut g = self.pipeline.lock().unwrap_or_else(|e| e.into_inner());
        g.last_promoted_ms = now;
        g.last_raw_promoted_ms = now;
        g.last_processed_promoted_ms = now;
    }

    /// Record that a segment on `stream` (`"raw"` or `"processed"`) was promoted right now.
    pub fn record_stream_promoted(&self, stream: &str) {
        let now = self.elapsed_ms();
        let mut g = self.pipeline.lock().unwrap_or_else(|e| e.into_inner());
        g.last_promoted_ms = now;
        match stream {
            "raw" => g.last_raw_promoted_ms = now,
            "processed" => g.last_processed_promoted_ms = now,
            _ => {}
        }
    }

    /// Freshness ceiling (segment length + 10 s) beyond which health turns unhealthy.
    pub fn promotion_stale_limit_s(&self) -> f64 {
        let limit_ms = self
            .pipeline
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .promotion_stale_limit_ms;
        (limit_ms as f64) / 1000.0
    }

    fn snapshot_status_at(&self, now_ms: u64) -> (bool, bool, bool, String, Option<f64>) {
        let (
            live,
            base_healthy,
            base_active,
            base_details,
            started,
            limit_ms,
            last_any,
            last_raw,
            last_proc,
        ) = {
            let g = self.pipeline.lock().unwrap_or_else(|e| e.into_inner());
            (
                g.live,
                g.healthy,
                g.active,
                g.details.clone(),
                g.pipeline_started_ms,
                g.promotion_stale_limit_ms,
                g.last_promoted_ms,
                g.last_raw_promoted_ms,
                g.last_processed_promoted_ms,
            )
        };

        let mut streams: [(&str, u64); 2] = [("", NO_TIMESTAMP_MS); 2];
        let mut count = 0usize;
        if self.meta_cfg.raw_enabled {
            streams[count] = ("raw", last_raw);
            count += 1;
        }
        if self.meta_cfg.processed_enabled {
            streams[count] = ("processed", last_proc);
            count += 1;
        }
        if count == 0 {
            streams[0] = ("", last_any);
            count = 1;
        }

        let mut worst: Option<(&str, bool, u64)> = None;
        let mut stale_count = 0usize;
        for &(stream, last_p) in &streams[..count] {
            let entry = if last_p != NO_TIMESTAMP_MS {
                Some((stream, true, now_ms.saturating_sub(last_p)))
            } else if started != NO_TIMESTAMP_MS {
                Some((stream, false, now_ms.saturating_sub(started)))
            } else {
                None
            };
            if let Some((s, has_promoted, ms)) = entry {
                if ms > limit_ms {
                    stale_count += 1;
                }
                if worst.is_none_or(|(_, _, prev_ms)| ms > prev_ms) {
                    worst = Some((s, has_promoted, ms));
                }
            }
        }

        let age_s = worst.map(|(_, _, ms)| ((ms as f64 / 1000.0) * 10.0).round() / 10.0);

        if base_healthy {
            if let Some((stream, has_promoted, ms)) = worst {
                if ms > limit_ms {
                    let actual_s = (ms as f64) / 1000.0;
                    let limit_s = (limit_ms as f64) / 1000.0;
                    let single_stream_stale =
                        count > 1 && stale_count < count && !stream.is_empty();
                    let msg = match (has_promoted, single_stream_stale) {
                        (true, true) => format!(
                            "stale: last segment promoted on {stream} stream {actual_s:.1}s ago (limit {limit_s:.1}s)"
                        ),
                        (true, false) => format!(
                            "stale: last segment promoted {actual_s:.1}s ago (limit {limit_s:.1}s)"
                        ),
                        (false, true) => format!(
                            "stale: no segment promoted on {stream} stream for {actual_s:.1}s (limit {limit_s:.1}s)"
                        ),
                        (false, false) => format!(
                            "stale: no segment promoted for {actual_s:.1}s (limit {limit_s:.1}s)"
                        ),
                    };
                    return (false, false, live, msg, age_s);
                }
            }
        }
        (base_healthy, base_active, live, base_details, age_s)
    }

    fn effective_status_at(&self, now_ms: u64) -> (bool, bool, String, Option<f64>) {
        let (healthy, active, _live, details, age_s) = self.snapshot_status_at(now_ms);
        (healthy, active, details, age_s)
    }

    pub fn set_active(&self, active: bool) {
        let mut g = self.pipeline.lock().unwrap_or_else(|e| e.into_inner());
        g.active = active;
    }

    pub fn record_watchdog_failure(&self, restarts: u32, giving_up: bool, reason: Option<&str>) {
        self.watchdog_restarts.store(restarts, Ordering::Relaxed);
        self.watchdog_giving_up.store(giving_up, Ordering::Relaxed);
        let mut g = self
            .watchdog_last_failure
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        *g = reason.map(ToString::to_string);
    }

    pub fn set_ring_metrics(&self, fill_pct: f32, dropped_samples: u64) {
        self.ring_fill_x10
            .store((fill_pct * 10.0).round().max(0.0) as u64, Ordering::Relaxed);
        self.ring_overruns.store(dropped_samples, Ordering::Relaxed);
    }

    pub fn set_dropped_gap_markers(&self, dropped: u64) {
        self.dropped_gap_markers.store(dropped, Ordering::Relaxed);
    }

    /// Accumulate damaged-rescue statistics from startup or restart orphan rescue (C-1).
    pub fn record_rescue_report(&self, report: &RescueReport) {
        self.rescued_damaged_segments
            .fetch_add(report.rescued_damaged_segments, Ordering::Relaxed);
        self.rescued_replaced_frames
            .fetch_add(report.rescued_replaced_frames, Ordering::Relaxed);
        self.rescued_replaced_ms
            .fetch_add(report.rescued_replaced_ms, Ordering::Relaxed);
    }

    pub fn is_healthy(&self) -> bool {
        self.effective_status_at(self.elapsed_ms()).0
    }

    pub fn is_active(&self) -> bool {
        self.effective_status_at(self.elapsed_ms()).1
    }

    pub fn uptime_s(&self) -> f64 {
        (self.started_at.elapsed().as_secs_f64() * 10.0).round() / 10.0
    }

    fn health_response_at(&self, now_ms: u64) -> (bool, Value) {
        let (healthy, _, live, details, _) = self.snapshot_status_at(now_ms);
        let body = json!({
            "status": if healthy { "ok" } else { "error" },
            "live": live,
            "components": {
                "pipeline": {
                    "healthy": healthy,
                    "details": details,
                    "required": true
                }
            }
        });
        (healthy, body)
    }

    /// Snapshot both health status and JSON body from a single timestamp and state
    /// read so `/healthy` HTTP status codes and JSON payloads can never disagree.
    pub fn health_response(&self) -> (bool, Value) {
        self.health_response_at(self.elapsed_ms())
    }

    pub fn health_json(&self) -> Value {
        self.health_response().1
    }

    pub fn heartbeat_json(
        &self,
        instance_id: &str,
        interval_s: f64,
        stats: &RecordingStats,
        resources: Value,
    ) -> Value {
        let (healthy, active, live, details, last_promoted_age_s) =
            self.snapshot_status_at(self.elapsed_ms());
        let fill_pct = (self.ring_fill_x10.load(Ordering::Relaxed) as f64) / 10.0;
        let ring_overruns = self.ring_overruns.load(Ordering::Relaxed);
        let promoted = stats.total_promoted();
        let watchdog_restarts = self.watchdog_restarts.load(Ordering::Relaxed);
        let watchdog_giving_up = self.watchdog_giving_up.load(Ordering::Relaxed);
        let watchdog_last_failure = self
            .watchdog_last_failure
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone();
        let (secs, micros) = now_utc_parts();
        let timestamp = (secs as f64) + (f64::from(micros) / 1_000_000.0);

        let mut recording_meta = Map::new();
        recording_meta.insert("engine".to_string(), json!("rust"));
        recording_meta.insert("format".to_string(), json!(self.meta_cfg.format.as_str()));
        recording_meta.insert("device".to_string(), json!(self.meta_cfg.device));
        recording_meta.insert(
            "sample_rate_hz".to_string(),
            json!(self.meta_cfg.sample_rate_hz),
        );
        recording_meta.insert("channels".to_string(), json!(self.meta_cfg.channels));
        recording_meta.insert(
            "sample_format".to_string(),
            json!(self.meta_cfg.sample_format),
        );
        recording_meta.insert(
            "segment_duration_s".to_string(),
            json!(self.meta_cfg.segment_duration_s),
        );
        recording_meta.insert("active".to_string(), json!(active));
        recording_meta.insert("segments_promoted".to_string(), json!(promoted));
        recording_meta.insert("total_promoted".to_string(), json!(promoted));
        recording_meta.insert(
            "last_promoted_age_s".to_string(),
            json!(last_promoted_age_s),
        );
        recording_meta.insert("raw_enabled".to_string(), json!(self.meta_cfg.raw_enabled));
        recording_meta.insert(
            "processed_enabled".to_string(),
            json!(self.meta_cfg.processed_enabled),
        );
        recording_meta.insert("watchdog_restarts".to_string(), json!(watchdog_restarts));
        recording_meta.insert(
            "watchdog_max_restarts".to_string(),
            json!(self.meta_cfg.watchdog_max_restarts),
        );
        recording_meta.insert("watchdog_giving_up".to_string(), json!(watchdog_giving_up));
        recording_meta.insert(
            "watchdog_last_failure".to_string(),
            json!(watchdog_last_failure),
        );
        recording_meta.insert("clock_synchronized".to_string(), json!(is_clock_synced()));
        recording_meta.insert("oom_score_adj".to_string(), json!(read_oom_score_adj()));
        recording_meta.insert("overruns".to_string(), json!(stats.total_overruns()));
        recording_meta.insert("ring_overruns".to_string(), json!(ring_overruns));
        recording_meta.insert(
            "dropped_gap_markers".to_string(),
            json!(self.dropped_gap_markers.load(Ordering::Relaxed)),
        );
        recording_meta.insert("ring_fill_pct".to_string(), json!(fill_pct));
        recording_meta.insert("short_segments".to_string(), stats.short_segments_json());
        let rescued_damaged_segments = self.rescued_damaged_segments.load(Ordering::Relaxed);
        let rescued_replaced_frames = self.rescued_replaced_frames.load(Ordering::Relaxed);
        let rescued_replaced_s =
            ((self.rescued_replaced_ms.load(Ordering::Relaxed) as f64 / 1000.0) * 1000.0).round()
                / 1000.0;
        recording_meta.insert(
            "rescued_damaged_segments".to_string(),
            json!(rescued_damaged_segments),
        );
        recording_meta.insert(
            "rescued_replaced_frames".to_string(),
            json!(rescued_replaced_frames),
        );
        recording_meta.insert("rescued_replaced_s".to_string(), json!(rescued_replaced_s));
        let pending_sync_files = self
            .meta_cfg
            .workspace
            .as_deref()
            .map(count_pending_sync_markers)
            .unwrap_or(0);
        recording_meta.insert("pending_sync_files".to_string(), json!(pending_sync_files));

        let activity = if healthy { details.as_str() } else { "error" };
        let health_val = json!({
            "status": if healthy { "ok" } else { "error" },
            "live": live,
            "components": {
                "pipeline": {
                    "healthy": healthy,
                    "details": details,
                    "required": true
                }
            }
        });

        json!({
            "service": "recorder",
            "instance_id": instance_id,
            "timestamp": timestamp,
            "health": health_val,
            "activity": activity,
            "interval_s": interval_s,
            "meta": {
                "uptime_s": self.uptime_s(),
                "resources": resources,
                "recording": Value::Object(recording_meta)
            }
        })
    }
}

/// Validate `instance_id` for `SILVASONIC_RUNTIME_PATH/<instance_id>/status.json`.
///
/// Mirrors `_SAFE_NAME = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"` in
/// `packages/core/src/silvasonic/core/runtime_status.py` exactly: returns
/// `Some(instance_id)` if valid, or `None` if unsafe/invalid.
pub fn status_dir_name(instance_id: &str) -> Option<&str> {
    let bytes = instance_id.as_bytes();
    if bytes.is_empty() || bytes.len() > 128 {
        return None;
    }
    if !bytes[0].is_ascii_alphanumeric() {
        return None;
    }
    if bytes[1..]
        .iter()
        .all(|&b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
    {
        Some(instance_id)
    } else {
        None
    }
}

/// Atomically write `<runtime_path>/<instance_id>/status.json` (best-effort).
///
/// Mirrors `StatusFileWriter.write()` in `packages/core/src/silvasonic/core/runtime_status.py`:
/// never creates `runtime_path` itself (so a missing mount stays visible), creates
/// only the instance subdirectory inside an existing `runtime_path`, and atomically
/// replaces `status.json` via a sibling temporary file.
pub fn write_status_file(runtime_path: &Path, instance_id: &str, payload: &Value) -> bool {
    let Some(name) = status_dir_name(instance_id) else {
        return false;
    };
    if !runtime_path.is_dir() {
        return false;
    }
    let dir = runtime_path.join(name);
    if !dir.is_dir() && fs::create_dir(&dir).is_err() {
        return false;
    }
    let tmp = dir.join(format!(".status.{}.tmp", std::process::id()));
    let final_path = dir.join("status.json");
    let Ok(bytes) = serde_json::to_vec(payload) else {
        return false;
    };
    if fs::write(&tmp, &bytes).is_err() {
        let _ = fs::remove_file(&tmp);
        return false;
    }
    if fs::rename(&tmp, &final_path).is_err() {
        let _ = fs::remove_file(&tmp);
        return false;
    }
    true
}

/// Send a systemd `sd_notify` datagram to an explicit socket path (or Linux
/// abstract socket starting with `@`). Returns `true` if sent.
pub fn sd_notify_to(socket_path: &str, state: &str) -> bool {
    if socket_path.is_empty() {
        return false;
    }
    let Ok(sock) = UnixDatagram::unbound() else {
        return false;
    };
    #[cfg(target_os = "linux")]
    if let Some(abstract_name) = socket_path.strip_prefix('@') {
        use std::os::linux::net::SocketAddrExt;
        use std::os::unix::net::SocketAddr;
        if let Ok(addr) = SocketAddr::from_abstract_name(abstract_name.as_bytes()) {
            return sock.send_to_addr(state.as_bytes(), &addr).is_ok();
        }
        return false;
    }
    sock.send_to(state.as_bytes(), socket_path).is_ok()
}

/// Send a systemd `sd_notify` datagram if `NOTIFY_SOCKET` is set.
pub fn sd_notify(state: &str) {
    if let Ok(socket_path) = env::var("NOTIFY_SOCKET") {
        let _ = sd_notify_to(&socket_path, state);
    }
}

/// Recommended `WATCHDOG=1` ping interval derived from systemd's `WATCHDOG_USEC`
/// (`WATCHDOG_USEC / 3`, bounded to `[200ms, 10s]`; defaults to `500ms` when unset).
pub fn sd_watchdog_ping_interval() -> Duration {
    match env::var("WATCHDOG_USEC")
        .ok()
        .and_then(|v| v.trim().parse::<u64>().ok())
        .filter(|&us| us > 0)
    {
        Some(usec) => Duration::from_micros(usec / 3)
            .clamp(Duration::from_millis(200), Duration::from_secs(10)),
        None => Duration::from_millis(500),
    }
}

/// Compute Redis heartbeat TTL in seconds, matching `HeartbeatPayload.stale_after_s`.
pub fn heartbeat_ttl_s(interval_s: f64) -> u32 {
    ((interval_s * HEARTBEAT_TTL_MULTIPLIER).ceil() as u32).max(HEARTBEAT_TTL_MIN_S)
}

/// Lightweight `/proc/self` + `statvfs` collector matching `ProcessResources`.
pub struct ResourceCollector {
    workspace: PathBuf,
    prev_cpu_ticks: u64,
    prev_time: Instant,
    ticks_per_sec: f64,
    page_size: u64,
}

impl ResourceCollector {
    pub fn new(workspace: PathBuf) -> Self {
        let ticks_per_sec = unsafe { libc::sysconf(libc::_SC_CLK_TCK) }.max(1) as f64;
        let page_size = unsafe { libc::sysconf(libc::_SC_PAGESIZE) }.max(4096) as u64;
        Self {
            workspace,
            prev_cpu_ticks: read_proc_cpu_ticks().unwrap_or(0),
            prev_time: Instant::now(),
            ticks_per_sec,
            page_size,
        }
    }

    pub fn collect(&mut self) -> Value {
        let now = Instant::now();
        let elapsed_s = now.duration_since(self.prev_time).as_secs_f64();
        let cur_ticks = read_proc_cpu_ticks().unwrap_or(self.prev_cpu_ticks);
        let delta_ticks = cur_ticks.saturating_sub(self.prev_cpu_ticks);
        self.prev_cpu_ticks = cur_ticks;
        self.prev_time = now;

        let cpu_percent = if elapsed_s > 0.05 {
            ((delta_ticks as f64 / self.ticks_per_sec) / elapsed_s * 100.0 * 10.0).round() / 10.0
        } else {
            0.0
        };

        let memory_mb = read_proc_rss_pages()
            .map(|pages| {
                let mb = (pages as f64 * self.page_size as f64) / (1024.0 * 1024.0);
                (mb * 100.0).round() / 100.0
            })
            .unwrap_or(0.0);

        let num_threads = read_proc_threads().unwrap_or(1);

        let mut map = Map::new();
        map.insert("cpu_percent".to_string(), json!(cpu_percent));
        map.insert("memory_mb".to_string(), json!(memory_mb));
        map.insert("num_threads".to_string(), json!(num_threads));

        if let Some((used_gb, total_gb, pct)) = collect_disk_usage(&self.workspace) {
            map.insert("storage_used_gb".to_string(), json!(used_gb));
            map.insert("storage_total_gb".to_string(), json!(total_gb));
            map.insert("storage_percent".to_string(), json!(pct));
        }

        Value::Object(map)
    }
}

fn read_proc_cpu_ticks() -> Option<u64> {
    let text = fs::read_to_string("/proc/self/stat").ok()?;
    let after_comm = text.rsplit_once(") ")?.1;
    let fields: Vec<&str> = after_comm.split_whitespace().collect();
    // utime is field 14 (index 11 after ') '), stime is field 15 (index 12)
    let utime: u64 = fields.get(11)?.parse().ok()?;
    let stime: u64 = fields.get(12)?.parse().ok()?;
    Some(utime + stime)
}

fn read_proc_rss_pages() -> Option<u64> {
    let text = fs::read_to_string("/proc/self/statm").ok()?;
    text.split_whitespace().nth(1)?.parse().ok()
}

fn read_proc_threads() -> Option<u32> {
    let text = fs::read_to_string("/proc/self/status").ok()?;
    for line in text.lines() {
        if let Some(rest) = line.strip_prefix("Threads:") {
            return rest.trim().parse().ok();
        }
    }
    None
}

fn collect_disk_usage(path: &Path) -> Option<(f64, f64, f64)> {
    let c_path = std::ffi::CString::new(path.to_string_lossy().as_bytes()).ok()?;
    let mut st: libc::statvfs = unsafe { std::mem::zeroed() };
    let rc = unsafe { libc::statvfs(c_path.as_ptr(), &mut st) };
    if rc != 0 || st.f_blocks == 0 {
        return None;
    }
    let frsize = st.f_frsize as f64;
    let total = (st.f_blocks as f64) * frsize;
    let free = (st.f_bfree as f64) * frsize;
    let avail = (st.f_bavail as f64) * frsize;
    let used = (total - free).max(0.0);
    let writable_total = used + avail;
    let pct = if writable_total > 0.0 {
        (used / writable_total) * 100.0
    } else {
        0.0
    };
    let gb = 1024.0 * 1024.0 * 1024.0;
    Some((
        (used / gb * 100.0).round() / 100.0,
        (total / gb * 100.0).round() / 100.0,
        (pct * 10.0).round() / 10.0,
    ))
}

fn is_healthy_request(req_line: &str) -> bool {
    let Some(rest) = req_line.strip_prefix("GET /healthy") else {
        return false;
    };
    rest.is_empty() || rest.starts_with(' ') || rest.starts_with('?')
}

/// Bind and spawn the lightweight HTTP `/healthy` server thread, returning the
/// bound port (supports ephemeral port `0` in tests).
pub fn spawn_health_server_bound(
    host: &str,
    port: u16,
    health: Arc<HealthState>,
    stop: Arc<AtomicBool>,
) -> Result<(u16, thread::JoinHandle<()>), String> {
    let listener = TcpListener::bind((host, port))
        .map_err(|e| format!("failed to bind health server on {host}:{port}: {e}"))?;
    let bound_port = listener
        .local_addr()
        .map_err(|e| format!("failed to read health server local_addr: {e}"))?
        .port();
    let _ = listener.set_nonblocking(true);

    let handle = thread::spawn(move || {
        while !stop.load(Ordering::Relaxed) {
            match listener.accept() {
                Ok((mut stream, _)) => {
                    let _ = stream.set_read_timeout(Some(Duration::from_millis(500)));
                    let _ = stream.set_write_timeout(Some(Duration::from_millis(500)));
                    let mut req = [0u8; 512];
                    let n = stream.read(&mut req).unwrap_or(0);
                    let req_line = std::str::from_utf8(&req[..n])
                        .unwrap_or("")
                        .lines()
                        .next()
                        .unwrap_or("");
                    let (status_line, body) = if is_healthy_request(req_line) {
                        let (ok, payload) = health.health_response();
                        let code = if ok {
                            "200 OK"
                        } else {
                            "503 Service Unavailable"
                        };
                        (code, payload.to_string())
                    } else {
                        ("404 Not Found", r#"{"error":"not_found"}"#.to_string())
                    };
                    let resp = format!(
                        "HTTP/1.1 {status_line}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len()
                    );
                    let _ = stream.write_all(resp.as_bytes());
                }
                Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                    let mut pfd = libc::pollfd {
                        fd: listener.as_raw_fd(),
                        events: libc::POLLIN,
                        revents: 0,
                    };
                    // SAFETY: valid single pollfd on live listener fd.
                    let _ = unsafe { libc::poll(&mut pfd, 1, 50) };
                }
                Err(_) => {
                    thread::sleep(Duration::from_millis(100));
                }
            }
        }
    });
    Ok((bound_port, handle))
}

/// Spawn the lightweight HTTP `/healthy` server thread on `<host>:<port>`.
pub fn spawn_health_server(
    host: &str,
    port: u16,
    health: Arc<HealthState>,
    stop: Arc<AtomicBool>,
) -> thread::JoinHandle<()> {
    match spawn_health_server_bound(host, port, health, stop) {
        Ok((_, handle)) => handle,
        Err(err) => {
            logging::warning(
                "health.bind_failed",
                &[
                    ("host", json!(host)),
                    ("port", json!(port)),
                    ("error", json!(err)),
                ],
            );
            thread::spawn(|| {})
        }
    }
}

/// Build the RESP2 wire payload for one heartbeat (`AUTH` + `SELECT` + `SET` + `PUBLISH`).
///
/// Matches `HeartbeatPublisher.publish_once()` in `packages/core/src/silvasonic/core/heartbeat.py`:
/// 1. `SET silvasonic:status:<instance_id> <payload_json> EX <ttl_s>`
/// 2. `PUBLISH silvasonic:status <payload_json>`
pub fn build_redis_heartbeat_wire(
    instance_id: &str,
    payload_json: &str,
    ttl_s: u32,
    password: Option<&str>,
    db: u32,
) -> Vec<u8> {
    let mut wire = Vec::with_capacity(payload_json.len() * 2 + 256);
    if let Some(pass) = password {
        append_resp_cmd(&mut wire, &["AUTH", pass]);
    }
    if db != 0 {
        let db_s = db.to_string();
        append_resp_cmd(&mut wire, &["SELECT", &db_s]);
    }
    let key = format!("{REDIS_STATUS_KEY_PREFIX}{instance_id}");
    let ttl_str = ttl_s.to_string();
    append_resp_cmd(&mut wire, &["SET", &key, payload_json, "EX", &ttl_str]);
    append_resp_cmd(&mut wire, &["PUBLISH", REDIS_STATUS_CHANNEL, payload_json]);
    wire
}

/// Best-effort RESP2 TCP publish of a heartbeat payload to Redis (ADR-0019).
/// Silently ignores errors so Redis outages never impact recording.
pub fn publish_redis_heartbeat(redis_url: &str, instance_id: &str, payload_json: &str, ttl_s: u32) {
    let Some((host, port, password, db)) = parse_redis_url(redis_url) else {
        return;
    };
    let Ok(mut addrs) = (host.as_str(), port).to_socket_addrs() else {
        return;
    };
    let Some(addr) = addrs.next() else {
        return;
    };
    let Ok(mut stream) = TcpStream::connect_timeout(&addr, Duration::from_secs(1)) else {
        return;
    };
    let _ = stream.set_write_timeout(Some(Duration::from_secs(1)));
    let _ = stream.set_read_timeout(Some(Duration::from_secs(1)));

    let wire =
        build_redis_heartbeat_wire(instance_id, payload_json, ttl_s, password.as_deref(), db);
    let _ = stream.write_all(&wire);
    let _ = stream.flush();
}

fn append_resp_cmd(buf: &mut Vec<u8>, parts: &[&str]) {
    let _ = write!(buf, "*{}\r\n", parts.len());
    for part in parts {
        let _ = write!(buf, "${}\r\n{}\r\n", part.len(), part);
    }
}

pub fn parse_redis_url(url: &str) -> Option<(String, u16, Option<String>, u32)> {
    let rest = url.strip_prefix("redis://")?;
    let (auth_host, db_part) = match rest.split_once('/') {
        Some((a, b)) => (a, Some(b)),
        None => (rest, None),
    };
    let (password, host_port) = match auth_host.rsplit_once('@') {
        Some((creds, hp)) => {
            let pass = match creds.split_once(':') {
                Some((_, p)) => p.to_string(),
                None => creds.to_string(),
            };
            (if pass.is_empty() { None } else { Some(pass) }, hp)
        }
        None => (None, auth_host),
    };
    let (host, port) = match host_port.rsplit_once(':') {
        Some((h, p)) => (h.to_string(), p.parse::<u16>().ok()?),
        None => (host_port.to_string(), 6379),
    };
    let db = db_part.and_then(|s| s.parse::<u32>().ok()).unwrap_or(0);
    if host.is_empty() {
        return None;
    }
    Some((host, port, password, db))
}

/// Spawn the background heartbeat thread (writes `status.json` + Redis best-effort).
#[allow(clippy::too_many_arguments)]
pub fn spawn_heartbeat_thread(
    instance_id: String,
    workspace: PathBuf,
    runtime_path: Option<PathBuf>,
    redis_url: Option<String>,
    interval_s: f64,
    health: Arc<HealthState>,
    stats: Arc<RecordingStats>,
    stop: Arc<AtomicBool>,
) -> thread::JoinHandle<()> {
    thread::spawn(move || {
        let mut collector = ResourceCollector::new(workspace);
        let ttl_s = heartbeat_ttl_s(interval_s);
        let step = Duration::from_millis(200);
        let interval = Duration::from_secs_f64(interval_s);
        // Use Option<Instant> instead of `Instant::now() - interval` to avoid
        // monotonic clock underflow panic on freshly booted systems.
        let mut last: Option<Instant> = None;
        let mut last_healthy: Option<bool> = None;

        let mut emit_once = || {
            let res = collector.collect();
            let payload = health.heartbeat_json(&instance_id, interval_s, &stats, res);
            if let Some(ref rt) = runtime_path {
                let _ = write_status_file(rt, &instance_id, &payload);
            }
            if let Some(ref url) = redis_url {
                if let Ok(json_str) = serde_json::to_string(&payload) {
                    publish_redis_heartbeat(url, &instance_id, &json_str, ttl_s);
                }
            }
        };

        while !stop.load(Ordering::Acquire) {
            let cur_healthy = health.is_healthy();
            if last.is_none_or(|t| t.elapsed() >= interval) || last_healthy != Some(cur_healthy) {
                last = Some(Instant::now());
                last_healthy = Some(cur_healthy);
                emit_once();
            }
            thread::sleep(step);
        }

        // Flush one final snapshot on exit so fatal watchdog give-up (and final
        // counters) always reach `status.json` and Redis before termination (rev3-F2).
        emit_once();
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn status_dir_name_matches_core_contract() {
        assert_eq!(status_dir_name("mic-01"), Some("mic-01"));
        assert_eq!(
            status_dir_name("0869-0389-00000000034F"),
            Some("0869-0389-00000000034F")
        );
        assert_eq!(status_dir_name("a.b_c-1"), Some("a.b_c-1"));
        let max_len = "a".repeat(128);
        assert_eq!(status_dir_name(&max_len), Some(max_len.as_str()));
        let too_long = "a".repeat(129);
        assert_eq!(status_dir_name(&too_long), None);

        // Reject empty, leading dot/underscore/hyphen, path traversal, spaces
        for bad in [
            "",
            ".",
            "..",
            ".hidden",
            "_leading",
            "-leading",
            "a/b",
            "../escape",
            "mic 01",
            "mic:01",
        ] {
            assert_eq!(status_dir_name(bad), None, "expected None for {bad:?}");
        }
    }

    #[test]
    fn write_status_file_requires_existing_runtime_root_and_valid_id() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let missing_root = tmp.path().join("does-not-exist");
        let payload = json!({"service": "recorder"});

        assert!(!write_status_file(&missing_root, "mic-01", &payload));
        assert!(
            !missing_root.exists(),
            "must never create missing runtime mount root"
        );

        let rt = tmp.path().join("runtime");
        fs::create_dir(&rt).unwrap();
        assert!(!write_status_file(&rt, "../escape", &payload));
        assert!(write_status_file(&rt, "mic-01", &payload));

        let status_path = rt.join("mic-01").join("status.json");
        assert!(status_path.is_file());
        let saved: Value =
            serde_json::from_str(&fs::read_to_string(&status_path).unwrap()).unwrap();
        assert_eq!(saved, payload);
        // No leftover temp files
        let entries: Vec<_> = fs::read_dir(rt.join("mic-01"))
            .unwrap()
            .flatten()
            .map(|e| e.file_name())
            .collect();
        assert_eq!(entries.len(), 1);
    }

    #[test]
    fn parse_redis_url_handles_variants_and_rejects_invalid() {
        assert_eq!(
            parse_redis_url("redis://redis:6379/0"),
            Some(("redis".to_string(), 6379, None, 0))
        );
        assert_eq!(
            parse_redis_url("redis://localhost"),
            Some(("localhost".to_string(), 6379, None, 0))
        );
        assert_eq!(
            parse_redis_url("redis://:secret@127.0.0.1:6380/2"),
            Some(("127.0.0.1".to_string(), 6380, Some("secret".to_string()), 2))
        );
        assert_eq!(
            parse_redis_url("redis://user:pw@host:6379/1"),
            Some(("host".to_string(), 6379, Some("pw".to_string()), 1))
        );
        assert_eq!(parse_redis_url("http://localhost:6379"), None);
        assert_eq!(parse_redis_url("redis://:6379/0"), None);
        assert_eq!(parse_redis_url("redis://localhost:notaport/0"), None);
    }

    #[test]
    fn redis_heartbeat_wire_matches_core_key_channel_and_ttl() {
        assert_eq!(heartbeat_ttl_s(1.0), 30);
        assert_eq!(heartbeat_ttl_s(10.0), 30);
        assert_eq!(heartbeat_ttl_s(15.0), 45);

        let payload = r#"{"service":"recorder"}"#;
        let wire = build_redis_heartbeat_wire("mic-01", payload, 30, Some("pw"), 2);
        let text = String::from_utf8(wire).unwrap();
        assert!(text.contains("AUTH\r\n$2\r\npw\r\n"), "wire={text}");
        assert!(text.contains("SELECT\r\n$1\r\n2\r\n"), "wire={text}");
        assert!(
            text.contains("SET\r\n$24\r\nsilvasonic:status:mic-01\r\n"),
            "must use silvasonic:status:<instance_id>, wire={text}"
        );
        assert!(text.contains("EX\r\n$2\r\n30\r\n"), "wire={text}");
        assert!(
            text.contains("PUBLISH\r\n$17\r\nsilvasonic:status\r\n"),
            "must publish to silvasonic:status, wire={text}"
        );
    }

    #[test]
    fn publish_redis_heartbeat_sends_resp2_over_tcp() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        listener.set_nonblocking(true).unwrap();
        let server = thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(2);
            loop {
                match listener.accept() {
                    Ok((mut stream, _)) => {
                        let _ = stream.set_nonblocking(false);
                        let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
                        let mut buf = Vec::new();
                        let _ = stream.read_to_end(&mut buf);
                        return Some(String::from_utf8(buf).unwrap());
                    }
                    Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                        if Instant::now() >= deadline {
                            return None;
                        }
                        thread::sleep(Duration::from_millis(10));
                    }
                    Err(_) => return None,
                }
            }
        });

        let url = format!("redis://127.0.0.1:{port}/0");
        publish_redis_heartbeat(&url, "dev-42", r#"{"ok":true}"#, 30);
        let received = server
            .join()
            .unwrap()
            .expect("publish_redis_heartbeat never connected to mock Redis");
        assert!(
            received.contains("silvasonic:status:dev-42"),
            "got={received}"
        );
        assert!(received.contains("silvasonic:status\r\n"), "got={received}");
        assert!(received.contains(r#"{"ok":true}"#), "got={received}");
    }

    #[test]
    fn heartbeat_json_matches_station_api_and_smoke_contract() {
        let cfg = RecorderConfig {
            device: "hw:2,0".to_string(),
            sample_rate_hz: 384_000,
            output_channels: 1,
            segment_duration_s: 10,
            raw_enabled: true,
            processed_enabled: true,
            watchdog_max_restarts: 7,
            ..RecorderConfig::default()
        };
        let health = HealthState::new_from_config(&cfg);
        let stats = RecordingStats::new(60.0, 60.0);

        // Before pipeline becomes active
        let initial = health.heartbeat_json("mic-1", 10.0, &stats, json!({}));
        assert_eq!(initial["meta"]["recording"]["active"], false);
        assert_eq!(initial["meta"]["recording"]["segments_promoted"], 0);
        assert_eq!(initial["meta"]["recording"]["raw_enabled"], true);
        assert_eq!(initial["meta"]["recording"]["processed_enabled"], true);
        assert_eq!(initial["meta"]["recording"]["watchdog_restarts"], 0);
        assert_eq!(initial["meta"]["recording"]["watchdog_max_restarts"], 7);
        assert_eq!(initial["meta"]["recording"]["watchdog_giving_up"], false);
        assert!(initial["meta"]["recording"]["watchdog_last_failure"].is_null());
        assert!(initial["meta"]["recording"]["clock_synchronized"].is_boolean());
        assert!(
            initial["meta"]["recording"]["oom_score_adj"].is_i64()
                || initial["meta"]["recording"]["oom_score_adj"].is_null()
        );

        // Active recording + promoted segment + watchdog restart reporting
        health.set_pipeline_status(true, "recording");
        stats.record_promotion("raw", "seg0.flac", 1024, 0.01, true);
        health.record_watchdog_failure(2, false, Some("alsa ENODEV"));
        let live = health.heartbeat_json("mic-1", 10.0, &stats, json!({}));
        assert_eq!(live["meta"]["recording"]["active"], true);
        assert_eq!(live["meta"]["recording"]["segments_promoted"], 1);
        assert_eq!(live["meta"]["recording"]["device"], "hw:2,0");
        assert_eq!(live["meta"]["recording"]["sample_rate_hz"], 384_000);
        assert_eq!(live["meta"]["recording"]["watchdog_restarts"], 2);
        assert_eq!(
            live["meta"]["recording"]["watchdog_last_failure"],
            "alsa ENODEV"
        );

        // Giving up marks active false and watchdog_giving_up true
        health.set_pipeline_status(false, "giving up");
        health.record_watchdog_failure(7, true, Some("device lost"));
        let failed = health.heartbeat_json("mic-1", 10.0, &stats, json!({}));
        assert_eq!(failed["meta"]["recording"]["active"], false);
        assert_eq!(failed["meta"]["recording"]["watchdog_giving_up"], true);
        assert_eq!(
            failed["meta"]["recording"]["watchdog_last_failure"],
            "device lost"
        );
    }

    #[test]
    fn health_turns_unhealthy_past_segment_plus_ten_seconds_and_recovers_on_promotion() {
        for (seg_s, limit_ms) in [(10u32, 20_000u64), (30u32, 40_000u64)] {
            let cfg = RecorderConfig {
                segment_duration_s: seg_s,
                ..RecorderConfig::default()
            };
            let health = HealthState::new_from_config(&cfg);
            assert_eq!(health.promotion_stale_limit_s(), f64::from(seg_s) + 10.0);

            health.set_pipeline_status(true, "recording");
            let base = health.pipeline.lock().unwrap().pipeline_started_ms;

            // At the exact limit -> still healthy
            let (ok, active, _, age) = health.effective_status_at(base + limit_ms);
            assert!(
                ok && active,
                "seg={seg_s}: should still be healthy at limit"
            );
            assert_eq!(age, Some((limit_ms as f64) / 1000.0));

            // 100 ms past limit -> unhealthy, inactive, and reports age
            let (ok, active, details, age) = health.effective_status_at(base + limit_ms + 100);
            assert!(!ok && !active, "seg={seg_s}: must be unhealthy past limit");
            assert!(details.contains("no segment promoted"), "details={details}");
            assert!(age.unwrap() > f64::from(seg_s) + 10.0);

            // After promotions on all enabled streams, freshness resets relative to that promotion
            {
                let mut g = health.pipeline.lock().unwrap();
                g.last_promoted_ms = base + 5_000;
                g.last_raw_promoted_ms = base + 5_000;
                g.last_processed_promoted_ms = base + 5_000;
            }
            let (ok, active, _, _) = health.effective_status_at(base + 5_000 + limit_ms);
            assert!(ok && active);
            let (ok, active, details, age) =
                health.effective_status_at(base + 5_000 + limit_ms + 200);
            assert!(!ok && !active);
            assert!(
                details.contains("last segment promoted"),
                "details={details}"
            );
            assert!(age.unwrap() > f64::from(seg_s) + 10.0);
        }
    }

    #[test]
    fn health_server_handles_200_503_and_404() {
        let health = HealthState::new(OutputFormat::Flac);
        let stop = Arc::new(AtomicBool::new(false));
        let (port, handle) =
            spawn_health_server_bound("127.0.0.1", 0, Arc::clone(&health), Arc::clone(&stop))
                .expect("bind");

        let fetch = |path: &str| -> String {
            let mut s = TcpStream::connect(("127.0.0.1", port)).expect("connect");
            s.write_all(format!("GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n").as_bytes())
                .unwrap();
            let mut resp = String::new();
            s.read_to_string(&mut resp).unwrap();
            resp
        };

        // Initially unhealthy -> 503
        let r503 = fetch("/healthy");
        assert!(
            r503.starts_with("HTTP/1.1 503 Service Unavailable"),
            "r503={r503}"
        );
        let body503: Value = serde_json::from_str(r503.split("\r\n\r\n").nth(1).unwrap()).unwrap();
        assert_eq!(body503["status"], "error");
        assert_eq!(body503["components"]["pipeline"]["healthy"], false);

        // Healthy -> 200
        health.set_pipeline_status(true, "recording");
        let r200 = fetch("/healthy");
        assert!(r200.starts_with("HTTP/1.1 200 OK"), "r200={r200}");
        let body200: Value = serde_json::from_str(r200.split("\r\n\r\n").nth(1).unwrap()).unwrap();
        assert_eq!(body200["status"], "ok");

        // Unknown routes (including prefix collision /healthyfoo) -> 404
        let r404 = fetch("/other");
        assert!(r404.starts_with("HTTP/1.1 404 Not Found"), "r404={r404}");
        let r404_prefix = fetch("/healthyfoo");
        assert!(
            r404_prefix.starts_with("HTTP/1.1 404 Not Found"),
            "r404_prefix={r404_prefix}"
        );

        stop.store(true, Ordering::Relaxed);
        let _ = handle.join();
    }

    #[test]
    fn sd_notify_to_delivers_datagram() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let sock_path = tmp.path().join("notify.sock");
        let receiver = UnixDatagram::bind(&sock_path).expect("bind unix dgram");
        receiver
            .set_read_timeout(Some(Duration::from_secs(1)))
            .unwrap();

        assert!(sd_notify_to(sock_path.to_str().unwrap(), "WATCHDOG=1"));
        let mut buf = [0u8; 64];
        let n = receiver.recv(&mut buf).expect("recv");
        assert_eq!(&buf[..n], b"WATCHDOG=1");
        assert!(!sd_notify_to("", "READY=1"));
    }

    #[test]
    fn f4_watchdog_restart_preserves_promotion_freshness_across_retries() {
        // Case 1: Never promoted yet — once stale past segment_duration_s + 10 s,
        // a watchdog restart calling `set_pipeline_status(true, "recording")` must
        // NOT wipe the freshness window or report healthy until a segment is promoted.
        let cfg = RecorderConfig {
            segment_duration_s: 1, // limit = 11_000 ms
            ..Default::default()
        };
        let health = HealthState::new_from_config(&cfg);
        let limit_ms = 11_000u64;

        health.set_pipeline_status(true, "recording");
        let first_start = health.pipeline.lock().unwrap().pipeline_started_ms;
        assert_ne!(first_start, NO_TIMESTAMP_MS);

        // Simulate attempt 1 failing after exceeding freshness limit with zero promotions,
        // then attempt 2 starting later after initial start.
        health.set_pipeline_status(false, "error: device hung");
        health.pipeline.lock().unwrap().pipeline_started_ms = 0;
        std::thread::sleep(Duration::from_millis(5));
        health.set_pipeline_status(true, "recording");

        // `pipeline_started_ms` must NOT have been reset forward to `now` when already set,
        // and querying at t = 15_000 ms must remain unhealthy with true age 15.0 s.
        assert_eq!(
            health.pipeline.lock().unwrap().pipeline_started_ms,
            0,
            "watchdog restart must not reset pipeline_started_ms"
        );
        let (ok, active, details, age) = health.effective_status_at(limit_ms + 4_000);
        assert!(
            !ok && !active,
            "restart without promotion must stay unhealthy (ok={ok}, active={active}, details={details})"
        );
        assert_eq!(age, Some(15.0));

        // Case 2: Previously promoted at t = 5_000 ms, then stalled & restarted at t = 20_000 ms.
        {
            let mut g = health.pipeline.lock().unwrap();
            g.last_promoted_ms = 5_000;
            g.last_raw_promoted_ms = 5_000;
            g.last_processed_promoted_ms = 5_000;
        }
        health.set_pipeline_status(false, "error: write failed");
        health.set_pipeline_status(true, "recording");

        assert_eq!(
            health.pipeline.lock().unwrap().last_promoted_ms,
            5_000,
            "watchdog restart must not wipe last_promoted_ms"
        );
        let (ok, active, details, age) = health.effective_status_at(5_000 + limit_ms + 2_000);
        assert!(
            !ok && !active,
            "stale after restart must stay unhealthy: {details}"
        );
        assert!(
            details.contains("last segment promoted"),
            "details={details}"
        );
        assert_eq!(age, Some(13.0));

        // Only actual promotions on enabled streams recover health.
        let recovered_at = 5_000 + limit_ms + 2_000;
        {
            let mut g = health.pipeline.lock().unwrap();
            g.last_promoted_ms = recovered_at;
            g.last_raw_promoted_ms = recovered_at;
            g.last_processed_promoted_ms = recovered_at;
        }
        let (ok, active, _, age) = health.effective_status_at(recovered_at);
        assert!(ok && active);
        assert_eq!(age, Some(0.0));
    }

    #[test]
    fn rev2_f1_dual_stream_health_stays_unhealthy_when_processed_stalls() {
        let cfg = RecorderConfig {
            segment_duration_s: 1, // freshness limit = 11_000 ms
            raw_enabled: true,
            processed_enabled: true,
            ..Default::default()
        };
        let health = HealthState::new_from_config(&cfg);
        let limit_ms = 11_000u64;

        health.set_pipeline_status(true, "recording");
        {
            let mut g = health.pipeline.lock().unwrap();
            g.pipeline_started_ms = 0;
            // `raw` promotes continuously, while `processed` never promotes.
            g.last_raw_promoted_ms = limit_ms + 500;
            g.last_promoted_ms = limit_ms + 500;
        }

        let (ok, active, details, age) = health.effective_status_at(limit_ms + 1_000);
        assert!(
            !ok && !active,
            "dual-stream health must be unhealthy when processed never promotes: {details}"
        );
        assert!(
            details.contains("processed"),
            "stale details should name the lagging stream: {details}"
        );
        assert_eq!(age, Some(12.0));

        // Once `processed` also promotes, health recovers.
        health.pipeline.lock().unwrap().last_processed_promoted_ms = limit_ms + 1_000;
        let (ok, active, _, age) = health.effective_status_at(limit_ms + 1_000);
        assert!(ok && active);
        assert_eq!(age, Some(0.5));
    }

    #[test]
    fn rev2_f5_healthy_http_status_and_json_body_never_disagree() {
        let health = HealthState::new(OutputFormat::Flac);
        // Set initial state into the exact set (`recording` / `error`) toggled by the flipper
        // so Request #0 cannot observe the pre-start `"starting"` text before the flipper runs.
        health.set_pipeline_status(false, "error");
        let stop = Arc::new(AtomicBool::new(false));
        let (port, srv) =
            spawn_health_server_bound("127.0.0.1", 0, Arc::clone(&health), Arc::clone(&stop))
                .expect("bind");

        let flip_stop = Arc::new(AtomicBool::new(false));
        let flip_health = Arc::clone(&health);
        let flip_flag = Arc::clone(&flip_stop);
        let flipper = thread::spawn(move || {
            let mut state = false;
            while !flip_flag.load(Ordering::Relaxed) {
                state = !state;
                flip_health.set_pipeline_status(state, if state { "recording" } else { "error" });
            }
        });

        let mut mismatches = 0usize;
        for _ in 0..40 {
            let mut s = TcpStream::connect(("127.0.0.1", port)).expect("connect");
            s.write_all(b"GET /healthy HTTP/1.1\r\nHost: localhost\r\n\r\n")
                .unwrap();
            let mut resp = String::new();
            s.read_to_string(&mut resp).unwrap();
            let is_200 = resp.starts_with("HTTP/1.1 200 OK");
            let is_503 = resp.starts_with("HTTP/1.1 503 Service Unavailable");
            assert!(is_200 || is_503, "unexpected status line: {resp}");
            let body: Value = serde_json::from_str(resp.split("\r\n\r\n").nth(1).unwrap()).unwrap();
            let expected_status = if is_200 { "ok" } else { "error" };
            let expected_details = if is_200 { "recording" } else { "error" };
            if body["status"] != expected_status
                || body["components"]["pipeline"]["healthy"] != is_200
                || body["components"]["pipeline"]["details"] != expected_details
            {
                mismatches += 1;
            }
        }

        flip_stop.store(true, Ordering::Relaxed);
        stop.store(true, Ordering::Relaxed);
        let _ = flipper.join();
        let _ = srv.join();

        assert_eq!(
            mismatches, 0,
            "HTTP /healthy status code and JSON body disagreed {mismatches} times across 40 concurrent requests"
        );

        // Also verify single-timestamp agreement right across a promotion-staleness boundary.
        let cfg = RecorderConfig {
            segment_duration_s: 1, // limit = 11_000 ms
            ..Default::default()
        };
        let boundary = HealthState::new_from_config(&cfg);
        boundary.set_pipeline_status(true, "recording");
        let start = boundary.pipeline.lock().unwrap().pipeline_started_ms;
        for (ts, expected_ok, expected_status) in [
            (start + 11_000, true, "ok"),
            (start + 11_001, false, "error"),
        ] {
            let (ok, payload) = boundary.health_response_at(ts);
            assert_eq!(ok, expected_ok);
            assert_eq!(payload["status"], expected_status);
            assert_eq!(payload["components"]["pipeline"]["healthy"], expected_ok);
        }
    }

    #[test]
    fn g1_health_snapshot_is_atomic_across_status_and_promotion_updates() {
        // 1. Concurrent first `set_pipeline_status(true, "recording")` must never produce
        //    a torn snapshot where `details == "starting"` yet `last_promoted_age_s` is Some.
        for _ in 0..2_000 {
            let h = HealthState::new(OutputFormat::Flac);
            let h_writer = Arc::clone(&h);
            let t = thread::spawn(move || {
                h_writer.set_pipeline_status(true, "recording");
            });
            loop {
                let (ok, _active, details, age) = h.effective_status_at(h.elapsed_ms());
                if details == "starting" {
                    assert!(
                        !ok && age.is_none(),
                        "torn snapshot: details='starting' paired with ok={ok}, age={age:?}"
                    );
                } else {
                    assert!(
                        ok && details == "recording" && age.is_some(),
                        "torn snapshot: details={details:?}, ok={ok}, age={age:?}"
                    );
                    break;
                }
            }
            let _ = t.join();
        }
    }

    #[test]
    fn c4_heartbeat_reports_dropped_gap_markers_counter() {
        let health = HealthState::new(OutputFormat::Flac);
        let stats = RecordingStats::new(300.0, 300.0);
        let beat0 = health.heartbeat_json("mic-c4", 10.0, &stats, json!({}));
        assert_eq!(
            beat0["meta"]["recording"]["dropped_gap_markers"].as_u64(),
            Some(0),
            "heartbeat status must expose dropped_gap_markers counter: {beat0}"
        );
        health.set_dropped_gap_markers(7);
        let beat7 = health.heartbeat_json("mic-c4", 10.0, &stats, json!({}));
        assert_eq!(
            beat7["meta"]["recording"]["dropped_gap_markers"].as_u64(),
            Some(7),
            "heartbeat status must reflect updated dropped_gap_markers count: {beat7}"
        );
    }
}
