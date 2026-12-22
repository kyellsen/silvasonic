"""Rootless Podman Debian 13 + systemd station-in-a-box helper (R1, R3, R4, R7).

Starts isolated Debian 13 containers with systemd as PID 1 and Debian's Caddy,
waits for system state with bounded waits (``systemctl is-system-running --wait``,
``journalctl --follow`` with a 0.5 s safety wake, and Linux ``inotify``), runs
commands inside the box, collects journal and unit diagnostics on failure, and
removes every container unconditionally on teardown.

Pure functions (content keys, command builders, systemd/JSON/acceptance parsers)
are cleanly separated from Podman subprocess calls so they run as unit tests
without Podman or network access.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
import shlex
import subprocess
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from silvasonic.test_utils.station_box.bundle import (
    DEBIAN13_IMAGE,
    RUST_DEBIAN13_IMAGE,
    UV_IMAGE,
    BoxError,
    acquire_lock_bounded,
    host_arch,
)

#: Environment variable supplying a pre-built Debian 13 systemd box image tag.
BOX_IMAGE_ENV: str = "SILVASONIC_BOX_IMAGE"

_ARCH_ALIASES: dict[str, str] = {
    "amd64": "amd64",
    "x86_64": "amd64",
    "arm64": "arm64",
    "aarch64": "arm64",
}

#: Directory holding Containerfiles and in-box helper scripts.
ASSETS_DIR: Path = Path(__file__).resolve().parent / "assets"

#: Files hashed into the box image content key.
_BOX_IMAGE_FILES: tuple[str, ...] = (
    "Containerfile.box",
    "box_init.sh",
    "udevadm_shim.sh",
    "box_event_wait.py",
    "box_db_continuity.py",
    "standin_recorder.py",
)

#: Files hashed into the bundle builder image content key.
_BUILDER_IMAGE_FILES: tuple[str, ...] = ("Containerfile.builder",)

#: Default checks expected to fail in accept_station.py when run WITHOUT --skip-recorder
#: in a box that has no microphone (R3, R4a).
EXPECTED_BOX_FAILURES_WITHOUT_SKIP_RECORDER: frozenset[str] = frozenset({"recorder", "api"})


@dataclasses.dataclass(frozen=True)
class BoxCommandResult:
    """Completed subprocess result for one command run inside a box."""

    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str


@dataclasses.dataclass(frozen=True)
class SystemdState:
    """Parsed output of ``systemctl is-system-running``."""

    state: str
    returncode: int
    boot_settled: bool


@dataclasses.dataclass(frozen=True)
class UnitRow:
    """One unit line parsed from ``systemctl list-units --no-legend --plain``."""

    unit: str
    load: str
    active: str
    sub: str
    description: str


@dataclasses.dataclass(frozen=True)
class AcceptSummary:
    """Classified check outcomes from ``deploy/native/accept_station.py`` JSON."""

    ok: bool
    passed: frozenset[str]
    skipped: frozenset[str]
    failed: frozenset[str]
    unexpected_failures: frozenset[str]
    issues_by_check: dict[str, tuple[str, ...]]


def _normalize_arch(raw: str) -> str:
    cleaned = raw.strip().lower()
    return _ARCH_ALIASES.get(cleaned, cleaned)


def compute_box_image_key(
    *,
    arch: str | None = None,
    assets_dir: Path = ASSETS_DIR,
) -> str:
    """Return a 16-hex-char content key for the Debian 13 systemd box image (D1)."""
    target_arch = _normalize_arch(arch) if arch else host_arch()
    digest = hashlib.sha256()
    digest.update(f"arch={target_arch}\nbase={DEBIAN13_IMAGE}\n".encode())
    for name in _BOX_IMAGE_FILES:
        path = assets_dir / name
        digest.update(f"F:{name}\0".encode())
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def compute_builder_image_key(
    *,
    arch: str | None = None,
    assets_dir: Path = ASSETS_DIR,
) -> str:
    """Return a 16-hex-char content key for the Debian 13 Stage 2 bundle builder image (D1)."""
    target_arch = _normalize_arch(arch) if arch else host_arch()
    digest = hashlib.sha256()
    digest.update(f"arch={target_arch}\nbase={RUST_DEBIAN13_IMAGE}\nuv={UV_IMAGE}\n".encode())
    for name in _BUILDER_IMAGE_FILES:
        path = assets_dir / name
        digest.update(f"F:{name}\0".encode())
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def build_image_cmd(
    *,
    image_tag: str,
    containerfile: Path,
    context_dir: Path,
    arch: str | None = None,
    podman_bin: str = "podman",
) -> list[str]:
    """Build the ``podman build`` command for a host-arch content-keyed image (D1, D2)."""
    target_arch = _normalize_arch(arch) if arch else host_arch()
    return [
        podman_bin,
        "build",
        "--platform",
        f"linux/{target_arch}",
        "--pull=never",
        "-t",
        image_tag,
        "-f",
        str(containerfile),
        str(context_dir),
    ]


def run_container_cmd(
    *,
    image: str,
    name: str,
    owner_label: str,
    arch: str | None = None,
    podman_bin: str = "podman",
) -> list[str]:
    """Build the ``podman run`` command for one isolated host-arch systemd station box.

    No fixed host port, no shared host bind mounts, isolated loopback-only
    network namespace (``--network=none``), explicit ``--platform linux/<arch>``,
    and rootless userns capabilities required by systemd hardening and
    ``ss -H -tlnp`` / ``/proc/<pid>/exe``.
    """
    target_arch = _normalize_arch(arch) if arch else host_arch()
    return [
        podman_bin,
        "run",
        "-d",
        "--platform",
        f"linux/{target_arch}",
        "--systemd=always",
        "--network=none",
        "--name",
        name,
        "--label",
        f"io.silvasonic.box={owner_label}",
        "--cap-add=SYS_ADMIN",
        "--cap-add=NET_ADMIN",
        "--cap-add=NET_BIND_SERVICE",
        "--cap-add=SYS_PTRACE",
        "--security-opt=seccomp=unconfined",
        "--security-opt=label=disable",
        image,
    ]


def exec_cmd(
    container_name: str,
    cmd: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    interactive: bool = False,
    podman_bin: str = "podman",
) -> list[str]:
    """Build a ``podman exec`` command; without ``interactive`` its stdin is empty."""
    args: list[str] = [podman_bin, "exec"]
    if interactive:
        args.append("-i")
    if env:
        for key, value in sorted(env.items()):
            args.extend(["-e", f"{key}={value}"])
    args.append(container_name)
    args.extend(cmd)
    return args


def cp_to_cmd(
    host_path: Path,
    container_name: str,
    container_path: str,
    *,
    podman_bin: str = "podman",
) -> list[str]:
    """Build a ``podman cp`` command copying ``host_path`` into ``container_name``."""
    return [podman_bin, "cp", str(host_path), f"{container_name}:{container_path}"]


def kill_cmd(container_name: str, *, podman_bin: str = "podman") -> list[str]:
    """Build the hard-kill (``SIGKILL``) command for ``container_name``."""
    return [podman_bin, "kill", "--signal=SIGKILL", container_name]


def start_cmd(container_name: str, *, podman_bin: str = "podman") -> list[str]:
    """Build the ``podman start`` command for ``container_name``."""
    return [podman_bin, "start", container_name]


def rm_cmd(container_name: str, *, podman_bin: str = "podman") -> list[str]:
    """Build the unconditional removal command for ``container_name``."""
    return [podman_bin, "rm", "-f", container_name]


def journal_cmd(
    container_name: str,
    *,
    lines: int = 300,
    podman_bin: str = "podman",
) -> list[str]:
    """Build the command that dumps the last ``lines`` of the box's journal."""
    return [
        podman_bin,
        "exec",
        container_name,
        "journalctl",
        "--no-pager",
        "-n",
        str(lines),
    ]


