"""Shared fixtures for system and system_hw_auto / system_hw_manual tests.

These fixtures manage Podman sockets, database containers, and isolated
PostgreSQL and Redis (session-scoped).
- Real ``SilvasonicPodmanClient`` connected to the host Podman socket.
- ``ContainerManager`` with automatic cleanup of test containers.
- Async SQLAlchemy session factory wired to the testcontainers DB.
- Hardware mic config loading from profile YAMLs (env-var driven).
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Generator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import pytest
import structlog
import yaml
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.controller.podman_client import SilvasonicPodmanClient
from silvasonic.core.database.models.system import Module
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.schemas.microphones import MicrophoneProfile as MicProfileSchema
from silvasonic.test_utils.built_images import check_built_images
from silvasonic.test_utils.recorder_binary import (
    NativeRecorderProcess,
    start_mock_recorder,
)
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ._system_helpers import PODMAN_CLI_TIMEOUT_S, PODMAN_REMOVE_TIMEOUT_S, REDIS_IMAGE

log = structlog.get_logger()

# ---------------------------------------------------------------------------
# Podman socket discovery (same pattern as test_crash_recovery.py)
# ---------------------------------------------------------------------------

_DEFAULT_ROOTLESS_SOCKET = f"/run/user/{os.getuid()}/podman/podman.sock"
PODMAN_SOCKET = os.environ.get("SILVASONIC_PODMAN_SOCKET", _DEFAULT_ROOTLESS_SOCKET)


def _podman_info() -> Literal["answers", "absent", "silent"]:
    """Ask the Podman engine once, when the system tests are imported.

    Uses ``podman info`` instead of ``Path.exists()`` because systemd
    socket-activated sockets are invisible to ``stat()`` /
    ``socket.connect()`` — the file lives in kernel space only
    (visible in ``/proc/net/unix`` but not in the filesystem).

    ``absent`` is a machine without Podman or without its socket; ``silent``
    is a Podman that is there and did not answer within its budget.
    """
    try:
        result = subprocess.run(
            ["podman", "info"],
            capture_output=True,
            timeout=PODMAN_CLI_TIMEOUT_S,
        )
    except FileNotFoundError:
        return "absent"
    except subprocess.TimeoutExpired:
        return "silent"
    return "answers" if result.returncode == 0 else "absent"


_PODMAN_INFO = _podman_info()
# Only an absent Podman skips its tests.  A silent one is an error of the run:
# its tests are not skipped, and ``_podman_answered`` fails each of them.
SOCKET_AVAILABLE = _PODMAN_INFO != "absent"


# Unique per pytest-session — appended to container names and labels so that
# parallel test runs and the production stack never interfere with each other.
TEST_RUN_ID = uuid.uuid4().hex[:8]


@pytest.fixture(scope="session", autouse=True)
def _podman_answered() -> None:
    """Fail every test of this directory if Podman was there and did not answer.

    A worker whose ``podman info`` ran into its budget used to count as one
    without a socket and skipped its tests, which a green run does not show.
    """
    if _PODMAN_INFO == "silent":
        pytest.fail(
            f"`podman info` did not answer within {PODMAN_CLI_TIMEOUT_S} s when the system "
            "tests were imported. Podman is installed but busy or hung: an error of this "
            "run, not a missing socket, so the tests are not skipped.",
            pytrace=False,
        )


@pytest.fixture(scope="session", autouse=True)
def _images_of_this_build(_podman_answered: None) -> None:
    """Fail before the first test if the images to start are not this run's build.

    Two gate runs on 2026-12-06 tested an older build under the same name.
    Asks for ``_podman_answered`` so that a silent Podman is named first.
    """
    check_built_images("System tests")


def require_podman_socket() -> None:
    """Skip the test if the Podman socket is not available."""
    if not SOCKET_AVAILABLE:
        pytest.skip(f"Podman socket not found at {PODMAN_SOCKET}")


@pytest.fixture()
def native_recorder(tmp_path: Path) -> Iterator[Callable[..., NativeRecorderProcess]]:
    """Factory fixture starting the native ``silvasonic-recorder`` binary with auto-teardown.

    Every process launched through this fixture is stopped cleanly on teardown,
    even when a test fails mid-run.
    """
    started: list[NativeRecorderProcess] = []

    def _start(**kwargs: Any) -> NativeRecorderProcess:
        base_dir = kwargs.pop("base_dir", tmp_path / f"native-recorder-{len(started)}")
        proc = start_mock_recorder(base_dir, **kwargs)
        started.append(proc)
        return proc

    try:
        yield _start
    finally:
        for proc in reversed(started):
            with contextlib.suppress(Exception):
                proc.stop(timeout=15.0)


@pytest.fixture(scope="session")
def hw_redis() -> Generator[tuple[str, int, str]]:
    """Isolated Redis testcontainer and Podman network for hardware tests.

    Crucial for safety: This ensures system_hw_auto tests cannot accidentally
    (not just system_hw_auto) since conftest.py is imported by the entire
    directory. Using a separate fixture prevents testcontainers from spawning
    Redis multiple times if a test session doesn't need it.s`` so that
    Recorder containers can reach it at ``redis://silvasonic-redis:6379/0``
    within the isolated network.

    Yields ``(host_ip, mapped_port, network_name)`` — the network name is
    needed so the test can attach Recorder containers to the same network.
    """
    hw_network = f"silvasonic-hw-test-{TEST_RUN_ID}"
    container_name = f"silvasonic-redis-hwtest-{TEST_RUN_ID}"

    # Create isolated network for this HW test session
    subprocess.run(
        ["podman", "network", "create", hw_network],
        capture_output=True,
        timeout=PODMAN_CLI_TIMEOUT_S,
    )

    # Force-remove any stale container from a previous interrupted run
    subprocess.run(
        ["podman", "rm", "-f", container_name],
        capture_output=True,
        timeout=PODMAN_REMOVE_TIMEOUT_S,
    )

    # Start Redis with network alias + published port for host access
    result = subprocess.run(
        [
            "podman",
            "run",
            "-d",
            "--name",
            container_name,
            "--network",
            hw_network,
            "--network-alias",
            "silvasonic-redis",
            "-p",
            "6379",  # random host port (Podman syntax)
            "docker.io/library/redis:8-alpine",
            "redis-server",
            "--save",
            "",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.fail(
            f"Failed to start Redis container: exit {result.returncode}\n"
            f"stderr: {result.stderr}\nstdout: {result.stdout}"
        )

    try:
        # Wait for Redis to be ready
        for _ in range(20):
            ping = subprocess.run(
                ["podman", "exec", container_name, "redis-cli", "ping"],
                capture_output=True,
                text=True,
                timeout=PODMAN_CLI_TIMEOUT_S,
            )
            if ping.stdout.strip() == "PONG":
                break
            time.sleep(0.25)

        # Get mapped host port
        port_result = subprocess.run(
            ["podman", "port", container_name, "6379"],
            capture_output=True,
            text=True,
            check=True,
        )
        # Output like "0.0.0.0:12345"
        mapped_port = int(port_result.stdout.strip().split(":")[-1])

        yield ("127.0.0.1", mapped_port, hw_network)
    finally:
        with contextlib.suppress(Exception):
            subprocess.run(
                ["podman", "rm", "-f", container_name],
                capture_output=True,
                timeout=PODMAN_REMOVE_TIMEOUT_S,
            )
        with contextlib.suppress(Exception):
            subprocess.run(
                ["podman", "network", "rm", "-f", hw_network],
                capture_output=True,
                timeout=PODMAN_REMOVE_TIMEOUT_S,
            )


def make_worker_test_spec(
    name: str,
    instance_id: str,
    workspace: Path,
    *,
    network: str,
    service: str = "birdnet",
    image: str = REDIS_IMAGE,
) -> Tier2ServiceSpec:
    """Create a lightweight Tier 2 worker container spec for Podman lifecycle tests.

    Uses ``redis:8-alpine`` as a fast, self-contained stand-in container so
    ``ContainerManager`` system tests exercise real Podman start/stop/adopt/
    drift/recovery without loading ML models or depending on a Recorder image.

    The ``io.silvasonic.owner`` label is set to
    ``controller-test-<TEST_RUN_ID>`` so that test containers are invisible
    to the production Controller and to ``just stop``.
    """
    from silvasonic.controller.container_spec import (
        MountSpec,
        RestartPolicy,
        Tier2ServiceSpec,
    )

    spec = Tier2ServiceSpec(
        image=image,
        name=name,
        network=network,
        environment={
            "SILVASONIC_INSTANCE_ID": instance_id,
            "SILVASONIC_REDIS_URL": "redis://silvasonic-redis:6379/0",
        },
        labels={
            "io.silvasonic.tier": "2",
            "io.silvasonic.owner": f"controller-test-{TEST_RUN_ID}",
            "io.silvasonic.service": service,
            "io.silvasonic.device_id": instance_id,
        },
        mounts=[
            MountSpec(
                source=str(workspace),
                target="/app/workspace",
                read_only=False,
            ),
        ],
        devices=[],
        group_add=[],
        privileged=False,
        restart_policy=RestartPolicy(name="no", max_retry_count=0),
        memory_limit="128m",
        cpu_limit=0.5,
        oom_score_adj=500,
    )

    # Inject config drift hash for reconciliation system tests
    spec.labels["io.silvasonic.config_hash"] = spec.config_hash
    return spec


# ---------------------------------------------------------------------------
# Hardware Mic Config (env-var driven, profile-YAML backed)
# ---------------------------------------------------------------------------

# Path to the profiles directory (relative to the repository root)
_PROFILES_DIR = Path(__file__).resolve().parents[2] / "config" / "profiles"


@dataclass(frozen=True)
class HwMicConfig:
    """Hardware mic configuration extracted from a profile YAML.

    Used by system_hw_auto / system_hw_manual tests to identify connected devices by USB VID/PID,
    seed the correct profile into the test DB, and generate dynamic
    skip conditions and interactive prompts.
    """

    slug: str
    name: str
    vid: str
    pid: str
    alsa_contains: str
    sample_rate_hz: int
    channels: int
    capture_channels: int
    profile_data: dict[str, Any]


def load_hw_mic_config(profile_slug: str) -> HwMicConfig:
    """Load a profile YAML by slug and extract test-relevant fields.

    Args:
        profile_slug: Filename stem in ``config/profiles/`` (e.g. ``ultramic_384_evo``).

    Raises:
        FileNotFoundError: If no YAML file exists for the given slug.
        KeyError: If the YAML is missing required match criteria.
    """
    yml_path = _PROFILES_DIR / f"{profile_slug}.yml"
    if not yml_path.exists():
        msg = (
            f"Profile YAML not found: {yml_path}. "
            f"Available profiles: {[p.stem for p in _PROFILES_DIR.glob('*.yml')]}"
        )
        raise FileNotFoundError(msg)

    raw: dict[str, Any] = yaml.safe_load(yml_path.read_text(encoding="utf-8"))

    # Validate against Pydantic schema
    validated = MicProfileSchema(**raw)

    match = raw["audio"]["match"]
    return HwMicConfig(
        slug=validated.slug,
        name=validated.name,
        vid=match["usb_vendor_id"],
        pid=match["usb_product_id"],
        alsa_contains=match.get("alsa_name_contains", ""),
        sample_rate_hz=validated.audio.sample_rate_hz,
        channels=validated.audio.channels,
        capture_channels=validated.audio.capture_channels or validated.audio.channels,
        profile_data=raw,
    )


# Load mic configs from environment variables
_PRIMARY_SLUG = os.environ.get("SILVASONIC_HW_PRIMARY_PROFILE", "ultramic_384_evo")
_SECONDARY_SLUG = os.environ.get("SILVASONIC_HW_SECONDARY_PROFILE", "")


def _load_mic_safe(slug: str) -> HwMicConfig | None:
    """Load mic config, returning None if the profile YAML is missing.

    This prevents a missing profile YAML from crashing all system tests
    (not just system_hw) since conftest.py is imported by the entire
    tests/system/ directory.
    """
    try:
        return load_hw_mic_config(slug)
    except FileNotFoundError:
        log.warning("hw_mic_config_not_found", slug=slug)
        return None


PRIMARY_MIC: HwMicConfig | None = _load_mic_safe(_PRIMARY_SLUG)
SECONDARY_MIC: HwMicConfig | None = _load_mic_safe(_SECONDARY_SLUG) if _SECONDARY_SLUG else None


def require_primary_mic() -> HwMicConfig:
    """Return the primary mic config or skip the test if unavailable."""
    if PRIMARY_MIC is None:
        pytest.skip(f"Primary mic profile '{_PRIMARY_SLUG}' YAML not found")
    return PRIMARY_MIC


# ---------------------------------------------------------------------------
# Podman client / ContainerManager fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def podman_client() -> Iterator[SilvasonicPodmanClient]:
    """Provide a real Podman client connected to the host socket.

    Skips automatically if the Podman socket is unavailable.
    """
    require_podman_socket()

    client = SilvasonicPodmanClient(
        socket_path=PODMAN_SOCKET,
        max_retries=2,
        retry_delay=0.5,
    )
    client.connect()
    yield client
    client.close()


@pytest.fixture()
def container_manager(
    podman_client: SilvasonicPodmanClient,
) -> Iterator[ContainerManager]:
    """Provide a ContainerManager that auto-cleans test containers.

    Uses a test-specific ``owner_profile`` so that ``list_managed()`` only
    returns containers belonging to this pytest session.

    On teardown, any containers with ``io.silvasonic.owner=controller-test-*``
    label and a name containing ``-test-`` are force-removed.
    """
    owner = f"controller-test-{TEST_RUN_ID}"
    mgr = ContainerManager(podman_client, owner_profile=owner)
    yield mgr

    # Cleanup: force-remove any test containers we created
    with contextlib.suppress(Exception):
        managed = mgr.list_managed()
        for c in managed:
            name = str(c.get("name", ""))
            if "-test-" in name or "-system-test-" in name:
                mgr.stop(name, timeout=3)
                mgr.remove(name)


# ---------------------------------------------------------------------------
# DB session factory (async, wired to testcontainers)
# ---------------------------------------------------------------------------


@pytest.fixture()
def session_factory(
    station_db: Path,
) -> async_sessionmaker[AsyncSession]:
    """Provide an async session factory for the testcontainers DB.

    Uses the shared, session-scoped ``station_db`` fixture
    from the root ``conftest.py``.
    """
    engine = create_station_engine(station_db)
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@pytest.fixture()
async def module_rows(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[Callable[[str], Awaitable[None]]]:
    """Let a test add the enabled ``modules`` rows it owns; delete them afterwards.

    ``station_db`` is one file per pytest process, so every test an xdist
    worker runs shares it, and a row one test leaves behind is the next one's
    starting state.  A row that already exists is that leak: it fails here
    with its name, before the test relies on a state it did not make.
    """
    owned: list[str] = []

    async def add(module_id: str) -> None:
        async with session_factory() as session:
            assert await session.get(Module, module_id) is None, (
                f"modules row {module_id!r} was left by an earlier test in this process"
            )
            session.add(Module(id=module_id, enabled=True))
            await session.commit()
        owned.append(module_id)

    yield add
    if owned:
        async with session_factory() as session:
            await session.execute(delete(Module).where(Module.id.in_(owned)))
            await session.commit()


# ---------------------------------------------------------------------------
# Profile seeding helpers (config-driven)
# ---------------------------------------------------------------------------


def _write_profile_yml(profiles_dir: Path, mic: HwMicConfig) -> None:
    """Write a mic config's profile data as YAML into the profiles directory."""
    yml_path = profiles_dir / f"{mic.slug}.yml"
    yml_path.write_text(
        yaml.dump(mic.profile_data, default_flow_style=False, allow_unicode=True),
        encoding="utf-8",
    )


