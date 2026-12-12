"""Pydantic models for Tier 2 container specifications (ADR-0013, ADR-0020).

Defines the complete configuration needed to launch a Tier 2 container
via ``podman.containers.create()``, including resource limits, labels,
mounts, and restart policies.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from silvasonic.controller.worker_registry import BackgroundWorker
from silvasonic.controller.workspace_names import (
    _device_suffix as _device_suffix,
)
from silvasonic.controller.workspace_names import (
    generate_workspace_name as generate_workspace_name,
)
from silvasonic.core.runtime_status import CONTAINER_RUNTIME_PATH, status_dir_name
from silvasonic.core.settings import DEFAULT_DB_PATH, DatabaseSettings


# ---------------------------------------------------------------------------
# Sub-models
# ---------------------------------------------------------------------------
class MountSpec(BaseModel):
    """Bind mount specification (ADR-0009: Zero-Trust mounts)."""

    source: str = Field(..., description="Host path (passed to Podman for spawned container)")
    target: str = Field(..., description="Container path")
    read_only: bool = Field(default=False, description="Mount as read-only (consumer)")
    controller_source: str | None = Field(
        default=None,
        description="Controller-local path for mkdir (maps to host via bind mount)",
    )
    # Not part of ``config_hash``: whether a start may go without the mount
    # does not change the container, and the field was added after
    # containers carrying the hash were running.
    optional: bool = Field(
        default=False,
        exclude=True,
        description="Start without this mount if its directory cannot be made",
    )


class RestartPolicy(BaseModel):
    """Container restart policy (ADR-0013)."""

    name: str = Field(default="on-failure", description="Restart strategy")
    max_retry_count: int = Field(default=5, description="Maximum restart attempts")


#: Workers are restarted by the reconciler only, which holds back one that
#: keeps ending soon after its start (``start_backoff.py``).  Podman's
#: ``on-failure`` would restart it at once, up to five times, before the
#: reconciler sees it gone, and a series of runs that long counts as a long
#: run, so the hold would never apply.  The price: while the Controller is
#: down, an ended worker stays down.
WORKER_RESTART_POLICY = RestartPolicy(name="no", max_retry_count=0)


# ---------------------------------------------------------------------------
# Tier2ServiceSpec
# ---------------------------------------------------------------------------
class Tier2ServiceSpec(BaseModel):
    """Complete specification for a Tier 2 container (ADR-0013, ADR-0020).

    Every field maps directly to a ``podman.containers.create()`` parameter.
    Resource limits (``memory_limit``, ``cpu_limit``, ``oom_score_adj``)
    are **mandatory** per ADR-0020.
    """

    image: str = Field(..., description="Container image (e.g., 'silvasonic-birdnet:latest')")
    name: str = Field(..., description="Container name (e.g., 'silvasonic-birdnet')")
    network: str = Field(..., description="Network name (from SILVASONIC_NETWORK)")
    environment: dict[str, str] = Field(
        default_factory=dict,
        description="Environment variables (Profile Injection, ADR-0013)",
    )
    labels: dict[str, str] = Field(
        default_factory=dict,
        description="Container labels for ownership and reconciliation",
    )
    mounts: list[MountSpec] = Field(
        default_factory=list,
        description="Bind mounts with RO/RW (ADR-0009)",
    )
    devices: list[str] = Field(
        default_factory=list,
        description="Device mappings (e.g., ['/dev/snd:/dev/snd'])",
    )
    group_add: list[str] = Field(
        default_factory=list,
        description="Additional groups by name or GID",
    )
    privileged: bool = Field(
        default=False,
        description="Privileged mode (ADR-0007 §6)",
    )
    restart_policy: RestartPolicy = Field(
        default_factory=RestartPolicy,
        description=(
            "Podman's restart policy. Workers use 'no' (WORKER_RESTART_POLICY): "
            "only the reconciler restarts them."
        ),
    )

    # Resource Limits — MANDATORY (ADR-0020)
    memory_limit: str = Field(..., description="Memory limit (e.g., '512m', '1g')")
    cpu_limit: float = Field(..., description="CPU limit (e.g., 1.0 = 1 core)")
    oom_score_adj: int = Field(..., description="OOM priority (-999=protected, 500=expendable)")

    @property
    def config_hash(self) -> str:
        """Deterministic sha256 hash of the container configuration.

        Excludes labels, enabling the system to detect when a container's
        hardware mapping or environment has drifted (e.g., ALSA index change).

        An optional mount counts by its target alone: its host directory is
        the runtime directory, which ``scripts/compose.py`` may choose anew
        on any start (a fallback, or the return from one).  A running
        container keeps its old mount and at most loses its status file's
        visibility, instead of being recreated with a gap in its recording.
        """
        import hashlib

        data = self.model_dump(exclude={"labels"}, mode="json")
        for mount, dumped in zip(self.mounts, data["mounts"], strict=True):
            if mount.optional:
                del dumped["source"], dumped["controller_source"]
        payload = json.dumps(data, sort_keys=True)
        return hashlib.sha256(payload.encode()).hexdigest()[:12]


# Every Tier 2 container logs structlog JSON (``silvasonic.core.logging``):
# the log forwarder passes each line on with its level and fields, where the
# console renderer's lines would arrive as ``raw`` text.  Fixed, not a setting.
TIER2_DEVELOPMENT_MODE = "false"


# ---------------------------------------------------------------------------
# Runtime directory (ADR-0041 §5)
# ---------------------------------------------------------------------------
#: Set to ``"absent"`` on a container started without its optional runtime
#: mount: it writes no status file the Controller could see, so no watchdog
#: may judge it by one.  A label, so not part of ``config_hash``.
RUNTIME_MOUNT_LABEL = "io.silvasonic.runtime_mount"

#: The runtime directory on the host that a container's runtime mount comes
#: from, as ``SILVASONIC_RUNTIME_HOST_PATH`` named it at the container's
#: create.  ``config_hash`` leaves the mount's host path out (a fallback
#: directory must not recreate a running Recorder), so this label is what
#: says whether a container writes into the directory the Controller reads
#: now.  A label, so not hashed.
RUNTIME_SOURCE_LABEL = "io.silvasonic.runtime_source"

#: The variable that tells a container where its runtime directory is.
RUNTIME_PATH_VARIABLE = "SILVASONIC_RUNTIME_PATH"


def runtime_labels(spec: Tier2ServiceSpec) -> dict[str, str]:
    """The label naming ``spec``'s runtime directory on the host, if it has the mount."""
    for mount in spec.mounts:
        if mount.optional and Path(mount.target).parent == CONTAINER_RUNTIME_PATH:
            return {RUNTIME_SOURCE_LABEL: str(Path(mount.source).parent)}
    return {}