def parse_systemd_state(stdout: str, returncode: int) -> SystemdState:
    """Parse ``systemctl is-system-running`` output into a :class:`SystemdState`."""
    non_empty = [line.strip() for line in stdout.splitlines() if line.strip()]
    state = non_empty[-1] if non_empty else "unknown"
    boot_settled = state in ("running", "degraded")
    return SystemdState(state=state, returncode=returncode, boot_settled=boot_settled)


def parse_unit_properties(stdout: str) -> dict[str, str]:
    """Parse ``Key=Value`` lines from ``systemctl show``."""
    props: dict[str, str] = {}
    for line in stdout.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        props[key.strip()] = value.strip()
    return props


def parse_unit_list(stdout: str) -> list[UnitRow]:
    """Parse ``systemctl list-units --no-legend --plain`` lines."""
    rows: list[UnitRow] = []
    for raw in stdout.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 4)
        if len(parts) < 4:
            continue
        rows.append(
            UnitRow(
                unit=parts[0],
                load=parts[1],
                active=parts[2],
                sub=parts[3],
                description=parts[4] if len(parts) == 5 else "",
            )
        )
    return rows


def parse_json_stdout(stdout: str, *, context: str) -> dict[str, Any]:
    """Parse a single JSON object emitted by ``install.py`` or ``accept_station.py``."""
    text = stdout.strip()
    if not text:
        raise BoxError(f"{context}: expected JSON object on stdout, got empty output")
    try:
        parsed: object = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BoxError(f"{context}: invalid JSON on stdout: {exc} (raw={text[:300]!r})") from exc
    if not isinstance(parsed, dict):
        raise BoxError(f"{context}: expected JSON object, got {type(parsed).__name__}")
    return parsed