def seed_primary_profile(tmp_path: Path) -> Path:
    """Create the primary mic profile YAML for test seeding.

    Returns the profiles directory path.
    """
    mic = require_primary_mic()
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir(exist_ok=True)
    _write_profile_yml(profiles_dir, mic)
    return profiles_dir


def seed_secondary_profile(tmp_path: Path) -> Path:
    """Create the secondary mic profile YAML for test seeding.

    Returns the profiles directory path.

    Raises:
        RuntimeError: If no secondary mic is configured.
    """
    if SECONDARY_MIC is None:
        msg = "No secondary mic configured (set SILVASONIC_HW_SECONDARY_PROFILE)"
        raise RuntimeError(msg)
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir(exist_ok=True)
    _write_profile_yml(profiles_dir, SECONDARY_MIC)
    return profiles_dir


def seed_all_profiles(tmp_path: Path) -> Path:
    """Seed both primary and secondary (if configured) profiles.

    Returns the profiles directory path.
    """
    profiles_dir = seed_primary_profile(tmp_path)
    if SECONDARY_MIC is not None:
        _write_profile_yml(profiles_dir, SECONDARY_MIC)
    return profiles_dir


# Backward-compatible alias
def seed_test_profile(tmp_path: Path) -> Path:
    """Create the primary mic profile YAML (backward-compatible alias).

    Returns the profiles directory path.
    """
    return seed_primary_profile(tmp_path)


