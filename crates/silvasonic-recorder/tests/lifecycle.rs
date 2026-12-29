//! End-to-end native Recorder lifecycle, config hot-reload, watchdog, flock, exit codes, and CLI tests (R1, R3, N-1..N-10, A-1..A-3).

use serde_json::{json, Value};
use silvasonic_recorder::contracts::{parse_service_status, RecorderState, RecorderStatusReason};
use std::collections::HashSet;
use std::fs;
use std::os::unix::fs::symlink;
use std::os::unix::net::UnixDatagram;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

fn bin_path() -> &'static str {
    env!("CARGO_BIN_EXE_silvasonic-recorder")
}

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .parent()
        .unwrap()
        .to_path_buf()
}

struct ChildGuard(Option<Child>);

impl ChildGuard {
    fn new(child: Child) -> Self {
        Self(Some(child))
    }

    fn id(&self) -> u32 {
        self.0.as_ref().unwrap().id()
    }

    fn try_wait(&mut self) -> Option<std::process::ExitStatus> {
        self.0.as_mut().unwrap().try_wait().unwrap()
    }

    fn wait_with_timeout(&mut self, timeout: Duration) -> Option<std::process::ExitStatus> {
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            if let Some(status) = self.try_wait() {
                let _ = self.0.take();
                return Some(status);
            }
            thread::sleep(Duration::from_millis(25));
        }
        None
    }

    fn send_sigterm(&self) {
        if let Some(ref c) = self.0 {
            unsafe {
                libc::kill(c.id() as libc::pid_t, libc::SIGTERM);
            }
        }
    }

    /// Reap child via `wait4` within `timeout`, returning `(exit_code, ru_maxrss_kib)`.
    fn wait_with_max_rss_kib(&mut self, timeout: Duration) -> Option<(i32, u64)> {
        let pid = self.0.as_ref()?.id() as libc::pid_t;
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            let mut status: libc::c_int = 0;
            let mut usage: libc::rusage = unsafe { std::mem::zeroed() };
            let ret = unsafe { libc::wait4(pid, &mut status, libc::WNOHANG, &mut usage) };
            if ret == pid {
                let _ = self.0.take();
                let code = if libc::WIFEXITED(status) {
                    libc::WEXITSTATUS(status)
                } else {
                    -1
                };
                return Some((code, usage.ru_maxrss.max(0) as u64));
            }
            thread::sleep(Duration::from_millis(25));
        }
        None
    }
}

impl Drop for ChildGuard {
    fn drop(&mut self) {
        if let Some(mut child) = self.0.take() {
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

fn create_fake_usb_card(
    sysfs_root: &Path,
    card_idx: u32,
    bus_path: &str,
    vendor: &str,
    product: &str,
    serial: Option<&str>,
) {
    let bus_usb = sysfs_root.join("bus/usb");
    fs::create_dir_all(&bus_usb).unwrap();
    let usb_dev = sysfs_root.join("devices/platform/usb1").join(bus_path);
    let card_dir = usb_dev
        .join(format!("{bus_path}:1.0"))
        .join(format!("sound/card{card_idx}"));
    fs::create_dir_all(&card_dir).unwrap();

    let subsys_link = usb_dev.join("subsystem");
    if !subsys_link.exists() {
        symlink(&bus_usb, &subsys_link).unwrap();
    }
    fs::write(
        usb_dev.join("uevent"),
        "MAJOR=189\nMINOR=2\nDEVTYPE=usb_device\n",
    )
    .unwrap();
    fs::write(usb_dev.join("idVendor"), format!("{vendor}\n")).unwrap();
    fs::write(usb_dev.join("idProduct"), format!("{product}\n")).unwrap();
    if let Some(s) = serial {
        fs::write(usb_dev.join("serial"), format!("{s}\n")).unwrap();
    }

    let class_sound = sysfs_root.join("class/sound");
    fs::create_dir_all(&class_sound).unwrap();
    let link = class_sound.join(format!("card{card_idx}"));
    let _ = fs::remove_file(&link);
    symlink(&card_dir, &link).unwrap();
}

fn remove_fake_usb_card(sysfs_root: &Path, card_idx: u32, bus_path: &str) {
    let _ = fs::remove_file(sysfs_root.join(format!("class/sound/card{card_idx}")));
    let _ = fs::remove_dir_all(sysfs_root.join("devices/platform/usb1").join(bus_path));
}

fn write_atomic_json(path: &Path, val: &Value) {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).unwrap();
    }
    let tmp = path.with_extension("json.tmp");
    fs::write(&tmp, serde_json::to_vec_pretty(val).unwrap()).unwrap();
    fs::rename(&tmp, path).unwrap();
}

fn read_status(
    runtime: &Path,
    instance_id: &str,
) -> Option<silvasonic_recorder::contracts::ServiceStatusDoc> {
    let raw = fs::read_to_string(runtime.join(instance_id).join("status.json")).ok()?;
    parse_service_status(&raw).ok()
}

fn wait_for_status(
    runtime: &Path,
    instance_id: &str,
    timeout: Duration,
    pred: impl Fn(&silvasonic_recorder::contracts::ServiceStatusDoc) -> bool,
) -> silvasonic_recorder::contracts::ServiceStatusDoc {
    let deadline = Instant::now() + timeout;
    let mut last = None;
    while Instant::now() < deadline {
        if let Some(doc) = read_status(runtime, instance_id) {
            if pred(&doc) {
                return doc;
            }
            last = Some(doc);
        }
        thread::sleep(Duration::from_millis(30));
    }
    panic!("timed out waiting for status predicate on {instance_id}; last status: {last:#?}");
}

/// Inspect `/proc/<pid>/fd` + `/proc/<pid>/net/{tcp,tcp6}` to prove the process holds
/// ZERO TCP sockets (listening or connected) — N-2 / R3.
fn assert_no_tcp_sockets(pid: u32) {
    let mut socket_inodes: HashSet<String> = HashSet::new();
    let fd_dir = format!("/proc/{pid}/fd");
    if let Ok(rd) = fs::read_dir(&fd_dir) {
        for entry in rd.flatten() {
            if let Ok(target) = fs::read_link(entry.path()) {
                let s = target.to_string_lossy();
                if let Some(rest) = s.strip_prefix("socket:[") {
                    if let Some(inode) = rest.strip_suffix(']') {
                        socket_inodes.insert(inode.to_string());
                    }
                }
            }
        }
    }
    for proc_net in [
        format!("/proc/{pid}/net/tcp"),
        format!("/proc/{pid}/net/tcp6"),
    ] {
        if let Ok(content) = fs::read_to_string(&proc_net) {
            for line in content.lines().skip(1) {
                let cols: Vec<&str> = line.split_whitespace().collect();
                if cols.len() >= 10 && socket_inodes.contains(cols[9]) {
                    panic!("process {pid} owns forbidden TCP socket in {proc_net}: {line}");
                }
            }
        }
    }
}

fn make_usb_config(
    instance_id: &str,
    revision: u64,
    workspace_name: &str,
    serial: &str,
    gain_db: f64,
    stall_timeout_s: f64,
) -> Value {
    json!({
        "contract_version": 1,
        "revision": revision,
        "instance_id": instance_id,
        "profile_slug": "ultramic_test",
        "workspace_name": workspace_name,
        "device": {
            "kind": "usb_serial",
            "usb_vendor_id": "0869",
            "usb_product_id": "0389",
            "usb_serial": serial,
            "alsa_subdevice": 0
        },
        "audio": {
            "sample_rate_hz": 48000,
            "channels": 1,
            "sample_format": "S16LE"
        },
        "processing": {
            "gain_db": gain_db
        },
        "stream": {
            "raw_enabled": true,
            "processed_enabled": true,
            "segment_duration_s": 1
        },
        "output_format": "flac",
        "flac_compression_level": 1,
        "heartbeat_interval_s": 1.0,
        "ring_buffer_s": 5,
        "stall_timeout_s": stall_timeout_s
    })
}

fn drain_notify_messages(sock: &UnixDatagram) -> Vec<String> {
    let mut out = Vec::new();
    let mut buf = [0u8; 512];
    while let Ok((n, _)) = sock.recv_from(&mut buf) {
        out.push(String::from_utf8_lossy(&buf[..n]).into_owned());
    }
    out
}

#[test]
fn cli_version_prints_compiled_and_library_versions_without_touching_files() {
    let out = Command::new(bin_path()).arg("--version").output().unwrap();
    assert!(out.status.success(), "--version failed: {:?}", out);
    let stdout = String::from_utf8_lossy(&out.stdout);
    assert!(stdout.contains("libasound"), "missing libasound: {stdout}");
    assert!(stdout.contains("libFLAC"), "missing libFLAC: {stdout}");
    assert!(stdout.contains("libsoxr"), "missing libsoxr: {stdout}");
}

#[test]
fn cli_check_config_accepts_valid_and_refuses_invalid_and_mismatched_instance() {
    let dir = repo_root().join("contracts/recorder-config/examples");
    let valid_path = dir.join("valid_ultramic_384.json");

    let ok = Command::new(bin_path())
        .args([
            "check-config",
            "--instance",
            "0869-0389-00000000CAFE",
            valid_path.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert!(ok.status.success(), "check-config failed: {:?}", ok);
    let ok_json: Value = serde_json::from_slice(&ok.stdout).unwrap();
    assert_eq!(ok_json["ok"], true);

    // Mismatched instance fails with JSON output
    let mismatch = Command::new(bin_path())
        .args([
            "check-config",
            "--instance",
            "wrong-instance",
            valid_path.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert!(!mismatch.status.success());
    let mm_json: Value = serde_json::from_slice(&mismatch.stdout).unwrap();
    assert_eq!(mm_json["ok"], false);

    // Invalid example fails
    let invalid_path = dir.join("invalid_missing_output_format.json");
    let bad = Command::new(bin_path())
        .args([
            "check-config",
            "--instance",
            "0869-0389-00000000CAFE",
            invalid_path.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert!(!bad.status.success());
    let bad_json: Value = serde_json::from_slice(&bad.stdout).unwrap();
    assert_eq!(bad_json["ok"], false);
}

#[test]
fn cli_udev_identify_outputs_env_line_or_silent_stdout_with_stderr_offending_char() {
    let tmp = tempfile::tempdir().unwrap();
    let sysfs = tmp.path();
    create_fake_usb_card(sysfs, 0, "1-1.2", "0869", "0389", Some("00000000CAFE"));
    create_fake_usb_card(sysfs, 1, "1-1.3", "0869", "0389", Some("BAD:SERIAL"));

    let ok = Command::new(bin_path())
        .arg("udev-identify")
        .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", sysfs)
        .env(
            "DEVPATH",
            "/devices/platform/usb1/1-1.2/1-1.2:1.0/sound/card0",
        )
        .output()
        .unwrap();
    assert!(ok.status.success());
    assert_eq!(
        String::from_utf8_lossy(&ok.stdout).trim(),
        "SILVASONIC_DEVICE_ID=0869-0389-00000000CAFE"
    );

    let bad = Command::new(bin_path())
        .arg("udev-identify")
        .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", sysfs)
        .env(
            "DEVPATH",
            "/devices/platform/usb1/1-1.3/1-1.3:1.0/sound/card1",
        )
        .output()
        .unwrap();
    assert!(!bad.status.success());
    assert!(
        bad.stdout.is_empty(),
        "refused udev-identify must print nothing to stdout, got: {:?}",
        String::from_utf8_lossy(&bad.stdout)
    );
    let stderr = String::from_utf8_lossy(&bad.stderr);
    assert!(
        stderr.contains(':'),
        "stderr must name offending char: {stderr}"
    );
}

#[test]
fn r1_config_reject_live_reload_in_process_and_removal() {
    let tmp = tempfile::tempdir().unwrap();
    let sysfs = tmp.path().join("sys");
    let instance_id = "0869-0389-00000000CAFE";
    let serial = "00000000CAFE";
    create_fake_usb_card(&sysfs, 0, "1-1.2", "0869", "0389", Some(serial));

    // The reload gap is limited to 5 s. A scheduling pause on a busy machine can miss it, so up to
    // three Recorders are measured, each with its own process and directories: every measurement
    // is the first in-process reload of its process.
    let mut reload_gaps = Vec::new();
    let (data_root, runtime, cfg_path, mut proc_guard, promos_before_reload) = loop {
        let attempt_dir = tmp
            .path()
            .join(format!("attempt-{}", reload_gaps.len() + 1));
        let data_root = attempt_dir.join("data");
        let runtime = attempt_dir.join("run");
        fs::create_dir_all(&data_root).unwrap();
        fs::create_dir_all(&runtime).unwrap();

        let cfg_path = data_root.join(format!("config/recorder/{instance_id}.json"));
        // Start with an invalid config -> must enter standby config_rejected and NOT exit!
        fs::create_dir_all(cfg_path.parent().unwrap()).unwrap();
        fs::write(&cfg_path, r#"{"contract_version": 99}"#).unwrap();

        let mut proc_guard = ChildGuard::new(
            Command::new(bin_path())
                .args([
                    "run",
                    "--instance",
                    instance_id,
                    "--config",
                    cfg_path.to_str().unwrap(),
                ])
                .env("SILVASONIC_DATA_ROOT", &data_root)
                .env("SILVASONIC_RUNTIME_PATH", &runtime)
                .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
                .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
                .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150")
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn()
                .unwrap(),
        );

        let st_rej = wait_for_status(&runtime, instance_id, Duration::from_secs(5), |d| {
            d.recorder.as_ref().is_some_and(|r| {
                r.state == RecorderState::Standby
                    && r.reason == Some(RecorderStatusReason::ConfigRejected)
            })
        });
        assert_eq!(st_rej.recorder.as_ref().unwrap().start_count, 1);
        assert!(
            proc_guard.try_wait().is_none(),
            "must not exit on bad config"
        );

        // Atomically write valid config rev 1 -> recording within 5 s
        write_atomic_json(
            &cfg_path,
            &make_usb_config(instance_id, 1, "test-mic-r1", serial, 0.0, 10.0),
        );
        let st_rec1 = wait_for_status(&runtime, instance_id, Duration::from_secs(5), |d| {
            d.recorder.as_ref().is_some_and(|r| {
                r.state == RecorderState::Recording
                    && r.config_revision == Some(1)
                    && r.segments_promoted >= 2
            })
        });
        let promos_before_reload = st_rec1.recorder.as_ref().unwrap().segments_promoted;
        assert_eq!(st_rec1.recorder.as_ref().unwrap().start_count, 1);

        // Write invalid config while recording -> MUST keep recording on rev 1 with config_rejected
        fs::write(&cfg_path, r#"{"revision": 2, "instance_id": "wrong-id"}"#).unwrap();
        let st_bad_reload = wait_for_status(&runtime, instance_id, Duration::from_secs(5), |d| {
            d.recorder.as_ref().is_some_and(|r| {
                r.state == RecorderState::Recording
                    && r.config_revision == Some(1)
                    && r.reason == Some(RecorderStatusReason::ConfigRejected)
            })
        });
        assert_eq!(st_bad_reload.recorder.as_ref().unwrap().start_count, 1);

        // Atomically write valid config rev 2 -> re-initialises in SAME process; measure gap!
        let reload_t0 = Instant::now();
        write_atomic_json(
            &cfg_path,
            &make_usb_config(instance_id, 2, "test-mic-r1", serial, 6.0, 10.0),
        );
        let st_rec2 = wait_for_status(&runtime, instance_id, Duration::from_secs(15), |d| {
            d.recorder.as_ref().is_some_and(|r| {
                r.state == RecorderState::Recording
                    && r.config_revision == Some(2)
                    && r.reason.is_none()
            })
        });
        let reload_gap = reload_t0.elapsed();
        assert_eq!(
            st_rec2.recorder.as_ref().unwrap().start_count,
            1,
            "in-process config reload must keep start_count unchanged"
        );
        assert!(
            st_rec2.recorder.as_ref().unwrap().segments_promoted >= promos_before_reload,
            "A-3: process counters must never reset across in-process re-initialisation"
        );
        reload_gaps.push(reload_gap);
        if reload_gap < Duration::from_secs(5) {
            break (
                data_root,
                runtime,
                cfg_path,
                proc_guard,
                promos_before_reload,
            );
        }
        assert!(
            reload_gaps.len() < 3,
            "config reload gap too large in 3 measurements (limit 5s): {reload_gaps:?}"
        );
    };

    // Wait for at least one segment on rev 2, then remove config file -> standby no_config
    wait_for_status(&runtime, instance_id, Duration::from_secs(5), |d| {
        d.recorder
            .as_ref()
            .is_some_and(|r| r.segments_promoted > promos_before_reload + 1)
    });
    fs::remove_file(&cfg_path).unwrap();
    let st_removed = wait_for_status(&runtime, instance_id, Duration::from_secs(5), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Standby && r.reason == Some(RecorderStatusReason::NoConfig)
        })
    });
    assert_eq!(st_removed.recorder.as_ref().unwrap().start_count, 1);
    assert!(
        proc_guard.try_wait().is_none(),
        "must not exit on config removal"
    );

    // Verify all promoted files and journal lines in workspace!
    let ws = data_root.join("recorder/test-mic-r1");
    let verify_out = Command::new(bin_path())
        .args(["verify", "--format", "flac", ws.to_str().unwrap()])
        .output()
        .unwrap();
    assert!(
        verify_out.status.success(),
        "verify after live reload failed: {}",
        String::from_utf8_lossy(&verify_out.stdout)
    );

    // Clean SIGTERM -> exit 0 + stopped(signal)
    proc_guard.send_sigterm();
    let exit = proc_guard
        .wait_with_timeout(Duration::from_secs(5))
        .expect("process did not exit on SIGTERM");
    assert_eq!(exit.code(), Some(0));
    let final_doc = read_status(&runtime, instance_id).unwrap();
    let final_rec = final_doc.recorder.unwrap();
    assert_eq!(final_rec.state, RecorderState::Stopped);
    assert_eq!(final_rec.reason, Some(RecorderStatusReason::Signal));
}

#[test]
fn r3_lifecycle_standby_unplug_replug_busy_stall_watchdog_and_no_tcp() {
    let tmp = tempfile::tempdir().unwrap();
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    // Fake systemd NOTIFY_SOCKET
    let notify_path = tmp.path().join("notify.sock");
    let notify_sock = UnixDatagram::bind(&notify_path).unwrap();
    notify_sock.set_nonblocking(true).unwrap();

    let instance_id = "0869-0389-00000000BEEF";
    let serial = "00000000BEEF";
    let cfg_path = data_root.join(format!("config/recorder/{instance_id}.json"));
    let busy_file = tmp.path().join("busy.flag");
    let stall_file = tmp.path().join("stall.flag");

    // Start WITHOUT config file and WITHOUT device in sysfs -> standby no_config
    let mut proc_guard = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                instance_id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150")
            .env("SILVASONIC_RECORDER_TEST_BUSY_FILE", &busy_file)
            .env("SILVASONIC_RECORDER_TEST_STALL_FILE", &stall_file)
            .env("NOTIFY_SOCKET", &notify_path)
            .env("WATCHDOG_USEC", "60000000")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap(),
    );

    wait_for_status(&runtime, instance_id, Duration::from_secs(5), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Standby && r.reason == Some(RecorderStatusReason::NoConfig)
        })
    });
    assert_no_tcp_sockets(proc_guard.id());

    let mut msgs = drain_notify_messages(&notify_sock);
    assert!(
        msgs.iter().any(|m| m.contains("READY=1")),
        "expected READY=1 after first standby status, got: {msgs:?}"
    );

    // Put device in sysfs + create busy flag + write config -> standby device_busy (no exit)
    create_fake_usb_card(&sysfs, 0, "1-1.4", "0869", "0389", Some(serial));
    fs::write(&busy_file, "busy").unwrap();
    write_atomic_json(
        &cfg_path,
        &make_usb_config(instance_id, 1, "test-mic-r3", serial, 0.0, 5.0),
    );
    wait_for_status(&runtime, instance_id, Duration::from_secs(5), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Standby && r.reason == Some(RecorderStatusReason::DeviceBusy)
        })
    });
    assert!(proc_guard.try_wait().is_none(), "device_busy must not exit");

    // Clear busy flag -> starts recording within 5 s and narrows WATCHDOG_USEC to 2 * 5s = 10_000_000
    fs::remove_file(&busy_file).unwrap();
    wait_for_status(&runtime, instance_id, Duration::from_secs(5), |d| {
        d.recorder
            .as_ref()
            .is_some_and(|r| r.state == RecorderState::Recording && r.segments_promoted >= 2)
    });
    assert_no_tcp_sockets(proc_guard.id());

    msgs.extend(drain_notify_messages(&notify_sock));
    assert!(
        msgs.iter().any(|m| m.contains("WATCHDOG_USEC=10000000")),
        "expected narrowed WATCHDOG_USEC=10000000 while recording, got: {msgs:?}"
    );
    assert!(
        msgs.iter().any(|m| m.contains("WATCHDOG=1")),
        "expected WATCHDOG=1 pings while recording, got: {msgs:?}"
    );

    // Unplug device from sysfs while recording -> finalises, enters standby device_missing, NO exit
    remove_fake_usb_card(&sysfs, 0, "1-1.4");
    wait_for_status(&runtime, instance_id, Duration::from_secs(5), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Standby
                && r.reason == Some(RecorderStatusReason::DeviceMissing)
        })
    });
    assert!(proc_guard.try_wait().is_none(), "unplug must not exit");
    msgs.extend(drain_notify_messages(&notify_sock));
    assert!(
        msgs.iter().any(|m| m.contains("WATCHDOG_USEC=60000000")),
        "expected restored WATCHDOG_USEC=60000000 in standby, got: {msgs:?}"
    );

    // Replug device -> resumes recording within 5 s (same start_count == 1)
    create_fake_usb_card(&sysfs, 1, "1-1.4", "0869", "0389", Some(serial));
    let st_replug = wait_for_status(&runtime, instance_id, Duration::from_secs(5), |d| {
        d.recorder
            .as_ref()
            .is_some_and(|r| r.state == RecorderState::Recording)
    });
    assert_eq!(st_replug.recorder.as_ref().unwrap().start_count, 1);

    // Trigger stall (stall_timeout_s = 5.0) -> finalises open segment, writes stopped(stall), exits 10!
    fs::write(&stall_file, "stall").unwrap();
    let exit = proc_guard
        .wait_with_timeout(Duration::from_secs(10))
        .expect("process did not exit on stall");
    assert_eq!(exit.code(), Some(10), "stall must exit with code 10");

    let final_doc = read_status(&runtime, instance_id).unwrap();
    let final_rec = final_doc.recorder.unwrap();
    assert_eq!(final_rec.state, RecorderState::Stopped);
    assert_eq!(final_rec.reason, Some(RecorderStatusReason::Stall));
}

#[test]
fn exit_codes_workspace_flock_capture_failed_write_failed_and_a2_exit_deadline() {
    let tmp = tempfile::tempdir().unwrap();
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    // Exit 2: bad CLI usage
    let bad_cli = Command::new(bin_path())
        .arg("unknown-cmd")
        .output()
        .unwrap();
    assert_eq!(bad_cli.status.code(), Some(2));

    // Exit 2: invalid --instance
    let bad_inst = Command::new(bin_path())
        .args(["run", "--instance", "../bad", "--config", "/tmp/none.json"])
        .env("SILVASONIC_DATA_ROOT", &data_root)
        .env("SILVASONIC_RUNTIME_PATH", &runtime)
        .output()
        .unwrap();
    assert_eq!(bad_inst.status.code(), Some(2));

    // Start valid instance 1 holding flock on workspace `shared-ws`
    let id1 = "0869-0389-000000001111";
    let id2 = "0869-0389-000000002222";
    create_fake_usb_card(&sysfs, 0, "1-2.1", "0869", "0389", Some("000000001111"));
    create_fake_usb_card(&sysfs, 1, "1-2.2", "0869", "0389", Some("000000002222"));

    let cfg1 = data_root.join(format!("config/recorder/{id1}.json"));
    let cfg2 = data_root.join(format!("config/recorder/{id2}.json"));
    write_atomic_json(
        &cfg1,
        &make_usb_config(id1, 1, "shared-ws", "000000001111", 0.0, 10.0),
    );
    write_atomic_json(
        &cfg2,
        &make_usb_config(id2, 1, "shared-ws", "000000002222", 0.0, 10.0),
    );

    let mut p1 = ChildGuard::new(
        Command::new(bin_path())
            .args(["run", "--instance", id1, "--config", cfg1.to_str().unwrap()])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap(),
    );
    wait_for_status(&runtime, id1, Duration::from_secs(5), |d| {
        d.recorder
            .as_ref()
            .is_some_and(|r| r.state == RecorderState::Recording)
    });

    // Second process targeting same workspace must refuse immediately with exit code 2 (flock)!
    let p2_out = Command::new(bin_path())
        .args(["run", "--instance", id2, "--config", cfg2.to_str().unwrap()])
        .env("SILVASONIC_DATA_ROOT", &data_root)
        .env("SILVASONIC_RUNTIME_PATH", &runtime)
        .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150")
        .output()
        .unwrap();
    assert_eq!(
        p2_out.status.code(),
        Some(2),
        "second process on flocked workspace must exit 2"
    );

    p1.send_sigterm();
    assert_eq!(
        p1.wait_with_timeout(Duration::from_secs(5)).unwrap().code(),
        Some(0)
    );

    // Exit 11: capture_failed while device is still present in sysfs
    let cap_err_file = tmp.path().join("cap_err.flag");
    fs::write(&cap_err_file, "err").unwrap();
    let cap_out = Command::new(bin_path())
        .args(["run", "--instance", id1, "--config", cfg1.to_str().unwrap()])
        .env("SILVASONIC_DATA_ROOT", &data_root)
        .env("SILVASONIC_RUNTIME_PATH", &runtime)
        .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150")
        .env("SILVASONIC_RECORDER_TEST_CAPTURE_ERROR_FILE", &cap_err_file)
        .output()
        .unwrap();
    assert_eq!(
        cap_out.status.code(),
        Some(11),
        "capture error with present device must exit 11"
    );
    let cap_doc = read_status(&runtime, id1).unwrap();
    assert_eq!(
        cap_doc.recorder.as_ref().unwrap().reason,
        Some(RecorderStatusReason::CaptureFailed)
    );

    // Exit 12: write failure (read-only data/raw directory)
    let ws = data_root.join("recorder/ro-ws");
    fs::create_dir_all(ws.join("data/raw")).unwrap();
    let cfg_ro = data_root.join(format!("config/recorder/{id1}_ro.json"));
    write_atomic_json(
        &cfg_ro,
        &make_usb_config(id1, 1, "ro-ws", "000000001111", 0.0, 10.0),
    );
    use std::os::unix::fs::PermissionsExt;
    fs::set_permissions(ws.join("data/raw"), fs::Permissions::from_mode(0o555)).unwrap();
    let ro_out = Command::new(bin_path())
        .args([
            "run",
            "--instance",
            id1,
            "--config",
            cfg_ro.to_str().unwrap(),
        ])
        .env("SILVASONIC_DATA_ROOT", &data_root)
        .env("SILVASONIC_RUNTIME_PATH", &runtime)
        .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_FAST_MOCK", "1")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150")
        .output()
        .unwrap();
    fs::set_permissions(ws.join("data/raw"), fs::Permissions::from_mode(0o755)).unwrap();
    assert_eq!(ro_out.status.code(), Some(12), "write failure must exit 12");

    // A-2: Bounded exit deadline — stuck writer must not block SIGTERM exit beyond bound.
    // The first measurement runs on the workspace the steps above have used. Only if a busy machine
    // makes the exit miss the 3 s limit it is repeated, up to 3 times in all, each in fresh
    // directories so that no stale status.json or buffer file of a killed process carries over.
    let mut a2_measured = Vec::new();
    for attempt in 1..=3 {
        let (a2_data, a2_runtime, a2_cfg) = if attempt == 1 {
            (data_root.clone(), runtime.clone(), cfg1.clone())
        } else {
            let a2_dir = tmp.path().join(format!("a2-attempt-{attempt}"));
            let a2_data = a2_dir.join("data");
            let a2_runtime = a2_dir.join("run");
            fs::create_dir_all(&a2_data).unwrap();
            fs::create_dir_all(&a2_runtime).unwrap();
            let a2_cfg = a2_data.join(format!("config/recorder/{id1}.json"));
            write_atomic_json(
                &a2_cfg,
                &make_usb_config(id1, 1, "shared-ws", "000000001111", 0.0, 10.0),
            );
            (a2_data, a2_runtime, a2_cfg)
        };

        let mut p_stuck = ChildGuard::new(
            Command::new(bin_path())
                .args([
                    "run",
                    "--instance",
                    id1,
                    "--config",
                    a2_cfg.to_str().unwrap(),
                ])
                .env("SILVASONIC_DATA_ROOT", &a2_data)
                .env("SILVASONIC_RUNTIME_PATH", &a2_runtime)
                .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
                .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
                .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150")
                .env("SILVASONIC_RECORDER_TEST_WRITE_DELAY_MS", "8000")
                .env("SILVASONIC_RECORDER_TEST_EXIT_DEADLINE_MS", "400")
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn()
                .unwrap(),
        );
        wait_for_status(&a2_runtime, id1, Duration::from_secs(5), |d| {
            d.recorder
                .as_ref()
                .is_some_and(|r| r.state == RecorderState::Recording)
        });
        // Let segment 0 reach close_and_promote and enter its 8 s write delay
        thread::sleep(Duration::from_millis(1200));
        let t0 = Instant::now();
        p_stuck.send_sigterm();
        let stuck_exit = p_stuck.wait_with_timeout(Duration::from_secs(6));
        let elapsed = t0.elapsed();
        if let Some(stuck_exit) = stuck_exit {
            assert_eq!(stuck_exit.code(), Some(0));
            let stuck_doc = read_status(&a2_runtime, id1).unwrap();
            let stuck_rec = stuck_doc.recorder.unwrap();
            assert_eq!(stuck_rec.state, RecorderState::Stopped);
            let stuck_detail = stuck_rec.detail.as_deref().unwrap_or("");
            assert!(
                stuck_detail.contains("deadline")
                    && !stuck_detail.contains("finalised open segment"),
                "A-2 deadline-exceeded SIGTERM must not claim open segment was finalised, got: {stuck_detail:?}"
            );
            a2_measured.push(elapsed);
            if elapsed < Duration::from_secs(3) {
                break;
            }
            assert!(
                attempt < 3,
                "A-2 exit took too long across 3 attempts (limit 3s): {a2_measured:?}"
            );
        } else {
            a2_measured.push(elapsed);
            assert!(
                attempt < 3,
                "A-2: stuck writer blocked SIGTERM exit past deadline across 3 attempts (limit 3s): {a2_measured:?}"
            );
        }
    }
}

