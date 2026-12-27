//! Clock synchronization check (`adjtimex(2)`) and pure-Rust UTC formatting.

use std::time::{SystemTime, UNIX_EPOCH};

/// Maximum kernel `maxerror` (microseconds) considered synchronized (16 s).
/// Matches `services/recorder/src/silvasonic/recorder/clock.py`.
pub const MAX_ERROR_US: libc::c_long = 16_000_000;

/// Pure evaluation of kernel `adjtimex(2)` return code and `maxerror`.
pub fn is_timex_synced(rc: libc::c_int, maxerror: libc::c_long) -> bool {
    if rc < 0 || rc == libc::TIME_ERROR {
        return false;
    }
    maxerror < MAX_ERROR_US
}

/// Return `true` if the kernel reports a synchronized wall clock.
///
/// Uses a read-only `adjtimex(2)` call (`modes = 0`). Fails closed (`false`)
/// if the syscall fails, returns `TIME_ERROR`, or `maxerror >= 16 s`.
pub fn is_clock_synced() -> bool {
    // SAFETY: `libc::timex` is a plain C struct; zero-initialization sets `modes = 0`
    // (read-only query, requires no privileges).
    let mut tx: libc::timex = unsafe { std::mem::zeroed() };
    let rc = unsafe { libc::adjtimex(&mut tx) };
    is_timex_synced(rc, tx.maxerror)
}

/// Current UTC Unix timestamp as `(seconds, microseconds)`.
pub fn now_utc_parts() -> (i64, u32) {
    match SystemTime::now().duration_since(UNIX_EPOCH) {
        Ok(dur) => (dur.as_secs() as i64, dur.subsec_micros()),
        Err(_) => (0, 0),
    }
}

/// Read `CLOCK_MONOTONIC` in microseconds (NTP-frequency-steered, never steps).
pub fn now_monotonic_us() -> i128 {
    // SAFETY: `libc::timespec` is a plain C struct; `CLOCK_MONOTONIC` is read-only.
    let mut ts: libc::timespec = unsafe { std::mem::zeroed() };
    let rc = unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut ts) };
    if rc != 0 {
        return 0;
    }
    i128::from(ts.tv_sec)
        .saturating_mul(1_000_000)
        .saturating_add(i128::from(ts.tv_nsec) / 1_000)
}

/// Read `(wall_secs, wall_micros, mono_us)` together with minimal skew by
/// bracketing `CLOCK_REALTIME` between two `CLOCK_MONOTONIC` reads.
pub fn now_wall_and_monotonic_us() -> (i64, u32, i128) {
    for _ in 0..2 {
        let m1 = now_monotonic_us();
        let (ws, wus) = now_utc_parts();
        let m2 = now_monotonic_us();
        if m2 >= m1 && (m2 - m1) <= 1_000 {
            return (ws, wus, m1 + (m2 - m1) / 2);
        }
    }
    let m1 = now_monotonic_us();
    let (ws, wus) = now_utc_parts();
    let m2 = now_monotonic_us();
    let mono = if m2 >= m1 { m1 + (m2 - m1) / 2 } else { m1 };
    (ws, wus, mono)
}

/// Convert Unix days since 1970-01-01 to `(year, month, day)` in the proleptic
/// Gregorian calendar (Howard Hinnant's civil-from-days algorithm).
fn civil_from_days(z: i64) -> (i32, u32, u32) {
    let z = z + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64; // [0, 146096]
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365; // [0, 399]
    let y = (yoe as i64) + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100); // [0, 365]
    let mp = (5 * doy + 2) / 153; // [0, 11]
    let d = doy - (153 * mp + 2) / 5 + 1; // [1, 31]
    let m = if mp < 10 { mp + 3 } else { mp - 9 }; // [1, 12]
    let year = (y + if m <= 2 { 1 } else { 0 }) as i32;
    (year, m as u32, d as u32)
}

fn unix_secs_to_ymdhms(unix_secs: i64) -> (i32, u32, u32, u32, u32, u32) {
    let days = unix_secs.div_euclid(86_400);
    let secs_of_day = unix_secs.rem_euclid(86_400) as u32;
    let (year, month, day) = civil_from_days(days);
    let hour = secs_of_day / 3600;
    let minute = (secs_of_day % 3600) / 60;
    let second = secs_of_day % 60;
    (year, month, day, hour, minute, second)
}

/// Format Unix seconds as a Silvasonic segment filename timestamp:
/// `YYYY-MM-DDTHH-MM-SSZ`.
pub fn format_segment_stamp(unix_secs: i64) -> String {
    let (y, mo, d, h, mi, s) = unix_secs_to_ymdhms(unix_secs);
    format!("{y:04}-{mo:02}-{d:02}T{h:02}-{mi:02}-{s:02}Z")
}

