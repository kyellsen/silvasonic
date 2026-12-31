"""Core domain logic for the Silvasonic Network Helper daemon (ADR-0048).

Enforces ADR-0048 §2.1-2.4 safety rules:

- strict Wi-Fi client profile filtering (delegated to :class:`NetworkManagerBackend`);
- last-uplink protection (``last_uplink`` unless ``confirm=True``);
- write lock while a connection trial is running (``trial_running``);
- checkpoint-guarded connection trials (90 s timeout, ``DELETE_NEW_CONNECTIONS``);
- active profile password updates always trial a new profile first and delete
  the old profile only after the trial succeeds;
- atomic persistence of ``last_trial`` (containing no secrets) across switches
  and helper restarts.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

import structlog
from pydantic import ValidationError
from silvasonic.core.schemas import network
from silvasonic.network_helper.backend import (
    DEFAULT_TRIAL_TIMEOUT_S,
    LastUplinkError,
    NetworkManagerBackend,
    NetworkManagerUnavailableError,
    ProfileNotFoundError,
    TrialRunningError,
)

log = structlog.get_logger()


class TrialStateStore:
    """Atomic JSON file persistence for :class:`~silvasonic.core.schemas.network.WifiTrial`.

    Stores only the public trial metadata (network id, SSID, outcome, reason,
    timestamps) — never any Wi-Fi password.
    """

    def __init__(self, path: Path | None) -> None:
        """Initialize the store; ``path=None`` disables disk persistence."""
        self.path = path

    def load(self) -> network.WifiTrial | None:
        """Load the persisted trial record as stored on disk, or ``None`` if absent/corrupt."""
        if self.path is None or not self.path.exists():
            return None
        try:
            return network.WifiTrial.model_validate_json(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValidationError) as exc:
            log.warning("network_helper.state_load_failed", error=type(exc).__name__)
            return None

    def save(self, trial: network.WifiTrial) -> None:
        """Persist ``trial`` atomically with mode ``0600`` (best-effort on OS errors)."""
        if self.path is None:
            return
        tmp_path = self.path.with_suffix(".tmp")
        fd: int | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd = None
                handle.write(trial.model_dump_json())
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.path)
        except OSError as exc:
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
            log.warning("network_helper.state_save_failed", error=type(exc).__name__)
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)

    def clear(self) -> None:
        """Remove any persisted trial record (best-effort on OS errors)."""
        if self.path is None:
            return
        with contextlib.suppress(OSError):
            self.path.unlink(missing_ok=True)


_RECOVERY_POLL_INTERVAL_S = 0.2

#: The way back after a rollback: at most this long, looked at this often, tried this often.
_RETURN_LIMIT_S = 30.0
_RETURN_POLL_INTERVAL_S = 0.5
_RETURN_ATTEMPTS = 3

#: After a switch of the radio NetworkManager shows the old state until its rfkill monitor has
#: caught up; a radio that has not followed by then (a hardware switch) is reported as it is.
_RADIO_SETTLE_LIMIT_S = 2.0
_RADIO_SETTLE_POLL_INTERVAL_S = 0.05


class NetworkHelperService:
    """Implements all eight network helper operations and ADR-0048 safety rules."""

    def __init__(
        self,
        backend: NetworkManagerBackend,
        *,
        state_path: Path | None = None,
        trial_timeout_s: int = DEFAULT_TRIAL_TIMEOUT_S,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Create the service over ``backend`` with optional trial-state persistence."""
        self.backend = backend
        self.trial_timeout_s = trial_timeout_s
        self._clock: Callable[[], datetime] = (
            clock if clock is not None else lambda: datetime.now(UTC)
        )
        self._state_store = TrialStateStore(state_path)
        self._last_trial: network.WifiTrial | None = self._state_store.load()
        self._trial_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()

    async def reconcile_startup_trial(self) -> None:
        """Schedule background reconciliation for a persisted ``running`` trial.

        Never blocks startup (socket bind and ``READY=1`` proceed even if
        NetworkManager is absent or silent).  Until reconciliation resolves the
        trial, ``self._last_trial.outcome`` remains ``"running"`` so writes
        answer ``trial_running``.
        """
        trial = self._last_trial
        if trial is None or trial.outcome != "running":
            return

        self._trial_task = asyncio.create_task(
            self._monitor_recovered_trial(trial=trial),
            name=f"wifi-trial-recovery-{trial.network_id}",
        )

    def _mark_trial_rolled_back(self, trial: network.WifiTrial) -> None:
        finished = trial.model_copy(
            update={
                "outcome": "rolled_back",
                "reason": "timeout",
                "finished_at": self._clock(),
            }
        )
        self._last_trial = finished
        self._state_store.save(finished)
        log.info(
            "network_helper.trial_finished",
            network_id=finished.network_id,
            outcome=finished.outcome,
            reason=finished.reason,
        )

    async def _commit_trial(
        self,
        trial: network.WifiTrial,
        *,
        checkpoints: Sequence[str],
    ) -> network.WifiTrial:
        """Commit every active checkpoint first; delete the replaced profile only afterwards.

        If any ``destroy_checkpoint`` fails (for example, NetworkManager already
        rolled back), return ``rolled_back / timeout`` and leave the old profile
        untouched.
        """
        for cp_id in checkpoints:
            try:
                await self.backend.destroy_checkpoint(cp_id)
            except Exception as exc:
                log.warning("network_helper.checkpoint_commit_failed", error=type(exc).__name__)
                return trial.model_copy(
                    update={
                        "outcome": "rolled_back",
                        "reason": "timeout",
                        "finished_at": self._clock(),
                    }
                )
        if trial.replaces_network_id is not None:
            with contextlib.suppress(Exception):
                await self.backend.remove_wifi_profile(trial.replaces_network_id)
        return trial.model_copy(
            update={
                "outcome": "connected",
                "reason": None,
                "finished_at": self._clock(),
            }
        )

    async def _cleanup_orphan_replacement(self, trial: network.WifiTrial) -> None:
        """Remove an untested replacement profile after a rolled-back trial with no checkpoint.

        Removes ``trial.network_id`` ONLY when ``trial.replaces_network_id``
        still exists and ``trial.network_id`` is neither active nor being
        activated.  In every other case (or on any read uncertainty) deletes
        nothing.
        """
        old_id = trial.replaces_network_id
        if old_id is None or old_id == trial.network_id:
            return
        try:
            await self.backend.get_wifi_profile(old_id)
        except Exception:
            return
        try:
            in_use = await self.backend.is_wifi_profile_active_or_activating(trial.network_id)
        except Exception:
            return
        if in_use:
            return
        with contextlib.suppress(Exception):
            await self.backend.remove_wifi_profile(trial.network_id)

    async def _return_to(self, network_id: str, *, any_network: bool = False) -> None:
        """See to it that a rollback ends in ``network_id``, and end it at a limit.

        NetworkManager restores what was active with the settings of that activation.  If the
        stored profile was changed since then (its priority, or by ``nmcli``), it refuses its own
        restored connection ("The connection was modified since activation") and does not try
        again: a station with one known network would stay offline.  With ``any_network``
        another connected Wi-Fi network ends the way back too.
        """
        deadline = time.monotonic() + min(_RETURN_LIMIT_S, float(self.trial_timeout_s))
        attempts = 0
        while (left := deadline - time.monotonic()) > 0:
            try:
                async with asyncio.timeout(left):
                    active = await self.backend.active_wifi_profile()
                    if active == network_id or (any_network and active is not None):
                        return
                    if not await self.backend.is_wifi_profile_active_or_activating(network_id):
                        if attempts == _RETURN_ATTEMPTS:
                            break
                        attempts += 1
                        log.warning(
                            "network_helper.return_to_previous",
                            network_id=network_id,
                            attempt=attempts,
                        )
                        await self.backend.activate_wifi_profile(network_id)
            except NetworkManagerUnavailableError, ProfileNotFoundError:
                break  # nobody to ask, or nothing to go back to
            except Exception as exc:
                log.warning("network_helper.return_retried", error=type(exc).__name__)
            await asyncio.sleep(_RETURN_POLL_INTERVAL_S)
        log.warning("network_helper.return_failed", network_id=network_id)

    async def _return_after_restart(self, trial: network.WifiTrial) -> None:
        """Go back after a trial whose rollback this process did not see begin.

        What was active before the trial is not in the state file.  It is the profile the trial
        was to replace, or else the one connected last; NetworkManager may have chosen another.
        """
        try:
            radio = await self.backend.get_radio_state()
            previous = trial.replaces_network_id or await self.backend.last_used_wifi_profile(
                exclude=trial.network_id
            )
        except Exception as exc:
            log.warning("network_helper.return_skipped", error=type(exc).__name__)
            return
        if radio.wifi.enabled and previous is not None:
            await self._return_to(previous, any_network=True)

    async def _finish_recovered_trial(
        self,
        trial: network.WifiTrial,
        *,
        connected: bool,
        active_checkpoints: Sequence[str],
    ) -> None:
        if connected:
            finished = await self._commit_trial(trial, checkpoints=active_checkpoints)
        else:
            if not active_checkpoints:
                await self._cleanup_orphan_replacement(trial)
                await self._return_after_restart(trial)
            finished = trial.model_copy(
                update={
                    "outcome": "rolled_back",
                    "reason": "timeout",
                    "finished_at": self._clock(),
                }
            )
        self._last_trial = finished
        self._state_store.save(finished)
        log.info(
            "network_helper.trial_finished",
            network_id=finished.network_id,
            outcome=finished.outcome,
            reason=finished.reason,
        )

    async def _monitor_recovered_trial(
        self,
        *,
        trial: network.WifiTrial,
    ) -> None:
        unreachable_since: float | None = None
        try:
            while True:
                call_started = time.monotonic()
                if unreachable_since is not None:
                    call_budget = max(
                        0.05,
                        float(self.trial_timeout_s) - (call_started - unreachable_since),
                    )
                else:
                    call_budget = float(self.trial_timeout_s)

                checkpoints: list[str] | None = None
                connected: bool | None = None
                try:
                    async with asyncio.timeout(call_budget):
                        checkpoints = await self.backend.list_active_checkpoints()
                        connected = await self.backend.is_wifi_profile_connected(trial.network_id)
                except Exception:
                    checkpoints = None
                    connected = None

                if checkpoints is not None and connected is not None:
                    unreachable_since = None
                    if not checkpoints or connected:
                        await self._finish_recovered_trial(
                            trial,
                            connected=connected,
                            active_checkpoints=checkpoints,
                        )
                        return
                else:
                    if unreachable_since is None:
                        unreachable_since = call_started
                    if time.monotonic() - unreachable_since >= float(self.trial_timeout_s):
                        self._mark_trial_rolled_back(trial)
                        return

                await asyncio.sleep(_RECOVERY_POLL_INTERVAL_S)
        except asyncio.CancelledError:
            raise

    @property
    def last_trial(self) -> network.WifiTrial | None:
        """The latest connection trial, if any."""
        return self._last_trial

    def _is_trial_running(self) -> bool:
        return self._last_trial is not None and self._last_trial.outcome == "running"

    def _require_no_trial_running(self) -> None:
        if self._is_trial_running():
            raise TrialRunningError()

    async def wait_for_trial_completion(self) -> None:
        """Await any currently running background trial monitor (for tests/shutdown)."""
        if self._trial_task is not None:
            await self._trial_task

    async def shutdown(self) -> None:
        """Cancel any active trial monitor cleanly during daemon shutdown."""
        if self._trial_task is not None and not self._trial_task.done():
            self._trial_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._trial_task

    # --- Operations --------------------------------------------------------------

    async def status(self) -> network.NetworkStatus:
        """Read current uplink, Wi-Fi radio state, and last trial outcome."""
        state = await self.backend.get_radio_state()
        return network.NetworkStatus(
            uplink=state.uplink,
            wifi=state.wifi,
            last_trial=self._last_trial,
        )

    async def update_wifi(self, args: network.UpdateWifiArgs) -> network.WifiRadio:
        """Switch the Wi-Fi radio or set the regulatory country."""
        async with self._write_lock:
            self._require_no_trial_running()
            if args.enabled is False and not args.confirm:
                state = await self.backend.get_radio_state()
                if state.wifi_connected_or_connecting and not state.ethernet_up:
                    raise LastUplinkError()
            if "country" in args.model_fields_set and args.country is not None:
                await self.backend.set_wifi_country(args.country)
            if "enabled" in args.model_fields_set and args.enabled is not None:
                await self.backend.set_wifi_enabled(args.enabled)
                return await self._settled_radio(args.enabled)
            return (await self.backend.get_radio_state()).wifi

    async def _settled_radio(self, enabled: bool) -> network.WifiRadio:
        """Return the radio once it shows *enabled*, or as it is after the settle limit."""
        deadline = time.monotonic() + _RADIO_SETTLE_LIMIT_S
        while True:
            radio = (await self.backend.get_radio_state()).wifi
            if radio.enabled is enabled or time.monotonic() >= deadline:
                return radio
            await asyncio.sleep(_RADIO_SETTLE_POLL_INTERVAL_S)

    async def scan(self) -> network.ScanResult:
        """Scan for visible Wi-Fi networks (allowed while a trial runs)."""
        items = await self.backend.scan_wifi()
        return network.ScanResult(items=items)

    async def list_networks(self) -> network.NetworkList:
        """List known Wi-Fi client profiles (allowed while a trial runs)."""
        items = await self.backend.list_wifi_profiles()
        return network.NetworkList(items=items)

    async def add_network(self, args: network.AddNetworkArgs) -> network.KnownWifiNetwork:
        """Store a new Wi-Fi client profile without activating it."""
        async with self._write_lock:
            self._require_no_trial_running()
            return await self.backend.add_wifi_profile(
                ssid=args.ssid,
                password=args.password,
                hidden=args.hidden,
                priority=args.priority,
            )

    async def update_network(self, args: network.UpdateNetworkArgs) -> network.NetworkUpdated:
        """Update a known Wi-Fi client profile.

        If ``password`` is changed on the currently active profile, never edit
        it in place (ADR-0048 §2.4): create a checkpoint, add a replacement
        profile, trial it, and delete the old profile only on success.
        """
        async with self._write_lock:
            self._require_no_trial_running()
            existing = await self.backend.get_wifi_profile(args.network_id)
            update_password = "password" in args.model_fields_set

            if update_password and existing.active:
                checkpoint_id = await self.backend.create_wifi_checkpoint(
                    rollback_timeout_s=self.trial_timeout_s,
                    delete_new_connections=True,
                )
                try:
                    replacement = await self.backend.clone_wifi_profile(
                        existing.id,
                        password=args.password,
                        hidden=args.hidden,
                        priority=args.priority,
                    )
                except Exception:
                    with contextlib.suppress(Exception):
                        await self.backend.rollback_checkpoint(checkpoint_id)
                    raise
                trial = await self._start_trial(
                    network_id=replacement.id,
                    ssid=replacement.ssid,
                    replaces_network_id=existing.id,
                    checkpoint_id=checkpoint_id,
                )
                return network.NetworkUpdated(trial=trial)

            updated = await self.backend.update_wifi_profile(
                args.network_id,
                update_password=update_password,
                password=args.password,
                hidden=args.hidden,
                priority=args.priority,
            )
            return network.NetworkUpdated(network=updated)

    async def remove_network(self, args: network.RemoveNetworkArgs) -> network.Removed:
        """Remove a known Wi-Fi client profile, guarding the station's only uplink."""
        async with self._write_lock:
            self._require_no_trial_running()
            existing = await self.backend.get_wifi_profile(args.network_id)
            if not args.confirm:
                in_use = existing.active or (
                    await self.backend.is_wifi_profile_active_or_activating(args.network_id)
                )
                if in_use:
                    state = await self.backend.get_radio_state()
                    if not state.ethernet_up:
                        raise LastUplinkError()
            await self.backend.remove_wifi_profile(args.network_id)
            return network.Removed()

    async def connect(self, args: network.ConnectArgs) -> network.WifiTrial:
        """Start a checkpoint-guarded connection trial for a known Wi-Fi client profile."""
        async with self._write_lock:
            self._require_no_trial_running()
            target = await self.backend.get_wifi_profile(args.network_id)
            checkpoint_id = await self.backend.create_wifi_checkpoint(
                rollback_timeout_s=self.trial_timeout_s,
                delete_new_connections=True,
            )
            return await self._start_trial(
                network_id=target.id,
                ssid=target.ssid,
                replaces_network_id=None,
                checkpoint_id=checkpoint_id,
            )

    # --- Checkpoint trial orchestration ------------------------------------------

    async def _start_trial(
        self,
        *,
        network_id: str,
        ssid: str,
        replaces_network_id: str | None,
        checkpoint_id: str,
    ) -> network.WifiTrial:
        prev_trial = self._last_trial
        trial = network.WifiTrial(
            network_id=network_id,
            replaces_network_id=replaces_network_id,
            ssid=ssid,
            outcome="running",
            reason=None,
            started_at=self._clock(),
            finished_at=None,
        )
        self._last_trial = trial
        self._state_store.save(trial)
        previous: str | None = None
        try:
            previous = await self.backend.active_wifi_profile()
            await self.backend.activate_wifi_profile(network_id)
        except Exception:
            with contextlib.suppress(Exception):
                await self.backend.rollback_checkpoint(checkpoint_id)
            if previous is not None:
                await self._return_to(previous)
            self._last_trial = prev_trial
            if prev_trial is not None:
                self._state_store.save(prev_trial)
            else:
                self._state_store.clear()
            raise

        self._trial_task = asyncio.create_task(
            self._monitor_trial(trial=trial, checkpoint_id=checkpoint_id, previous=previous),
            name=f"wifi-trial-{network_id}",
        )
        return trial

    async def _maybe_cleanup_orphan_after_rollback(self, trial: network.WifiTrial) -> None:
        """Clean up an unused replacement profile if NM confirms no Wi-Fi checkpoint remains."""
        if trial.replaces_network_id is None:
            return
        try:
            checkpoints = await self.backend.list_active_checkpoints()
        except Exception:
            return
        if not checkpoints:
            await self._cleanup_orphan_replacement(trial)

    async def _monitor_trial(
        self, *, trial: network.WifiTrial, checkpoint_id: str, previous: str | None
    ) -> None:
        try:
            result = await self.backend.wait_for_wifi_activation(
                trial.network_id,
                timeout_s=float(self.trial_timeout_s),
            )
            if result.connected:
                finished = await self._commit_trial(trial, checkpoints=(checkpoint_id,))
                if finished.outcome == "rolled_back":
                    await self._maybe_cleanup_orphan_after_rollback(trial)
            else:
                with contextlib.suppress(Exception):
                    await self.backend.rollback_checkpoint(checkpoint_id)
                await self._maybe_cleanup_orphan_after_rollback(trial)
                finished = trial.model_copy(
                    update={
                        "outcome": "rolled_back",
                        "reason": result.reason or "timeout",
                        "finished_at": self._clock(),
                    }
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("network_helper.trial_monitor_failed", error=type(exc).__name__)
            with contextlib.suppress(Exception):
                await self.backend.rollback_checkpoint(checkpoint_id)
            await self._maybe_cleanup_orphan_after_rollback(trial)
            finished = trial.model_copy(
                update={
                    "outcome": "rolled_back",
                    "reason": "timeout",
                    "finished_at": self._clock(),
                }
            )

        # Before the outcome is reported: until then no other write can come between.
        if finished.outcome == "rolled_back" and previous is not None:
            await self._return_to(previous)

        self._last_trial = finished
        self._state_store.save(finished)
        log.info(
            "network_helper.trial_finished",
            network_id=finished.network_id,
            outcome=finished.outcome,
            reason=finished.reason,
        )
