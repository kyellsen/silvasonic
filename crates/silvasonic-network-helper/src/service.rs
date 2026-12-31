//! Core domain logic and ADR-0048 §2.1–§2.4 safety orchestration.

use std::path::PathBuf;
use std::sync::{Arc, Mutex as StdMutex};
use std::time::{Duration, Instant};

use serde_json::json;
use time::OffsetDateTime;
use tokio::sync::Mutex;
use tokio::task::JoinHandle;
use tokio::time::timeout;

use crate::backend::{DomainError, NetworkManagerBackend};
use crate::logging;
use crate::state::TrialStateStore;
use crate::types::{
    AddNetworkArgs, ConnectArgs, KnownWifiNetwork, NetworkList, NetworkStatus, NetworkUpdated,
    PasswordUpdate, RemoveNetworkArgs, ScanResult, UpdateNetworkArgs, UpdateWifiArgs, WifiRadio,
    WifiTrial,
};

const RECOVERY_POLL_INTERVAL: Duration = Duration::from_millis(200);
const RETURN_LIMIT_S: f64 = 30.0;
const RETURN_POLL_INTERVAL: Duration = Duration::from_millis(500);
const RETURN_ATTEMPTS: u32 = 3;

/// After a switch of the radio NetworkManager shows the old state until its rfkill monitor has
/// caught up; a radio that has not followed by then (a hardware switch) is reported as it is.
const RADIO_SETTLE_LIMIT: Duration = Duration::from_secs(2);
const RADIO_SETTLE_POLL_INTERVAL: Duration = Duration::from_millis(50);

/// Last-resort guard inside the panic-recovery task: ensures a double-panic cannot
/// leave `last_trial` stuck in `running`.
struct ForceReleaseGuard {
    last_trial: Arc<StdMutex<Option<WifiTrial>>>,
    state_store: TrialStateStore,
    trial: WifiTrial,
    completed: bool,
}

impl Drop for ForceReleaseGuard {
    fn drop(&mut self) {
        if !self.completed && std::thread::panicking() {
            let mut finished = self.trial.clone();
            finished.outcome = "rolled_back".to_string();
            finished.reason = Some("timeout".to_string());
            finished.finished_at = Some(OffsetDateTime::now_utc());
            self.state_store.save(&finished);
            let mut guard = self.last_trial.lock().unwrap_or_else(|e| e.into_inner());
            *guard = Some(finished);
        }
    }
}

/// Panic guard for trial startup and background watchers: if a connection task or watcher
/// unwinds due to a panic (NOT normal shutdown abort), spawns asynchronous checkpoint rollback
/// and cleanup before opening writes, falling back to immediate release if no runtime exists.
struct TrialRunningGuard<B: NetworkManagerBackend + 'static> {
    service: Arc<NetworkHelperService<B>>,
    trial: WifiTrial,
    checkpoint_id: Option<String>,
    previous: Option<String>,
    completed: bool,
}

impl<B: NetworkManagerBackend + 'static> Drop for TrialRunningGuard<B> {
    fn drop(&mut self) {
        if self.completed || !std::thread::panicking() {
            return;
        }
        let service = Arc::clone(&self.service);
        let trial = self.trial.clone();
        let checkpoint_id = self.checkpoint_id.take();
        let previous = self.previous.take();

        if let Ok(handle) = tokio::runtime::Handle::try_current() {
            handle.spawn(async move {
                let mut fallback = ForceReleaseGuard {
                    last_trial: Arc::clone(&service.last_trial),
                    state_store: service.state_store.clone(),
                    trial: trial.clone(),
                    completed: false,
                };
                service.backend.clear_state_listener().await;
                if let Some(cp_id) = checkpoint_id {
                    let _ = service.backend.rollback_checkpoint(cp_id).await;
                } else if let Ok(cps) = service.backend.list_active_checkpoints().await {
                    for cp_id in cps {
                        let _ = service.backend.rollback_checkpoint(cp_id).await;
                    }
                }
                service.maybe_cleanup_orphan_after_rollback(&trial).await;
                if let Some(prev_id) = previous.as_deref() {
                    service.return_to(prev_id, false).await;
                }
                service.mark_trial_rolled_back(&trial);
                fallback.completed = true;
            });
        } else {
            service.mark_trial_rolled_back(&trial);
        }
    }
}

/// Implements all eight network helper operations and ADR-0048 safety rules.
pub struct NetworkHelperService<B: NetworkManagerBackend + 'static> {
    backend: Arc<B>,
    trial_timeout_s: u32,
    state_store: TrialStateStore,
    last_trial: Arc<StdMutex<Option<WifiTrial>>>,
    trial_task: Mutex<Option<JoinHandle<()>>>,
    write_lock: Mutex<()>,
}