def classify_accept_station_result(
    doc: Mapping[str, Any],
    *,
    expected_box_failures: frozenset[str] = frozenset(),
) -> AcceptSummary:
    """Classify ``accept_station.py`` checks into passed, skipped, failed, and unexpected."""
    raw_checks = doc.get("checks")
    if not isinstance(raw_checks, list):
        raise BoxError("accept_station.py output lacks a 'checks' list")

    passed: set[str] = set()
    skipped: set[str] = set()
    failed: set[str] = set()
    issues_by_check: dict[str, tuple[str, ...]] = {}

    for entry in raw_checks:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name", "unknown"))
        raw_issues = entry.get("issues")
        issues = tuple(str(item) for item in raw_issues) if isinstance(raw_issues, list) else ()
        if entry.get("skipped") is True:
            skipped.add(name)
        elif entry.get("ok") is True:
            passed.add(name)
        else:
            failed.add(name)
            issues_by_check[name] = issues

    unexpected = frozenset(failed) - expected_box_failures
    return AcceptSummary(
        ok=bool(doc.get("ok") is True),
        passed=frozenset(passed),
        skipped=frozenset(skipped),
        failed=frozenset(failed),
        unexpected_failures=unexpected,
        issues_by_check=issues_by_check,
    )


def verify_standin_recorder_state(
    props: Mapping[str, str],
    status_doc: Mapping[str, Any],
    *,
    expected_release_id: str,
    exe_path: str | None = None,
) -> int:
    """Validate that a stand-in Recorder unit is active, has MainPID > 0, and records on release.

    Prevents false passes where a stopped unit (``MainPID=0``) looks like a PID
    change or an older release's status file is left behind (R3, M2).
    """
    active = props.get("ActiveState", "")
    if active != "active":
        raise BoxError(f"stand-in Recorder ActiveState={active!r}, expected 'active'")
    raw_pid = props.get("MainPID", "")
    if not raw_pid.isdigit() or int(raw_pid) <= 0:
        raise BoxError(f"stand-in Recorder MainPID={raw_pid!r}, expected positive integer")
    pid = int(raw_pid)

    rec_block = status_doc.get("recorder")
    state = rec_block.get("state") if isinstance(rec_block, Mapping) else None
    if state != "recording":
        raise BoxError(
            f"stand-in Recorder status.json state={state!r}, expected 'recording' ({status_doc!r})"
        )

    version = status_doc.get("version")
    if version != expected_release_id:
        raise BoxError(
            f"stand-in Recorder status.json version={version!r}, expected {expected_release_id!r}"
        )

    if exe_path is not None:
        expected_prefix = f"/opt/silvasonic/releases/{expected_release_id}/"
        if expected_prefix not in exe_path:
            raise BoxError(
                f"stand-in Recorder /proc/{pid}/exe={exe_path!r} does not belong to "
                f"{expected_prefix!r}"
            )
    return pid


