//! Minimal safe-Rust systemd `sd_notify(3)` client (ADR-0042 §2.4, §2.10).
//!
//! Sends datagrams to `NOTIFY_SOCKET` supporting both filesystem paths (leading `/`)
//! and Linux abstract namespace sockets (leading `@`). Returns `false` cleanly when
//! `NOTIFY_SOCKET` is absent, blank, or unreachable.

use std::env;
use std::os::linux::net::SocketAddrExt;
use std::os::unix::net::{SocketAddr, UnixDatagram};
use std::time::Duration;

pub const NOTIFY_SOCKET_ENV: &str = "NOTIFY_SOCKET";

const SEND_TIMEOUT: Duration = Duration::from_millis(500);

/// Send a raw `sd_notify` payload string to `NOTIFY_SOCKET`.
pub fn notify(state: &str) -> bool {
    let Ok(addr) = env::var(NOTIFY_SOCKET_ENV) else {
        return false;
    };
    notify_to(&addr, state)
}

/// Send a raw `sd_notify` payload string to an explicit address string.
pub fn notify_to(addr: &str, state: &str) -> bool {
    let target = if let Some(rest) = addr.strip_prefix('@') {
        if rest.is_empty() {
            return false;
        }
        match SocketAddr::from_abstract_name(rest.as_bytes()) {
            Ok(sock_addr) => sock_addr,
            Err(_) => return false,
        }
    } else if addr.starts_with('/') && addr.len() >= 2 {
        match SocketAddr::from_pathname(addr) {
            Ok(sock_addr) => sock_addr,
            Err(_) => return false,
        }
    } else {
        return false;
    };

    let Ok(sock) = UnixDatagram::unbound() else {
        return false;
    };
    let _ = sock.set_write_timeout(Some(SEND_TIMEOUT));
    sock.send_to_addr(state.as_bytes(), &target).is_ok()
}

/// Return `true` when `NOTIFY_SOCKET` is set to a non-whitespace value.
pub fn is_notify_socket_configured() -> bool {
    env::var(NOTIFY_SOCKET_ENV)
        .map(|val| !val.trim().is_empty())
        .unwrap_or(false)
}

/// Send `READY=1`.
pub fn ready() -> bool {
    notify("READY=1")
}

/// Send `STOPPING=1`.
pub fn stopping() -> bool {
    notify("STOPPING=1")
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::TempDir;

    #[test]
    fn sends_ready_and_stopping_to_unix_datagram_socket() {
        let dir = TempDir::new().expect("temp dir");
        let path = dir.path().join("notify.sock");
        let receiver = UnixDatagram::bind(&path).expect("bind notify receiver");
        receiver
            .set_read_timeout(Some(Duration::from_secs(2)))
            .expect("set timeout");

        assert!(notify_to(path.to_str().expect("utf8 path"), "READY=1"));
        assert!(notify_to(path.to_str().expect("utf8 path"), "STOPPING=1"));

        let mut buf = [0u8; 64];
        let n1 = receiver.recv(&mut buf).expect("recv READY=1");
        assert_eq!(&buf[..n1], b"READY=1");
        let n2 = receiver.recv(&mut buf).expect("recv STOPPING=1");
        assert_eq!(&buf[..n2], b"STOPPING=1");
    }

    #[test]
    fn rejects_empty_or_invalid_addresses() {
        assert!(!notify_to("", "READY=1"));
        assert!(!notify_to("@", "READY=1"));
        assert!(!notify_to("/", "READY=1"));
        assert!(!notify_to("relative.sock", "READY=1"));
    }
}