def without_optional_mounts(spec: Tier2ServiceSpec) -> Tier2ServiceSpec:
    """``spec`` without its optional mounts and their variable, labelled as such.

    The copy keeps the desired spec's ``config_hash`` label, so its changed
    environment and mounts never count as drift.
    """
    environment = {k: v for k, v in spec.environment.items() if k != RUNTIME_PATH_VARIABLE}
    return spec.model_copy(
        update={
            "mounts": [m for m in spec.mounts if not m.optional],
            "environment": environment,
            "labels": {**spec.labels, RUNTIME_MOUNT_LABEL: "absent"},
        }
    )


class RuntimeMountConfig(BaseSettings):
    """Where the station's runtime directory is, for the Controller and for Podman.

    Unset, no Tier 2 container gets the directory, and status stays in Redis
    alone: the stage can be turned off by leaving the variables out.
    """

    model_config = SettingsConfigDict(env_prefix="SILVASONIC_")

    #: The directory as the Controller sees it (in its container: the mount).
    RUNTIME_PATH: str | None = None
    #: The same directory on the host, where Podman resolves a mount's source;
    #: unset, the Controller runs on the host and both paths are one.
    RUNTIME_HOST_PATH: str | None = None


@dataclass(frozen=True)
class RuntimePaths:
    """The runtime directory in the Controller's view and in the host's.

    In ``compose.yml`` the Controller runs in a container and sees the
    directory at ``/run/silvasonic`` (``SILVASONIC_RUNTIME_PATH``), while
    Podman resolves a Tier 2 mount's source on the host
    (``SILVASONIC_RUNTIME_HOST_PATH``, ``/run/silvasonic`` on a station or
    ``$XDG_RUNTIME_DIR/silvasonic`` on a developer host).  A Controller on the
    host has one path for both.
    """

    #: The directory as the Controller sees it: where it makes subdirectories.
    local: Path
    #: The directory on the host: what Podman mounts and the label names.
    host: Path

    @classmethod
    def of(cls, local: str | None, host: str | None) -> RuntimePaths | None:
        """The pair from the two settings; one names both, none means no directory."""
        local = local or host
        host = host or local
        if local is None or host is None:
            return None
        return cls(Path(local), Path(host))

    def to_host(self, path: Path) -> Path:
        """``path`` in the Controller's view, as the host names it."""
        return self.host / path.relative_to(self.local)

    def to_local(self, path: Path) -> Path:
        """``path`` on the host, as the Controller sees it.

        The way back from a container's ``io.silvasonic.runtime_source``
        label to the directory the Controller can read (ADR-0041 §5 step 2).
        """
        return self.local / path.relative_to(self.host)