/// Format `(unix_secs, micros)` as RFC 3339 UTC: `YYYY-MM-DDTHH:MM:SS.ffffffZ`.
pub fn format_rfc3339(unix_secs: i64, micros: u32) -> String {
    let (y, mo, d, h, mi, s) = unix_secs_to_ymdhms(unix_secs);
    format!("{y:04}-{mo:02}-{d:02}T{h:02}:{mi:02}:{s:02}.{micros:06}Z")
}

/// Format Unix seconds as `HH:MM:SS` for development console logs.
pub fn format_hms(unix_secs: i64) -> String {
    let (_, _, _, h, mi, s) = unix_secs_to_ymdhms(unix_secs);
    format!("{h:02}:{mi:02}:{s:02}")
}

/// Convert `(year, month, day)` in the proleptic Gregorian calendar to Unix days
/// since 1970-01-01 (Howard Hinnant's days-from-civil algorithm).
fn days_from_civil(year: i32, month: u32, day: u32) -> i64 {
    let y = i64::from(year) - if month <= 2 { 1 } else { 0 };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = (y - era * 400) as u64; // [0, 399]
    let m = u64::from(month);
    let d = u64::from(day);
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + d - 1; // [0, 365]
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy; // [0, 146096]
    era * 146_097 + (doe as i64) - 719_468
}

/// Parse an RFC 3339 UTC timestamp (`YYYY-MM-DDTHH:MM:SS[.ffffff]Z`) into Unix seconds.
pub fn parse_rfc3339_unix_secs(s: &str) -> Option<i64> {
    if !s.is_ascii() {
        return None;
    }
    let core = s.strip_suffix('Z')?;
    let base = core.split('.').next()?;
    let b = base.as_bytes();
    if b.len() != 19
        || b[4] != b'-'
        || b[7] != b'-'
        || b[10] != b'T'
        || b[13] != b':'
        || b[16] != b':'
    {
        return None;
    }
    let year: i32 = base[0..4].parse().ok()?;
    let month: u32 = base[5..7].parse().ok()?;
    let day: u32 = base[8..10].parse().ok()?;
    let hour: u32 = base[11..13].parse().ok()?;
    let minute: u32 = base[14..16].parse().ok()?;
    let second: u32 = base[17..19].parse().ok()?;
    if !(1..=12).contains(&month)
        || !(1..=31).contains(&day)
        || hour > 23
        || minute > 59
        || second > 59
    {
        return None;
    }
    let days = days_from_civil(year, month, day);
    Some(days * 86_400 + i64::from(hour) * 3600 + i64::from(minute) * 60 + i64::from(second))
}

/// Current UTC time formatted as RFC 3339 with microsecond precision.
pub fn now_rfc3339() -> String {
    let (secs, micros) = now_utc_parts();
    format_rfc3339(secs, micros)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn formats_known_utc_timestamps_and_hms() {
        assert_eq!(format_segment_stamp(0), "1970-01-01T00-00-00Z");
        assert_eq!(format_segment_stamp(1_765_310_400), "2025-12-09T20-00-00Z");
        // Leap day 2024-02-29T23:59:59Z
        assert_eq!(format_segment_stamp(1_709_251_199), "2024-02-29T23-59-59Z");
        assert_eq!(
            format_rfc3339(1_709_251_199, 42),
            "2024-02-29T23:59:59.000042Z"
        );
        assert_eq!(format_hms(1_709_251_199), "23:59:59");
        assert_eq!(format_hms(3661), "01:01:01");
        assert_eq!(
            parse_rfc3339_unix_secs("1970-01-01T00:00:00.000000Z"),
            Some(0)
        );
        assert_eq!(
            parse_rfc3339_unix_secs("2025-12-09T20:00:00.000000Z"),
            Some(1_765_310_400)
        );
        assert_eq!(
            parse_rfc3339_unix_secs("2024-02-29T23:59:59.000042Z"),
            Some(1_709_251_199)
        );
        assert_eq!(parse_rfc3339_unix_secs("not-a-timestamp"), None);
    }

    #[test]
    fn evaluates_adjtimex_sync_thresholds_accurately() {
        assert!(is_timex_synced(0, 0));
        assert!(is_timex_synced(0, MAX_ERROR_US - 1));
        assert!(!is_timex_synced(0, MAX_ERROR_US));
        assert!(!is_timex_synced(0, MAX_ERROR_US + 1));
        assert!(!is_timex_synced(-1, 0));
        assert!(!is_timex_synced(libc::TIME_ERROR, 0));
    }

    #[test]
    fn reads_monotonic_and_wall_clocks_consistently() {
        let (ws1, wus1, m1) = now_wall_and_monotonic_us();
        let (ws2, wus2, m2) = now_wall_and_monotonic_us();
        assert!(wus1 < 1_000_000 && wus2 < 1_000_000);
        assert!(ws1 > 0 && ws2 >= ws1);
        assert!(m1 > 0 && m2 >= m1);
    }
}