impl<B: NetworkManagerBackend + 'static> NetworkHelperService<B> {
    pub fn new(backend: Arc<B>, state_path: Option<PathBuf>, trial_timeout_s: u32) -> Arc<Self> {
        let state_store = TrialStateStore::new(state_path);
        let loaded = state_store.load();
        Arc::new(Self {
            backend,
            trial_timeout_s,
            state_store,
            last_trial: Arc::new(StdMutex::new(loaded)),
            trial_task: Mutex::new(None),
            write_lock: Mutex::new(()),
        })
    }

    pub fn last_trial(&self) -> Option<WifiTrial> {
        self.last_trial
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone()
    }

    fn set_last_trial(&self, value: Option<WifiTrial>) {
        let mut guard = self.last_trial.lock().unwrap_or_else(|e| e.into_inner());
        *guard = value;
    }

    fn is_trial_running(&self) -> bool {
        self.last_trial()
            .is_some_and(|trial| trial.outcome == "running")
    }

    fn require_no_trial_running(&self) -> Result<(), DomainError> {
        if self.is_trial_running() {
            return Err(DomainError::trial_running());
        }
        Ok(())
    }

    /// Schedule background reconciliation for a persisted `running` trial.
    ///
    /// Order safety: called BEFORE binding/listening on the Unix socket so any write arriving
    /// immediately after `READY=1` sees `last_trial.outcome == "running"` and is refused with
    /// `trial_running`; otherwise a client could add a profile while a live NetworkManager
    /// checkpoint still exists (and `DELETE_NEW_CONNECTIONS` rollback would wipe it) or collide
    /// with the active checkpoint. Startup itself never waits on NetworkManager.
    pub async fn reconcile_startup_trial(self: &Arc<Self>) {
        let Some(trial) = self.last_trial() else {
            return;
        };
        if trial.outcome != "running" {
            return;
        }
        let service = Arc::clone(self);
        let handle = tokio::spawn(async move {
            service.monitor_recovered_trial(trial).await;
        });
        let mut task_guard = self.trial_task.lock().await;
        *task_guard = Some(handle);
    }

    /// Cancel any active background trial monitor cleanly during daemon shutdown.
    pub async fn shutdown(&self) {
        let handle = self.trial_task.lock().await.take();
        if let Some(h) = handle {
            h.abort();
            let _ = h.await;
        }
    }

    // --- Operations ----------------------------------------------------------

    pub async fn status(&self) -> Result<NetworkStatus, DomainError> {
        let state = self.backend.get_radio_state().await?;
        Ok(NetworkStatus {
            uplink: state.uplink,
            wifi: state.wifi,
            last_trial: self.last_trial(),
        })
    }

    pub async fn update_wifi(&self, args: UpdateWifiArgs) -> Result<WifiRadio, DomainError> {
        let _write_guard = self.write_lock.lock().await;
        self.require_no_trial_running()?;
        if args.enabled == Some(false) && !args.confirm {
            let state = self.backend.get_radio_state().await?;
            if state.wifi_connected_or_connecting && !state.ethernet_up {
                return Err(DomainError::last_uplink());
            }
        }
        if let Some(country) = args.country {
            self.backend.set_wifi_country(country).await?;
        }
        if let Some(enabled) = args.enabled {
            self.backend.set_wifi_enabled(enabled).await?;
            return self.settled_radio(enabled).await;
        }
        Ok(self.backend.get_radio_state().await?.wifi)
    }

    /// The radio once it shows `enabled`, or as it is after the settle limit.
    async fn settled_radio(&self, enabled: bool) -> Result<WifiRadio, DomainError> {
        let deadline = Instant::now() + RADIO_SETTLE_LIMIT;
        loop {
            let radio = self.backend.get_radio_state().await?.wifi;
            if radio.enabled == enabled || Instant::now() >= deadline {
                return Ok(radio);
            }
            tokio::time::sleep(RADIO_SETTLE_POLL_INTERVAL).await;
        }
    }

    pub async fn scan(&self) -> Result<ScanResult, DomainError> {
        let items = self.backend.scan_wifi().await?;
        Ok(ScanResult { items })
    }

    pub async fn list_networks(&self) -> Result<NetworkList, DomainError> {
        let items = self.backend.list_wifi_profiles().await?;
        Ok(NetworkList { items })
    }

    pub async fn add_network(&self, args: AddNetworkArgs) -> Result<KnownWifiNetwork, DomainError> {
        let _write_guard = self.write_lock.lock().await;
        self.require_no_trial_running()?;
        self.backend
            .add_wifi_profile(args.ssid, args.password, args.hidden, args.priority)
            .await
    }

    pub async fn update_network(
        self: &Arc<Self>,
        args: UpdateNetworkArgs,
    ) -> Result<NetworkUpdated, DomainError> {
        let _write_guard = self.write_lock.lock().await;
        self.require_no_trial_running()?;
        let existing = self
            .backend
            .get_wifi_profile(args.network_id.clone())
            .await?;

        let (update_password, new_password) = match args.password {
            PasswordUpdate::Unchanged => (false, None),
            PasswordUpdate::Set(pw) => (true, pw),
        };

        if update_password && existing.active {
            // Order safety: create the Wi-Fi checkpoint BEFORE adding the replacement profile;
            // otherwise NetworkManager's DELETE_NEW_CONNECTIONS snapshot would already include
            // the untested replacement and would not delete it on rollback, or an AddConnection
            // failure would leave the station without a rollback boundary.
            let checkpoint_id = self
                .backend
                .create_wifi_checkpoint(self.trial_timeout_s, true)
                .await?;
            let replacement = match self
                .backend
                .clone_wifi_profile(
                    existing.id.clone(),
                    new_password,
                    args.hidden,
                    args.priority,
                )
                .await
            {
                Ok(prof) => prof,
                Err(err) => {
                    let _ = self.backend.rollback_checkpoint(checkpoint_id).await;
                    return Err(err);
                }
            };
            let trial = self
                .start_trial(
                    replacement.id,
                    replacement.ssid,
                    Some(existing.id),
                    checkpoint_id,
                )
                .await?;
            return Ok(NetworkUpdated::Trial(trial));
        }

        let updated = self
            .backend
            .update_wifi_profile(
                args.network_id,
                update_password,
                new_password,
                args.hidden,
                args.priority,
            )
            .await?;
        Ok(NetworkUpdated::Network(updated))
    }

    pub async fn remove_network(&self, args: RemoveNetworkArgs) -> Result<(), DomainError> {
        let _write_guard = self.write_lock.lock().await;
        self.require_no_trial_running()?;
        let existing = self
            .backend
            .get_wifi_profile(args.network_id.clone())
            .await?;
        if !args.confirm {
            let in_use = existing.active
                || self
                    .backend
                    .is_wifi_profile_active_or_activating(args.network_id.clone())
                    .await?;
            if in_use {
                let state = self.backend.get_radio_state().await?;
                if !state.ethernet_up {
                    return Err(DomainError::last_uplink());
                }
            }
        }
        self.backend.remove_wifi_profile(args.network_id).await
    }

    pub async fn connect(self: &Arc<Self>, args: ConnectArgs) -> Result<WifiTrial, DomainError> {
        let _write_guard = self.write_lock.lock().await;
        self.require_no_trial_running()?;
        let target = self.backend.get_wifi_profile(args.network_id).await?;
        // Order safety: create the Wi-Fi checkpoint BEFORE activating the candidate profile;
        // otherwise a failed activation or helper crash leaves NetworkManager with no checkpoint
        // to roll back to, cutting the station off.
        let checkpoint_id = self
            .backend
            .create_wifi_checkpoint(self.trial_timeout_s, true)
            .await?;
        self.start_trial(target.id, target.ssid, None, checkpoint_id)
            .await
    }

    // --- Checkpoint trial orchestration --------------------------------------

    async fn start_trial(
        self: &Arc<Self>,
        network_id: String,
        ssid: String,
        replaces_network_id: Option<String>,
        checkpoint_id: String,
    ) -> Result<WifiTrial, DomainError> {
        let prev_trial = self.last_trial();
        let trial = WifiTrial {
            network_id: network_id.clone(),
            replaces_network_id,
            ssid,
            outcome: "running".to_string(),
            reason: None,
            started_at: OffsetDateTime::now_utc(),
            finished_at: None,
        };
        // Arm the panic guard BEFORE setting `running` so any panic between persisting the
        // trial state and spawning `monitor_trial` rolls back the checkpoint and releases writes.
        let mut panic_guard = TrialRunningGuard {
            service: Arc::clone(self),
            trial: trial.clone(),
            checkpoint_id: Some(checkpoint_id.clone()),
            previous: None,
            completed: false,
        };

        // Order safety: persist last_trial.json (outcome="running") BEFORE calling
        // ActivateConnection; if the helper is SIGKILLed while ActivateConnection is in flight,
        // the restarted helper must already know a trial and checkpoint are live so it holds the
        // write lock until NetworkManager resolves the checkpoint.
        self.set_last_trial(Some(trial.clone()));
        self.state_store.save(&trial);

        let previous = match self.backend.active_wifi_profile().await {
            Ok(prev) => prev,
            Err(err) => {
                let _ = self.backend.rollback_checkpoint(checkpoint_id).await;
                self.restore_previous_trial(prev_trial);
                panic_guard.completed = true;
                return Err(err);
            }
        };
        panic_guard.previous = previous.clone();

        if let Err(err) = self.backend.activate_wifi_profile(network_id, true).await {
            let _ = self.backend.rollback_checkpoint(checkpoint_id).await;
            if let Some(prev_id) = previous {
                self.return_to(&prev_id, false).await;
            }
            self.restore_previous_trial(prev_trial);
            panic_guard.completed = true;
            return Err(err);
        }

        let service = Arc::clone(self);
        let trial_for_task = trial.clone();
        let handle = tokio::spawn(async move {
            service
                .monitor_trial(trial_for_task, checkpoint_id, previous, panic_guard)
                .await;
        });
        let mut task_guard = self.trial_task.lock().await;
        *task_guard = Some(handle);
        Ok(trial)
    }

    fn restore_previous_trial(&self, prev_trial: Option<WifiTrial>) {
        self.set_last_trial(prev_trial.clone());
        match prev_trial {
            Some(prev) => self.state_store.save(&prev),
            None => self.state_store.clear(),
        }
    }

    /// Commit active checkpoints, persist the `connected` outcome to disk, and ONLY THEN delete
    /// the replaced profile.
    ///
    /// Order safety:
    /// 1. Destroying the checkpoint first ensures NetworkManager has accepted the new state; if
    ///    `CheckpointDestroy` fails (checkpoint already rolled back), deleting the old profile
    ///    would destroy the station's only working profile.
    /// 2. Persisting `connected` to `last_trial.json` before deleting the old profile ensures
    ///    the outcome is already on disk before the old profile disappears.
    async fn commit_trial(&self, trial: &WifiTrial, checkpoints: &[String]) -> (WifiTrial, bool) {
        for cp_id in checkpoints {
            if let Err(err) = self.backend.destroy_checkpoint(cp_id.clone()).await {
                logging::warning(
                    "network_helper.checkpoint_commit_failed",
                    &[("error", json!(err.code))],
                );
                let mut rolled = trial.clone();
                rolled.outcome = "rolled_back".to_string();
                rolled.reason = Some("timeout".to_string());
                rolled.finished_at = Some(OffsetDateTime::now_utc());
                return (rolled, false);
            }
        }

        let mut finished = trial.clone();
        finished.outcome = "connected".to_string();
        finished.reason = None;
        finished.finished_at = Some(OffsetDateTime::now_utc());

        self.state_store.save(&finished);

        if let Some(old_id) = &trial.replaces_network_id {
            let _ = self.backend.remove_wifi_profile(old_id.clone()).await;
        }
        (finished, true)
    }

    async fn cleanup_orphan_replacement(&self, trial: &WifiTrial) {
        let Some(old_id) = trial.replaces_network_id.as_deref() else {
            return;
        };
        if old_id == trial.network_id {
            return;
        }
        if self
            .backend
            .get_wifi_profile(old_id.to_string())
            .await
            .is_err()
        {
            return;
        }
        let Ok(in_use) = self
            .backend
            .is_wifi_profile_active_or_activating(trial.network_id.clone())
            .await
        else {
            return;
        };
        if in_use {
            return;
        }
        let _ = self
            .backend
            .remove_wifi_profile(trial.network_id.clone())
            .await;
    }

    async fn maybe_cleanup_orphan_after_rollback(&self, trial: &WifiTrial) {
        if trial.replaces_network_id.is_none() {
            return;
        }
        let Ok(checkpoints) = self.backend.list_active_checkpoints().await else {
            return;
        };
        if checkpoints.is_empty() {
            self.cleanup_orphan_replacement(trial).await;
        }
    }

    /// Ensure a rollback ends with the station back on `network_id` (bounded by time and attempts).
    ///
    /// NetworkManager restores the connection settings from activation time; if the stored profile
    /// was edited since then ("The connection was modified since activation"), NetworkManager
    /// refuses its own rollback activation and does not retry.
    async fn return_to(&self, network_id: &str, any_network: bool) {
        enum ReturnStep {
            Done,
            GiveUp,
            Continue,
        }

        let limit = RETURN_LIMIT_S.min(f64::from(self.trial_timeout_s));
        let deadline = Instant::now() + Duration::from_secs_f64(limit.max(0.05));
        let mut attempts: u32 = 0;

        while Instant::now() < deadline {
            let left = deadline.saturating_duration_since(Instant::now());
            let step = timeout(left, async {
                let active = self.backend.active_wifi_profile().await?;
                if active.as_deref() == Some(network_id) || (any_network && active.is_some()) {
                    return Ok::<ReturnStep, DomainError>(ReturnStep::Done);
                }
                if !self
                    .backend
                    .is_wifi_profile_active_or_activating(network_id.to_string())
                    .await?
                {
                    if attempts == RETURN_ATTEMPTS {
                        return Ok(ReturnStep::GiveUp);
                    }
                    attempts += 1;
                    logging::warning(
                        "network_helper.return_to_previous",
                        &[
                            ("network_id", json!(network_id)),
                            ("attempt", json!(attempts)),
                        ],
                    );
                    self.backend
                        .activate_wifi_profile(network_id.to_string(), false)
                        .await?;
                }
                Ok(ReturnStep::Continue)
            })
            .await;

            match step {
                Ok(Ok(ReturnStep::Done)) => return,
                Ok(Ok(ReturnStep::GiveUp)) => break,
                Ok(Ok(ReturnStep::Continue)) => {}
                Ok(Err(err)) if err.is_nm_unavailable() || err.is_not_found() => break,
                Ok(Err(err)) => {
                    logging::warning(
                        "network_helper.return_retried",
                        &[("error", json!(err.code))],
                    );
                }
                Err(_) => {
                    logging::warning(
                        "network_helper.return_retried",
                        &[("error", json!("TimeoutError"))],
                    );
                }
            }

            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                break;
            }
            tokio::time::sleep(RETURN_POLL_INTERVAL.min(remaining)).await;
        }

        logging::warning(
            "network_helper.return_failed",
            &[("network_id", json!(network_id))],
        );
    }

    async fn return_after_restart(&self, trial: &WifiTrial) {
        let radio = match self.backend.get_radio_state().await {
            Ok(r) => r,
            Err(err) => {
                logging::warning(
                    "network_helper.return_skipped",
                    &[("error", json!(err.code))],
                );
                return;
            }
        };
        let previous = match &trial.replaces_network_id {
            Some(old_id) => Some(old_id.clone()),
            None => match self
                .backend
                .last_used_wifi_profile(trial.network_id.clone())
                .await
            {
                Ok(p) => p,
                Err(err) => {
                    logging::warning(
                        "network_helper.return_skipped",
                        &[("error", json!(err.code))],
                    );
                    return;
                }
            },
        };
        if radio.wifi.enabled {
            if let Some(prev_id) = previous {
                self.return_to(&prev_id, true).await;
            }
        }
    }

    async fn monitor_trial(
        &self,
        trial: WifiTrial,
        checkpoint_id: String,
        previous: Option<String>,
        mut panic_guard: TrialRunningGuard<B>,
    ) {
        let (finished, already_saved) = match self
            .backend
            .wait_for_wifi_activation(trial.network_id.clone(), f64::from(self.trial_timeout_s))
            .await
        {
            Ok(result) if result.connected => {
                let (done, committed) = self.commit_trial(&trial, &[checkpoint_id]).await;
                if !committed {
                    self.maybe_cleanup_orphan_after_rollback(&trial).await;
                }
                (done, committed)
            }
            Ok(result) => {
                let _ = self.backend.rollback_checkpoint(checkpoint_id).await;
                self.maybe_cleanup_orphan_after_rollback(&trial).await;
                let mut rolled = trial.clone();
                rolled.outcome = "rolled_back".to_string();
                rolled.reason = Some(result.reason.unwrap_or("timeout").to_string());
                rolled.finished_at = Some(OffsetDateTime::now_utc());
                (rolled, false)
            }
            Err(err) => {
                logging::warning(
                    "network_helper.trial_monitor_failed",
                    &[("error", json!(err.code))],
                );
                let _ = self.backend.rollback_checkpoint(checkpoint_id).await;
                self.maybe_cleanup_orphan_after_rollback(&trial).await;
                let mut rolled = trial.clone();
                rolled.outcome = "rolled_back".to_string();
                rolled.reason = Some("timeout".to_string());
                rolled.finished_at = Some(OffsetDateTime::now_utc());
                (rolled, false)
            }
        };

        // Order safety: run the way back to the previous network BEFORE publishing `rolled_back`
        // to memory/disk; until then writes stay refused with `trial_running` so no concurrent
        // operation can interfere while NetworkManager reconnects the previous profile.
        if finished.outcome == "rolled_back" {
            if let Some(prev_id) = previous.as_deref() {
                self.return_to(prev_id, false).await;
            }
        }

        if !already_saved {
            self.state_store.save(&finished);
        }
        self.set_last_trial(Some(finished.clone()));
        panic_guard.completed = true;
        logging::info(
            "network_helper.trial_finished",
            &[
                ("network_id", json!(finished.network_id)),
                ("outcome", json!(finished.outcome)),
                ("reason", json!(finished.reason)),
            ],
        );
    }

    async fn finish_recovered_trial(
        &self,
        trial: &WifiTrial,
        connected: bool,
        active_checkpoints: &[String],
    ) {
        let (finished, already_saved) = if connected {
            let (done, committed) = self.commit_trial(trial, active_checkpoints).await;
            if !committed && active_checkpoints.is_empty() {
                self.cleanup_orphan_replacement(trial).await;
                self.return_after_restart(trial).await;
            }
            (done, committed)
        } else {
            if active_checkpoints.is_empty() {
                self.cleanup_orphan_replacement(trial).await;
                // Order safety: bring back the previous network BEFORE reporting `rolled_back`.
                self.return_after_restart(trial).await;
            }
            let mut rolled = trial.clone();
            rolled.outcome = "rolled_back".to_string();
            rolled.reason = Some("timeout".to_string());
            rolled.finished_at = Some(OffsetDateTime::now_utc());
            (rolled, false)
        };

        if !already_saved {
            self.state_store.save(&finished);
        }
        self.set_last_trial(Some(finished.clone()));
        logging::info(
            "network_helper.trial_finished",
            &[
                ("network_id", json!(finished.network_id)),
                ("outcome", json!(finished.outcome)),
                ("reason", json!(finished.reason)),
            ],
        );
    }

    fn mark_trial_rolled_back(&self, trial: &WifiTrial) {
        let mut finished = trial.clone();
        finished.outcome = "rolled_back".to_string();
        finished.reason = Some("timeout".to_string());
        finished.finished_at = Some(OffsetDateTime::now_utc());
        self.state_store.save(&finished);
        self.set_last_trial(Some(finished.clone()));
        logging::info(
            "network_helper.trial_finished",
            &[
                ("network_id", json!(finished.network_id)),
                ("outcome", json!(finished.outcome)),
                ("reason", json!(finished.reason)),
            ],
        );
    }

    async fn monitor_recovered_trial(self: &Arc<Self>, trial: WifiTrial) {
        let mut panic_guard = TrialRunningGuard {
            service: Arc::clone(self),
            trial: trial.clone(),
            checkpoint_id: None,
            previous: trial.replaces_network_id.clone(),
            completed: false,
        };

        let timeout_dur = Duration::from_secs(u64::from(self.trial_timeout_s));
        let mut unreachable_since: Option<Instant> = None;

        loop {
            let call_started = Instant::now();
            let call_budget = match unreachable_since {
                Some(since) => timeout_dur
                    .saturating_sub(call_started.saturating_duration_since(since))
                    .max(Duration::from_millis(50)),
                None => timeout_dur,
            };

            let probe = timeout(call_budget, async {
                let checkpoints = self.backend.list_active_checkpoints().await?;
                let connected = self
                    .backend
                    .is_wifi_profile_connected(trial.network_id.clone())
                    .await?;
                Ok::<(Vec<String>, bool), DomainError>((checkpoints, connected))
            })
            .await;

            match probe {
                Ok(Ok((checkpoints, connected))) => {
                    unreachable_since = None;
                    if checkpoints.is_empty() || connected {
                        self.finish_recovered_trial(&trial, connected, &checkpoints)
                            .await;
                        panic_guard.completed = true;
                        return;
                    }
                }
                _ => {
                    let since = *unreachable_since.get_or_insert(call_started);
                    if Instant::now().saturating_duration_since(since) >= timeout_dur {
                        self.mark_trial_rolled_back(&trial);
                        panic_guard.completed = true;
                        return;
                    }
                }
            }

            tokio::time::sleep(RECOVERY_POLL_INTERVAL).await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::backend::{BoxFuture, RadioState, TrialResult};
    use crate::secret::WifiPassword;
    use crate::types::{VisibleWifiNetwork, WifiRadio};

    struct PanickingWaitBackend {
        panic_on_activate: bool,
        rolled_back: Arc<StdMutex<Vec<String>>>,
    }

    impl PanickingWaitBackend {
        fn new(panic_on_activate: bool) -> Self {
            Self {
                panic_on_activate,
                rolled_back: Arc::new(StdMutex::new(Vec::new())),
            }
        }
    }

    impl NetworkManagerBackend for PanickingWaitBackend {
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
        fn set_wifi_enabled(&self, _enabled: bool) -> BoxFuture<'_, Result<(), DomainError>> {
            Box::pin(async { Ok(()) })
        }
        fn set_wifi_country(&self, _country: String) -> BoxFuture<'_, Result<(), DomainError>> {
            Box::pin(async { Ok(()) })
        }
        fn scan_wifi(&self) -> BoxFuture<'_, Result<Vec<VisibleWifiNetwork>, DomainError>> {
            Box::pin(async { Ok(Vec::new()) })
        }
        fn list_wifi_profiles(&self) -> BoxFuture<'_, Result<Vec<KnownWifiNetwork>, DomainError>> {
            Box::pin(async { Ok(Vec::new()) })
        }
        fn get_wifi_profile(
            &self,
            network_id: String,
        ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>> {
            Box::pin(async move {
                Ok(KnownWifiNetwork {
                    id: network_id,
                    ssid: "panic-net".to_string(),
                    hidden: false,
                    priority: 0,
                    has_password: false,
                    active: false,
                })
            })
        }
        fn add_wifi_profile(
            &self,
            ssid: String,
            password: Option<WifiPassword>,
            hidden: bool,
            priority: i32,
        ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>> {
            Box::pin(async move {
                Ok(KnownWifiNetwork {
                    id: "added-1".to_string(),
                    ssid,
                    hidden,
                    priority,
                    has_password: password.is_some(),
                    active: false,
                })
            })
        }
        fn clone_wifi_profile(
            &self,
            _src: String,
            _pw: Option<WifiPassword>,
            _h: Option<bool>,
            _p: Option<i32>,
        ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>> {
            Box::pin(async { Err(DomainError::not_found()) })
        }
        fn update_wifi_profile(
            &self,
            _id: String,
            _upw: bool,
            _pw: Option<WifiPassword>,
            _h: Option<bool>,
            _p: Option<i32>,
        ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>> {
            Box::pin(async { Err(DomainError::not_found()) })
        }
        fn remove_wifi_profile(&self, _id: String) -> BoxFuture<'_, Result<(), DomainError>> {
            Box::pin(async { Ok(()) })
        }
        fn create_wifi_checkpoint(
            &self,
            _timeout: u32,
            _del: bool,
        ) -> BoxFuture<'_, Result<String, DomainError>> {
            Box::pin(async { Ok("/cp/1".to_string()) })
        }
        fn destroy_checkpoint(&self, _cp: String) -> BoxFuture<'_, Result<(), DomainError>> {
            Box::pin(async { Ok(()) })
        }
        fn rollback_checkpoint(&self, cp: String) -> BoxFuture<'_, Result<(), DomainError>> {
            let log = Arc::clone(&self.rolled_back);
            Box::pin(async move {
                log.lock().expect("lock").push(cp);
                Ok(())
            })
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
            let should_panic = self.panic_on_activate;
            Box::pin(async move {
                if should_panic {
                    panic!("simulated panic during activate_wifi_profile");
                }
                Ok(())
            })
        }
        fn wait_for_wifi_activation(
            &self,
            _id: String,
            _timeout_s: f64,
        ) -> BoxFuture<'_, Result<TrialResult, DomainError>> {
            Box::pin(async {
                panic!("simulated watcher panic");
            })
        }
    }

    #[tokio::test(flavor = "current_thread")]
    async fn trial_watcher_panic_releases_trial_lock_for_future_writes() {
        let backend = Arc::new(PanickingWaitBackend::new(false));
        let rolled_back = Arc::clone(&backend.rolled_back);
        let svc = NetworkHelperService::new(backend, None, 5);
        let started = svc
            .connect(ConnectArgs {
                network_id: "net-1".to_string(),
            })
            .await
            .expect("start trial");
        assert_eq!(started.outcome, "running");

        // Wait for the spawned watcher task to unwind.
        let handle = svc.trial_task.lock().await.take().expect("task handle");
        let join = handle.await;
        assert!(join.is_err(), "watcher should have panicked");

        // Wait briefly for any spawned panic-recovery rollback task to complete.
        for _ in 0..50 {
            if svc.last_trial().is_some_and(|t| t.outcome == "rolled_back") {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }

        let final_trial = svc.last_trial().expect("trial record");
        assert_eq!(final_trial.outcome, "rolled_back");
        assert_eq!(final_trial.reason.as_deref(), Some("timeout"));
        assert_eq!(
            *rolled_back.lock().expect("lock"),
            vec!["/cp/1".to_string()],
            "panicked watcher must roll back its live checkpoint before opening writes (L6)"
        );

        // Writes are no longer wedged in trial_running.
        let added = svc
            .add_network(AddNetworkArgs {
                ssid: "after-panic".to_string(),
                password: None,
                hidden: false,
                priority: 0,
            })
            .await
            .expect("write after watcher panic");
        assert_eq!(added.ssid, "after-panic");
    }

    #[tokio::test(flavor = "current_thread")]
    async fn panic_during_start_trial_activate_releases_lock_and_rolls_back_checkpoint() {
        let backend = Arc::new(PanickingWaitBackend::new(true));
        let rolled_back = Arc::clone(&backend.rolled_back);
        let svc = NetworkHelperService::new(backend, None, 5);

        let svc_for_conn = Arc::clone(&svc);
        let conn_task = tokio::spawn(async move {
            let _ = svc_for_conn
                .connect(ConnectArgs {
                    network_id: "net-1".to_string(),
                })
                .await;
        });
        assert!(
            conn_task.await.is_err(),
            "connect task should have panicked"
        );

        for _ in 0..50 {
            if svc.last_trial().is_none_or(|t| t.outcome != "running") {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }

        let final_trial = svc.last_trial().expect("trial record");
        assert_eq!(
            final_trial.outcome, "rolled_back",
            "panic during start_trial must not leave outcome=running (M2)"
        );
        assert_eq!(
            *rolled_back.lock().expect("lock"),
            vec!["/cp/1".to_string()],
            "panic during start_trial must roll back its checkpoint (L6)"
        );

        let added = svc
            .add_network(AddNetworkArgs {
                ssid: "after-start-panic".to_string(),
                password: None,
                hidden: false,
                priority: 0,
            })
            .await
            .expect("write after start_trial panic must not fail with trial_running (M2)");
        assert_eq!(added.ssid, "after-start-panic");
    }

    #[tokio::test(flavor = "current_thread")]
    async fn return_to_waits_after_third_attempt_before_giving_up() {
        use std::sync::atomic::{AtomicU32, Ordering};

        struct ThirdAttemptDelayedBackend {
            activations: Arc<AtomicU32>,
            third_at: Arc<StdMutex<Option<Instant>>>,
            active_reads_after_third: Arc<AtomicU32>,
        }

        impl ThirdAttemptDelayedBackend {
            fn is_now_active(&self) -> bool {
                let guard = self.third_at.lock().expect("lock");
                guard.is_some_and(|t| t.elapsed() >= Duration::from_millis(100))
            }
        }

        impl NetworkManagerBackend for ThirdAttemptDelayedBackend {
            fn get_radio_state(&self) -> BoxFuture<'_, Result<RadioState, DomainError>> {
                Box::pin(async { Err(DomainError::internal("unused")) })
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
                let active = self.is_now_active();
                Box::pin(async move { Ok(active) })
            }
            fn active_wifi_profile(&self) -> BoxFuture<'_, Result<Option<String>, DomainError>> {
                if self.activations.load(Ordering::SeqCst) >= 3 {
                    self.active_reads_after_third.fetch_add(1, Ordering::SeqCst);
                }
                let active = self.is_now_active();
                Box::pin(async move { Ok(active.then(|| "old-net".to_string())) })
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
                let count = self.activations.fetch_add(1, Ordering::SeqCst) + 1;
                if count == 3 {
                    *self.third_at.lock().expect("lock") = Some(Instant::now());
                }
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

        let activations = Arc::new(AtomicU32::new(0));
        let active_reads_after_third = Arc::new(AtomicU32::new(0));
        let backend = Arc::new(ThirdAttemptDelayedBackend {
            activations: Arc::clone(&activations),
            third_at: Arc::new(StdMutex::new(None)),
            active_reads_after_third: Arc::clone(&active_reads_after_third),
        });
        let svc = NetworkHelperService::new(backend, None, 5);
        svc.return_to("old-net", false).await;

        assert_eq!(activations.load(Ordering::SeqCst), 3);
        assert!(
            active_reads_after_third.load(Ordering::SeqCst) >= 1,
            "return_to must wait the poll interval after the 3rd attempt and observe old-net active (L1)"
        );
    }

    #[tokio::test]
    async fn commit_trial_persists_connected_before_removing_old_profile() {
        use std::sync::atomic::{AtomicBool, Ordering};
        use tempfile::TempDir;

        struct CommitOrderBackend {
            state_path: PathBuf,
            checkpoint_destroyed: Arc<AtomicBool>,
            disk_state_at_remove: Arc<StdMutex<Option<WifiTrial>>>,
            checkpoint_destroyed_at_remove: Arc<AtomicBool>,
            removed_ids: Arc<StdMutex<Vec<String>>>,
        }

        impl NetworkManagerBackend for CommitOrderBackend {
            fn get_radio_state(&self) -> BoxFuture<'_, Result<RadioState, DomainError>> {
                Box::pin(async { Err(DomainError::internal("unused")) })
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
                _u: bool,
                _p: Option<WifiPassword>,
                _h: Option<bool>,
                _pr: Option<i32>,
            ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>> {
                Box::pin(async { Err(DomainError::internal("unused")) })
            }
            fn remove_wifi_profile(&self, id: String) -> BoxFuture<'_, Result<(), DomainError>> {
                let on_disk = TrialStateStore::new(Some(self.state_path.clone())).load();
                *self.disk_state_at_remove.lock().expect("lock") = on_disk;
                self.checkpoint_destroyed_at_remove.store(
                    self.checkpoint_destroyed.load(Ordering::SeqCst),
                    Ordering::SeqCst,
                );
                self.removed_ids.lock().expect("lock").push(id);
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
                self.checkpoint_destroyed.store(true, Ordering::SeqCst);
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
                Box::pin(async { Ok(true) })
            }
            fn is_wifi_profile_active_or_activating(
                &self,
                _id: String,
            ) -> BoxFuture<'_, Result<bool, DomainError>> {
                Box::pin(async { Ok(true) })
            }
            fn active_wifi_profile(&self) -> BoxFuture<'_, Result<Option<String>, DomainError>> {
                Box::pin(async { Ok(Some("new-net".to_string())) })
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
                        connected: true,
                        reason: None,
                    })
                })
            }
        }

        let dir = TempDir::new().expect("tempdir");
        let state_path = dir.path().join("last_trial.json");
        let trial = WifiTrial {
            network_id: "new-net".to_string(),
            ssid: "replacement-ssid".to_string(),
            outcome: "running".to_string(),
            reason: None,
            started_at: OffsetDateTime::now_utc(),
            finished_at: None,
            replaces_network_id: Some("old-net".to_string()),
        };
        TrialStateStore::new(Some(state_path.clone())).save(&trial);

        let checkpoint_destroyed = Arc::new(AtomicBool::new(false));
        let disk_state_at_remove = Arc::new(StdMutex::new(None));
        let checkpoint_destroyed_at_remove = Arc::new(AtomicBool::new(false));
        let removed_ids = Arc::new(StdMutex::new(Vec::new()));
        let backend = Arc::new(CommitOrderBackend {
            state_path: state_path.clone(),
            checkpoint_destroyed: Arc::clone(&checkpoint_destroyed),
            disk_state_at_remove: Arc::clone(&disk_state_at_remove),
            checkpoint_destroyed_at_remove: Arc::clone(&checkpoint_destroyed_at_remove),
            removed_ids: Arc::clone(&removed_ids),
        });

        let svc = NetworkHelperService::new(backend, Some(state_path), 5);
        let (finished, committed) = svc.commit_trial(&trial, &["/cp/1".to_string()]).await;
        assert!(committed);
        assert_eq!(finished.outcome, "connected");
        assert!(finished.finished_at.is_some());
        assert_eq!(*removed_ids.lock().expect("lock"), vec!["old-net"]);
        assert!(
            checkpoint_destroyed_at_remove.load(Ordering::SeqCst),
            "checkpoint must be destroyed before removing the old profile"
        );
        let seen_on_disk = disk_state_at_remove
            .lock()
            .expect("lock")
            .clone()
            .expect("last_trial.json must exist on disk when remove_wifi_profile runs");
        assert_eq!(
            seen_on_disk.outcome, "connected",
            "connected outcome must be persisted on disk BEFORE removing the old profile"
        );
        assert!(seen_on_disk.finished_at.is_some());
    }
}