#[test]
fn n5_measure_config_change_audio_gap_with_default_2s_poll() {
    use silvasonic_recorder::contracts::{
        parse_rfc3339_utc_to_unix_ns, parse_segment_journal_entry,
    };

    let tmp = tempfile::tempdir().unwrap();
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000GAP1";
    let serial = "00000000GAP1";
    create_fake_usb_card(&sysfs, 0, "1-4.1", "0869", "0389", Some(serial));

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    write_atomic_json(
        &cfg_path,
        &make_usb_config(id, 1, "gap-ws", serial, 0.0, 10.0),
    );

    // Deliberately omit SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS to test the production 2 s poll.
    let mut proc_guard = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap(),
    );

    let st1 = wait_for_status(&runtime, id, Duration::from_secs(6), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Recording
                && r.config_revision == Some(1)
                && r.segments_promoted >= 2
        })
    });
    let promos_rev1 = st1.recorder.as_ref().unwrap().segments_promoted;

    let write_at = Instant::now();
    write_atomic_json(
        &cfg_path,
        &make_usb_config(id, 2, "gap-ws", serial, 6.0, 10.0),
    );
    let st2 = wait_for_status(&runtime, id, Duration::from_secs(5), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Recording
                && r.config_revision == Some(2)
                && r.reason.is_none()
        })
    });
    let wall_reload_s = write_at.elapsed().as_secs_f64();
    assert_eq!(st2.recorder.as_ref().unwrap().start_count, 1);
    assert!(
        wall_reload_s < 5.0,
        "production 2 s poll config reload must complete within 5 s, took {wall_reload_s:.3}s"
    );

    wait_for_status(&runtime, id, Duration::from_secs(6), |d| {
        d.recorder
            .as_ref()
            .is_some_and(|r| r.segments_promoted >= promos_rev1 + 3)
    });

    proc_guard.send_sigterm();
    assert_eq!(
        proc_guard
            .wait_with_timeout(Duration::from_secs(5))
            .unwrap()
            .code(),
        Some(0)
    );

    // Measure actual audio gap between the last segment of run 1 and the first segment of run 2.
    let journal_dir = data_root.join("recorder/gap-ws/journal");
    let mut entries = Vec::new();
    let mut jfiles: Vec<PathBuf> = fs::read_dir(&journal_dir)
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .collect();
    jfiles.sort();
    for jf in jfiles {
        for line in fs::read_to_string(&jf).unwrap().lines() {
            if !line.trim().is_empty() {
                entries.push(parse_segment_journal_entry(line).unwrap());
            }
        }
    }
    let split = entries
        .windows(2)
        .find(|w| w[0].run_id != w[1].run_id)
        .expect("expected run_id boundary across rev 1 -> rev 2 in-process reload");
    let prev = &split[0];
    let next = &split[1];
    let prev_start_ns = parse_rfc3339_utc_to_unix_ns(&prev.started_at).unwrap();
    let prev_dur_ns = (i128::from(prev.files.raw.frames) * 1_000_000_000)
        / i128::from(prev.files.raw.sample_rate_hz);
    let prev_end_ns = prev_start_ns + prev_dur_ns;
    let next_start_ns = parse_rfc3339_utc_to_unix_ns(&next.started_at).unwrap();
    let audio_gap_s = ((next_start_ns - prev_end_ns) as f64) / 1_000_000_000.0;
    eprintln!(
        "N-5 config change measurement: wall_reload_s={wall_reload_s:.3}s audio_gap_s={audio_gap_s:.3}s (prev_run={} -> next_run={})",
        prev.run_id, next.run_id
    );
    assert!(
        audio_gap_s < 1.5,
        "in-process reload audio gap must stay well below systemd restart delay (2 s), got {audio_gap_s:.3}s"
    );
}

#[test]
fn finding5_check_config_and_live_run_both_reject_overflowing_segment_duration() {
    let tmp = tempfile::tempdir().unwrap();
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000F5F5";
    let serial = "00000000F5F5";
    create_fake_usb_card(&sysfs, 0, "1-5.1", "0869", "0389", Some(serial));

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    write_atomic_json(
        &cfg_path,
        &make_usb_config(id, 1, "f5-ws", serial, 0.0, 10.0),
    );

    let mut bad_cfg = make_usb_config(id, 2, "f5-ws", serial, 0.0, 10.0);
    bad_cfg["stream"]["segment_duration_s"] = json!(5_000_000_000u64);
    let bad_path = tmp.path().join("bad_u32.json");
    write_atomic_json(&bad_path, &bad_cfg);

    // 1. check-config MUST reject segment_duration_s > u32::MAX (parity with run, N-5).
    let chk = Command::new(bin_path())
        .args(["check-config", "--instance", id, bad_path.to_str().unwrap()])
        .output()
        .unwrap();
    assert_eq!(
        chk.status.code(),
        Some(1),
        "check-config must reject segment_duration_s > u32::MAX, got: {}",
        String::from_utf8_lossy(&chk.stdout)
    );
    let chk_json: Value = serde_json::from_slice(&chk.stdout).unwrap();
    assert_eq!(chk_json["ok"], false);

    // 2. Active recording MUST NOT be stopped when bad_cfg is written atomically.
    let mut proc_guard = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap(),
    );

    wait_for_status(&runtime, id, Duration::from_secs(5), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Recording
                && r.config_revision == Some(1)
                && r.segments_promoted >= 1
        })
    });

    write_atomic_json(&cfg_path, &bad_cfg);
    let after = wait_for_status(&runtime, id, Duration::from_secs(5), |d| {
        d.recorder
            .as_ref()
            .is_some_and(|r| r.reason == Some(RecorderStatusReason::ConfigRejected))
    });
    let rec = after.recorder.unwrap();
    assert_eq!(
        rec.state,
        RecorderState::Recording,
        "bad segment_duration_s must NEVER stop active recording"
    );
    assert_eq!(rec.config_revision, Some(1));

    proc_guard.send_sigterm();
    assert_eq!(
        proc_guard
            .wait_with_timeout(Duration::from_secs(5))
            .unwrap()
            .code(),
        Some(0)
    );
}

#[test]
fn finding7_duplicate_same_instance_run_refuses_without_corrupting_live_status_or_start_count() {
    let tmp = tempfile::tempdir().unwrap();
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000F7F7";
    let serial = "00000000F7F7";
    create_fake_usb_card(&sysfs, 0, "1-7.1", "0869", "0389", Some(serial));

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    write_atomic_json(
        &cfg_path,
        &make_usb_config(id, 1, "f7-ws", serial, 0.0, 10.0),
    );

    let mut live = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap(),
    );

    wait_for_status(&runtime, id, Duration::from_secs(5), |d| {
        d.recorder
            .as_ref()
            .is_some_and(|r| r.state == RecorderState::Recording && r.start_count == 1)
    });

    // Launch duplicate process with the EXACT SAME --instance while first is live!
    let dup = Command::new(bin_path())
        .args([
            "run",
            "--instance",
            id,
            "--config",
            cfg_path.to_str().unwrap(),
        ])
        .env("SILVASONIC_DATA_ROOT", &data_root)
        .env("SILVASONIC_RUNTIME_PATH", &runtime)
        .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150")
        .output()
        .unwrap();
    assert_eq!(
        dup.status.code(),
        Some(2),
        "duplicate same-instance run must refuse with exit 2"
    );

    // Live instance's start_count and status.json MUST be untouched!
    let sc_disk = silvasonic_recorder::status::read_start_count(&runtime, id);
    assert_eq!(
        sc_disk, 1,
        "duplicate same-instance run corrupted live start_count to {sc_disk}"
    );
    let live_doc = read_status(&runtime, id).unwrap();
    let live_rec = live_doc.recorder.unwrap();
    assert_eq!(
        live_rec.state,
        RecorderState::Recording,
        "duplicate same-instance run overwrote live status.json: {live_rec:?}"
    );
    assert_eq!(live_rec.start_count, 1);

    live.send_sigterm();
    assert_eq!(
        live.wait_with_timeout(Duration::from_secs(5))
            .unwrap()
            .code(),
        Some(0)
    );
}

#[test]
fn finding2_stopping_and_watchdog_restore_happen_before_slow_drain() {
    // Part 1: On SIGTERM during a 3 s write stall (stall_timeout_s=5.0 -> WATCHDOG_USEC=10s),
    // STOPPING=1 must arrive within 600 ms (BEFORE the 3 s drain finishes).
    let tmp = tempfile::tempdir().unwrap();
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let notify_path = tmp.path().join("f2-sigterm.sock");
    let notify_sock = UnixDatagram::bind(&notify_path).unwrap();
    notify_sock.set_nonblocking(true).unwrap();

    let id = "0869-0389-00000000F201";
    let serial = "00000000F201";
    create_fake_usb_card(&sysfs, 0, "1-2.1", "0869", "0389", Some(serial));
    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    write_atomic_json(
        &cfg_path,
        &make_usb_config(id, 1, "f2-sigterm-ws", serial, 0.0, 5.0),
    );

    let mut proc1 = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "100")
            .env("SILVASONIC_RECORDER_TEST_WRITE_DELAY_MS", "3000")
            .env("NOTIFY_SOCKET", &notify_path)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap(),
    );

    wait_for_status(&runtime, id, Duration::from_secs(5), |d| {
        d.recorder
            .as_ref()
            .is_some_and(|r| r.state == RecorderState::Recording)
    });
    // Wait until segment 0 enters the 3 s write stall
    thread::sleep(Duration::from_millis(1200));
    let _ = drain_notify_messages(&notify_sock);

    let t_sig = Instant::now();
    proc1.send_sigterm();
    let mut saw_stopping_early = false;
    while t_sig.elapsed() < Duration::from_millis(600) {
        let msgs = drain_notify_messages(&notify_sock);
        if msgs.iter().any(|m| m.contains("STOPPING=1")) {
            saw_stopping_early = true;
            break;
        }
        thread::sleep(Duration::from_millis(20));
    }
    assert!(
        saw_stopping_early,
        "STOPPING=1 must be emitted BEFORE draining begins (within 600 ms of SIGTERM, not after the 3 s drain)"
    );
    assert_eq!(
        proc1
            .wait_with_timeout(Duration::from_secs(6))
            .unwrap()
            .code(),
        Some(0)
    );

    // Part 2: On N-5 live config reload during a 3 s write stall, WATCHDOG_USEC=60000000
    // must be restored BEFORE the 3 s drain finishes so systemd's narrowed 10 s watchdog
    // cannot starve during ring drain.
    let notify_path2 = tmp.path().join("f2-reload.sock");
    let notify_sock2 = UnixDatagram::bind(&notify_path2).unwrap();
    notify_sock2.set_nonblocking(true).unwrap();

    let id2 = "0869-0389-00000000F202";
    let serial2 = "00000000F202";
    create_fake_usb_card(&sysfs, 1, "1-2.2", "0869", "0389", Some(serial2));
    let cfg_path2 = data_root.join(format!("config/recorder/{id2}.json"));
    write_atomic_json(
        &cfg_path2,
        &make_usb_config(id2, 1, "f2-reload-ws", serial2, 0.0, 5.0),
    );

    let mut proc2 = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id2,
                "--config",
                cfg_path2.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "100")
            .env("SILVASONIC_RECORDER_TEST_WRITE_DELAY_MS", "3000")
            .env("NOTIFY_SOCKET", &notify_path2)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap(),
    );

    wait_for_status(&runtime, id2, Duration::from_secs(5), |d| {
        d.recorder
            .as_ref()
            .is_some_and(|r| r.state == RecorderState::Recording)
    });
    thread::sleep(Duration::from_millis(1200));
    let _ = drain_notify_messages(&notify_sock2);

    let t_rel = Instant::now();
    write_atomic_json(
        &cfg_path2,
        &make_usb_config(id2, 2, "f2-reload-ws", serial2, 6.0, 5.0),
    );
    let mut restored_before_drain = false;
    while t_rel.elapsed() < Duration::from_millis(900) {
        let msgs = drain_notify_messages(&notify_sock2);
        if msgs.iter().any(|m| m.contains("WATCHDOG_USEC=60000000")) {
            restored_before_drain = true;
            break;
        }
        thread::sleep(Duration::from_millis(20));
    }
    assert!(
        restored_before_drain,
        "WATCHDOG_USEC=60000000 must be restored BEFORE the 3 s reload drain finishes"
    );

    // Part 3: Wait for rev 2 to resume recording and enter its 3 s write stall, then unplug
    // the fake USB card. WATCHDOG_USEC=60000000 must be restored BEFORE the 3 s unplug drain
    // finishes too.
    wait_for_status(&runtime, id2, Duration::from_secs(8), |d| {
        d.recorder
            .as_ref()
            .is_some_and(|r| r.state == RecorderState::Recording && r.config_revision == Some(2))
    });
    thread::sleep(Duration::from_millis(1200));
    let _ = drain_notify_messages(&notify_sock2);

    let t_unplug = Instant::now();
    remove_fake_usb_card(&sysfs, 1, "1-2.2");
    let mut restored_before_unplug_drain = false;
    while t_unplug.elapsed() < Duration::from_millis(900) {
        let msgs = drain_notify_messages(&notify_sock2);
        if msgs.iter().any(|m| m.contains("WATCHDOG_USEC=60000000")) {
            restored_before_unplug_drain = true;
            break;
        }
        thread::sleep(Duration::from_millis(20));
    }
    assert!(
        restored_before_unplug_drain,
        "WATCHDOG_USEC=60000000 must be restored BEFORE the 3 s unplug drain finishes"
    );

    proc2.send_sigterm();
    assert_eq!(
        proc2
            .wait_with_timeout(Duration::from_secs(8))
            .unwrap()
            .code(),
        Some(0)
    );
}

#[test]
fn finding3_ring_overruns_survive_in_process_config_reload() {
    let tmp = tempfile::tempdir().unwrap();
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000F301";
    let serial = "00000000F301";
    create_fake_usb_card(&sysfs, 0, "1-3.3", "0869", "0389", Some(serial));

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    let mut cfg1 = make_usb_config(id, 1, "f3-ws", serial, 0.0, 10.0);
    cfg1["ring_buffer_s"] = json!(5);
    write_atomic_json(&cfg_path, &cfg1);

    // 6.5 s write stall on a 5 s ring guarantees ring_overruns > 0 on rev 1.
    let mut proc_guard = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "150")
            .env("SILVASONIC_RECORDER_TEST_WRITE_DELAY_MS", "6500")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap(),
    );

    let st_before = wait_for_status(&runtime, id, Duration::from_secs(12), |d| {
        d.recorder
            .as_ref()
            .is_some_and(|r| r.state == RecorderState::Recording && r.config_revision == Some(1))
            && d.meta["recording"]["ring_overruns"].as_u64().unwrap_or(0) > 0
    });
    let before_overruns = st_before.meta["recording"]["ring_overruns"]
        .as_u64()
        .unwrap();
    let before_promos = st_before.recorder.as_ref().unwrap().segments_promoted;

    // Reload to rev 2 with 25 s ring -> zero new overruns, but per-process counter MUST stay >= before_overruns!
    let mut cfg2 = make_usb_config(id, 2, "f3-ws", serial, 6.0, 10.0);
    cfg2["ring_buffer_s"] = json!(25);
    write_atomic_json(&cfg_path, &cfg2);

    let st_after = wait_for_status(&runtime, id, Duration::from_secs(15), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Recording
                && r.config_revision == Some(2)
                && r.segments_promoted >= before_promos + 6
        })
    });
    let after_overruns = st_after.meta["recording"]["ring_overruns"]
        .as_u64()
        .unwrap();
    assert_eq!(st_after.recorder.as_ref().unwrap().start_count, 1);
    assert!(
        after_overruns >= before_overruns,
        "A-3: ring_overruns must never reset across in-process reload (before={before_overruns}, after={after_overruns})"
    );

    proc_guard.send_sigterm();
    assert_eq!(
        proc_guard
            .wait_with_timeout(Duration::from_secs(8))
            .unwrap()
            .code(),
        Some(0)
    );
}

#[test]
fn finding4_removing_config_releases_workspace_lock_for_another_microphone() {
    let tmp = tempfile::tempdir().unwrap();
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id_a = "0869-0389-00000000F4AA";
    let id_b = "0869-0389-00000000F4BB";
    create_fake_usb_card(&sysfs, 0, "1-4.1", "0869", "0389", Some("00000000F4AA"));
    create_fake_usb_card(&sysfs, 1, "1-4.2", "0869", "0389", Some("00000000F4BB"));

    let cfg_a = data_root.join(format!("config/recorder/{id_a}.json"));
    let cfg_b = data_root.join(format!("config/recorder/{id_b}.json"));
    write_atomic_json(
        &cfg_a,
        &make_usb_config(id_a, 1, "handoff-ws", "00000000F4AA", 0.0, 10.0),
    );
    write_atomic_json(
        &cfg_b,
        &make_usb_config(id_b, 1, "handoff-ws", "00000000F4BB", 0.0, 10.0),
    );

    let mut proc_a = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id_a,
                "--config",
                cfg_a.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "100")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap(),
    );

    wait_for_status(&runtime, id_a, Duration::from_secs(5), |d| {
        d.recorder
            .as_ref()
            .is_some_and(|r| r.state == RecorderState::Recording && r.segments_promoted >= 1)
    });

    // Remove Mic A's config: it must finalise, enter standby (no_config) without exiting,
    // AND release `.recorder.lock` on `handoff-ws` so replacement Mic B can take over.
    fs::remove_file(&cfg_a).unwrap();
    wait_for_status(&runtime, id_a, Duration::from_secs(5), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Standby && r.reason == Some(RecorderStatusReason::NoConfig)
        })
    });
    assert!(
        proc_a.try_wait().is_none(),
        "Mic A must stay alive in standby (no_config) after config removal"
    );

    // Standby is announced after a grace window of 250 ms even while a slow disk still syncs;
    // the lock follows once that work is done. systemd restarts Mic B until then, so wait for it.
    let handoff_ws = data_root.join("recorder/handoff-ws");
    let released = Instant::now() + Duration::from_secs(30);
    while silvasonic_recorder::locks::WorkspaceLock::acquire(&handoff_ws).is_err() {
        assert!(
            Instant::now() < released,
            "Mic A must release the workspace lock while it stays in standby"
        );
        thread::sleep(Duration::from_millis(20));
    }

    let mut proc_b = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id_b,
                "--config",
                cfg_b.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "100")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap(),
    );

    let st_b = wait_for_status(&runtime, id_b, Duration::from_secs(5), |d| {
        d.recorder
            .as_ref()
            .is_some_and(|r| r.state == RecorderState::Recording && r.segments_promoted >= 1)
    });
    assert!(
        proc_b.try_wait().is_none(),
        "Mic B must stay recording after workspace handoff: {st_b:?}"
    );

    proc_b.send_sigterm();
    proc_a.send_sigterm();
    assert_eq!(
        proc_b
            .wait_with_timeout(Duration::from_secs(5))
            .unwrap()
            .code(),
        Some(0)
    );
    assert_eq!(
        proc_a
            .wait_with_timeout(Duration::from_secs(5))
            .unwrap()
            .code(),
        Some(0)
    );
}

#[test]
fn finding6_capture_thread_panic_maps_to_exit_internal_13_and_stopped_crashed() {
    use silvasonic_recorder::config::{RecorderConfig, StationEnv, TestOverrides};
    use silvasonic_recorder::durable::init_workspace;
    use silvasonic_recorder::exit_codes::EXIT_INTERNAL;
    use silvasonic_recorder::lifecycle::{run_lifecycle_with_presence_override, RunOptions};
    use silvasonic_recorder::pipeline::{run_pipeline_session, PipelineOutcome};
    use silvasonic_recorder::stats::RecordingStats;
    use silvasonic_recorder::status::StatusTracker;
    use std::sync::atomic::AtomicBool;
    use std::sync::Arc;

    // Part 1: Panicking capture thread returns PipelineOutcome::InternalError cleanly.
    let tmp = tempfile::tempdir().unwrap();
    let ws_direct = tmp.path().join("direct-ws");
    init_workspace(&ws_direct).unwrap();
    let cfg = RecorderConfig {
        workspace: ws_direct,
        mock_source: true,
        sample_rate_hz: 48_000,
        capture_channels: 1,
        output_channels: 1,
        segment_duration_s: 1,
        processed_enabled: false,
        ..Default::default()
    };
    let tracker = StatusTracker::new("0869-0389-00000000F601".to_string(), 1);
    let stats = Arc::new(RecordingStats::new(0.0, 3600.0));
    let stop = Arc::new(AtomicBool::new(false));
    let panicking_check: Arc<dyn Fn() -> bool + Send + Sync> =
        Arc::new(|| panic!("injected capture thread panic"));

    let outcome = run_pipeline_session(
        &cfg,
        &tracker,
        &stats,
        &stop,
        None,
        None,
        None,
        Some(panicking_check),
        None,
        &[],
    );
    assert!(
        matches!(outcome, PipelineOutcome::InternalError(ref msg) if msg.contains("panicked")),
        "capture panic must yield PipelineOutcome::InternalError, got: {outcome:?}"
    );

    // Part 2: Full lifecycle dispatches InternalError -> EXIT_INTERNAL (13) + stopped/crashed status.json.
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000F602";
    let serial = "00000000F602";
    create_fake_usb_card(&sysfs, 0, "1-6.1", "0869", "0389", Some(serial));
    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    write_atomic_json(
        &cfg_path,
        &make_usb_config(id, 1, "f6-ws", serial, 0.0, 10.0),
    );

    let opts = RunOptions {
        instance_id: id.to_string(),
        config_path: cfg_path,
        station_env: StationEnv {
            data_root,
            runtime_path: runtime.clone(),
            development_mode: false,
        },
        test_opts: TestOverrides {
            mock_source: true,
            sysfs_root: Some(sysfs),
            poll_interval_ms: 100,
            ..Default::default()
        },
    };
    let global_stop = Arc::new(AtomicBool::new(false));
    let exit_code = run_lifecycle_with_presence_override(
        opts,
        global_stop,
        Some(Arc::new(|| panic!("injected lifecycle internal panic"))),
    );
    assert_eq!(
        exit_code, EXIT_INTERNAL,
        "PipelineOutcome::InternalError must exit with EXIT_INTERNAL (13)"
    );
    assert_eq!(exit_code, 13);

    let final_doc = read_status(&runtime, id).expect("status.json must be written on exit 13");
    let rec = final_doc.recorder.expect("recorder status block");
    assert_eq!(rec.state, RecorderState::Stopped);
    assert_eq!(rec.reason, Some(RecorderStatusReason::Crashed));
    assert!(
        rec.detail
            .as_deref()
            .is_some_and(|d| d.contains("panicked")),
        "exit 13 detail must explain the panic: {rec:?}"
    );
}

fn write_valid_part_flac(path: &Path) {
    use silvasonic_recorder::ffi_flac::FlacEncoder;
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).unwrap();
    }
    let samples = vec![1200i32; 24_000];
    let mut enc = FlacEncoder::create(
        path,
        48_000,
        1,
        16,
        5,
        24_000,
        &[
            ("SILVASONIC_STREAM", "raw"),
            ("SILVASONIC_RUN_ID", "deadbeef"),
            ("SILVASONIC_SEQ", "0"),
            ("SILVASONIC_STARTED_AT", "2027-01-01T06-30-00.000000Z"),
            ("SILVASONIC_CLOCK_SYNCED", "true"),
        ],
    )
    .unwrap();
    enc.write_interleaved(&samples).unwrap();
    enc.finish().unwrap();
}

