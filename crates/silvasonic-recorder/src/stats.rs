//! Two-phase recording statistics matching `services/recorder/.../recording_stats.py`.

use std::collections::HashMap;
use std::sync::Mutex;
use std::time::Instant;

use serde_json::{json, Map, Value};

use crate::logging;

#[derive(Default)]
struct Inner {
    total_promoted: u64,
    total_bytes: u64,
    total_errors: u64,
    total_not_durable: u64,
    total_overruns: u64,

    interval_promoted: u64,
    interval_bytes: u64,
    interval_errors: u64,
    interval_not_durable: u64,
    interval_overruns: u64,
    interval_sync_max_s: f64,
    interval_size_min: Option<u64>,
    interval_size_max: u64,
    interval_size_sum: u64,

    stream_promoted: HashMap<String, u64>,
    stream_bytes: HashMap<String, u64>,

    total_short: HashMap<String, u64>,
    interval_short: HashMap<String, u64>,
    total_missing_s: HashMap<String, f64>,

    startup_transition_logged: bool,
    last_summary: Option<Instant>,
}

pub struct RecordingStats {
    started_at: Instant,
    startup_duration_s: f64,
    summary_interval_s: f64,
    inner: Mutex<Inner>,
}

impl RecordingStats {
    pub fn new(startup_duration_s: f64, summary_interval_s: f64) -> Self {
        Self {
            started_at: Instant::now(),
            startup_duration_s,
            summary_interval_s,
            inner: Mutex::new(Inner::default()),
        }
    }

    pub fn record_promotion(
        &self,
        stream: &str,
        filename: &str,
        file_size_bytes: u64,
        sync_s: f64,
        durable: bool,
    ) {
        let uptime_s = self.started_at.elapsed().as_secs_f64();
        let in_startup = uptime_s < self.startup_duration_s;

        let total = {
            let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            g.total_promoted += 1;
            if !durable {
                g.total_not_durable += 1;
                g.interval_not_durable += 1;
            }
            if sync_s > g.interval_sync_max_s {
                g.interval_sync_max_s = sync_s;
            }
            g.total_bytes += file_size_bytes;
            g.interval_promoted += 1;
            g.interval_bytes += file_size_bytes;
            g.interval_size_sum += file_size_bytes;
            g.interval_size_min = Some(
                g.interval_size_min
                    .map_or(file_size_bytes, |m| m.min(file_size_bytes)),
            );
            g.interval_size_max = g.interval_size_max.max(file_size_bytes);
            *g.stream_promoted.entry(stream.to_string()).or_insert(0) += 1;
            *g.stream_bytes.entry(stream.to_string()).or_insert(0) += file_size_bytes;
            g.total_promoted
        };

        if in_startup {
            logging::info(
                "segment.promoted",
                &[
                    ("stream", json!(stream)),
                    ("filename", json!(filename)),
                    ("size_bytes", json!(file_size_bytes)),
                    ("total", json!(total)),
                    ("sync_s", json!((sync_s * 1000.0).round() / 1000.0)),
                    ("durable", json!(durable)),
                ],
            );
        } else {
            self.check_phase_transition();
            self.maybe_emit_summary();
        }
    }

    pub fn record_overrun(&self, count: u64) {
        if count == 0 {
            return;
        }
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.total_overruns += count;
        g.interval_overruns += count;
    }

    pub fn record_short(&self, stream: &str, missing_s: f64) {
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        *g.total_short.entry(stream.to_string()).or_insert(0) += 1;
        *g.interval_short.entry(stream.to_string()).or_insert(0) += 1;
        *g.total_missing_s.entry(stream.to_string()).or_insert(0.0) += missing_s;
    }

    pub fn record_error(&self, stream: &str, filename: &str, detail: &str) {
        let total_errors = {
            let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            g.total_errors += 1;
            g.interval_errors += 1;
            g.total_errors
        };
        logging::error(
            "segment.promote_failed",
            &[
                ("stream", json!(stream)),
                ("filename", json!(filename)),
                ("total_errors", json!(total_errors)),
                ("error", json!(detail)),
            ],
        );
    }

