//! Zero-network host telemetry (`/proc/self` + `statvfs`) and systemd `sd_notify` (N-2).
//!
//! HTTP `/healthy` and Redis RESP2 heartbeat publishing have been removed (ADR-0042, N-2):
//! health reporting lives strictly in `<runtime>/<instance_id>/status.json` (`status.rs`)
//! and `sd_notify` (`READY=1`, `WATCHDOG=1`, `WATCHDOG_USEC=`, `STOPPING=1`).

use std::env;
use std::fs;
use std::os::unix::net::UnixDatagram;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use serde_json::{json, Map, Value};

use crate::contracts::is_valid_instance_id;

/// Validate `instance_id` for `SILVASONIC_RUNTIME_PATH/<instance_id>/status.json`.
///
/// Mirrors `silvasonic.core.runtime_status.status_dir_name` (`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`).
pub fn status_dir_name(instance_id: &str) -> Option<&str> {
    if is_valid_instance_id(instance_id) {
        Some(instance_id)
    } else {
        None
    }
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

/// Recommended `WATCHDOG=1` ping interval for a given watchdog timeout duration
/// (`timeout / 3`, clamped to `[200ms, 10s]`).
pub fn watchdog_ping_interval_for(watchdog_timeout: Duration) -> Duration {
    (watchdog_timeout / 3).clamp(Duration::from_millis(200), Duration::from_secs(10))
}

/// Recommended `WATCHDOG=1` ping interval derived from systemd's `WATCHDOG_USEC`
/// (`WATCHDOG_USEC / 3`, bounded to `[200ms, 10s]`; defaults to `10s` when unset, matching
/// the 60 s standby watchdog timeout).
pub fn sd_watchdog_ping_interval() -> Duration {
    match env::var("WATCHDOG_USEC")
        .ok()
        .and_then(|v| v.trim().parse::<u64>().ok())
        .filter(|&us| us > 0)
    {
        Some(usec) => watchdog_ping_interval_for(Duration::from_micros(usec)),
        None => Duration::from_secs(10),
    }
}

/// Lightweight `/proc/self` + `statvfs` collector matching `ProcessResources`.
pub struct ResourceCollector {
    storage_probe_path: PathBuf,
    prev_cpu_ticks: u64,
    prev_time: Instant,
    ticks_per_sec: f64,
    page_size: u64,
}

impl ResourceCollector {
    pub fn new(storage_probe_path: PathBuf) -> Self {
        let ticks_per_sec = unsafe { libc::sysconf(libc::_SC_CLK_TCK) }.max(1) as f64;
        let page_size = unsafe { libc::sysconf(libc::_SC_PAGESIZE) }.max(4096) as u64;
        Self {
            storage_probe_path,
            prev_cpu_ticks: read_proc_cpu_ticks().unwrap_or(0),
            prev_time: Instant::now(),
            ticks_per_sec,
            page_size,
        }
    }

    pub fn set_storage_probe_path(&mut self, path: PathBuf) {
        self.storage_probe_path = path;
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

        if let Some((used_gb, total_gb, pct)) = collect_disk_usage(&self.storage_probe_path) {
            map.insert("storage_used_gb".to_string(), json!(used_gb));
            map.insert("storage_total_gb".to_string(), json!(total_gb));
            map.insert("storage_percent".to_string(), json!(pct));
        }

        Value::Object(map)
    }
}

/// Collect process-local resource metrics from `/proc/self` only, without acquiring any
/// mutex or calling `statvfs` on the data filesystem (A-2 exit path & lock-contention fallback).
pub fn collect_proc_only_resources() -> Value {
    let page_size = unsafe { libc::sysconf(libc::_SC_PAGESIZE) }.max(4096) as u64;
    let memory_mb = read_proc_rss_pages()
        .map(|pages| {
            let mb = (pages as f64 * page_size as f64) / (1024.0 * 1024.0);
            (mb * 100.0).round() / 100.0
        })
        .unwrap_or(0.0);
    let num_threads = read_proc_threads().unwrap_or(1);
    let mut map = Map::new();
    map.insert("memory_mb".to_string(), json!(memory_mb));
    map.insert("num_threads".to_string(), json!(num_threads));
    Value::Object(map)
}

fn read_proc_cpu_ticks() -> Option<u64> {
    let stat = fs::read_to_string("/proc/self/stat").ok()?;
    let after_comm = stat.rsplit_once(") ")?.1;
    let fields: Vec<&str> = after_comm.split_whitespace().collect();
    let utime = fields.get(11)?.parse::<u64>().ok()?;
    let stime = fields.get(12)?.parse::<u64>().ok()?;
    Some(utime.saturating_add(stime))
}

fn read_proc_rss_pages() -> Option<u64> {
    let statm = fs::read_to_string("/proc/self/statm").ok()?;
    statm.split_whitespace().nth(1)?.parse::<u64>().ok()
}

fn read_proc_threads() -> Option<u64> {
    let status = fs::read_to_string("/proc/self/status").ok()?;
    for line in status.lines() {
        if let Some(rest) = line.strip_prefix("Threads:") {
            return rest.trim().parse::<u64>().ok();
        }
    }
    None
}

fn collect_disk_usage(path: &Path) -> Option<(f64, f64, f64)> {
    use std::ffi::CString;
    let probe = if path.exists() {
        path
    } else {
        path.parent().unwrap_or_else(|| Path::new("/"))
    };
    let c_path = CString::new(probe.to_string_lossy().as_bytes()).ok()?;
    let mut vfs: libc::statvfs = unsafe { std::mem::zeroed() };
    let rc = unsafe { libc::statvfs(c_path.as_ptr(), &mut vfs) };
    if rc != 0 {
        return None;
    }
    let frsize = vfs.f_frsize;
    let total = vfs.f_blocks.saturating_mul(frsize);
    if total == 0 {
        return None;
    }
    let free = vfs.f_bavail.saturating_mul(frsize);
    let used = total.saturating_sub(free);
    let gb = 1024.0 * 1024.0 * 1024.0;
    let total_gb = ((total as f64 / gb) * 100.0).round() / 100.0;
    let used_gb = ((used as f64 / gb) * 100.0).round() / 100.0;
    let pct = ((used as f64 / total as f64) * 100.0 * 10.0).round() / 10.0;
    Some((used_gb, total_gb, pct))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn status_dir_name_matches_core_contract() {
        assert_eq!(
            status_dir_name("0869-0389-00000000CAFE"),
            Some("0869-0389-00000000CAFE")
        );
        assert_eq!(
            status_dir_name("19f7-0003-port1-3.2"),
            Some("19f7-0003-port1-3.2")
        );
        assert_eq!(status_dir_name(""), None);
        assert_eq!(status_dir_name(".."), None);
        assert_eq!(status_dir_name("../etc"), None);
        assert_eq!(status_dir_name(".hidden"), None);
        assert_eq!(status_dir_name("a/b"), None);
        assert_eq!(status_dir_name(&"a".repeat(129)), None);
        assert!(status_dir_name(&"a".repeat(128)).is_some());
    }

    #[test]
    fn sd_notify_to_delivers_datagram() {
        let tmp = tempfile::tempdir().unwrap();
        let sock_path = tmp.path().join("notify.sock");
        let server = UnixDatagram::bind(&sock_path).unwrap();
        server
            .set_read_timeout(Some(Duration::from_secs(1)))
            .unwrap();

        assert!(sd_notify_to(sock_path.to_str().unwrap(), "READY=1"));
        let mut buf = [0u8; 64];
        let (n, _) = server.recv_from(&mut buf).unwrap();
        assert_eq!(&buf[..n], b"READY=1");
    }

    #[test]
    fn resource_collector_returns_basic_metrics() {
        let tmp = tempfile::tempdir().unwrap();
        let mut rc = ResourceCollector::new(tmp.path().to_path_buf());
        let val = rc.collect();
        assert!(val["memory_mb"].as_f64().is_some());
        assert!(val["num_threads"].as_u64().unwrap_or(0) >= 1);
    }
}