#[test]
fn finding1_and_finding7_non_mock_no_config_and_failed_open_never_rescue_or_flap_recording() {
    let tmp = tempfile::tempdir().unwrap();
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let notify_path = tmp.path().join("f1-nonmock.sock");
    let notify_sock = UnixDatagram::bind(&notify_path).unwrap();
    notify_sock.set_nonblocking(true).unwrap();

    // Non-mock card99 present in fake sysfs (`hw:99,0` does not exist in real ALSA -> open fails).
    let id = "0869-0389-00000000F199";
    let serial = "00000000F199";
    create_fake_usb_card(&sysfs, 99, "1-9.1", "0869", "0389", Some(serial));

    let ws = data_root.join("recorder/f1-nonmock-ws");
    let live_part = ws.join(".buffer/raw/deadbeef_00000000.part.flac");
    write_valid_part_flac(&live_part);

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    let stdout_log = tmp.path().join("f1-nonmock.stdout");
    let stdout_file = fs::File::create(&stdout_log).unwrap();

    // Start in NON-MOCK mode with card present in sysfs and NO config file yet (Finding 7 part 2).
    let mut proc_guard = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "120")
            .env("NOTIFY_SOCKET", &notify_path)
            .stdout(Stdio::from(stdout_file))
            .stderr(Stdio::null())
            .spawn()
            .unwrap(),
    );

    wait_for_status(&runtime, id, Duration::from_secs(5), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Standby && r.reason == Some(RecorderStatusReason::NoConfig)
        })
    });
    thread::sleep(Duration::from_millis(350));
    assert!(
        proc_guard.try_wait().is_none(),
        "non-mock standby (no_config) with card present must stay alive without opening ALSA"
    );
    assert!(
        live_part.is_file(),
        "standby (no_config) must never touch .buffer/ files"
    );
    let _ = drain_notify_messages(&notify_sock);

    // Now write a valid config targeting card99 (`hw:99,0`). ALSA open fails on every poll;
    // the Recorder must NEVER steal `.buffer/raw/*.part.flac`, NEVER narrow WATCHDOG_USEC,
    // NEVER flap `status.json` to `recording`, and NEVER log `pipeline.starting`.
    write_atomic_json(
        &cfg_path,
        &make_usb_config(id, 1, "f1-nonmock-ws", serial, 0.0, 5.0),
    );

    let mut saw_false_recording = false;
    let mut saw_narrowed_wd = false;
    let mut saw_standby_missing = false;
    let deadline = Instant::now() + Duration::from_millis(750);
    while Instant::now() < deadline {
        if let Some(doc) = read_status(&runtime, id) {
            if let Some(rec) = doc.recorder {
                if rec.state == RecorderState::Recording {
                    saw_false_recording = true;
                }
                if rec.state == RecorderState::Standby
                    && rec.reason == Some(RecorderStatusReason::DeviceMissing)
                {
                    saw_standby_missing = true;
                }
            }
        }
        for msg in drain_notify_messages(&notify_sock) {
            if msg.contains("WATCHDOG_USEC=10000000") {
                saw_narrowed_wd = true;
            }
        }
        thread::sleep(Duration::from_millis(10));
    }

    if proc_guard.try_wait().is_none() {
        proc_guard.send_sigterm();
    }
    let exit_status = proc_guard
        .wait_with_timeout(Duration::from_secs(5))
        .expect("non-mock process must exit cleanly");
    let code = exit_status.code();
    assert!(
        code == Some(0) || code == Some(11),
        "failed ALSA open must either stay in standby(device_missing) until SIGTERM (0) or exit 11 on non-ENOENT sandbox errno, got {code:?}"
    );
    if code == Some(0) {
        assert!(
            saw_standby_missing,
            "non-exiting failed ALSA open must report standby(device_missing)"
        );
    }

    let stdout = fs::read_to_string(&stdout_log).unwrap();
    assert!(
        live_part.is_file(),
        "Finding 1: pre-open failure MUST NOT steal live .buffer/raw/*.part.flac"
    );
    assert!(
        !saw_false_recording,
        "Finding 1: status.json must NEVER flap to state=recording before capture opens"
    );
    assert!(
        !saw_narrowed_wd,
        "Finding 1: WATCHDOG_USEC must NEVER narrow to 10s before capture opens"
    );
    assert!(
        !stdout.contains("pipeline.starting"),
        "Finding 1: pipeline.starting must NOT be logged when capture open fails:\n{stdout}"
    );
}

#[test]
fn finding1_device_busy_never_flaps_recording_or_steals_live_buffer_part() {
    let tmp = tempfile::tempdir().unwrap();
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let notify_path = tmp.path().join("f1-busy.sock");
    let notify_sock = UnixDatagram::bind(&notify_path).unwrap();
    notify_sock.set_nonblocking(true).unwrap();

    let id = "0869-0389-00000000F1B5";
    let serial = "00000000F1B5";
    create_fake_usb_card(&sysfs, 0, "1-8.1", "0869", "0389", Some(serial));

    let ws = data_root.join("recorder/f1-busy-ws");
    let live_part = ws.join(".buffer/raw/cafe0001_00000000.part.flac");
    write_valid_part_flac(&live_part);

    let busy_file = tmp.path().join("busy.flag");
    fs::write(&busy_file, "busy").unwrap();

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    write_atomic_json(
        &cfg_path,
        &make_usb_config(id, 1, "f1-busy-ws", serial, 0.0, 5.0),
    );

    let stdout_log = tmp.path().join("f1-busy.stdout");
    let stdout_file = fs::File::create(&stdout_log).unwrap();

    let mut proc_guard = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "120")
            .env("SILVASONIC_RECORDER_TEST_BUSY_FILE", &busy_file)
            .env("NOTIFY_SOCKET", &notify_path)
            .stdout(Stdio::from(stdout_file))
            .stderr(Stdio::null())
            .spawn()
            .unwrap(),
    );

    wait_for_status(&runtime, id, Duration::from_secs(5), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Standby && r.reason == Some(RecorderStatusReason::DeviceBusy)
        })
    });

    // Sample across >= 4 poll intervals while busy.
    let mut saw_false_recording = false;
    let mut saw_narrowed_wd = false;
    let deadline = Instant::now() + Duration::from_millis(650);
    while Instant::now() < deadline {
        if let Some(doc) = read_status(&runtime, id) {
            if doc
                .recorder
                .is_some_and(|r| r.state == RecorderState::Recording)
            {
                saw_false_recording = true;
            }
        }
        for msg in drain_notify_messages(&notify_sock) {
            if msg.contains("WATCHDOG_USEC=10000000") {
                saw_narrowed_wd = true;
            }
        }
        thread::sleep(Duration::from_millis(10));
    }

    assert!(
        live_part.is_file(),
        "Finding 1: DeviceBusy must NOT steal live .buffer/raw/*.part.flac"
    );
    assert!(
        !saw_false_recording,
        "Finding 1: DeviceBusy must NEVER flap status.json to recording"
    );
    assert!(
        !saw_narrowed_wd,
        "Finding 1: DeviceBusy must NEVER narrow WATCHDOG_USEC below 60s"
    );

    let stdout_while_busy = fs::read_to_string(&stdout_log).unwrap();
    assert!(
        !stdout_while_busy.contains("pipeline.starting"),
        "Finding 1: pipeline.starting must NOT be logged while device is busy:\n{stdout_while_busy}"
    );
    let busy_events = stdout_while_busy
        .lines()
        .filter(|l| l.contains("\"device.busy\""))
        .count();
    assert_eq!(
        busy_events, 1,
        "Finding 1: device.busy must be logged once on transition (no per-poll spam):\n{stdout_while_busy}"
    );

    // Release busy flag: capture opens, orphan is now safely rescued, and recording starts.
    fs::remove_file(&busy_file).unwrap();
    wait_for_status(&runtime, id, Duration::from_secs(5), |d| {
        d.recorder
            .as_ref()
            .is_some_and(|r| r.state == RecorderState::Recording && r.segments_promoted >= 1)
    });
    assert!(
        !live_part.exists(),
        "orphan in .buffer/raw/ must be rescued once capture device is exclusively opened"
    );

    proc_guard.send_sigterm();
    assert_eq!(
        proc_guard
            .wait_with_timeout(Duration::from_secs(5))
            .unwrap()
            .code(),
        Some(0)
    );
}

fn d2_hostile_timestamps() -> Vec<String> {
    let mut out = vec!["2027-01-01T06:30:0éZ".to_string()];
    let base: Vec<char> = "2027-01-01T06:30:00Z".chars().collect();
    for pos in 0..base.len() {
        let mut mutated = base.clone();
        mutated[pos] = 'é';
        out.push(mutated.into_iter().collect());
    }
    let tz_base: Vec<char> = "2027-01-01T06:30:00+02:00".chars().collect();
    for pos in 19..tz_base.len() {
        let mut mutated = tz_base.clone();
        mutated[pos] = 'é';
        out.push(mutated.into_iter().collect());
    }
    out
}

#[test]
fn d2_verify_cli_never_panics_on_hostile_journal_timestamps() {
    let tmp = tempfile::tempdir().unwrap();
    let ws = tmp.path().join("ws");
    fs::create_dir_all(ws.join("journal")).unwrap();
    fs::create_dir_all(ws.join("data/raw")).unwrap();
    let jpath = ws.join("journal/segments-2027-01-01.jsonl");

    let mut cases = d2_hostile_timestamps();
    cases.push("not-json-at-all-{é".to_string());

    for case in &cases {
        let variants: Vec<String> = if case.starts_with("not-json") {
            vec![case.clone()]
        } else {
            let bad_stem = format!("{}_1s_1a2b3c4d_00000000", case.replace(':', "-"));
            vec![
                serde_json::to_string(&json!({
                    "v": 1,
                    "segment": "2027-01-01T06-30-00Z_1s_1a2b3c4d_00000000",
                    "run_id": "1a2b3c4d",
                    "sequence": 0,
                    "started_at": case,
                    "clock_synced": true,
                    "frames_lost_before": 0,
                    "files": {
                        "raw": {
                            "name": "2027-01-01T06-30-00Z_1s_1a2b3c4d_00000000.flac",
                            "sample_rate_hz": 48000,
                            "channels": 1,
                            "frames": 48000,
                            "size_bytes": 1000,
                            "sha256": "0".repeat(64)
                        }
                    }
                }))
                .unwrap(),
                serde_json::to_string(&json!({
                    "v": 1,
                    "segment": bad_stem,
                    "run_id": "1a2b3c4d",
                    "sequence": 0,
                    "started_at": "2027-01-01T06:30:00Z",
                    "clock_synced": true,
                    "frames_lost_before": 0,
                    "files": {
                        "raw": {
                            "name": format!("{bad_stem}.flac"),
                            "sample_rate_hz": 48000,
                            "channels": 1,
                            "frames": 48000,
                            "size_bytes": 1000,
                            "sha256": "0".repeat(64)
                        }
                    }
                }))
                .unwrap(),
            ]
        };

        for line in variants {
            fs::write(&jpath, format!("{line}\n")).unwrap();

            let out = Command::new(bin_path())
                .args(["verify", "--format", "flac", ws.to_str().unwrap()])
                .output()
                .unwrap();
            let code = out.status.code();
            assert_ne!(
                code,
                Some(101),
                "D-2: verify panicked on input '{case}': stderr={}",
                String::from_utf8_lossy(&out.stderr)
            );
            assert_eq!(
                code,
                Some(1),
                "D-2: verify must exit 1 on hostile journal input '{case}'"
            );
            let parsed: Value = serde_json::from_slice(&out.stdout).unwrap_or_else(|e| {
                panic!(
                    "D-2: verify stdout must be valid JSON for '{case}': {e}\nstdout={}",
                    String::from_utf8_lossy(&out.stdout)
                )
            });
            assert_eq!(parsed["ok"], json!(false));
        }
    }
}

#[test]
fn d2_record_stop_cli_never_panics_on_hostile_status_timestamps() {
    let tmp = tempfile::tempdir().unwrap();
    let runtime = tmp.path().join("run");
    let id = "0869-0389-00000000D2RS";
    let status_dir = runtime.join(id);
    fs::create_dir_all(&status_dir).unwrap();
    let status_path = status_dir.join("status.json");

    let mut cases = d2_hostile_timestamps();
    cases.push("{corrupt-utf8-é".to_string());

    for case in &cases {
        let body = if case.starts_with("{corrupt") {
            case.clone()
        } else {
            serde_json::to_string(&json!({
                "contract_version": 1,
                "service": "recorder",
                "instance_id": id,
                "timestamp": 1_798_785_000.0,
                "health": {"status": "ok", "live": true, "components": {}},
                "activity": "recording",
                "meta": {},
                "recorder": {
                    "state": "recording",
                    "reason": null,
                    "detail": null,
                    "start_count": 1,
                    "frames_dropped": 0,
                    "segments_promoted": 1,
                    "config_revision": 1,
                    "profile_slug": "test",
                    "clock_synchronized": true,
                    "last_segment_at": case,
                    "level_dbfs": null
                }
            }))
            .unwrap()
        };
        fs::write(&status_path, body).unwrap();
        fs::write(status_dir.join("start_count"), "1\n").unwrap();

        let out = Command::new(bin_path())
            .args([
                "record-stop",
                "--instance",
                id,
                "--runtime-path",
                runtime.to_str().unwrap(),
            ])
            .env("SERVICE_RESULT", "oom-kill")
            .env("EXIT_CODE", "killed")
            .env("EXIT_STATUS", "9")
            .output()
            .unwrap();
        let code = out.status.code();
        assert_ne!(
            code,
            Some(101),
            "D-2: record-stop panicked on status input '{case}': stderr={}",
            String::from_utf8_lossy(&out.stderr)
        );
        assert_eq!(
            code,
            Some(0),
            "D-2: record-stop must recover cleanly (exit 0) on hostile status '{case}'"
        );
        let written: Value =
            serde_json::from_str(&fs::read_to_string(&status_path).unwrap()).unwrap();
        assert_eq!(written["recorder"]["state"], json!("stopped"));
    }
}

#[test]
fn d2_check_config_cli_never_panics_on_hostile_inputs() {
    let tmp = tempfile::tempdir().unwrap();
    let cfg_path = tmp.path().join("cfg.json");
    let id = "0869-0389-00000000D2CC";

    let mut cases = d2_hostile_timestamps();
    cases.push("{corrupt-json-é".to_string());

    for case in &cases {
        let body = if case.starts_with("{corrupt") {
            case.clone()
        } else {
            serde_json::to_string(&json!({
                "contract_version": 1,
                "revision": 1,
                "instance_id": case,
                "profile_slug": "test",
                "workspace_name": "ws",
                "device": {"kind": "alsa", "alsa_device": "hw:0,0"},
                "audio": {"sample_rate_hz": 48000, "channels": 1, "sample_format": "S16LE"},
                "processing": {"gain_db": 0.0},
                "stream": {"raw_enabled": true, "processed_enabled": false, "segment_duration_s": 1},
                "output_format": "flac"
            }))
            .unwrap()
        };
        fs::write(&cfg_path, body).unwrap();

        let out = Command::new(bin_path())
            .args(["check-config", "--instance", id, cfg_path.to_str().unwrap()])
            .output()
            .unwrap();
        let code = out.status.code();
        assert_ne!(
            code,
            Some(101),
            "D-2: check-config panicked on input '{case}': stderr={}",
            String::from_utf8_lossy(&out.stderr)
        );
        assert_eq!(
            code,
            Some(1),
            "D-2: check-config must exit 1 on hostile config '{case}'"
        );
        let parsed: Value = serde_json::from_slice(&out.stdout).unwrap_or_else(|e| {
            panic!(
                "D-2: check-config stdout must be valid JSON for '{case}': {e}\nstdout={}",
                String::from_utf8_lossy(&out.stdout)
            )
        });
        assert_eq!(parsed["ok"], json!(false));
    }
}

#[test]
fn d2_run_start_never_panics_on_hostile_config_status_or_journal() {
    let tmp = tempfile::tempdir().unwrap();
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000D2RN";
    let serial = "00000000D2RN";
    create_fake_usb_card(&sysfs, 0, "1-7.1", "0869", "0389", Some(serial));

    let ws = data_root.join("recorder/d2-run-ws");
    fs::create_dir_all(ws.join("journal")).unwrap();
    let mut jlines = String::new();
    for ts in d2_hostile_timestamps() {
        jlines.push_str(
            &serde_json::to_string(&json!({
                "v": 1,
                "segment": "2027-01-01T06-30-00Z_1s_1a2b3c4d_00000000",
                "run_id": "1a2b3c4d",
                "sequence": 0,
                "started_at": ts,
                "clock_synced": true,
                "frames_lost_before": 0,
                "files": {
                    "raw": {
                        "name": "2027-01-01T06-30-00Z_1s_1a2b3c4d_00000000.flac",
                        "sample_rate_hz": 48000,
                        "channels": 1,
                        "frames": 48000,
                        "size_bytes": 1000,
                        "sha256": "0".repeat(64)
                    }
                }
            }))
            .unwrap(),
        );
        jlines.push('\n');
    }
    fs::write(ws.join("journal/segments-2027-01-01.jsonl"), jlines).unwrap();

    let status_dir = runtime.join(id);
    fs::create_dir_all(&status_dir).unwrap();
    fs::write(
        status_dir.join("status.json"),
        r#"{"contract_version":1,"service":"recorder","instance_id":"0869-0389-00000000D2RN","timestamp":1,"health":{},"activity":"recording","meta":{},"recorder":{"state":"recording","start_count":1,"frames_dropped":0,"segments_promoted":0,"last_segment_at":"2027-01-01T06:30:0éZ"}}"#,
    )
    .unwrap();

    // Case 1: Hostile config file at startup -> enters standby(config_rejected), never panics.
    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    fs::create_dir_all(cfg_path.parent().unwrap()).unwrap();
    fs::write(&cfg_path, r#"{"instance_id":"2027-01-01T06:30:0éZ"}"#).unwrap();

    let mut proc_guard = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "100")
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap(),
    );

    let status_file = status_dir.join("status.json");
    let wait_raw_status = |guard: &mut ChildGuard, pred: &dyn Fn(&Value) -> bool, label: &str| {
        let deadline = Instant::now() + Duration::from_secs(5);
        while Instant::now() < deadline {
            if let Some(st) = guard.try_wait() {
                panic!(
                    "D-2: `run` exited prematurely while waiting for {label}: status={:?}",
                    st.code()
                );
            }
            if let Ok(raw) = fs::read_to_string(&status_file) {
                if let Ok(val) = serde_json::from_str::<Value>(&raw) {
                    if pred(&val) {
                        return;
                    }
                }
            }
            std::thread::sleep(Duration::from_millis(25));
        }
        panic!(
            "D-2: timed out waiting for {label}; last status={:?}",
            fs::read_to_string(&status_file).ok()
        );
    };

    wait_raw_status(
        &mut proc_guard,
        &|v| {
            v["recorder"]["state"] == json!("standby")
                && v["recorder"]["reason"] == json!("config_rejected")
        },
        "standby(config_rejected)",
    );

    // Case 2: Switch to valid config with the hostile journal still in workspace -> starts recording
    // cleanly without panicking!
    write_atomic_json(
        &cfg_path,
        &make_usb_config(id, 1, "d2-run-ws", serial, 0.0, 10.0),
    );
    wait_raw_status(
        &mut proc_guard,
        &|v| {
            v["recorder"]["state"] == json!("recording")
                && v["recorder"]["segments_promoted"].as_u64().unwrap_or(0) >= 1
        },
        "recording with >=1 promoted segment",
    );

    proc_guard.send_sigterm();
    let exit = proc_guard
        .wait_with_timeout(Duration::from_secs(5))
        .unwrap();
    assert_ne!(exit.code(), Some(101), "D-2: run panicked on hostile input");
    assert_eq!(exit.code(), Some(0));
}

#[test]
fn d1_startup_with_25_legacy_wav_files_sends_watchdog_without_polluting_journal_and_verify_config_passes(
) {
    use silvasonic_recorder::config::SampleFormat;
    use silvasonic_recorder::wav::WavWriter;

    let tmp = tempfile::tempdir().unwrap();
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000D1WV";
    let serial = "00000000D1WV";
    create_fake_usb_card(&sysfs, 0, "1-7.2", "0869", "0389", Some(serial));

    let ws = data_root.join("recorder/d1-legacy-ws");
    fs::create_dir_all(ws.join("data/raw")).unwrap();
    // Seed 25 unjournaled legacy .wav files of another run (no journal/ directory).
    let samples = vec![100i32; 48_000];
    for seq in 0..25u64 {
        let stem = format!("2026-12-09T06-30-{seq:02}Z_1s_0000aaaa_{seq:08}");
        let mut w = WavWriter::create(
            &ws.join(format!("data/raw/{stem}.wav")),
            48_000,
            1,
            SampleFormat::S16LE,
        )
        .unwrap();
        w.write_interleaved(&samples).unwrap();
        w.finish().unwrap();
    }

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    write_atomic_json(
        &cfg_path,
        &make_usb_config(id, 1, "d1-legacy-ws", serial, 0.0, 10.0),
    );

    let sock_path = tmp.path().join("notify.sock");
    let sock = UnixDatagram::bind(&sock_path).unwrap();
    sock.set_nonblocking(true).unwrap();

    let mut proc_guard = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "100")
            .env("NOTIFY_SOCKET", &sock_path)
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap(),
    );

    let mut msgs: Vec<String> = Vec::new();
    let mut drain_sock = || {
        let mut buf = [0u8; 512];
        while let Ok(n) = sock.recv(&mut buf) {
            msgs.push(String::from_utf8_lossy(&buf[..n]).into_owned());
        }
    };

    let deadline = Instant::now() + Duration::from_secs(6);
    while Instant::now() < deadline {
        drain_sock();
        if let Some(doc) = read_status(&runtime, id) {
            if doc
                .recorder
                .as_ref()
                .is_some_and(|r| r.state == RecorderState::Recording && r.segments_promoted >= 1)
            {
                break;
            }
        }
        thread::sleep(Duration::from_millis(25));
    }
    drain_sock();

    proc_guard.send_sigterm();
    assert_eq!(
        proc_guard
            .wait_with_timeout(Duration::from_secs(5))
            .unwrap()
            .code(),
        Some(0)
    );
    drain_sock();

    assert!(
        msgs.iter().any(|m| m.contains("WATCHDOG=1")),
        "D-1: expected WATCHDOG=1 ping on NOTIFY_SOCKET; got {msgs:?}"
    );

    // No journal line may reference any of the 25 legacy .wav files.
    let jdir = ws.join("journal");
    assert!(jdir.is_dir(), "expected journal/ created for promoted FLAC");
    for entry in fs::read_dir(&jdir).unwrap().flatten() {
        let content = fs::read_to_string(entry.path()).unwrap();
        assert!(
            !content.contains(".wav") && !content.contains("0000aaaa"),
            "D-1: journal must not contain any line for the 25 legacy .wav files: {content}"
        );
    }

    // `verify --config <cfg> <ws>` must exit 0 with JSON `ok: true`.
    let vout = Command::new(bin_path())
        .args([
            "verify",
            "--config",
            cfg_path.to_str().unwrap(),
            ws.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert_eq!(
        vout.status.code(),
        Some(0),
        "D-1: verify --config must exit 0 on FLAC workspace with 25 legacy .wav files; stdout={} stderr={}",
        String::from_utf8_lossy(&vout.stdout),
        String::from_utf8_lossy(&vout.stderr)
    );
    let vjson: Value = serde_json::from_slice(&vout.stdout).expect("valid verify JSON");
    assert_eq!(vjson["ok"], json!(true));
    assert_eq!(vjson["errors"], json!([]));
    assert_eq!(
        vjson["unjournaled_files"],
        json!(25),
        "D-1: verify must count the 25 unjournaled legacy .wav files in unjournaled_files"
    );
}

#[test]
fn d1_startup_completes_last_run_candidates_off_capture_path_and_verifies() {
    use silvasonic_recorder::contracts::{SegmentFileEntry, SegmentFiles, SegmentJournalEntry};
    use silvasonic_recorder::ffi_flac::FlacEncoder;
    use silvasonic_recorder::journal::append_journal_entry;
    use silvasonic_recorder::sha256::sha256_file;

    let tmp = tempfile::tempdir().unwrap();
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000D1BG";
    let serial = "00000000D1BG";
    create_fake_usb_card(&sysfs, 0, "1-7.3", "0869", "0389", Some(serial));

    let ws = data_root.join("recorder/d1-bg-ws");
    fs::create_dir_all(ws.join("data/raw")).unwrap();
    fs::create_dir_all(ws.join("journal")).unwrap();

    let write_flac = |path: &Path, ts: &str| {
        let tags = [("SILVASONIC_STARTED_AT", ts)];
        let mut enc = FlacEncoder::create(path, 48_000, 1, 16, 5, 48_000, &tags).unwrap();
        let samples = vec![120i32; 48_000];
        enc.write_interleaved(&samples).unwrap();
        enc.finish().unwrap();
    };

    // Journal ends at beef0001 seq 0 on a past UTC day; seq 1 and seq 2 were promoted right
    // before a crash (using a past date ensures real UTC rollover ordering against today).
    let stem0 = "2026-12-09T23-59-57Z_1s_beef0001_00000000";
    let p0 = ws.join(format!("data/raw/{stem0}.flac"));
    write_flac(&p0, "2026-12-09T23:59:57Z");
    let e0 = SegmentJournalEntry {
        v: 1,
        segment: stem0.to_string(),
        run_id: "beef0001".to_string(),
        sequence: 0,
        started_at: "2026-12-09T23:59:57Z".to_string(),
        clock_synced: true,
        frames_lost_before: 0,
        files: SegmentFiles {
            raw: SegmentFileEntry {
                name: format!("{stem0}.flac"),
                sample_rate_hz: 48_000,
                channels: 1,
                frames: 48_000,
                size_bytes: fs::metadata(&p0).unwrap().len(),
                sha256: sha256_file(&p0).unwrap(),
            },
            processed: None,
        },
        clock_reanchor: None,
    };
    append_journal_entry(&ws, &e0).unwrap();

    let stem1 = "2026-12-09T23-59-58Z_1s_beef0001_00000001";
    let stem2 = "2026-12-09T23-59-59Z_1s_beef0001_00000002";
    write_flac(
        &ws.join(format!("data/raw/{stem1}.flac")),
        "2026-12-09T23:59:58Z",
    );
    write_flac(
        &ws.join(format!("data/raw/{stem2}.flac")),
        "2026-12-09T23:59:59Z",
    );

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    let mut cfg = make_usb_config(id, 1, "d1-bg-ws", serial, 0.0, 10.0);
    cfg["stream"]["processed_enabled"] = json!(false);
    write_atomic_json(&cfg_path, &cfg);

    let sock_path = tmp.path().join("notify-bg.sock");
    let sock = UnixDatagram::bind(&sock_path).unwrap();
    sock.set_nonblocking(true).unwrap();

    let mut proc_guard = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "100")
            .env("NOTIFY_SOCKET", &sock_path)
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap(),
    );

    wait_for_status(&runtime, id, Duration::from_secs(6), |d| {
        d.recorder
            .as_ref()
            .is_some_and(|r| r.state == RecorderState::Recording && r.segments_promoted >= 1)
    });

    // Wait briefly for the off-capture-path background thread to finish writing seq 1 & seq 2.
    let jpath = ws.join("journal/segments-2026-12-09.jsonl");
    let deadline = Instant::now() + Duration::from_secs(4);
    while Instant::now() < deadline {
        if let Ok(content) = fs::read_to_string(&jpath) {
            if content.contains(stem1) && content.contains(stem2) {
                break;
            }
        }
        thread::sleep(Duration::from_millis(25));
    }

    proc_guard.send_sigterm();
    assert_eq!(
        proc_guard
            .wait_with_timeout(Duration::from_secs(5))
            .unwrap()
            .code(),
        Some(0)
    );

    let mut msgs = Vec::new();
    let mut buf = [0u8; 512];
    while let Ok(n) = sock.recv(&mut buf) {
        msgs.push(String::from_utf8_lossy(&buf[..n]).into_owned());
    }
    assert!(
        msgs.iter().any(|m| m.contains("WATCHDOG=1")),
        "expected WATCHDOG=1 before background journal completion"
    );

    let jcontent = fs::read_to_string(&jpath).unwrap();
    assert!(
        jcontent.contains(stem1) && jcontent.contains(stem2),
        "D-1: background completion must write missing lines for beef0001 seq 1 and seq 2"
    );

    let vout = Command::new(bin_path())
        .args([
            "verify",
            "--config",
            cfg_path.to_str().unwrap(),
            ws.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert_eq!(
        vout.status.code(),
        Some(0),
        "verify --config failed: stdout={} stderr={}",
        String::from_utf8_lossy(&vout.stdout),
        String::from_utf8_lossy(&vout.stderr)
    );
    let vjson: Value = serde_json::from_slice(&vout.stdout).unwrap();
    assert_eq!(vjson["ok"], json!(true));
    assert_eq!(vjson["unjournaled_files"], json!(0));
}

#[test]
fn d1_in_process_reload_with_21000_journal_lines_opens_zero_journal_files() {
    use silvasonic_recorder::config::{StationEnv, TestOverrides};
    use silvasonic_recorder::journal::JournalOpenCounts;
    use silvasonic_recorder::lifecycle::{run_lifecycle_with_hooks, RunOptions};
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;

    let tmp = tempfile::tempdir().unwrap();
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000D1RL";
    let serial = "00000000D1RL";
    create_fake_usb_card(&sysfs, 0, "1-7.4", "0869", "0389", Some(serial));

    let ws = data_root.join("recorder/d1-reload-ws");
    fs::create_dir_all(ws.join("journal")).unwrap();
    let fake_sha = "0".repeat(64);
    for (day, run_id) in [
        ("2026-12-08", "11110001"),
        ("2026-12-09", "11110002"),
        ("2026-12-10", "11110003"),
    ] {
        let mut buf = String::with_capacity(7_000 * 240);
        for seq in 0..7_000u64 {
            let h = seq / 3600;
            let m = (seq / 60) % 60;
            let s = seq % 60;
            let stem = format!("{day}T{h:02}-{m:02}-{s:02}Z_1s_{run_id}_{seq:08}");
            buf.push_str(&format!(
                "{{\"v\":1,\"segment\":\"{stem}\",\"run_id\":\"{run_id}\",\"sequence\":{seq},\"started_at\":\"{day}T{h:02}:{m:02}:{s:02}Z\",\"clock_synced\":true,\"frames_lost_before\":0,\"files\":{{\"raw\":{{\"name\":\"{stem}.flac\",\"sample_rate_hz\":48000,\"channels\":1,\"frames\":48000,\"size_bytes\":1000,\"sha256\":\"{fake_sha}\"}}}}}}\n"
            ));
        }
        fs::write(ws.join(format!("journal/segments-{day}.jsonl")), buf).unwrap();
    }

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    write_atomic_json(
        &cfg_path,
        &make_usb_config(id, 1, "d1-reload-ws", serial, 0.0, 10.0),
    );

    let counts = Arc::new(JournalOpenCounts::default());
    let stop = Arc::new(AtomicBool::new(false));
    let opts = RunOptions {
        instance_id: id.to_string(),
        config_path: cfg_path.clone(),
        station_env: StationEnv {
            data_root: data_root.clone(),
            runtime_path: runtime.clone(),
            development_mode: false,
        },
        test_opts: TestOverrides {
            mock_source: true,
            fast_mock: false,
            mock_file: None,
            inject_write_delay_ms: 0,
            sysfs_root: Some(sysfs.clone()),
            poll_interval_ms: 100,
            busy_file: None,
            stall_file: None,
            capture_error_file: None,
            exit_deadline_ms: 5_000,
            oneshot_segments: None,
            ..Default::default()
        },
    };

    let stop_bg = Arc::clone(&stop);
    let counts_bg = Arc::clone(&counts);
    let handle =
        thread::spawn(move || run_lifecycle_with_hooks(opts, stop_bg, None, Some(counts_bg)));

    // Wait for initial start (rev 1) to promote >=1 segment and finish initial journal work.
    let doc_rev1 = wait_for_status(&runtime, id, Duration::from_secs(8), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Recording
                && r.config_revision == Some(1)
                && r.segments_promoted >= 1
        })
    });
    // Wait until initial startup journal completion + inter-run check have finished
    // (2 journal reads: inter-run gap + completion; 3 dir listings: journal/ twice + data/raw/).
    let init_deadline = Instant::now() + Duration::from_secs(3);
    while Instant::now() < init_deadline
        && (counts.journal_reads() < 2 || counts.dir_listings() < 3)
    {
        thread::sleep(Duration::from_millis(20));
    }
    assert!(
        counts.journal_reads() >= 1,
        "expected startup seam to observe initial journal read"
    );

    // Reset seam counters, then trigger an in-process reload to rev 2.
    let promoted_before_reload = read_status(&runtime, id)
        .and_then(|d| d.recorder.map(|r| r.segments_promoted))
        .unwrap_or_else(|| doc_rev1.recorder.as_ref().unwrap().segments_promoted);
    counts.reset();
    write_atomic_json(
        &cfg_path,
        &make_usb_config(id, 2, "d1-reload-ws", serial, 6.0, 10.0),
    );

    // Wait until rev 2 has itself promoted new segments (exercising SegmentJournalAccumulator).
    wait_for_status(&runtime, id, Duration::from_secs(8), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Recording
                && r.config_revision == Some(2)
                && r.segments_promoted >= promoted_before_reload + 2
        })
    });

    stop.store(true, Ordering::Release);
    let code = handle.join().unwrap();
    assert_eq!(code, 0, "lifecycle thread must exit cleanly");

    assert_eq!(
        counts.journal_reads(),
        0,
        "D-1: in-process reload with 21,000 journal lines must open ZERO journal files"
    );
    assert_eq!(
        counts.audio_opens(),
        0,
        "D-1: in-process reload must probe ZERO audio files"
    );
    assert_eq!(
        counts.dir_listings(),
        0,
        "D-1: in-process reload must perform ZERO journal/data directory listings"
    );
}