    pub fn total_promoted(&self) -> u64 {
        self.inner
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .total_promoted
    }

    pub fn stream_promoted(&self, stream: &str) -> u64 {
        self.inner
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .stream_promoted
            .get(stream)
            .copied()
            .unwrap_or(0)
    }

    /// Snapshot `(raw_promoted, processed_promoted)` atomically under one lock.
    pub fn stream_promoted_counts(&self) -> (u64, u64) {
        let g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        (
            g.stream_promoted.get("raw").copied().unwrap_or(0),
            g.stream_promoted.get("processed").copied().unwrap_or(0),
        )
    }

    pub fn total_overruns(&self) -> u64 {
        self.inner
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .total_overruns
    }

    pub fn total_not_durable(&self) -> u64 {
        self.inner
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .total_not_durable
    }

    pub fn short_segments_json(&self) -> Value {
        let g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        let mut map = Map::new();
        for (stream, &count) in &g.total_short {
            let missing = g.total_missing_s.get(stream).copied().unwrap_or(0.0);
            map.insert(
                stream.clone(),
                json!({
                    "count": count,
                    "missing_s": (missing * 1000.0).round() / 1000.0,
                }),
            );
        }
        Value::Object(map)
    }

    fn check_phase_transition(&self) {
        let transition = {
            let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            if g.startup_transition_logged {
                None
            } else {
                g.startup_transition_logged = true;
                g.last_summary = Some(Instant::now());
                Some((g.total_promoted, g.total_errors))
            }
        };
        if let Some((total, errors)) = transition {
            logging::info(
                "recording.startup_phase_complete",
                &[
                    ("startup_duration_s", json!(self.startup_duration_s)),
                    ("total_promoted", json!(total)),
                    ("total_errors", json!(errors)),
                    ("summary_interval_s", json!(self.summary_interval_s)),
                ],
            );
        }
    }

    fn maybe_emit_summary(&self) {
        let now = Instant::now();
        let snapshot = {
            let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            let last = g.last_summary.unwrap_or(self.started_at);
            let elapsed = now.duration_since(last).as_secs_f64();
            if elapsed < self.summary_interval_s {
                return;
            }
            g.last_summary = Some(now);

            let snap = (
                elapsed,
                g.interval_promoted,
                g.interval_bytes,
                g.interval_errors,
                g.interval_size_min.unwrap_or(0),
                g.interval_size_max,
                g.interval_size_sum,
                g.total_promoted,
                g.total_bytes,
                g.total_errors,
                g.stream_promoted.clone(),
                g.interval_sync_max_s,
                g.interval_not_durable,
                g.total_not_durable,
                g.interval_overruns,
                g.total_overruns,
                g.interval_short.clone(),
                g.total_short.clone(),
                g.total_missing_s.clone(),
            );

            g.interval_short.clear();
            g.interval_overruns = 0;
            g.interval_not_durable = 0;
            g.interval_sync_max_s = 0.0;
            g.interval_promoted = 0;
            g.interval_bytes = 0;
            g.interval_errors = 0;
            g.interval_size_min = None;
            g.interval_size_max = 0;
            g.interval_size_sum = 0;

            snap
        };

        let (
            elapsed,
            interval_promoted,
            interval_bytes,
            interval_errors,
            size_min,
            size_max,
            size_sum,
            total_promoted,
            total_bytes,
            total_errors,
            streams,
            sync_max_s,
            interval_not_durable,
            total_not_durable,
            interval_overruns,
            total_overruns,
            interval_short,
            total_short,
            total_missing_s,
        ) = snapshot;

        let rate_mb_h = if elapsed > 0.0 {
            (interval_bytes as f64 / 1_048_576.0) / (elapsed / 3600.0)
        } else {
            0.0
        };
        let size_avg = size_sum.checked_div(interval_promoted).unwrap_or(0);
        let uptime_s = self.started_at.elapsed().as_secs_f64().round();

        logging::info(
            "recording.summary",
            &[
                ("interval_promoted", json!(interval_promoted)),
                ("interval_errors", json!(interval_errors)),
                ("interval_s", json!((elapsed * 10.0).round() / 10.0)),
                ("rate_mb_h", json!((rate_mb_h * 10.0).round() / 10.0)),
                ("size_min_bytes", json!(size_min)),
                ("size_max_bytes", json!(size_max)),
                ("size_avg_bytes", json!(size_avg)),
                ("total_promoted", json!(total_promoted)),
                ("total_bytes", json!(total_bytes)),
                ("total_errors", json!(total_errors)),
                ("uptime_s", json!(uptime_s)),
                ("streams", json!(streams)),
                ("sync_max_s", json!((sync_max_s * 1000.0).round() / 1000.0)),
                ("interval_not_durable", json!(interval_not_durable)),
                ("total_not_durable", json!(total_not_durable)),
                ("interval_overruns", json!(interval_overruns)),
                ("total_overruns", json!(total_overruns)),
                ("interval_short_segments", json!(interval_short)),
                ("total_short_segments", json!(total_short)),
                ("total_missing_s", json!(total_missing_s)),
            ],
        );
    }

