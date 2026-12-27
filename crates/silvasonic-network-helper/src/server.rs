//! Hardened Unix domain socket server with `SO_PEERCRED` peer authentication (§2, §3, §8).

use std::collections::HashSet;
use std::fmt;
use std::fs;
use std::os::unix::fs::{lchown, FileTypeExt, MetadataExt};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use nix::sys::stat::{umask, Mode};
use nix::unistd::Uid;
use serde_json::json;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{UnixListener, UnixSocket, UnixStream};
use tokio::task::JoinHandle;
use tokio::time::timeout;

use crate::backend::NetworkManagerBackend;
use crate::config::resolve_group_gid;
use crate::logging;
use crate::protocol::{encode_bounded_response, handle_raw_request, unreadable_response};
use crate::sd_notify;
use crate::service::NetworkHelperService;
use crate::types::MAX_MESSAGE_BYTES;

pub const DEFAULT_READ_TIMEOUT: Duration = Duration::from_secs(5);
const WRITE_TIMEOUT: Duration = Duration::from_secs(5);
const LINUX_SUN_PATH_LIMIT: usize = 108;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PeerCredentials {
    pub pid: i32,
    pub uid: u32,
    pub gid: u32,
}

/// UID/GID allowlist enforced on every accepted connection via Linux `SO_PEERCRED`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PeerPolicy {
    pub allowed_uids: Option<HashSet<u32>>,
    pub allowed_gids: Option<HashSet<u32>>,
}

impl PeerPolicy {
    pub fn is_allowed(&self, creds: PeerCredentials) -> bool {
        self.is_allowed_for_self_uid(creds, Uid::current().as_raw())
    }

    pub fn is_allowed_for_self_uid(&self, creds: PeerCredentials, self_uid: u32) -> bool {
        if self.allowed_uids.is_none() && self.allowed_gids.is_none() {
            return creds.uid == self_uid;
        }
        if let Some(uids) = &self.allowed_uids {
            if !uids.contains(&creds.uid) {
                return false;
            }
        }
        if let Some(gids) = &self.allowed_gids {
            if !gids.contains(&creds.gid) {
                return false;
            }
        }
        true
    }
}

/// Failure while hardening or binding the Unix domain socket.
#[derive(Debug, Clone)]
pub struct SocketSetupError {
    pub detail: String,
    pub group: Option<String>,
}

impl SocketSetupError {
    fn new(detail: impl Into<String>) -> Self {
        Self {
            detail: detail.into(),
            group: None,
        }
    }

    fn unknown_group(group: String, detail: String) -> Self {
        Self {
            detail,
            group: Some(group),
        }
    }
}

impl fmt::Display for SocketSetupError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.detail)
    }
}

impl std::error::Error for SocketSetupError {}