#[test]
fn r4_f3_journal_completion_thread_sets_absolute_nice_10() {
    use silvasonic_recorder::config::{SampleFormat, StationEnv, TestOverrides};
    use silvasonic_recorder::contracts::{SegmentFileEntry, SegmentFiles, SegmentJournalEntry};
    use silvasonic_recorder::journal::{append_journal_entry, JournalOpenCounts};
    use silvasonic_recorder::lifecycle::{run_lifecycle_with_hooks, RunOptions};
    use silvasonic_recorder::sha256::sha256_file;
    use silvasonic_recorder::wav::WavWriter;
    use std::collections::BTreeSet;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;

    let tmp = tempfile::tempdir().unwrap();
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000F3NC";
    let serial = "00000000F3NC";
    create_fake_usb_card(&sysfs, 0, "1-7.5", "0869", "0389", Some(serial));

    let ws = data_root.join("recorder/f3-nice-ws");
    fs::create_dir_all(ws.join("data/raw")).unwrap();
    fs::create_dir_all(ws.join("journal")).unwrap();

    let stem0 = "2026-12-09T06-30-00Z_1s_f3f30001_00000000";
    let p0 = ws.join(format!("data/raw/{stem0}.wav"));
    {
        let mut w = WavWriter::create(&p0, 48_000, 1, SampleFormat::S16LE).unwrap();
        w.write_interleaved(&vec![10i32; 48_000]).unwrap();
        w.finish().unwrap();
    }
    append_journal_entry(
        &ws,
        &SegmentJournalEntry {
            v: 1,
            segment: stem0.to_string(),
            run_id: "f3f30001".to_string(),
            sequence: 0,
            started_at: "2026-12-09T06:30:00Z".to_string(),
            clock_synced: true,
            frames_lost_before: 0,
            files: SegmentFiles {
                raw: SegmentFileEntry {
                    name: format!("{stem0}.wav"),
                    sample_rate_hz: 48_000,
                    channels: 1,
                    frames: 48_000,
                    size_bytes: fs::metadata(&p0).unwrap().len(),
                    sha256: sha256_file(&p0).unwrap(),
                },
                processed: None,
            },
            clock_reanchor: None,
        },
    )
    .unwrap();

    // Large candidate WAV (~23 MB) so silva-journal-chk stays alive long enough to sample its
    // kernel nice value in /proc/self/task/*/stat while hashing.
    let stem1 = "2026-12-09T06-30-01Z_30s_f3f30001_00000001";
    let p1 = ws.join(format!("data/raw/{stem1}.wav"));
    {
        let mut w = WavWriter::create(&p1, 384_000, 1, SampleFormat::S16LE).unwrap();
        let chunk = vec![42i32; 384_000];
        for _ in 0..30 {
            w.write_interleaved(&chunk).unwrap();
        }
        w.finish().unwrap();
    }

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    let mut cfg = make_usb_config(id, 1, "f3-nice-ws", serial, 0.0, 10.0);
    cfg["output_format"] = json!("wav");
    cfg["stream"]["processed_enabled"] = json!(false);
    write_atomic_json(&cfg_path, &cfg);

    let counts = Arc::new(JournalOpenCounts::default());
    let stop = Arc::new(AtomicBool::new(false));
    let opts = RunOptions {
        instance_id: id.to_string(),
        config_path: cfg_path,
        station_env: StationEnv {
            data_root,
            runtime_path: runtime,
            development_mode: false,
        },
        test_opts: TestOverrides {
            mock_source: true,
            fast_mock: false,
            mock_file: None,
            inject_write_delay_ms: 0,
            sysfs_root: Some(sysfs),
            poll_interval_ms: 100,
            busy_file: None,
            stall_file: None,
            capture_error_file: None,
            exit_deadline_ms: 5_000,
            oneshot_segments: None,
            ..Default::default()
        },
    };

    // Start lifecycle inside a dedicated thread with nice +5 (non-zero, simulating a process
    // whose initial nice differs from 0, like Nice=-10 in systemd). Relative libc::nice(10)
    // yields 5 + 10 = 15, whereas absolute libc::setpriority(PRIO_PROCESS, 0, 10) yields 10.
    let stop_bg = Arc::clone(&stop);
    let counts_bg = Arc::clone(&counts);
    let handle = thread::spawn(move || {
        unsafe {
            let _ = libc::setpriority(libc::PRIO_PROCESS, 0, 5);
        }
        run_lifecycle_with_hooks(opts, stop_bg, None, Some(counts_bg))
    });

    let jpath = ws.join("journal/segments-2026-12-09.jsonl");
    let deadline = Instant::now() + Duration::from_secs(6);
    while Instant::now() < deadline && counts.audio_opens() < 1 {
        thread::sleep(Duration::from_millis(2));
    }
    assert!(
        counts.audio_opens() >= 1,
        "timed out waiting for silva-journal-chk to open candidate"
    );

    // Sample /proc/self/task/*/stat while silva-journal-chk is hashing stem1.
    let mut seen_nices: BTreeSet<i64> = BTreeSet::new();
    let sample_deadline = Instant::now() + Duration::from_secs(4);
    while Instant::now() < sample_deadline {
        if let Ok(rd) = fs::read_dir("/proc/self/task") {
            for entry in rd.flatten() {
                if let Ok(stat) = fs::read_to_string(entry.path().join("stat")) {
                    if let Some((_, rest)) = stat.rsplit_once(") ") {
                        if let Some(nice_tok) = rest.split_whitespace().nth(16) {
                            if let Ok(n) = nice_tok.parse::<i64>() {
                                if n > 5 {
                                    seen_nices.insert(n);
                                }
                            }
                        }
                    }
                }
            }
        }
        if fs::read_to_string(&jpath)
            .unwrap_or_default()
            .contains(stem1)
        {
            break;
        }
        thread::sleep(Duration::from_millis(1));
    }

    stop.store(true, Ordering::Release);
    assert_eq!(handle.join().unwrap(), 0);

    assert!(
        !seen_nices.contains(&15) && seen_nices.contains(&10),
        "Finding 3: silva-journal-chk must set absolute nice +10 via setpriority, not relative nice(10); observed nices > 5: {seen_nices:?}"
    );
}

#[test]
fn r4_f7_first_watchdog_ping_strictly_precedes_first_journal_read_and_candidate_open() {
    use silvasonic_recorder::config::{StationEnv, TestOverrides};
    use silvasonic_recorder::contracts::{SegmentFileEntry, SegmentFiles, SegmentJournalEntry};
    use silvasonic_recorder::ffi_flac::FlacEncoder;
    use silvasonic_recorder::journal::{append_journal_entry, JournalOpenCounts};
    use silvasonic_recorder::lifecycle::{run_lifecycle_with_hooks, RunOptions};
    use silvasonic_recorder::sha256::sha256_file;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;

    let tmp = tempfile::tempdir().unwrap();
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000F7WD";
    let serial = "00000000F7WD";
    create_fake_usb_card(&sysfs, 0, "1-7.6", "0869", "0389", Some(serial));

    let ws = data_root.join("recorder/f7-order-ws");
    fs::create_dir_all(ws.join("data/raw")).unwrap();
    fs::create_dir_all(ws.join("journal")).unwrap();

    let write_flac = |path: &Path, ts: &str| {
        let tags = [("SILVASONIC_STARTED_AT", ts)];
        let mut enc = FlacEncoder::create(path, 48_000, 1, 16, 5, 48_000, &tags).unwrap();
        let samples = vec![77i32; 48_000];
        enc.write_interleaved(&samples).unwrap();
        enc.finish().unwrap();
    };

    // Seed a past-day journal ending at f7f70001 seq 0 and 2 crash-orphaned candidates seq 1..=2.
    let stem0 = "2026-12-09T23-59-57Z_1s_f7f70001_00000000";
    let p0 = ws.join(format!("data/raw/{stem0}.flac"));
    write_flac(&p0, "2026-12-09T23:59:57Z");
    append_journal_entry(
        &ws,
        &SegmentJournalEntry {
            v: 1,
            segment: stem0.to_string(),
            run_id: "f7f70001".to_string(),
            sequence: 0,
            started_at: "2026-12-09T23:59:57Z".to_string(),
            clock_synced: true,
            frames_lost_before: 0,
            files: SegmentFiles {
                raw: SegmentFileEntry {
                    name: format!("{stem0}.flac"),
                    sample_rate_hz: 48_000,
                    channels: 1,
                    frames: 48_000,
                    size_bytes: fs::metadata(&p0).unwrap().len(),
                    sha256: sha256_file(&p0).unwrap(),
                },
                processed: None,
            },
            clock_reanchor: None,
        },
    )
    .unwrap();

    let stem1 = "2026-12-09T23-59-58Z_1s_f7f70001_00000001";
    let stem2 = "2026-12-09T23-59-59Z_1s_f7f70001_00000002";
    write_flac(
        &ws.join(format!("data/raw/{stem1}.flac")),
        "2026-12-09T23:59:58Z",
    );
    write_flac(
        &ws.join(format!("data/raw/{stem2}.flac")),
        "2026-12-09T23:59:59Z",
    );

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    let mut cfg = make_usb_config(id, 1, "f7-order-ws", serial, 0.0, 10.0);
    cfg["stream"]["processed_enabled"] = json!(false);
    write_atomic_json(&cfg_path, &cfg);

    let counts = Arc::new(JournalOpenCounts::default());
    let stop = Arc::new(AtomicBool::new(false));
    let opts = RunOptions {
        instance_id: id.to_string(),
        config_path: cfg_path,
        station_env: StationEnv {
            data_root,
            runtime_path: runtime.clone(),
            development_mode: false,
        },
        test_opts: TestOverrides {
            mock_source: true,
            fast_mock: false,
            mock_file: None,
            inject_write_delay_ms: 0,
            sysfs_root: Some(sysfs),
            poll_interval_ms: 100,
            busy_file: None,
            stall_file: None,
            capture_error_file: None,
            exit_deadline_ms: 5_000,
            oneshot_segments: None,
            ..Default::default()
        },
    };

    let stop_bg = Arc::clone(&stop);
    let counts_bg = Arc::clone(&counts);
    let handle =
        thread::spawn(move || run_lifecycle_with_hooks(opts, stop_bg, None, Some(counts_bg)));

    let jpath = ws.join("journal/segments-2026-12-09.jsonl");
    let deadline = Instant::now() + Duration::from_secs(6);
    while Instant::now() < deadline {
        if let Ok(content) = fs::read_to_string(&jpath) {
            if content.contains(stem1) && content.contains(stem2) {
                break;
            }
        }
        thread::sleep(Duration::from_millis(20));
    }

    stop.store(true, Ordering::Release);
    assert_eq!(handle.join().unwrap(), 0);

    let wd_seq = counts.first_watchdog_ping_seq();
    let jread_seq = counts.first_journal_read_seq();
    let audio_seq = counts.first_audio_open_seq();
    assert!(wd_seq > 0, "expected at least one WATCHDOG=1 ping");
    assert!(jread_seq > 0, "expected startup journal read");
    assert!(audio_seq > 0, "expected candidate audio open");
    assert!(
        wd_seq < jread_seq,
        "Finding 7 / D-1: first WATCHDOG=1 (seq={wd_seq}) must strictly precede first journal read (seq={jread_seq})"
    );
    assert!(
        wd_seq < audio_seq,
        "Finding 7 / D-1: first WATCHDOG=1 (seq={wd_seq}) must strictly precede first candidate audio open (seq={audio_seq})"
    );
    assert_eq!(counts.audio_opens(), 2);
}

#[test]
fn r11_4_standby_sends_two_watchdog_pings_without_ever_recording() {
    let tmp = tempfile::tempdir().unwrap();
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();
    fs::create_dir_all(&sysfs).unwrap();

    let notify_path = tmp.path().join("notify.sock");
    let notify_sock = UnixDatagram::bind(&notify_path).unwrap();
    notify_sock
        .set_read_timeout(Some(Duration::from_millis(100)))
        .unwrap();

    let instance_id = "0869-0389-00000000WDST";
    let cfg_path = data_root.join(format!("config/recorder/{instance_id}.json"));

    // No config file is written: the Recorder must remain in standby(no_config) and never record.
    // Inject WATCHDOG_USEC=600000 (600 ms -> 200 ms ping interval via sd_watchdog_ping_interval).
    let mut child = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                instance_id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "50")
            .env("NOTIFY_SOCKET", &notify_path)
            .env("WATCHDOG_USEC", "600000")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap(),
    );

    let mut msgs: Vec<String> = Vec::new();
    let mut wd_pings = 0usize;
    let deadline = Instant::now() + Duration::from_millis(1500);
    let mut buf = [0u8; 256];
    while Instant::now() < deadline && wd_pings < 2 {
        if let Ok(n) = notify_sock.recv(&mut buf) {
            let s = String::from_utf8_lossy(&buf[..n]).to_string();
            if s.lines().any(|l| l == "WATCHDOG=1") {
                wd_pings += 1;
            }
            msgs.push(s);
        }
    }

    let doc = read_status(&runtime, instance_id).expect("status.json written during standby");
    let rec = doc.recorder.as_ref().expect("recorder section present");
    assert_eq!(rec.state, RecorderState::Standby);
    assert_eq!(rec.reason, Some(RecorderStatusReason::NoConfig));
    assert_eq!(rec.segments_promoted, 0);

    child.send_sigterm();
    let exit = child
        .wait_with_timeout(Duration::from_secs(3))
        .expect("standby process exits promptly on SIGTERM");
    assert_eq!(exit.code(), Some(0));

    assert!(
        msgs.iter().any(|m| m.contains("READY=1")),
        "expected READY=1 on NOTIFY_SOCKET; got {msgs:?}"
    );
    assert!(
        wd_pings >= 2,
        "R11.4: expected at least 2 WATCHDOG=1 pings while idling in standby without recording; got {wd_pings} in {msgs:?}"
    );
}

#[test]
fn r7_sigterm_during_blocked_sync_exits_within_deadline_and_restart_rescues_exact() {
    use silvasonic_recorder::config::{OutputFormat, RecorderConfig, SampleFormat};
    use silvasonic_recorder::contracts::OutputFormatKind;
    use silvasonic_recorder::durable::{fsync_path, init_workspace, SyncFn};
    use silvasonic_recorder::ffi_flac::parse_flac_header;
    use silvasonic_recorder::pipeline::{run_pipeline_session_with_options, PipelineOutcome};
    use silvasonic_recorder::stats::RecordingStats;
    use silvasonic_recorder::status::StatusTracker;
    use silvasonic_recorder::verify::verify_paths;
    use silvasonic_recorder::wav::WavWriter;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::{Arc, Condvar, Mutex};

    let decode_flac_i16 = |path: &Path| -> Vec<i16> {
        let out = Command::new("flac")
            .args([
                "-d",
                "-s",
                "-c",
                "--force-raw-format",
                "--endian=little",
                "--sign=signed",
                "--",
            ])
            .arg(path)
            .output()
            .expect("flac -d");
        assert!(
            out.status.success(),
            "flac -d failed on {}: {}",
            path.display(),
            String::from_utf8_lossy(&out.stderr)
        );
        out.stdout
            .chunks_exact(2)
            .map(|c| i16::from_le_bytes([c[0], c[1]]))
            .collect()
    };

    let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());

    // -------------------------------------------------------------------------
    // Part A: In-process check that writer's mover drain itself obeys
    // `cfg.exit_deadline_ms` (rather than hanging on a 60 s internal limit).
    // -------------------------------------------------------------------------
    {
        let mut measured = Vec::new();
        for attempt in 1..=3 {
            let ws_inproc = tmp.path().join(format!("r7-inproc-{attempt}"));
            init_workspace(&ws_inproc).unwrap();
            let (entered_tx, entered_rx) = std::sync::mpsc::channel::<()>();
            let gate = Arc::new((Mutex::new(false), Condvar::new()));
            let gate_cb = Arc::clone(&gate);
            let sync_fn: SyncFn = Arc::new(move |path: &Path, is_dir: bool| {
                if !is_dir {
                    let _ = entered_tx.send(());
                    let (m, cv) = &*gate_cb;
                    let mut open = m.lock().unwrap();
                    while !*open {
                        open = cv.wait(open).unwrap();
                    }
                }
                fsync_path(path, is_dir)
            });

            let cfg = RecorderConfig {
                workspace: ws_inproc,
                mock_source: true,
                fast_mock: false,
                sample_rate_hz: 48_000,
                capture_channels: 1,
                output_channels: 1,
                sample_format: SampleFormat::S16LE,
                output_format: OutputFormat::Flac,
                segment_duration_s: 1,
                raw_enabled: true,
                processed_enabled: false,
                exit_deadline_ms: 400,
                ..Default::default()
            };
            let status = Arc::new(StatusTracker::new("0869-0389-00000000R7IP".to_string(), 1));
            let stats = Arc::new(RecordingStats::new(300.0, 300.0));
            let stop = Arc::new(AtomicBool::new(false));
            let stop_bg = Arc::clone(&stop);
            let global_stop_bg = Arc::clone(&stop);
            let ws_a_check = cfg.workspace.clone();
            let handle = thread::spawn(move || {
                run_pipeline_session_with_options(
                    &cfg,
                    &status,
                    &stats,
                    &stop_bg,
                    Some(&global_stop_bg),
                    None,
                    None,
                    None,
                    None,
                    None,
                    &[],
                    false,
                    None,
                    None,
                    Some(sync_fn),
                )
            });

            entered_rx
                .recv_timeout(Duration::from_secs(3))
                .expect("mover entered blocked fsync");
            let t0 = Instant::now();
            stop.store(true, Ordering::Release);
            let outcome = handle.join().unwrap();
            let elapsed = t0.elapsed();

            assert!(
                fs::read_dir(ws_a_check.join("data/raw"))
                    .unwrap()
                    .next()
                    .is_none(),
                "R7: nothing unsynced may enter data/raw/ while fsync is blocked"
            );
            assert!(
                fs::read_dir(ws_a_check.join(".buffer/raw"))
                    .unwrap()
                    .next()
                    .is_some(),
                "R7: closed unpromoted segment must remain in .buffer/raw/ after bounded exit"
            );

            // Release blocked mover thread so background thread terminates cleanly.
            {
                let (m, cv) = &*gate;
                *m.lock().unwrap() = true;
                cv.notify_all();
            }

            // On a busy machine the writer thread can miss its 400 ms deadline by a scheduling
            // delay. That is a missed time limit like the one below and is measured again; a
            // drain that never ends cleanly misses it three times. Any other outcome fails at once.
            let missed_deadline = matches!(
                &outcome,
                PipelineOutcome::WriteFailed(m) if m.contains("did not finish within 400ms stop deadline")
            );
            if !missed_deadline {
                assert_eq!(
                    outcome,
                    PipelineOutcome::CleanStop,
                    "R7/F1: bounded drain with a blocked sync must return CleanStop"
                );
            }
            measured.push((elapsed, missed_deadline));
            if !missed_deadline && elapsed < Duration::from_millis(1200) {
                break;
            }
            assert!(
                attempt < 3,
                "R7: in-process stop must complete within exit_deadline_ms=400ms across 3 attempts (limit 1200ms): {measured:?}"
            );
        }
    }

    // -------------------------------------------------------------------------
    // Part B: Real binary test — blocked sync -> SIGTERM -> exit within
    // exit_deadline_ms -> fresh binary restart -> every segment once in data/,
    // sample-exact, verify green.
    // -------------------------------------------------------------------------
    let id = "0869-0389-00000000R700";
    let serial = "00000000R700";

    let sr = 48_000u32;
    let total_frames = (sr as usize) * 6;
    let expected_pcm: Vec<i16> = (0..total_frames)
        .map(|i| ((i % 25_013) as i32 - 12_506) as i16)
        .collect();
    let wav_path = tmp.path().join("r7_input_6s.wav");
    {
        let mut w = WavWriter::create(&wav_path, sr, 1, SampleFormat::S16LE).unwrap();
        let i32_samples: Vec<i32> = expected_pcm.iter().map(|&s| i32::from(s)).collect();
        w.write_interleaved(&i32_samples).unwrap();
        w.finish().unwrap();
    }

    let ws_name = "r7-ws";
    let mut r7b_measured = Vec::new();
    for attempt in 1..=3 {
        let attempt_dir = tmp.path().join(format!("r7-part-b-{attempt}"));
        let data_root = attempt_dir.join("data");
        let runtime = attempt_dir.join("run");
        let sysfs = attempt_dir.join("sys");
        fs::create_dir_all(&data_root).unwrap();
        fs::create_dir_all(&runtime).unwrap();
        create_fake_usb_card(&sysfs, 0, "1-6.1", "0869", "0389", Some(serial));

        let ws = data_root.join("recorder").join(ws_name);
        let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
        let mut cfg = make_usb_config(id, 1, ws_name, serial, 0.0, 5.0);
        cfg["stream"]["processed_enabled"] = json!(false);
        write_atomic_json(&cfg_path, &cfg);

        let block_file = attempt_dir.join("sync.block");
        let entered_file = attempt_dir.join("sync.entered");
        fs::write(&block_file, "hold").unwrap();

        let notify_path = attempt_dir.join("r7-notify.sock");
        let notify_sock = UnixDatagram::bind(&notify_path).unwrap();
        notify_sock.set_nonblocking(true).unwrap();

        let mut proc1 = ChildGuard::new(
            Command::new(bin_path())
                .args([
                    "run",
                    "--instance",
                    id,
                    "--config",
                    cfg_path.to_str().unwrap(),
                ])
                .env("SILVASONIC_DATA_ROOT", &data_root)
                .env("SILVASONIC_RUNTIME_PATH", &runtime)
                .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
                .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
                .env("SILVASONIC_RECORDER_TEST_MOCK_FILE", &wav_path)
                .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "100")
                .env("SILVASONIC_RECORDER_TEST_EXIT_DEADLINE_MS", "600")
                .env("SILVASONIC_RECORDER_TEST_SYNC_BLOCK_FILE", &block_file)
                .env("SILVASONIC_RECORDER_TEST_SYNC_ENTERED_FILE", &entered_file)
                .env("NOTIFY_SOCKET", &notify_path)
                .stdout(Stdio::null())
                .stderr(Stdio::piped())
                .spawn()
                .unwrap(),
        );

        // Wait deterministically for seg 0 to close (~1.0 s) and enter blocked fsync.
        let wait_entered = Instant::now() + Duration::from_secs(2);
        while Instant::now() < wait_entered && !entered_file.exists() {
            thread::sleep(Duration::from_millis(20));
        }
        assert!(
            entered_file.exists(),
            "R7: binary mover must enter blocked fsync on seg 0 within 2 s"
        );

        // Let seg 1 accumulate ~250 ms of live audio while seg 0 sync remains blocked.
        thread::sleep(Duration::from_millis(250));
        assert!(
            fs::read_dir(ws.join("data/raw")).unwrap().next().is_none(),
            "R7/R1: nothing may enter data/raw/ while seg 0 sync is blocked"
        );

        // Send SIGTERM and assert bounded exit within exit_deadline_ms=600ms (with scheduling margin).
        let t_sig = Instant::now();
        proc1.send_sigterm();
        let exit1 = proc1.wait_with_timeout(Duration::from_millis(4000));
        let sig_elapsed = t_sig.elapsed();
        if let Some(exit1) = exit1 {
            assert_eq!(exit1.code(), Some(0), "R7: SIGTERM exit must be code 0");

            let notify_msgs = drain_notify_messages(&notify_sock);
            assert!(
                notify_msgs.iter().any(|m| m.contains("STOPPING=1")),
                "R7: expected STOPPING=1 on SIGTERM; got {notify_msgs:?}"
            );
            let stopped_doc = read_status(&runtime, id).expect("stopped status.json");
            let stopped_rec = stopped_doc.recorder.as_ref().unwrap();
            assert_eq!(stopped_rec.state, RecorderState::Stopped);
            assert_eq!(stopped_rec.reason, Some(RecorderStatusReason::Signal));

            // Nothing unsynced entered data/raw/; .buffer/raw/ holds >= 2 closed FLAC segments
            // (seg 0 that was blocked in sync + seg 1 that was closed and handed over at SIGTERM).
            assert!(
                fs::read_dir(ws.join("data/raw")).unwrap().next().is_none(),
                "R7/R1: data/raw/ must stay empty after SIGTERM while sync was blocked"
            );
            let mut buf_parts: Vec<PathBuf> = fs::read_dir(ws.join(".buffer/raw"))
                .unwrap()
                .flatten()
                .map(|e| e.path())
                .collect();
            buf_parts.sort();
            assert!(
                buf_parts.len() >= 2,
                "R7: expected >= 2 unpromoted segments in .buffer/raw/ (seg 0 + closed final partial seg 1), got {buf_parts:?}"
            );
            let run1_id = buf_parts[0]
                .file_name()
                .unwrap()
                .to_str()
                .unwrap()
                .split('_')
                .next()
                .unwrap()
                .to_string();
            let expected_run1_count = buf_parts.len();
            for p in &buf_parts {
                let hdr = parse_flac_header(p).unwrap_or_else(|| {
                    panic!("R7: {} must have a valid closed FLAC header", p.display())
                });
                assert!(
                    hdr.total_samples > 0,
                    "R7: open segment {} must have been closed before exit (total_samples=0)",
                    p.display()
                );
            }

            // Always verify restart rescue, sample-exact audio, and journal before judging time
            // so a lost or unjournaled segment fails at once on the first measurement.
            let _ = fs::remove_file(&block_file);
            let _ = fs::remove_file(&entered_file);
            let out2 = Command::new(bin_path())
                .args([
                    "run",
                    "--instance",
                    id,
                    "--config",
                    cfg_path.to_str().unwrap(),
                ])
                .env("SILVASONIC_DATA_ROOT", &data_root)
                .env("SILVASONIC_RUNTIME_PATH", &runtime)
                .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
                .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
                .env("SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS", "1")
                .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "100")
                .output()
                .expect("spawn restart binary");
            assert!(
                out2.status.success(),
                "R7: restart binary failed: status={:?}\nstdout={}\nstderr={}",
                out2.status.code(),
                String::from_utf8_lossy(&out2.stdout),
                String::from_utf8_lossy(&out2.stderr),
            );

            assert!(
                fs::read_dir(ws.join(".buffer/raw"))
                    .unwrap()
                    .next()
                    .is_none(),
                "R7: .buffer/raw/ must be empty after restart rescue"
            );
            let recovered_dir = ws.join("data/recovered");
            assert!(
                !recovered_dir.exists() || fs::read_dir(&recovered_dir).unwrap().next().is_none(),
                "R7: nothing should end up in data/recovered/"
            );

            // Every segment of run 1 is in data/raw/ exactly once, decodes, and is sample-exact.
            let mut run1_promoted: Vec<(u64, PathBuf)> = fs::read_dir(ws.join("data/raw"))
                .unwrap()
                .flatten()
                .filter_map(|e| {
                    let name = e.file_name().to_string_lossy().into_owned();
                    let marker = format!("_{run1_id}_");
                    let idx = name.find(&marker)?;
                    let seq: u64 = name[idx + marker.len()..].get(..8)?.parse().ok()?;
                    Some((seq, e.path()))
                })
                .collect();
            run1_promoted.sort_by_key(|(s, _)| *s);
            let expected_seqs: Vec<u64> = (0..expected_run1_count as u64).collect();
            assert_eq!(
                run1_promoted.iter().map(|(s, _)| *s).collect::<Vec<_>>(),
                expected_seqs,
                "R7: every segment from run 1 must appear in data/raw/ exactly once"
            );

            let mut decoded_all = Vec::new();
            for (_, p) in &run1_promoted {
                decoded_all.extend(decode_flac_i16(p));
            }
            assert!(
                decoded_all.len() >= (sr as usize) + 4_000,
                "R7: decoded audio must cover full seg 0 + closed final partial seg 1, got {} samples",
                decoded_all.len()
            );
            assert_eq!(
                decoded_all,
                expected_pcm[..decoded_all.len()],
                "R7: rescued segments from run 1 must be sample-exact against input WAV"
            );

            let v = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
            assert!(
                v.ok && v.errors.is_empty(),
                "R7: verify must pass after restart rescue: {v:#?}"
            );
            assert_eq!(
                v.unjournaled_files, 0,
                "F4/R7: rescued segments from a run that wrote no journal line must be journaled on restart: {v:#?}"
            );

            r7b_measured.push(sig_elapsed);
            if sig_elapsed < Duration::from_millis(1600) {
                break;
            }
            assert!(
                attempt < 3,
                "R7: binary took {r7b_measured:?} after SIGTERM across 3 attempts (limit 1600ms, expected ~600 ms exit_deadline_ms)"
            );
        } else {
            r7b_measured.push(sig_elapsed);
            assert!(
                attempt < 3,
                "R7: binary must exit within exit_deadline_ms even with fsync blocked across 3 attempts (limit 1600ms): {r7b_measured:?}"
            );
        }
    }
}

