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
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import structlog
from pydantic import ValidationError
from silvasonic.core.schemas import network
from silvasonic.network_helper.backend import (
    DEFAULT_TRIAL_TIMEOUT_S,
    LastUplinkError,
    NetworkManagerBackend,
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

    def load_raw(self) -> network.WifiTrial | None:
        """Load the persisted trial record as stored on disk, or ``None`` if absent/corrupt."""
        if self.path is None or not self.path.exists():
            return None
        try:
            return network.WifiTrial.model_validate_json(self.path.read_text(encoding="utf-8"))
        except (OSError, ValidationError) as exc:
            log.warning("network_helper.state_load_failed", error=type(exc).__name__)
            return None

    def load(self, *, now: datetime | None = None) -> network.WifiTrial | None:
        """Load the persisted trial outcome, converting a stale ``running`` trial offline.

        For live daemon startups, :meth:`NetworkHelperService.reconcile_startup_trial`
        uses :meth:`load_raw` and checks NetworkManager's active checkpoints first
        so a quick restart does not break the write lock while a checkpoint lives.
        """
        trial = self.load_raw()
        if trial is not None and trial.outcome == "running":
            finished = now if now is not None else datetime.now(UTC)
            trial = trial.model_copy(
                update={
                    "outcome": "rolled_back",
                    "reason": "timeout",
                    "finished_at": finished,
                }
            )
            self.save(trial)
        return trial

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


_RECOVERY_POLL_INTERVAL_S = 0.2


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
        self._last_trial: network.WifiTrial | None = self._state_store.load_raw()
        self._trial_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()

    async def reconcile_startup_trial(self) -> None:
        """Reconcile a persisted ``running`` trial against NetworkManager on startup.

        - If NetworkManager still holds an active checkpoint (quick daemon
          restart during an in-flight trial), keep ``outcome == "running"`` so
          the write lock stays intact until the trial finishes or rolls back,
          and spawn a background monitor task to track completion.
        - If NetworkManager reports no active checkpoints, resolve immediately
          (``connected`` if the target profile is active, else ``rolled_back``).
        - If NetworkManager is temporarily unreachable on startup, stay
          ``running`` only while ``started_at + trial_timeout_s`` is still in
          the future; otherwise resolve immediately as ``rolled_back / timeout``.
        """
        trial = self._last_trial
        if trial is None or trial.outcome != "running":
            return

        now = self._clock()
        elapsed = (now - trial.started_at).total_seconds()
        checkpoints: list[str] | None
        try:
            checkpoints = await self.backend.list_active_checkpoints()
        except Exception:
            checkpoints = None

        if checkpoints is not None:
            if not checkpoints:
                await self._finish_recovered_trial(trial)
                return
            remaining_s = (
                max(
                    0.5,
                    min(
                        float(self.trial_timeout_s), float(self.trial_timeout_s) - max(0.0, elapsed)
                    ),
                )
                + 1.0
            )
            self._trial_task = asyncio.create_task(
                self._monitor_recovered_trial(trial=trial, remaining_s=remaining_s),
                name=f"wifi-trial-recovery-{trial.network_id}",
            )
            return

        if elapsed >= self.trial_timeout_s:
            self._mark_trial_rolled_back(trial)
            return

        remaining_s = max(
            0.5, min(float(self.trial_timeout_s), float(self.trial_timeout_s) - max(0.0, elapsed))
        )
        self._trial_task = asyncio.create_task(
            self._monitor_recovered_trial(trial=trial, remaining_s=remaining_s),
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

    async def _finish_recovered_trial(
        self,
        trial: network.WifiTrial,
        *,
        active_checkpoints: list[str] | None = None,
    ) -> None:
        connected = False
        try:
            state = await self.backend.get_radio_state()
            connected = (
                state.wifi.link is not None and state.wifi.link.network_id == trial.network_id
            )
        except Exception:
            connected = False

        if connected:
            for cp_id in active_checkpoints or ():
                with contextlib.suppress(Exception):
                    await self.backend.destroy_checkpoint(cp_id)
            if trial.replaces_network_id is not None:
                with contextlib.suppress(Exception):
                    await self.backend.remove_wifi_profile(trial.replaces_network_id)
            finished = trial.model_copy(
                update={
                    "outcome": "connected",
                    "reason": None,
                    "finished_at": self._clock(),
                }
            )
        else:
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
        remaining_s: float,
    ) -> None:
        deadline = time.monotonic() + remaining_s
        try:
            while time.monotonic() < deadline:
                checkpoints: list[str] | None
                try:
                    checkpoints = await self.backend.list_active_checkpoints()
                except Exception:
                    checkpoints = None

                if checkpoints is not None:
                    if not checkpoints:
                        await self._finish_recovered_trial(trial)
                        return
                    try:
                        state = await self.backend.get_radio_state()
                        if (
                            state.wifi.link is not None
                            and state.wifi.link.network_id == trial.network_id
                        ):
                            await self._finish_recovered_trial(
                                trial, active_checkpoints=checkpoints
                            )
                            return
                    except Exception:
                        pass

                sleep_for = min(_RECOVERY_POLL_INTERVAL_S, deadline - time.monotonic())
                if sleep_for <= 0:
                    break
                await asyncio.sleep(sleep_for)
        except asyncio.CancelledError:
            raise
        await self._finish_recovered_trial(trial)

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
                if (
                    state.uplink is not None
                    and state.uplink.type == "wifi"
                    and not state.ethernet_up
                ):
                    raise LastUplinkError()
            if "country" in args.model_fields_set and args.country is not None:
                await self.backend.set_wifi_country(args.country)
            if "enabled" in args.model_fields_set and args.enabled is not None:
                await self.backend.set_wifi_enabled(args.enabled)
            return (await self.backend.get_radio_state()).wifi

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
                    replacement = await self.backend.add_wifi_profile(
                        ssid=existing.ssid,
                        password=args.password,
                        hidden=args.hidden if args.hidden is not None else existing.hidden,
                        priority=args.priority if args.priority is not None else existing.priority,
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
            if existing.active and not args.confirm:
                state = await self.backend.get_radio_state()
                if (
                    state.uplink is not None
                    and state.uplink.type == "wifi"
                    and not state.ethernet_up
                ):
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
        try:
            await self.backend.activate_wifi_profile(network_id)
        except Exception:
            with contextlib.suppress(Exception):
                await self.backend.rollback_checkpoint(checkpoint_id)
            raise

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
        self._trial_task = asyncio.create_task(
            self._monitor_trial(trial=trial, checkpoint_id=checkpoint_id),
            name=f"wifi-trial-{network_id}",
        )
        return trial

    async def _monitor_trial(self, *, trial: network.WifiTrial, checkpoint_id: str) -> None:
        try:
            result = await self.backend.wait_for_wifi_activation(
                trial.network_id,
                timeout_s=float(self.trial_timeout_s),
            )
            if result.connected:
                await self.backend.destroy_checkpoint(checkpoint_id)
                if trial.replaces_network_id is not None:
                    with contextlib.suppress(Exception):
                        await self.backend.remove_wifi_profile(trial.replaces_network_id)
                finished = trial.model_copy(
                    update={
                        "outcome": "connected",
                        "reason": None,
                        "finished_at": self._clock(),
                    }
                )
            else:
                with contextlib.suppress(Exception):
                    await self.backend.rollback_checkpoint(checkpoint_id)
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