def _inspect_image_arch(
    image_ref: str,
    *,
    podman_bin: str = "podman",
    timeout: float = 30.0,
) -> str | None:
    """Return the normalized architecture of a local image, or ``None`` if absent."""
    try:
        proc = subprocess.run(
            [podman_bin, "image", "inspect", "--format", "{{.Architecture}}", image_ref],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise BoxError(f"podman image inspect timed out after {timeout}s for {image_ref}") from exc
    if proc.returncode != 0:
        return None
    raw = proc.stdout.strip()
    return _normalize_arch(raw) if raw else None


def _manifest_has_arch(
    image_ref: str,
    *,
    target_arch: str,
    podman_bin: str = "podman",
    timeout: float = 30.0,
) -> bool:
    """Return True iff ``image_ref`` is a local manifest list containing ``linux/<target_arch>``.

    Checks ``podman manifest exists`` first so we never trigger Podman's remote
    registry fallback in ``podman manifest inspect`` (H1).
    """
    try:
        exists = subprocess.run(
            [podman_bin, "manifest", "exists", image_ref],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise BoxError(
            f"podman manifest exists timed out after {timeout}s for {image_ref}"
        ) from exc
    if exists.returncode != 0:
        return False
    try:
        proc = subprocess.run(
            [podman_bin, "manifest", "inspect", image_ref],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise BoxError(
            f"podman manifest inspect timed out after {timeout}s for {image_ref}"
        ) from exc
    if proc.returncode != 0:
        return False
    try:
        doc: object = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return False
    if not isinstance(doc, dict):
        return False
    raw_manifests = doc.get("manifests")
    if not isinstance(raw_manifests, list):
        return False
    for entry in raw_manifests:
        if not isinstance(entry, dict):
            continue
        platform_info = entry.get("platform")
        if not isinstance(platform_info, dict):
            continue
        os_name = str(platform_info.get("os", "")).strip().lower()
        entry_arch = _normalize_arch(str(platform_info.get("architecture", "")))
        if os_name in ("", "linux") and entry_arch == target_arch:
            return True
    return False


def image_exists_for_arch(
    image_ref: str,
    *,
    arch: str | None = None,
    podman_bin: str = "podman",
) -> bool:
    """Return True iff ``image_ref`` exists locally and matches ``arch`` (D1)."""
    target_arch = _normalize_arch(arch) if arch else host_arch()
    actual = _inspect_image_arch(image_ref, podman_bin=podman_bin)
    return actual == target_arch


def require_base_image(
    image_ref: str,
    *,
    arch: str | None = None,
    podman_bin: str = "podman",
) -> None:
    """Verify ``image_ref`` is present locally for ``linux/<arch>`` without pulling (D2)."""
    target_arch = _normalize_arch(arch) if arch else host_arch()
    actual = _inspect_image_arch(image_ref, podman_bin=podman_bin)
    if actual == target_arch:
        return
    if _manifest_has_arch(image_ref, target_arch=target_arch, podman_bin=podman_bin):
        return
    pull_cmd = f"podman pull --platform linux/{target_arch} {image_ref}"
    if actual is not None:
        raise BoxError(
            f"base image {image_ref} in the local Podman store has architecture "
            f"{actual!r}, but this host requires {target_arch!r}. Pull the matching "
            f"image first:\n  {pull_cmd}"
        )
    raise BoxError(
        f"base image {image_ref} is not present in the local Podman store for "
        f"linux/{target_arch}. Pull it first:\n  {pull_cmd}"
    )


def _ensure_cached_image(
    *,
    image_tag: str,
    containerfile: Path,
    context_dir: Path,
    lock_dir: Path,
    lock_name: str,
    arch: str,
    base_images: Sequence[str],
    podman_bin: str = "podman",
    build_timeout: float = 900.0,
) -> str:
    if image_exists_for_arch(image_tag, arch=arch, podman_bin=podman_bin):
        return image_tag
    lock_dir.mkdir(parents=True, exist_ok=True)
    with (lock_dir / lock_name).open("w", encoding="utf-8") as fh:
        acquire_lock_bounded(fh, timeout_s=build_timeout, label=f"image-build:{image_tag}")
        if image_exists_for_arch(image_tag, arch=arch, podman_bin=podman_bin):
            return image_tag
        for base_ref in base_images:
            require_base_image(base_ref, arch=arch, podman_bin=podman_bin)
        cmd = build_image_cmd(
            image_tag=image_tag,
            containerfile=containerfile,
            context_dir=context_dir,
            arch=arch,
            podman_bin=podman_bin,
        )
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=build_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise BoxError(
                f"podman build timed out after {build_timeout}s for {image_tag}"
            ) from exc
        if proc.returncode != 0:
            raise BoxError(
                f"failed to build image {image_tag} (exit {proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout[-3000:]}\nSTDERR:\n{proc.stderr[-3000:]}"
            )
        if not image_exists_for_arch(image_tag, arch=arch, podman_bin=podman_bin):
            actual = _inspect_image_arch(image_tag, podman_bin=podman_bin)
            raise BoxError(
                f"built image {image_tag} has architecture {actual!r}, expected {arch!r}. "
                "Check that the local base images match the host architecture."
            )
    return image_tag


def ensure_box_image(
    *,
    arch: str | None = None,
    cache_root: Path | None = None,
    assets_dir: Path = ASSETS_DIR,
    podman_bin: str = "podman",
    build_timeout: float = 900.0,
) -> str:
    """Build the host-arch Debian 13 + systemd + Caddy box image once per content (D1, D2)."""
    target_arch = _normalize_arch(arch) if arch else host_arch()
    key = compute_box_image_key(arch=target_arch, assets_dir=assets_dir)
    tag = f"localhost/silvasonic-box:{key}-{target_arch}"
    lock_dir = cache_root or (Path.cwd() / ".tmp" / "box-images")
    return _ensure_cached_image(
        image_tag=tag,
        containerfile=assets_dir / "Containerfile.box",
        context_dir=assets_dir,
        lock_dir=lock_dir,
        lock_name=f"box-{target_arch}.lock",
        arch=target_arch,
        base_images=(DEBIAN13_IMAGE,),
        podman_bin=podman_bin,
        build_timeout=build_timeout,
    )


def ensure_builder_image(
    *,
    arch: str | None = None,
    cache_root: Path | None = None,
    assets_dir: Path = ASSETS_DIR,
    podman_bin: str = "podman",
    build_timeout: float = 900.0,
) -> str:
    """Build the host-arch Debian 13 Rust + uv bundle builder image once per content (D1, D2)."""
    target_arch = _normalize_arch(arch) if arch else host_arch()
    key = compute_builder_image_key(arch=target_arch, assets_dir=assets_dir)
    tag = f"localhost/silvasonic-box-builder:{key}-{target_arch}"
    lock_dir = cache_root or (Path.cwd() / ".tmp" / "box-images")
    return _ensure_cached_image(
        image_tag=tag,
        containerfile=assets_dir / "Containerfile.builder",
        context_dir=assets_dir,
        lock_dir=lock_dir,
        lock_name=f"builder-{target_arch}.lock",
        arch=target_arch,
        base_images=(RUST_DEBIAN13_IMAGE, UV_IMAGE),
        podman_bin=podman_bin,
        build_timeout=build_timeout,
    )


def find_box_image(
    *,
    arch: str | None = None,
    env: Mapping[str, str] | None = None,
    assets_dir: Path = ASSETS_DIR,
    podman_bin: str = "podman",
) -> str:
    """Find the pre-built host-arch box image without building or pulling (D1, D3)."""
    target_arch = _normalize_arch(arch) if arch else host_arch()
    source = os.environ if env is None else env
    override = source.get(BOX_IMAGE_ENV, "").strip()
    if override:
        tag = override
    else:
        key = compute_box_image_key(arch=target_arch, assets_dir=assets_dir)
        tag = f"localhost/silvasonic-box:{key}-{target_arch}"

    if not image_exists_for_arch(tag, arch=target_arch, podman_bin=podman_bin):
        actual = _inspect_image_arch(tag, podman_bin=podman_bin)
        detail = f"found architecture {actual!r}" if actual is not None else "image not found"
        raise BoxError(
            f"station box image {tag} is not ready for linux/{target_arch} ({detail}). "
            "Run 'just test-box' or 'python -m silvasonic.test_utils.station_box prepare' first."
        )
    return tag


def reap_process(proc: subprocess.Popen[str], *, timeout: float = 5.0) -> None:
    """Ensure a background ``Popen`` child is terminated and reaped without raising.

    Used in ``finally`` cleanup blocks so a live child cannot raise
    ``TimeoutExpired`` and mask the real ``BoxError`` or assertion failure (L3).
    """
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
            return
        except subprocess.TimeoutExpired:
            proc.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=timeout)


class StationBox:
    """One isolated Debian 13 + systemd container running under rootless Podman."""

    def __init__(
        self,
        image: str,
        *,
        case_name: str = "box",
        arch: str | None = None,
        podman_bin: str = "podman",
        cmd_timeout: float = 60.0,
    ) -> None:
        """Create a handle for one isolated box container (not yet started)."""
        slug = "".join(ch if ch.isalnum() else "-" for ch in case_name.lower()).strip("-")[:24]
        run_id = uuid.uuid4().hex[:10]
        self.image = image
        self.arch = _normalize_arch(arch) if arch else host_arch()
        self.podman_bin = podman_bin
        self.cmd_timeout = cmd_timeout
        self.run_id = run_id
        self.name = f"silvasonic-box-{slug or 'case'}-{run_id}"
        self._started = False
        self.last_journal: str | None = None

    def __enter__(self) -> StationBox:
        """Start the container and wait for systemd boot."""
        self.start()
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        """Remove the container unconditionally on context exit."""
        self.close()

    def start(self, *, boot_timeout: float = 60.0) -> SystemdState:
        """Start the container and wait by event until systemd finishes booting.

        Collects the box journal before removing the container if boot fails so
        diagnostics are never lost and no container leaks (R1, M3, D4).
        """
        self.last_journal = None
        cmd = run_container_cmd(
            image=self.image,
            name=self.name,
            owner_label=self.run_id,
            arch=self.arch,
            podman_bin=self.podman_bin,
        )
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.cmd_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise BoxError(
                f"podman run timed out after {self.cmd_timeout}s starting {self.name}"
            ) from exc
        if proc.returncode != 0:
            raise BoxError(f"failed to start {self.name}: {proc.stderr.strip()}")
        self._started = True
        try:
            return self.wait_for_boot(timeout=boot_timeout)
        except BaseException as exc:
            if self.last_journal is None:
                self.last_journal = self.collect_journal(lines=300)
            self.close()
            if isinstance(exc, BoxError) and self.last_journal not in str(exc):
                raise BoxError(f"{exc}\n{self.last_journal}") from exc
            raise

    def close(self) -> None:
        """Force-remove the container so no state survives a test."""
        if not self._started:
            return
        with contextlib.suppress(subprocess.TimeoutExpired):
            subprocess.run(
                rm_cmd(self.name, podman_bin=self.podman_bin),
                capture_output=True,
                timeout=min(30.0, self.cmd_timeout),
                check=False,
            )
        self._started = False

    def exec(
        self,
        cmd: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        timeout: float = 120.0,
        check: bool = False,
        input_text: str | None = None,
    ) -> BoxCommandResult:
        """Run ``cmd`` inside the box with a bounded timeout."""
        full = exec_cmd(
            self.name,
            cmd,
            env=env,
            interactive=input_text is not None,
            podman_bin=self.podman_bin,
        )
        try:
            proc = subprocess.run(
                full,
                input=input_text,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            diag = self.collect_journal(lines=120)
            self.last_journal = diag
            raise BoxError(
                f"command timed out after {timeout}s in {self.name}: {cmd}\n{diag}"
            ) from exc

        res = BoxCommandResult(
            args=tuple(cmd),
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )
        if check and res.returncode != 0:
            diag = self.collect_journal(lines=120)
            self.last_journal = diag
            raise BoxError(
                f"command failed (exit {res.returncode}) in {self.name}: {cmd}\n"
                f"STDOUT:\n{res.stdout[-2000:]}\nSTDERR:\n{res.stderr[-2000:]}\n{diag}"
            )
        return res

    def spawn_exec(
        self,
        cmd: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.Popen[str]:
        """Start a background ``podman exec`` process inside the box."""
        return subprocess.Popen(
            exec_cmd(self.name, cmd, env=env, podman_bin=self.podman_bin),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def copy_in(self, host_path: Path, container_path: str) -> None:
        """Copy ``host_path`` into ``container_path`` inside the box."""
        cp_timeout = max(120.0, self.cmd_timeout)
        try:
            proc = subprocess.run(
                cp_to_cmd(host_path, self.name, container_path, podman_bin=self.podman_bin),
                capture_output=True,
                text=True,
                timeout=cp_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise BoxError(
                f"podman cp timed out after {cp_timeout}s copying {host_path} -> {self.name}"
            ) from exc
        if proc.returncode != 0:
            raise BoxError(
                f"podman cp {host_path} -> {self.name}:{container_path} failed: "
                f"{proc.stderr.strip()}"
            )

    def write_file(
        self,
        container_path: str,
        content: str,
        *,
        mode: int = 0o644,
        owner: str = "root:root",
    ) -> None:
        """Write UTF-8 text atomically to ``container_path`` with explicit mode and owner."""
        q_path = shlex.quote(container_path)
        q_parent = shlex.quote(str(Path(container_path).parent))
        q_owner = shlex.quote(owner)
        script = (
            f"mkdir -p {q_parent} && "
            f"cat > {q_path}.tmp && "
            f"chown {q_owner} {q_path}.tmp && "
            f"chmod {mode:04o} {q_path}.tmp && "
            f"mv -f {q_path}.tmp {q_path}"
        )
        self.exec(["sh", "-eu", "-c", script], input_text=content, check=True)

    def wait_for_boot(self, *, timeout: float = 60.0) -> SystemdState:
        """Wait by event (``systemctl is-system-running --wait``) until systemd settles."""
        res = self.exec(
            [
                "python3",
                "-I",
                "-B",
                "/usr/local/lib/silvasonic-box/box_event_wait.py",
                "wait-boot",
                "--timeout",
                str(timeout),
            ],
            timeout=timeout + 15.0,
            check=False,
        )
        state = parse_systemd_state(res.stdout, res.returncode)
        if not state.boot_settled:
            diag = self.collect_journal(lines=150)
            self.last_journal = diag
            raise BoxError(
                f"box {self.name} did not settle systemd boot "
                f"(state={state.state!r}, stderr={res.stderr.strip()!r})\n{diag}"
            )
        return state

    def wait_for_unit(
        self,
        unit: str,
        *,
        state: str = "active",
        timeout: float = 60.0,
        fail_fast: bool = True,
    ) -> str:
        """Wait by journald event until ``unit`` reaches ``state``."""
        args = [
            "python3",
            "-I",
            "-B",
            "/usr/local/lib/silvasonic-box/box_event_wait.py",
            "wait-unit",
            unit,
            "--state",
            state,
            "--timeout",
            str(timeout),
        ]
        if not fail_fast:
            args.append("--no-fail-fast")
        res = self.exec(args, timeout=timeout + 15.0, check=True)
        return res.stdout.strip()

    def hard_kill(self) -> None:
        """Send ``SIGKILL`` to PID 1, abruptly ending all processes in the box (R4e).

        Note: killing the container does not discard host kernel page-cache
        writes, so missing ``fsync``/rename ordering against true power loss
        is not proved here.
        """
        kill_timeout = min(30.0, self.cmd_timeout)
        try:
            proc = subprocess.run(
                kill_cmd(self.name, podman_bin=self.podman_bin),
                capture_output=True,
                text=True,
                timeout=kill_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise BoxError(f"podman kill timed out after {kill_timeout}s for {self.name}") from exc
        if proc.returncode != 0:
            raise BoxError(f"failed to SIGKILL {self.name}: {proc.stderr.strip()}")

    def start_again(self, *, boot_timeout: float = 60.0) -> SystemdState:
        """Start a previously killed container and wait by event for systemd boot."""
        try:
            proc = subprocess.run(
                start_cmd(self.name, podman_bin=self.podman_bin),
                capture_output=True,
                text=True,
                timeout=self.cmd_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise BoxError(
                f"podman start timed out after {self.cmd_timeout}s for {self.name}"
            ) from exc
        if proc.returncode != 0:
            raise BoxError(f"failed to restart {self.name}: {proc.stderr.strip()}")
        return self.wait_for_boot(timeout=boot_timeout)

    def collect_journal(self, *, lines: int = 300) -> str:
        """Collect container log, failed units, silvasonic unit list, and journal tail."""
        sections: list[str] = [f"=== Box diagnostics: {self.name} ==="]
        for label, cmd in (
            ("container log", [self.podman_bin, "logs", "--tail=20", self.name]),
            (
                "failed units",
                [self.podman_bin, "exec", self.name, "systemctl", "--failed", "--no-pager"],
            ),
            (
                "silvasonic + caddy units",
                [
                    self.podman_bin,
                    "exec",
                    self.name,
                    "systemctl",
                    "list-units",
                    "--all",
                    "--no-pager",
                    "silvasonic*",
                    "caddy.service",
                ],
            ),
            (
                f"journal (last {lines} lines)",
                journal_cmd(self.name, lines=lines, podman_bin=self.podman_bin),
            ),
        ):
            try:
                proc = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=15.0, check=False
                )
                body = (proc.stdout + proc.stderr).strip()
            except Exception as exc:
                body = f"<collection failed: {exc}>"
            sections.append(f"--- {label} ---\n{body}")
        return "\n".join(sections)

    def prepare_empty_station_root(self, *, gateway_password: str = "box-test-password") -> None:
        """Prepare the minimal host prerequisites before ADR-0056 P3/P4 land.

        Creates the ``silvasonic`` system user, ``/var/lib/silvasonic`` owned by
        ``silvasonic:silvasonic``, and ``/etc/silvasonic/gateway.env`` (``0600``
        root:root) hashed with Debian 13's own ``/usr/bin/caddy hash-password``.
        """
        setup_script = (
            "id silvasonic >/dev/null 2>&1 || "
            "useradd --system --home-dir /var/lib/silvasonic --no-create-home "
            "--shell /usr/sbin/nologin silvasonic\n"
            "install -d -m 0755 -o silvasonic -g silvasonic "
            "/var/lib/silvasonic /var/lib/silvasonic/recorder\n"
            "install -d -m 0755 /etc/silvasonic\n"
            "install -d -m 0700 /root/silvasonic-release\n"
        )
        self.exec(["sh", "-eu", "-c", setup_script], check=True)

        hash_res = self.exec(
            ["/usr/bin/caddy", "hash-password", "--plaintext", gateway_password],
            check=True,
        )
        pw_hash = hash_res.stdout.strip().splitlines()[-1].strip()
        self.write_file(
            "/etc/silvasonic/gateway.env",
            f"SILVASONIC_GATEWAY_USER=admin\nSILVASONIC_GATEWAY_PASSWORD_HASH={pw_hash}\n",
            mode=0o600,
            owner="root:root",
        )

    def stage_tarball(self, tarball_path: Path, *, refresh_scripts: bool = True) -> str:
        """Stage ``tarball_path`` and operator scripts in root-only ``/root/silvasonic-release``."""
        self.exec(["install", "-d", "-m", "0700", "/root/silvasonic-release"], check=True)
        dest = f"/root/silvasonic-release/{tarball_path.name}"
        self.copy_in(tarball_path, dest)
        self.exec(["chown", "root:root", dest], check=True)
        self.exec(["chmod", "0644", dest], check=True)

        if refresh_scripts:
            extract_py = (
                "import os, shutil, subprocess, tarfile, tempfile\n"
                "from pathlib import Path\n"
                f"tb = Path({dest!r})\n"
                "out = Path('/root/silvasonic-release')\n"
                "with tempfile.TemporaryDirectory() as td:\n"
                "    raw = Path(td) / 'r.tar'\n"
                "    zcmd = ['zstd', '-q', '-d', '-f', '-o', str(raw), str(tb)]\n"
                "    subprocess.run(zcmd, check=True)\n"
                "    with tarfile.open(raw, 'r:') as tf:\n"
                "        for name in ('install.py', 'migrate_station.py', 'recorder_check.py'):\n"
                "            fh = tf.extractfile(f'deploy/native/{name}')\n"
                "            if fh is not None:\n"
                "                dst = out / name\n"
                "                with fh, dst.open('wb') as wf:\n"
                "                    shutil.copyfileobj(fh, wf)\n"
                "                if os.geteuid() == 0:\n"
                "                    os.chown(dst, 0, 0)\n"
                "                os.chmod(dst, 0o644)\n"
            )
            self.exec(["python3", "-I", "-B", "-c", extract_py], check=True)
        return dest

    def stage_models_cache(self, host_cache_dir: Path) -> str:
        """Copy an offline stand-in models cache to root-only ``/root/silvasonic-models-cache``."""
        dest = "/root/silvasonic-models-cache"
        self.exec(["rm", "-rf", dest], check=True)
        self.copy_in(host_cache_dir, dest)
        self.exec(["chown", "-R", "root:root", dest], check=True)
        self.exec(["chmod", "0700", dest], check=True)
        return dest

    def init_station_env(self) -> dict[str, Any]:
        """Run ``install.py init-env`` for ``/var/lib/silvasonic`` and ``/run/silvasonic``."""
        rc, doc, res = self.run_installer(
            [
                "init-env",
                "--data-root",
                "/var/lib/silvasonic",
                "--runtime-path",
                "/run/silvasonic",
            ]
        )
        if rc != 0 or doc.get("ok") is not True:
            raise BoxError(f"install.py init-env failed (exit {rc}): {res.stdout} {res.stderr}")
        return doc

    def run_installer(
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        timeout: float = 180.0,
    ) -> tuple[int, dict[str, Any], BoxCommandResult]:
        """Invoke staged ``install.py`` and return ``(returncode, json_doc, result)``."""
        res = self.exec(
            ["python3", "-I", "/root/silvasonic-release/install.py", *args],
            env=env,
            timeout=timeout,
            check=False,
        )
        doc = parse_json_stdout(res.stdout, context=f"install.py {' '.join(args)}")
        return res.returncode, doc, res

    def run_accept_station(
        self,
        *,
        skip_recorder: bool = True,
        window_s: int = 5,
        timeout: float = 120.0,
    ) -> tuple[int, dict[str, Any], BoxCommandResult]:
        """Invoke ``accept_station.py`` from ``/opt/silvasonic/current``."""
        args = [
            "python3",
            "-I",
            "/opt/silvasonic/current/deploy/native/accept_station.py",
            "--window",
            str(window_s),
        ]
        if skip_recorder:
            args.append("--skip-recorder")
        res = self.exec(args, timeout=timeout, check=False)
        doc = parse_json_stdout(res.stdout, context="accept_station.py")
        return res.returncode, doc, res

    def install_standin_recorder(
        self,
        instance_id: str = "0869-0389-00000000BOX1",
        *,
        mode: str = "recording",
    ) -> str:
        """Install and start a box-only stand-in Recorder drop-in fixture (R3).

        Never modifies any product unit file: adds a per-instance drop-in in
        ``/etc/systemd/system/silvasonic-recorder@<id>.service.d/99-box-standin.conf``
        pointing ``ExecStart`` at the active release's bundled Python interpreter.
        """
        unit = f"silvasonic-recorder@{instance_id}.service"
        dropin = f"/etc/systemd/system/{unit}.d/99-box-standin.conf"
        content = (
            "[Service]\n"
            "EnvironmentFile=-/opt/silvasonic/current/release.env\n"
            "ExecStart=\n"
            "ExecStart=/opt/silvasonic/current/venv/bin/python -I -B "
            f"/usr/local/lib/silvasonic-box/standin_recorder.py --instance %i --mode {mode}\n"
            "ExecStopPost=\n"
            "OOMScoreAdjust=0\n"
            "Nice=0\n"
        )
        self.write_file(dropin, content, mode=0o644, owner="root:root")
        self.exec(["systemctl", "daemon-reload"], check=True)
        self.exec(["systemctl", "start", unit], check=True)
        self.wait_for_unit(unit, state="active", timeout=30.0)
        return unit

    def assert_standin_recording(
        self,
        instance_id: str,
        *,
        expected_release_id: str,
    ) -> int:
        """Assert the stand-in Recorder is active, MainPID > 0, and recording on release (M2)."""
        unit = f"silvasonic-recorder@{instance_id}.service"
        props = self.unit_properties(unit, ["ActiveState", "SubState", "MainPID"])
        status_path = f"/run/silvasonic/{instance_id}/status.json"
        status_res = self.exec(["cat", status_path], check=True)
        status_doc = parse_json_stdout(status_res.stdout, context=status_path)

        exe_path: str | None = None
        raw_pid = props.get("MainPID", "")
        if raw_pid.isdigit() and int(raw_pid) > 0:
            exe_res = self.exec(["readlink", "-f", f"/proc/{raw_pid}/exe"], check=False)
            if exe_res.returncode == 0:
                exe_path = exe_res.stdout.strip()

        return verify_standin_recorder_state(
            props,
            status_doc,
            expected_release_id=expected_release_id,
            exe_path=exe_path,
        )

    def unit_properties(self, unit: str, props: Sequence[str]) -> dict[str, str]:
        """Query ``systemctl show`` properties for ``unit``."""
        cmd = ["systemctl", "show"]
        for prop in props:
            cmd.extend(["-p", prop])
        cmd.append(unit)
        res = self.exec(cmd, check=True)
        return parse_unit_properties(res.stdout)

    def list_units(self, pattern: str) -> list[UnitRow]:
        """Return parsed rows from ``systemctl list-units --all --no-legend --plain``."""
        res = self.exec(
            ["systemctl", "list-units", "--all", "--no-legend", "--plain", pattern],
            check=False,
        )
        return parse_unit_list(res.stdout)