    pub fn emit_final_summary(&self) {
        let g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        let uptime_s = self.started_at.elapsed().as_secs_f64().round();
        logging::info(
            "recording.final_summary",
            &[
                ("total_promoted", json!(g.total_promoted)),
                ("total_bytes", json!(g.total_bytes)),
                ("total_errors", json!(g.total_errors)),
                ("total_not_durable", json!(g.total_not_durable)),
                ("total_overruns", json!(g.total_overruns)),
                ("total_short_segments", json!(g.total_short)),
                ("total_missing_s", json!(g.total_missing_s)),
                ("uptime_s", json!(uptime_s)),
                ("streams", json!(g.stream_promoted)),
                ("stream_bytes", json!(g.stream_bytes)),
                ("pending_since_last_summary", json!(g.interval_promoted)),
                (
                    "pending_errors_since_last_summary",
                    json!(g.interval_errors),
                ),
            ],
        );
    }
}

/// Atomic point-in-time snapshot of all counters reported in `status.json` (A-4).
#[derive(Debug, Clone)]
pub struct StatsSnapshot {
    pub total_promoted: u64,
    pub total_overruns: u64,
    pub total_not_durable: u64,
    pub short_segments_json: Value,
}

impl RecordingStats {
    /// Capture all status-reported counters atomically under one mutex acquisition (A-4).
    pub fn snapshot(&self) -> StatsSnapshot {
        let g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        let mut map = Map::new();
        for (stream, &count) in &g.total_short {
            let missing = g.total_missing_s.get(stream).copied().unwrap_or(0.0);
            map.insert(
                stream.clone(),
                json!({
                    "count": count,
                    "missing_s": (missing * 1000.0).round() / 1000.0,
                }),
            );
        }
        StatsSnapshot {
            total_promoted: g.total_promoted,
            total_overruns: g.total_overruns,
            total_not_durable: g.total_not_durable,
            short_segments_json: Value::Object(map),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tracks_promotions_overruns_short_segments_and_summary_transition() {
        let stats = RecordingStats::new(0.0, 0.01);
        assert_eq!(stats.total_promoted(), 0);
        assert_eq!(stats.total_overruns(), 0);

        stats.record_promotion("raw", "seg0.flac", 1000, 0.005, true);
        stats.record_promotion("processed", "seg0.flac", 400, 0.010, false);
        assert_eq!(stats.total_promoted(), 2);

        stats.record_overrun(0);
        stats.record_overrun(3);
        assert_eq!(stats.total_overruns(), 3);

        stats.record_short("raw", 0.4567);
        stats.record_short("raw", 0.5433);
        let short = stats.short_segments_json();
        assert_eq!(short["raw"]["count"], 2);
        assert_eq!(short["raw"]["missing_s"], 1.0);

        stats.record_error("raw", "seg1.flac", "rename failed");
        std::thread::sleep(std::time::Duration::from_millis(15));
        stats.record_promotion("raw", "seg2.flac", 2000, 0.002, true);
        assert_eq!(stats.total_promoted(), 3);
        stats.emit_final_summary();
    }
}
