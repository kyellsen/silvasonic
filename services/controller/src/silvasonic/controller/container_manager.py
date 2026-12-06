"""Container lifecycle manager for Tier 2 services (ADR-0013).

Provides a high-level API for managing Tier 2 containers via the
``SilvasonicPodmanClient``.  All operations are synchronous (blocking)
and should be called via ``asyncio.to_thread()`` from async code.

**An unknown answer is never "nothing there".**  A listing that fails raises
(``list_managed``); an inspect that fails skips the start in this cycle
instead of creating over a container that may run.  A container that a
timed-out create may have left behind in ``created`` (or ``configured``)
with its current config is started, unless this process is sending it a
create or start right now: nobody else would.  If that start timed out
and the container is older than ``IN_PROGRESS_S``, the next cycle replaces
it instead of trying the same start again.  One in ``initialized`` or
``stopping`` is left alone for ``IN_PROGRESS_S`` after its creation, so it
is not killed in the middle of its start; after that it counts as stuck and
is replaced.

**A start that could not be tried is not a start.**  ``sync_state`` returns
the names whose start was deferred (Podman not connected or unreachable,
the inspect failed, a start in progress, a request that timed out), so the start
backoff does not count a short run for a container that never ran.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import structlog
from podman.errors import APIError as _APIError
from podman.errors import NotFound as _NotFound
from silvasonic.controller.container_spec import (
    KEEP_HOST_GROUPS,
    Tier2ServiceSpec,
    runtime_labels,
    without_optional_mounts,
)
from silvasonic.controller.podman_client import (
    PodmanUnavailableError,
    SilvasonicPodmanClient,
    container_info,
    created_age_s,
    exit_reason,
    is_connection_failure,
    is_timeout,
)
from silvasonic.controller.worker_registry import SYSTEM_WORKERS

log = structlog.get_logger()

#: Seconds after its creation that a half-started container is left alone.
IN_PROGRESS_S = 120.0
#: States a container passes through while Podman creates, starts or stops it.
_IN_PROGRESS_STATES = frozenset({"created", "configured", "initialized", "stopping"})
#: Of those, the states of a container that nobody has sent a start yet.
_NEVER_STARTED_STATES = frozenset({"created", "configured"})
#: Services ``sync_state`` handles after the others (the Recorders) are started.
_WORKER_SERVICES = frozenset(worker.name for worker in SYSTEM_WORKERS)


class ContainerManager:
    """Manage Tier 2 container lifecycle via Podman (ADR-0013).

    All methods are synchronous — call via ``asyncio.to_thread()``.
    """

    def __init__(
        self,
        podman_client: SilvasonicPodmanClient,
        owner_profile: str = "controller",
    ) -> None:
        """Initialize with a Podman client instance.

        Args:
            podman_client: Connected Podman client.
            owner_profile: Label value for ``io.silvasonic.owner``.
                Defaults to ``"controller"`` (production).  Tests pass
                a unique value to isolate test containers.
        """
        self._podman = podman_client
        self._owner_profile = owner_profile
        # Names whose start was deferred during the current ``sync_state``
        self._deferred_starts: set[str] = set()
        # Names whose start of a container left in ``created`` timed out
        self._timed_out_starts: set[str] = set()

    def start(self, spec: Tier2ServiceSpec) -> dict[str, object] | None:
        """Start a Tier 2 container from a spec.

        Returns container info dict on success, None on failure.  A start
        that was deferred (see the module docstring) is noted for
        ``sync_state`` to return.
        """
        info, deferred = self._start(spec)
        if deferred:
            self._deferred_starts.add(spec.name)
        return info

    def _start(self, spec: Tier2ServiceSpec) -> tuple[dict[str, object] | None, bool]:
        """Start a container from ``spec``.

        Returns:
            The container's info, or ``None`` when it was not started; and
            whether the start was deferred: not tried, or its answer is
            unknown (see the module docstring).
        """
        if not self._podman.is_connected:
            log.warning("container_manager.start.not_connected")
            return None, True

        # Check if container already exists
        try:
            existing, ended, age_s = self._inspect(spec.name)
        except PodmanUnavailableError as e:
            # Unknown, not absent: creating now could collide with one that runs
            log.warning(
                "container_manager.start.inspect_failed", name=spec.name, error=str(e)[:200]
            )
            return None, True
        if existing is not None:
            status = existing.get("status", "")
            if status == "running":
                log.info(
                    "container_manager.start.already_running",
                    name=spec.name,
                )
                return existing, False
            labels = existing.get("labels", {})
            current = isinstance(labels, dict) and (
                labels.get("io.silvasonic.config_hash") == spec.config_hash
            )
            young = age_s is not None and 0 <= age_s < IN_PROGRESS_S
            refused = False
            # A start in flight from this process waits like any start in
            # progress; an old one whose start timed out before is replaced
            # below instead of being sent the same start again.
            if (
                status in _NEVER_STARTED_STATES
                and current
                and not self._podman.is_starting(spec.name)
                and (spec.name not in self._timed_out_starts or young)
            ):
                info, deferred = self._start_created(spec, age_s)
                if info is not None or deferred:
                    return info, deferred
                refused = True
                # Refused (a mount source gone with the tmpfs after a reboot,
                # say): sending the same start again would fail every cycle.
                # Replaced below, and the fresh create may go without the
                # optional mount.
            if status in _IN_PROGRESS_STATES and young and age_s is not None and not refused:
                log.info(
                    "container_manager.start.in_progress",
                    name=spec.name,
                    status=status,
                    age_s=round(age_s, 1),
                )
                return None, True

            # Container exists but is not running (exited/dead) — remove
            # and fall through to recreate.  This prevents restart loops
            # when a Recorder crashes.
            log.info(
                "container_manager.start.replacing_exited",
                name=spec.name,
                status=status,
                **ended,
            )
            self._timed_out_starts.discard(spec.name)
            self.stop_and_remove(spec.name)

        try:
            spec = self._ensure_mount_dirs(spec)
            # Ensure the owner label matches this manager's identity (test isolation).
            spec.labels["io.silvasonic.owner"] = self._owner_profile
            container = self._create_and_start(spec)

            log.info(
                "container_manager.started",
                name=spec.name,
                image=spec.image,
                memory_limit=spec.memory_limit,
                oom_score_adj=spec.oom_score_adj,
            )

            return container_info(container), False
        except Exception as e:
            log.exception(
                "container_manager.start.failed", name=spec.name, error_type=type(e).__name__
            )
            return None, _unknown_outcome(e)

    def _create_and_start(self, spec: Tier2ServiceSpec) -> object:
        """Create and start ``spec``; a refused start is tried once without optional mounts.

        Podman refuses a bind mount whose source is missing on the host,
        which the Controller cannot see from its container: the runtime
        directory may have been made anew since the Controller started.  A
        status file must never keep a Recorder from recording (ADR-0041 §5),
        so the start is repeated without it.  A start whose outcome is
        unknown (a timeout) is not repeated: Podman may still be starting it.
        """
        try:
            return self._podman.create_and_start(**self._build_run_kwargs(spec))
        except Exception as e:
            if _unknown_outcome(e) or not any(m.optional for m in spec.mounts):
                raise
            log.warning(
                "container_manager.start_without_optional_mounts",
                name=spec.name,
                error_type=type(e).__name__,
                error=str(e),
            )
        return self._podman.create_and_start(
            **self._build_run_kwargs(without_optional_mounts(spec))
        )

    def _start_created(
        self, spec: Tier2ServiceSpec, age_s: float | None
    ) -> tuple[dict[str, object] | None, bool]:
        """Send the start a container left in ``created`` never got.

        Its mount directories are made first, as for a fresh start: a tmpfs
        is empty after a reboot.  One whose optional mount cannot be made is
        not started (the caller replaces it, without the mount).

        Returns:
            As :meth:`_start`; ``(None, False)`` for a start that was refused
            and may be replaced.
        """
        log.info(
            "container_manager.start.starting_created",
            name=spec.name,
            age_s=None if age_s is None else round(age_s, 1),
        )
        try:
            if self._ensure_mount_dirs(spec) is not spec:
                return None, False
            container = self._podman.start_existing(spec.name)
        except Exception as e:
            timed_out = is_timeout(e)
            if timed_out:
                self._timed_out_starts.add(spec.name)
            log.warning(
                "container_manager.start.failed",
                name=spec.name,
                error_type=type(e).__name__,
                timed_out=timed_out,
            )
            return None, _unknown_outcome(e)
        self._timed_out_starts.discard(spec.name)
        log.info("container_manager.started", name=spec.name, image=spec.image, created=True)
        return container_info(container), False

    @staticmethod
    def _ensure_mount_dirs(spec: Tier2ServiceSpec) -> Tier2ServiceSpec:
        """Create bind-mount source directories on the host if needed.

        Returns the spec to start: without an optional mount whose directory
        cannot be made.  Its parent is never created: a missing runtime
        directory means the Controller does not share it with the host, and
        a directory made here would be the Controller's alone.

        Raises:
            OSError: a required mount's directory cannot be made.
        """
        kept = []
        for mount_spec in spec.mounts:
            mkdir_path = Path(mount_spec.controller_source or mount_spec.source)
            if not mount_spec.read_only and not mkdir_path.exists():
                try:
                    mkdir_path.mkdir(parents=not mount_spec.optional, exist_ok=True)
                except OSError as exc:
                    if not mount_spec.optional:
                        raise
                    log.warning(
                        "container_manager.optional_mount_skipped",
                        path=str(mkdir_path),
                        name=spec.name,
                        error=str(exc),
                    )
                    continue
                log.info(
                    "container_manager.mkdir",
                    path=str(mkdir_path),
                    name=spec.name,
                )
            kept.append(mount_spec)
        if len(kept) == len(spec.mounts):
            return spec
        return without_optional_mounts(spec)

    @staticmethod
    def _build_run_kwargs(spec: Tier2ServiceSpec) -> dict[str, object]:
        """Build ``podman.containers.create()`` kwargs from a Tier2ServiceSpec."""
        # Use 'volumes' instead of 'mounts' to pass SELinux/rootless ownership relabeling ('z')
        # podman-py API translates 'ro,z' strictly as a single invalid option to the backend.
        # For read_only mounts, the host directory should already be labeled appropriately
        # by the producer container ('z'), so 'ro' alone is sufficient and avoids the 500 error.
        volumes = {}
        for m in spec.mounts:
            mode = "ro" if m.read_only else "z"
            volumes[m.source] = {"bind": m.target, "mode": mode}

        kwargs: dict[str, object] = {
            "image": spec.image,
            "name": spec.name,
            "detach": True,
            "network_mode": "bridge",
            "networks": {spec.network: {}},
            "environment": spec.environment,
            # The runtime directory's host path is not hashed; the label keeps it.
            "labels": {**spec.labels, **runtime_labels(spec)},
            "volumes": volumes,
            "privileged": spec.privileged,
            "restart_policy": {
                "Name": spec.restart_policy.name,
                "MaximumRetryCount": spec.restart_policy.max_retry_count,
            },
            # Resource Limits (ADR-0020)
            "mem_limit": spec.memory_limit,
            "cpu_quota": int(spec.cpu_limit * 100_000),
            "oom_score_adj": spec.oom_score_adj,
        }

        # Only pass devices/group_add when non-empty; podman-py
        # crashes with TypeError if either is None.
        if spec.devices:
            kwargs["devices"] = spec.devices
        if spec.group_add == [KEEP_HOST_GROUPS]:
            # The CLI turns `--group-add keep-groups` into this annotation for
            # crun. The API takes the word for a group name and fails at start.
            kwargs["annotations"] = {"run.oci.keep_original_groups": "1"}
        elif spec.group_add:
            kwargs["group_add"] = spec.group_add

        return kwargs

    def stop(self, name: str, timeout: int = 10) -> bool:
        """Stop a container by name (SIGTERM → wait → force-kill).

        Returns True if stopped, False on error.
        """
        if not self._podman.is_connected:
            return False

        try:
            container = self._podman.containers.get(name)
            container.stop(timeout=timeout)
            log.info("container_manager.stopped", name=name)
            return True
        except _NotFound:
            log.info("container_manager.stop.already_gone", name=name)
            return True
        except json.JSONDecodeError, _APIError:
            # podman-py raises JSONDecodeError when the container exits
            # before the stop response arrives (304 with empty body).
            # APIError may also occur in similar race conditions.
            # In both cases the container is effectively stopped.
            log.info("container_manager.stop.race_ok", name=name)
            return True
        except Exception as e:
            log.warning("container_manager.stop.failed", name=name, error_type=type(e).__name__)
            return False

    def remove(self, name: str) -> bool:
        """Remove a stopped container.

        Returns True if removed, False on error.
        """
        if not self._podman.is_connected:
            return False

        try:
            container = self._podman.containers.get(name)
            container.remove(force=True)
            log.info("container_manager.removed", name=name)
            return True
        except _NotFound:
            log.info("container_manager.remove.already_gone", name=name)
            return True
        except _APIError:
            # Container may still be transitioning from 'stopping' → retry once
            time.sleep(2)
            try:
                container = self._podman.containers.get(name)
                container.remove(force=True)
                log.info("container_manager.removed", name=name)
                return True
            except _NotFound:
                log.info("container_manager.remove.already_gone", name=name)
                return True
            except Exception as retry_err:
                log.warning(
                    "container_manager.remove.failed",
                    name=name,
                    error_type=type(retry_err).__name__,
                )
                return False
        except Exception as e:
            log.warning("container_manager.remove.failed", name=name, error_type=type(e).__name__)
            return False

    def stop_and_remove(self, name: str, timeout: int = 10) -> bool:
        """Stop and remove a container (teardown lifecycle).

        Combines ``stop()`` and ``remove()`` into a single idempotent
        operation.  Returns True if the container is gone afterwards.
        """
        self.stop(name, timeout=timeout)
        return self.remove(name)

    def get(self, name: str) -> dict[str, object] | None:
        """Get container info by name, or None if Podman says there is none.

        No production code calls it (the tests do).

        Raises:
            PodmanUnavailableError: Not connected, or the inspect failed or
                timed out: whether the container exists is unknown.
        """
        return self._inspect(name)[0]

    def _inspect(
        self, name: str
    ) -> tuple[dict[str, object] | None, dict[str, object], float | None]:
        """Container info by name, why it ended, and seconds since its creation.

        One inspect call serves all three; ``(None, {}, None)`` if Podman says
        there is no such container.

        Raises:
            PodmanUnavailableError: Not connected, or the inspect failed or
                timed out: whether the container exists is unknown.
        """
        if not self._podman.is_connected:
            msg = "not connected"
            raise PodmanUnavailableError(msg)

        try:
            container = self._podman.containers.get(name)
            return container_info(container), exit_reason(container), created_age_s(container)
        except _NotFound:
            return None, {}, None
        except Exception as e:
            log.warning("container_manager.get.failed", name=name, error_type=type(e).__name__)
            raise PodmanUnavailableError(str(e)) from e

    def list_managed(self) -> list[dict[str, object]]:
        """List the running containers owned by this Controller.

        Raises:
            PodmanUnavailableError: The listing failed or timed out, or Podman
                is not connected.  What runs is then unknown; it is never
                taken for "nothing runs".
        """
        return self._podman.list_containers_or_raise(
            label=f"io.silvasonic.owner={self._owner_profile}",
        )

    def sync_state(
        self,
        desired: list[Tier2ServiceSpec],
        actual: list[dict[str, object]],
    ) -> set[str]:
        """Synchronize desired vs. actual container state (ADR-0017).

        - Start containers that are desired but not running.
        - Stop containers that are running but not desired.
        - Restart containers whose config_hash has drifted.
        - Adopt containers that are already running and desired.

        Order: every spec that is not a worker (the Recorders) first, then
        the workers, then the orphans.  A worker whose stop takes its full
        grace period thus never delays a Recorder's start in the same cycle.

        Args:
            desired: Specs for containers that should be running.
            actual: Info dicts for containers currently running.

        Returns:
            The names whose start was deferred (not tried, or its answer
            unknown); the start backoff counts no short run for them.
        """
        desired_specs_by_name = {spec.name: spec for spec in desired}
        actual_containers_by_name = {str(c.get("name", "")): c for c in actual}
        self._deferred_starts = set()

        # Start missing or drifted containers, the Recorders before the workers
        ordered = sorted(
            desired_specs_by_name.items(),
            key=lambda item: item[1].labels.get("io.silvasonic.service", "") in _WORKER_SERVICES,
        )
        for name, spec in ordered:
            actual_container = actual_containers_by_name.get(name)

            if not actual_container:
                log.info("container_manager.starting_missing", name=spec.name)
                self.start(spec)
            else:
                # Type guard for labels dictionary
                labels = actual_container.get("labels", {})
                if not isinstance(labels, dict):
                    labels = {}

                actual_hash = labels.get("io.silvasonic.config_hash", "")

                if actual_hash != spec.config_hash:
                    log.info(
                        "container_manager.restarting_config_drift",
                        name=spec.name,
                        old_hash=actual_hash,
                        new_hash=spec.config_hash,
                    )
                    self.stop_and_remove(name)
                    self.start(spec)
                else:
                    log.debug("container_manager.already_running", name=spec.name)

        # Stop and remove orphaned containers (ADR-0017: immutable → recreate)
        for name in actual_containers_by_name:
            if name not in desired_specs_by_name:
                log.info("container_manager.stopping_orphaned", name=name)
                self.stop_and_remove(name)
        return set(self._deferred_starts)


def _unknown_outcome(exc: BaseException) -> bool:
    """Whether a failed create or start was not tried, or may still have worked.

    A timeout, a connection that failed or no connection at all, also when
    podman-py wraps it in an ``APIError``.  A refusal by Podman (an
    ``APIError`` of its own, ``ImageNotFound``) is a definite failure and
    counts for the backoff.
    """
    return isinstance(exc, PodmanUnavailableError) or is_timeout(exc) or is_connection_failure(exc)