/// Validate the socket's immediate parent directory without modifying permissions (§8).
pub fn validate_socket_parent(socket_path: &Path) -> Result<(), SocketSetupError> {
    if socket_path.as_os_str().as_encoded_bytes().len() >= LINUX_SUN_PATH_LIMIT {
        return Err(SocketSetupError::new(format!(
            "Socket path exceeds Linux sun_path limit ({LINUX_SUN_PATH_LIMIT} bytes): {}",
            socket_path.display()
        )));
    }
    let Some(parent) = socket_path.parent() else {
        return Err(SocketSetupError::new(format!(
            "Socket path has no parent directory: {}",
            socket_path.display()
        )));
    };
    if parent.as_os_str().is_empty() {
        return Err(SocketSetupError::new(format!(
            "Socket path has empty parent directory: {}",
            socket_path.display()
        )));
    }

    let euid = Uid::effective().as_raw();
    let meta = match fs::symlink_metadata(parent) {
        Ok(m) => m,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
            if euid == 0 {
                return Err(SocketSetupError::new(format!(
                    "Socket parent directory does not exist (refusing to create as root): {}",
                    parent.display()
                )));
            }
            let mut ancestor = parent.parent();
            let anc_meta = loop {
                let Some(anc) = ancestor else {
                    return Err(SocketSetupError::new(format!(
                        "No existing ancestor directory for socket path: {}",
                        socket_path.display()
                    )));
                };
                match fs::symlink_metadata(anc) {
                    Ok(m) => break (anc, m),
                    Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                        ancestor = anc.parent();
                    }
                    Err(e) => {
                        return Err(SocketSetupError::new(format!(
                            "Cannot stat socket ancestor {}: {e}",
                            anc.display()
                        )));
                    }
                }
            };
            let (anc_path, anc_st) = anc_meta;
            if anc_st.file_type().is_symlink() || !anc_st.file_type().is_dir() {
                return Err(SocketSetupError::new(format!(
                    "Socket ancestor path is not a real directory: {}",
                    anc_path.display()
                )));
            }
            if anc_st.uid() != euid {
                return Err(SocketSetupError::new(format!(
                    "Refusing to create socket parent under directory owned by another user: {}",
                    anc_path.display()
                )));
            }
            fs::create_dir_all(parent).map_err(|e| {
                SocketSetupError::new(format!(
                    "Failed to create socket parent {}: {e}",
                    parent.display()
                ))
            })?;
            fs::symlink_metadata(parent).map_err(|e| {
                SocketSetupError::new(format!(
                    "Cannot stat created socket parent {}: {e}",
                    parent.display()
                ))
            })?
        }
        Err(err) => {
            return Err(SocketSetupError::new(format!(
                "Cannot stat socket parent {}: {err}",
                parent.display()
            )));
        }
    };

    if meta.file_type().is_symlink() || !meta.file_type().is_dir() {
        return Err(SocketSetupError::new(format!(
            "Socket parent path is not a real directory: {}",
            parent.display()
        )));
    }

    if euid == 0 {
        if meta.uid() != 0 {
            return Err(SocketSetupError::new(format!(
                "Refusing to bind socket in non-root-owned directory: {}",
                parent.display()
            )));
        }
        if (meta.mode() & 0o022) != 0 {
            return Err(SocketSetupError::new(format!(
                "Refusing to bind socket in group- or world-writable directory: {}",
                parent.display()
            )));
        }
    } else if meta.uid() != euid {
        return Err(SocketSetupError::new(format!(
            "Refusing to bind socket in directory owned by another user: {}",
            parent.display()
        )));
    }

    Ok(())
}

fn bind_chown_listen<F>(
    socket_path: &Path,
    socket_mode: u32,
    gid: Option<u32>,
    chown_fn: F,
) -> Result<UnixListener, SocketSetupError>
where
    F: FnOnce(&Path, u32) -> std::io::Result<()>,
{
    let socket = UnixSocket::new_stream().map_err(|e| {
        SocketSetupError::new(format!(
            "Failed to create Unix socket {}: {e}",
            socket_path.display()
        ))
    })?;

    static UMASK_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());
    let desired_mask = Mode::from_bits_truncate(0o777 & !(socket_mode & 0o777));
    let bind_res = {
        let _umask_guard = UMASK_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let old_mask = umask(desired_mask);
        let res = socket.bind(socket_path);
        umask(old_mask);
        res
    };

    bind_res.map_err(|e| {
        SocketSetupError::new(format!(
            "Failed to bind Unix socket {}: {e}",
            socket_path.display()
        ))
    })?;

    // Order safety (§8): apply lchown AFTER bind() and BEFORE listen() so no peer can
    // connect while the socket still carries the wrong group.
    if let Some(target_gid) = gid {
        if let Err(err) = chown_fn(socket_path, target_gid) {
            drop(socket);
            let _ = fs::remove_file(socket_path);
            return Err(SocketSetupError::new(format!(
                "Failed to set group on socket {}: {err}",
                socket_path.display()
            )));
        }
    }

    socket.listen(128).map_err(|e| {
        let _ = fs::remove_file(socket_path);
        SocketSetupError::new(format!(
            "Failed to listen on Unix socket {}: {e}",
            socket_path.display()
        ))
    })
}

/// Bound Unix socket paired with `SIGTERM`/`SIGINT` receivers installed BEFORE bind.
pub struct BoundServer {
    listener: UnixListener,
    sigterm: Option<tokio::signal::unix::Signal>,
    sigint: Option<tokio::signal::unix::Signal>,
}

