//! Native Recorder lifecycle state machine (N-1, N-2, N-4, N-5, N-8, A-1, A-2, A-3).
//!
//! Waits in standby for a valid configuration file and a present capture device,
//! records while both are present, re-initialises in-process on valid config changes,
//! keeps recording when a changed config is invalid, and exits with a classified exit
//! code only on signal or unrecoverable failure.

use crate::capture::{open_capture, CaptureError};
use crate::clock::{is_clock_synced, now_utc_parts};
use crate::config::{RecorderConfig, StationEnv, TestOverrides};
use crate::contracts::{
    is_valid_instance_id, parse_recorder_config, RecorderConfigDoc, RecorderStatusReason,
};
use crate::device::{resolve_device_selector, DeviceError};
use crate::durable::init_workspace;
use crate::exit_codes::{
    EXIT_CAPTURE_FAILED, EXIT_INTERNAL, EXIT_OK, EXIT_STALL, EXIT_USAGE_OR_INSTALL,
    EXIT_WRITE_FAILED,
};
use crate::health::{
    collect_proc_only_resources, sd_notify, sd_watchdog_ping_interval, ResourceCollector,
};
use crate::journal::{complete_last_run_journal_counted, JournalOpenCounts};
use crate::logging;
use crate::pipeline::{run_pipeline_session_with_opened, OnCaptureStarted, PipelineOutcome};
use crate::sha256::sha256_bytes;
use crate::stats::RecordingStats;
use crate::status::{
    bump_start_count, write_invocation_id, write_status_doc, ActiveConfigMeta, StatusTracker,
};
use crate::sync_check::{
    rescue_buffer_orphans_only, snapshot_pending_sync_markers,
    spawn_pending_sync_checker_with_delay, InstanceLock, WorkspaceLock,
};
use serde_json::json;
use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

const STANDBY_WATCHDOG_USEC: u64 = 60_000_000;

/// Arguments for `silvasonic-recorder run`.
#[derive(Debug, Clone)]
pub struct RunOptions {
    pub instance_id: String,
    pub config_path: PathBuf,
    pub station_env: StationEnv,
    pub test_opts: TestOverrides,
}

enum ConfigPoll {
    Absent,
    Rejected {
        error: String,
    },
    Valid {
        hash: String,
        doc: Box<RecorderConfigDoc>,
    },
}

enum SessionConfigAction {
    Removed,
    Reload {
        hash: String,
        doc: Box<RecorderConfigDoc>,
    },
}

fn poll_config_file(config_path: &Path, instance_id: &str) -> ConfigPoll {
    let raw = match fs::read_to_string(config_path) {
        Ok(content) => content,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return ConfigPoll::Absent,
        Err(e) => {
            return ConfigPoll::Rejected {
                error: format!("failed to read {}: {e}", config_path.display()),
            };
        }
    };
    let hash = sha256_bytes(raw.as_bytes());
    match parse_recorder_config(&raw, Some(instance_id)) {
        Ok(doc) => ConfigPoll::Valid {
            hash,
            doc: Box::new(doc),
        },
        Err(e) => ConfigPoll::Rejected {
            error: e.to_string(),
        },
    }
}

fn now_unix_f64() -> f64 {
    let (secs, micros) = now_utc_parts();
    (secs as f64) + (f64::from(micros) / 1_000_000.0)
}

fn flush_status(
    runtime_path: &Path,
    status: &StatusTracker,
    stats: &RecordingStats,
    resources: &Mutex<ResourceCollector>,
    refresh_pending_sync: bool,
) {
    if refresh_pending_sync && status.pending_sync_files() > 0 {
        if let Some(ws) = status.active_workspace() {
            status.sync_pending_sync_files_from_workspace(&ws);
        }
    }
    let res_val = match resources.try_lock() {
        Ok(mut rc) => rc.collect(),
        Err(_) => collect_proc_only_resources(),
    };
    let doc = status.build_status_doc(stats, res_val, now_unix_f64(), is_clock_synced(), None);
    if let Err(err) = write_status_doc(runtime_path, &doc) {
        logging::warning("status.write_failed", &[("error", json!(err))]);
    }
}

/// Write final terminal `stopped` status on exit without touching `resources.lock()`,
/// calling `statvfs` on the data disk, or scanning `.buffer/pending_sync/` (N-8, A-2).
fn flush_exit_status(runtime_path: &Path, status: &StatusTracker, stats: &RecordingStats) {
    let res_val = collect_proc_only_resources();
    let doc = status.build_status_doc(stats, res_val, now_unix_f64(), is_clock_synced(), None);
    if let Err(err) = write_status_doc(runtime_path, &doc) {
        logging::warning("status.write_failed", &[("error", json!(err))]);
    }
}