def runtime_status_mount(instance_id: str) -> MountSpec | None:
    """The mount of ``instance_id``'s own runtime subdirectory, or ``None``.

    The container sees only its own subdirectory, read-write, at
    ``/run/silvasonic/<instance_id>``.  The mount is optional: a status file
    is best-effort, and a directory that cannot be made never keeps a
    Recorder from starting (``ContainerManager`` starts it without).
    """
    env = RuntimeMountConfig()
    paths = RuntimePaths.of(env.RUNTIME_PATH, env.RUNTIME_HOST_PATH)
    name = status_dir_name(instance_id)
    if paths is None or name is None:
        return None
    local = paths.local / name
    return MountSpec(
        source=str(paths.to_host(local)),
        target=str(CONTAINER_RUNTIME_PATH / name),
        read_only=False,
        controller_source=str(local),
        optional=True,
    )


def _with_runtime_status(
    instance_id: str, environment: dict[str, str], mounts: list[MountSpec]
) -> None:
    """Give a Tier 2 container its runtime subdirectory, if the station has one."""
    mount = runtime_status_mount(instance_id)
    if mount is None:
        return
    mounts.append(mount)
    environment[RUNTIME_PATH_VARIABLE] = str(CONTAINER_RUNTIME_PATH)


# ---------------------------------------------------------------------------
# Factory: Background Worker
# ---------------------------------------------------------------------------


class WorkerEnvConfig(BaseSettings):
    """Environment-based defaults for Tier 2 background workers."""

    model_config = SettingsConfigDict(env_prefix="SILVASONIC_")

    NETWORK: str = "silvasonic-net"
    WORKSPACE_PATH: str = "/mnt/data/workspace"
    WORKER_WORKSPACE_LOCAL: str | None = None
    REDIS_URL: str = "redis://localhost:6379/0"


def build_worker_spec(
    worker: BackgroundWorker,
    *,
    network: str | None = None,
    workspace_path: str | None = None,
    memory_limit: str | None = None,
    extra_environment: Mapping[str, str] | None = None,
) -> Tier2ServiceSpec:
    """Build a ``Tier2ServiceSpec`` for a singleton background worker.

    Args:
        worker: BackgroundWorker definition from registry.
        network: Override for SILVASONIC_NETWORK.
        workspace_path: Override for SILVASONIC_WORKSPACE_PATH.
        memory_limit: The limit where it follows a choice made at run time
            (the BirdNET worker's model); else the registry's.
        extra_environment: Variables of that choice, added to the worker's own.

    Returns:
        Complete spec ready for ContainerManager.start().
    """
    env = WorkerEnvConfig()
    network = network or env.NETWORK
    workspace_path = workspace_path or env.WORKSPACE_PATH

    container_name = f"silvasonic-{worker.name}"

    # Typical env vars needed by Tier 2 workers
    environment = {
        "SILVASONIC_INSTANCE_ID": worker.name,
        "SILVASONIC_REDIS_URL": env.REDIS_URL,
        "SILVASONIC_DEVELOPMENT_MODE": TIER2_DEVELOPMENT_MODE,
        "SILVASONIC_DB_PATH": str(DEFAULT_DB_PATH),
        **(extra_environment or {}),
    }

    # Every worker pulls its work from the station database (ADR-0018). SQLite
    # needs the directory, not just the file, writable: it keeps its WAL and
    # lock index beside the database (ADR-0037).
    mounts = [
        MountSpec(
            source=str(Path(workspace_path) / "database"),
            target=str(DEFAULT_DB_PATH.parent),
            read_only=False,
            controller_source=str(DatabaseSettings().SILVASONIC_DB_PATH.parent),
        )
    ]

    if worker.needs_recorder_read_access:
        # RO mount of all recorders, mapped to /data/recorder (Processor convention)
        mounts.append(
            MountSpec(
                source=str(Path(workspace_path) / "recorder"),
                target="/data/recorder",
                read_only=True,
                controller_source=str(
                    Path(env.WORKER_WORKSPACE_LOCAL or str(Path(workspace_path) / "recorder"))
                ),
            )
        )

    if worker.needs_own_workspace:
        # RW mount of worker's own workspace, mapped to /data/{worker.name}
        mounts.append(
            MountSpec(
                source=str(Path(workspace_path) / worker.name),
                target=f"/data/{worker.name}",
                read_only=False,
                controller_source=str(
                    Path(env.WORKER_WORKSPACE_LOCAL or str(Path(workspace_path) / worker.name))
                ),
            )
        )

    _with_runtime_status(worker.name, environment, mounts)

    spec = Tier2ServiceSpec(
        image=worker.image,
        name=container_name,
        network=network,
        environment=environment,
        labels={
            "io.silvasonic.tier": "2",
            "io.silvasonic.owner": "controller",
            "io.silvasonic.service": worker.name,
            "io.silvasonic.device_id": worker.name,  # Unique singleton identifier
        },
        mounts=mounts,
        restart_policy=WORKER_RESTART_POLICY,
        memory_limit=memory_limit or worker.memory_limit,
        cpu_limit=worker.cpu_limit,
        oom_score_adj=worker.oom_score_adj,
    )

    spec.labels["io.silvasonic.config_hash"] = spec.config_hash
    return spec