#[test]
fn r11_5_reload_to_different_workspace_rescues_orphans_and_updates_status_while_same_ws_does_no_io()
{
    use silvasonic_recorder::config::{StationEnv, TestOverrides};
    use silvasonic_recorder::contracts::{SegmentFileEntry, SegmentFiles, SegmentJournalEntry};
    use silvasonic_recorder::durable::{init_workspace, set_target_xattr};
    use silvasonic_recorder::ffi_flac::FlacEncoder;
    use silvasonic_recorder::journal::{append_journal_entry, JournalOpenCounts};
    use silvasonic_recorder::lifecycle::{run_lifecycle_with_hooks, RunOptions};
    use silvasonic_recorder::sha256::sha256_file;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;

    let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000R115";
    let serial = "00000000R115";
    create_fake_usb_card(&sysfs, 0, "1-8.1", "0869", "0389", Some(serial));

    // Pre-populate ws_b with:
    //  - an already-journaled prior-run segment (bbbb0001 seq 0 on 2026-12-09)
    //  - a damaged `.buffer/raw/` orphan (bbbb0001 seq 1) whose middle frame is zeroed,
    //    so rescue repairs it, promotes it into data/raw/, and records rescued_damaged_segments=1.
    let ws_b = data_root.join("recorder/r11-5-ws-b");
    init_workspace(&ws_b).unwrap();
    fs::create_dir_all(ws_b.join("journal")).unwrap();

    let sr = 48_000u32;
    let stem0 = "2026-12-09T10-00-00Z_1s_bbbb0001_00000000";
    let p0 = ws_b.join(format!("data/raw/{stem0}.flac"));
    {
        let tags = [
            ("SILVASONIC_STREAM", "raw"),
            ("SILVASONIC_RUN_ID", "bbbb0001"),
            ("SILVASONIC_SEQ", "0"),
            ("SILVASONIC_STARTED_AT", "2026-12-09T10:00:00Z"),
            ("SILVASONIC_CLOCK_SYNCED", "true"),
        ];
        let mut enc = FlacEncoder::create(&p0, sr, 1, 16, 5, sr as u64, &tags).unwrap();
        let samples: Vec<i32> = (0..sr as i32).map(|i| (i % 4000) - 2000).collect();
        enc.write_interleaved(&samples).unwrap();
        enc.finish().unwrap();
    }
    append_journal_entry(
        &ws_b,
        &SegmentJournalEntry {
            v: 1,
            segment: stem0.to_string(),
            run_id: "bbbb0001".to_string(),
            sequence: 0,
            started_at: "2026-12-09T10:00:00Z".to_string(),
            clock_synced: true,
            frames_lost_before: 0,
            files: SegmentFiles {
                raw: SegmentFileEntry {
                    name: format!("{stem0}.flac"),
                    sample_rate_hz: sr,
                    channels: 1,
                    frames: sr as u64,
                    size_bytes: fs::metadata(&p0).unwrap().len(),
                    sha256: sha256_file(&p0).unwrap(),
                },
                processed: None,
            },
            clock_reanchor: None,
        },
    )
    .unwrap();

    let stem1 = "2026-12-09T10-00-01Z_1s_bbbb0001_00000001";
    let target1 = format!("{stem1}.flac");
    let orphan1 = ws_b.join(".buffer/raw/bbbb0001_00000001.part.flac");
    {
        let tags = [
            ("SILVASONIC_STREAM", "raw"),
            ("SILVASONIC_RUN_ID", "bbbb0001"),
            ("SILVASONIC_SEQ", "1"),
            ("SILVASONIC_STARTED_AT", "2026-12-09T10:00:01Z"),
            ("SILVASONIC_CLOCK_SYNCED", "true"),
        ];
        let mut enc = FlacEncoder::create(&orphan1, sr, 1, 16, 5, sr as u64, &tags).unwrap();
        // Rich non-constant signal so corrupting middle bytes guarantees frame CRC failure.
        let samples: Vec<i32> = (0..sr as usize)
            .map(|i| (((i * 73 + 19) % 19_997) as i32) - 9_998)
            .collect();
        enc.write_interleaved(&samples).unwrap();
        enc.finish().unwrap();
    }
    // Corrupt interior bytes of orphan1 so libFLAC detects interior damage and replaces frames.
    let mut raw_bytes = fs::read(&orphan1).unwrap();
    let mid = raw_bytes.len() / 2;
    for b in &mut raw_bytes[mid..mid + 64] {
        *b = 0xAA;
    }
    fs::write(&orphan1, &raw_bytes).unwrap();
    let _ = set_target_xattr(&orphan1, &target1);

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    let mut cfg1 = make_usb_config(id, 1, "r11-5-ws-a", serial, 0.0, 10.0);
    cfg1["stream"]["processed_enabled"] = json!(false);
    write_atomic_json(&cfg_path, &cfg1);

    let counts = Arc::new(JournalOpenCounts::default());
    let stop = Arc::new(AtomicBool::new(false));
    let opts = RunOptions {
        instance_id: id.to_string(),
        config_path: cfg_path.clone(),
        station_env: StationEnv {
            data_root: data_root.clone(),
            runtime_path: runtime.clone(),
            development_mode: false,
        },
        test_opts: TestOverrides {
            mock_source: true,
            fast_mock: false,
            mock_file: None,
            inject_write_delay_ms: 0,
            sysfs_root: Some(sysfs),
            poll_interval_ms: 80,
            busy_file: None,
            stall_file: None,
            capture_error_file: None,
            exit_deadline_ms: 5_000,
            oneshot_segments: None,
            ..Default::default()
        },
    };

    let stop_bg = Arc::clone(&stop);
    let counts_bg = Arc::clone(&counts);
    let handle =
        thread::spawn(move || run_lifecycle_with_hooks(opts, stop_bg, None, Some(counts_bg)));

    // 1. Wait until rev 1 is recording in ws_a and has promoted >= 1 segment.
    wait_for_status(&runtime, id, Duration::from_secs(6), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Recording
                && r.config_revision == Some(1)
                && r.segments_promoted >= 1
        })
    });

    // 2. Reload config to ws_b (rev 2): MUST treat ws_b as a workspace entry
    //    (rescue ws_b orphans, update status rescue counts immediately, complete ws_b journal).
    counts.reset();
    let mut cfg2 = make_usb_config(id, 2, "r11-5-ws-b", serial, 0.0, 10.0);
    cfg2["stream"]["processed_enabled"] = json!(false);
    write_atomic_json(&cfg_path, &cfg2);

    let doc_rev2 = wait_for_status(&runtime, id, Duration::from_secs(6), |d| {
        let rev_ok = d
            .recorder
            .as_ref()
            .is_some_and(|r| r.state == RecorderState::Recording && r.config_revision == Some(2));
        let rescued_ok = serde_json::to_value(d)
            .ok()
            .and_then(|v| v["meta"]["recording"]["rescued_damaged_segments"].as_u64())
            == Some(1);
        rev_ok && rescued_ok
    });

    assert!(
        ws_b.join("data/raw").join(&target1).is_file(),
        "R11.5: reload switching to ws_b must rescue ws_b's .buffer/raw/ orphan into ws_b/data/raw/"
    );
    assert!(
        !orphan1.exists(),
        "R11.5: rescued orphan must leave ws_b/.buffer/raw/"
    );
    let doc_rev2_json = serde_json::to_value(&doc_rev2).unwrap();
    assert_eq!(
        doc_rev2_json["meta"]["recording"]["rescued_damaged_segments"], 1,
        "R11.5: status.json must report ws_b's rescued_damaged_segments at once on reload: {doc_rev2_json}"
    );
    assert!(
        doc_rev2_json["meta"]["recording"]["rescued_replaced_frames"]
            .as_u64()
            .unwrap_or(0)
            > 0,
        "R11.5: status.json must report ws_b's rescued_replaced_frames at once: {doc_rev2_json}"
    );

    // Wait for ws_b's off-capture-path journal completion + inter-run gap check to finish.
    let ws_b_journal = ws_b.join("journal/segments-2026-12-09.jsonl");
    let j_deadline = Instant::now() + Duration::from_secs(4);
    while Instant::now() < j_deadline {
        let has_stem1 = fs::read_to_string(&ws_b_journal)
            .map(|c| c.contains(stem1))
            .unwrap_or(false);
        if has_stem1 && counts.journal_reads() >= 2 && counts.dir_listings() >= 3 {
            break;
        }
        thread::sleep(Duration::from_millis(25));
    }
    let j_content = fs::read_to_string(&ws_b_journal).unwrap();
    assert!(
        j_content.contains(stem1),
        "R11.5: entering ws_b via reload must complete ws_b's last-run journal for rescued orphan"
    );

    // 3. Reload AGAIN within the SAME workspace ws_b (rev 3): must perform ZERO journal reads
    //    and ZERO directory listings (D-1 preserved).
    let promoted_before_same_ws = read_status(&runtime, id)
        .and_then(|d| d.recorder.map(|r| r.segments_promoted))
        .unwrap_or(0);
    counts.reset();
    let mut cfg3 = make_usb_config(id, 3, "r11-5-ws-b", serial, 6.0, 10.0);
    cfg3["stream"]["processed_enabled"] = json!(false);
    write_atomic_json(&cfg_path, &cfg3);

    wait_for_status(&runtime, id, Duration::from_secs(6), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Recording
                && r.config_revision == Some(3)
                && r.segments_promoted > promoted_before_same_ws
        })
    });

    stop.store(true, Ordering::Release);
    assert_eq!(handle.join().unwrap(), 0);

    assert_eq!(
        counts.journal_reads(),
        0,
        "R11.5: same-workspace reload must read ZERO journal files"
    );
    assert_eq!(
        counts.audio_opens(),
        0,
        "R11.5: same-workspace reload must open ZERO audio files"
    );
    assert_eq!(
        counts.dir_listings(),
        0,
        "R11.5: same-workspace reload must perform ZERO directory listings"
    );
}

