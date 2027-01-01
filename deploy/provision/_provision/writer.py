"""Operator-side station medium writer orchestrator (ADR-0057 §2.4, R1-R9).

Runs unprivileged as the operator: validates the batch and bundle, discovers
and safety-checks the target disk, reserves the next (or named) station under
the ledger lock, confirms once with real ADR-0057 §2.4 storage figures,
resolves runtime secrets, registers the station and mints a bound token on the
fleet administration listener (falling back to ``token: pending`` when
unreachable or legacy ``404``/``405``), stages the ``0700`` in-memory tree,
records ``started`` in the ledger, invokes the single privileged child via
``sudo`` with a non-secret plan, and records ``written`` in the ledger.
"""

from __future__ import annotations

import contextlib
import json
import os
import select
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from _provision import (
    DEFAULT_KEYRING_PATH,
    DEFAULT_PERSISTENCE_TSV,
    batch,
    bootloader,
    bundle_cache,
    disks,
    fleet_client,
    ledger,
    staging,
)
from _provision.secrets import (
    GatewayLoginSecret,
    SecretLeakError,
    SecretRedactor,
    SecretResolver,
    WifiSecret,
    assert_clean_subprocess_args,
    run_clean_subprocess,
)
from _provision.writer_child import (
    BOOTLOADER_CARD_MIN_DISK_BYTES,
    CHILD_ENROL_FLEET_ENV_STARTED_MARKER,
    CHILD_WRITE_STARTED_MARKER,
    ENROL_FLEET_ENV_SENTINEL_NAME,
    BootloaderCardPlan,
    BootloaderCardResult,
    DiskInspection,
    EnrolPlan,
    EnrolResult,
    PlanManifestEntry,
    PlanModelFile,
    PostWriteInterruptError,
    PreWriteInterruptError,
    StepTiming,
    WritePlan,
    WriteResult,
    inspect_target_disk,
    save_bootloader_card_plan,
    save_enrol_plan,
    save_write_plan,
)

_DEFAULT_RUN_CLEAN_SUBPROCESS = run_clean_subprocess

#: Path to the single privileged child script started via ``sudo`` (R3).
WRITER_CHILD_SCRIPT: Path = Path(__file__).resolve().parent / "writer_child.py"

ConfirmFn = Callable[[str], str]
ProgressFn = Callable[[str], None]
ChildRunner = Callable[..., WriteResult]
EnrolChildRunner = Callable[..., EnrolResult]
BootloaderCardChildRunner = Callable[..., BootloaderCardResult]
InspectorRunner = Callable[..., DiskInspection]
StepCallback = Callable[[str, int], None]
PopenRegisterFn = Callable[[subprocess.Popen[bytes] | None], None]


class WriteError(RuntimeError):
    """Base error raised by the unprivileged ``write`` orchestrator."""


class SudoAuthRequiredError(WriteError):
    """Raised when ``sudo -n`` fails because sudo requires a password prompt (mass1 R3)."""


class WriteAbortedError(WriteError):
    """Raised when the operator declines confirmation before writing."""


def _is_sudo_password_required_stderr(stderr_text: str) -> bool:
    low = stderr_text.lower()
    return (
        "a password is required" in low
        or "password is required" in low
        or "no tty present" in low
        or "a terminal is required" in low
    )


_CHILD_STEP_PERCENTS: dict[str, tuple[str, int]] = {
    "clear-table": ("clear-table", 20),
    "bootsel": ("bootsel", 25),
    "boot-a": ("boot-a", 30),
    "root-a": ("root-a", 50),
    "boot-b": ("boot-b", 55),
    "root-b": ("root-b", 75),
    "machine-id-root-a": ("machine-id-a", 80),
    "machine-id-root-b": ("machine-id-b", 83),
    "data": ("data", 95),
    "gpt": ("gpt", 98),
}


def _parse_child_step_progress(line: str) -> tuple[str, int] | None:
    stripped = line.strip()
    if not stripped.startswith("["):
        return None
    end = stripped.find("]")
    if end <= 1:
        return None
    key = stripped[1:end]
    return _CHILD_STEP_PERCENTS.get(key)