/// Bind and configure the Unix listener under a scoped `umask`, applying `lchown` before returning.
pub async fn bind_and_start_server<B: NetworkManagerBackend + 'static>(
    socket_path: &Path,
    socket_mode: u32,
    socket_group: Option<&str>,
    service: &Arc<NetworkHelperService<B>>,
) -> Result<BoundServer, SocketSetupError> {
    // Install SIGTERM/SIGINT handlers BEFORE binding the socket so a signal arriving right
    // after bind triggers clean shutdown and unlinks the socket instead of default termination.
    let sigterm = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()).ok();
    let sigint = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::interrupt()).ok();

    validate_socket_parent(socket_path)?;

    let gid = match socket_group {
        Some(group) => Some(
            resolve_group_gid(group)
                .map_err(|detail| SocketSetupError::unknown_group(group.to_string(), detail))?,
        ),
        None => None,
    };

    match fs::symlink_metadata(socket_path) {
        Ok(existing) => {
            if !existing.file_type().is_socket() {
                return Err(SocketSetupError::new(format!(
                    "Refusing to remove non-socket at socket path: {}",
                    socket_path.display()
                )));
            }
            fs::remove_file(socket_path).map_err(|e| {
                SocketSetupError::new(format!(
                    "Could not remove stale socket {}: {e}",
                    socket_path.display()
                ))
            })?;
        }
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {}
        Err(err) => {
            return Err(SocketSetupError::new(format!(
                "Cannot inspect existing socket path {}: {err}",
                socket_path.display()
            )));
        }
    }

    // Order safety: schedule startup trial recovery BEFORE binding the Unix socket so the
    // write lock is active before any client can connect.
    service.reconcile_startup_trial().await;

    let listener = bind_chown_listen(socket_path, socket_mode, gid, |path, target_gid| {
        lchown(path, None, Some(target_gid))
    })?;

    logging::info(
        "network_helper.listening",
        &[
            ("socket", json!(socket_path.display().to_string())),
            ("mode", json!(format!("0o{:o}", socket_mode))),
        ],
    );

    Ok(BoundServer {
        listener,
        sigterm,
        sigint,
    })
}

#[derive(PartialEq, Eq)]
enum FrameRead {
    Line(Vec<u8>),
    TooLarge,
    ClosedOrTimeout,
}

impl fmt::Debug for FrameRead {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Line(_) => f.write_str("Line(***)"),
            Self::TooLarge => f.write_str("TooLarge"),
            Self::ClosedOrTimeout => f.write_str("ClosedOrTimeout"),
        }
    }
}

async fn read_request_frame(stream: &mut UnixStream, read_timeout: Duration) -> FrameRead {
    let mut buf: Vec<u8> = Vec::with_capacity(512);
    let mut chunk = [0u8; 4096];

    let res = timeout(read_timeout, async {
        loop {
            let max_remaining = MAX_MESSAGE_BYTES.saturating_sub(buf.len());
            if max_remaining == 0 {
                // Buffer already holds 65536 bytes without '\n': guaranteed > 65536-byte line.
                return FrameRead::TooLarge;
            }
            let to_read = chunk.len().min(max_remaining);
            let Some(read_slice) = chunk.get_mut(..to_read) else {
                return FrameRead::TooLarge;
            };
            match stream.read(read_slice).await {
                Ok(0) => return FrameRead::ClosedOrTimeout,
                Ok(n) => {
                    let Some(received) = chunk.get(..n) else {
                        return FrameRead::ClosedOrTimeout;
                    };
                    let prev_len = buf.len();
                    buf.extend_from_slice(received);
                    if let Some(rel_pos) = received.iter().position(|&b| b == b'\n') {
                        buf.truncate(prev_len.saturating_add(rel_pos).saturating_add(1));
                        return FrameRead::Line(buf);
                    }
                    if buf.len() >= MAX_MESSAGE_BYTES {
                        return FrameRead::TooLarge;
                    }
                }
                Err(_) => return FrameRead::ClosedOrTimeout,
            }
        }
    })
    .await;

    match res {
        Ok(frame) => frame,
        Err(_) => FrameRead::ClosedOrTimeout,
    }
}

async fn finish_response_and_close(stream: &mut UnixStream) {
    // Half-close the write half so the peer sees clean EOF after our response.
    let _ = stream.shutdown().await;
    // Drain any unread bytes already sent by the peer (such as byte 65537 of an oversized
    // request or an ignored second line) so Linux does not deliver ECONNRESET on close().
    let mut discard = [0u8; 4096];
    let _ = timeout(Duration::from_millis(50), async {
        let mut drained: usize = 0;
        while drained < MAX_MESSAGE_BYTES {
            match stream.read(&mut discard).await {
                Ok(0) | Err(_) => break,
                Ok(n) => drained = drained.saturating_add(n),
            }
        }
    })
    .await;
}

