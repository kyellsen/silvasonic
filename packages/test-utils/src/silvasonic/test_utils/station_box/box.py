"""Rootless Podman Debian 13 + systemd station-in-a-box helper (R1, R3, R4, R7).

Starts isolated Debian 13 containers with systemd as PID 1 and Debian's Caddy,
waits for system state by event (``systemctl is-system-running --wait``,
``journalctl --follow``, Linux ``inotify``), runs commands inside the box,
collects journal and unit diagnostics on failure, and removes every container
unconditionally on teardown.

Pure functions (content keys, command builders, systemd/JSON/acceptance parsers)
are cleanly separated from Podman subprocess calls so they run as unit tests
without Podman or network access.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import json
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
)

#: Directory holding Containerfiles and in-box helper scripts.
ASSETS_DIR: Path = Path(__file__).resolve().parent / "assets"

#: Files hashed into the box image content key.
_BOX_IMAGE_FILES: tuple[str, ...] = (
    "Containerfile.box",
    "udevadm_shim.sh",
    "box_event_wait.py",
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


def compute_box_image_key(*, assets_dir: Path = ASSETS_DIR) -> str:
    """Return a 16-hex-char content key for the Debian 13 systemd box image."""
    digest = hashlib.sha256()
    digest.update(f"base={DEBIAN13_IMAGE}\n".encode())
    for name in _BOX_IMAGE_FILES:
        path = assets_dir / name
        digest.update(f"F:{name}\0".encode())
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def compute_builder_image_key(*, assets_dir: Path = ASSETS_DIR) -> str:
    """Return a 16-hex-char content key for the Debian 13 Stage 2 bundle builder image."""
    digest = hashlib.sha256()
    digest.update(f"base={RUST_DEBIAN13_IMAGE}\nuv={UV_IMAGE}\n".encode())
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
) -> list[str]:
    """Build the ``podman build`` command for a content-keyed image."""
    return [
        "podman",
        "build",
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
) -> list[str]:
    """Build the ``podman run`` command for one isolated systemd station box.

    No fixed host port, no shared host bind mounts, isolated loopback-only
    network namespace (``--network=none``), and rootless userns capabilities
    required by systemd hardening and ``ss -H -tlnp`` / ``/proc/<pid>/exe``.
    """
    return [
        "podman",
        "run",
        "-d",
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
) -> list[str]:
    """Build a ``podman exec`` command for ``container_name``."""
    args: list[str] = ["podman", "exec"]
    if env:
        for key, value in sorted(env.items()):
            args.extend(["-e", f"{key}={value}"])
    args.append(container_name)
    args.extend(cmd)
    return args


def cp_to_cmd(host_path: Path, container_name: str, container_path: str) -> list[str]:
    """Build a ``podman cp`` command copying ``host_path`` into ``container_name``."""
    return ["podman", "cp", str(host_path), f"{container_name}:{container_path}"]


def kill_cmd(container_name: str) -> list[str]:
    """Build the hard-kill (``SIGKILL``) command for ``container_name``."""
    return ["podman", "kill", "--signal=SIGKILL", container_name]


def start_cmd(container_name: str) -> list[str]:
    """Build the ``podman start`` command for ``container_name``."""
    return ["podman", "start", container_name]


def rm_cmd(container_name: str) -> list[str]:
    """Build the unconditional removal command for ``container_name``."""
    return ["podman", "rm", "-f", container_name]


def journal_cmd(container_name: str, *, lines: int = 300) -> list[str]:
    """Build the command that dumps the last ``lines`` of the box's journal."""
    return [
        "podman",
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


def _image_exists(image_tag: str) -> bool:
    proc = subprocess.run(
        ["podman", "image", "exists", image_tag],
        capture_output=True,
        check=False,
    )
    return proc.returncode == 0


def _ensure_cached_image(
    *,
    image_tag: str,
    containerfile: Path,
    context_dir: Path,
    lock_dir: Path,
    lock_name: str,
) -> str:
    if _image_exists(image_tag):
        return image_tag
    lock_dir.mkdir(parents=True, exist_ok=True)
    with (lock_dir / lock_name).open("w", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        if _image_exists(image_tag):
            return image_tag
        cmd = build_image_cmd(
            image_tag=image_tag,
            containerfile=containerfile,
            context_dir=context_dir,
        )
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise BoxError(
                f"failed to build image {image_tag} (exit {proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout[-3000:]}\nSTDERR:\n{proc.stderr[-3000:]}"
            )
    return image_tag


def ensure_box_image(*, cache_root: Path | None = None, assets_dir: Path = ASSETS_DIR) -> str:
    """Build the Debian 13 + systemd + Caddy box image once per content and return its tag."""
    key = compute_box_image_key(assets_dir=assets_dir)
    tag = f"localhost/silvasonic-box:{key}"
    lock_dir = cache_root or (Path.cwd() / ".tmp" / "box-images")
    return _ensure_cached_image(
        image_tag=tag,
        containerfile=assets_dir / "Containerfile.box",
        context_dir=assets_dir,
        lock_dir=lock_dir,
        lock_name="box.lock",
    )


def ensure_builder_image(*, cache_root: Path | None = None, assets_dir: Path = ASSETS_DIR) -> str:
    """Build the Debian 13 Rust + uv bundle builder image once per content."""
    key = compute_builder_image_key(assets_dir=assets_dir)
    tag = f"localhost/silvasonic-box-builder:{key}"
    lock_dir = cache_root or (Path.cwd() / ".tmp" / "box-images")
    return _ensure_cached_image(
        image_tag=tag,
        containerfile=assets_dir / "Containerfile.builder",
        context_dir=assets_dir,
        lock_dir=lock_dir,
        lock_name="builder.lock",
    )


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

    def __init__(self, image: str, *, case_name: str = "box") -> None:
        """Create a handle for one isolated box container (not yet started)."""
        slug = "".join(ch if ch.isalnum() else "-" for ch in case_name.lower()).strip("-")[:24]
        run_id = uuid.uuid4().hex[:10]
        self.image = image
        self.run_id = run_id
        self.name = f"silvasonic-box-{slug or 'case'}-{run_id}"
        self._started = False

    def __enter__(self) -> StationBox:
        """Start the container and wait for systemd boot."""
        self.start()
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        """Remove the container unconditionally on context exit."""
        self.close()

    def start(self, *, boot_timeout: float = 60.0) -> SystemdState:
        """Start the container and wait by event until systemd finishes booting.

        Removes the container immediately if waiting for boot raises so a
        failed start never leaks a running systemd container (R1, M3).
        """
        cmd = run_container_cmd(image=self.image, name=self.name, owner_label=self.run_id)
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise BoxError(f"failed to start {self.name}: {proc.stderr.strip()}")
        self._started = True
        try:
            return self.wait_for_boot(timeout=boot_timeout)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        """Force-remove the container so no state survives a test."""
        if not self._started:
            return
        subprocess.run(rm_cmd(self.name), capture_output=True, check=False)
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
        full = exec_cmd(self.name, cmd, env=env)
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
            exec_cmd(self.name, cmd, env=env),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def copy_in(self, host_path: Path, container_path: str) -> None:
        """Copy ``host_path`` into ``container_path`` inside the box."""
        proc = subprocess.run(
            cp_to_cmd(host_path, self.name, container_path),
            capture_output=True,
            text=True,
            check=False,
        )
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
        """Send ``SIGKILL`` to PID 1, simulating an abrupt power cut (R4e)."""
        proc = subprocess.run(kill_cmd(self.name), capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise BoxError(f"failed to SIGKILL {self.name}: {proc.stderr.strip()}")

    def start_again(self, *, boot_timeout: float = 60.0) -> SystemdState:
        """Start a previously killed container and wait by event for systemd boot."""
        proc = subprocess.run(start_cmd(self.name), capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise BoxError(f"failed to restart {self.name}: {proc.stderr.strip()}")
        return self.wait_for_boot(timeout=boot_timeout)

    def collect_journal(self, *, lines: int = 300) -> str:
        """Collect systemd failed units, silvasonic unit list, and journal tail."""
        sections: list[str] = [f"=== Box diagnostics: {self.name} ==="]
        for label, cmd in (
            ("failed units", ["podman", "exec", self.name, "systemctl", "--failed", "--no-pager"]),
            (
                "silvasonic + caddy units",
                [
                    "podman",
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
            (f"journal (last {lines} lines)", journal_cmd(self.name, lines=lines)),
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
                "            rel = f'deploy/native/{name}'\n"
                "            fh = tf.extractfile(rel)\n"
                "            if fh is not None:\n"
                "                dst = out / name\n"
                "                with fh, dst.open('wb') as wf:\n"
                "                    shutil.copyfileobj(fh, wf)\n"
                "                os.chown(dst, 0, 0)\n"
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