fn sleep_interruptible(dur: Duration, stop: &AtomicBool) {
    let deadline = Instant::now() + dur;
    while !stop.load(Ordering::Acquire) {
        let now = Instant::now();
        if now >= deadline {
            break;
        }
        let step = deadline
            .saturating_duration_since(now)
            .min(Duration::from_millis(50));
        thread::sleep(step);
    }
}

/// Join a helper thread with a strict upper bound so no exit path ever blocks unboundedly (A-2).
fn join_bounded(handle: thread::JoinHandle<()>, timeout: Duration) {
    let done = Arc::new((Mutex::new(false), Condvar::new()));
    let done_bg = Arc::clone(&done);
    let joiner = thread::spawn(move || {
        let _ = handle.join();
        let mut g = done_bg.0.lock().unwrap_or_else(|e| e.into_inner());
        *g = true;
        done_bg.1.notify_all();
    });
    let deadline = Instant::now() + timeout;
    let mut g = done.0.lock().unwrap_or_else(|e| e.into_inner());
    while !*g {
        let now = Instant::now();
        if now >= deadline {
            break;
        }
        let (guard, _) = done
            .1
            .wait_timeout(g, deadline.saturating_duration_since(now))
            .unwrap_or_else(|e| e.into_inner());
        g = guard;
    }
    if *g {
        drop(g);
        let _ = joiner.join();
    }
}

/// Run the full native Recorder lifecycle loop and return an exit code from `exit_codes`.
pub fn run_lifecycle(opts: RunOptions, global_stop: Arc<AtomicBool>) -> u8 {
    run_lifecycle_with_hooks(opts, global_stop, None, None)
}

/// Like [`run_lifecycle`], accepting an optional test-only presence-check callback override
/// (used to inject deterministic capture-thread panics for `EXIT_INTERNAL` testing).
pub fn run_lifecycle_with_presence_override(
    opts: RunOptions,
    global_stop: Arc<AtomicBool>,
    presence_override: Option<Arc<dyn Fn() -> bool + Send + Sync>>,
) -> u8 {
    run_lifecycle_with_hooks(opts, global_stop, presence_override, None)
}