@dataclass(frozen=True)
class ProvisionedMediumResult:
    """Summary returned after a medium has been completely written and verified."""

    batch_id: str
    station_id: str
    station_name: str
    host: str
    device_path: str
    gpt_guid: str
    bundle_release: str
    token_id: str | None
    token_prefix: str | None
    token_status: str | None
    ssh_host_key_fingerprints: dict[str, str]
    total_bytes: int
    total_seconds: float
    token_may_exist_on_server: bool = False
    token_pending_reason: str | None = None
    known_hosts_remove_command: str | None = None
    known_hosts_lines: tuple[str, ...] = ()
    previous_medium: dict[str, Any] | None = None
    unrevoked_token_ids: tuple[str, ...] = ()
    way: ledger.ProvisionWay = "reader"
    board_serial_suffix: str | None = None
    usb_port: str | None = None
    disk_link_speed: str | None = None
    bootloader_status: str | None = None
    bootloader_reason: str | None = None
    bootloader_date: str | None = None
    bootloader_sha256: str | None = None
    bootloader_seconds: float | None = None
    images_seconds: float | None = None
    images_bytes: int | None = None
    readback_seconds: float | None = None
    fleet_url: str | None = None
    written_at: str | None = None
    microphones_expected: int = 1

    @property
    def short_id(self) -> str:
        """Last six characters of ``station_id`` for the physical bench label (ADR-0057 §2.3)."""
        return self.station_id[-6:]

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict (zero secrets)."""
        out: dict[str, Any] = {
            "batch_id": self.batch_id,
            "station_id": self.station_id,
            "short_id": self.short_id,
            "station_name": self.station_name,
            "host": self.host,
            "device_path": self.device_path,
            "gpt_guid": self.gpt_guid,
            "bundle_release": self.bundle_release,
            "token_id": self.token_id,
            "token_prefix": self.token_prefix,
            "token_status": self.token_status,
            "ssh_host_key_fingerprints": dict(self.ssh_host_key_fingerprints),
            "total_bytes": self.total_bytes,
            "total_seconds": round(self.total_seconds, 4),
            "way": self.way,
        }
        if self.board_serial_suffix is not None:
            out["board_serial_suffix"] = self.board_serial_suffix
        if self.usb_port is not None:
            out["usb_port"] = self.usb_port
        if self.disk_link_speed is not None:
            out["disk_link_speed"] = self.disk_link_speed
        if self.bootloader_status is not None:
            bl_doc: dict[str, Any] = {"status": self.bootloader_status}
            if self.bootloader_reason is not None:
                bl_doc["reason"] = self.bootloader_reason
            if self.bootloader_date is not None:
                bl_doc["date"] = self.bootloader_date
            if self.bootloader_sha256 is not None:
                bl_doc["sha256"] = self.bootloader_sha256
            if self.bootloader_seconds is not None:
                bl_doc["seconds"] = round(self.bootloader_seconds, 4)
            out["bootloader"] = bl_doc
        if self.images_seconds is not None:
            out["images_seconds"] = round(self.images_seconds, 4)
        if self.images_bytes is not None:
            out["images_bytes"] = self.images_bytes
        if self.readback_seconds is not None:
            out["readback_seconds"] = round(self.readback_seconds, 4)
        if self.token_may_exist_on_server:
            out["token_may_exist_on_server"] = True
        if self.token_pending_reason is not None:
            out["token_pending_reason"] = self.token_pending_reason
        if self.known_hosts_remove_command is not None:
            out["known_hosts_remove_command"] = self.known_hosts_remove_command
        if self.known_hosts_lines:
            out["known_hosts_lines"] = list(self.known_hosts_lines)
        if self.previous_medium is not None:
            out["previous_medium"] = dict(self.previous_medium)
        if self.unrevoked_token_ids:
            out["unrevoked_token_ids"] = list(self.unrevoked_token_ids)
        return out


def _parse_child_refusal_json(
    stdout_bytes: bytes, *, redactor: SecretRedactor | None
) -> disks.DiskRefusalError | None:
    stdout_text = stdout_bytes.decode("utf-8", errors="replace").strip()
    if not stdout_text:
        return None
    with contextlib.suppress(json.JSONDecodeError):
        refusal_doc = json.loads(stdout_text)
        if (
            isinstance(refusal_doc, dict)
            and isinstance(refusal_doc.get("refusal_rule"), str)
            and isinstance(refusal_doc.get("detail"), str)
        ):
            detail_msg = refusal_doc["detail"]
            if redactor is not None:
                detail_msg = redactor.redact(detail_msg)
            return disks.DiskRefusalError(refusal_doc["refusal_rule"], detail_msg)
    return None


def stop_child_via_stdin_and_signal(popen: subprocess.Popen[bytes]) -> None:
    """Ask a privileged child to exit via stdin control pipe and SIGTERM (H1, M5, L1).

    Writing a ``STOP`` line and closing ``popen.stdin`` crosses ``sudo`` even when
    ``popen.terminate()`` fails with ``PermissionError`` against root ``sudo``.
    """
    stdin_stream = getattr(popen, "stdin", None)
    if stdin_stream is not None:
        with contextlib.suppress(OSError, ValueError):
            stdin_stream.write(b"STOP\n")
            stdin_stream.flush()
        with contextlib.suppress(OSError, ValueError):
            stdin_stream.close()
    if popen.poll() is None:
        with contextlib.suppress(OSError):
            popen.terminate()


def _infer_images_bytes(write_res: WriteResult) -> int | None:
    """Return image write bytes from *write_res* (explicit field or slot step timings, L6)."""
    if write_res.images_bytes is not None:
        return write_res.images_bytes
    slot_steps = {"boot-a", "root-a", "boot-b", "root-b"}
    # Each slot step records bytes_transferred = write + uncached read-back = 2x image bytes.
    slot_total = sum(
        s.bytes_transferred // 2
        for s in write_res.steps
        if s.step in slot_steps and s.bytes_transferred > 0
    )
    return slot_total if slot_total > 0 else None


def run_sudo_inspector(
    device_path: Path,
    *,
    redactor: SecretRedactor | None = None,
    runner: disks.SubprocessRunner | None = None,
    sudo_non_interactive: bool = False,
    shield_sigint: bool = False,
    popen_register: PopenRegisterFn | None = None,
    stop_check: Callable[[], bool] | None = None,
    timeout_s: float | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> DiskInspection:
    """Spawn the read-only root inspector via ``sudo writer_child.py --inspect`` (chief_2 #1)."""
    sudo_prefix = ["sudo", "-n"] if sudo_non_interactive else ["sudo"]
    cmd = [*sudo_prefix, sys.executable, str(WRITER_CHILD_SCRIPT), "--inspect", str(device_path)]
    if runner is not None:
        proc = runner(cmd, redactor=redactor, timeout=None)
    elif run_clean_subprocess is not _DEFAULT_RUN_CLEAN_SUBPROCESS:
        proc = run_clean_subprocess(cmd, redactor=redactor, timeout=None)
    else:
        cmd.append("--watch-stdin")
        if shield_sigint:
            cmd.append("--ignore-sigint")
        clean_env = assert_clean_subprocess_args(cmd, redactor=redactor)
        with subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=clean_env,
            process_group=0 if shield_sigint else None,
        ) as popen:
            out_stream = popen.stdout
            err_stream = popen.stderr
            assert out_stream is not None and err_stream is not None
            if popen_register is not None:
                popen_register(popen)
            stdout_chunks: list[bytes] = []
            stderr_chunks: list[bytes] = []

            def _drain(stream: Any, target: list[bytes]) -> None:
                target.append(stream.read())

            t_out = threading.Thread(target=_drain, args=(out_stream, stdout_chunks), daemon=True)
            t_err = threading.Thread(target=_drain, args=(err_stream, stderr_chunks), daemon=True)
            t_out.start()
            t_err.start()
            started_at = monotonic()
            try:
                if stop_check is None and timeout_s is None:
                    returncode = popen.wait()
                else:
                    while True:
                        if stop_check is not None and stop_check():
                            stop_child_via_stdin_and_signal(popen)
                            raise WriteError("privileged disk inspection cancelled")
                        if timeout_s is not None and (monotonic() - started_at) >= timeout_s:
                            stop_child_via_stdin_and_signal(popen)
                            raise WriteError(
                                f"privileged disk inspection timed out after {timeout_s:.0f}s"
                            )
                        try:
                            returncode = popen.wait(timeout=0.1)
                            break
                        except subprocess.TimeoutExpired:
                            continue
                t_out.join(timeout=2.0)
                t_err.join(timeout=2.0)
            finally:
                if popen.poll() is None:
                    stop_child_via_stdin_and_signal(popen)
                    with contextlib.suppress(OSError, subprocess.TimeoutExpired, KeyboardInterrupt):
                        popen.wait(timeout=2.0)
                    if popen.poll() is None:
                        with contextlib.suppress(OSError):
                            popen.kill()
                        with contextlib.suppress(
                            OSError, subprocess.TimeoutExpired, KeyboardInterrupt
                        ):
                            popen.wait(timeout=1.0)
                else:
                    stdin_stream = getattr(popen, "stdin", None)
                    if stdin_stream is not None:
                        with contextlib.suppress(OSError, ValueError):
                            stdin_stream.close()
                if popen_register is not None:
                    popen_register(None)
            proc = subprocess.CompletedProcess(
                cmd, returncode, b"".join(stdout_chunks), b"".join(stderr_chunks)
            )
    if proc.returncode != 0:
        refusal = _parse_child_refusal_json(proc.stdout, redactor=redactor)
        if refusal is not None:
            raise refusal
        stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
        if redactor is not None:
            stderr_text = redactor.redact(stderr_text)
        if sudo_non_interactive and _is_sudo_password_required_stderr(stderr_text):
            raise SudoAuthRequiredError(f"sudo re-authentication required: {stderr_text}")
        raise WriteError(
            f"privileged disk inspection failed: {stderr_text or f'exit status {proc.returncode}'}"
        )
    try:
        doc = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WriteError(f"privileged disk inspector returned invalid JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise WriteError("privileged disk inspector returned non-object JSON")
    return DiskInspection.from_dict(doc)


def _run_sudo_child_json(
    flag: str,
    plan_path: Path,
    *,
    label: str,
    redactor: SecretRedactor | None = None,
    progress_fn: ProgressFn | None = None,
    runner: disks.SubprocessRunner | None = None,
    sudo_non_interactive: bool = False,
    popen_register: PopenRegisterFn | None = None,
    shield_sigint: bool = False,
    stop_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run ``sudo writer_child.py <flag> <plan_path>``, streaming stderr and returning JSON."""
    sudo_prefix = ["sudo", "-n"] if sudo_non_interactive else ["sudo"]
    cmd = [*sudo_prefix, sys.executable, str(WRITER_CHILD_SCRIPT), flag, str(plan_path)]
    saw_write_started = False
    internal_markers = {CHILD_WRITE_STARTED_MARKER, CHILD_ENROL_FLEET_ENV_STARTED_MARKER}
    if runner is not None:
        try:
            proc = runner(cmd, redactor=redactor, timeout=None)
        except KeyboardInterrupt as exc:
            if not saw_write_started:
                raise PreWriteInterruptError(
                    f"privileged {label} cancelled before modifying medium"
                ) from exc
            raise
        except (OSError, ValueError, SecretLeakError) as exc:
            raise disks.DiskRefusalError(
                disks.RULE_PRE_WRITE,
                f"failed to start privileged {label} child before modifying medium: {exc}",
            ) from exc
        stderr_text = proc.stderr.decode("utf-8", errors="replace")
        if redactor is not None:
            stderr_text = redactor.redact(stderr_text)
        for line in stderr_text.splitlines():
            if line == CHILD_WRITE_STARTED_MARKER:
                saw_write_started = True
                continue
            if line in internal_markers:
                continue
            if progress_fn is not None and line.strip():
                progress_fn(line)
        stdout_bytes = proc.stdout
        returncode = proc.returncode
    else:
        cmd.append("--watch-stdin")
        if shield_sigint:
            cmd.append("--ignore-sigint")
        try:
            clean_env = assert_clean_subprocess_args(cmd, redactor=redactor)
            popen_cm = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=clean_env,
                process_group=0 if shield_sigint else None,
            )
        except (OSError, ValueError, SecretLeakError) as exc:
            raise disks.DiskRefusalError(
                disks.RULE_PRE_WRITE,
                f"failed to start privileged {label} child before modifying medium: {exc}",
            ) from exc
        stdout_chunks: list[bytes] = []
        stderr_lines: list[str] = []
        with popen_cm as popen:
            assert popen.stdout is not None and popen.stderr is not None
            if popen_register is not None:
                popen_register(popen)

            def _drain_stdout() -> None:
                assert popen.stdout is not None
                stdout_chunks.append(popen.stdout.read())

            def _consume_stderr_line(raw_line: bytes) -> None:
                nonlocal saw_write_started
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if redactor is not None:
                    line = redactor.redact(line)
                if line == CHILD_WRITE_STARTED_MARKER:
                    saw_write_started = True
                    return
                if line in internal_markers:
                    return
                stderr_lines.append(line)
                if progress_fn is not None and line:
                    progress_fn(line)

            out_thread = threading.Thread(target=_drain_stdout, daemon=True)
            out_thread.start()
            err_fd: int | None = None
            if stop_check is not None and hasattr(popen.stderr, "fileno"):
                with contextlib.suppress(OSError, ValueError):
                    err_fd = popen.stderr.fileno()
            err_buf = bytearray()

            def _flush_err_buf() -> None:
                if err_buf:
                    _consume_stderr_line(bytes(err_buf))
                    err_buf.clear()

            def _drain_err_fd_once(fd: int) -> bool:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    _flush_err_buf()
                    return False
                if not chunk:
                    _flush_err_buf()
                    return False
                err_buf.extend(chunk)
                while True:
                    nl = err_buf.find(b"\n")
                    if nl < 0:
                        break
                    raw_line = bytes(err_buf[: nl + 1])
                    del err_buf[: nl + 1]
                    _consume_stderr_line(raw_line)
                return True

            def _drain_err_fd_until_eof(fd: int, *, timeout_s: float) -> None:
                deadline = time.monotonic() + timeout_s
                while time.monotonic() < deadline:
                    remaining = max(0.01, deadline - time.monotonic())
                    try:
                        ready_tail, _, _ = select.select([fd], [], [], min(0.1, remaining))
                    except OSError:
                        break
                    if ready_tail:
                        if not _drain_err_fd_once(fd):
                            return
                    elif popen.poll() is not None:
                        # Child exited; drain any bytes still sitting in the kernel pipe.
                        while True:
                            try:
                                r_final, _, _ = select.select([fd], [], [], 0.0)
                            except OSError:
                                break
                            if not r_final or not _drain_err_fd_once(fd):
                                break
                        _flush_err_buf()
                        return
                _flush_err_buf()

            try:
                if err_fd is not None:
                    while True:
                        if stop_check is not None and stop_check():
                            stop_child_via_stdin_and_signal(popen)
                            # Drain any buffered/in-flight stderr lines (including
                            # CHILD_WRITE_STARTED_MARKER) before judging saw_write_started.
                            _drain_err_fd_until_eof(err_fd, timeout_s=2.0)
                            if popen.poll() is None:
                                with contextlib.suppress(OSError):
                                    popen.kill()
                                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                                    popen.wait(timeout=1.0)
                                _drain_err_fd_until_eof(err_fd, timeout_s=0.5)
                            break
                        try:
                            ready, _, _ = select.select([err_fd], [], [], 0.2)
                        except OSError:
                            break
                        if not ready:
                            if popen.poll() is not None:
                                _drain_err_fd_until_eof(err_fd, timeout_s=0.5)
                                break
                            continue
                        if not _drain_err_fd_once(err_fd):
                            break
                else:
                    for raw_line in popen.stderr:
                        _consume_stderr_line(raw_line)
                out_thread.join(timeout=5.0)
                returncode = popen.wait()
            except KeyboardInterrupt as exc:
                # L5 (R22) & M1: a SIGINT reaching only the parent may not stop the root
                # child (terminate() on sudo raises PermissionError). Keep draining stderr
                # until EOF regardless of repeated interrupts so a late
                # CHILD_WRITE_STARTED_MARKER is never missed and the child pipe never
                # blocks; wait for child exit, and never let PermissionError or
                # TimeoutExpired replace the interrupt.
                if popen.poll() is None:
                    stop_child_via_stdin_and_signal(popen)
                if popen.poll() is None and progress_fn is not None:
                    progress_fn(
                        f"Interrupt received; waiting for privileged {label} child to finish..."
                    )
                consecutive_kbi = 0
                interrupt_deadline = time.monotonic() + 15.0
                while time.monotonic() < interrupt_deadline:
                    try:
                        raw_line = next(popen.stderr)
                        consecutive_kbi = 0
                    except StopIteration:
                        _flush_err_buf()
                        break
                    except KeyboardInterrupt:
                        consecutive_kbi += 1
                        if popen.poll() is not None and consecutive_kbi >= 2:
                            _flush_err_buf()
                            break
                        if popen.poll() is None and progress_fn is not None:
                            progress_fn(f"Still waiting for privileged {label} child to finish...")
                        continue
                    if err_buf:
                        raw_line = bytes(err_buf) + raw_line
                        err_buf.clear()
                    _consume_stderr_line(raw_line)
                wait_rounds = 0
                while (
                    popen.poll() is None
                    and time.monotonic() < interrupt_deadline
                    and wait_rounds < 60
                ):
                    wait_rounds += 1
                    try:
                        popen.wait(timeout=0.5)
                    except (subprocess.TimeoutExpired, KeyboardInterrupt):
                        continue
                    except OSError:
                        break
                if popen.poll() is None:
                    with contextlib.suppress(OSError):
                        popen.kill()
                    with contextlib.suppress(OSError, subprocess.TimeoutExpired, KeyboardInterrupt):
                        popen.wait(timeout=1.0)
                join_rounds = 0
                while out_thread.is_alive() and join_rounds < 10:
                    join_rounds += 1
                    try:
                        out_thread.join(timeout=0.5)
                    except KeyboardInterrupt:
                        continue
                if not saw_write_started and popen.poll() is not None:
                    raise PreWriteInterruptError(
                        f"privileged {label} cancelled before modifying medium"
                    ) from exc
                raise
            finally:
                if popen.poll() is None:
                    stop_child_via_stdin_and_signal(popen)
                    with contextlib.suppress(OSError, subprocess.TimeoutExpired, KeyboardInterrupt):
                        popen.wait(timeout=2.0)
                    if popen.poll() is None:
                        with contextlib.suppress(OSError):
                            popen.kill()
                        with contextlib.suppress(
                            OSError, subprocess.TimeoutExpired, KeyboardInterrupt
                        ):
                            popen.wait(timeout=1.0)
                else:
                    stdin_stream = getattr(popen, "stdin", None)
                    if stdin_stream is not None:
                        with contextlib.suppress(OSError, ValueError):
                            stdin_stream.close()
                if popen_register is not None:
                    popen_register(None)
        stdout_bytes = b"".join(stdout_chunks)
        stderr_text = "\n".join(stderr_lines)

    if returncode != 0:
        if not saw_write_started:
            if sudo_non_interactive and _is_sudo_password_required_stderr(stderr_text):
                raise SudoAuthRequiredError(f"sudo re-authentication required: {stderr_text}")
            refusal = _parse_child_refusal_json(stdout_bytes, redactor=redactor)
            if refusal is not None:
                raise refusal
        detail = stderr_text.strip() or f"exit status {returncode}"
        if not saw_write_started:
            raise disks.DiskRefusalError(
                disks.RULE_PRE_WRITE,
                f"privileged {label} child failed before modifying medium: {detail}",
            )
        raise WriteError(f"privileged {label} child failed: {detail}")
    try:
        doc = json.loads(stdout_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WriteError(f"privileged {label} child returned invalid JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise WriteError(f"privileged {label} child returned non-object JSON")
    return doc


def run_sudo_writer_child(
    plan_path: Path,
    *,
    redactor: SecretRedactor | None = None,
    progress_fn: ProgressFn | None = None,
    runner: disks.SubprocessRunner | None = None,
    sudo_non_interactive: bool = False,
    popen_register: PopenRegisterFn | None = None,
    shield_sigint: bool = False,
    stop_check: Callable[[], bool] | None = None,
) -> WriteResult:
    """Spawn the single privileged child via ``sudo`` and stream stderr progress live (M3)."""
    doc = _run_sudo_child_json(
        "--plan",
        plan_path,
        label="writer",
        redactor=redactor,
        progress_fn=progress_fn,
        runner=runner,
        sudo_non_interactive=sudo_non_interactive,
        popen_register=popen_register,
        shield_sigint=shield_sigint,
        stop_check=stop_check,
    )
    try:
        raw_steps = doc.get("steps")
        parsed_steps: list[StepTiming] = []
        if isinstance(raw_steps, list):
            for s in raw_steps:
                if isinstance(s, dict) and "step" in s:
                    parsed_steps.append(
                        StepTiming(
                            step=str(s["step"]),
                            bytes_transferred=int(s.get("bytes_transferred", 0)),
                            seconds=float(s.get("seconds", 0.0)),
                        )
                    )
        raw_img_s = doc.get("images_seconds")
        raw_img_b = doc.get("images_bytes")
        raw_rb_s = doc.get("readback_seconds")
        return WriteResult(
            gpt_guid=str(doc["gpt_guid"]),
            total_bytes=int(doc["total_bytes"]),
            total_seconds=float(doc["total_seconds"]),
            steps=tuple(parsed_steps),
            images_seconds=float(raw_img_s) if isinstance(raw_img_s, (int, float)) else None,
            images_bytes=(
                int(raw_img_b)
                if isinstance(raw_img_b, int) and not isinstance(raw_img_b, bool)
                else None
            ),
            readback_seconds=float(raw_rb_s) if isinstance(raw_rb_s, (int, float)) else None,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise WriteError(f"privileged writer child returned malformed result JSON: {exc}") from exc


def run_sudo_bootloader_card_child(
    plan_path: Path,
    *,
    redactor: SecretRedactor | None = None,
    progress_fn: ProgressFn | None = None,
    runner: disks.SubprocessRunner | None = None,
) -> BootloaderCardResult:
    """Spawn the single privileged child via ``sudo --bootloader-card-plan`` (mass1 R9)."""
    doc = _run_sudo_child_json(
        "--bootloader-card-plan",
        plan_path,
        label="bootloader-card",
        redactor=redactor,
        progress_fn=progress_fn,
        runner=runner,
    )
    try:
        raw_files = doc.get("files_written")
        if not isinstance(raw_files, list) or not all(isinstance(x, str) for x in raw_files):
            raise KeyError("files_written")
        return BootloaderCardResult(
            files_written=tuple(raw_files),
            partition_offset_bytes=int(doc["partition_offset_bytes"]),
            partition_size_bytes=int(doc["partition_size_bytes"]),
            total_seconds=float(doc["total_seconds"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise WriteError(
            f"privileged bootloader-card child returned malformed result JSON: {exc}"
        ) from exc


def run_sudo_enrol_child(
    plan_path: Path,
    *,
    redactor: SecretRedactor | None = None,
    progress_fn: ProgressFn | None = None,
    runner: disks.SubprocessRunner | None = None,
) -> EnrolResult:
    """Spawn the single privileged child via ``sudo --enrol-plan`` for ``enrol`` (R8)."""
    doc = _run_sudo_child_json(
        "--enrol-plan",
        plan_path,
        label="enrol",
        redactor=redactor,
        progress_fn=progress_fn,
        runner=runner,
    )
    try:
        return EnrolResult(
            gpt_guid=str(doc["gpt_guid"]),
            data_offset_bytes=int(doc["data_offset_bytes"]),
            silvasonic_gid=int(doc["silvasonic_gid"]),
            total_seconds=float(doc["total_seconds"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise WriteError(f"privileged enrol child returned malformed result JSON: {exc}") from exc


def _select_readback_files(manifest: staging.DataManifest) -> tuple[str, ...]:
    """Select every identity and critical file under ``data/`` whose content must be read back."""
    selected: list[str] = []
    for entry in manifest.entries:
        if entry.kind != "file":
            continue
        if (
            entry.rel_path.startswith("identity/")
            or entry.rel_path.startswith("host/ssh/")
            or entry.rel_path
            in {
                "host/machine-id",
                "host/hostname",
                "host/wifi-country",
                "update/state.json",
                "update/provisioned.json",
            }
            or entry.rel_path.startswith("host/NetworkManager/system-connections/")
        ):
            selected.append(entry.rel_path)
    return tuple(selected)


@dataclass(frozen=True)
class _DiscoveryContext:
    """Transport, board, bootloader, and link-speed metadata from target disk discovery."""

    way: ledger.ProvisionWay
    board: bootloader.UsbBootBoard | None = None
    bootloader_outcome: bootloader.BootloaderOutcome | None = None
    disk_link_speed: str | None = None


def _assert_single_board_medium(
    candidates: Sequence[disks.DiskInfo],
    *,
    board: bootloader.UsbBootBoard,
    sys_block_root: Path,
) -> list[disks.DiskInfo]:
    """Return whole disks with media on *board*'s USB port and refuse >1 medium (D5, L6)."""
    on_board = [
        d
        for d in candidates
        if d.disk_type == "disk"
        and d.size_bytes > 0
        and disks.resolve_disk_usb_port(d, sys_block_root=sys_block_root) == board.usb_port
    ]
    if len(on_board) > 1:
        listing = "; ".join(d.describe() for d in on_board)
        raise disks.DiskError(
            f"more than one medium appeared on board ...{board.serial_suffix} "
            f"(USB port {board.usb_port}): {listing}. Remove either the SD card or the "
            "NVMe SSD before writing — two media with the same partition labels in one "
            "station are not safe"
        )
    return on_board


#: Tries to bring one board into USB disk mode before the command gives up.
USB_DISK_MODE_TRIES: int = 3


def enter_usb_disk_mode(
    board: bootloader.UsbBootBoard,
    *,
    rpiboot_bin: str,
    gadget_dir: Path,
    rpiboot_timeout_s: int = disks.RPIBOOT_TIMEOUT_S,
    pinned_usb_port: str | None = None,
    sys_usb_root: Path = bootloader.DEFAULT_SYS_USB_ROOT,
    replug_timeout_s: float = bootloader.REPLUG_WAIT_TIMEOUT_S,
    sudo_non_interactive: bool = False,
    runner: disks.SubprocessRunner = run_clean_subprocess,
    redactor: SecretRedactor | None = None,
    progress_fn: ProgressFn,
    monotonic: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    stop_check: Callable[[], bool] | None = None,
) -> bootloader.UsbBootBoard:
    """Bring *board* into USB disk mode and return it as last seen on its USB port.

    ``rpiboot`` can hang while the board loads its files, and only a reconnect helps then.
    Every try but the last has a short limit; after it the operator reconnects the board and
    the next try starts by itself. Nothing is written to the board or its medium here.
    """
    for attempt in range(1, USB_DISK_MODE_TRIES + 1):
        last = attempt == USB_DISK_MODE_TRIES
        limit_s = (
            rpiboot_timeout_s if last else min(rpiboot_timeout_s, disks.RPIBOOT_DISK_MODE_TRY_S)
        )
        try:
            disks.boot_rpiboot_usb_disk_mode(
                rpiboot_bin,
                gadget_dir,
                serial=board.serial,
                timeout_s=limit_s,
                sudo_non_interactive=sudo_non_interactive,
                redactor=redactor,
                runner=runner,
                progress_fn=progress_fn,
            )
            return board
        except disks.RpibootTransferError as exc:
            if last or (stop_check is not None and stop_check()):
                raise
            # The stuck second stage carries a newer devnum than *board*: take it as the
            # one to leave, so that it does not count as the reconnected board.
            want_serial = board.serial.strip().lower()
            stuck = next(
                (
                    b
                    for b in bootloader.list_rpiboot_boards(sys_usb_root=sys_usb_root)
                    if b.serial.strip().lower() == want_serial
                ),
                board,
            )
            progress_fn(
                f"Board ...{board.serial_suffix} did not enter USB disk mode (try {attempt} of "
                f"{USB_DISK_MODE_TRIES}; its medium is untouched): {bootloader.REPLUG_STEPS}. "
                "The next try starts by itself."
            )
            try:
                board = bootloader.wait_for_board_replug(
                    stuck,
                    pinned_usb_port=pinned_usb_port,
                    sys_usb_root=sys_usb_root,
                    prompt_after_s=replug_timeout_s + 1.0,
                    timeout_s=replug_timeout_s,
                    monotonic=monotonic,
                    sleep_fn=sleep_fn,
                    progress_fn=progress_fn,
                    stop_check=stop_check,
                )
            except bootloader.BootloaderError:
                raise exc from None
    raise AssertionError("unreachable: the last try returns or raises")


def _discover_target_disk(
    *,
    device: Path | None,
    rpiboot: bool,
    gadget_dir: Path | None,
    rpiboot_timeout_s: int,
    facts_reader: disks.DiskFactsReader,
    rpiboot_runner: disks.SubprocessRunner,
    redactor: SecretRedactor,
    progress_fn: ProgressFn,
    settle_s: float,
    poll_interval_s: float,
    _allow_sparse_file_for_tests: bool,
    usb_port: str | None = None,
    board_suffix: str | None = None,
    bootloader_mode: bootloader.BootloaderMode | None = None,
    run_bootloader: bool = False,
    root_img_path: Path | None = None,
    cache_dir: Path | None = None,
    bootloader_state_path: Path | None = None,
    bootloader_config_path: Path = bootloader.DEFAULT_BOOTLOADER_CONFIG_PATH,
    sys_usb_root: Path = bootloader.DEFAULT_SYS_USB_ROOT,
    sys_block_root: Path = Path("/sys/block"),
    board_timeout_s: float = bootloader.BOARD_WAIT_TIMEOUT_S,
    replug_prompt_after_s: float = bootloader.REPLUG_PROMPT_AFTER_S,
    replug_timeout_s: float = bootloader.REPLUG_WAIT_TIMEOUT_S,
    python_runner: disks.SubprocessRunner = run_clean_subprocess,
    monotonic: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    pre_board_confirm_fn: Callable[[bootloader.UsbBootBoard, str], None] | None = None,
) -> tuple[disks.DiskInfo, list[disks.DiskInfo], _DiscoveryContext]:
    """Find the target disk via ``--device``, ``--usb``/``--rpiboot``, or newly inserted media."""
    if not rpiboot:
        if usb_port is not None or board_suffix is not None:
            raise WriteError("--usb-port and --board require --usb")
        if bootloader_mode is not None:
            raise WriteError("--bootloader requires --usb")

    if device is not None and not rpiboot:
        all_disks = facts_reader()
        target = disks.resolve_device_disk(
            device, all_disks, _allow_sparse_file_for_tests=_allow_sparse_file_for_tests
        )
        link_speed = disks.resolve_disk_usb_speed(
            target, sys_block_root=sys_block_root, sys_usb_root=sys_usb_root
        )
        return target, all_disks, _DiscoveryContext(way="reader", disk_link_speed=link_speed)

    if rpiboot:
        rpiboot_bin = shutil.which("rpiboot")
        if rpiboot_bin is None:
            raise disks.RpibootError("rpiboot is not installed on PATH")
        resolved_gadget = disks.find_rpiboot_gadget(Path(rpiboot_bin), gadget_dir=gadget_dir)

        effective_bl_mode: bootloader.BootloaderMode = (
            bootloader_mode if bootloader_mode is not None else "auto"
        )
        effective_cache = cache_dir if cache_dir is not None else bundle_cache.default_cache_dir()
        effective_bl_cache = (
            bootloader_state_path
            if bootloader_state_path is not None
            else bootloader.default_bootloader_cache_path(effective_cache)
        )
        pre_bl_payload: bootloader.BootloaderPayload | None = None
        if run_bootloader and effective_bl_mode != "never":
            assert root_img_path is not None
            # R11 L2/L5: verify bundle bootloader presence and minimum date (>= 2025-03-10)
            # BEFORE touching any board or asking the operator.
            pre_bl_payload = bootloader.extract_bootloader_from_root_img(
                root_img_path, redactor=redactor
            )

        # R2: discover board in sysfs (0a5c:2712) BEFORE any sudo or rpiboot call.
        board = bootloader.wait_for_rpiboot_board(
            usb_port=usb_port,
            board_suffix=board_suffix,
            sys_usb_root=sys_usb_root,
            timeout_s=board_timeout_s,
            poll_interval_s=poll_interval_s,
            monotonic=monotonic,
            sleep_fn=sleep_fn,
            progress_fn=progress_fn,
        )

        # R11 L1: ask operator consent BEFORE any bootloader flash or rpiboot call.
        if pre_board_confirm_fn is not None:
            if run_bootloader:
                _will_write, bl_desc = bootloader.plan_board_bootloader_action(
                    board,
                    payload=pre_bl_payload,
                    mode=effective_bl_mode,
                    cache_path=effective_bl_cache,
                    config_path=bootloader_config_path,
                    python_runner=python_runner,
                    progress_fn=progress_fn,
                    redactor=redactor,
                )
            else:
                bl_desc = "unchanged (enrol enters USB disk mode only)"
            pre_board_confirm_fn(board, bl_desc)

        # D1-D4 & R3: bootloader step comes FIRST, then the medium. Each rpiboot step
        # refreshes foreground sudo (`sudo -v`) right before invoking `sudo -n ... rpiboot`
        # so a timestamp that lapses during flash or replug prompts cleanly on /dev/tty.
        bl_outcome: bootloader.BootloaderOutcome | None = None
        if run_bootloader:
            assert root_img_path is not None
            board, bl_outcome = bootloader.ensure_board_bootloader(
                board,
                root_img=root_img_path,
                mode=effective_bl_mode,
                rpiboot_bin=rpiboot_bin,
                cache_path=effective_bl_cache,
                pinned_usb_port=usb_port,
                config_path=bootloader_config_path,
                sys_usb_root=sys_usb_root,
                rpiboot_timeout_s=rpiboot_timeout_s,
                replug_prompt_after_s=replug_prompt_after_s,
                replug_timeout_s=replug_timeout_s,
                rpiboot_runner=rpiboot_runner,
                python_runner=python_runner,
                progress_fn=progress_fn,
                redactor=redactor,
                monotonic=monotonic,
                sleep_fn=sleep_fn,
                sudo_non_interactive=False,
                pre_extracted_payload=pre_bl_payload,
            )

        try:
            before = facts_reader()
            progress_fn(
                f"Booting board ...{board.serial_suffix} (USB port {board.usb_port}) into USB disk "
                "mode..."
            )
            try:
                board = enter_usb_disk_mode(
                    board,
                    rpiboot_bin=rpiboot_bin,
                    gadget_dir=resolved_gadget,
                    rpiboot_timeout_s=rpiboot_timeout_s,
                    pinned_usb_port=usb_port,
                    sys_usb_root=sys_usb_root,
                    replug_timeout_s=replug_timeout_s,
                    sudo_non_interactive=False,
                    redactor=redactor,
                    runner=rpiboot_runner,
                    progress_fn=progress_fn,
                    monotonic=monotonic,
                    sleep_fn=sleep_fn,
                )
            except disks.RpibootError as exc:
                if bl_outcome is not None and bl_outcome.status == "written":
                    raise disks.RpibootError(
                        f"{exc} (bootloader on board ...{board.serial_suffix} is already updated "
                        "and cached — unplug USB-C, hold the power button, reconnect USB-C, and "
                        "repeat the command to enter USB disk mode)"
                    ) from exc
                raise
            progress_fn(
                f"Waiting for the medium (SD card or SSD) on board ...{board.serial_suffix} "
                f"(USB port {board.usb_port}) to appear..."
            )

            def _on_board_port(candidate: disks.DiskInfo) -> bool:
                return (
                    disks.resolve_disk_usb_port(candidate, sys_block_root=sys_block_root)
                    == board.usb_port
                )

            appeared = disks.wait_for_new_disk(
                before,
                facts_reader=facts_reader,
                disk_filter=_on_board_port,
                settle_s=settle_s,
                poll_interval_s=poll_interval_s,
                monotonic=monotonic,
                sleep_fn=sleep_fn,
            )
            if not appeared:
                raise disks.DiskError(
                    f"no medium appeared on board ...{board.serial_suffix} "
                    f"(USB port {board.usb_port}) before timeout"
                )
            # D5 & L6: check both the settled list and the final listing for a second medium on
            # the board's USB port (e.g. an NVMe SSD finishing enumeration after an SD card).
            _assert_single_board_medium(appeared, board=board, sys_block_root=sys_block_root)
            all_after = facts_reader()
            _assert_single_board_medium(all_after, board=board, sys_block_root=sys_block_root)
        except KeyboardInterrupt as exc:
            if bl_outcome is not None and bl_outcome.status == "written":
                raise PreWriteInterruptError(
                    f"cancelled before modifying medium (medium untouched; note: Raspberry Pi 5 "
                    f"bootloader on board ...{board.serial_suffix} was already updated "
                    f"({bl_outcome.date or 'current'}) and cached)"
                ) from exc
            raise
        chosen = appeared[0]
        if device is not None:
            dev_real = str(device.resolve())
            if chosen.path != str(device) and chosen.real_path != dev_real:
                raise disks.DiskError(
                    f"device {device} is not the medium on board USB port {board.usb_port} "
                    f"(found {chosen.path})"
                )
        link_speed = disks.resolve_disk_usb_speed(
            chosen, sys_block_root=sys_block_root, sys_usb_root=sys_usb_root
        )
        return (
            chosen,
            all_after,
            _DiscoveryContext(
                way="usb",
                board=board,
                bootloader_outcome=bl_outcome,
                disk_link_speed=link_speed,
            ),
        )

    before = facts_reader()
    progress_fn("Insert the blank card or USB enclosure now; waiting for a new disk...")
    appeared = disks.wait_for_new_disk(
        before,
        facts_reader=facts_reader,
        settle_s=settle_s,
        poll_interval_s=poll_interval_s,
        monotonic=monotonic,
        sleep_fn=sleep_fn,
    )
    if device is not None:
        dev_real = str(device.resolve())
        appeared = [d for d in appeared if d.path == str(device) or d.real_path == dev_real]
    if not appeared:
        raise disks.DiskError("no new target disk appeared before timeout")
    if len(appeared) > 1:
        listing = ", ".join(d.path for d in appeared)
        raise disks.DiskError(
            f"more than one new disk appeared ({listing}); pass --device <path> to choose one"
        )
    all_after = facts_reader()
    link_speed = disks.resolve_disk_usb_speed(
        appeared[0], sys_block_root=sys_block_root, sys_usb_root=sys_usb_root
    )
    return appeared[0], all_after, _DiscoveryContext(way="reader", disk_link_speed=link_speed)


def _build_confirmation_prompt(
    disk: disks.DiskInfo,
    station: batch.StationSpec,
    *,
    station_id: str,
    batch_spec: batch.BatchSpec,
    bundle_release: str,
    figures: disks.SizeFigures | None,
    needs_serial_override: bool,
    needs_size_model_override: bool,
    needs_wipe_serial: bool,
    needs_replace_own_serial: bool = False,
    replace_own_notice: str | None = None,
    contents_summary: str | None = None,
    prior_medium_warning: str | None = None,
    board: bootloader.UsbBootBoard | None = None,
    bootloader_outcome: bootloader.BootloaderOutcome | None = None,
) -> str:
    mic_desc = (
        f"{station.microphones_expected}x {station.microphone_profile or 'any'}"
        if station.microphones_expected > 0
        else "none"
    )
    net_desc = "+".join(station.hardware.network) if station.hardware.network else "none"
    fan_desc = "yes" if station.hardware.fan else "no"
    lines = [
        f"Target disk: {disk.describe()}",
        f"Station:     {station.name} (host={station.host}, group={batch_spec.group}, "
        f"id=...{station_id[-6:]})",
        f"Bundle:      {bundle_release}",
        f"Hardware:    RAM>={station.hardware.ram_gib_min} GiB, fan={fan_desc}, "
        f"medium={station.hardware.medium}, network={net_desc}, "
        f"power={station.hardware.power}, mic={mic_desc}",
    ]
    if board is not None:
        lines.append(f"Board:       ...{board.serial_suffix} (USB port {board.usb_port})")
    if bootloader_outcome is not None:
        lines.append(f"Bootloader:  {bootloader_outcome.describe()}")
    if contents_summary is not None:
        lines.append(f"Contents:    {contents_summary}")
    if figures is not None:
        lines.append(disks.format_size_figures_table(figures))
    if replace_own_notice is not None:
        lines.append(replace_own_notice)
    if prior_medium_warning is not None:
        lines.append(prior_medium_warning)

    if needs_size_model_override:
        expected_gib = f"{disk.size_bytes / (1024**3):.1f}"
        lines.append(
            f"Disk serial is empty or duplicated. Type '{expected_gib} {disk.model}' "
            "to confirm overwriting this disk: "
        )
    elif needs_serial_override or needs_wipe_serial or needs_replace_own_serial:
        lines.append(
            f"All data on {disk.path} will be erased. Type serial '{disk.serial}' to confirm: "
        )
    else:
        lines.append(f"All data on {disk.path} will be erased. Write this medium? [y/N]: ")
    return "\n".join(lines)


def _needs_serial_check_override(disk: disks.DiskInfo, all_disks: Sequence[disks.DiskInfo]) -> bool:
    serial = disk.serial.strip()
    if not serial:
        return True
    return any(
        other.real_path != disk.real_path and other.serial.strip() == serial for other in all_disks
    )


@dataclass(frozen=True)
class _DiskOverrideFlags:
    """Typed confirmation requirements computed once from inspected disk facts (F6)."""

    needs_fixed_serial: bool
    needs_size_model: bool
    needs_wipe_serial: bool
    needs_replace_own_serial: bool
    pre_skip: frozenset[str]


@dataclass(frozen=True)
class _ParsedConfirmation:
    """Operator confirmation values parsed once for both full writes and ``enrol`` (F6)."""

    confirmed_serial: str | None = None
    confirmed_wipe_serial: str | None = None
    confirmed_replace_serial: str | None = None
    confirmed_model: str | None = None
    confirmed_size_gib: str | None = None


def _discover_and_inspect_target_disk(
    *,
    device: Path | None,
    rpiboot: bool,
    gadget_dir: Path | None,
    rpiboot_timeout_s: int,
    facts_reader: disks.DiskFactsReader,
    rpiboot_runner: disks.SubprocessRunner,
    inspector_runner: InspectorRunner | None,
    redactor: SecretRedactor,
    progress_fn: ProgressFn,
    settle_s: float,
    poll_interval_s: float,
    _allow_sparse_file_for_tests: bool,
    usb_port: str | None = None,
    board_suffix: str | None = None,
    bootloader_mode: bootloader.BootloaderMode | None = None,
    run_bootloader: bool = False,
    root_img_path: Path | None = None,
    cache_dir: Path | None = None,
    bootloader_state_path: Path | None = None,
    bootloader_config_path: Path = bootloader.DEFAULT_BOOTLOADER_CONFIG_PATH,
    sys_usb_root: Path = bootloader.DEFAULT_SYS_USB_ROOT,
    sys_block_root: Path = Path("/sys/block"),
    board_timeout_s: float = bootloader.BOARD_WAIT_TIMEOUT_S,
    replug_prompt_after_s: float = bootloader.REPLUG_PROMPT_AFTER_S,
    replug_timeout_s: float = bootloader.REPLUG_WAIT_TIMEOUT_S,
    python_runner: disks.SubprocessRunner = run_clean_subprocess,
    monotonic: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    pre_board_confirm_fn: Callable[[bootloader.UsbBootBoard, str], None] | None = None,
) -> tuple[DiskInspection, _DiscoveryContext]:
    """Shared disk discovery + read-only root inspection used by write, replace, and enrol (F6)."""
    discovered_disk, _discovered_all, discovery_ctx = _discover_target_disk(
        device=device,
        rpiboot=rpiboot,
        gadget_dir=gadget_dir,
        rpiboot_timeout_s=rpiboot_timeout_s,
        facts_reader=facts_reader,
        rpiboot_runner=rpiboot_runner,
        redactor=redactor,
        progress_fn=progress_fn,
        settle_s=settle_s,
        poll_interval_s=poll_interval_s,
        _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
        usb_port=usb_port,
        board_suffix=board_suffix,
        bootloader_mode=bootloader_mode,
        run_bootloader=run_bootloader,
        root_img_path=root_img_path,
        cache_dir=cache_dir,
        bootloader_state_path=bootloader_state_path,
        bootloader_config_path=bootloader_config_path,
        sys_usb_root=sys_usb_root,
        sys_block_root=sys_block_root,
        board_timeout_s=board_timeout_s,
        replug_prompt_after_s=replug_prompt_after_s,
        replug_timeout_s=replug_timeout_s,
        python_runner=python_runner,
        monotonic=monotonic,
        sleep_fn=sleep_fn,
        pre_board_confirm_fn=pre_board_confirm_fn,
    )
    if inspector_runner is not None:
        return inspector_runner(Path(discovered_disk.path), redactor=redactor), discovery_ctx
    if _allow_sparse_file_for_tests:
        return (
            inspect_target_disk(
                Path(discovered_disk.path),
                facts_reader=facts_reader,
                redactor=redactor,
                _allow_sparse_file_for_tests=True,
            ),
            discovery_ctx,
        )
    return run_sudo_inspector(Path(discovered_disk.path), redactor=redactor), discovery_ctx


def _compute_disk_override_flags(
    disk: disks.DiskInfo,
    all_disks: Sequence[disks.DiskInfo],
    pre_probe: disks.ExistingStationProbe,
    *,
    explicit_device: bool,
    wipe: bool = False,
    is_replace: bool = False,
    station_id: str | None = None,
    base_skip: frozenset[str] = frozenset(),
) -> _DiskOverrideFlags:
    """Compute which typed confirmation overrides apply and pre-confirmation skip rules (F6)."""
    needs_fixed_serial = (
        explicit_device
        and disk.tran not in disks.ALLOWED_REMOVABLE_TRANSPORTS
        and not disk.removable
        and disks.RULE_FIXED_DISK not in base_skip
    )
    needs_size_model = (
        explicit_device
        and _needs_serial_check_override(disk, all_disks)
        and disks.RULE_SERIAL not in base_skip
    )
    needs_wipe_serial = wipe and disks.RULE_STATION_DATA not in base_skip
    needs_replace_own_serial = (
        is_replace
        and not wipe
        and station_id is not None
        and pre_probe.has_six_labels
        and pre_probe.probe_error is None
        and pre_probe.station_id == station_id
        and disks.RULE_STATION_DATA not in base_skip
    )
    pre_skip = set(base_skip)
    if needs_fixed_serial and disk.serial.strip():
        pre_skip.add(disks.RULE_FIXED_DISK)
    if needs_size_model:
        pre_skip.add(disks.RULE_SERIAL)
    if (needs_wipe_serial or needs_replace_own_serial) and disk.serial.strip():
        pre_skip.add(disks.RULE_STATION_DATA)
    return _DiskOverrideFlags(
        needs_fixed_serial=needs_fixed_serial,
        needs_size_model=needs_size_model,
        needs_wipe_serial=needs_wipe_serial,
        needs_replace_own_serial=needs_replace_own_serial,
        pre_skip=frozenset(pre_skip),
    )


def _parse_confirmation_answer(
    answer: str,
    overrides: _DiskOverrideFlags,
    *,
    action_label: str,
) -> _ParsedConfirmation:
    """Parse one operator confirmation answer into typed override fields (F6)."""
    trimmed = answer.strip()
    if overrides.needs_size_model:
        parts = trimmed.split(None, 1)
        if len(parts) == 2:
            return _ParsedConfirmation(confirmed_size_gib=parts[0], confirmed_model=parts[1])
        return _ParsedConfirmation()
    if (
        overrides.needs_fixed_serial
        or overrides.needs_wipe_serial
        or overrides.needs_replace_own_serial
    ):
        return _ParsedConfirmation(
            confirmed_serial=trimmed if overrides.needs_fixed_serial else None,
            confirmed_wipe_serial=trimmed if overrides.needs_wipe_serial else None,
            confirmed_replace_serial=trimmed if overrides.needs_replace_own_serial else None,
        )
    if trimmed.lower() not in {"y", "yes"}:
        raise WriteAbortedError(f"{action_label} cancelled by operator; disk untouched")
    return _ParsedConfirmation()


def _bootloader_changed_note(
    discovery_ctx: _DiscoveryContext | None,
) -> str:
    """Return a concise note when the board's bootloader was already updated in this run (L1)."""
    if (
        discovery_ctx is None
        or discovery_ctx.board is None
        or discovery_ctx.bootloader_outcome is None
        or discovery_ctx.bootloader_outcome.status != "written"
    ):
        return ""
    date_part = discovery_ctx.bootloader_outcome.date or "current"
    return (
        f" (note: board ...{discovery_ctx.board.serial_suffix} bootloader was already updated "
        f"to {date_part} and cached)"
    )


def _provision_full_medium(
    batch_path: Path,
    *,
    mode: Literal["write", "replace"],
    station_name: str | None = None,
    device: Path | None = None,
    wipe: bool = False,
    rpiboot: bool = False,
    usb_port: str | None = None,
    board_suffix: str | None = None,
    bootloader_mode: bootloader.BootloaderMode | None = None,
    gadget_dir: Path | None = None,
    rpiboot_timeout_s: int = disks.RPIBOOT_TIMEOUT_S,
    keyring_path: Path = DEFAULT_KEYRING_PATH,
    cache_dir: Path | None = None,
    model_cache: Path | None = None,
    secret_command: str | Sequence[str] | None = None,
    fleet_admin_url: str | None = None,
    fleet_transport: fleet_client.HttpTransport | None = None,
    facts_reader: disks.DiskFactsReader = disks.read_disk_facts,
    confirm_fn: ConfirmFn | None = None,
    prompt_text: Callable[[str], str] | None = None,
    prompt_secret: Callable[[str], str] | None = None,
    inspector_runner: InspectorRunner | None = None,
    child_runner: ChildRunner | None = None,
    rpiboot_runner: disks.SubprocessRunner = run_clean_subprocess,
    python_runner: disks.SubprocessRunner = run_clean_subprocess,
    unmount_runner: disks.SubprocessRunner = run_clean_subprocess,
    progress_fn: ProgressFn | None = None,
    persistence_tsv: Path = DEFAULT_PERSISTENCE_TSV,
    required_platform: str = bundle_cache.REQUIRED_PLATFORM,
    settle_s: float = disks.SETTLE_S,
    poll_interval_s: float = 0.5,
    sys_usb_root: Path = bootloader.DEFAULT_SYS_USB_ROOT,
    sys_block_root: Path = Path("/sys/block"),
    board_timeout_s: float = bootloader.BOARD_WAIT_TIMEOUT_S,
    replug_prompt_after_s: float = bootloader.REPLUG_PROMPT_AFTER_S,
    replug_timeout_s: float = bootloader.REPLUG_WAIT_TIMEOUT_S,
    bootloader_state_path: Path | None = None,
    bootloader_config_path: Path = bootloader.DEFAULT_BOOTLOADER_CONFIG_PATH,
    monotonic: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    pre_validated_spec: batch.BatchSpec | None = None,
    pre_prepared_bundle: bundle_cache.PreparedBundle | None = None,
    pre_discovered: tuple[DiskInspection, _DiscoveryContext] | None = None,
    pre_reserved_station: ledger.StationReservation | None = None,
    pre_resolved_secrets: tuple[GatewayLoginSecret, WifiSecret | None] | None = None,
    skip_confirmation: bool = False,
    require_series_blank_eligibility: bool = False,
    series_source: Literal["usb", "readers"] = "readers",
    sudo_non_interactive: bool = False,
    in_flight_names: Sequence[str] = (),
    release_claim_on_midwrite_error: bool = False,
    popen_register: PopenRegisterFn | None = None,
    step_callback: StepCallback | None = None,
    shield_sigint: bool = False,
    child_stop_check: Callable[[], bool] | None = None,
    shared_redactor: SecretRedactor | None = None,
    _allow_sparse_file_for_tests: bool = False,
    _skip_checks_for_tests: frozenset[str] = frozenset(),
) -> ProvisionedMediumResult:
    """Shared full-medium writer for both ``write`` and ``replace`` (ADR-0057 §2.4-§2.7)."""
    redactor = shared_redactor if shared_redactor is not None else SecretRedactor()
    raw_emit = progress_fn if progress_fn is not None else (lambda msg: print(msg, file=sys.stderr))

    def emit(msg: str) -> None:
        raw_emit(redactor.redact(msg))

    ask = confirm_fn if confirm_fn is not None else input
    is_replace = mode == "replace"

    def _step(name: str, pct: int) -> None:
        if step_callback is not None:
            step_callback(name, pct)

    # 1-3. Validate batch & bundle, discover/inspect disk, and reserve station.
    # L1 (R18): Ctrl-C anywhere before a disk is chosen or modified is a pre-write interrupt.
    discovery_ctx: _DiscoveryContext | None = None
    try:
        if pre_validated_spec is not None and pre_prepared_bundle is not None:
            spec = pre_validated_spec
            prepared = pre_prepared_bundle
        else:
            spec0, issues0 = batch.parse_and_validate_batch(batch_path)
            if spec0 is None or issues0:
                formatted = "; ".join(redactor.redact(i.format_line(batch_path)) for i in issues0)
                raise WriteError(f"invalid batch file: {formatted}")

            prepared = bundle_cache.prepare_bundle_and_models(
                spec0.bundle_path,
                expected_sha256=spec0.bundle_sha256,
                keyring_path=keyring_path,
                cache_dir=cache_dir,
                model_source_cache=model_cache,
                redactor=redactor,
                required_platform=required_platform,
            )
            spec, issues = batch.parse_and_validate_batch(
                batch_path,
                known_profiles=prepared.profile_slugs,
                max_microphones=prepared.max_microphones,
            )
            if spec is None or issues:
                formatted = "; ".join(redactor.redact(i.format_line(batch_path)) for i in issues)
                raise WriteError(f"batch failed release-aware validation: {formatted}")

        # R5 (L5): resolve and validate the fleet administration URL before disk confirmation
        # and before any secret is requested.
        resolved_admin_url: str | None = None
        if spec.fleet_url is not None or fleet_admin_url is not None:
            resolved_admin_url = fleet_client.resolve_fleet_admin_url(fleet_admin_url)

        # R11 L2: read-only station pre-check BEFORE touching any board on --usb
        # (the real locked reservation stays below, and non-USB card-reader flows keep
        # their original order). Let LedgerError propagate directly so callers see the
        # exact same exception type as reservation.
        ledger_path = ledger.ledger_path_for_batch(batch_path)
        candidates = [(st.name, st.host) for st in spec.stations]
        prospective_station: tuple[str, str, str | None] | None = None
        if pre_reserved_station is not None:
            prospective_station = (
                pre_reserved_station.name,
                pre_reserved_station.host,
                pre_reserved_station.station_id,
            )
        elif rpiboot:
            if is_replace:
                if station_name is None:
                    raise WriteError("--station <name> is required for replace")
                allow_rep_preview = False
                started_only_preview = ledger.started_only_station_id_for_replace(
                    ledger_path,
                    batch_id=spec.batch_id,
                    candidates=candidates,
                    station_name=station_name,
                )
                if started_only_preview is not None and resolved_admin_url is not None:
                    probe_client_pre = fleet_client.FleetAdminClient(
                        resolved_admin_url,
                        redactor=redactor,
                        transport=fleet_transport,
                    )
                    try:
                        st_doc_pre = probe_client_pre.get_station(started_only_preview)
                    except fleet_client.FleetError:
                        st_doc_pre = None
                    if (
                        st_doc_pre is not None
                        and st_doc_pre.get("lifecycle") != "retired"
                        and (
                            st_doc_pre.get("lifecycle") == "reporting"
                            or st_doc_pre.get("first_report_at") is not None
                        )
                    ):
                        allow_rep_preview = True
                prospective_station = ledger.peek_station_for_replace(
                    ledger_path,
                    batch_id=spec.batch_id,
                    candidates=candidates,
                    station_name=station_name,
                    allow_reported_started=allow_rep_preview,
                )
            else:
                prospective_station = ledger.peek_station_for_write(
                    ledger_path,
                    batch_id=spec.batch_id,
                    candidates=candidates,
                    station_name=station_name,
                    in_flight_names=in_flight_names,
                )
                if prospective_station is None:
                    raise WriteError(
                        f"no unwritten stations remain in batch {spec.batch_id!r} "
                        "(every station is already claimed or written)"
                    )

        # R11 L1: build pre-board consent callback for --usb so no rpiboot or bootloader
        # flash runs before the operator confirms station, board serial, bootloader, and medium.
        usb_pre_confirmed = False

        def _usb_pre_board_confirm(board: bootloader.UsbBootBoard, bl_desc: str) -> None:
            nonlocal usb_pre_confirmed
            assert prospective_station is not None
            st_nm, st_host, st_sid = prospective_station
            id_part = f", id=...{st_sid[-6:]}" if st_sid is not None else ""
            prompt_lines = [
                f"Station:     {st_nm} (host={st_host}, group={spec.group}{id_part})",
                f"Bundle:      {prepared.bundle_manifest.release}",
                f"Board:       ...{board.serial_suffix} (USB port {board.usb_port})",
                f"Bootloader:  {bl_desc}",
                f"Medium:      the medium in board ...{board.serial_suffix} will be overwritten",
                f"Continue with board ...{board.serial_suffix}? [y/N]: ",
            ]
            answer = ask("\n".join(prompt_lines)).strip().lower()
            if answer not in {"y", "yes"}:
                raise WriteAbortedError(f"{mode} cancelled by operator; board and medium untouched")
            usb_pre_confirmed = True

        # 2. Discover target disk (with board discovery, L1 consent, & bootloader when --usb),
        #    then inspect it read-only via the root child (--inspect).
        explicit_device = device is not None and not require_series_blank_eligibility
        if pre_discovered is not None:
            inspection, discovery_ctx = pre_discovered
        else:
            inspection, discovery_ctx = _discover_and_inspect_target_disk(
                device=device,
                rpiboot=rpiboot,
                gadget_dir=gadget_dir,
                rpiboot_timeout_s=rpiboot_timeout_s,
                facts_reader=facts_reader,
                rpiboot_runner=rpiboot_runner,
                inspector_runner=inspector_runner,
                redactor=redactor,
                progress_fn=emit,
                settle_s=settle_s,
                poll_interval_s=poll_interval_s,
                _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
                usb_port=usb_port,
                board_suffix=board_suffix,
                bootloader_mode=bootloader_mode,
                run_bootloader=rpiboot,
                root_img_path=prepared.root_img_path,
                cache_dir=cache_dir,
                bootloader_state_path=bootloader_state_path,
                bootloader_config_path=bootloader_config_path,
                sys_usb_root=sys_usb_root,
                sys_block_root=sys_block_root,
                board_timeout_s=board_timeout_s,
                replug_prompt_after_s=replug_prompt_after_s,
                replug_timeout_s=replug_timeout_s,
                python_runner=python_runner,
                monotonic=monotonic,
                sleep_fn=sleep_fn,
                pre_board_confirm_fn=(
                    _usb_pre_board_confirm if (rpiboot and not skip_confirmation) else None
                ),
            )
        disk = inspection.disk
        all_disks = list(inspection.all_disks)
        pre_probe = inspection.station_probe
        if discovery_ctx.board is not None:
            _assert_single_board_medium(
                all_disks, board=discovery_ctx.board, sys_block_root=sys_block_root
            )
        board_serial_suffix = (
            discovery_ctx.board.serial_suffix if discovery_ctx.board is not None else None
        )
        bl_outcome = discovery_ctx.bootloader_outcome
        bl_ledger_record = bl_outcome.to_ledger_record() if bl_outcome is not None else None

        # 3. Reserve station under the ledger lock (parallel writes/replaces never collide).
        if pre_reserved_station is not None:
            reservation: ledger.StationReservation | None = pre_reserved_station
        elif is_replace:
            if station_name is None:
                raise WriteError("--station <name> is required for replace")
            allow_reported_started = False
            started_only_sid = ledger.started_only_station_id_for_replace(
                ledger_path,
                batch_id=spec.batch_id,
                candidates=candidates,
                station_name=station_name,
            )
            if started_only_sid is not None and resolved_admin_url is not None:
                # Review 4 L4: if the ledger only has `started` (e.g. lost `written` line) but
                # the fleet server already has a report from this station_id, that report proves
                # a medium was finished and `replace` is allowed.
                probe_client = fleet_client.FleetAdminClient(
                    resolved_admin_url,
                    redactor=redactor,
                    transport=fleet_transport,
                )
                try:
                    st_doc = probe_client.get_station(started_only_sid)
                except fleet_client.FleetError:
                    st_doc = None
                if (
                    st_doc is not None
                    and st_doc.get("lifecycle") != "retired"
                    and (
                        st_doc.get("lifecycle") == "reporting"
                        or st_doc.get("first_report_at") is not None
                    )
                ):
                    allow_reported_started = True
            reservation = ledger.reserve_station_for_replace(
                ledger_path,
                batch_id=spec.batch_id,
                candidates=candidates,
                station_name=station_name,
                allow_reported_started=allow_reported_started,
            )
        else:
            if usb_pre_confirmed and prospective_station is not None and station_name is None:
                # Review 2 F1: reserve the exact station the operator confirmed before the
                # board step. If another process claimed or wrote it in the meantime, fall back
                # to the next free station and force a new confirmation naming that station.
                confirmed_name = prospective_station[0]
                confirmed_sid = prospective_station[2]
                try:
                    reservation = ledger.reserve_station_for_write(
                        ledger_path,
                        batch_id=spec.batch_id,
                        candidates=candidates,
                        station_name=confirmed_name,
                        in_flight_names=in_flight_names,
                    )
                except ledger.LedgerError:
                    reservation = ledger.reserve_station_for_write(
                        ledger_path,
                        batch_id=spec.batch_id,
                        candidates=candidates,
                        station_name=None,
                        in_flight_names=in_flight_names,
                    )
                    if reservation is not None:
                        usb_pre_confirmed = False
                        emit(
                            f"Notice: station {confirmed_name!r} was taken by another process "
                            f"after confirmation; next available station is "
                            f"{reservation.name!r} — asking for confirmation again before writing."
                        )
                else:
                    if reservation is not None and (
                        reservation.name != confirmed_name
                        or (confirmed_sid is None and reservation.is_retry)
                        or (confirmed_sid is not None and reservation.station_id != confirmed_sid)
                    ):
                        usb_pre_confirmed = False
                        emit(
                            f"Notice: station {confirmed_name!r} changed state after "
                            "confirmation — asking for confirmation again before writing."
                        )
            else:
                reservation = ledger.reserve_station_for_write(
                    ledger_path,
                    batch_id=spec.batch_id,
                    candidates=candidates,
                    station_name=station_name,
                    in_flight_names=in_flight_names,
                )
        if reservation is None:
            raise WriteError(
                f"every station in batch {spec.batch_id!r} is already claimed or written"
            )
    except KeyboardInterrupt as exc:
        if isinstance(exc, bootloader.BootloaderInterruptedError):
            raise PreWriteInterruptError(str(exc)) from exc
        if not isinstance(exc, PreWriteInterruptError):
            note = _bootloader_changed_note(discovery_ctx)
            raise PreWriteInterruptError(
                f"cancelled before modifying medium (medium untouched){note}"
            ) from exc
        raise

    station_spec = next(st for st in spec.stations if st.name == reservation.name)
    started_written = False
    fleet_registered = False
    child_started = False
    try:
        allow_resume_id = (
            reservation.station_id if (not is_replace and reservation.is_retry) else None
        )
        allow_replace_id = reservation.station_id if is_replace else None

        # Pre-check non-overridable disk rules and see if confirmation needs typed tokens.
        overrides = _compute_disk_override_flags(
            disk,
            all_disks,
            pre_probe,
            explicit_device=explicit_device,
            wipe=wipe,
            is_replace=is_replace,
            station_id=reservation.station_id,
            base_skip=_skip_checks_for_tests,
        )
        is_own_old_card = (
            is_replace
            and pre_probe.has_six_labels
            and pre_probe.probe_error is None
            and pre_probe.station_id == reservation.station_id
        )
        replace_own_notice: str | None = None
        if overrides.needs_replace_own_serial or is_own_old_card:
            if pre_probe.has_recordings:
                rec_detail = (
                    f"Recordings found on this medium ({', '.join(pre_probe.recording_samples)}); "
                    "they will be permanently lost."
                )
            else:
                rec_detail = (
                    "No recordings were found on this medium, but any data on it will be "
                    "permanently lost."
                )
            replace_own_notice = (
                f"WARNING: {disk.path} is the old medium of station {station_spec.name!r} "
                f"(station-id={reservation.station_id}). {rec_detail}"
            )

        def _pre_probe_fn(_p: Path) -> disks.ExistingStationProbe:
            return pre_probe

        effective_skip_checks = set(_skip_checks_for_tests)
        if require_series_blank_eligibility:
            if wipe or explicit_device:
                raise disks.DiskRefusalError(
                    disks.RULE_SERIES_ELIGIBILITY,
                    "--wipe and explicit_device are forbidden in series write mode",
                )
            blank_probe = (
                inspection.blank_probe
                if inspection.blank_probe is not None
                else disks.probe_blank_or_factory_formatted(
                    Path(disk.real_path), disk, pre_probe, redactor=redactor
                )
            )
            series_reason = disks.check_series_medium_eligibility(
                disk, blank_probe, source=series_source
            )
            if series_reason is not None:
                raise disks.DiskRefusalError(disks.RULE_SERIES_ELIGIBILITY, series_reason)
            effective_skip_checks.add(disks.RULE_SERIAL)

        disks.validate_target_disk(
            disk,
            all_disks,
            explicit_device=explicit_device,
            allow_resume_station_id=allow_resume_id,
            allow_replace_station_id=allow_replace_id,
            allow_desktop_mounts_to_unmount=True,
            probe_fn=_pre_probe_fn,
            redactor=redactor,
            _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
            _skip_checks_for_tests=overrides.pre_skip | frozenset(effective_skip_checks),
        )

        # Compute real storage figures (ADR-0057 §2.4) unless min_size is skipped for N5.
        figures: disks.SizeFigures | None = None
        if disks.RULE_MIN_SIZE not in _skip_checks_for_tests:
            figures = disks.compute_size_figures(disk.size_bytes)

        # Warn if retrying a `started` station when one or more distinct earlier interrupted
        # media may still carry this station's identity (R6/L3, ADR §2.3).
        current_serial = disk.serial.strip()
        prior_candidates = (
            reservation.prior_medium_serials
            if reservation.prior_medium_serials
            else (
                (reservation.prior_medium_serial.strip(),)
                if reservation.prior_medium_serial and reservation.prior_medium_serial.strip()
                else ()
            )
        )
        other_prior_serials = tuple(s for s in prior_candidates if s and s != current_serial)
        prior_medium_warning: str | None = None
        if reservation.is_retry and other_prior_serials:
            serial_list = ", ".join(repr(s) for s in other_prior_serials)
            current_desc = repr(current_serial) if current_serial else "(no serial)"
            if len(other_prior_serials) == 1:
                prior_medium_warning = (
                    f"Warning: an interrupted write for station {station_spec.name!r} targeted "
                    f"medium serial {serial_list}, whereas this disk has serial {current_desc}. "
                    "Ensure the earlier medium is wiped or destroyed so two media never share "
                    "one station identity."
                )
            else:
                prior_medium_warning = (
                    f"Warning: interrupted writes for station {station_spec.name!r} targeted "
                    f"medium serials {serial_list}, whereas this disk has serial {current_desc}. "
                    "Ensure every earlier medium is wiped or destroyed so two media never share "
                    "one station identity."
                )
            emit(prior_medium_warning)

        # 4. Print disk, contents, station, and §2.4 figures and ask confirmation (R8, R11 L1).
        # Under R11 L1, once the operator already confirmed on --usb before touching the board,
        # a D3 blank or factory-formatted medium (with no override prompt needed) proceeds without
        # a second question; any other medium is named with what is on it and confirmed again.
        # So is a retry whose earlier medium is another one: that warning needs an answer.
        usb_blank_skip_second = False
        if (
            usb_pre_confirmed
            and prior_medium_warning is None
            and not (
                overrides.needs_fixed_serial
                or overrides.needs_size_model
                or overrides.needs_wipe_serial
                or overrides.needs_replace_own_serial
            )
        ):
            usb_blank_probe = (
                inspection.blank_probe
                if inspection.blank_probe is not None
                else disks.probe_blank_or_factory_formatted(
                    Path(disk.real_path), disk, pre_probe, redactor=redactor
                )
            )
            if usb_blank_probe.is_eligible:
                usb_blank_skip_second = True

        if skip_confirmation or usb_blank_skip_second:
            if usb_blank_skip_second:
                emit(
                    f"Target disk: {disk.describe()} ({inspection.contents_summary}); "
                    "medium is blank/factory-formatted — proceeding without a second prompt."
                )
            confirmed_serial = None
            confirmed_wipe_serial = None
            confirmed_replace_serial = None
            confirmed_model = None
            confirmed_size_gib = None
        else:
            prompt = _build_confirmation_prompt(
                disk,
                station_spec,
                station_id=reservation.station_id,
                batch_spec=spec,
                bundle_release=prepared.bundle_manifest.release,
                figures=figures,
                needs_serial_override=overrides.needs_fixed_serial,
                needs_size_model_override=overrides.needs_size_model,
                needs_wipe_serial=overrides.needs_wipe_serial,
                needs_replace_own_serial=overrides.needs_replace_own_serial,
                replace_own_notice=replace_own_notice,
                contents_summary=inspection.contents_summary,
                prior_medium_warning=prior_medium_warning,
                board=discovery_ctx.board,
                bootloader_outcome=bl_outcome,
            )
            try:
                conf = _parse_confirmation_answer(ask(prompt), overrides, action_label=mode)
            except WriteAbortedError as exc:
                note = _bootloader_changed_note(discovery_ctx)
                if note:
                    raise WriteAbortedError(f"{exc}{note}") from exc
                raise
            confirmed_serial = conf.confirmed_serial
            confirmed_wipe_serial = conf.confirmed_wipe_serial
            confirmed_replace_serial = conf.confirmed_replace_serial
            confirmed_model = conf.confirmed_model
            confirmed_size_gib = conf.confirmed_size_gib

        # Validate the full disk rule set with the operator's typed confirmation.
        disks.validate_target_disk(
            disk,
            all_disks,
            explicit_device=explicit_device,
            confirmed_serial=confirmed_serial,
            confirmed_model=confirmed_model,
            confirmed_size_gib=confirmed_size_gib,
            wipe=wipe,
            confirmed_wipe_serial=confirmed_wipe_serial,
            allow_resume_station_id=allow_resume_id,
            allow_replace_station_id=allow_replace_id,
            confirmed_replace_serial=confirmed_replace_serial,
            allow_desktop_mounts_to_unmount=True,
            probe_fn=_pre_probe_fn,
            redactor=redactor,
            _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
            _skip_checks_for_tests=frozenset(effective_skip_checks),
        )

        # 5. Resolve runtime secrets (never before disk validation & confirmation).
        if pre_resolved_secrets is not None:
            gw_secret, wifi_secret = pre_resolved_secrets
            redactor.register_many(
                [
                    gw_secret.password_hash,
                    gw_secret.password,
                    wifi_secret.psk if wifi_secret is not None else None,
                ]
            )
        else:
            resolver = SecretResolver.from_environment(
                cli_command=secret_command,
                redactor=redactor,
                prompt_text=prompt_text,
                prompt_secret=prompt_secret,
            )
            gw_secret = resolver.resolve_gateway_login(station_spec.gateway_login)
            wifi_secret = (
                resolver.resolve_wifi(station_spec.wifi) if station_spec.wifi is not None else None
            )

        # 6. Fleet server registration & bound token (R7, R13, R14).
        _step("register", 15)
        token_secret: str | None = None
        token_id: str | None = None
        token_prefix: str | None = None
        token_status: str | None = None
        token_may_exist_on_server = False
        token_pending_reason: str | None = None
        active_fleet_client: fleet_client.FleetAdminClient | None = None
        older_token_ids_to_revoke: list[str] = []

        if spec.fleet_url is not None:
            if resolved_admin_url is None:
                token_status = "pending"
                token_pending_reason = "not_configured"
                emit(
                    "Fleet administration listener URL is not configured; finishing medium "
                    "without fleet.env or token (token: pending)."
                )
            else:
                client = fleet_client.FleetAdminClient(
                    resolved_admin_url,
                    redactor=redactor,
                    transport=fleet_transport,
                )
                active_fleet_client = client
                put_succeeded = False
                try:
                    # R3 (M3): once PUT may reach the server, preserve the station_id across
                    # Ctrl-C, 5xx, or lost responses; only a 409 conflict on a fresh reservation
                    # proves nothing was stored and releases the claim.
                    if not is_replace:
                        fleet_registered = True
                    try:
                        if is_replace:
                            client.ensure_station_registered_for_existing(
                                reservation.station_id,
                                name=station_spec.name,
                                group=spec.group,
                            )
                        else:
                            client.register_station(
                                reservation.station_id,
                                name=station_spec.name,
                                group=spec.group,
                            )
                    except fleet_client.FleetConflictError as conflict_exc:
                        if not is_replace and not reservation.is_retry:
                            fleet_registered = False
                        if not is_replace and conflict_exc.code == "station_already_reported":
                            raise fleet_client.FleetConflictError(
                                409,
                                f"{conflict_exc}; station {station_spec.name!r} has already "
                                "reported from a finished medium — use "
                                f"'provision.py replace {batch_path} "
                                f"--station {station_spec.name!r}' instead of 'write'",
                                code=conflict_exc.code,
                            ) from conflict_exc
                        raise
                    put_succeeded = True

                    server_token_ids = client.list_tokens_for_station(reservation.station_id)
                    if is_replace:
                        # R13: snapshot older tokens, mint the second token FIRST, and revoke
                        # older tokens ONLY after the replacement medium is written and read back.
                        older_token_ids_to_revoke = list(
                            dict.fromkeys((*reservation.unrevoked_token_ids, *server_token_ids))
                        )
                    else:
                        # Revoke every prior token by ledger id AND any server-side stray token
                        # for this station_id (e.g. from a lost POST response or pre-started kill).
                        for old_tid in dict.fromkeys(
                            (*reservation.prior_token_ids, *server_token_ids)
                        ):
                            client.revoke_token(old_tid)
                    minted = client.create_bound_token(
                        name=station_spec.name,
                        station_id=reservation.station_id,
                    )
                    token_secret = minted.token_secret
                    token_id = minted.token_id
                    token_prefix = minted.token_prefix
                    token_status = "minted"
                except fleet_client.FleetUnavailableError as exc:
                    token_status = "pending"
                    cause_detail = redactor.redact(str(exc))
                    if put_succeeded:
                        token_may_exist_on_server = True
                        token_pending_reason = "token_request_no_answer"
                        emit(
                            f"Station registration succeeded for {station_spec.name!r} "
                            f"({reservation.station_id}), but the token request failed without "
                            f"an answer ({cause_detail}); a token may exist on the server "
                            "(token: pending). Finishing medium without fleet.env or token; "
                            f"once written, run 'provision.py enrol {batch_path} "
                            f"--station {station_spec.name!r}' to revoke any stray server token "
                            "and install a fresh one (an interrupted write revokes it on retry)."
                        )
                    elif exc.reason_kind == "certificate_refused":
                        token_pending_reason = "certificate_refused"
                        emit(
                            f"Fleet administration server certificate refused ({cause_detail}); "
                            "finishing medium without fleet.env or token (token: pending)."
                        )
                    elif exc.reason_kind == "tls_error":
                        token_pending_reason = "tls_error"
                        emit(
                            f"Fleet administration server TLS error ({cause_detail}); "
                            "finishing medium without fleet.env or token (token: pending)."
                        )
                    elif exc.reason_kind == "unsupported":
                        token_pending_reason = "no_station_registration"
                        emit(
                            f"Fleet administration server has no station registration on this "
                            f"server ({cause_detail}); finishing medium without fleet.env or "
                            "token (token: pending)."
                        )
                    else:
                        token_pending_reason = "unreachable"
                        emit(
                            f"Fleet administration server unreachable ({cause_detail}); "
                            "finishing medium without fleet.env or token (token: pending)."
                        )
            if token_status == "pending":
                if is_replace:
                    prior_list = (
                        ", ".join(reservation.unrevoked_token_ids)
                        if reservation.unrevoked_token_ids
                        else "existing server token(s)"
                    )
                    emit(
                        f"Warning: the old medium's token ({prior_list}) for station "
                        f"{station_spec.name!r} ({reservation.station_id}) is still valid on the "
                        "server while the server is unavailable (token: pending); run "
                        f"'provision.py enrol {batch_path} --station {station_spec.name!r}' "
                        "once the server is reachable to revoke it and install a fresh token."
                    )
                elif reservation.prior_token_ids or reservation.prior_token_may_exist_on_server:
                    if reservation.prior_token_ids:
                        prior_list = ", ".join(reservation.prior_token_ids)
                        emit(
                            f"Warning: prior fleet token(s) ({prior_list}) for station "
                            f"{station_spec.name!r} ({reservation.station_id}) from an interrupted "
                            "run could not be revoked while the fleet administration server is "
                            "unavailable (token: pending); once written, run "
                            f"'provision.py enrol {batch_path} --station {station_spec.name!r}' "
                            "to revoke them once the server is reachable."
                        )
                    if reservation.prior_token_may_exist_on_server:
                        emit(
                            f"Warning: a prior run for station {station_spec.name!r} "
                            f"({reservation.station_id}) left a token that may exist on the server "
                            "and could not be revoked while the fleet administration server is "
                            "unavailable (token: pending); once written, run "
                            f"'provision.py enrol {batch_path} --station {station_spec.name!r}' "
                            "once the server is reachable to revoke it."
                        )

        def _revoke_new_token_best_effort() -> None:
            if token_id is not None and active_fleet_client is not None:
                try:
                    active_fleet_client.revoke_token(token_id)
                except Exception as rev_exc:
                    cmd_hint = (
                        f"provision.py replace {batch_path} --station {station_spec.name!r}"
                        if is_replace
                        else f"provision.py write {batch_path} --station {station_spec.name!r}"
                    )
                    ledger_note = (
                        f"recorded in ledger {ledger_path.name}"
                        if started_written
                        else "not yet recorded in the ledger"
                    )
                    emit(
                        f"Warning: failed to revoke freshly minted fleet token {token_id} for "
                        f"station {station_spec.name!r} ({reservation.station_id}) "
                        f"({redactor.redact(str(rev_exc))}); this token remains live on the "
                        f"server ({ledger_note}). Run '{cmd_hint}' to revoke it."
                    )

        # 7. Step 1 (ledger): append `started` IMMEDIATELY after registration/token minting
        #    and BEFORE staging or touching the disk (H1 / R2 / N6 / Review 4 L2).
        medium_start = ledger.MediumRecord(
            model=disk.model or None,
            size_bytes=disk.size_bytes,
            serial=disk.serial or None,
            gpt_guid=None,
        )
        try:
            started_event = ledger.record_write_started(
                ledger_path,
                batch_id=spec.batch_id,
                station_id=reservation.station_id,
                name=station_spec.name,
                host=station_spec.host,
                bundle_release=prepared.bundle_manifest.release,
                bundle_sha256=prepared.bundle_manifest.bundle_sha256,
                medium=medium_start,
                way=discovery_ctx.way,
                board_serial_suffix=board_serial_suffix,
                bootloader=bl_ledger_record,
                token_id=token_id,
                token_prefix=token_prefix,
                token_status=token_status,
                token_may_exist_on_server=token_may_exist_on_server,
                token_pending_reason=token_pending_reason,
                ssh_host_key_fingerprints=None,
                redactor=redactor,
            )
            started_written = True
        except BaseException:
            _revoke_new_token_best_effort()
            raise

        # 8. Stage 0700 in-memory tree, run single privileged child, and record completion.
        del unmount_runner  # retained in signature for compatibility; unmounting runs in child.

        def _cleanup_pre_write_refusal() -> None:
            with contextlib.suppress(ledger.LedgerError):
                ledger.mark_started_refused(
                    ledger_path,
                    reservation.name,
                    started_event.timestamp,
                    attempt_id=started_event.attempt_id,
                )
            _revoke_new_token_best_effort()

        write_completed = False
        saw_write_started = False

        def _child_progress(line: str) -> None:
            nonlocal saw_write_started
            if line == CHILD_WRITE_STARTED_MARKER:
                saw_write_started = True
                _step("writing", 19)
                return
            parsed_step = _parse_child_step_progress(line)
            if parsed_step is not None:
                _step(parsed_step[0], parsed_step[1])
            emit(line)

        try:
            _step("stage", 18)
            with staging.stage_station(
                spec,
                station_spec,
                prepared=prepared,
                gateway_login=gw_secret,
                wifi=wifi_secret,
                fleet_token=token_secret,
                existing_station_id=reservation.station_id,
                persistence_tsv=persistence_tsv,
                redactor=redactor,
                copy_models_into_data_dir=False,
            ) as staged:
                plan = WritePlan(
                    device_path=disk.path,
                    expected_real_path=disk.real_path,
                    expected_model=disk.model,
                    expected_serial=disk.serial,
                    expected_size_bytes=disk.size_bytes,
                    expected_st_rdev=disk.st_rdev,
                    expected_st_ino=disk.st_ino,
                    boot_img_path=str(prepared.boot_img_path),
                    boot_size_bytes=prepared.bundle_manifest.boot_size_bytes,
                    boot_sha256=prepared.bundle_manifest.boot_sha256,
                    root_img_path=str(prepared.root_img_path),
                    root_size_bytes=prepared.bundle_manifest.root_size_bytes,
                    root_sha256=prepared.bundle_manifest.root_sha256,
                    bootsel_dir=str(staged.bootsel_dir),
                    data_dir=str(staged.data_dir),
                    data_manifest=tuple(
                        PlanManifestEntry(
                            rel_path=e.rel_path,
                            kind=e.kind,
                            uid=e.uid,
                            gid=e.gid,
                            mode=e.mode,
                        )
                        for e in staged.manifest.entries
                    ),
                    model_files=tuple(
                        PlanModelFile(
                            rel_path=m.rel_path,
                            src_path=str(m.src_path),
                            sha256=m.sha256,
                            size_bytes=m.size_bytes,
                        )
                        for m in staged.model_files
                    ),
                    readback_files=_select_readback_files(staged.manifest),
                    explicit_device=explicit_device,
                    confirmed_serial=confirmed_serial,
                    confirmed_model=confirmed_model,
                    confirmed_size_gib=confirmed_size_gib,
                    wipe=wipe,
                    confirmed_wipe_serial=confirmed_wipe_serial,
                    allow_resume_station_id=allow_resume_id,
                    allow_replace_station_id=allow_replace_id,
                    confirmed_replace_serial=confirmed_replace_serial,
                    unmount_desktop_mounts=bool(disk.desktop_mountpoints()),
                    expected_sector_size=disk.logical_sector_size,
                    check_inspected_contents=True,
                    expected_children=disk.children,
                    expected_mountpoints=disk.mountpoints,
                    expected_fstype=disk.fstype,
                    expected_contents_summary=inspection.contents_summary,
                    expected_diskseq=disk.diskseq,
                    expected_has_six_labels=pre_probe.has_six_labels,
                    expected_station_id=pre_probe.station_id,
                    expected_has_recordings=pre_probe.has_recordings,
                    require_series_blank_eligibility=require_series_blank_eligibility,
                    series_source=series_source,
                )
                plan_path = staged.root_dir / "write-plan.json"
                save_write_plan(plan, plan_path)

                child_started = True
                try:
                    if child_runner is not None:
                        write_res = child_runner(
                            plan_path, redactor=redactor, progress_fn=_child_progress
                        )
                    else:
                        write_res = run_sudo_writer_child(
                            plan_path,
                            redactor=redactor,
                            progress_fn=_child_progress,
                            sudo_non_interactive=sudo_non_interactive,
                            popen_register=popen_register,
                            shield_sigint=shield_sigint,
                            stop_check=child_stop_check,
                        )
                except (
                    FileNotFoundError,
                    PermissionError,
                    ValueError,
                    SecretLeakError,
                ) as start_exc:
                    # Review 3 L7: run_sudo_writer_child already turns child start failures
                    # into DiskRefusalError(RULE_PRE_WRITE); only translate injected runners.
                    if child_runner is not None and not saw_write_started:
                        raise disks.DiskRefusalError(
                            disks.RULE_PRE_WRITE,
                            "failed to start privileged writer child before modifying medium: "
                            f"{start_exc}",
                        ) from start_exc
                    raise
                write_completed = True

                medium_done = ledger.MediumRecord(
                    model=disk.model or None,
                    size_bytes=disk.size_bytes,
                    serial=disk.serial or None,
                    gpt_guid=write_res.gpt_guid,
                )

                if is_replace:
                    # R13: NOW revoke every older token on the server after write+read-back!
                    final_unrevoked: list[str] = []
                    if token_status == "pending":
                        final_unrevoked.extend(reservation.unrevoked_token_ids)
                    elif active_fleet_client is not None and token_id is not None:
                        revocation_list_failed = False
                        listed_fresh = False
                        to_revoke = list(older_token_ids_to_revoke)
                        revoked_so_far: set[str] = set()
                        try:
                            try:
                                fresh_server_ids = active_fleet_client.list_tokens_for_station(
                                    reservation.station_id
                                )
                                listed_fresh = True
                                to_revoke = list(dict.fromkeys((*to_revoke, *fresh_server_ids)))
                            except fleet_client.FleetError as exc:
                                revocation_list_failed = True
                                token_may_exist_on_server = True
                                emit(
                                    f"Warning: could not list older fleet tokens for station "
                                    f"{station_spec.name!r} ({reservation.station_id}) after "
                                    f"writing replacement medium ({redactor.redact(str(exc))}); "
                                    "the next 'replace' or 'enrol' will revoke any remaining "
                                    "older tokens."
                                )
                            for old_tid in to_revoke:
                                if old_tid == token_id:
                                    continue
                                try:
                                    active_fleet_client.revoke_token(old_tid)
                                    revoked_so_far.add(old_tid)
                                except fleet_client.FleetError as exc:
                                    final_unrevoked.append(old_tid)
                                    emit(
                                        f"Warning: failed to revoke older fleet token {old_tid} "
                                        f"for station {station_spec.name!r} "
                                        f"({reservation.station_id}) "
                                        f"({redactor.redact(str(exc))}); it remains recorded in "
                                        "the ledger and the next 'replace' or 'enrol' of this "
                                        "station will revoke it."
                                    )
                            if revocation_list_failed and not final_unrevoked:
                                final_unrevoked.extend(
                                    tid for tid in older_token_ids_to_revoke if tid != token_id
                                )
                        except BaseException as rev_exc:
                            # L1 & Review 4 L3: replacement medium is already finished and verified
                            # with token_id; do NOT revoke token_id. Best-effort record `replaced`
                            # with the still-unrevoked older token IDs so `enrol` can finish
                            # revoking them without leaving an orphan token or stale state.
                            if not listed_fresh:
                                token_may_exist_on_server = True
                            remaining_unrevoked = list(
                                dict.fromkeys(
                                    (
                                        *final_unrevoked,
                                        *(
                                            tid
                                            for tid in to_revoke
                                            if tid != token_id and tid not in revoked_so_far
                                        ),
                                    )
                                )
                            )
                            recorded_ok = False
                            with contextlib.suppress(ledger.LedgerError):
                                ledger.record_replaced(
                                    ledger_path,
                                    batch_id=spec.batch_id,
                                    station_id=staged.station_id,
                                    name=station_spec.name,
                                    host=station_spec.host,
                                    bundle_release=prepared.bundle_manifest.release,
                                    bundle_sha256=prepared.bundle_manifest.bundle_sha256,
                                    medium=medium_done,
                                    previous_medium=reservation.previous_medium,
                                    way=discovery_ctx.way,
                                    board_serial_suffix=board_serial_suffix,
                                    bootloader=bl_ledger_record,
                                    token_id=token_id,
                                    token_prefix=token_prefix,
                                    token_status=token_status,
                                    token_may_exist_on_server=token_may_exist_on_server,
                                    token_pending_reason=token_pending_reason,
                                    unrevoked_token_ids=remaining_unrevoked,
                                    ssh_host_key_fingerprints=staged.ssh_host_key_fingerprints,
                                    redactor=redactor,
                                )
                                recorded_ok = True
                            if isinstance(rev_exc, KeyboardInterrupt):
                                open_parts: list[str] = []
                                if remaining_unrevoked:
                                    open_parts.append(
                                        "older token(s) still unrevoked: "
                                        + ", ".join(remaining_unrevoked)
                                    )
                                elif not listed_fresh:
                                    open_parts.append("older server tokens could not be listed")
                                if not recorded_ok:
                                    open_parts.append("ledger 'replaced' entry was not written")
                                open_summary = (
                                    "; ".join(open_parts)
                                    if open_parts
                                    else "older token revocation was interrupted"
                                )
                                msg = (
                                    f"Interrupted after replacement medium for station "
                                    f"{station_spec.name!r} ({staged.station_id}) was finished "
                                    f"and verified (new token {token_id} is valid on the medium). "
                                    f"Still open: {open_summary}. Run "
                                    f"'provision.py enrol {batch_path} "
                                    f"--station {station_spec.name!r}' to revoke any remaining "
                                    "older tokens."
                                )
                                emit(msg)
                                raise PostWriteInterruptError(msg) from rev_exc
                            raise

                    known_hosts_remove = f"ssh-keygen -R {station_spec.host}"
                    known_hosts_lines = tuple(
                        f"{station_spec.host} {staged.ssh_host_public_keys[algo]}"
                        for algo, _ in staging.SSH_HOST_KEY_ALGORITHMS
                        if algo in staged.ssh_host_public_keys
                    )
                    try:
                        replaced_ev = ledger.record_replaced(
                            ledger_path,
                            batch_id=spec.batch_id,
                            station_id=staged.station_id,
                            name=station_spec.name,
                            host=station_spec.host,
                            bundle_release=prepared.bundle_manifest.release,
                            bundle_sha256=prepared.bundle_manifest.bundle_sha256,
                            medium=medium_done,
                            previous_medium=reservation.previous_medium,
                            way=discovery_ctx.way,
                            board_serial_suffix=board_serial_suffix,
                            bootloader=bl_ledger_record,
                            token_id=token_id,
                            token_prefix=token_prefix,
                            token_status=token_status,
                            token_may_exist_on_server=token_may_exist_on_server,
                            token_pending_reason=token_pending_reason,
                            unrevoked_token_ids=final_unrevoked,
                            ssh_host_key_fingerprints=staged.ssh_host_key_fingerprints,
                            redactor=redactor,
                        )
                    except ledger.LedgerError as exc:
                        open_extra = (
                            f"; older token(s) still unrevoked: {', '.join(final_unrevoked)}"
                            if final_unrevoked
                            else ""
                        )
                        msg = (
                            f"Replacement medium for station {station_spec.name!r} "
                            f"({staged.station_id}) is finished and verified (new token "
                            f"{token_id or 'pending'} kept valid), but appending 'replaced' to "
                            f"ledger {ledger_path.name} failed ({redactor.redact(str(exc))})"
                            f"{open_extra}. Still open: ledger update."
                        )
                        emit(msg)
                        raise ledger.LedgerError(msg) from exc
                    except KeyboardInterrupt as exc:
                        msg = (
                            f"Interrupted after replacement medium for station "
                            f"{station_spec.name!r} ({staged.station_id}) was finished and "
                            f"verified (new token {token_id or 'pending'} kept valid). Still "
                            f"open: appending 'replaced' to ledger {ledger_path.name}."
                        )
                        emit(msg)
                        raise PostWriteInterruptError(msg) from exc
                    if token_may_exist_on_server and token_status == "pending":
                        emit(
                            f"Notice: station {station_spec.name!r} ({staged.station_id}) "
                            "replacement medium is written with token: pending, and an unrevoked "
                            "token may exist on the server. Run "
                            f"'provision.py enrol {batch_path} --station {station_spec.name!r}' "
                            "to revoke older/stray tokens and install a fresh token."
                        )
                    return ProvisionedMediumResult(
                        batch_id=spec.batch_id,
                        station_id=staged.station_id,
                        station_name=station_spec.name,
                        host=station_spec.host,
                        device_path=disk.path,
                        gpt_guid=write_res.gpt_guid,
                        bundle_release=prepared.bundle_manifest.release,
                        token_id=token_id,
                        token_prefix=token_prefix,
                        token_status=token_status,
                        ssh_host_key_fingerprints=dict(staged.ssh_host_key_fingerprints),
                        total_bytes=write_res.total_bytes,
                        total_seconds=write_res.total_seconds,
                        token_may_exist_on_server=token_may_exist_on_server,
                        token_pending_reason=token_pending_reason,
                        known_hosts_remove_command=known_hosts_remove,
                        known_hosts_lines=known_hosts_lines,
                        previous_medium=(
                            reservation.previous_medium.to_dict()
                            if reservation.previous_medium is not None
                            else None
                        ),
                        unrevoked_token_ids=tuple(dict.fromkeys(final_unrevoked)),
                        way=discovery_ctx.way,
                        board_serial_suffix=board_serial_suffix,
                        usb_port=(
                            discovery_ctx.board.usb_port
                            if discovery_ctx.board is not None
                            else None
                        ),
                        disk_link_speed=discovery_ctx.disk_link_speed,
                        bootloader_status=bl_outcome.status if bl_outcome is not None else None,
                        bootloader_reason=bl_outcome.reason if bl_outcome is not None else None,
                        bootloader_date=bl_outcome.date if bl_outcome is not None else None,
                        bootloader_sha256=bl_outcome.sha256 if bl_outcome is not None else None,
                        bootloader_seconds=bl_outcome.seconds if bl_outcome is not None else None,
                        images_seconds=write_res.images_seconds,
                        images_bytes=_infer_images_bytes(write_res),
                        readback_seconds=write_res.readback_seconds,
                        fleet_url=spec.fleet_url,
                        written_at=replaced_ev.timestamp,
                        microphones_expected=station_spec.microphones_expected,
                    )

                # Step 7 (ledger): durably append `written` and clear active claim.
                try:
                    written_ev = ledger.record_write_completed(
                        ledger_path,
                        batch_id=spec.batch_id,
                        station_id=staged.station_id,
                        name=station_spec.name,
                        host=station_spec.host,
                        bundle_release=prepared.bundle_manifest.release,
                        bundle_sha256=prepared.bundle_manifest.bundle_sha256,
                        medium=medium_done,
                        way=discovery_ctx.way,
                        board_serial_suffix=board_serial_suffix,
                        bootloader=bl_ledger_record,
                        token_id=token_id,
                        token_prefix=token_prefix,
                        token_status=token_status,
                        token_may_exist_on_server=token_may_exist_on_server,
                        token_pending_reason=token_pending_reason,
                        ssh_host_key_fingerprints=staged.ssh_host_key_fingerprints,
                        redactor=redactor,
                    )
                except ledger.LedgerError as exc:
                    msg = (
                        f"Medium for station {station_spec.name!r} ({staged.station_id}) is "
                        f"finished and verified, but appending 'written' to ledger "
                        f"{ledger_path.name} failed ({redactor.redact(str(exc))}). "
                        "Still open: ledger update."
                    )
                    emit(msg)
                    raise ledger.LedgerError(msg) from exc
                except KeyboardInterrupt as exc:
                    msg = (
                        f"Interrupted after medium for station {station_spec.name!r} "
                        f"({staged.station_id}) was finished and verified. Still open: "
                        f"appending 'written' to ledger {ledger_path.name}."
                    )
                    emit(msg)
                    raise PostWriteInterruptError(msg) from exc
                if token_may_exist_on_server:
                    emit(
                        f"Notice: station {station_spec.name!r} ({staged.station_id}) is written "
                        "with token: pending, and a stray token may exist on the server. "
                        f"Run 'provision.py enrol {batch_path} --station {station_spec.name!r}' "
                        "to revoke it and install a token on this medium."
                    )

                return ProvisionedMediumResult(
                    batch_id=spec.batch_id,
                    station_id=staged.station_id,
                    station_name=station_spec.name,
                    host=station_spec.host,
                    device_path=disk.path,
                    gpt_guid=write_res.gpt_guid,
                    bundle_release=prepared.bundle_manifest.release,
                    token_id=token_id,
                    token_prefix=token_prefix,
                    token_status=token_status,
                    ssh_host_key_fingerprints=dict(staged.ssh_host_key_fingerprints),
                    total_bytes=write_res.total_bytes,
                    total_seconds=write_res.total_seconds,
                    token_may_exist_on_server=token_may_exist_on_server,
                    token_pending_reason=token_pending_reason,
                    way=discovery_ctx.way,
                    board_serial_suffix=board_serial_suffix,
                    usb_port=(
                        discovery_ctx.board.usb_port if discovery_ctx.board is not None else None
                    ),
                    disk_link_speed=discovery_ctx.disk_link_speed,
                    bootloader_status=bl_outcome.status if bl_outcome is not None else None,
                    bootloader_reason=bl_outcome.reason if bl_outcome is not None else None,
                    bootloader_date=bl_outcome.date if bl_outcome is not None else None,
                    bootloader_sha256=bl_outcome.sha256 if bl_outcome is not None else None,
                    bootloader_seconds=bl_outcome.seconds if bl_outcome is not None else None,
                    images_seconds=write_res.images_seconds,
                    images_bytes=_infer_images_bytes(write_res),
                    readback_seconds=write_res.readback_seconds,
                    fleet_url=spec.fleet_url,
                    written_at=written_ev.timestamp,
                    microphones_expected=station_spec.microphones_expected,
                )
        except disks.DiskRefusalError as exc:
            # R1 (L1) & L7: only a refusal BEFORE the first byte is modified is a pre-write
            # refusal; once CHILD_WRITE_STARTED_MARKER has been seen, every failure is an
            # interrupted write (never marked refused in .claims.json).
            if not saw_write_started:
                _cleanup_pre_write_refusal()
                if release_claim_on_midwrite_error:
                    with contextlib.suppress(ledger.LedgerError):
                        ledger.release_station_reservation(ledger_path, reservation.name)
                raise
            if is_replace and not write_completed:
                _revoke_new_token_best_effort()
            if release_claim_on_midwrite_error:
                with contextlib.suppress(ledger.LedgerError):
                    ledger.release_station_reservation(ledger_path, reservation.name)
            raise WriteError(f"write interrupted after modifying medium: {exc}") from exc
        except BaseException as exc:
            if not child_started or isinstance(
                exc, (PreWriteInterruptError, SudoAuthRequiredError)
            ):
                _cleanup_pre_write_refusal()
                if release_claim_on_midwrite_error:
                    with contextlib.suppress(ledger.LedgerError):
                        ledger.release_station_reservation(ledger_path, reservation.name)
                if isinstance(exc, KeyboardInterrupt) and not isinstance(
                    exc, PreWriteInterruptError
                ):
                    note = _bootloader_changed_note(discovery_ctx)
                    raise PreWriteInterruptError(
                        f"cancelled before modifying medium (medium untouched){note}"
                    ) from exc
            else:
                if is_replace and not write_completed:
                    # R13 (L1): a replacement write that fails BEFORE the replacement medium is
                    # written and read back leaves the old medium's token valid and revokes the
                    # newly minted token. Once read-back has succeeded (`write_completed`), the
                    # finished replacement medium holds the new token, so it must NOT be revoked
                    # on a post-read-back ledger error or interrupt.
                    _revoke_new_token_best_effort()
                if release_claim_on_midwrite_error and not write_completed:
                    with contextlib.suppress(ledger.LedgerError):
                        ledger.release_station_reservation(ledger_path, reservation.name)
            raise
    except KeyboardInterrupt as exc:
        if not child_started and not isinstance(exc, PreWriteInterruptError):
            note = _bootloader_changed_note(discovery_ctx)
            raise PreWriteInterruptError(
                f"cancelled before modifying medium (medium untouched){note}"
            ) from exc
        raise
    finally:
        if not started_written and not fleet_registered:
            with contextlib.suppress(ledger.LedgerError):
                ledger.release_station_reservation(ledger_path, reservation.name)


def write_station(
    batch_path: Path,
    *,
    station_name: str | None = None,
    device: Path | None = None,
    wipe: bool = False,
    rpiboot: bool = False,
    usb_port: str | None = None,
    board_suffix: str | None = None,
    bootloader_mode: bootloader.BootloaderMode | None = None,
    gadget_dir: Path | None = None,
    rpiboot_timeout_s: int = disks.RPIBOOT_TIMEOUT_S,
    keyring_path: Path = DEFAULT_KEYRING_PATH,
    cache_dir: Path | None = None,
    model_cache: Path | None = None,
    secret_command: str | Sequence[str] | None = None,
    fleet_admin_url: str | None = None,
    fleet_transport: fleet_client.HttpTransport | None = None,
    facts_reader: disks.DiskFactsReader = disks.read_disk_facts,
    confirm_fn: ConfirmFn | None = None,
    prompt_text: Callable[[str], str] | None = None,
    prompt_secret: Callable[[str], str] | None = None,
    inspector_runner: InspectorRunner | None = None,
    child_runner: ChildRunner | None = None,
    rpiboot_runner: disks.SubprocessRunner = run_clean_subprocess,
    python_runner: disks.SubprocessRunner = run_clean_subprocess,
    unmount_runner: disks.SubprocessRunner = run_clean_subprocess,
    progress_fn: ProgressFn | None = None,
    persistence_tsv: Path = DEFAULT_PERSISTENCE_TSV,
    required_platform: str = bundle_cache.REQUIRED_PLATFORM,
    settle_s: float = disks.SETTLE_S,
    poll_interval_s: float = 0.5,
    sys_usb_root: Path = bootloader.DEFAULT_SYS_USB_ROOT,
    sys_block_root: Path = Path("/sys/block"),
    board_timeout_s: float = bootloader.BOARD_WAIT_TIMEOUT_S,
    replug_prompt_after_s: float = bootloader.REPLUG_PROMPT_AFTER_S,
    replug_timeout_s: float = bootloader.REPLUG_WAIT_TIMEOUT_S,
    bootloader_state_path: Path | None = None,
    bootloader_config_path: Path = bootloader.DEFAULT_BOOTLOADER_CONFIG_PATH,
    monotonic: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    pre_validated_spec: batch.BatchSpec | None = None,
    pre_prepared_bundle: bundle_cache.PreparedBundle | None = None,
    pre_discovered: tuple[DiskInspection, _DiscoveryContext] | None = None,
    pre_reserved_station: ledger.StationReservation | None = None,
    pre_resolved_secrets: tuple[GatewayLoginSecret, WifiSecret | None] | None = None,
    skip_confirmation: bool = False,
    require_series_blank_eligibility: bool = False,
    series_source: Literal["usb", "readers"] = "readers",
    sudo_non_interactive: bool = False,
    in_flight_names: Sequence[str] = (),
    release_claim_on_midwrite_error: bool = False,
    popen_register: PopenRegisterFn | None = None,
    step_callback: StepCallback | None = None,
    shield_sigint: bool = False,
    child_stop_check: Callable[[], bool] | None = None,
    shared_redactor: SecretRedactor | None = None,
    _allow_sparse_file_for_tests: bool = False,
    _skip_checks_for_tests: frozenset[str] = frozenset(),
) -> ProvisionedMediumResult:
    """Write, verify, and record one complete station medium (ADR-0057 §2.4)."""
    return _provision_full_medium(
        batch_path,
        mode="write",
        station_name=station_name,
        device=device,
        wipe=wipe,
        rpiboot=rpiboot,
        usb_port=usb_port,
        board_suffix=board_suffix,
        bootloader_mode=bootloader_mode,
        gadget_dir=gadget_dir,
        rpiboot_timeout_s=rpiboot_timeout_s,
        keyring_path=keyring_path,
        cache_dir=cache_dir,
        model_cache=model_cache,
        secret_command=secret_command,
        fleet_admin_url=fleet_admin_url,
        fleet_transport=fleet_transport,
        facts_reader=facts_reader,
        confirm_fn=confirm_fn,
        prompt_text=prompt_text,
        prompt_secret=prompt_secret,
        inspector_runner=inspector_runner,
        child_runner=child_runner,
        rpiboot_runner=rpiboot_runner,
        python_runner=python_runner,
        unmount_runner=unmount_runner,
        progress_fn=progress_fn,
        persistence_tsv=persistence_tsv,
        required_platform=required_platform,
        settle_s=settle_s,
        poll_interval_s=poll_interval_s,
        sys_usb_root=sys_usb_root,
        sys_block_root=sys_block_root,
        board_timeout_s=board_timeout_s,
        replug_prompt_after_s=replug_prompt_after_s,
        replug_timeout_s=replug_timeout_s,
        bootloader_state_path=bootloader_state_path,
        bootloader_config_path=bootloader_config_path,
        monotonic=monotonic,
        sleep_fn=sleep_fn,
        pre_validated_spec=pre_validated_spec,
        pre_prepared_bundle=pre_prepared_bundle,
        pre_discovered=pre_discovered,
        pre_reserved_station=pre_reserved_station,
        pre_resolved_secrets=pre_resolved_secrets,
        skip_confirmation=skip_confirmation,
        require_series_blank_eligibility=require_series_blank_eligibility,
        series_source=series_source,
        sudo_non_interactive=sudo_non_interactive,
        in_flight_names=in_flight_names,
        release_claim_on_midwrite_error=release_claim_on_midwrite_error,
        popen_register=popen_register,
        step_callback=step_callback,
        shield_sigint=shield_sigint,
        child_stop_check=child_stop_check,
        shared_redactor=shared_redactor,
        _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
        _skip_checks_for_tests=_skip_checks_for_tests,
    )


@dataclass(frozen=True)
class BootloaderCardWriteResult:
    """Summary returned after ``provision.py bootloader-card`` finishes (mass1 R9)."""

    bundle_release: str
    device_path: str
    bootloader_date: str
    bootloader_sha256: str
    files_written: tuple[str, ...]
    total_seconds: float
    boards_record_updated: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        return {
            "bundle_release": self.bundle_release,
            "device_path": self.device_path,
            "bootloader_date": self.bootloader_date,
            "bootloader_sha256": self.bootloader_sha256,
            "files_written": list(self.files_written),
            "total_seconds": round(self.total_seconds, 4),
            "boards_record_updated": self.boards_record_updated,
            "note": (
                "Boards updated with a bootloader card do not enter the workstation "
                "record of finished boards (bootloaders.json)."
            ),
        }


def resolve_bundle_or_batch_target(target_path: Path) -> tuple[Path, str | None]:
    """Accept either a ``.slot.tar`` bundle file or a ``.toml`` batch file (D3a, R9)."""
    if target_path.suffix.lower() == ".toml":
        bundle_path, bundle_sha = batch.extract_bundle_reference(target_path)
        if bundle_path is None:
            raise WriteError(f"cannot resolve [batch].bundle from batch file {target_path}")
        return bundle_path, bundle_sha
    return target_path, None


def write_bootloader_card(
    bundle_or_batch_path: Path,
    *,
    device: Path,
    wipe: bool = False,
    keyring_path: Path = DEFAULT_KEYRING_PATH,
    cache_dir: Path | None = None,
    bootloader_config_path: Path = bootloader.DEFAULT_BOOTLOADER_CONFIG_PATH,
    facts_reader: disks.DiskFactsReader = disks.read_disk_facts,
    confirm_fn: ConfirmFn | None = None,
    inspector_runner: InspectorRunner | None = None,
    card_child_runner: BootloaderCardChildRunner | None = None,
    python_runner: disks.SubprocessRunner = run_clean_subprocess,
    progress_fn: ProgressFn | None = None,
    required_platform: str = bundle_cache.REQUIRED_PLATFORM,
    _allow_sparse_file_for_tests: bool = False,
) -> BootloaderCardWriteResult:
    """Write a reusable Pi 5 FAT32 bootloader recovery SD card (mass1 R9).

    Protects the target with the same refusals as ``write`` (whole disk, system
    disk, fixed disk, serial uniqueness, mounts, existing station data, ``--wipe``)
    and uses the verified bundle's bootloader files and D2 config. Does NOT enter
    any board into ``bootloaders.json``.
    """
    redactor = SecretRedactor()
    emit = progress_fn if progress_fn is not None else (lambda msg: print(msg, file=sys.stderr))
    ask = confirm_fn if confirm_fn is not None else input

    bundle_path, expected_sha = resolve_bundle_or_batch_target(bundle_or_batch_path)
    verified = bundle_cache.prepare_verified_bundle_images(
        bundle_path,
        expected_sha256=expected_sha,
        keyring_path=keyring_path,
        cache_dir=cache_dir,
        redactor=redactor,
        required_platform=required_platform,
    )
    payload = bootloader.extract_bootloader_from_root_img(verified.root_img_path, redactor=redactor)

    inspection, _ctx = _discover_and_inspect_target_disk(
        device=device,
        rpiboot=False,
        gadget_dir=None,
        rpiboot_timeout_s=disks.RPIBOOT_TIMEOUT_S,
        facts_reader=facts_reader,
        rpiboot_runner=run_clean_subprocess,
        inspector_runner=inspector_runner,
        redactor=redactor,
        progress_fn=emit,
        settle_s=0.0,
        poll_interval_s=0.1,
        _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
    )
    disk = inspection.disk
    all_disks = list(inspection.all_disks)
    pre_probe = inspection.station_probe

    base_skip = frozenset({disks.RULE_MIN_SIZE})
    overrides = _compute_disk_override_flags(
        disk,
        all_disks,
        pre_probe,
        explicit_device=True,
        wipe=wipe,
        base_skip=base_skip,
    )

    def _pre_probe_fn(_p: Path) -> disks.ExistingStationProbe:
        return pre_probe

    disks.validate_target_disk(
        disk,
        all_disks,
        explicit_device=True,
        allow_desktop_mounts_to_unmount=True,
        probe_fn=_pre_probe_fn,
        redactor=redactor,
        _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
        _skip_checks_for_tests=overrides.pre_skip,
    )
    if disk.size_bytes < BOOTLOADER_CARD_MIN_DISK_BYTES:
        raise disks.DiskRefusalError(
            disks.RULE_MIN_SIZE,
            f"{disk.path} ({disk.size_bytes / (1024**2):.1f} MiB) is too small for a "
            f"bootloader recovery card (minimum {BOOTLOADER_CARD_MIN_DISK_BYTES // (1024**2)} MiB)",
        )

    with staging.private_staging_dir(prefix="silvasonic-bootloader-") as priv_root:
        card_dir = priv_root / "card"
        card_dir.mkdir(mode=0o700)
        built = bootloader.build_bootloader_card_staging_dir(
            payload,
            card_dir,
            config_path=bootloader_config_path,
            runner=python_runner,
            redactor=redactor,
        )
        card_files: list[str] = ["recovery.bin"]
        if built.has_recovery_dat:
            card_files.append("recovery.dat")
        card_files.extend(["pieeprom.bin", "pieeprom.sig", "config.txt"])

        lines = [
            f"Target disk: {disk.describe()}",
            f"Bundle:      {verified.bundle_manifest.release}",
            f"Bootloader:  {built.date} (sha256={built.sha256[:12]}...)",
            f"Files:       {', '.join(card_files)} (FAT32; pieeprom.bin stays reusable)",
            f"Contents:    {inspection.contents_summary}",
            "Note:        Boards updated with a bootloader card do not enter the workstation "
            "record of finished boards (bootloaders.json).",
        ]
        if overrides.needs_size_model:
            expected_gib = f"{disk.size_bytes / (1024**3):.1f}"
            lines.append(
                f"Disk serial is empty or duplicated. Type '{expected_gib} {disk.model}' "
                "to confirm overwriting this card: "
            )
        elif overrides.needs_fixed_serial or overrides.needs_wipe_serial:
            lines.append(
                f"All data on {disk.path} will be erased. Type serial '{disk.serial}' to confirm: "
            )
        else:
            lines.append(
                f"All data on {disk.path} will be erased. Write bootloader recovery card? [y/N]: "
            )
        conf = _parse_confirmation_answer(
            ask("\n".join(lines)), overrides, action_label="bootloader-card"
        )

        disks.validate_target_disk(
            disk,
            all_disks,
            explicit_device=True,
            confirmed_serial=conf.confirmed_serial,
            confirmed_model=conf.confirmed_model,
            confirmed_size_gib=conf.confirmed_size_gib,
            wipe=wipe,
            confirmed_wipe_serial=conf.confirmed_wipe_serial,
            allow_desktop_mounts_to_unmount=True,
            probe_fn=_pre_probe_fn,
            redactor=redactor,
            _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
            _skip_checks_for_tests=base_skip,
        )

        plan = BootloaderCardPlan(
            device_path=disk.path,
            expected_real_path=disk.real_path,
            expected_model=disk.model,
            expected_serial=disk.serial,
            expected_size_bytes=disk.size_bytes,
            expected_st_rdev=disk.st_rdev,
            expected_st_ino=disk.st_ino,
            staging_dir=str(card_dir),
            files=tuple(card_files),
            explicit_device=True,
            confirmed_serial=conf.confirmed_serial,
            confirmed_model=conf.confirmed_model,
            confirmed_size_gib=conf.confirmed_size_gib,
            wipe=wipe,
            confirmed_wipe_serial=conf.confirmed_wipe_serial,
            unmount_desktop_mounts=bool(disk.desktop_mountpoints()),
            expected_sector_size=disk.logical_sector_size,
            check_inspected_contents=True,
            expected_children=disk.children,
            expected_mountpoints=disk.mountpoints,
            expected_fstype=disk.fstype,
            expected_contents_summary=inspection.contents_summary,
            expected_diskseq=disk.diskseq,
            expected_has_six_labels=pre_probe.has_six_labels,
            expected_station_id=pre_probe.station_id,
            expected_has_recordings=pre_probe.has_recordings,
        )
        plan_path = priv_root / "bootloader-card-plan.json"
        save_bootloader_card_plan(plan, plan_path)

        runner_fn = (
            card_child_runner if card_child_runner is not None else run_sudo_bootloader_card_child
        )
        res = runner_fn(plan_path, redactor=redactor, progress_fn=emit)

    return BootloaderCardWriteResult(
        bundle_release=verified.bundle_manifest.release,
        device_path=disk.path,
        bootloader_date=built.date,
        bootloader_sha256=built.sha256,
        files_written=res.files_written,
        total_seconds=res.total_seconds,
        boards_record_updated=False,
    )


def replace_station(
    batch_path: Path,
    *,
    station_name: str,
    device: Path | None = None,
    wipe: bool = False,
    rpiboot: bool = False,
    usb_port: str | None = None,
    board_suffix: str | None = None,
    bootloader_mode: bootloader.BootloaderMode | None = None,
    gadget_dir: Path | None = None,
    rpiboot_timeout_s: int = disks.RPIBOOT_TIMEOUT_S,
    keyring_path: Path = DEFAULT_KEYRING_PATH,
    cache_dir: Path | None = None,
    model_cache: Path | None = None,
    secret_command: str | Sequence[str] | None = None,
    fleet_admin_url: str | None = None,
    fleet_transport: fleet_client.HttpTransport | None = None,
    facts_reader: disks.DiskFactsReader = disks.read_disk_facts,
    confirm_fn: ConfirmFn | None = None,
    prompt_text: Callable[[str], str] | None = None,
    prompt_secret: Callable[[str], str] | None = None,
    inspector_runner: InspectorRunner | None = None,
    child_runner: ChildRunner | None = None,
    rpiboot_runner: disks.SubprocessRunner = run_clean_subprocess,
    python_runner: disks.SubprocessRunner = run_clean_subprocess,
    unmount_runner: disks.SubprocessRunner = run_clean_subprocess,
    progress_fn: ProgressFn | None = None,
    persistence_tsv: Path = DEFAULT_PERSISTENCE_TSV,
    required_platform: str = bundle_cache.REQUIRED_PLATFORM,
    settle_s: float = disks.SETTLE_S,
    poll_interval_s: float = 0.5,
    sys_usb_root: Path = bootloader.DEFAULT_SYS_USB_ROOT,
    sys_block_root: Path = Path("/sys/block"),
    board_timeout_s: float = bootloader.BOARD_WAIT_TIMEOUT_S,
    replug_prompt_after_s: float = bootloader.REPLUG_PROMPT_AFTER_S,
    replug_timeout_s: float = bootloader.REPLUG_WAIT_TIMEOUT_S,
    bootloader_state_path: Path | None = None,
    bootloader_config_path: Path = bootloader.DEFAULT_BOOTLOADER_CONFIG_PATH,
    monotonic: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    _allow_sparse_file_for_tests: bool = False,
    _skip_checks_for_tests: frozenset[str] = frozenset(),
) -> ProvisionedMediumResult:
    """Write a replacement medium for a known station, keeping station-id (ADR-0057 §2.5, §2.7)."""
    return _provision_full_medium(
        batch_path,
        mode="replace",
        station_name=station_name,
        device=device,
        wipe=wipe,
        rpiboot=rpiboot,
        usb_port=usb_port,
        board_suffix=board_suffix,
        bootloader_mode=bootloader_mode,
        gadget_dir=gadget_dir,
        rpiboot_timeout_s=rpiboot_timeout_s,
        keyring_path=keyring_path,
        cache_dir=cache_dir,
        model_cache=model_cache,
        secret_command=secret_command,
        fleet_admin_url=fleet_admin_url,
        fleet_transport=fleet_transport,
        facts_reader=facts_reader,
        confirm_fn=confirm_fn,
        prompt_text=prompt_text,
        prompt_secret=prompt_secret,
        inspector_runner=inspector_runner,
        child_runner=child_runner,
        rpiboot_runner=rpiboot_runner,
        python_runner=python_runner,
        unmount_runner=unmount_runner,
        progress_fn=progress_fn,
        persistence_tsv=persistence_tsv,
        required_platform=required_platform,
        settle_s=settle_s,
        poll_interval_s=poll_interval_s,
        sys_usb_root=sys_usb_root,
        sys_block_root=sys_block_root,
        board_timeout_s=board_timeout_s,
        replug_prompt_after_s=replug_prompt_after_s,
        replug_timeout_s=replug_timeout_s,
        bootloader_state_path=bootloader_state_path,
        bootloader_config_path=bootloader_config_path,
        monotonic=monotonic,
        sleep_fn=sleep_fn,
        _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
        _skip_checks_for_tests=_skip_checks_for_tests,
    )


@dataclass(frozen=True)
class EnrolledMediumResult:
    """Summary returned after ``provision.py enrol`` writes and reads back fleet credentials."""

    batch_id: str
    station_id: str
    station_name: str
    host: str
    device_path: str
    gpt_guid: str
    token_id: str
    token_prefix: str
    token_status: str
    total_seconds: float
    way: ledger.ProvisionWay = "reader"
    board_serial_suffix: str | None = None
    usb_port: str | None = None

    @property
    def short_id(self) -> str:
        """Last six characters of ``station_id``."""
        return self.station_id[-6:]

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict (zero secrets)."""
        out: dict[str, Any] = {
            "batch_id": self.batch_id,
            "station_id": self.station_id,
            "short_id": self.short_id,
            "station_name": self.station_name,
            "host": self.host,
            "device_path": self.device_path,
            "gpt_guid": self.gpt_guid,
            "token_id": self.token_id,
            "token_prefix": self.token_prefix,
            "token_status": self.token_status,
            "total_seconds": round(self.total_seconds, 4),
            "way": self.way,
        }
        if self.board_serial_suffix is not None:
            out["board_serial_suffix"] = self.board_serial_suffix
        if self.usb_port is not None:
            out["usb_port"] = self.usb_port
        return out


def _build_enrol_confirmation_prompt(
    disk: disks.DiskInfo,
    station: batch.StationSpec,
    *,
    station_id: str,
    batch_spec: batch.BatchSpec,
    contents_summary: str,
    needs_serial_override: bool,
    needs_size_model_override: bool,
    has_unfinished_replace: bool = False,
    unfinished_replace_serials: Sequence[str] = (),
    desktop_mounts: Sequence[str] = (),
    board: bootloader.UsbBootBoard | None = None,
) -> str:
    lines = [
        f"Target disk: {disk.describe()}",
        f"Station:     {station.name} (host={station.host}, group={batch_spec.group}, "
        f"station-id={station_id})",
        f"Contents:    {contents_summary}",
        f"Fleet URL:   {batch_spec.fleet_url}",
    ]
    if board is not None:
        lines.append(f"Board:       ...{board.serial_suffix} (USB port {board.usb_port})")
    if desktop_mounts:
        lines.append(
            f"Mounted:     {', '.join(desktop_mounts)} "
            "(medium is mounted and will be unmounted before checking and writing)"
        )
    if has_unfinished_replace:
        ser_note = (
            f" (medium: {', '.join(unfinished_replace_serials)})"
            if unfinished_replace_serials
            else ""
        )
        lines.append(
            f"WARNING: An unfinished replacement for this station{ser_note} is being given up "
            "(abandoned); that replacement medium must not be used."
        )
    if needs_size_model_override:
        expected_gib = f"{disk.size_bytes / (1024**3):.1f}"
        lines.append(
            f"Disk serial is empty or duplicated. Type '{expected_gib} {disk.model}' "
            "to confirm writing fleet credentials to this medium: "
        )
    elif needs_serial_override:
        lines.append(
            f"Type serial '{disk.serial}' to confirm writing fleet credentials to {disk.path}: "
        )
    else:
        lines.append(
            f"Write fleet credentials (identity/fleet.env and fleet-token) to {disk.path}? [y/N]: "
        )
    return "\n".join(lines)


def enrol_station(
    batch_path: Path,
    *,
    station_name: str,
    device: Path | None = None,
    rpiboot: bool = False,
    usb_port: str | None = None,
    board_suffix: str | None = None,
    gadget_dir: Path | None = None,
    rpiboot_timeout_s: int = disks.RPIBOOT_TIMEOUT_S,
    fleet_admin_url: str | None = None,
    fleet_transport: fleet_client.HttpTransport | None = None,
    facts_reader: disks.DiskFactsReader = disks.read_disk_facts,
    confirm_fn: ConfirmFn | None = None,
    inspector_runner: InspectorRunner | None = None,
    enrol_child_runner: EnrolChildRunner | None = None,
    rpiboot_runner: disks.SubprocessRunner = run_clean_subprocess,
    progress_fn: ProgressFn | None = None,
    settle_s: float = disks.SETTLE_S,
    poll_interval_s: float = 0.5,
    sys_usb_root: Path = bootloader.DEFAULT_SYS_USB_ROOT,
    sys_block_root: Path = Path("/sys/block"),
    board_timeout_s: float = bootloader.BOARD_WAIT_TIMEOUT_S,
    monotonic: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    _allow_sparse_file_for_tests: bool = False,
) -> EnrolledMediumResult:
    """Enrol an offline-written medium on the fleet server without mounting (ADR-0057 §2.7)."""
    redactor = SecretRedactor()
    emit = progress_fn if progress_fn is not None else (lambda msg: print(msg, file=sys.stderr))
    ask = confirm_fn if confirm_fn is not None else input

    # 1-2. Validate batch & URLs and reserve station BEFORE touching any disk (R5, R7, R17).
    try:
        spec, issues = batch.parse_and_validate_batch(batch_path)
        if spec is None or issues:
            formatted = "; ".join(redactor.redact(i.format_line(batch_path)) for i in issues)
            raise WriteError(f"invalid batch file: {formatted}")
        if spec.fleet_url is None:
            raise WriteError(
                f"batch {spec.batch_id!r} does not configure fleet_url; nothing to enrol"
            )
        resolved_admin_url = fleet_client.resolve_fleet_admin_url(fleet_admin_url)
        if resolved_admin_url is None:
            raise fleet_client.FleetError(
                "fleet administration listener URL is required for enrol "
                "(set SILVASONIC_FLEET_ADMIN_URL or pass --fleet-admin-url)"
            )

        ledger_path = ledger.ledger_path_for_batch(batch_path)
        candidates = [(st.name, st.host) for st in spec.stations]
        reservation = ledger.reserve_station_for_enrol(
            ledger_path,
            batch_id=spec.batch_id,
            candidates=candidates,
            station_name=station_name,
        )
    except KeyboardInterrupt as exc:
        if not isinstance(exc, PreWriteInterruptError):
            raise PreWriteInterruptError(
                "cancelled before modifying medium (medium untouched)"
            ) from exc
        raise
    station_spec = next(st for st in spec.stations if st.name == reservation.name)
    enrolled_recorded = False
    child_started = False
    discovery_ctx: _DiscoveryContext | None = None
    try:
        # R11 L1: on --usb, ask consent BEFORE calling rpiboot on the board.
        def _enrol_pre_board_confirm(board: bootloader.UsbBootBoard, bl_desc: str) -> None:
            prompt_lines = [
                f"Station:     {station_spec.name} (host={station_spec.host}, "
                f"group={spec.group}, station-id={reservation.station_id})",
                f"Board:       ...{board.serial_suffix} (USB port {board.usb_port})",
                f"Bootloader:  {bl_desc}",
                f"Medium:      fleet credentials will be written to the medium in board "
                f"...{board.serial_suffix}",
                f"Fleet URL:   {spec.fleet_url}",
                f"Continue with board ...{board.serial_suffix}? [y/N]: ",
            ]
            answer = ask("\n".join(prompt_lines)).strip().lower()
            if answer not in {"y", "yes"}:
                raise WriteAbortedError("enrol cancelled by operator; board and medium untouched")

        # 3. Discover and read-only inspect the target medium (reusing write's exact helper, F6).
        explicit_device = device is not None
        inspection, discovery_ctx = _discover_and_inspect_target_disk(
            device=device,
            rpiboot=rpiboot,
            gadget_dir=gadget_dir,
            rpiboot_timeout_s=rpiboot_timeout_s,
            facts_reader=facts_reader,
            rpiboot_runner=rpiboot_runner,
            inspector_runner=inspector_runner,
            redactor=redactor,
            progress_fn=emit,
            settle_s=settle_s,
            poll_interval_s=poll_interval_s,
            _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
            usb_port=usb_port,
            board_suffix=board_suffix,
            run_bootloader=False,
            sys_usb_root=sys_usb_root,
            sys_block_root=sys_block_root,
            board_timeout_s=board_timeout_s,
            monotonic=monotonic,
            sleep_fn=sleep_fn,
            pre_board_confirm_fn=_enrol_pre_board_confirm if rpiboot else None,
        )
        disk = inspection.disk
        all_disks = list(inspection.all_disks)
        pre_probe = inspection.station_probe
        if discovery_ctx.board is not None:
            _assert_single_board_medium(
                all_disks, board=discovery_ctx.board, sys_block_root=sys_block_root
            )
        enrol_board_suffix = (
            discovery_ctx.board.serial_suffix if discovery_ctx.board is not None else None
        )

        overrides = _compute_disk_override_flags(
            disk,
            all_disks,
            pre_probe,
            explicit_device=explicit_device,
            base_skip=frozenset({disks.RULE_STATION_DATA}),
        )
        disks.validate_target_disk(
            disk,
            all_disks,
            explicit_device=explicit_device,
            allow_desktop_mounts_to_unmount=True,
            probe_fn=lambda _p: pre_probe,
            redactor=redactor,
            _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
            _skip_checks_for_tests=overrides.pre_skip,
        )
        desktop_mounts = disk.desktop_mountpoints()
        has_desktop_mounts = bool(desktop_mounts)
        # F2: settle unrevoked older tokens left after a failed replace revocation.
        # F3: allow resuming an unfinished enrol on a `token_status: pending` station even
        #     when fleet.env was already written before a crash or read-back mismatch.
        has_pending_revocations = reservation.last_token_status == "minted" and (
            bool(reservation.pending_revocation_token_ids)
            or reservation.last_token_may_exist_on_server
        )
        is_pending_enrol = reservation.last_token_status == "pending"
        allow_existing_fleet_env = is_pending_enrol or (
            has_pending_revocations and (pre_probe.has_fleet_env or has_desktop_mounts)
        )
        expected_gpt_guid = (
            reservation.previous_medium.gpt_guid
            if reservation.previous_medium is not None
            else None
        )
        station_already_minted = (
            reservation.last_token_status == "minted" and not has_pending_revocations
        )
        if has_desktop_mounts:
            # Review 4 M1: a mounted read-write ext4 sets needs_recovery on disk; do not
            # judge ext4 dirty flags or mounted ext4 reads in the parent. Enforce only
            # ledger-only and GPT-header checks here; the child unmounts, drops cache, and
            # runs full check_enrol_target_medium before modifying any byte.
            if (
                expected_gpt_guid is not None
                and pre_probe.gpt_guid is not None
                and pre_probe.gpt_guid.lower() != expected_gpt_guid.lower()
            ):
                raise disks.DiskRefusalError(
                    disks.RULE_STATION_DATA,
                    f"{disk.path} does not match the station's current ledger medium "
                    f"(GPT GUID {pre_probe.gpt_guid} != expected {expected_gpt_guid}); "
                    "refusing to enrol an older or mismatched medium",
                )
            if station_already_minted:
                raise disks.DiskRefusalError(
                    disks.RULE_STATION_DATA,
                    f"station {reservation.station_id} already has a minted fleet token in the "
                    "ledger with no pending revocations",
                )
            emit(
                f"Notice: {disk.path} is mounted at {', '.join(desktop_mounts)}; it will be "
                "unmounted before checking the data filesystem and writing fleet credentials."
            )
            parent_silvasonic_gid: int | None = None
        else:
            disks.check_enrol_target_medium(
                disk,
                pre_probe,
                expected_station_id=reservation.station_id,
                allow_existing_fleet_env=allow_existing_fleet_env,
                expected_gpt_guid=expected_gpt_guid,
                station_already_minted=station_already_minted,
            )
            assert pre_probe.data_silvasonic_gid is not None
            parent_silvasonic_gid = pre_probe.data_silvasonic_gid

        # 4. Single confirmation showing the disk and the station found on it (R7).
        prompt = _build_enrol_confirmation_prompt(
            disk,
            station_spec,
            station_id=reservation.station_id,
            batch_spec=spec,
            contents_summary=inspection.contents_summary,
            needs_serial_override=overrides.needs_fixed_serial,
            needs_size_model_override=overrides.needs_size_model,
            has_unfinished_replace=reservation.has_unfinished_replace,
            unfinished_replace_serials=reservation.unfinished_replace_serials,
            desktop_mounts=desktop_mounts,
            board=discovery_ctx.board,
        )
        conf = _parse_confirmation_answer(ask(prompt), overrides, action_label="enrol")
        confirmed_serial = conf.confirmed_serial
        confirmed_model = conf.confirmed_model
        confirmed_size_gib = conf.confirmed_size_gib

        disks.validate_target_disk(
            disk,
            all_disks,
            explicit_device=explicit_device,
            confirmed_serial=confirmed_serial,
            confirmed_model=confirmed_model,
            confirmed_size_gib=confirmed_size_gib,
            allow_desktop_mounts_to_unmount=True,
            probe_fn=lambda _p: pre_probe,
            redactor=redactor,
            _allow_sparse_file_for_tests=_allow_sparse_file_for_tests,
            _skip_checks_for_tests=frozenset({disks.RULE_STATION_DATA}),
        )

        # 5. Register (or verify existing) on the fleet server (R8, F2, F7).
        client = fleet_client.FleetAdminClient(
            resolved_admin_url,
            redactor=redactor,
            transport=fleet_transport,
        )
        client.ensure_station_registered_for_existing(
            reservation.station_id,
            name=station_spec.name,
            group=spec.group,
        )
        existing_server_token_ids = client.list_tokens_for_station(reservation.station_id)

        # F2 fast path: the medium already holds its minted token and we only need to revoke
        # leftover older tokens from an earlier replace whose revocation failed.
        if (
            not has_desktop_mounts
            and has_pending_revocations
            and pre_probe.has_fleet_env
            and pre_probe.has_fleet_token
            and reservation.last_token_id is not None
            and reservation.last_token_id in existing_server_token_ids
        ):
            settle_start = time.monotonic()
            keep_tid = reservation.last_token_id
            to_revoke = list(
                dict.fromkeys(
                    (
                        *reservation.pending_revocation_token_ids,
                        *reservation.prior_token_ids,
                        *existing_server_token_ids,
                    )
                )
            )
            for old_tid in to_revoke:
                if old_tid == keep_tid:
                    continue
                client.revoke_token(old_tid)
            medium_done = ledger.MediumRecord(
                model=disk.model or None,
                size_bytes=disk.size_bytes,
                serial=disk.serial or None,
                gpt_guid=pre_probe.gpt_guid,
            )
            ledger.record_enrolled(
                ledger_path,
                batch_id=spec.batch_id,
                station_id=reservation.station_id,
                name=station_spec.name,
                host=station_spec.host,
                bundle_release=reservation.prior_bundle_release,
                bundle_sha256=reservation.prior_bundle_sha256,
                medium=medium_done,
                way=discovery_ctx.way,
                board_serial_suffix=enrol_board_suffix,
                token_id=keep_tid,
                token_prefix=reservation.last_token_prefix or "",
                ssh_host_key_fingerprints=reservation.prior_ssh_host_key_fingerprints,
                unrevoked_token_ids=(),
                token_may_exist_on_server=False,
                redactor=redactor,
            )
            enrolled_recorded = True
            return EnrolledMediumResult(
                batch_id=spec.batch_id,
                station_id=reservation.station_id,
                station_name=station_spec.name,
                host=station_spec.host,
                device_path=disk.path,
                gpt_guid=pre_probe.gpt_guid or "",
                token_id=keep_tid,
                token_prefix=reservation.last_token_prefix or "",
                token_status="minted",
                total_seconds=time.monotonic() - settle_start,
                way=discovery_ctx.way,
                board_serial_suffix=enrol_board_suffix,
                usb_port=(
                    discovery_ctx.board.usb_port if discovery_ctx.board is not None else None
                ),
            )

        # F7: mint the new token FIRST and keep any older server tokens valid until the
        # medium holds and reads back the new token + fleet.env!
        try:
            minted = client.create_bound_token(
                name=station_spec.name,
                station_id=reservation.station_id,
            )
        except fleet_client.FleetUnavailableError as exc:
            # L3 (R20): the server may have minted a token whose answer was lost. List the
            # station's tokens once and revoke stray token(s); if that fails too, emit the
            # same notice as `write` and record it the same way in the ledger.
            existing_set = set(existing_server_token_ids)
            cleanup_ok = False
            try:
                after_ids = client.list_tokens_for_station(reservation.station_id)
                if (
                    reservation.last_completed_event == "replaced"
                    or reservation.last_token_status == "minted"
                ):
                    stray_ids = [tid for tid in after_ids if tid not in existing_set]
                else:
                    stray_ids = list(after_ids)
                for stray_tid in stray_ids:
                    client.revoke_token(stray_tid)
                cleanup_ok = True
            except fleet_client.FleetError:
                cleanup_ok = False
            if cleanup_ok:
                emit(
                    f"Token request for station {station_spec.name!r} "
                    f"({reservation.station_id}) failed without an answer "
                    f"({redactor.redact(str(exc))}); listed the station's tokens and "
                    "revoked any stray token on the server."
                )
            else:
                recorded = False
                with contextlib.suppress(ledger.LedgerError):
                    stray_ev = ledger.record_write_started(
                        ledger_path,
                        batch_id=spec.batch_id,
                        station_id=reservation.station_id,
                        name=station_spec.name,
                        host=station_spec.host,
                        bundle_release=reservation.prior_bundle_release,
                        bundle_sha256=reservation.prior_bundle_sha256,
                        medium=ledger.MediumRecord(
                            model=disk.model or None,
                            size_bytes=disk.size_bytes,
                            serial=disk.serial or None,
                            gpt_guid=pre_probe.gpt_guid,
                        ),
                        token_id=None,
                        token_prefix=None,
                        token_status="pending",
                        token_may_exist_on_server=True,
                        token_pending_reason="token_request_no_answer",
                        redactor=redactor,
                    )
                    ledger.mark_started_refused(
                        ledger_path,
                        reservation.name,
                        stray_ev.timestamp,
                        attempt_id=stray_ev.attempt_id,
                    )
                    recorded = True
                note = (
                    f"recorded in ledger {ledger_path.name}"
                    if recorded
                    else "could not be recorded in the ledger"
                )
                emit(
                    f"Station registration succeeded for {station_spec.name!r} "
                    f"({reservation.station_id}), but the token request failed without an "
                    f"answer ({redactor.redact(str(exc))}); a token may exist on the server "
                    f"(token: pending, {note}). Run 'provision.py enrol {batch_path} "
                    f"--station {station_spec.name!r}' to revoke any stray server token and "
                    "install a fresh one."
                )
            raise

        def _revoke_minted_enrol_token_or_record() -> None:
            try:
                client.revoke_token(minted.token_id)
            except Exception as rev_exc:
                # Review 4 L1: never silently swallow failed revocation of a newly minted
                # enrol token; record it durably in the ledger (marked refused so the medium
                # stays enrollable) and name station, token_id, and command to the operator.
                recorded = False
                with contextlib.suppress(ledger.LedgerError):
                    orphan_ev = ledger.record_write_started(
                        ledger_path,
                        batch_id=spec.batch_id,
                        station_id=reservation.station_id,
                        name=station_spec.name,
                        host=station_spec.host,
                        bundle_release=reservation.prior_bundle_release,
                        bundle_sha256=reservation.prior_bundle_sha256,
                        medium=ledger.MediumRecord(
                            model=disk.model or None,
                            size_bytes=disk.size_bytes,
                            serial=disk.serial or None,
                            gpt_guid=pre_probe.gpt_guid,
                        ),
                        token_id=minted.token_id,
                        token_prefix=minted.token_prefix,
                        token_status="minted",
                        token_may_exist_on_server=True,
                        unrevoked_token_ids=(minted.token_id,),
                        redactor=redactor,
                    )
                    ledger.mark_started_refused(
                        ledger_path,
                        reservation.name,
                        orphan_ev.timestamp,
                        attempt_id=orphan_ev.attempt_id,
                    )
                    recorded = True
                note = (
                    f"recorded in ledger {ledger_path.name}"
                    if recorded
                    else "could not be recorded in the ledger"
                )
                emit(
                    f"Warning: failed to revoke freshly minted fleet token {minted.token_id} for "
                    f"station {station_spec.name!r} ({reservation.station_id}) "
                    f"({redactor.redact(str(rev_exc))}); this token remains live on the server "
                    f"({note}). Run 'provision.py enrol {batch_path} "
                    f"--station {station_spec.name!r}' to revoke it and finish enrolment."
                )

        # 6. Stage credentials in 0700 RAM dir and run privileged root child (R8, R10).
        sentinel_path: Path | None = None
        token_revoked = False
        try:
            with staging.stage_fleet_credentials(
                fleet_url=spec.fleet_url,
                fleet_token=minted.token_secret,
                silvasonic_gid=parent_silvasonic_gid if parent_silvasonic_gid is not None else 0,
                redactor=redactor,
            ) as staged_creds:
                sentinel_path = staged_creds.root_dir / ENROL_FLEET_ENV_SENTINEL_NAME
                plan = EnrolPlan(
                    device_path=disk.path,
                    expected_real_path=disk.real_path,
                    expected_model=disk.model,
                    expected_serial=disk.serial,
                    expected_size_bytes=disk.size_bytes,
                    expected_st_rdev=disk.st_rdev,
                    expected_st_ino=disk.st_ino,
                    expected_station_id=reservation.station_id,
                    fleet_env_path=str(staged_creds.fleet_env_path),
                    fleet_token_path=str(staged_creds.fleet_token_path),
                    expected_silvasonic_gid=parent_silvasonic_gid,
                    explicit_device=explicit_device,
                    confirmed_serial=confirmed_serial,
                    confirmed_model=confirmed_model,
                    confirmed_size_gib=confirmed_size_gib,
                    unmount_desktop_mounts=bool(disk.desktop_mountpoints()),
                    expected_sector_size=disk.logical_sector_size,
                    check_inspected_contents=True,
                    expected_children=disk.children,
                    expected_mountpoints=disk.mountpoints,
                    expected_fstype=disk.fstype,
                    expected_contents_summary=inspection.contents_summary,
                    expected_diskseq=disk.diskseq,
                    expected_has_six_labels=pre_probe.has_six_labels,
                    expected_has_recordings=pre_probe.has_recordings,
                    allow_existing_fleet_env=allow_existing_fleet_env,
                    expected_gpt_guid=expected_gpt_guid,
                )
                plan_path = staged_creds.root_dir / "enrol-plan.json"
                save_enrol_plan(plan, plan_path)

                runner_fn = (
                    enrol_child_runner if enrol_child_runner is not None else run_sudo_enrol_child
                )
                child_started = True
                try:
                    enrol_res = runner_fn(plan_path, redactor=redactor, progress_fn=emit)
                except BaseException as exc:
                    # R10 & R4: if fleet.env was NOT started on the medium yet, revoke the newly
                    # minted token on EVERY exception so no orphan remains; if fleet.env WAS
                    # started alongside the verified fleet-token, keep the token valid so the
                    # medium never holds fleet.env with a revoked token.
                    if not sentinel_path.exists():
                        _revoke_minted_enrol_token_or_record()
                        token_revoked = True
                        if enrol_child_runner is not None and isinstance(
                            exc,
                            (FileNotFoundError, PermissionError, ValueError, SecretLeakError),
                        ):
                            raise disks.DiskRefusalError(
                                disks.RULE_PRE_WRITE,
                                "failed to start privileged enrol child before modifying medium: "
                                f"{exc}",
                            ) from exc
                    raise
        except BaseException:
            # Staging or plan creation failed before the child started -> revoke once (R10, R4 M1).
            if not token_revoked and not child_started:
                _revoke_minted_enrol_token_or_record()
            raise

        # 7. F7: NOW revoke every older token on the server AFTER read-back succeeded.
        final_unrevoked: list[str] = []
        token_may_exist_after = False
        to_revoke_after = list(
            dict.fromkeys(
                (
                    *reservation.unrevoked_token_ids,
                    *reservation.prior_token_ids,
                    *existing_server_token_ids,
                )
            )
        )
        try:
            try:
                fresh_ids = client.list_tokens_for_station(reservation.station_id)
                to_revoke_after = list(dict.fromkeys((*to_revoke_after, *fresh_ids)))
            except fleet_client.FleetError as exc:
                token_may_exist_after = True
                emit(
                    f"Warning: could not list older fleet tokens for station "
                    f"{station_spec.name!r} ({reservation.station_id}) after enrol read-back "
                    f"({redactor.redact(str(exc))}); the next 'enrol' or 'replace' will revoke "
                    "any remaining older tokens."
                )
            for old_tid in to_revoke_after:
                if old_tid == minted.token_id:
                    continue
                try:
                    client.revoke_token(old_tid)
                except fleet_client.FleetError as exc:
                    final_unrevoked.append(old_tid)
                    emit(
                        f"Warning: failed to revoke older fleet token {old_tid} for station "
                        f"{station_spec.name!r} ({reservation.station_id}) "
                        f"({redactor.redact(str(exc))}); it remains recorded in the ledger and "
                        "the next 'enrol' or 'replace' will revoke it."
                    )

            # 8. Append `enrolled` to ledger ONLY after read-back succeeded (R11).
            medium_done = ledger.MediumRecord(
                model=disk.model or None,
                size_bytes=disk.size_bytes,
                serial=disk.serial or None,
                gpt_guid=enrol_res.gpt_guid,
            )
            ledger.record_enrolled(
                ledger_path,
                batch_id=spec.batch_id,
                station_id=reservation.station_id,
                name=station_spec.name,
                host=station_spec.host,
                bundle_release=reservation.prior_bundle_release,
                bundle_sha256=reservation.prior_bundle_sha256,
                medium=medium_done,
                way=discovery_ctx.way,
                board_serial_suffix=enrol_board_suffix,
                token_id=minted.token_id,
                token_prefix=minted.token_prefix,
                ssh_host_key_fingerprints=reservation.prior_ssh_host_key_fingerprints,
                unrevoked_token_ids=final_unrevoked,
                token_may_exist_on_server=token_may_exist_after,
                redactor=redactor,
            )
            enrolled_recorded = True
        except ledger.LedgerError as exc:
            msg = (
                f"Enrolled medium for station {station_spec.name!r} ({reservation.station_id}) "
                f"is finished and verified (new token {minted.token_id} installed), but "
                f"appending 'enrolled' to ledger {ledger_path.name} failed "
                f"({redactor.redact(str(exc))}). Still open: ledger update — re-run "
                f"'provision.py enrol {batch_path} --station {station_spec.name!r}'."
            )
            emit(msg)
            raise ledger.LedgerError(msg) from exc
        except KeyboardInterrupt as exc:
            msg = (
                f"Interrupted after enrolled medium for station {station_spec.name!r} "
                f"({reservation.station_id}) was finished and verified (new token "
                f"{minted.token_id} installed). Still open: older token revocation or ledger "
                f"'enrolled' update — re-run 'provision.py enrol {batch_path} "
                f"--station {station_spec.name!r}'."
            )
            emit(msg)
            raise PostWriteInterruptError(msg) from exc

        return EnrolledMediumResult(
            batch_id=spec.batch_id,
            station_id=reservation.station_id,
            station_name=station_spec.name,
            host=station_spec.host,
            device_path=disk.path,
            gpt_guid=enrol_res.gpt_guid,
            token_id=minted.token_id,
            token_prefix=minted.token_prefix,
            token_status="minted",
            total_seconds=enrol_res.total_seconds,
            way=discovery_ctx.way,
            board_serial_suffix=enrol_board_suffix,
            usb_port=(discovery_ctx.board.usb_port if discovery_ctx.board is not None else None),
        )
    except KeyboardInterrupt as exc:
        if not child_started and not isinstance(exc, PreWriteInterruptError):
            note = _bootloader_changed_note(discovery_ctx)
            raise PreWriteInterruptError(
                f"cancelled before modifying medium (medium untouched){note}"
            ) from exc
        raise
    finally:
        if not enrolled_recorded:
            with contextlib.suppress(ledger.LedgerError):
                ledger.release_station_reservation(ledger_path, reservation.name)