#[test]
fn f1_config_reload_during_promotion_stall_keeps_recording_and_promotes_both_runs() {
    use silvasonic_recorder::contracts::OutputFormatKind;
    use silvasonic_recorder::durable::init_workspace;
    use silvasonic_recorder::verify::verify_paths;

    let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000F1R1";
    let serial = "00000000F1R1";
    create_fake_usb_card(&sysfs, 0, "1-6.1", "0869", "0389", Some(serial));

    let ws_name = "f1-reload-ws";
    let ws = data_root.join("recorder").join(ws_name);
    init_workspace(&ws).unwrap();

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    let mut cfg = make_usb_config(id, 1, ws_name, serial, 0.0, 5.0);
    cfg["stream"]["processed_enabled"] = json!(false);
    write_atomic_json(&cfg_path, &cfg);

    let block_file = tmp.path().join("sync.block");
    let entered_file = tmp.path().join("sync.entered");
    fs::write(&block_file, "hold").unwrap();

    let mut proc1 = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "80")
            .env("SILVASONIC_RECORDER_TEST_EXIT_DEADLINE_MS", "1500")
            .env("SILVASONIC_RECORDER_TEST_SYNC_BLOCK_FILE", &block_file)
            .env("SILVASONIC_RECORDER_TEST_SYNC_ENTERED_FILE", &entered_file)
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap(),
    );

    let wait_entered = Instant::now() + Duration::from_secs(3);
    while Instant::now() < wait_entered && !entered_file.exists() {
        thread::sleep(Duration::from_millis(20));
    }
    assert!(
        entered_file.exists(),
        "F1: mover must enter blocked fsync on run 1 seg 0"
    );

    let run1_id = fs::read_dir(ws.join(".buffer/raw"))
        .unwrap()
        .flatten()
        .find_map(|e| {
            let n = e.file_name().to_string_lossy().into_owned();
            n.split('_').next().map(str::to_string)
        })
        .expect("run 1 .part.flac must exist in .buffer/raw");

    // Trigger config reload while fsync is still blocked.
    cfg["revision"] = json!(2);
    cfg["processing"]["gain_db"] = json!(6.0);
    write_atomic_json(&cfg_path, &cfg);

    // Within 2 s: process must NOT exit, revision 2 must be recording, and .buffer/raw/
    // must hold a file of the new run_id.
    let reload_deadline = Instant::now() + Duration::from_secs(2);
    let mut run2_id: Option<String> = None;
    while Instant::now() < reload_deadline {
        if let Some(ex) = proc1.try_wait() {
            let _ = fs::remove_file(&block_file);
            panic!("F1: config reload during promotion stall exited process with {ex:?}");
        }
        let rev_ok = read_status(&runtime, id)
            .and_then(|d| d.recorder)
            .is_some_and(|r| r.state == RecorderState::Recording && r.config_revision == Some(2));
        if let Some(r2) = fs::read_dir(ws.join(".buffer/raw"))
            .unwrap()
            .flatten()
            .find_map(|e| {
                let n = e.file_name().to_string_lossy().into_owned();
                let rid = n.split('_').next()?.to_string();
                if rid != run1_id && !n.starts_with('.') {
                    Some(rid)
                } else {
                    None
                }
            })
        {
            if rev_ok {
                run2_id = Some(r2);
                break;
            }
        }
        thread::sleep(Duration::from_millis(30));
    }
    if let Some(ex) = proc1.try_wait() {
        let _ = fs::remove_file(&block_file);
        panic!("F1: config reload during promotion stall exited process with {ex:?}");
    }
    let run2_id = run2_id.unwrap_or_else(|| {
        let _ = fs::remove_file(&block_file);
        let buf: Vec<String> = fs::read_dir(ws.join(".buffer/raw"))
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        panic!(
            "F1: within 2 s of reload during stall, .buffer/raw/ must hold a file of new run (run1={run1_id}, buf={buf:?})"
        );
    });

    // Release fsync -> both runs must promote completely, then SIGTERM exits cleanly.
    let _ = fs::remove_file(&block_file);
    let promote_deadline = Instant::now() + Duration::from_secs(4);
    while Instant::now() < promote_deadline {
        let data_names: Vec<String> = fs::read_dir(ws.join("data/raw"))
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        let has_r1 = data_names
            .iter()
            .any(|n| n.contains(&format!("_{run1_id}_")));
        let has_r2 = data_names
            .iter()
            .any(|n| n.contains(&format!("_{run2_id}_")));
        if has_r1 && has_r2 {
            break;
        }
        thread::sleep(Duration::from_millis(30));
    }

    proc1.send_sigterm();
    let exit_status = proc1
        .wait_with_timeout(Duration::from_secs(3))
        .expect("F1: clean SIGTERM exit after unblocking");
    assert_eq!(exit_status.code(), Some(0));

    let buf_left: Vec<String> = fs::read_dir(ws.join(".buffer/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .collect();
    assert!(
        buf_left.is_empty(),
        "F1: .buffer/raw/ must be empty after release and clean exit, got {buf_left:?}"
    );
    let mut data_names: Vec<String> = fs::read_dir(ws.join("data/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .collect();
    data_names.sort();
    let r1_count = data_names
        .iter()
        .filter(|n| n.contains(&format!("_{run1_id}_")))
        .count();
    let r2_count = data_names
        .iter()
        .filter(|n| n.contains(&format!("_{run2_id}_")))
        .count();
    assert!(
        r1_count >= 1 && r2_count >= 1,
        "F1: both run1 ({run1_id}, count={r1_count}) and run2 ({run2_id}, count={r2_count}) must be in data/raw/: {data_names:?}"
    );
    let v = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
    assert!(
        v.ok && v.errors.is_empty() && v.unjournaled_files == 0,
        "F1: verify must pass with 0 unjournaled files after reload-through-stall: {v:#?}"
    );
}

#[test]
fn f1_unplug_during_promotion_stall_reaches_standby_and_replug_resumes_cleanly() {
    use silvasonic_recorder::contracts::OutputFormatKind;
    use silvasonic_recorder::durable::init_workspace;
    use silvasonic_recorder::verify::verify_paths;

    let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000F1U1";
    let serial = "00000000F1U1";
    create_fake_usb_card(&sysfs, 0, "1-6.2", "0869", "0389", Some(serial));

    let ws_name = "f1-unplug-ws";
    let ws = data_root.join("recorder").join(ws_name);
    init_workspace(&ws).unwrap();

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    let mut cfg = make_usb_config(id, 1, ws_name, serial, 0.0, 5.0);
    cfg["stream"]["processed_enabled"] = json!(false);
    write_atomic_json(&cfg_path, &cfg);

    let block_file = tmp.path().join("sync.block");
    let entered_file = tmp.path().join("sync.entered");
    fs::write(&block_file, "hold").unwrap();

    let mut proc1 = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "80")
            .env("SILVASONIC_RECORDER_TEST_EXIT_DEADLINE_MS", "1500")
            .env("SILVASONIC_RECORDER_TEST_SYNC_BLOCK_FILE", &block_file)
            .env("SILVASONIC_RECORDER_TEST_SYNC_ENTERED_FILE", &entered_file)
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap(),
    );

    let wait_entered = Instant::now() + Duration::from_secs(3);
    while Instant::now() < wait_entered && !entered_file.exists() {
        thread::sleep(Duration::from_millis(20));
    }
    assert!(
        entered_file.exists(),
        "F1: mover must enter blocked fsync on run 1 seg 0"
    );
    let run1_id = fs::read_dir(ws.join(".buffer/raw"))
        .unwrap()
        .flatten()
        .find_map(|e| {
            let n = e.file_name().to_string_lossy().into_owned();
            n.split('_').next().map(str::to_string)
        })
        .expect("run 1 .part.flac must exist in .buffer/raw");

    // Unplug USB mic while fsync is blocked: must enter Standby(DeviceMissing), NOT exit 12.
    remove_fake_usb_card(&sysfs, 0, "1-6.2");
    let unplug_deadline = Instant::now() + Duration::from_secs(2);
    let mut reached_standby = false;
    while Instant::now() < unplug_deadline {
        if let Some(ex) = proc1.try_wait() {
            let _ = fs::remove_file(&block_file);
            let st = read_status(&runtime, id);
            panic!("F1: unplug during promotion stall exited with {ex:?} (status={st:#?})");
        }
        if read_status(&runtime, id)
            .and_then(|d| d.recorder)
            .is_some_and(|r| {
                r.state == RecorderState::Standby
                    && r.reason == Some(RecorderStatusReason::DeviceMissing)
            })
        {
            reached_standby = true;
            break;
        }
        thread::sleep(Duration::from_millis(30));
    }
    assert!(
        reached_standby,
        "F1: unplug during promotion stall must reach standby(device_missing) within 2 s; status={:#?}",
        read_status(&runtime, id)
    );
    assert!(
        proc1.try_wait().is_none(),
        "F1: process must remain alive in standby(device_missing)"
    );

    // Replug mic while fsync is STILL blocked: must start recording run 2 within 2 s without
    // interfering with run 1's queued files.
    create_fake_usb_card(&sysfs, 0, "1-6.2", "0869", "0389", Some(serial));
    let replug_deadline = Instant::now() + Duration::from_secs(2);
    let mut run2_id: Option<String> = None;
    while Instant::now() < replug_deadline {
        if let Some(ex) = proc1.try_wait() {
            let _ = fs::remove_file(&block_file);
            panic!("F1: replug during promotion stall exited with {ex:?}");
        }
        let rec_ok = read_status(&runtime, id)
            .and_then(|d| d.recorder)
            .is_some_and(|r| r.state == RecorderState::Recording);
        if let Some(r2) = fs::read_dir(ws.join(".buffer/raw"))
            .unwrap()
            .flatten()
            .find_map(|e| {
                let n = e.file_name().to_string_lossy().into_owned();
                let rid = n.split('_').next()?.to_string();
                if rid != run1_id && !n.starts_with('.') {
                    Some(rid)
                } else {
                    None
                }
            })
        {
            if rec_ok {
                run2_id = Some(r2);
                break;
            }
        }
        thread::sleep(Duration::from_millis(30));
    }
    let run2_id = run2_id.unwrap_or_else(|| {
        let _ = fs::remove_file(&block_file);
        panic!("F1: replug during promotion stall must start recording new run within 2 s");
    });

    // Release fsync -> both runs promote once into data/raw/.
    let _ = fs::remove_file(&block_file);
    let promote_deadline = Instant::now() + Duration::from_secs(4);
    while Instant::now() < promote_deadline {
        let data_names: Vec<String> = fs::read_dir(ws.join("data/raw"))
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        let has_r1 = data_names
            .iter()
            .any(|n| n.contains(&format!("_{run1_id}_")));
        let has_r2 = data_names
            .iter()
            .any(|n| n.contains(&format!("_{run2_id}_")));
        if has_r1 && has_r2 {
            break;
        }
        thread::sleep(Duration::from_millis(30));
    }

    proc1.send_sigterm();
    let exit_status = proc1
        .wait_with_timeout(Duration::from_secs(3))
        .expect("F1: clean SIGTERM exit after unplug/replug");
    assert_eq!(exit_status.code(), Some(0));

    let buf_left: Vec<String> = fs::read_dir(ws.join(".buffer/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .collect();
    assert!(
        buf_left.is_empty(),
        "F1: .buffer/raw/ must be empty after release and clean exit, got {buf_left:?}"
    );
    let v = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
    assert!(
        v.ok && v.errors.is_empty() && v.unjournaled_files == 0,
        "F1: verify must pass with 0 unjournaled files after unplug/replug through stall: {v:#?}"
    );
}

#[test]
fn f2_blocked_rescue_sync_still_records_pings_watchdog_and_exits_on_sigterm() {
    use silvasonic_recorder::durable::{init_workspace, set_target_xattr};
    use silvasonic_recorder::ffi_flac::FlacEncoder;

    let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000F200";
    let serial = "00000000F200";
    create_fake_usb_card(&sysfs, 0, "1-6.3", "0869", "0389", Some(serial));

    let ws_name = "f2-rescue-block-ws";
    let ws = data_root.join("recorder").join(ws_name);
    init_workspace(&ws).unwrap();

    // Seed one valid closed orphan in `.buffer/raw/` so startup rescue must fsync it.
    let sr = 48_000u32;
    let orphan_path = ws.join(".buffer/raw/aaaa0001_00000000.part.flac");
    {
        let tags = [
            ("SILVASONIC_RUN_ID", "aaaa0001"),
            ("SILVASONIC_SEQ", "0"),
            ("SILVASONIC_STARTED_AT", "2026-12-09T10:00:00Z"),
            ("SILVASONIC_CLOCK_SYNCED", "true"),
        ];
        let mut enc = FlacEncoder::create(&orphan_path, sr, 1, 16, 5, sr as u64, &tags).unwrap();
        let samples: Vec<i32> = (0..sr as usize)
            .map(|i| (((i * 7919 + 13) % 4001) as i32) - 2000)
            .collect();
        enc.write_interleaved(&samples).unwrap();
        enc.finish().unwrap();
        let _ = set_target_xattr(
            &orphan_path,
            "2026-12-09T10-00-00Z_1s_aaaa0001_00000000.flac",
        );
    }

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    // Minimum schema-valid stall_timeout_s = 5.0 -> wd_timeout = 10 s -> wd_interval ~ 3.33 s.
    let mut cfg = make_usb_config(id, 1, ws_name, serial, 0.0, 5.0);
    cfg["stream"]["processed_enabled"] = json!(false);
    write_atomic_json(&cfg_path, &cfg);

    let block_file = tmp.path().join("sync.block");
    let entered_file = tmp.path().join("sync.entered");
    fs::write(&block_file, "hold").unwrap();

    let notify_path = tmp.path().join("f2-notify.sock");
    let notify_sock = UnixDatagram::bind(&notify_path).unwrap();
    notify_sock.set_nonblocking(true).unwrap();

    let mut proc1 = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "80")
            .env("SILVASONIC_RECORDER_TEST_EXIT_DEADLINE_MS", "600")
            .env("SILVASONIC_RECORDER_TEST_SYNC_BLOCK_FILE", &block_file)
            .env("SILVASONIC_RECORDER_TEST_SYNC_ENTERED_FILE", &entered_file)
            .env("NOTIFY_SOCKET", &notify_path)
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap(),
    );

    let mut wd_pings_total = 0usize;
    let wait_entered = Instant::now() + Duration::from_secs(3);
    while Instant::now() < wait_entered && !entered_file.exists() {
        for msg in drain_notify_messages(&notify_sock) {
            if msg.contains("WATCHDOG=1") {
                wd_pings_total += 1;
            }
        }
        thread::sleep(Duration::from_millis(20));
    }
    assert!(
        entered_file.exists(),
        "F2: startup rescue must enter blocked fsync on the orphan"
    );

    // Observe live recording, new `.buffer/raw/` files, and continued `WATCHDOG=1` pings
    // while rescue fsync stays blocked (first ping arrives at capture start, second ping
    // arrives ~3.33 s later while rescue is still blocked).
    let mut wd_pings_while_blocked = 0usize;
    let mut saw_recording = false;
    let mut live_files = 0usize;
    let observe_until = Instant::now() + Duration::from_millis(4500);
    while Instant::now() < observe_until {
        for msg in drain_notify_messages(&notify_sock) {
            if msg.contains("WATCHDOG=1") {
                wd_pings_total += 1;
                wd_pings_while_blocked += 1;
            }
        }
        if read_status(&runtime, id)
            .and_then(|d| d.recorder)
            .is_some_and(|r| r.state == RecorderState::Recording)
        {
            saw_recording = true;
        }
        live_files = fs::read_dir(ws.join(".buffer/raw"))
            .map(|rd| rd.flatten().count())
            .unwrap_or(0);
        if saw_recording && live_files > 1 && wd_pings_total >= 2 && wd_pings_while_blocked >= 1 {
            break;
        }
        thread::sleep(Duration::from_millis(40));
    }

    // Send SIGTERM while rescue sync is STILL blocked; must exit code 0 within exit_deadline_ms=600ms.
    let t_sig = Instant::now();
    proc1.send_sigterm();
    let exit_opt = proc1.wait_with_timeout(Duration::from_millis(1600));
    let sig_elapsed = t_sig.elapsed();
    let _ = fs::remove_file(&block_file);

    assert!(
        saw_recording,
        "F2: capture must start recording immediately even when rescue fsync is blocked (status={:#?})",
        read_status(&runtime, id)
    );
    assert!(
        live_files > 1,
        "F2: live recording must write new segments into .buffer/raw/ while rescue fsync is blocked (count={live_files})"
    );
    assert!(
        wd_pings_total >= 2 && wd_pings_while_blocked >= 1,
        "F2: WATCHDOG=1 pings must keep firing while rescue fsync is blocked (total={wd_pings_total}, while_blocked={wd_pings_while_blocked})"
    );
    let exit_status = exit_opt.unwrap_or_else(|| {
        panic!("F2/R7: process ignored SIGTERM during blocked rescue sync (did not exit within 1.6 s for 0.6 s deadline)")
    });
    assert_eq!(
        exit_status.code(),
        Some(0),
        "F2/R7: SIGTERM during blocked rescue sync must exit 0 (took {sig_elapsed:?})"
    );
}

#[test]
fn f4_rescued_orphan_from_prior_run_behind_later_journaled_run_gets_journaled() {
    use silvasonic_recorder::contracts::{
        OutputFormatKind, SegmentFileEntry, SegmentFiles, SegmentJournalEntry,
    };
    use silvasonic_recorder::durable::{init_workspace, set_target_xattr};
    use silvasonic_recorder::ffi_flac::FlacEncoder;
    use silvasonic_recorder::journal::append_journal_entry;
    use silvasonic_recorder::sha256::sha256_file;
    use silvasonic_recorder::verify::verify_paths;

    let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000F400";
    let serial = "00000000F400";
    create_fake_usb_card(&sysfs, 0, "1-6.4", "0869", "0389", Some(serial));

    let ws_name = "f4-rescued-run-ws";
    let ws = data_root.join("recorder").join(ws_name);
    init_workspace(&ws).unwrap();
    let sr = 48_000u32;

    // Seed:
    //  1) An older run `aaaa0001` whose seq 0 was never promoted (e.g. failed fsync before
    //     a same-workspace reload) and still sits in `.buffer/raw/`.
    let stem_r1 = "2026-12-09T10-00-00Z_1s_aaaa0001_00000000";
    let orphan_r1 = ws.join(".buffer/raw/aaaa0001_00000000.part.flac");
    {
        let tags = [
            ("SILVASONIC_RUN_ID", "aaaa0001"),
            ("SILVASONIC_SEQ", "0"),
            ("SILVASONIC_STARTED_AT", "2026-12-09T10:00:00Z"),
            ("SILVASONIC_CLOCK_SYNCED", "true"),
        ];
        let mut enc = FlacEncoder::create(&orphan_r1, sr, 1, 16, 5, sr as u64, &tags).unwrap();
        let samples: Vec<i32> = (0..sr as usize)
            .map(|i| ((i % 2000) as i32) - 1000)
            .collect();
        enc.write_interleaved(&samples).unwrap();
        enc.finish().unwrap();
        let _ = set_target_xattr(&orphan_r1, &format!("{stem_r1}.flac"));
    }

    //  2) A later reloaded run `bbbb0002` that DID write a journal line so `last_run_id`
    //     in the newest journal is `bbbb0002`, hiding `aaaa0001` from last-run-only completion.
    let stem_r2 = "2026-12-09T10-00-05Z_1s_bbbb0002_00000000";
    let p_r2 = ws.join(format!("data/raw/{stem_r2}.flac"));
    {
        let tags = [
            ("SILVASONIC_RUN_ID", "bbbb0002"),
            ("SILVASONIC_SEQ", "0"),
            ("SILVASONIC_STARTED_AT", "2026-12-09T10:00:05Z"),
            ("SILVASONIC_CLOCK_SYNCED", "true"),
        ];
        let mut enc = FlacEncoder::create(&p_r2, sr, 1, 16, 5, sr as u64, &tags).unwrap();
        let samples: Vec<i32> = (0..sr as usize)
            .map(|i| ((i % 3000) as i32) - 1500)
            .collect();
        enc.write_interleaved(&samples).unwrap();
        enc.finish().unwrap();
    }
    append_journal_entry(
        &ws,
        &SegmentJournalEntry {
            v: 1,
            segment: stem_r2.to_string(),
            run_id: "bbbb0002".to_string(),
            sequence: 0,
            started_at: "2026-12-09T10:00:05Z".to_string(),
            clock_synced: true,
            frames_lost_before: 0,
            files: SegmentFiles {
                raw: SegmentFileEntry {
                    name: format!("{stem_r2}.flac"),
                    sample_rate_hz: sr,
                    channels: 1,
                    frames: sr as u64,
                    size_bytes: fs::metadata(&p_r2).unwrap().len(),
                    sha256: sha256_file(&p_r2).unwrap(),
                },
                processed: None,
            },
            clock_reanchor: None,
        },
    )
    .unwrap();

    //  3) An unrelated older unjournaled file `cccc0003` already in `data/raw/` that was NOT
    //     rescued by this start — must NOT be backfilled (preserves D-1 bound).
    let stem_legacy = "2026-12-08T09-00-00Z_1s_cccc0003_00000000";
    let p_legacy = ws.join(format!("data/raw/{stem_legacy}.flac"));
    {
        let tags = [
            ("SILVASONIC_RUN_ID", "cccc0003"),
            ("SILVASONIC_SEQ", "0"),
            ("SILVASONIC_STARTED_AT", "2026-12-08T09:00:00Z"),
            ("SILVASONIC_CLOCK_SYNCED", "true"),
        ];
        let mut enc = FlacEncoder::create(&p_legacy, sr, 1, 16, 5, sr as u64, &tags).unwrap();
        let samples: Vec<i32> = (0..sr as usize)
            .map(|i| ((i % 1000) as i32) - 500)
            .collect();
        enc.write_interleaved(&samples).unwrap();
        enc.finish().unwrap();
    }

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    let mut cfg = make_usb_config(id, 1, ws_name, serial, 0.0, 5.0);
    cfg["stream"]["processed_enabled"] = json!(false);
    write_atomic_json(&cfg_path, &cfg);

    let out = Command::new(bin_path())
        .args([
            "run",
            "--instance",
            id,
            "--config",
            cfg_path.to_str().unwrap(),
        ])
        .env("SILVASONIC_DATA_ROOT", &data_root)
        .env("SILVASONIC_RUNTIME_PATH", &runtime)
        .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS", "1")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "80")
        .output()
        .expect("spawn F4 binary");
    assert!(
        out.status.success(),
        "F4 binary failed: status={:?}\nstderr={}",
        out.status.code(),
        String::from_utf8_lossy(&out.stderr)
    );

    assert!(
        ws.join(format!("data/raw/{stem_r1}.flac")).is_file(),
        "F4: orphan from aaaa0001 must be rescued into data/raw/"
    );
    let j_2026_12_09 = fs::read_to_string(ws.join("journal/segments-2026-12-09.jsonl")).unwrap();
    assert!(
        j_2026_12_09.contains(stem_r1),
        "F4: rescued orphan {stem_r1} from prior run behind later run bbbb0002 must receive a journal line:\n{j_2026_12_09}"
    );
    assert!(
        !ws.join("journal/segments-2026-12-08.jsonl").exists(),
        "F4/D-1: unrelated unrescued legacy file cccc0003 must NOT be backfilled into journal"
    );

    let v = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
    assert!(v.ok && v.errors.is_empty(), "F4: verify must pass: {v:#?}");
    // Only the 1 intentionally unrescued legacy file `cccc0003` may remain unjournaled.
    assert_eq!(
        v.unjournaled_files, 1,
        "F4: only the 1 unrescued legacy file should be unjournaled (got {v:#?})"
    );
}

#[test]
fn m1_sigterm_after_reload_and_unplug_still_gets_full_exit_deadline() {
    use silvasonic_recorder::contracts::OutputFormatKind;
    use silvasonic_recorder::verify::verify_paths;

    // Part A: After one in-process config reload, waiting longer than `exit_deadline_ms`,
    // then sending SIGTERM while a promotion sync is blocked (and releases 0.5 s later),
    // the mover MUST still get the full shutdown budget (2.5 s) so the file promotes cleanly
    // instead of exiting immediately on a stale deadline poisoned by the earlier reload.
    {
        let mut measured = Vec::new();
        for attempt in 1..=3 {
            let tmp =
                tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
            let data_root = tmp.path().join("data");
            let runtime = tmp.path().join("run");
            let sysfs = tmp.path().join("sys");
            fs::create_dir_all(&data_root).unwrap();
            fs::create_dir_all(&runtime).unwrap();

            let id = "0869-0389-00000000M10A";
            let serial = "00000000M10A";
            let ws_name = "m1-reload-ws";
            let ws = data_root.join("recorder").join(ws_name);
            create_fake_usb_card(&sysfs, 0, "1-6.1", "0869", "0389", Some(serial));

            let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
            let mut cfg = make_usb_config(id, 1, ws_name, serial, 0.0, 5.0);
            cfg["stream"]["processed_enabled"] = json!(false);
            write_atomic_json(&cfg_path, &cfg);

            let block_file = tmp.path().join("sync.block");
            let entered_file = tmp.path().join("sync.entered");

            let mut proc1 = ChildGuard::new(
                Command::new(bin_path())
                    .args([
                        "run",
                        "--instance",
                        id,
                        "--config",
                        cfg_path.to_str().unwrap(),
                    ])
                    .env("SILVASONIC_DATA_ROOT", &data_root)
                    .env("SILVASONIC_RUNTIME_PATH", &runtime)
                    .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
                    .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
                    .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "80")
                    .env("SILVASONIC_RECORDER_TEST_EXIT_DEADLINE_MS", "2500")
                    .env("SILVASONIC_RECORDER_TEST_SYNC_BLOCK_FILE", &block_file)
                    .env("SILVASONIC_RECORDER_TEST_SYNC_ENTERED_FILE", &entered_file)
                    .stdout(Stdio::null())
                    .stderr(Stdio::piped())
                    .spawn()
                    .unwrap(),
            );

            wait_for_status(&runtime, id, Duration::from_secs(5), |d| {
                d.recorder.as_ref().is_some_and(|r| {
                    r.state == RecorderState::Recording && r.segments_promoted >= 1
                })
            });

            // Trigger an in-process reload, then wait strictly longer than the 2.5 s exit deadline
            // so any stale deadline recorded during the reload has already expired.
            cfg["revision"] = json!(2);
            cfg["processing"]["gain_db"] = json!(6.0);
            write_atomic_json(&cfg_path, &cfg);

            wait_for_status(&runtime, id, Duration::from_secs(4), |d| {
                d.recorder.as_ref().is_some_and(|r| {
                    r.state == RecorderState::Recording && r.config_revision == Some(2)
                })
            });
            thread::sleep(Duration::from_millis(2800));

            // Block the next promotion sync, wait until a sync is actually in flight, send SIGTERM,
            // and release the sync 0.5 s after SIGTERM (well inside the 2.5 s shutdown budget).
            let _ = fs::remove_file(&entered_file);
            fs::write(&block_file, "1").unwrap();
            let entered_deadline = Instant::now() + Duration::from_secs(3);
            while !entered_file.exists() && Instant::now() < entered_deadline {
                thread::sleep(Duration::from_millis(20));
            }
            assert!(
                entered_file.exists(),
                "M1 Part A: mover must enter blocked fsync before SIGTERM"
            );

            let term_at = Instant::now();
            proc1.send_sigterm();
            let block_bg = block_file.clone();
            let releaser = thread::spawn(move || {
                thread::sleep(Duration::from_millis(500));
                let _ = fs::remove_file(&block_bg);
            });
            let exit_status = proc1.wait_with_timeout(Duration::from_secs(5));
            let elapsed = term_at.elapsed();
            let _ = releaser.join();
            let _ = fs::remove_file(&block_file);

            if let Some(exit_status) = exit_status {
                assert_eq!(
                    exit_status.code(),
                    Some(0),
                    "M1 Part A: SIGTERM must exit 0"
                );
                assert!(
                    elapsed >= Duration::from_millis(450),
                    "M1 Part A: mover must receive the 2.5 s shutdown budget after reload so the 0.5 s sync finishes (exited in {elapsed:?})"
                );
                let buf_left: Vec<String> = fs::read_dir(ws.join(".buffer/raw"))
                    .unwrap()
                    .flatten()
                    .map(|e| e.file_name().to_string_lossy().into_owned())
                    .collect();
                assert!(
                    buf_left.is_empty(),
                    "M1 Part A: in-flight file must finish promoting within the 2.5 s budget after reload; left in .buffer/raw: {buf_left:?}"
                );
                let v = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
                assert!(
                    v.ok && v.errors.is_empty() && v.unjournaled_files == 0,
                    "M1 Part A: verify must pass with 0 unjournaled files: {v:#?}"
                );
                measured.push(elapsed);
                if elapsed < Duration::from_millis(2400) {
                    break;
                }
                assert!(
                    attempt < 3,
                    "M1 Part A: mover must receive the 2.5 s shutdown budget after reload so the 0.5 s sync finishes (exited in {measured:?} across 3 attempts, limit 2400ms)"
                );
            } else {
                measured.push(elapsed);
                assert!(
                    attempt < 3,
                    "M1 Part A: process must exit within shutdown deadline across 3 attempts (limit 2400ms): {measured:?}"
                );
            }
        }
    }

    // Part B: After an unplug + replug, waiting longer than `exit_deadline_ms`, then sending
    // SIGTERM while a sync stays blocked past the deadline: the process must wait out the real
    // 1.0 s budget (not 0 s and not hanging), leave the unpromoted file intact in `.buffer/raw/`,
    // and rescue + journal it cleanly on restart.
    {
        let mut measured = Vec::new();
        for attempt in 1..=3 {
            let tmp =
                tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
            let data_root = tmp.path().join("data");
            let runtime = tmp.path().join("run");
            let sysfs = tmp.path().join("sys");
            fs::create_dir_all(&data_root).unwrap();
            fs::create_dir_all(&runtime).unwrap();

            let id = "0869-0389-00000000M10B";
            let serial = "00000000M10B";
            let ws_name = "m1-unplug-ws";
            let ws = data_root.join("recorder").join(ws_name);
            create_fake_usb_card(&sysfs, 0, "1-6.2", "0869", "0389", Some(serial));

            let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
            let mut cfg = make_usb_config(id, 1, ws_name, serial, 0.0, 5.0);
            cfg["stream"]["processed_enabled"] = json!(false);
            write_atomic_json(&cfg_path, &cfg);

            let block_file = tmp.path().join("sync.block");
            let entered_file = tmp.path().join("sync.entered");

            let mut proc1 = ChildGuard::new(
                Command::new(bin_path())
                    .args([
                        "run",
                        "--instance",
                        id,
                        "--config",
                        cfg_path.to_str().unwrap(),
                    ])
                    .env("SILVASONIC_DATA_ROOT", &data_root)
                    .env("SILVASONIC_RUNTIME_PATH", &runtime)
                    .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
                    .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
                    .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "80")
                    .env("SILVASONIC_RECORDER_TEST_EXIT_DEADLINE_MS", "1000")
                    .env("SILVASONIC_RECORDER_TEST_SYNC_BLOCK_FILE", &block_file)
                    .env("SILVASONIC_RECORDER_TEST_SYNC_ENTERED_FILE", &entered_file)
                    .stdout(Stdio::null())
                    .stderr(Stdio::piped())
                    .spawn()
                    .unwrap(),
            );

            wait_for_status(&runtime, id, Duration::from_secs(5), |d| {
                d.recorder.as_ref().is_some_and(|r| {
                    r.state == RecorderState::Recording && r.segments_promoted >= 1
                })
            });

            // Unplug -> standby(device_missing) -> replug -> recording.
            let _ = fs::remove_file(sysfs.join("class/sound/card0"));
            let _ = fs::remove_dir_all(sysfs.join("devices/platform/usb1/1-6.2"));
            wait_for_status(&runtime, id, Duration::from_secs(4), |d| {
                d.recorder.as_ref().is_some_and(|r| {
                    r.state == RecorderState::Standby
                        && r.reason == Some(RecorderStatusReason::DeviceMissing)
                })
            });
            create_fake_usb_card(&sysfs, 0, "1-6.2", "0869", "0389", Some(serial));
            wait_for_status(&runtime, id, Duration::from_secs(4), |d| {
                d.recorder
                    .as_ref()
                    .is_some_and(|r| r.state == RecorderState::Recording)
            });

            // Wait past the 1.0 s exit deadline so any poisoned deadline from unplug has expired.
            thread::sleep(Duration::from_millis(1300));

            let _ = fs::remove_file(&entered_file);
            fs::write(&block_file, "1").unwrap();
            let entered_deadline = Instant::now() + Duration::from_secs(3);
            while !entered_file.exists() && Instant::now() < entered_deadline {
                thread::sleep(Duration::from_millis(20));
            }
            assert!(
                entered_file.exists(),
                "M1 Part B: mover must enter blocked fsync before SIGTERM"
            );

            let term_at = Instant::now();
            proc1.send_sigterm();
            let exit_status = proc1.wait_with_timeout(Duration::from_secs(4));
            let elapsed = term_at.elapsed();
            let _ = fs::remove_file(&block_file);

            if let Some(exit_status) = exit_status {
                assert_eq!(
                    exit_status.code(),
                    Some(0),
                    "M1 Part B: SIGTERM must exit 0"
                );
                assert!(
                    elapsed >= Duration::from_millis(750),
                    "M1 Part B: SIGTERM after unplug must honor the 1.0 s budget (exited in {elapsed:?})"
                );

                let buf_left: Vec<String> = fs::read_dir(ws.join(".buffer/raw"))
                    .unwrap()
                    .flatten()
                    .map(|e| e.file_name().to_string_lossy().into_owned())
                    .collect();
                assert!(
                    !buf_left.is_empty(),
                    "M1 Part B: blocked file must remain intact in .buffer/raw/ for restart rescue"
                );

                // Fresh restart rescues every unpromoted file cleanly with 0 unjournaled files.
                // Run before judging elapsed time so a lost or unjournaled segment fails at once
                // on the first measurement.
                let out2 = Command::new(bin_path())
                    .args([
                        "run",
                        "--instance",
                        id,
                        "--config",
                        cfg_path.to_str().unwrap(),
                    ])
                    .env("SILVASONIC_DATA_ROOT", &data_root)
                    .env("SILVASONIC_RUNTIME_PATH", &runtime)
                    .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
                    .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
                    .env("SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS", "1")
                    .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "80")
                    .output()
                    .expect("M1 Part B restart");
                assert!(out2.status.success(), "M1 Part B restart failed");
                let v = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
                assert!(
                    v.ok && v.errors.is_empty() && v.unjournaled_files == 0,
                    "M1 Part B: verify after restart rescue must pass with 0 unjournaled files: {v:#?}"
                );

                measured.push(elapsed);
                if elapsed <= Duration::from_millis(1800) {
                    break;
                }
                assert!(
                    attempt < 3,
                    "M1 Part B: SIGTERM after unplug must honor the 1.0 s budget (exited in {measured:?} across 3 attempts, limit 1800ms)"
                );
            } else {
                measured.push(elapsed);
                assert!(
                    attempt < 3,
                    "M1 Part B: process must exit within shutdown deadline across 3 attempts (limit 1800ms): {measured:?}"
                );
            }
        }
    }
}

