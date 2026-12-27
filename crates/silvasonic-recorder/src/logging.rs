//! Structured JSON / console logger compatible with `LogForwarder` (ADR-0022).
//!
//! When `SILVASONIC_DEVELOPMENT_MODE` is `"false"` (or unset), emits one
//! compact JSON object per line on stdout with `"timestamp"`, `"level"`,
//! `"event"`, and arbitrary key-value fields. `LogForwarder._parse_log_line`
//! and `services/api/src/silvasonic/api/logs.py` parse this format directly.

use std::io::{self, Write};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;

use serde_json::{Map, Value};

use crate::clock::{format_hms, format_rfc3339, now_utc_parts};

static DEV_MODE: AtomicBool = AtomicBool::new(false);
static STDOUT_LOCK: Mutex<()> = Mutex::new(());

#[cfg(test)]
thread_local! {
    static TEST_LOG_SINK: std::cell::RefCell<Option<Vec<Value>>> = const { std::cell::RefCell::new(None) };
}

/// Capture structured JSON log objects emitted on the current thread during `f`.
#[cfg(test)]
pub(crate) fn capture_thread_logs<R, F: FnOnce() -> R>(f: F) -> (R, Vec<Value>) {
    TEST_LOG_SINK.with(|sink| {
        *sink.borrow_mut() = Some(Vec::new());
    });
    struct Reset;
    impl Drop for Reset {
        fn drop(&mut self) {
            TEST_LOG_SINK.with(|sink| {
                *sink.borrow_mut() = None;
            });
        }
    }
    let _reset = Reset;
    let out = f();
    let logs = TEST_LOG_SINK.with(|sink| sink.borrow_mut().take().unwrap_or_default());
    (out, logs)
}

/// Configure console (`development_mode = true`) vs JSON (`false`) logging.
pub fn init(development_mode: bool) {
    DEV_MODE.store(development_mode, Ordering::Relaxed);
}

/// Format one structured log line (pure helper for testing).
pub fn format_log_line(
    dev_mode: bool,
    secs: i64,
    micros: u32,
    level: &str,
    event: &str,
    fields: &[(&str, Value)],
) -> String {
    if dev_mode {
        let mut s = format!("{} [{:<9}] {}", format_hms(secs), level, event);
        for (k, v) in fields {
            s.push(' ');
            s.push_str(k);
            s.push('=');
            match v {
                Value::String(text) => s.push_str(text),
                other => s.push_str(&other.to_string()),
            }
        }
        s
    } else {
        let mut map = Map::with_capacity(fields.len() + 3);
        map.insert(
            "timestamp".to_string(),
            Value::String(format_rfc3339(secs, micros)),
        );
        map.insert("level".to_string(), Value::String(level.to_string()));
        map.insert("event".to_string(), Value::String(event.to_string()));
        for (k, v) in fields {
            map.insert((*k).to_string(), v.clone());
        }
        Value::Object(map).to_string()
    }
}

/// Emit a structured log line on stdout.
///
/// Never call this from the real-time ALSA capture hot loop.
pub fn log_event(level: &str, event: &str, fields: &[(&str, Value)]) {
    let (secs, micros) = now_utc_parts();
    #[cfg(test)]
    {
        let captured = TEST_LOG_SINK.with(|sink| {
            if let Some(buf) = sink.borrow_mut().as_mut() {
                let mut map = Map::with_capacity(fields.len() + 3);
                map.insert(
                    "timestamp".to_string(),
                    Value::String(format_rfc3339(secs, micros)),
                );
                map.insert("level".to_string(), Value::String(level.to_string()));
                map.insert("event".to_string(), Value::String(event.to_string()));
                for (k, v) in fields {
                    map.insert((*k).to_string(), v.clone());
                }
                buf.push(Value::Object(map));
                true
            } else {
                false
            }
        });
        if captured {
            return;
        }
    }
    let line = format_log_line(
        DEV_MODE.load(Ordering::Relaxed),
        secs,
        micros,
        level,
        event,
        fields,
    );

    let _guard = STDOUT_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let mut out = io::stdout().lock();
    let _ = writeln!(out, "{line}");
    let _ = out.flush();
}

pub fn debug(event: &str, fields: &[(&str, Value)]) {
    log_event("debug", event, fields);
}

pub fn info(event: &str, fields: &[(&str, Value)]) {
    log_event("info", event, fields);
}

pub fn warning(event: &str, fields: &[(&str, Value)]) {
    log_event("warning", event, fields);
}

pub fn error(event: &str, fields: &[(&str, Value)]) {
    log_event("error", event, fields);
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn formats_json_and_console_log_lines() {
        let json_line = format_log_line(
            false,
            1_765_310_400,
            123,
            "info",
            "segment.promoted",
            &[("stream", json!("raw")), ("total", json!(3))],
        );
        let v: Value = serde_json::from_str(&json_line).expect("valid JSON");
        assert_eq!(v["timestamp"], "2025-12-09T20:00:00.000123Z");
        assert_eq!(v["level"], "info");
        assert_eq!(v["event"], "segment.promoted");
        assert_eq!(v["stream"], "raw");
        assert_eq!(v["total"], 3);

        let dev_line = format_log_line(
            true,
            1_765_310_400,
            0,
            "warning",
            "capture.xrun",
            &[("delta", json!(2)), ("device", json!("hw:1,0"))],
        );
        assert_eq!(
            dev_line,
            "20:00:00 [warning  ] capture.xrun delta=2 device=hw:1,0"
        );
    }
}