def seed_test_defaults(tmp_path: Path) -> Path:
    """Create a defaults.yml with auto_enrollment=true.

    Returns the path to defaults.yml.
    """
    defaults_path = tmp_path / "defaults.yml"
    defaults_path.write_text(
        """\
station:
  name: "System Test Station"

recording:
  auto_enrollment: true
""",
        encoding="utf-8",
    )
    return defaults_path


# ---------------------------------------------------------------------------
# Convenience fixtures (reduce boilerplate in test files)
# ---------------------------------------------------------------------------


@pytest.fixture()
async def seeded_db(
    tmp_path: Path,
    session_factory: async_sessionmaker[AsyncSession],
) -> async_sessionmaker[AsyncSession]:
    """Session factory with all profiles and defaults seeded.

    Combines ``seed_test_defaults()`` + ``seed_all_profiles()`` +
    ``ConfigSeeder`` + ``ProfileBootstrapper`` into a single fixture.
    Returns the session factory for further queries.
    """
    from silvasonic.controller.seeder import ConfigSeeder, ProfileBootstrapper

    defaults_path = seed_test_defaults(tmp_path)
    profiles_dir = seed_all_profiles(tmp_path)

    async with session_factory() as session:
        await ConfigSeeder(defaults_path=defaults_path).seed(session)
        await ProfileBootstrapper(profiles_dir=profiles_dir).seed(session)
        await session.commit()

    return session_factory