async fn handle_connection<B: NetworkManagerBackend + 'static>(
    mut stream: UnixStream,
    peer_policy: Arc<PeerPolicy>,
    service: Arc<NetworkHelperService<B>>,
    read_timeout: Duration,
) {
    // Check 1: SO_PEERCRED before reading any byte.
    let creds = match stream.peer_cred() {
        Ok(ucred) => PeerCredentials {
            pid: ucred.pid().unwrap_or(-1),
            uid: ucred.uid(),
            gid: ucred.gid(),
        },
        Err(err) => {
            logging::warning(
                "network_helper.peercred_failed",
                &[("error", json!(format!("{:?}", err.kind())))],
            );
            return;
        }
    };

    if !peer_policy.is_allowed(creds) {
        logging::warning(
            "network_helper.peer_rejected",
            &[
                ("peer_pid", json!(creds.pid)),
                ("peer_uid", json!(creds.uid)),
                ("peer_gid", json!(creds.gid)),
            ],
        );
        return;
    }

    // Check 2: framing, 5 s read timeout, and 64 KiB limit.
    let line = match read_request_frame(&mut stream, read_timeout).await {
        FrameRead::Line(line) => line,
        FrameRead::TooLarge => {
            let encoded = encode_bounded_response(&unreadable_response());
            let _ = timeout(WRITE_TIMEOUT, async {
                stream.write_all(&encoded).await?;
                stream.flush().await
            })
            .await;
            finish_response_and_close(&mut stream).await;
            logging::warning(
                "network_helper.request_too_large",
                &[
                    ("peer_pid", json!(creds.pid)),
                    ("peer_uid", json!(creds.uid)),
                ],
            );
            return;
        }
        FrameRead::ClosedOrTimeout => return,
    };

    // Checks 3..7 + execution.
    let (response, op) = handle_raw_request(&line, &service).await;
    let encoded = encode_bounded_response(&response);
    let write_ok = timeout(WRITE_TIMEOUT, async {
        stream.write_all(&encoded).await?;
        stream.flush().await
    })
    .await
    .is_ok_and(|r| r.is_ok());

    if write_ok {
        let outcome = if response.ok {
            "ok"
        } else {
            response
                .error
                .as_ref()
                .map(|e| e.code.as_str())
                .unwrap_or("err")
        };
        logging::info(
            "network_helper.request",
            &[
                ("op", json!(op)),
                ("request_id", json!(response.id)),
                ("outcome", json!(outcome)),
                ("peer_pid", json!(creds.pid)),
                ("peer_uid", json!(creds.uid)),
            ],
        );
    }
    finish_response_and_close(&mut stream).await;
}