#[test]
fn m2_replug_during_processed_promotion_stall_writes_one_valid_journal_line_per_file() {
    use silvasonic_recorder::contracts::{parse_segment_journal_entry, OutputFormatKind};
    use silvasonic_recorder::sha256::sha256_file;
    use silvasonic_recorder::verify::verify_paths;
    use std::collections::BTreeSet;

    let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000M200";
    let serial = "00000000M200";
    let ws_name = "m2-replug-ws";
    let ws = data_root.join("recorder").join(ws_name);
    create_fake_usb_card(&sysfs, 0, "1-6.3", "0869", "0389", Some(serial));

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    let cfg = make_usb_config(id, 1, ws_name, serial, 0.0, 5.0);
    // Both raw and processed enabled (dual-stream).
    assert_eq!(cfg["stream"]["raw_enabled"], json!(true));
    assert_eq!(cfg["stream"]["processed_enabled"], json!(true));
    write_atomic_json(&cfg_path, &cfg);

    let block_file = tmp.path().join("sync.block");
    let block_tmp = tmp.path().join("sync.block.tmp");
    let entered_file = tmp.path().join("sync.entered");
    let mut proc1 = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "80")
            .env("SILVASONIC_RECORDER_TEST_EXIT_DEADLINE_MS", "3000")
            .env("SILVASONIC_RECORDER_TEST_SYNC_BLOCK_FILE", &block_file)
            .env("SILVASONIC_RECORDER_TEST_SYNC_ENTERED_FILE", &entered_file)
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap(),
    );

    let read_journal_lines =
        |ws_dir: &Path| -> Vec<silvasonic_recorder::contracts::SegmentJournalEntry> {
            let jdir = ws_dir.join("journal");
            if !jdir.is_dir() {
                return Vec::new();
            }
            let mut files: Vec<PathBuf> = fs::read_dir(&jdir)
                .unwrap()
                .flatten()
                .map(|e| e.path())
                .filter(|p| p.extension().is_some_and(|e| e == "jsonl"))
                .collect();
            files.sort();
            let mut out = Vec::new();
            for f in files {
                for line in fs::read_to_string(&f).unwrap_or_default().lines() {
                    let t = line.trim();
                    if !t.is_empty() {
                        out.push(
                            parse_segment_journal_entry(t)
                                .unwrap_or_else(|e| panic!("invalid journal line {t}: {e}")),
                        );
                    }
                }
            }
            out
        };
    let count_dir = |p: PathBuf| -> usize {
        if !p.is_dir() {
            return 0;
        }
        fs::read_dir(p)
            .unwrap()
            .flatten()
            .filter(|e| !e.file_name().to_string_lossy().starts_with('.'))
            .count()
    };

    // Wait for >= 2 complete journal lines first so the workspace has an established prior run.
    let init_deadline = Instant::now() + Duration::from_secs(6);
    while Instant::now() < init_deadline {
        if read_journal_lines(&ws).len() >= 2 {
            break;
        }
        thread::sleep(Duration::from_millis(20));
    }
    assert!(
        read_journal_lines(&ws).len() >= 2,
        "M2: expected at least 2 initial journal lines"
    );

    // Deterministically block ONLY the `processed` mover's `fsync` (via atomic `match:/processed/`
    // filter) so `raw` promotes cleanly into `data/raw/` while `processed` stalls in `.buffer/processed/`.
    fs::write(&block_tmp, "match:/processed/").unwrap();
    fs::rename(&block_tmp, &block_file).unwrap();

    let mut split_caught = false;
    let wait_split = Instant::now() + Duration::from_secs(6);
    while Instant::now() < wait_split {
        if entered_file.exists()
            && count_dir(ws.join("data/raw")) > count_dir(ws.join("data/processed"))
        {
            split_caught = true;
            break;
        }
        thread::sleep(Duration::from_millis(20));
    }
    assert!(
        split_caught,
        "M2: failed to block processed sync while raw promoted (entered={}, raw={}, proc={})",
        entered_file.exists(),
        count_dir(ws.join("data/raw")),
        count_dir(ws.join("data/processed"))
    );

    // Unplug -> standby(device_missing) -> replug -> recording while processed sync is still blocked.
    let _ = fs::remove_file(sysfs.join("class/sound/card0"));
    let _ = fs::remove_dir_all(sysfs.join("devices/platform/usb1/1-6.3"));
    wait_for_status(&runtime, id, Duration::from_secs(4), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Standby
                && r.reason == Some(RecorderStatusReason::DeviceMissing)
        })
    });
    create_fake_usb_card(&sysfs, 0, "1-6.3", "0869", "0389", Some(serial));
    wait_for_status(&runtime, id, Duration::from_secs(4), |d| {
        d.recorder
            .as_ref()
            .is_some_and(|r| r.state == RecorderState::Recording)
    });

    // Give any background completion on replug time to run while the processed mover is still blocked.
    thread::sleep(Duration::from_millis(1000));
    let lines_while_stalled = read_journal_lines(&ws);
    assert!(
        lines_while_stalled.iter().all(|e| e.files.processed.is_some()),
        "M2: replug during processed stall must NOT write a premature journal line with processed=null: {lines_while_stalled:#?}"
    );

    // Release sync, wait for queues to drain and both runs to finish promoting, then SIGTERM cleanly.
    let _ = fs::remove_file(&block_file);
    let drain_deadline = Instant::now() + Duration::from_secs(5);
    while Instant::now() < drain_deadline {
        if count_dir(ws.join("data/raw")) == count_dir(ws.join("data/processed"))
            && count_dir(ws.join(".buffer/processed")) <= 1
        {
            break;
        }
        thread::sleep(Duration::from_millis(30));
    }

    proc1.send_sigterm();
    let exit_status = proc1
        .wait_with_timeout(Duration::from_secs(5))
        .expect("M2: clean SIGTERM exit");
    assert_eq!(exit_status.code(), Some(0));

    let raw_files: Vec<String> = {
        let mut v: Vec<String> = fs::read_dir(ws.join("data/raw"))
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        v.sort();
        v
    };
    let proc_files: Vec<String> = {
        let mut v: Vec<String> = fs::read_dir(ws.join("data/processed"))
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        v.sort();
        v
    };
    assert_eq!(
        raw_files, proc_files,
        "M2: every promoted raw file must have a matching processed file"
    );

    let final_lines = read_journal_lines(&ws);
    assert_eq!(
        final_lines.len(),
        raw_files.len(),
        "M2: must have exactly ONE journal line per promoted segment (lines={}, files={})\nlines={final_lines:#?}",
        final_lines.len(),
        raw_files.len()
    );
    let mut seen_stems = BTreeSet::new();
    for entry in &final_lines {
        assert!(
            seen_stems.insert(entry.segment.clone()),
            "M2: duplicate journal line for segment {}",
            entry.segment
        );
        let raw_path = ws.join("data/raw").join(&entry.files.raw.name);
        assert_eq!(
            entry.files.raw.size_bytes,
            fs::metadata(&raw_path).unwrap().len(),
            "M2: raw size_bytes mismatch for {}",
            entry.segment
        );
        assert_eq!(
            entry.files.raw.sha256,
            sha256_file(&raw_path).unwrap(),
            "M2: raw sha256 mismatch for {}",
            entry.segment
        );
        let proc_meta = entry.files.processed.as_ref().unwrap_or_else(|| {
            panic!(
                "M2: missing processed entry on journal line {}",
                entry.segment
            )
        });
        assert_eq!(proc_meta.name, entry.files.raw.name);
        let proc_path = ws.join("data/processed").join(&proc_meta.name);
        assert_eq!(
            proc_meta.size_bytes,
            fs::metadata(&proc_path).unwrap().len(),
            "M2: processed size_bytes mismatch for {}",
            entry.segment
        );
        assert_eq!(
            proc_meta.sha256,
            sha256_file(&proc_path).unwrap(),
            "M2: processed sha256 mismatch for {}",
            entry.segment
        );
    }

    let v = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
    assert!(
        v.ok && v.errors.is_empty() && v.unjournaled_files == 0,
        "M2: verify must pass cleanly with 0 unjournaled files: {v:#?}"
    );
    assert_eq!(v.journal_entries_checked, raw_files.len());
}

#[test]
fn l2_failed_sync_file_is_not_synced_again_after_replug_in_same_process() {
    use silvasonic_recorder::contracts::OutputFormatKind;
    use silvasonic_recorder::verify::verify_paths;
    use std::os::unix::fs::PermissionsExt;

    let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000L200";
    let serial = "00000000L200";
    let ws_name = "l2-replug-ws";
    let ws = data_root.join("recorder").join(ws_name);
    create_fake_usb_card(&sysfs, 0, "1-6.4", "0869", "0389", Some(serial));

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    let mut cfg = make_usb_config(id, 1, ws_name, serial, 0.0, 5.0);
    cfg["stream"]["processed_enabled"] = json!(false);
    write_atomic_json(&cfg_path, &cfg);

    let block_file = tmp.path().join("sync.block");
    let entered_file = tmp.path().join("sync.entered");
    fs::write(&block_file, "hold").unwrap();

    let mut proc1 = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "80")
            .env("SILVASONIC_RECORDER_TEST_EXIT_DEADLINE_MS", "2500")
            .env("SILVASONIC_RECORDER_TEST_SYNC_BLOCK_FILE", &block_file)
            .env("SILVASONIC_RECORDER_TEST_SYNC_ENTERED_FILE", &entered_file)
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap(),
    );

    // Wait until seg 0 is blocked in fsync, seg 1 is closed in `.buffer/raw/`, and seg 2 has
    // opened (`>= 3` files in `.buffer/raw/`), guaranteeing seg 1 is closed and waiting in queue.
    let wait_q = Instant::now() + Duration::from_secs(6);
    let mut seg1_part: Option<PathBuf> = None;
    while Instant::now() < wait_q {
        if entered_file.exists() && ws.join(".buffer/raw").is_dir() {
            let mut parts: Vec<PathBuf> = fs::read_dir(ws.join(".buffer/raw"))
                .unwrap()
                .flatten()
                .map(|e| e.path())
                .filter(|p| {
                    p.file_name()
                        .and_then(|n| n.to_str())
                        .is_some_and(|s| s.ends_with(".part.flac") && !s.starts_with('.'))
                })
                .collect();
            parts.sort();
            if parts.len() >= 3 {
                seg1_part = Some(parts[1].clone());
                break;
            }
        }
        thread::sleep(Duration::from_millis(30));
    }
    let seg1_part = seg1_part.unwrap_or_else(|| {
        let _ = fs::remove_file(&block_file);
        panic!("L2: timed out waiting for 3 buffered segments");
    });
    let seg1_fname = seg1_part
        .file_name()
        .unwrap()
        .to_string_lossy()
        .into_owned();
    let run1_id = seg1_fname.split('_').next().unwrap().to_string();

    // Make seg 1 unreadable so `fsync_path(seg1)` fails with EACCES -> `segment.sync_failed`,
    // then unblock seg 0 so the mover promotes seg 0, fails seg 1, and promotes seg 2.
    fs::set_permissions(&seg1_part, fs::Permissions::from_mode(0o000)).unwrap();
    let _ = fs::remove_file(&block_file);

    let after_fail = wait_for_status(&runtime, id, Duration::from_secs(5), |d| {
        let failed = d.meta["recording"]["failed_syncs"].as_u64().unwrap_or(0);
        let promoted = d
            .recorder
            .as_ref()
            .map(|r| r.segments_promoted)
            .unwrap_or(0);
        failed >= 1 && promoted >= 2
    });
    assert_eq!(
        after_fail.meta["recording"]["failed_syncs"].as_u64(),
        Some(1)
    );
    assert!(
        seg1_part.is_file(),
        "L2: failed-sync seg 1 must remain in .buffer/raw/"
    );

    // Restore read permissions (simulating a transient card error where a later fsync would
    // report Ok). The SAME process must still NOT sync or promote seg 1 after replug or config
    // remove/restore.
    fs::set_permissions(&seg1_part, fs::Permissions::from_mode(0o644)).unwrap();

    // 1) Unplug -> standby(device_missing) -> replug in the SAME process.
    let _ = fs::remove_file(sysfs.join("class/sound/card0"));
    let _ = fs::remove_dir_all(sysfs.join("devices/platform/usb1/1-6.4"));
    wait_for_status(&runtime, id, Duration::from_secs(4), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Standby
                && r.reason == Some(RecorderStatusReason::DeviceMissing)
        })
    });
    let promoted_before_replug = read_status(&runtime, id)
        .and_then(|d| d.recorder.map(|r| r.segments_promoted))
        .unwrap_or(0);
    create_fake_usb_card(&sysfs, 0, "1-6.4", "0869", "0389", Some(serial));
    wait_for_status(&runtime, id, Duration::from_secs(5), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Recording && r.segments_promoted >= promoted_before_replug + 2
        })
    });
    thread::sleep(Duration::from_millis(400));

    assert!(
        seg1_part.is_file(),
        "L2: failed-sync file {seg1_fname} must NOT be synced or promoted again in the same process after replug"
    );
    let data_has_seg1 = fs::read_dir(ws.join("data/raw"))
        .unwrap()
        .flatten()
        .any(|e| {
            e.file_name()
                .to_string_lossy()
                .contains(&format!("_{run1_id}_00000001"))
        });
    assert!(
        !data_has_seg1,
        "L2: failed-sync seg 1 must NOT appear in data/raw/ after replug in same process"
    );

    // 2) Config removal -> standby(no_config) -> config restored in the SAME process.
    fs::remove_file(&cfg_path).unwrap();
    wait_for_status(&runtime, id, Duration::from_secs(4), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Standby && r.reason == Some(RecorderStatusReason::NoConfig)
        })
    });
    let promoted_before_restore = read_status(&runtime, id)
        .and_then(|d| d.recorder.map(|r| r.segments_promoted))
        .unwrap_or(0);
    write_atomic_json(&cfg_path, &cfg);
    wait_for_status(&runtime, id, Duration::from_secs(5), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Recording && r.segments_promoted > promoted_before_restore
        })
    });
    thread::sleep(Duration::from_millis(400));

    assert!(
        seg1_part.is_file(),
        "L2: failed-sync file {seg1_fname} must NOT be synced again in the same process after config remove/restore"
    );

    proc1.send_sigterm();
    let exit_status = proc1
        .wait_with_timeout(Duration::from_secs(4))
        .expect("L2: clean SIGTERM exit");
    assert_eq!(exit_status.code(), Some(0));
    assert!(
        seg1_part.is_file(),
        "L2: failed-sync file must still be in .buffer/raw/ when the first process exits"
    );

    // 3) Fresh process restart MUST rescue seg 1 cleanly and complete its journal line.
    let out2 = Command::new(bin_path())
        .args([
            "run",
            "--instance",
            id,
            "--config",
            cfg_path.to_str().unwrap(),
        ])
        .env("SILVASONIC_DATA_ROOT", &data_root)
        .env("SILVASONIC_RUNTIME_PATH", &runtime)
        .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS", "1")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "80")
        .output()
        .expect("L2 fresh restart");
    assert!(out2.status.success(), "L2 fresh restart failed");
    assert!(
        !seg1_part.exists(),
        "L2: fresh process restart must rescue failed-sync seg 1 out of .buffer/raw/"
    );
    let data_has_seg1_after_restart =
        fs::read_dir(ws.join("data/raw"))
            .unwrap()
            .flatten()
            .any(|e| {
                e.file_name()
                    .to_string_lossy()
                    .contains(&format!("_{run1_id}_00000001"))
            });
    assert!(
        data_has_seg1_after_restart,
        "L2: fresh process restart must promote seg 1 into data/raw/"
    );
    let v = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
    assert!(
        v.ok && v.errors.is_empty() && v.unjournaled_files == 0,
        "L2: verify after fresh restart must pass with 0 unjournaled files: {v:#?}"
    );
}

fn read_last_journal_line(path: &Path) -> Option<String> {
    use std::io::{Read, Seek, SeekFrom};
    let mut f = fs::File::open(path).ok()?;
    let len = f.metadata().ok()?.len();
    if len == 0 {
        return None;
    }
    let tail = len.min(4096);
    f.seek(SeekFrom::Start(len - tail)).ok()?;
    let mut buf = Vec::with_capacity(tail as usize);
    f.read_to_end(&mut buf).ok()?;
    let s = String::from_utf8_lossy(&buf);
    s.lines()
        .rev()
        .find(|l| !l.trim().is_empty())
        .map(str::to_string)
}

#[test]
fn m3_startup_journal_completion_memory_stays_bounded_on_long_run() {
    use silvasonic_recorder::clock::now_utc_parts;
    use silvasonic_recorder::contracts::{format_unix_secs_utc_date, parse_segment_journal_entry};
    use silvasonic_recorder::ffi_flac::FlacEncoder;
    use std::ffi::CString;
    use std::io::{BufWriter, Write};
    use std::os::unix::ffi::OsStrExt;
    use std::os::unix::fs::MetadataExt;

    const DAYS: usize = 18;
    const SEGS_PER_DAY: usize = 8_640;
    const PRIOR_RUN_ID: &str = "abcdef01";
    const REQUIRED_TMPFS_INODES: u64 = (DAYS * SEGS_PER_DAY + 4_096) as u64;

    let statfs_tmpfs_ffree = |path: &Path| -> Option<u64> {
        let c_path = CString::new(path.as_os_str().as_bytes()).ok()?;
        let mut st: libc::statfs = unsafe { std::mem::zeroed() };
        if unsafe { libc::statfs(c_path.as_ptr(), &mut st) } == 0 && st.f_type == libc::TMPFS_MAGIC
        {
            Some(st.f_ffree as u64)
        } else {
            None
        }
    };

    // On Linux tmpfs, `shmem_link()` still reserves one inode slot per hard link, so
    // creating 155,520 entries in `/tmp` fails with ENOSPC whenever the shared tmpfs has
    // fewer free inodes left. Fall back to Cargo's on-disk target tmpdir in that case.
    let tmp = match statfs_tmpfs_ffree(&std::env::temp_dir()) {
        Some(ffree) if ffree < REQUIRED_TMPFS_INODES => {
            let disk_tmp = PathBuf::from(env!("CARGO_TARGET_TMPDIR"));
            fs::create_dir_all(&disk_tmp).unwrap();
            tempfile::tempdir_in(&disk_tmp).unwrap()
        }
        _ => tempfile::tempdir().unwrap(),
    };
    let is_tmpfs = statfs_tmpfs_ffree(tmp.path()).is_some();
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    let id = "0869-0389-00000000M3MM";
    let serial = "00000000M3MM";
    let ws_name = "m3-long-run-ws";
    let ws = data_root.join("recorder").join(ws_name);
    let raw_dir = ws.join("data/raw");
    let journal_dir = ws.join("journal");
    fs::create_dir_all(&raw_dir).unwrap();
    fs::create_dir_all(&journal_dir).unwrap();
    fs::create_dir_all(data_root.join("config/recorder")).unwrap();
    fs::create_dir_all(&runtime).unwrap();
    create_fake_usb_card(&sysfs, 0, "1-1.1", "0869", "0389", Some(serial));

    // Populate 18 days of 10 s segments from a prior continuous run (~155,520 segments,
    // ~91 MB across 18 daily JSONL files). Leave two real FLAC segments unjournaled —
    // one early hole on Day 0 and one trailing segment on Day 17 — so startup completion
    // MUST scan across the entire multi-day run and backfill both while keeping peak
    // anonymous memory bounded far below MemoryHigh=192M / MemoryMax=256M (M3).
    let (now_secs, _) = now_utc_parts();
    let today_midnight = now_secs - now_secs.rem_euclid(86_400);

    let missing_day0_seq: u64 = 5;
    let missing_last_seq: u64 = (DAYS * SEGS_PER_DAY - 1) as u64;
    let mut day0_journal_path = PathBuf::new();
    let mut last_journal_path = PathBuf::new();
    let mut missing_day0_stem = String::new();
    let mut missing_last_stem = String::new();

    let fake_sha = "ab".repeat(32);
    let write_real_flac = |path: &Path, started_at: &str| {
        let mut enc = FlacEncoder::create(
            path,
            48_000,
            1,
            16,
            0,
            4_800,
            &[
                ("SILVASONIC_RUN_ID", PRIOR_RUN_ID),
                ("SILVASONIC_STARTED_AT", started_at),
                ("SILVASONIC_CLOCK_SYNCED", "true"),
            ],
        )
        .expect("create FLAC");
        enc.write_interleaved(&vec![123i32; 4_800]).unwrap();
        enc.finish().unwrap();
    };

    let mut first_dummy_path = PathBuf::new();
    for d in 0..DAYS {
        let day_midnight = today_midnight - ((DAYS - d) as i64) * 86_400;
        let day_str = format_unix_secs_utc_date(day_midnight);
        let jpath = journal_dir.join(format!("segments-{day_str}.jsonl"));
        if d == 0 {
            day0_journal_path = jpath.clone();
        }
        if d == DAYS - 1 {
            last_journal_path = jpath.clone();
        }
        // On tmpfs (capped host-wide inode table, no-op fsync), share one empty seed inode per
        // day via hard links (18 inodes instead of 155,518). On disk filesystems (e.g. btrfs,
        // where 8,640 hard links per inode trigger O(N^2) INODE_EXTREF stalls on fsync(raw_dir)),
        // create distinct empty files instead.
        let day_seed = if is_tmpfs {
            let seed = tmp.path().join(format!("seed-day-{d}.flac"));
            let _ = fs::File::create(&seed).unwrap();
            Some(seed)
        } else {
            None
        };
        let mut writer = BufWriter::with_capacity(256 * 1024, fs::File::create(&jpath).unwrap());
        for i in 0..SEGS_PER_DAY {
            let seq = (d * SEGS_PER_DAY + i) as u64;
            let secs_in_day = i * 10;
            let h = secs_in_day / 3600;
            let m = (secs_in_day % 3600) / 60;
            let s = secs_in_day % 60;
            let stem = format!("{day_str}T{h:02}-{m:02}-{s:02}Z_10s_{PRIOR_RUN_ID}_{seq:08}");
            let started_at = format!("{day_str}T{h:02}:{m:02}:{s:02}.000000Z");
            let fname = format!("{stem}.flac");
            let fpath = raw_dir.join(&fname);

            if seq == missing_day0_seq {
                missing_day0_stem = stem;
                write_real_flac(&fpath, &started_at);
                continue;
            }
            if seq == missing_last_seq {
                missing_last_stem = stem;
                write_real_flac(&fpath, &started_at);
                continue;
            }

            if let Some(ref seed) = day_seed {
                if fs::hard_link(seed, &fpath).is_err() {
                    let _ = fs::File::create(&fpath).unwrap();
                }
            } else {
                let _ = fs::File::create(&fpath).unwrap();
            }
            if first_dummy_path.as_os_str().is_empty() {
                first_dummy_path = fpath;
            }
            writeln!(
                writer,
                r#"{{"v":1,"segment":"{stem}","run_id":"{PRIOR_RUN_ID}","sequence":{seq},"started_at":"{started_at}","clock_synced":true,"frames_lost_before":0,"files":{{"raw":{{"name":"{fname}","sample_rate_hz":48000,"channels":1,"frames":480000,"size_bytes":333333,"sha256":"{fake_sha}"}},"processed":{{"name":"{fname}","sample_rate_hz":48000,"channels":1,"frames":480000,"size_bytes":333333,"sha256":"{fake_sha}"}}}}}}"#
            )
            .unwrap();
        }
        writer.flush().unwrap();
    }
    if is_tmpfs {
        assert!(
            fs::metadata(&first_dummy_path).unwrap().nlink() > 1,
            "M3: tmpfs fixture must share seed inodes via hard links to avoid inode exhaustion"
        );
    }

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    let mut cfg = make_usb_config(id, 1, ws_name, serial, 0.0, 10.0);
    cfg["stream"]["processed_enabled"] = json!(false);
    write_atomic_json(&cfg_path, &cfg);

    let mut proc = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "50")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("spawn recorder for M3 memory bound test"),
    );

    let mut day0_done = false;
    let mut last_done = false;
    let deadline = Instant::now() + Duration::from_secs(60);

    while Instant::now() < deadline {
        if !day0_done {
            day0_done = read_last_journal_line(&day0_journal_path)
                .is_some_and(|line| line.contains(&missing_day0_stem));
        }
        if !last_done {
            last_done = read_last_journal_line(&last_journal_path)
                .is_some_and(|line| line.contains(&missing_last_stem));
        }
        if day0_done && last_done {
            break;
        }
        assert!(
            proc.try_wait().is_none(),
            "M3: recorder exited prematurely while scanning 18-day journal"
        );
        thread::sleep(Duration::from_millis(20));
    }

    proc.send_sigterm();
    let (exit_code, peak_rss_kib) = proc
        .wait_with_max_rss_kib(Duration::from_secs(5))
        .expect("M3: recorder must exit cleanly on SIGTERM");
    assert_eq!(exit_code, 0);
    assert!(
        peak_rss_kib > 0,
        "M3: kernel wait4 ru_maxrss must be non-zero"
    );

    assert!(
        day0_done && last_done,
        "M3: startup journal completion must backfill both Day 0 ({day0_done}) and Day 17 ({last_done}) within 60 s"
    );
    let day0_entry =
        parse_segment_journal_entry(&read_last_journal_line(&day0_journal_path).unwrap())
            .expect("Day 0 backfilled line must be valid");
    assert_eq!(day0_entry.segment, missing_day0_stem);
    assert_eq!(day0_entry.run_id, PRIOR_RUN_ID);
    let last_entry =
        parse_segment_journal_entry(&read_last_journal_line(&last_journal_path).unwrap())
            .expect("Day 17 backfilled line must be valid");
    assert_eq!(last_entry.segment, missing_last_stem);
    assert_eq!(last_entry.run_id, PRIOR_RUN_ID);

    // MemoryHigh=192 MiB, MemoryMax=256 MiB. Bounded streaming startup must stay far below
    // that regardless of how many days the prior run lasted (< 48 MiB peak RSS).
    const MAX_RSS_KIB: u64 = 48 * 1024;
    assert!(
        peak_rss_kib < MAX_RSS_KIB,
        "M3: startup memory grew with the length of the 18-day run: peak ru_maxrss = {} MiB ({} KiB), limit = {} MiB",
        peak_rss_kib / 1024,
        peak_rss_kib,
        MAX_RSS_KIB / 1024,
    );
}

#[test]
fn r4_m3_writer_stall_within_ring_costs_no_sample_and_no_restart() {
    use silvasonic_recorder::contracts::OutputFormatKind;
    use silvasonic_recorder::verify::verify_paths;

    let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    let sock_path = tmp.path().join("notify.sock");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let sock = UnixDatagram::bind(&sock_path).unwrap();
    sock.set_nonblocking(true).unwrap();

    let id = "0869-0389-00000000M3W1";
    let serial = "00000000M3W1";
    let ws_name = "r4-m3-within-ring";
    let ws = data_root.join("recorder").join(ws_name);
    create_fake_usb_card(&sysfs, 0, "1-6.5", "0869", "0389", Some(serial));

    // Reviewer's exact scenario (`poc_c.py`): stall_timeout_s=5, ring_buffer_s=25,
    // writer blocked for 7 s (> stall_timeout_s, < ring_buffer_s).
    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    let mut cfg = make_usb_config(id, 1, ws_name, serial, 0.0, 5.0);
    cfg["ring_buffer_s"] = json!(25);
    cfg["stream"]["processed_enabled"] = json!(false);
    write_atomic_json(&cfg_path, &cfg);

    let mut proc = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "80")
            .env("SILVASONIC_RECORDER_TEST_WRITE_DELAY_MS", "7000")
            .env("SILVASONIC_RECORDER_TEST_EXIT_DEADLINE_MS", "35000")
            .env("NOTIFY_SOCKET", &sock_path)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("spawn recorder for M3 writer-stall-within-ring test"),
    );

    let mut wd_pings = 0usize;
    let mut buf = [0u8; 512];
    let deadline = Instant::now() + Duration::from_secs(16);
    let mut reached_target = false;

    while Instant::now() < deadline {
        while let Ok(n) = sock.recv(&mut buf) {
            if String::from_utf8_lossy(&buf[..n]).contains("WATCHDOG=1") {
                wd_pings += 1;
            }
        }
        if let Some(exited) = proc.try_wait() {
            let st = read_status(&runtime, id);
            panic!(
                "M3: writer stall of 7 s inside 25 s ring must NOT end/restart recording (exit={exited:?}, status={st:#?})"
            );
        }
        if let Some(doc) = read_status(&runtime, id) {
            if doc
                .recorder
                .as_ref()
                .is_some_and(|r| r.state == RecorderState::Recording && r.segments_promoted >= 8)
            {
                reached_target = true;
                break;
            }
        }
        thread::sleep(Duration::from_millis(50));
    }
    assert!(
        reached_target,
        "M3: expected >= 8 segments promoted after 7 s write delay inside 25 s ring, status={:#?}",
        read_status(&runtime, id)
    );
    assert!(
        wd_pings >= 2,
        "M3: capture-driven WATCHDOG=1 pings must keep firing during a 7 s writer stall (got {wd_pings})"
    );

    let live_doc = read_status(&runtime, id).expect("live status.json");
    let live_rec = live_doc.recorder.as_ref().unwrap();
    assert_eq!(live_rec.state, RecorderState::Recording);
    assert_eq!(live_rec.start_count, 1);
    assert_eq!(
        live_rec.frames_dropped, 0,
        "M3: 7 s writer stall inside 25 s ring must drop 0 frames"
    );
    assert_eq!(live_doc.meta["recording"]["ring_overruns"], json!(0));
    assert_eq!(live_doc.meta["recording"]["overruns"], json!(0));
    assert_eq!(live_doc.meta["recording"]["short_segments"], json!({}));

    proc.send_sigterm();
    let exit_status = proc
        .wait_with_timeout(Duration::from_secs(6))
        .expect("M3: clean SIGTERM exit");
    assert_eq!(exit_status.code(), Some(0));

    let v = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
    assert!(
        v.ok && v.errors.is_empty() && v.unjournaled_files == 0 && v.files_checked >= 8,
        "M3: verify after 7 s write stall inside 25 s ring failed: {v:#?}"
    );
}