/// Like [`run_lifecycle_with_presence_override`], also accepting an optional
/// [`JournalOpenCounts`] seam to count journal/audio opens and directory listings (D-1).
pub fn run_lifecycle_with_hooks(
    opts: RunOptions,
    global_stop: Arc<AtomicBool>,
    presence_override: Option<Arc<dyn Fn() -> bool + Send + Sync>>,
    journal_counts: Option<Arc<JournalOpenCounts>>,
) -> u8 {
    logging::init(opts.station_env.development_mode);

    if !is_valid_instance_id(&opts.instance_id) {
        eprintln!(
            "error: invalid --instance '{}': must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,127}}$",
            opts.instance_id
        );
        return EXIT_USAGE_OR_INSTALL;
    }

    // Acquire exclusive per-instance lock BEFORE bumping start_count or touching status.json
    // so a duplicate `run --instance <same-id>` never corrupts a live Recorder's runtime state.
    let _instance_lock =
        match InstanceLock::acquire(&opts.station_env.runtime_path, &opts.instance_id) {
            Ok(lock) => lock,
            Err(err) => {
                eprintln!("error: {err}");
                logging::error("instance.lock_failed", &[("error", json!(err))]);
                return EXIT_USAGE_OR_INSTALL;
            }
        };

    let start_count = match bump_start_count(&opts.station_env.runtime_path, &opts.instance_id) {
        Ok(c) => c,
        Err(err) => {
            eprintln!("error: {err}");
            logging::error("recorder.runtime_init_failed", &[("error", json!(err))]);
            return EXIT_USAGE_OR_INSTALL;
        }
    };
    if let Ok(inv_id) = std::env::var("INVOCATION_ID") {
        let _ = write_invocation_id(&opts.station_env.runtime_path, &opts.instance_id, &inv_id);
    }

    let status = StatusTracker::new(opts.instance_id.clone(), start_count);
    // N-10: startup_duration_s = 0.0 so stdout logs events/summaries, never per-segment lines.
    let stats = Arc::new(RecordingStats::new(0.0, 300.0));
    let resources = Arc::new(Mutex::new(ResourceCollector::new(
        opts.station_env.data_root.clone(),
    )));

    // Write initial standby status and announce READY=1 immediately (N-2, A-1).
    status.set_standby(RecorderStatusReason::NoConfig, None, None);
    flush_status(
        &opts.station_env.runtime_path,
        &status,
        &stats,
        &resources,
        false,
    );
    sd_notify("READY=1");
    sd_notify(&format!("WATCHDOG_USEC={STANDBY_WATCHDOG_USEC}"));

    logging::info(
        "recorder.starting",
        &[
            ("version", json!(crate::version::effective_version())),
            ("instance_id", json!(opts.instance_id)),
            ("start_count", json!(start_count)),
            ("config_path", json!(opts.config_path.display().to_string())),
            (
                "data_root",
                json!(opts.station_env.data_root.display().to_string()),
            ),
            (
                "runtime_path",
                json!(opts.station_env.runtime_path.display().to_string()),
            ),
        ],
    );

    // Periodic status writer thread (no network sockets, N-2).
    let hb_stop = Arc::new((Mutex::new(false), Condvar::new()));
    let hb_handle = {
        let rt = opts.station_env.runtime_path.clone();
        let st = Arc::clone(&status);
        let stats_hb = Arc::clone(&stats);
        let res_hb = Arc::clone(&resources);
        let stop_sig = Arc::clone(&hb_stop);
        let g_stop = Arc::clone(&global_stop);
        thread::Builder::new()
            .name("silva-status".to_string())
            .spawn(move || {
                let mut last_flush = Instant::now();
                loop {
                    let interval =
                        Duration::from_secs_f64(st.heartbeat_interval_s().clamp(1.0, 60.0));
                    let remaining = interval.saturating_sub(last_flush.elapsed());
                    let sleep_step = remaining.min(Duration::from_millis(250));
                    if !sleep_step.is_zero() {
                        let guard = stop_sig.0.lock().unwrap_or_else(|e| e.into_inner());
                        if *guard || g_stop.load(Ordering::Acquire) {
                            break;
                        }
                        let (guard, _) = stop_sig
                            .1
                            .wait_timeout(guard, sleep_step)
                            .unwrap_or_else(|e| e.into_inner());
                        if *guard || g_stop.load(Ordering::Acquire) {
                            break;
                        }
                        drop(guard);
                    }
                    let cur_interval =
                        Duration::from_secs_f64(st.heartbeat_interval_s().clamp(1.0, 60.0));
                    if last_flush.elapsed() >= cur_interval {
                        flush_status(&rt, &st, &stats_hb, &res_hb, true);
                        last_flush = Instant::now();
                    }
                }
            })
            .ok()
    };

    let poll_interval = Duration::from_millis(opts.test_opts.poll_interval_ms);
    let standby_wd_ping_interval = sd_watchdog_ping_interval();
    let standby_sleep = poll_interval.min(standby_wd_ping_interval);
    let (sysfs_root, strict_alsa_sysfs) = match &opts.test_opts.sysfs_root {
        Some(p) => (p.clone(), true),
        None => (PathBuf::from("/sys"), !opts.test_opts.mock_source),
    };

    let mut workspace_lock: Option<WorkspaceLock> = None;
    let mut pending_reload: Option<(String, Box<RecorderConfigDoc>)> = None;
    let mut last_standby_wd_ping = Instant::now();
    let mut in_standby_wd = true;
    let mut last_logged_busy = false;
    let stopping_sent = Arc::new(AtomicBool::new(false));

    let exit_code: u8 = loop {
        if global_stop.load(Ordering::Acquire) {
            status.set_stopped(
                RecorderStatusReason::Signal,
                Some("Received termination signal".to_string()),
            );
            break EXIT_OK;
        }

        // 1. Acquire a valid config (either immediate in-process reload from N-5, or poll disk).
        let (is_reload, cfg_hash, doc) = if let Some((h, d)) = pending_reload.take() {
            (true, h, d)
        } else {
            if !in_standby_wd {
                sd_notify(&format!("WATCHDOG_USEC={STANDBY_WATCHDOG_USEC}"));
                in_standby_wd = true;
            }
            if last_standby_wd_ping.elapsed() >= standby_wd_ping_interval {
                sd_notify("WATCHDOG=1");
                last_standby_wd_ping = Instant::now();
            }

            match poll_config_file(&opts.config_path, &opts.instance_id) {
                ConfigPoll::Absent => {
                    last_logged_busy = false;
                    workspace_lock = None;
                    if let Ok(mut rc) = resources.try_lock() {
                        rc.set_storage_probe_path(opts.station_env.data_root.clone());
                    }
                    status.set_active_workspace(None);
                    status.set_standby(RecorderStatusReason::NoConfig, None, None);
                    flush_status(
                        &opts.station_env.runtime_path,
                        &status,
                        &stats,
                        &resources,
                        false,
                    );
                    sleep_interruptible(standby_sleep, &global_stop);
                    continue;
                }
                ConfigPoll::Rejected { error } => {
                    last_logged_busy = false;
                    status.set_standby(RecorderStatusReason::ConfigRejected, Some(error), None);
                    flush_status(
                        &opts.station_env.runtime_path,
                        &status,
                        &stats,
                        &resources,
                        false,
                    );
                    sleep_interruptible(standby_sleep, &global_stop);
                    continue;
                }
                ConfigPoll::Valid { hash, doc } => (false, hash, doc),
            }
        };

        // 2. Resolve configured device selector through sysfs (never probed without valid config!).
        let resolved = match resolve_device_selector(&doc.device, &sysfs_root, strict_alsa_sysfs) {
            Ok(r) => r,
            Err(err) => {
                last_logged_busy = false;
                if !in_standby_wd {
                    sd_notify(&format!("WATCHDOG_USEC={STANDBY_WATCHDOG_USEC}"));
                    in_standby_wd = true;
                }
                let meta = ActiveConfigMeta::from_config_doc(&doc, "missing".to_string());
                status.set_standby(
                    RecorderStatusReason::DeviceMissing,
                    Some(err.to_string()),
                    Some(meta),
                );
                flush_status(
                    &opts.station_env.runtime_path,
                    &status,
                    &stats,
                    &resources,
                    false,
                );
                sleep_interruptible(standby_sleep, &global_stop);
                continue;
            }
        };

        // 3. Build session config before touching ALSA or workspace.
        let session_cfg = match RecorderConfig::from_contract_doc(
            &doc,
            &opts.station_env.data_root,
            opts.station_env.runtime_path.clone(),
            resolved.alsa_device.clone(),
            &opts.test_opts,
        ) {
            Ok(c) => c,
            Err(err) => {
                last_logged_busy = false;
                status.set_standby(RecorderStatusReason::ConfigRejected, Some(err), None);
                flush_status(
                    &opts.station_env.runtime_path,
                    &status,
                    &stats,
                    &resources,
                    false,
                );
                sleep_interruptible(standby_sleep, &global_stop);
                continue;
            }
        };

        // 4. Open and prepare the capture device BEFORE acquiring workspace flock, running
        //    `.buffer/` orphan rescue, narrowing `WATCHDOG_USEC`, or announcing `recording`
        //    (Finding 1: guarantees `EBUSY` / failed open never steals another Recorder's
        //    `.buffer/` files or flaps `status.json` to `recording`).
        let opened_capture = match open_capture(&session_cfg) {
            Ok(opened) => {
                last_logged_busy = false;
                opened
            }
            Err(CaptureError::DeviceBusy(msg)) => {
                if !in_standby_wd {
                    sd_notify(&format!("WATCHDOG_USEC={STANDBY_WATCHDOG_USEC}"));
                    in_standby_wd = true;
                }
                if !last_logged_busy {
                    logging::warning(
                        "device.busy",
                        &[
                            ("device", json!(resolved.alsa_device)),
                            ("error", json!(msg)),
                        ],
                    );
                    last_logged_busy = true;
                }
                let meta = ActiveConfigMeta::from_config_doc(&doc, resolved.alsa_device.clone());
                status.set_standby(RecorderStatusReason::DeviceBusy, Some(msg), Some(meta));
                flush_status(
                    &opts.station_env.runtime_path,
                    &status,
                    &stats,
                    &resources,
                    false,
                );
                sleep_interruptible(standby_sleep, &global_stop);
                continue;
            }
            Err(CaptureError::DeviceRemoved(msg)) => {
                last_logged_busy = false;
                if !in_standby_wd {
                    sd_notify(&format!("WATCHDOG_USEC={STANDBY_WATCHDOG_USEC}"));
                    in_standby_wd = true;
                }
                let meta = ActiveConfigMeta::from_config_doc(&doc, resolved.alsa_device.clone());
                status.set_standby(RecorderStatusReason::DeviceMissing, Some(msg), Some(meta));
                flush_status(
                    &opts.station_env.runtime_path,
                    &status,
                    &stats,
                    &resources,
                    false,
                );
                sleep_interruptible(standby_sleep, &global_stop);
                continue;
            }
            Err(CaptureError::Fatal(msg)) => {
                last_logged_busy = false;
                if matches!(
                    resolve_device_selector(&doc.device, &sysfs_root, strict_alsa_sysfs),
                    Err(DeviceError::DeviceMissing(_))
                ) {
                    let meta =
                        ActiveConfigMeta::from_config_doc(&doc, resolved.alsa_device.clone());
                    status.set_standby(RecorderStatusReason::DeviceMissing, Some(msg), Some(meta));
                    flush_status(
                        &opts.station_env.runtime_path,
                        &status,
                        &stats,
                        &resources,
                        false,
                    );
                    sleep_interruptible(poll_interval, &global_stop);
                    continue;
                }
                logging::error("pipeline.capture_failed", &[("error", json!(msg))]);
                status.set_stopped(RecorderStatusReason::CaptureFailed, Some(msg));
                break EXIT_CAPTURE_FAILED;
            }
        };

        // 5. Acquire/retain exclusive workspace flock (N-8) now that capture device is exclusively held.
        let same_ws = workspace_lock
            .as_ref()
            .is_some_and(|l| l.workspace() == session_cfg.workspace.as_path());
        if !same_ws {
            workspace_lock = None; // prior writer already joined
            match WorkspaceLock::acquire(&session_cfg.workspace) {
                Ok(lock) => workspace_lock = Some(lock),
                Err(err) => {
                    drop(opened_capture);
                    logging::error("workspace.lock_failed", &[("error", json!(err))]);
                    status.set_stopped(RecorderStatusReason::Crashed, Some(err));
                    break EXIT_USAGE_OR_INSTALL;
                }
            }
        }

        if let Err(err) = init_workspace(&session_cfg.workspace) {
            logging::error("workspace.init_failed", &[("error", json!(err))]);
            status.set_stopped(RecorderStatusReason::Crashed, Some(err));
            break EXIT_WRITE_FAILED;
        }

        status.set_active_workspace(Some(session_cfg.workspace.clone()));
        if let Ok(mut rc) = resources.try_lock() {
            rc.set_storage_probe_path(session_cfg.workspace.clone());
        }

        // 5. On initial start, rescue `.buffer/` orphans ONLY (safe: no writer running) and
        //    snapshot pre-existing `pending_sync` markers for A-1 background verification.
        //    On an in-process reload (D-1), nothing crashed: read NO journal and list NO directory.
        let pre_markers = if is_reload {
            Vec::new()
        } else {
            let orphan_report = rescue_buffer_orphans_only(
                &session_cfg.workspace,
                Some(session_cfg.segment_duration_s),
            );
            status.record_rescue_report(&orphan_report);
            let markers = snapshot_pending_sync_markers(&session_cfg.workspace);
            status.set_pending_sync_files(markers.len() as u64);
            markers
        };

        // 6. Narrow systemd watchdog to 2 * stall_timeout_s before entering Recording (N-8).
        let rec_wd_usec = (doc.stall_timeout_s * 2.0 * 1_000_000.0).round() as u64;
        sd_notify(&format!("WATCHDOG_USEC={rec_wd_usec}"));
        in_standby_wd = false;

        let active_meta = ActiveConfigMeta::from_config_doc(&doc, resolved.alsa_device.clone());
        status.set_recording(active_meta.clone());
        flush_status(
            &opts.station_env.runtime_path,
            &status,
            &stats,
            &resources,
            false,
        );

        // 7. Spawn session config watcher thread (polls every poll_interval on content hash, N-4/N-5).
        let session_stop = Arc::new(AtomicBool::new(false));
        let watcher_done = Arc::new(AtomicBool::new(false));
        let config_action: Arc<Mutex<Option<SessionConfigAction>>> = Arc::new(Mutex::new(None));

        let watcher_handle = {
            let cfg_path = opts.config_path.clone();
            let inst_id = opts.instance_id.clone();
            let active_hash = cfg_hash.clone();
            let rt_w = opts.station_env.runtime_path.clone();
            let st_w = Arc::clone(&status);
            let stats_w = Arc::clone(&stats);
            let res_w = Arc::clone(&resources);
            let s_stop = Arc::clone(&session_stop);
            let g_stop = Arc::clone(&global_stop);
            let w_done = Arc::clone(&watcher_done);
            let action_slot = Arc::clone(&config_action);

            thread::Builder::new()
                .name("silva-cfgwatch".to_string())
                .spawn(move || {
                    let mut last_poll = Instant::now();
                    let mut rejected_reported = false;
                    while !w_done.load(Ordering::Acquire) {
                        if g_stop.load(Ordering::Acquire) {
                            s_stop.store(true, Ordering::Release);
                            break;
                        }
                        if last_poll.elapsed() >= poll_interval {
                            last_poll = Instant::now();
                            match poll_config_file(&cfg_path, &inst_id) {
                                ConfigPoll::Absent => {
                                    logging::info(
                                        "config.removed",
                                        &[("instance_id", json!(inst_id))],
                                    );
                                    *action_slot.lock().unwrap_or_else(|e| e.into_inner()) =
                                        Some(SessionConfigAction::Removed);
                                    s_stop.store(true, Ordering::Release);
                                    break;
                                }
                                ConfigPoll::Rejected { error } => {
                                    // N-5: Never end a running recording on invalid config!
                                    if !w_done.load(Ordering::Acquire) {
                                        logging::warning(
                                            "config.rejected_while_recording",
                                            &[("error", json!(error))],
                                        );
                                        if st_w.set_recording_config_rejected(error) {
                                            flush_status(&rt_w, &st_w, &stats_w, &res_w, false);
                                            rejected_reported = true;
                                        }
                                    }
                                }
                                ConfigPoll::Valid { hash, doc: new_doc } => {
                                    if hash != active_hash {
                                        logging::info(
                                            "config.reloading",
                                            &[("revision", json!(new_doc.revision))],
                                        );
                                        *action_slot.lock().unwrap_or_else(|e| e.into_inner()) =
                                            Some(SessionConfigAction::Reload {
                                                hash,
                                                doc: new_doc,
                                            });
                                        s_stop.store(true, Ordering::Release);
                                        break;
                                    } else if rejected_reported {
                                        // Config returned to active valid state: clear warning only
                                        // while still actively recording (Finding 5).
                                        if !w_done.load(Ordering::Acquire)
                                            && st_w.clear_recording_config_rejected()
                                        {
                                            flush_status(&rt_w, &st_w, &stats_w, &res_w, false);
                                        }
                                        rejected_reported = false;
                                    }
                                }
                            }
                        }
                        thread::sleep(Duration::from_millis(50));
                    }
                })
                .ok()
        };

        // A-1 + D-1: Spawn background low-priority pending-sync checker and last-run journal
        // completion AFTER capture starts and the first WATCHDOG=1 ping is sent.
        // On an in-process reload (D-1), neither runs.
        let sync_stop = Arc::new(AtomicBool::new(false));
        let sync_handle_slot: Arc<Mutex<Option<thread::JoinHandle<()>>>> =
            Arc::new(Mutex::new(None));
        let journal_handle_slot: Arc<Mutex<Option<thread::JoinHandle<()>>>> =
            Arc::new(Mutex::new(None));
        let run_journal_completion = !is_reload;
        let on_capture_started: Option<OnCaptureStarted> =
            if pre_markers.is_empty() && !run_journal_completion {
                None
            } else {
                let ws_bg = session_cfg.workspace.clone();
                let st_bg = Arc::clone(&status);
                let stop_bg = Arc::clone(&sync_stop);
                let sync_slot_bg = Arc::clone(&sync_handle_slot);
                let journal_slot_bg = Arc::clone(&journal_handle_slot);
                let delay_ms = opts.test_opts.sync_check_delay_ms;
                let counts_bg = journal_counts.clone();
                Some(Box::new(move |current_run_id: &str| {
                    if !pre_markers.is_empty() {
                        let h = spawn_pending_sync_checker_with_delay(
                            ws_bg.clone(),
                            pre_markers,
                            st_bg,
                            Arc::clone(&stop_bg),
                            delay_ms,
                        );
                        *sync_slot_bg.lock().unwrap_or_else(|e| e.into_inner()) = h;
                    }
                    if run_journal_completion {
                        let ws_j = ws_bg;
                        let run_id_owned = current_run_id.to_string();
                        let stop_j = stop_bg;
                        let h = thread::Builder::new()
                            .name("silva-journal-chk".to_string())
                            .spawn(move || {
                                // Lower priority of this background thread to absolute nice +10
                                // (matching silva-sync-chk, independent of systemd Nice=-10).
                                unsafe {
                                    let _ = libc::setpriority(libc::PRIO_PROCESS, 0, 10);
                                }
                                if let Err(err) = complete_last_run_journal_counted(
                                    &ws_j,
                                    Some(&run_id_owned),
                                    Some(&stop_j),
                                    counts_bg.as_deref(),
                                ) {
                                    logging::warning(
                                        "journal.completion_failed",
                                        &[
                                            ("workspace", json!(ws_j.display().to_string())),
                                            ("error", json!(err)),
                                        ],
                                    );
                                }
                            })
                            .ok();
                        *journal_slot_bg.lock().unwrap_or_else(|e| e.into_inner()) = h;
                    }
                }))
            };

        // Optional sysfs presence callback for mock-mode hot-unplug simulation (R3).
        let presence_check: Option<Arc<dyn Fn() -> bool + Send + Sync>> =
            if let Some(ref override_cb) = presence_override {
                Some(Arc::clone(override_cb))
            } else if opts.test_opts.mock_source && opts.test_opts.sysfs_root.is_some() {
                let sel = doc.device.clone();
                let root = sysfs_root.clone();
                Some(Arc::new(move || {
                    resolve_device_selector(&sel, &root, true).is_ok()
                }))
            } else {
                None
            };

        let outcome = run_pipeline_session_with_opened(
            &session_cfg,
            &status,
            &stats,
            &session_stop,
            Some(&global_stop),
            Some(&stopping_sent),
            Some(opened_capture),
            on_capture_started,
            presence_check,
            None,
            &[],
            !is_reload,
            journal_counts.clone(),
        );

        // `run_pipeline_session` already restored `WATCHDOG_USEC=60000000` + `WATCHDOG=1`
        // (or sent `STOPPING=1`) before draining.
        if !stopping_sent.load(Ordering::Acquire) {
            in_standby_wd = true;
            last_standby_wd_ping = Instant::now();
        }

        // Clean up session watcher and background checkers (strictly bounded, A-2).
        watcher_done.store(true, Ordering::Release);
        if let Some(h) = watcher_handle {
            join_bounded(h, Duration::from_millis(500));
        }
        sync_stop.store(true, Ordering::Release);
        if let Some(h) = sync_handle_slot
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .take()
        {
            join_bounded(h, Duration::from_millis(500));
        }
        if let Some(h) = journal_handle_slot
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .take()
        {
            join_bounded(h, Duration::from_millis(500));
        }

        // 8. Dispatch session outcome.
        if global_stop.load(Ordering::Acquire) {
            let detail = if outcome.is_ok() {
                "Received termination signal; finalised open segment".to_string()
            } else {
                format!(
                    "Received termination signal; stop deadline exceeded before full drain ({})",
                    outcome.message().unwrap_or("pipeline did not finish")
                )
            };
            status.set_stopped(RecorderStatusReason::Signal, Some(detail));
            break EXIT_OK;
        }

        let action = config_action
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .take();

        match outcome {
            PipelineOutcome::CleanStop => match action {
                Some(SessionConfigAction::Reload { hash, doc: new_doc }) => {
                    pending_reload = Some((hash, new_doc));
                    continue;
                }
                Some(SessionConfigAction::Removed) => {
                    workspace_lock = None;
                    if let Ok(mut rc) = resources.try_lock() {
                        rc.set_storage_probe_path(opts.station_env.data_root.clone());
                    }
                    status.set_active_workspace(None);
                    status.set_standby(RecorderStatusReason::NoConfig, None, None);
                    flush_status(
                        &opts.station_env.runtime_path,
                        &status,
                        &stats,
                        &resources,
                        false,
                    );
                    continue;
                }
                None => {
                    // Test-only oneshot completion.
                    status.set_stopped(
                        RecorderStatusReason::Signal,
                        Some("Oneshot segment target reached".to_string()),
                    );
                    break EXIT_OK;
                }
            },
            PipelineOutcome::DeviceBusy(msg) => {
                status.set_standby(
                    RecorderStatusReason::DeviceBusy,
                    Some(msg),
                    Some(active_meta),
                );
                flush_status(
                    &opts.station_env.runtime_path,
                    &status,
                    &stats,
                    &resources,
                    false,
                );
                sleep_interruptible(poll_interval, &global_stop);
                continue;
            }
            PipelineOutcome::DeviceRemoved(msg) => {
                status.set_standby(
                    RecorderStatusReason::DeviceMissing,
                    Some(msg),
                    Some(active_meta),
                );
                flush_status(
                    &opts.station_env.runtime_path,
                    &status,
                    &stats,
                    &resources,
                    false,
                );
                sleep_interruptible(poll_interval, &global_stop);
                continue;
            }
            PipelineOutcome::Stall(msg) => {
                status.set_stopped(RecorderStatusReason::Stall, Some(msg));
                break EXIT_STALL;
            }
            PipelineOutcome::CaptureFailed(msg) => {
                // Distinguish unplug from capture error with device still present (N-8).
                if matches!(
                    resolve_device_selector(&doc.device, &sysfs_root, strict_alsa_sysfs),
                    Err(DeviceError::DeviceMissing(_))
                ) {
                    status.set_standby(
                        RecorderStatusReason::DeviceMissing,
                        Some(msg),
                        Some(active_meta),
                    );
                    flush_status(
                        &opts.station_env.runtime_path,
                        &status,
                        &stats,
                        &resources,
                        false,
                    );
                    sleep_interruptible(poll_interval, &global_stop);
                    continue;
                }
                status.set_stopped(RecorderStatusReason::CaptureFailed, Some(msg));
                break EXIT_CAPTURE_FAILED;
            }
            PipelineOutcome::WriteFailed(msg) => {
                status.set_stopped(RecorderStatusReason::Crashed, Some(msg));
                break EXIT_WRITE_FAILED;
            }
            PipelineOutcome::InternalError(msg) => {
                status.set_stopped(RecorderStatusReason::Crashed, Some(msg));
                break EXIT_INTERNAL;
            }
        }
    };

    // Orderly finalisation: notify systemd (if not already sent before drain), stop periodic
    // status writer, write final `stopped` status with ZERO data-disk syscalls or directory scans
    // (N-8, A-2), emit final summary event.
    if !stopping_sent.swap(true, Ordering::AcqRel) {
        sd_notify("STOPPING=1");
    }
    {
        let mut g = hb_stop.0.lock().unwrap_or_else(|e| e.into_inner());
        *g = true;
        hb_stop.1.notify_all();
    }
    if let Some(h) = hb_handle {
        join_bounded(h, Duration::from_millis(500));
    }
    flush_exit_status(&opts.station_env.runtime_path, &status, &stats);
    stats.emit_final_summary();
    drop(workspace_lock);
    exit_code
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::contracts::{parse_service_status, RecorderState};
    use std::sync::mpsc;

    #[test]
    fn finding2_exit_status_flush_never_blocks_on_resources_mutex_or_calls_statvfs() {
        let tmp = tempfile::tempdir().unwrap();
        let data_root = tmp.path().join("data");
        let runtime = tmp.path().join("run");
        fs::create_dir_all(&data_root).unwrap();
        fs::create_dir_all(&runtime).unwrap();

        let id = "0869-0389-00000000F2EX";
        let status = StatusTracker::new(id.to_string(), 1);
        let stats = Arc::new(RecordingStats::new(0.0, 3600.0));
        let resources = Arc::new(Mutex::new(ResourceCollector::new(data_root.clone())));
        status.set_stopped(RecorderStatusReason::Signal, Some("SIGTERM".to_string()));

        // Part A: Simulate `hb_handle` wedged inside `libc::statvfs(&workspace)` while holding
        // `resources.lock()`. Calling `flush_status(..., false)` must NOT block waiting on `resources`.
        let (locked_tx, locked_rx) = mpsc::channel();
        let release = Arc::new(AtomicBool::new(false));
        let rel_bg = Arc::clone(&release);
        let res_bg = Arc::clone(&resources);
        let blocker = thread::spawn(move || {
            let _guard = res_bg.lock().unwrap();
            locked_tx.send(()).unwrap();
            while !rel_bg.load(Ordering::Acquire) {
                thread::sleep(Duration::from_millis(10));
            }
        });
        locked_rx.recv().unwrap();

        let (done_tx, done_rx) = mpsc::channel();
        let rt_c = runtime.clone();
        let st_c = Arc::clone(&status);
        let stats_c = Arc::clone(&stats);
        let res_c = Arc::clone(&resources);
        let flusher = thread::spawn(move || {
            flush_status(&rt_c, &st_c, &stats_c, &res_c, false);
            let _ = done_tx.send(());
        });

        let finished_in_time = done_rx.recv_timeout(Duration::from_millis(200)).is_ok();
        release.store(true, Ordering::Release);
        blocker.join().unwrap();
        flusher.join().unwrap();
        assert!(
            finished_in_time,
            "A-2 / Finding 2: flush_status(..., false) deadlocked waiting on resources.lock()"
        );

        let doc_a = parse_service_status(
            &fs::read_to_string(runtime.join(id).join("status.json")).unwrap(),
        )
        .unwrap();
        assert_eq!(
            doc_a.recorder.as_ref().unwrap().state,
            RecorderState::Stopped
        );

        // Part B: Even when `resources` is unlocked, the final exit write from `run_lifecycle`
        // must never invoke `statvfs` on the data disk (no `storage_*` fields on exit).
        let id2 = "0869-0389-00000000F2ST";
        let global_stop = Arc::new(AtomicBool::new(true));
        let opts = RunOptions {
            instance_id: id2.to_string(),
            config_path: data_root.join(format!("config/recorder/{id2}.json")),
            station_env: StationEnv {
                data_root,
                runtime_path: runtime.clone(),
                development_mode: false,
            },
            test_opts: TestOverrides {
                mock_source: true,
                poll_interval_ms: 100,
                ..Default::default()
            },
        };
        assert_eq!(run_lifecycle(opts, global_stop), EXIT_OK);
        let doc_b = parse_service_status(
            &fs::read_to_string(runtime.join(id2).join("status.json")).unwrap(),
        )
        .unwrap();
        assert_eq!(
            doc_b.recorder.as_ref().unwrap().state,
            RecorderState::Stopped
        );
        let res_obj = doc_b.meta["resources"].as_object().unwrap();
        assert!(
            !res_obj.contains_key("storage_used_gb")
                && !res_obj.contains_key("storage_total_gb")
                && !res_obj.contains_key("storage_percent"),
            "A-2 / Finding 2: final exit status flush must not call statvfs on data disk: {res_obj:?}"
        );
    }
}