/// Run the accept loop until `SIGTERM` or `SIGINT`, sending `READY=1` and `STOPPING=1`.
pub async fn serve_until_signal<B: NetworkManagerBackend + 'static>(
    bound: BoundServer,
    socket_path: PathBuf,
    peer_policy: Arc<PeerPolicy>,
    service: Arc<NetworkHelperService<B>>,
) {
    let BoundServer {
        listener,
        mut sigterm,
        mut sigint,
    } = bound;

    if !sd_notify::ready() && sd_notify::is_notify_socket_configured() {
        logging::warning("network_helper.sd_notify_ready_failed", &[]);
    }

    let mut connections: Vec<JoinHandle<()>> = Vec::new();

    loop {
        connections.retain(|h| !h.is_finished());

        let wait_sigterm = async {
            match sigterm.as_mut() {
                Some(s) => {
                    s.recv().await;
                }
                None => std::future::pending::<()>().await,
            }
        };
        let wait_sigint = async {
            match sigint.as_mut() {
                Some(s) => {
                    s.recv().await;
                }
                None => std::future::pending::<()>().await,
            }
        };

        tokio::select! {
            _ = wait_sigterm => break,
            _ = wait_sigint => break,
            accept_res = listener.accept() => {
                match accept_res {
                    Ok((stream, _addr)) => {
                        let policy = Arc::clone(&peer_policy);
                        let svc = Arc::clone(&service);
                        let handle = tokio::spawn(async move {
                            handle_connection(stream, policy, svc, DEFAULT_READ_TIMEOUT).await;
                        });
                        connections.push(handle);
                    }
                    Err(_) => {
                        tokio::time::sleep(Duration::from_millis(10)).await;
                    }
                }
            }
        }
    }

    // Emit STOPPING=1 strictly before closing/unlinking the socket (§9).
    let _ = sd_notify::stopping();
    drop(listener);
    for handle in connections {
        handle.abort();
        let _ = handle.await;
    }
    service.shutdown().await;
    let _ = fs::remove_file(&socket_path);
    logging::info(
        "network_helper.stopped",
        &[("socket", json!(socket_path.display().to_string()))],
    );
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;
    use tempfile::TempDir;

    #[test]
    fn peer_policy_enforces_default_uid_and_uid_gid_intersection() {
        let default_policy = PeerPolicy {
            allowed_uids: None,
            allowed_gids: None,
        };
        assert!(default_policy.is_allowed_for_self_uid(
            PeerCredentials {
                pid: 1,
                uid: 1000,
                gid: 1000
            },
            1000
        ));
        assert!(!default_policy.is_allowed_for_self_uid(
            PeerCredentials {
                pid: 1,
                uid: 1001,
                gid: 1000
            },
            1000
        ));

        let both = PeerPolicy {
            allowed_uids: Some(HashSet::from([1000])),
            allowed_gids: Some(HashSet::from([2000])),
        };
        assert!(both.is_allowed_for_self_uid(
            PeerCredentials {
                pid: 1,
                uid: 1000,
                gid: 2000
            },
            0
        ));
        assert!(!both.is_allowed_for_self_uid(
            PeerCredentials {
                pid: 1,
                uid: 1000,
                gid: 1000
            },
            0
        ));

        let fail_closed = PeerPolicy {
            allowed_uids: Some(HashSet::new()),
            allowed_gids: None,
        };
        assert!(!fail_closed.is_allowed_for_self_uid(
            PeerCredentials {
                pid: 1,
                uid: 1000,
                gid: 1000
            },
            1000
        ));
    }

    #[test]
    fn socket_parent_hardening_rejects_symlink_parent_and_overlong_path() {
        let dir = TempDir::new().expect("tempdir");
        let real_parent = dir.path().join("real");
        fs::create_dir(&real_parent).expect("create real");
        let link_parent = dir.path().join("link");
        symlink(&real_parent, &link_parent).expect("symlink");
        assert!(validate_socket_parent(&link_parent.join("helper.sock")).is_err());

        let overlong = dir.path().join(format!("{}.sock", "s".repeat(120)));
        assert!(validate_socket_parent(&overlong).is_err());
    }

    #[tokio::test(flavor = "current_thread")]
    async fn socket_is_bound_but_not_listening_when_lchown_runs() {
        let dir = TempDir::new().expect("tempdir");
        let sock_path = dir.path().join("helper.sock");
        let mut connect_err_during_chown: Option<std::io::ErrorKind> = None;

        // Use mode 0o770 here so the process-wide umask (0o007) does not strip owner +x
        // from TempDir::new() running concurrently on sibling `cargo test` threads.
        let listener = bind_chown_listen(&sock_path, 0o770, Some(0), |path, _gid| {
            assert!(path.exists(), "socket path must already be bound");
            let mode = fs::metadata(path).expect("meta").mode() & 0o777;
            assert_eq!(mode, 0o770);
            connect_err_during_chown = std::os::unix::net::UnixStream::connect(path)
                .err()
                .map(|e| e.kind());
            Ok(())
        })
        .expect("bind_chown_listen");

        assert_eq!(
            connect_err_during_chown,
            Some(std::io::ErrorKind::ConnectionRefused),
            "socket must NOT be listening yet when lchown runs (M4)"
        );
        // After bind_chown_listen returns, connect() succeeds because listen() has been called.
        assert!(std::os::unix::net::UnixStream::connect(&sock_path).is_ok());
        drop(listener);
    }

    #[tokio::test(flavor = "current_thread")]
    async fn sigterm_between_bind_and_serve_triggers_clean_shutdown_and_unlinks_socket() {
        use crate::backend::{
            BoxFuture, DomainError, NetworkManagerBackend, RadioState, TrialResult,
        };
        use crate::secret::WifiPassword;
        use crate::types::{KnownWifiNetwork, VisibleWifiNetwork, WifiRadio};

        struct DummyBackend;
        impl NetworkManagerBackend for DummyBackend {
            fn get_radio_state(&self) -> BoxFuture<'_, Result<RadioState, DomainError>> {
                Box::pin(async {
                    Ok(RadioState {
                        uplink: None,
                        wifi: WifiRadio {
                            enabled: true,
                            country: None,
                            access_point_open: false,
                            link: None,
                        },
                        ethernet_up: false,
                        wifi_connected_or_connecting: false,
                    })
                })
            }
            fn set_wifi_enabled(&self, _e: bool) -> BoxFuture<'_, Result<(), DomainError>> {
                Box::pin(async { Ok(()) })
            }
            fn set_wifi_country(&self, _c: String) -> BoxFuture<'_, Result<(), DomainError>> {
                Box::pin(async { Ok(()) })
            }
            fn scan_wifi(&self) -> BoxFuture<'_, Result<Vec<VisibleWifiNetwork>, DomainError>> {
                Box::pin(async { Ok(Vec::new()) })
            }
            fn list_wifi_profiles(
                &self,
            ) -> BoxFuture<'_, Result<Vec<KnownWifiNetwork>, DomainError>> {
                Box::pin(async { Ok(Vec::new()) })
            }
            fn get_wifi_profile(
                &self,
                _id: String,
            ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>> {
                Box::pin(async { Err(DomainError::not_found()) })
            }
            fn add_wifi_profile(
                &self,
                _s: String,
                _p: Option<WifiPassword>,
                _h: bool,
                _pr: i32,
            ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>> {
                Box::pin(async { Err(DomainError::internal("unused")) })
            }
            fn clone_wifi_profile(
                &self,
                _s: String,
                _p: Option<WifiPassword>,
                _h: Option<bool>,
                _pr: Option<i32>,
            ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>> {
                Box::pin(async { Err(DomainError::internal("unused")) })
            }
            fn update_wifi_profile(
                &self,
                _id: String,
                _up: bool,
                _p: Option<WifiPassword>,
                _h: Option<bool>,
                _pr: Option<i32>,
            ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>> {
                Box::pin(async { Err(DomainError::internal("unused")) })
            }
            fn remove_wifi_profile(&self, _id: String) -> BoxFuture<'_, Result<(), DomainError>> {
                Box::pin(async { Ok(()) })
            }
            fn create_wifi_checkpoint(
                &self,
                _t: u32,
                _d: bool,
            ) -> BoxFuture<'_, Result<String, DomainError>> {
                Box::pin(async { Err(DomainError::internal("unused")) })
            }
            fn destroy_checkpoint(&self, _c: String) -> BoxFuture<'_, Result<(), DomainError>> {
                Box::pin(async { Ok(()) })
            }
            fn rollback_checkpoint(&self, _c: String) -> BoxFuture<'_, Result<(), DomainError>> {
                Box::pin(async { Ok(()) })
            }
            fn list_active_checkpoints(&self) -> BoxFuture<'_, Result<Vec<String>, DomainError>> {
                Box::pin(async { Ok(Vec::new()) })
            }
            fn is_wifi_profile_connected(
                &self,
                _id: String,
            ) -> BoxFuture<'_, Result<bool, DomainError>> {
                Box::pin(async { Ok(false) })
            }
            fn is_wifi_profile_active_or_activating(
                &self,
                _id: String,
            ) -> BoxFuture<'_, Result<bool, DomainError>> {
                Box::pin(async { Ok(false) })
            }
            fn active_wifi_profile(&self) -> BoxFuture<'_, Result<Option<String>, DomainError>> {
                Box::pin(async { Ok(None) })
            }
            fn last_used_wifi_profile(
                &self,
                _exclude: String,
            ) -> BoxFuture<'_, Result<Option<String>, DomainError>> {
                Box::pin(async { Ok(None) })
            }
            fn activate_wifi_profile(
                &self,
                _id: String,
                _watch_state: bool,
            ) -> BoxFuture<'_, Result<(), DomainError>> {
                Box::pin(async { Ok(()) })
            }
            fn wait_for_wifi_activation(
                &self,
                _id: String,
                _t: f64,
            ) -> BoxFuture<'_, Result<TrialResult, DomainError>> {
                Box::pin(async {
                    Ok(TrialResult {
                        connected: false,
                        reason: Some("timeout"),
                    })
                })
            }
        }

        // Keep the test runner alive if the server under test did not install SIGTERM yet.
        let _runner_guard =
            tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
                .expect("runner sigterm guard");

        let dir = TempDir::new().expect("tempdir");
        let sock_path = dir.path().join("helper.sock");
        let service = NetworkHelperService::new(Arc::new(DummyBackend), None, 5);
        let policy = Arc::new(PeerPolicy {
            allowed_uids: None,
            allowed_gids: None,
        });

        let listener = bind_and_start_server(&sock_path, 0o770, None, &service)
            .await
            .expect("bind_and_start_server");
        assert!(sock_path.exists());

        // Deliver SIGTERM right after bind, BEFORE serve_until_signal starts.
        let kill_status = std::process::Command::new("kill")
            .args(["-TERM", &std::process::id().to_string()])
            .status()
            .expect("send SIGTERM");
        assert!(kill_status.success());
        tokio::time::sleep(Duration::from_millis(50)).await;

        let res = timeout(
            Duration::from_secs(5),
            serve_until_signal(listener, sock_path.clone(), policy, service),
        )
        .await;
        assert!(
            res.is_ok(),
            "SIGTERM delivered between bind and serve_until_signal must trigger clean shutdown (L4)"
        );
        assert!(
            !sock_path.exists(),
            "socket must be unlinked on clean shutdown"
        );
    }

    #[test]
    fn frame_read_debug_never_reveals_raw_request_bytes_or_length() {
        let payload = br#"{"password":"top-secret-canary-42"}
"#;
        let frame = FrameRead::Line(payload.to_vec());
        let rendered = format!("{frame:?}");
        assert!(
            !rendered.contains("top-secret-canary-42")
                && !rendered.contains("116, 111, 112")
                && !rendered.contains(&payload.len().to_string()),
            "FrameRead Debug leaked raw frame bytes or length: {rendered}"
        );
    }

    #[tokio::test(flavor = "current_thread")]
    async fn panicking_connection_task_releases_write_lock_and_next_request_succeeds() {
        use crate::backend::{
            BoxFuture, DomainError, NetworkManagerBackend, RadioState, TrialResult,
        };
        use crate::secret::WifiPassword;
        use crate::types::{KnownWifiNetwork, VisibleWifiNetwork, WifiRadio};
        use std::sync::atomic::{AtomicBool, Ordering};

        struct PanicOnceBackend {
            panicked: AtomicBool,
        }

        impl NetworkManagerBackend for PanicOnceBackend {
            fn get_radio_state(&self) -> BoxFuture<'_, Result<RadioState, DomainError>> {
                Box::pin(async {
                    Ok(RadioState {
                        uplink: None,
                        wifi: WifiRadio {
                            enabled: true,
                            country: Some("DE".to_string()),
                            access_point_open: false,
                            link: None,
                        },
                        ethernet_up: true,
                        wifi_connected_or_connecting: false,
                    })
                })
            }
            fn set_wifi_enabled(&self, _enabled: bool) -> BoxFuture<'_, Result<(), DomainError>> {
                Box::pin(async {
                    if !self.panicked.swap(true, Ordering::SeqCst) {
                        panic!("simulated connection handler panic while holding write lock");
                    }
                    Ok(())
                })
            }
            fn set_wifi_country(&self, _c: String) -> BoxFuture<'_, Result<(), DomainError>> {
                Box::pin(async { Ok(()) })
            }
            fn scan_wifi(&self) -> BoxFuture<'_, Result<Vec<VisibleWifiNetwork>, DomainError>> {
                Box::pin(async { Ok(Vec::new()) })
            }
            fn list_wifi_profiles(
                &self,
            ) -> BoxFuture<'_, Result<Vec<KnownWifiNetwork>, DomainError>> {
                Box::pin(async { Ok(Vec::new()) })
            }
            fn get_wifi_profile(
                &self,
                _id: String,
            ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>> {
                Box::pin(async { Err(DomainError::not_found()) })
            }
            fn add_wifi_profile(
                &self,
                _s: String,
                _p: Option<WifiPassword>,
                _h: bool,
                _pr: i32,
            ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>> {
                Box::pin(async { Err(DomainError::internal("unused")) })
            }
            fn clone_wifi_profile(
                &self,
                _s: String,
                _p: Option<WifiPassword>,
                _h: Option<bool>,
                _pr: Option<i32>,
            ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>> {
                Box::pin(async { Err(DomainError::internal("unused")) })
            }
            fn update_wifi_profile(
                &self,
                _id: String,
                _up: bool,
                _p: Option<WifiPassword>,
                _h: Option<bool>,
                _pr: Option<i32>,
            ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>> {
                Box::pin(async { Err(DomainError::internal("unused")) })
            }
            fn remove_wifi_profile(&self, _id: String) -> BoxFuture<'_, Result<(), DomainError>> {
                Box::pin(async { Ok(()) })
            }
            fn create_wifi_checkpoint(
                &self,
                _t: u32,
                _d: bool,
            ) -> BoxFuture<'_, Result<String, DomainError>> {
                Box::pin(async { Err(DomainError::internal("unused")) })
            }
            fn destroy_checkpoint(&self, _c: String) -> BoxFuture<'_, Result<(), DomainError>> {
                Box::pin(async { Ok(()) })
            }
            fn rollback_checkpoint(&self, _c: String) -> BoxFuture<'_, Result<(), DomainError>> {
                Box::pin(async { Ok(()) })
            }
            fn list_active_checkpoints(&self) -> BoxFuture<'_, Result<Vec<String>, DomainError>> {
                Box::pin(async { Ok(Vec::new()) })
            }
            fn is_wifi_profile_connected(
                &self,
                _id: String,
            ) -> BoxFuture<'_, Result<bool, DomainError>> {
                Box::pin(async { Ok(false) })
            }
            fn is_wifi_profile_active_or_activating(
                &self,
                _id: String,
            ) -> BoxFuture<'_, Result<bool, DomainError>> {
                Box::pin(async { Ok(false) })
            }
            fn active_wifi_profile(&self) -> BoxFuture<'_, Result<Option<String>, DomainError>> {
                Box::pin(async { Ok(None) })
            }
            fn last_used_wifi_profile(
                &self,
                _exclude: String,
            ) -> BoxFuture<'_, Result<Option<String>, DomainError>> {
                Box::pin(async { Ok(None) })
            }
            fn activate_wifi_profile(
                &self,
                _id: String,
                _watch_state: bool,
            ) -> BoxFuture<'_, Result<(), DomainError>> {
                Box::pin(async { Ok(()) })
            }
            fn wait_for_wifi_activation(
                &self,
                _id: String,
                _t: f64,
            ) -> BoxFuture<'_, Result<TrialResult, DomainError>> {
                Box::pin(async {
                    Ok(TrialResult {
                        connected: false,
                        reason: Some("timeout"),
                    })
                })
            }
        }

        let service = Arc::new(NetworkHelperService::new(
            Arc::new(PanicOnceBackend {
                panicked: AtomicBool::new(false),
            }),
            None,
            10,
        ));
        let policy = Arc::new(PeerPolicy {
            allowed_uids: None,
            allowed_gids: None,
        });

        // First connection panics mid-write while holding write_lock.
        let (mut c1, s1) = UnixStream::pair().expect("pair 1");
        let t1 = tokio::spawn(handle_connection(
            s1,
            Arc::clone(&policy),
            Arc::clone(&service),
            Duration::from_secs(2),
        ));
        c1.write_all(
            br#"{"v":1,"id":"0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e95","op":"update_wifi","args":{"enabled":false}}
"#,
        )
        .await
        .expect("write 1");
        assert!(
            t1.await.is_err(),
            "first connection task should catch panic"
        );

        // Second connection succeeds immediately — write_lock was released on unwind.
        let (mut c2, s2) = UnixStream::pair().expect("pair 2");
        let t2 = tokio::spawn(handle_connection(
            s2,
            Arc::clone(&policy),
            Arc::clone(&service),
            Duration::from_secs(2),
        ));
        c2.write_all(
            br#"{"v":1,"id":"0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e96","op":"update_wifi","args":{"enabled":true}}
"#,
        )
        .await
        .expect("write 2");
        let mut reply = Vec::new();
        c2.read_to_end(&mut reply).await.expect("read reply 2");
        t2.await.expect("second connection task should succeed");
        let parsed: serde_json::Value = serde_json::from_slice(&reply).expect("valid JSON");
        assert_eq!(parsed["ok"], true);
        assert_eq!(parsed["id"], "0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e96");
    }
}
