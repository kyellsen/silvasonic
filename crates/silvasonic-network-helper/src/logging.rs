//! Structured JSON / console logger compatible with `silvasonic-recorder` and `LogForwarder`.
//!
//! When `SILVASONIC_DEVELOPMENT_MODE` is `"false"` (anything other than `"true"`, `"1"`, or
//! `"yes"`, case-insensitively), emits one compact JSON object per line on stdout carrying
//! `"timestamp"`, `"level"`, `"service": "network-helper"`, `"event"`, and event-specific fields.
//! Nothing is written to stderr.

use std::io::{self, Write};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;

use serde_json::{Map, Value};
use time::macros::format_description;
use time::{OffsetDateTime, UtcOffset};

const SERVICE_NAME: &str = "network-helper";

static DEV_MODE: AtomicBool = AtomicBool::new(true);
static DEBUG_ENABLED: AtomicBool = AtomicBool::new(false);
static STDOUT_LOCK: Mutex<()> = Mutex::new(());

/// Configure console (`development_mode = true`) vs JSON (`false`) logging.
pub fn init(development_mode: bool) {
    DEV_MODE.store(development_mode, Ordering::Relaxed);
    let debug = std::env::var_os("SILVASONIC_LOG_LEVEL")
        .and_then(|v| v.into_string().ok())
        .is_some_and(|v| v.trim().eq_ignore_ascii_case("debug"));
    DEBUG_ENABLED.store(debug, Ordering::Relaxed);
}

/// Read `SILVASONIC_DEVELOPMENT_MODE` following the contract default (`true` when unset).
pub fn development_mode_from_env() -> bool {
    match std::env::var("SILVASONIC_DEVELOPMENT_MODE") {
        Ok(raw) => matches!(
            raw.trim().to_ascii_lowercase().as_str(),
            "true" | "1" | "yes"
        ),
        Err(_) => true,
    }
}

/// Format an `OffsetDateTime` in UTC as `YYYY-MM-DDTHH:MM:SS.ffffffZ` for structured JSON logs.
pub fn format_log_timestamp(ts: OffsetDateTime) -> String {
    let utc = ts.to_offset(UtcOffset::UTC);
    let desc =
        format_description!("[year]-[month]-[day]T[hour]:[minute]:[second].[subsecond digits:6]Z");
    utc.format(desc)
        .unwrap_or_else(|_| "1970-01-01T00:00:00.000000Z".to_string())
}

/// Format an `OffsetDateTime` in UTC as `HH:MM:SS` for development console logs.
pub fn format_hms(ts: OffsetDateTime) -> String {
    let utc = ts.to_offset(UtcOffset::UTC);
    let desc = format_description!("[hour]:[minute]:[second]");
    utc.format(desc).unwrap_or_else(|_| "00:00:00".to_string())
}

/// Format one structured log line (pure helper for unit tests).
pub fn format_log_line(
    dev_mode: bool,
    ts: OffsetDateTime,
    level: &str,
    event: &str,
    fields: &[(&str, Value)],
) -> String {
    if dev_mode {
        let mut s = format!("{} [{:<9}] {}", format_hms(ts), level, event);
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
        let mut map = Map::with_capacity(fields.len() + 4);
        map.insert(
            "timestamp".to_string(),
            Value::String(format_log_timestamp(ts)),
        );
        map.insert("level".to_string(), Value::String(level.to_string()));
        map.insert(
            "service".to_string(),
            Value::String(SERVICE_NAME.to_string()),
        );
        map.insert("event".to_string(), Value::String(event.to_string()));
        for (k, v) in fields {
            map.insert((*k).to_string(), v.clone());
        }
        Value::Object(map).to_string()
    }
}

/// Emit a structured log line on stdout.
pub fn log_event(level: &str, event: &str, fields: &[(&str, Value)]) {
    let line = format_log_line(
        DEV_MODE.load(Ordering::Relaxed),
        OffsetDateTime::now_utc(),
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
    if DEBUG_ENABLED.load(Ordering::Relaxed) {
        log_event("debug", event, fields);
    }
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
        let ts = OffsetDateTime::from_unix_timestamp_nanos(1_765_310_400_000_123_000)
            .expect("valid timestamp");
        let json_line = format_log_line(
            false,
            ts,
            "info",
            "network_helper.listening",
            &[
                ("socket", json!("/run/test.sock")),
                ("mode", json!("0o660")),
            ],
        );
        let v: Value = serde_json::from_str(&json_line).expect("valid JSON");
        assert_eq!(v["timestamp"], "2025-12-09T20:00:00.000123Z");
        assert_eq!(v["level"], "info");
        assert_eq!(v["service"], "network-helper");
        assert_eq!(v["event"], "network_helper.listening");
        assert_eq!(v["socket"], "/run/test.sock");
        assert_eq!(v["mode"], "0o660");

        let dev_line = format_log_line(
            true,
            ts,
            "warning",
            "network_helper.peer_rejected",
            &[("peer_uid", json!(1000))],
        );
        assert_eq!(
            dev_line,
            "20:00:00 [warning  ] network_helper.peer_rejected peer_uid=1000"
        );
    }
}