@pytest.fixture(scope="module")
def usb_devices() -> list[Any]:
    """Cached USB device scan result (module-scoped).

    Calls ``DeviceScanner.scan()`` once per test module and caches the
    devices.  A card list that cannot be read, or a USB-Audio card that
    cannot be identified, skips with that reason instead of "not
    connected".  Do NOT use in hot-plug tests where device state changes
    between tests.
    """
    from silvasonic.controller.device_scanner import DeviceScanError, DeviceScanner

    try:
        scan = DeviceScanner().scan()
    except DeviceScanError as e:
        pytest.skip(f"card list unreadable: {e}")
    if scan.unknown_cards:
        pytest.skip(f"USB-Audio cards not identified: {scan.errors}")
    return scan.devices


@pytest.fixture()
def primary_device(usb_devices: list[Any]) -> Any:
    """Return the first connected primary mic device, or skip.

    Uses the module-scoped ``usb_devices`` fixture and filters by the
    primary mic's VID/PID from the environment configuration.
    """
    from silvasonic.controller.device_scanner import DeviceInfo

    mic = require_primary_mic()
    found: list[DeviceInfo] = [
        d for d in usb_devices if d.usb_vendor_id == mic.vid and d.usb_product_id == mic.pid
    ]
    if not found:
        pytest.skip(f"Primary mic {mic.name} not connected")
    return found[0]


# ---------------------------------------------------------------------------
# Re-export shared Processor fixtures (pytest auto-discovers from conftest)
# ---------------------------------------------------------------------------
# These fixtures are defined in _system_helpers.py and re-exported here
# so that both test_processor_lifecycle.py and test_processor_resilience.py
# can use them without direct fixture imports (which cause F811 lint errors).

from ._system_helpers import (  # noqa: E402, F401
    run_id,
    system_db,
    system_network,
    system_redis,
)