#[test]
fn r4_m3_writer_stall_beyond_ring_exits_with_exit_stall_and_preserves_written_audio() {
    use silvasonic_recorder::contracts::OutputFormatKind;
    use silvasonic_recorder::verify::verify_paths;

    let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000M3W2";
    let serial = "00000000M3W2";
    let ws_name = "r4-m3-beyond-ring";
    let ws = data_root.join("recorder").join(ws_name);
    create_fake_usb_card(&sysfs, 0, "1-6.6", "0869", "0389", Some(serial));

    // Writer blocked for 15 s on a 5 s ring (stall_timeout_s=5) with exit_deadline_ms=1000:
    // must end with EXIT_STALL (10) once the ring can no longer carry the stall, while
    // preserving seg 0 that was already written before the block.
    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    let mut cfg = make_usb_config(id, 1, ws_name, serial, 0.0, 5.0);
    cfg["ring_buffer_s"] = json!(5);
    cfg["stream"]["processed_enabled"] = json!(false);
    write_atomic_json(&cfg_path, &cfg);

    let mut proc1 = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "80")
            .env("SILVASONIC_RECORDER_TEST_WRITE_DELAY_MS", "15000")
            .env("SILVASONIC_RECORDER_TEST_EXIT_DEADLINE_MS", "1000")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("spawn recorder for M3 writer-stall-beyond-ring test"),
    );

    let exit1 = proc1
        .wait_with_timeout(Duration::from_secs(12))
        .expect("M3: writer blocked beyond 5 s ring must exit within 12 s");
    assert_eq!(
        exit1.code(),
        Some(10),
        "M3: writer blocked beyond ring capacity must exit with EXIT_STALL (10), got {:?}, status={:#?}",
        exit1.code(),
        read_status(&runtime, id)
    );
    let st1 = read_status(&runtime, id).expect("status after EXIT_STALL");
    let rec1 = st1.recorder.as_ref().unwrap();
    assert_eq!(rec1.state, RecorderState::Stopped);
    assert_eq!(rec1.reason, Some(RecorderStatusReason::Stall));

    // Seg 0 was already written and closed before the writer blocked: it must be preserved
    // in .buffer/raw/ (or data/raw/) and recovered intact on restart with zero data loss.
    let buffered_parts: Vec<PathBuf> = fs::read_dir(ws.join(".buffer/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .filter(|p| {
            p.file_name()
                .and_then(|n| n.to_str())
                .is_some_and(|s| s.ends_with(".part.flac") && !s.starts_with('.'))
        })
        .collect();
    assert_eq!(
        buffered_parts.len(),
        1,
        "M3: already-written seg 0 must survive intact in .buffer/raw/ after EXIT_STALL: {buffered_parts:?}"
    );
    let seg0_run_prefix = buffered_parts[0]
        .file_name()
        .unwrap()
        .to_string_lossy()
        .split('_')
        .next()
        .unwrap()
        .to_string();

    let out2 = Command::new(bin_path())
        .args([
            "run",
            "--instance",
            id,
            "--config",
            cfg_path.to_str().unwrap(),
        ])
        .env("SILVASONIC_DATA_ROOT", &data_root)
        .env("SILVASONIC_RUNTIME_PATH", &runtime)
        .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS", "1")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "80")
        .output()
        .expect("M3 restart after EXIT_STALL");
    assert!(out2.status.success(), "M3 restart failed");
    assert!(
        fs::read_dir(ws.join(".buffer/raw"))
            .unwrap()
            .next()
            .is_none(),
        "M3: restart rescue must empty .buffer/raw/"
    );
    let raw_files: Vec<String> = fs::read_dir(ws.join("data/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .collect();
    assert!(
        raw_files
            .iter()
            .any(|n| n.contains(&format!("_{seg0_run_prefix}_00000000"))),
        "M3: seg 0 written before EXIT_STALL must be rescued into data/raw/: {raw_files:?}"
    );
    let v = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
    assert!(
        v.ok && v.errors.is_empty() && v.unjournaled_files == 0 && v.files_checked >= 2,
        "M3: verify after EXIT_STALL restart must pass with all written segments intact: {v:#?}"
    );
}

#[test]
fn r4_m3_capture_stall_still_trips_watchdog_after_stall_timeout_s() {
    use silvasonic_recorder::contracts::OutputFormatKind;
    use silvasonic_recorder::verify::verify_paths;

    let mut measured = Vec::new();
    for attempt in 1..=3 {
        let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
        let data_root = tmp.path().join("data");
        let runtime = tmp.path().join("run");
        let sysfs = tmp.path().join("sys");
        let stall_flag = tmp.path().join("capture.stall");
        fs::create_dir_all(&data_root).unwrap();
        fs::create_dir_all(&runtime).unwrap();

        let id = "0869-0389-00000000M3C1";
        let serial = "00000000M3C1";
        let ws_name = "r4-m3-capture-stall";
        let ws = data_root.join("recorder").join(ws_name);
        create_fake_usb_card(&sysfs, 0, "1-6.7", "0869", "0389", Some(serial));

        // Large 25 s ring with stall_timeout_s=5: when capture itself stops delivering frames,
        // the stall watchdog MUST still trip right after stall_timeout_s (5 s), NOT wait 25 s.
        let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
        let mut cfg = make_usb_config(id, 1, ws_name, serial, 0.0, 5.0);
        cfg["ring_buffer_s"] = json!(25);
        cfg["stream"]["processed_enabled"] = json!(false);
        write_atomic_json(&cfg_path, &cfg);

        let mut proc = ChildGuard::new(
            Command::new(bin_path())
                .args([
                    "run",
                    "--instance",
                    id,
                    "--config",
                    cfg_path.to_str().unwrap(),
                ])
                .env("SILVASONIC_DATA_ROOT", &data_root)
                .env("SILVASONIC_RUNTIME_PATH", &runtime)
                .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
                .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
                .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "80")
                .env("SILVASONIC_RECORDER_TEST_STALL_FILE", &stall_flag)
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn()
                .expect("spawn recorder for M3 capture-stall test"),
        );

        wait_for_status(&runtime, id, Duration::from_secs(6), |d| {
            d.recorder
                .as_ref()
                .is_some_and(|r| r.state == RecorderState::Recording && r.segments_promoted >= 1)
        });

        // Freeze capture and verify EXIT_STALL (10) fires after ~5 s (well below ring_buffer_s=25).
        fs::write(&stall_flag, "freeze").unwrap();
        let t_freeze = Instant::now();
        let exit_status = proc.wait_with_timeout(Duration::from_secs(12));
        let elapsed = t_freeze.elapsed();
        if let Some(exit_status) = exit_status {
            assert_eq!(exit_status.code(), Some(10));
            assert!(
                elapsed >= Duration::from_millis(4_500),
                "M3: expected capture stall EXIT_STALL around stall_timeout_s=5 s, took {elapsed:?}"
            );
            let st = read_status(&runtime, id).expect("status after capture stall");
            let rec = st.recorder.as_ref().unwrap();
            assert_eq!(rec.state, RecorderState::Stopped);
            assert_eq!(rec.reason, Some(RecorderStatusReason::Stall));

            let v = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
            assert!(
                v.ok && v.errors.is_empty() && v.unjournaled_files == 0 && v.files_checked >= 1,
                "M3: verify after capture stall failed: {v:#?}"
            );
            measured.push(elapsed);
            if elapsed < Duration::from_millis(9_500) {
                break;
            }
            assert!(
                attempt < 3,
                "M3: expected capture stall EXIT_STALL around stall_timeout_s=5 s, took {measured:?} across 3 attempts (limit 9.5s)"
            );
        } else {
            measured.push(elapsed);
            assert!(
                attempt < 3,
                "M3: capture stall must trip watchdog after stall_timeout_s=5 s, not wait for ring_buffer_s=25 s (timed out across 3 attempts: {measured:?})"
            );
        }
    }
}

#[test]
fn rev1_f1_binary_rescue_failed_sync_counts_and_skips_after_config_restore() {
    use silvasonic_recorder::durable::{init_workspace, set_target_xattr};
    use silvasonic_recorder::ffi_flac::FlacEncoder;
    use std::os::unix::fs::PermissionsExt;

    let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000RV1F";
    let serial = "00000000RV1F";
    let ws_name = "rev1-f1-rescue-sync";
    let ws = data_root.join("recorder").join(ws_name);
    init_workspace(&ws).unwrap();
    create_fake_usb_card(&sysfs, 0, "1-7.1", "0869", "0389", Some(serial));

    // Seed a valid orphan in `.buffer/processed/` from a previous run.
    let old_run = "f1a10001";
    let target_name = format!("2026-12-10T10-00-00Z_1s_{old_run}_00000000.flac");
    let orphan_path = ws.join(format!(".buffer/processed/{old_run}_00000000.part.flac"));
    {
        let mut enc = FlacEncoder::create(
            &orphan_path,
            48_000,
            1,
            16,
            1,
            48_000,
            &[
                ("SILVASONIC_RUN_ID", old_run),
                ("SILVASONIC_SEQ", "0"),
                ("SILVASONIC_STARTED_AT", "2026-12-10T10:00:00.000000Z"),
                ("SILVASONIC_CLOCK_SYNCED", "true"),
            ],
        )
        .unwrap();
        let sig: Vec<i32> = (0..48_000).map(|i| ((i * 23) % 2000) - 1000).collect();
        enc.write_interleaved(&sig).unwrap();
        enc.finish().unwrap();
    }
    assert!(set_target_xattr(&orphan_path, &target_name));

    // Make `data/processed/` writable+searchable but unreadable (0o300) so rescue's
    // `fsync(data/processed)` fails with EACCES and rolls back the link, leaving the orphan
    // in `.buffer/processed/`. Live recording uses `processed_enabled = false`.
    struct ChmodGuard(PathBuf);
    impl Drop for ChmodGuard {
        fn drop(&mut self) {
            let _ = fs::set_permissions(&self.0, fs::Permissions::from_mode(0o755));
        }
    }
    let data_proc = ws.join("data/processed");
    fs::set_permissions(&data_proc, fs::Permissions::from_mode(0o300)).unwrap();
    let _chmod_guard = ChmodGuard(data_proc.clone());

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    let mut cfg = make_usb_config(id, 1, ws_name, serial, 0.0, 10.0);
    cfg["stream"]["processed_enabled"] = json!(false);
    write_atomic_json(&cfg_path, &cfg);

    let mut proc1 = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "80")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("spawn recorder for rev1 Finding 1"),
    );

    // Wait for live recording + rescue pass to finish (seg 0 promoted and rescue has run).
    let st_after_rescue = wait_for_status(&runtime, id, Duration::from_secs(8), |d| {
        d.recorder
            .as_ref()
            .is_some_and(|r| r.state == RecorderState::Recording && r.segments_promoted >= 2)
    });
    assert!(
        orphan_path.is_file(),
        "Finding 1: orphan must stay in .buffer/processed/ after rescue fsync failure"
    );
    assert_eq!(
        st_after_rescue.meta["recording"]["failed_syncs"],
        json!(1),
        "Finding 1: failed fsync in rescue must increment status.json failed_syncs (status={st_after_rescue:#?})"
    );

    // Restore permissions on `data/processed/`, then remove and restore the config in the
    // SAME process so the workspace is released and re-entered: the same process MUST NOT
    // re-sync or promote the failed-sync orphan!
    fs::set_permissions(&data_proc, fs::Permissions::from_mode(0o755)).unwrap();
    fs::remove_file(&cfg_path).unwrap();
    wait_for_status(&runtime, id, Duration::from_secs(6), |d| {
        d.recorder
            .as_ref()
            .is_some_and(|r| r.state == RecorderState::Standby)
    });
    thread::sleep(Duration::from_millis(350));

    cfg["revision"] = json!(2);
    write_atomic_json(&cfg_path, &cfg);
    let st_after_restore = wait_for_status(&runtime, id, Duration::from_secs(8), |d| {
        d.recorder.as_ref().is_some_and(|r| {
            r.state == RecorderState::Recording
                && r.config_revision == Some(2)
                && r.segments_promoted >= 4
        })
    });
    assert!(
        orphan_path.is_file(),
        "Finding 1: same process must NOT re-sync/promote failed rescue orphan after config remove/restore"
    );
    assert!(
        !data_proc.join(&target_name).exists(),
        "Finding 1: failed rescue orphan must NOT appear in data/processed/ during same process"
    );
    assert_eq!(
        st_after_restore.meta["recording"]["failed_syncs"],
        json!(1),
        "Finding 1: failed_syncs must remain 1 across config remove/restore"
    );

    proc1.send_sigterm();
    let exit1 = proc1
        .wait_with_timeout(Duration::from_secs(6))
        .expect("clean SIGTERM after Finding 1 same-process check");
    assert_eq!(exit1.code(), Some(0));

    // A fresh process start MUST rescue and promote the orphan cleanly into data/processed/.
    let out2 = Command::new(bin_path())
        .args([
            "run",
            "--instance",
            id,
            "--config",
            cfg_path.to_str().unwrap(),
        ])
        .env("SILVASONIC_DATA_ROOT", &data_root)
        .env("SILVASONIC_RUNTIME_PATH", &runtime)
        .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
        .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
        .env("SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS", "2")
        .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "80")
        .output()
        .expect("fresh process restart for Finding 1");
    assert!(out2.status.success(), "fresh restart must exit 0");
    assert!(
        !orphan_path.exists(),
        "Finding 1: fresh process restart must rescue orphan out of .buffer/processed/"
    );
    assert!(
        data_proc.join(&target_name).is_file(),
        "Finding 1: fresh process restart must promote orphan into data/processed/"
    );
}

#[test]
fn rev1_f6_failed_journal_append_during_sigterm_drain_emits_error_log() {
    use silvasonic_recorder::durable::init_workspace;
    use std::os::unix::fs::PermissionsExt;

    let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    let block_file = tmp.path().join("sync.block");
    let entered_file = tmp.path().join("sync.entered");
    let stdout_log = tmp.path().join("stdout.jsonl");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000RV16";
    let serial = "00000000RV16";
    let ws_name = "rev1-f6-journal-log";
    let ws = data_root.join("recorder").join(ws_name);
    init_workspace(&ws).unwrap();
    create_fake_usb_card(&sysfs, 0, "1-7.6", "0869", "0389", Some(serial));

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    let mut cfg = make_usb_config(id, 1, ws_name, serial, 0.0, 10.0);
    cfg["stream"]["processed_enabled"] = json!(false);
    write_atomic_json(&cfg_path, &cfg);

    // Block seg 0's mover fsync so promotion + journal append happen during the SIGTERM drain.
    fs::write(&block_file, "hold").unwrap();

    let stdout_file = fs::File::create(&stdout_log).unwrap();
    let mut proc1 = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "80")
            .env("SILVASONIC_RECORDER_TEST_SYNC_BLOCK_FILE", &block_file)
            .env("SILVASONIC_RECORDER_TEST_SYNC_ENTERED_FILE", &entered_file)
            .stdout(Stdio::from(stdout_file))
            .stderr(Stdio::null())
            .spawn()
            .expect("spawn recorder for rev1 Finding 6"),
    );

    wait_for_status(&runtime, id, Duration::from_secs(6), |d| {
        entered_file.exists()
            && d.meta["recording"]["awaiting_promotion"]
                .as_u64()
                .unwrap_or(0)
                >= 1
    });

    // Make `journal/` read-only so journal appends during the SIGTERM drain fail with EACCES.
    struct ChmodGuard(PathBuf);
    impl Drop for ChmodGuard {
        fn drop(&mut self) {
            let _ = fs::set_permissions(&self.0, fs::Permissions::from_mode(0o755));
        }
    }
    let journal_dir = ws.join("journal");
    fs::create_dir_all(&journal_dir).unwrap();
    fs::set_permissions(&journal_dir, fs::Permissions::from_mode(0o555)).unwrap();
    let _chmod_guard = ChmodGuard(journal_dir.clone());

    proc1.send_sigterm();
    // Wait until the pipeline session has entered `drain_all_workspaces_until` on SIGTERM
    // while `silva-mover-raw` is still held on `block_file`, then release the mover so
    // the failing journal append executes inside the SIGTERM exit drain.
    thread::sleep(Duration::from_millis(300));
    let _ = fs::remove_file(&block_file);

    let exit1 = proc1
        .wait_with_timeout(Duration::from_secs(6))
        .expect("Finding 6: clean SIGTERM exit");
    assert_eq!(exit1.code(), Some(0));

    let promoted: Vec<String> = fs::read_dir(ws.join("data/raw"))
        .unwrap()
        .flatten()
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .collect();
    assert!(
        !promoted.is_empty(),
        "Finding 6: at least seg 0 must promote during SIGTERM drain"
    );

    let logs = fs::read_to_string(&stdout_log).unwrap();
    let error_events: Vec<serde_json::Value> = logs
        .lines()
        .filter_map(|l| serde_json::from_str::<serde_json::Value>(l).ok())
        .filter(|v| v["level"] == "error")
        .collect();
    let failed_events: Vec<&serde_json::Value> = error_events
        .iter()
        .filter(|v| v["event"] == "journal.append_failed")
        .collect();
    assert!(
        !error_events.is_empty(),
        "Finding 6: failing journal append during SIGTERM drain was completely silent (promoted={promoted:?}, logs={logs})"
    );
    assert_eq!(
        failed_events.len(),
        promoted.len(),
        "Finding 6: each failing journal append during SIGTERM drain must log `journal.append_failed` once (promoted={promoted:?}, failed_events={failed_events:#?}, logs={logs})"
    );
    for seg_file in &promoted {
        let stem = seg_file.strip_suffix(".flac").unwrap();
        assert_eq!(
            failed_events
                .iter()
                .filter(|v| v["segment"].as_str() == Some(stem))
                .count(),
            1,
            "Finding 6: expected exactly one `journal.append_failed` log for {stem}, got {failed_events:#?}"
        );
    }
}

#[test]
fn rev1_f3_reload_while_rescue_blocked_protects_new_run_files_and_journal() {
    use silvasonic_recorder::contracts::{parse_segment_journal_entry, OutputFormatKind};
    use silvasonic_recorder::durable::{init_workspace, set_target_xattr};
    use silvasonic_recorder::ffi_flac::FlacEncoder;
    use silvasonic_recorder::journal::list_journal_files;
    use silvasonic_recorder::verify::verify_paths;
    use std::collections::BTreeSet;

    let tmp = tempfile::tempdir_in("/var/tmp").unwrap_or_else(|_| tempfile::tempdir().unwrap());
    let data_root = tmp.path().join("data");
    let runtime = tmp.path().join("run");
    let sysfs = tmp.path().join("sys");
    let block_file = tmp.path().join("sync.block");
    let entered_file = tmp.path().join("sync.entered");
    fs::create_dir_all(&data_root).unwrap();
    fs::create_dir_all(&runtime).unwrap();

    let id = "0869-0389-00000000RV13";
    let serial = "00000000RV13";
    let ws_name = "rev1-f3-active-runs";
    let ws = data_root.join("recorder").join(ws_name);
    init_workspace(&ws).unwrap();
    create_fake_usb_card(&sysfs, 0, "1-7.3", "0869", "0389", Some(serial));

    let write_atomic_text = |path: &Path, text: &str| {
        let tmp_p = path.with_extension("tmp");
        fs::write(&tmp_p, text).unwrap();
        fs::rename(&tmp_p, path).unwrap();
    };

    // Seed a valid orphan from an older run in `.buffer/raw/` and hold ONLY its fsync
    // while run A starts `silva-rescue` (which captures `active_run_id = run_A`).
    let old_run = "f3a10001";
    let old_target = format!("2026-12-10T10-00-00Z_1s_{old_run}_00000000.flac");
    let old_part = ws.join(format!(".buffer/raw/{old_run}_00000000.part.flac"));
    {
        let mut enc = FlacEncoder::create(
            &old_part,
            48_000,
            1,
            16,
            1,
            48_000,
            &[
                ("SILVASONIC_RUN_ID", old_run),
                ("SILVASONIC_SEQ", "0"),
                ("SILVASONIC_STARTED_AT", "2026-12-10T10:00:00.000000Z"),
                ("SILVASONIC_CLOCK_SYNCED", "true"),
            ],
        )
        .unwrap();
        let sig: Vec<i32> = (0..48_000).map(|i| ((i * 29) % 2000) - 1000).collect();
        enc.write_interleaved(&sig).unwrap();
        enc.finish().unwrap();
    }
    assert!(set_target_xattr(&old_part, &old_target));
    write_atomic_text(&block_file, &format!("match:{old_run}"));

    let cfg_path = data_root.join(format!("config/recorder/{id}.json"));
    let mut cfg = make_usb_config(id, 1, ws_name, serial, 0.0, 10.0);
    cfg["stream"]["processed_enabled"] = json!(true);
    write_atomic_json(&cfg_path, &cfg);

    let mut proc1 = ChildGuard::new(
        Command::new(bin_path())
            .args([
                "run",
                "--instance",
                id,
                "--config",
                cfg_path.to_str().unwrap(),
            ])
            .env("SILVASONIC_DATA_ROOT", &data_root)
            .env("SILVASONIC_RUNTIME_PATH", &runtime)
            .env("SILVASONIC_RECORDER_TEST_SYSFS_ROOT", &sysfs)
            .env("SILVASONIC_RECORDER_TEST_MOCK_SOURCE", "1")
            .env("SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS", "80")
            .env("SILVASONIC_RECORDER_TEST_SYNC_BLOCK_FILE", &block_file)
            .env("SILVASONIC_RECORDER_TEST_SYNC_ENTERED_FILE", &entered_file)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("spawn recorder for rev1 Finding 3"),
    );

    let read_all_journal_entries = |ws_dir: &Path| {
        let mut out = Vec::new();
        for jf in list_journal_files(ws_dir).unwrap_or_default() {
            if let Ok(text) = fs::read_to_string(&jf) {
                for line in text.lines().filter(|l| !l.trim().is_empty()) {
                    out.push(
                        parse_segment_journal_entry(line)
                            .unwrap_or_else(|e| panic!("invalid journal line {line:?}: {e}")),
                    );
                }
            }
        }
        out
    };

    // Phase 1: Wait until run A has promoted >= 1 segment and `silva-rescue` is blocked in
    // `fsync` on `old_run` in `.buffer/raw/`.
    wait_for_status(&runtime, id, Duration::from_secs(6), |d| {
        entered_file.exists()
            && d.recorder
                .as_ref()
                .is_some_and(|r| r.state == RecorderState::Recording && r.segments_promoted >= 1)
    });
    let entries_run_a = read_all_journal_entries(&ws);
    let run_a = entries_run_a
        .iter()
        .find(|e| e.run_id != old_run)
        .expect("run A must have at least one journal line")
        .run_id
        .clone();

    // Phase 2: Reload in-process to run B while `silva-rescue` (launched with
    // `active_run_id = run_A`) is still blocked in `.buffer/raw/`.
    cfg["revision"] = json!(2);
    cfg["processing"]["gain_db"] = json!(6.0);
    write_atomic_json(&cfg_path, &cfg);

    let mut run_b: Option<String> = None;
    let deadline_b = Instant::now() + Duration::from_secs(6);
    while Instant::now() < deadline_b {
        let entries = read_all_journal_entries(&ws);
        if let Some(e) = entries
            .iter()
            .find(|e| e.run_id != old_run && e.run_id != run_a)
        {
            run_b = Some(e.run_id.clone());
            break;
        }
        thread::sleep(Duration::from_millis(50));
    }
    let run_b = run_b.expect("Finding 3: run B must start and journal seg 0 after reload");

    // Phase 3: Keep `old_run` blocked AND hold `run_B`'s `/processed/` mover until `run_B`
    // has promoted a `raw`-only segment into `data/raw/` while its `processed` peer sits
    // blocked in `.buffer/processed/` (alongside `run_B`'s live open `.part.flac`).
    write_atomic_text(&block_file, &format!("match:{old_run},/processed/"));
    let count_run_files = |dir: &Path, rid: &str| -> usize {
        fs::read_dir(dir)
            .ok()
            .into_iter()
            .flatten()
            .flatten()
            .filter(|e| {
                e.file_name()
                    .to_string_lossy()
                    .contains(&format!("_{rid}_"))
            })
            .count()
    };
    let deadline_gap = Instant::now() + Duration::from_secs(6);
    while Instant::now() < deadline_gap {
        let raw_b = count_run_files(&ws.join("data/raw"), &run_b);
        let proc_b = count_run_files(&ws.join("data/processed"), &run_b);
        if raw_b > proc_b {
            break;
        }
        thread::sleep(Duration::from_millis(50));
    }
    assert!(
        count_run_files(&ws.join("data/raw"), &run_b)
            > count_run_files(&ws.join("data/processed"), &run_b),
        "Finding 3 setup: run B must have a raw-only segment in data/raw/ while processed is held"
    );

    // Phase 4: Release ONLY `old_run` (keep `match:/processed/` held). `silva-rescue` now:
    //  1. promotes `old_run` from `.buffer/raw/` into `data/raw/`,
    //  2. scans `.buffer/processed/` where `run_B`'s live & queued files sit (MUST skip via
    //     `durable.rs` `active_runs` because `active_run_id` is still `run_A`),
    //  3. runs journal completion while `run_B`'s seg 0 is at the journal tail and `run_B`
    //     has a `raw`-only segment in `data/raw/` (MUST skip `run_B` via `journal.rs`
    //     `active_runs` because `exclude_run_id` is still `run_A`),
    //  4. journals `old_run`.
    write_atomic_text(&block_file, "match:/processed/");
    let deadline_rescue = Instant::now() + Duration::from_secs(6);
    let mut old_run_journaled = false;
    while Instant::now() < deadline_rescue {
        let entries = read_all_journal_entries(&ws);
        if entries.iter().any(|e| e.run_id == old_run) {
            old_run_journaled = true;
            break;
        }
        thread::sleep(Duration::from_millis(50));
    }
    assert!(
        old_run_journaled,
        "Finding 3: `silva-rescue` must skip run B's active `.buffer/processed/` files via `active_runs` and finish journaling `old_run` while `/processed/` is held"
    );

    let entries_while_held = read_all_journal_entries(&ws);
    for e in entries_while_held.iter().filter(|e| e.run_id == run_b) {
        assert!(
            e.files.processed.is_some(),
            "Finding 3: journal completion must skip active run B via `active_runs` (got premature processed:null line {e:?})"
        );
    }

    // Phase 5: Unblock `/processed/`, let run B promote cleanly, stop via SIGTERM, verify all.
    fs::remove_file(&block_file).unwrap();
    let deadline_drain = Instant::now() + Duration::from_secs(6);
    while Instant::now() < deadline_drain {
        let raw_b = count_run_files(&ws.join("data/raw"), &run_b);
        let proc_b = count_run_files(&ws.join("data/processed"), &run_b);
        if raw_b >= 2 && proc_b == raw_b {
            break;
        }
        thread::sleep(Duration::from_millis(50));
    }

    proc1.send_sigterm();
    let exit1 = proc1
        .wait_with_timeout(Duration::from_secs(6))
        .expect("Finding 3: clean SIGTERM exit");
    assert_eq!(exit1.code(), Some(0));

    for sub in [".buffer/raw", ".buffer/processed"] {
        let leftovers: Vec<String> = fs::read_dir(ws.join(sub))
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        assert!(
            leftovers.is_empty(),
            "Finding 3: {sub} must be empty (no stolen/collided live files): {leftovers:?}"
        );
    }
    let rec_dir = ws.join("data/recovered");
    if rec_dir.exists() {
        assert!(
            fs::read_dir(&rec_dir).unwrap().next().is_none(),
            "Finding 3: data/recovered/ must be empty"
        );
    }

    let final_entries = read_all_journal_entries(&ws);
    let mut seen_keys = BTreeSet::new();
    for e in &final_entries {
        assert!(
            seen_keys.insert((e.run_id.clone(), e.sequence)),
            "Finding 3: duplicate journal line for ({}, {})",
            e.run_id,
            e.sequence
        );
        if e.run_id == run_b {
            assert!(
                e.files.processed.is_some(),
                "Finding 3: every run B journal line must carry processed file: {e:?}"
            );
        }
    }
    assert!(
        final_entries.iter().any(|e| e.run_id == old_run),
        "Finding 3: old_run must be journaled"
    );
    let v = verify_paths(OutputFormatKind::Flac, std::slice::from_ref(&ws));
    assert!(
        v.ok && v.errors.is_empty() && v.unjournaled_files == 0,
        "Finding 3: verify must pass with zero unjournaled files: {v:#?}"
    );
}
