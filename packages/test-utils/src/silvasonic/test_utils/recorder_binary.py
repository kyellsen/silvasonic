"""Shared harness for driving the native Rust ``silvasonic-recorder`` binary in tests.

System, smoke, and hardware tests run the real ``silvasonic-recorder`` binary
(ADR-0042 / ADR-0051) against a test data root, runtime directory, synthetic
sysfs root, and Controller-format ``<data_root>/config/recorder/<id>.json``
file instead of spawning a container image.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import pytest
from silvasonic.core.runtime_status import STATUS_FILE
from silvasonic.core.schemas.recorder import (
    AlsaDeviceSelector,
    DeviceSelector,
    RecorderAudioConfig,
    RecorderConfig,
    RecorderOutputFormat,
    RecorderProcessingConfig,
    RecorderSampleFormat,
    RecorderStreamConfig,
    UsbPortSelector,
    UsbSerialSelector,
)
from silvasonic.core.schemas.status import HeartbeatPayload

_REPO_ROOT = Path(__file__).resolve().parents[5]


def find_recorder_binary(repo_root: Path | None = None) -> Path | None:
    """Locate the native Rust ``silvasonic-recorder`` binary.

    Search order:
    1. ``SILVASONIC_RECORDER_BIN`` environment variable.
    2. ``<repo_root>/target/debug/silvasonic-recorder`` (default Cargo test/dev build).
    3. ``<repo_root>/target/release/silvasonic-recorder``.
    4. ``silvasonic-recorder`` on ``PATH``.
    """
    env_bin = os.environ.get("SILVASONIC_RECORDER_BIN")
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    root = _REPO_ROOT if repo_root is None else repo_root
    for rel in (
        "target/debug/silvasonic-recorder",
        "target/release/silvasonic-recorder",
    ):
        candidate = root / rel
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    on_path = shutil.which("silvasonic-recorder")
    return Path(on_path) if on_path else None


def require_recorder_binary(*, fail_if_missing: bool = False) -> Path:
    """Return the native ``silvasonic-recorder`` binary, or skip/fail if absent."""
    binary = find_recorder_binary()
    if binary is None:
        message = (
            "Native silvasonic-recorder binary not built "
            "(build with `cargo build -p silvasonic-recorder` or set SILVASONIC_RECORDER_BIN)"
        )
        if fail_if_missing or os.environ.get("SILVASONIC_BUILT_SERVICES"):
            pytest.fail(message)
        pytest.skip(message)
    return binary


def create_test_sysfs_usb_card(
    sysfs_root: Path,
    *,
    card_index: int = 0,
    vendor_id: str = "0869",
    product_id: str = "0389",
    serial: str | None = "TEST0001",
    bus_path: str = "1-2",
) -> Path:
    """Populate a synthetic sysfs tree matching ``crates/silvasonic-recorder/src/device.rs``.

    Returns the ``<sysfs_root>/class/sound/card<card_index>`` symlink path.
    """
    usb_bus = sysfs_root / "bus" / "usb"
    usb_bus.mkdir(parents=True, exist_ok=True)

    usb_dev = sysfs_root / "devices" / "pci0000:00" / "usb1" / bus_path
    usb_dev.mkdir(parents=True, exist_ok=True)

    subsys = usb_dev / "subsystem"
    if not subsys.exists() and not subsys.is_symlink():
        subsys.symlink_to(usb_bus)

    (usb_dev / "uevent").write_text("DEVTYPE=usb_device\n", encoding="utf-8")
    (usb_dev / "idVendor").write_text(f"{vendor_id}\n", encoding="utf-8")
    (usb_dev / "idProduct").write_text(f"{product_id}\n", encoding="utf-8")
    serial_path = usb_dev / "serial"
    if serial is not None:
        serial_path.write_text(f"{serial}\n", encoding="utf-8")
    elif serial_path.exists():
        serial_path.unlink()

    card_real = usb_dev / f"{bus_path}:1.0" / "sound" / f"card{card_index}"
    card_real.mkdir(parents=True, exist_ok=True)

    class_sound = sysfs_root / "class" / "sound"
    class_sound.mkdir(parents=True, exist_ok=True)
    card_link = class_sound / f"card{card_index}"
    if card_link.exists() or card_link.is_symlink():
        card_link.unlink()
    card_link.symlink_to(card_real)
    return card_link


def remove_test_sysfs_usb_card(sysfs_root: Path, *, card_index: int = 0) -> None:
    """Simulate USB unplug by removing the synthetic card symlink from *sysfs_root*."""
    card_link = sysfs_root / "class" / "sound" / f"card{card_index}"
    if card_link.exists() or card_link.is_symlink():
        card_link.unlink()


def create_test_sysfs_alsa_card(sysfs_root: Path, *, card_index: int = 0) -> Path:
    """Create a minimal ``<sysfs_root>/class/sound/card<N>`` directory for ALSA selectors."""
    card_dir = sysfs_root / "class" / "sound" / f"card{card_index}"
    card_dir.mkdir(parents=True, exist_ok=True)
    return card_dir


def make_test_recorder_config(
    *,
    instance_id: str,
    workspace_name: str,
    profile_slug: str = "test_profile",
    revision: int = 1,
    device: DeviceSelector | None = None,
    vendor_id: str = "0869",
    product_id: str = "0389",
    serial: str | None = "TEST0001",
    bus_path: str = "1-2",
    sample_rate_hz: int = 48_000,
    channels: int = 1,
    sample_format: RecorderSampleFormat = "S16LE",
    gain_db: float = 0.0,
    processed_enabled: bool = True,
    segment_duration_s: int = 2,
    output_format: RecorderOutputFormat = "flac",
) -> RecorderConfig:
    """Build a contract-valid ``RecorderConfig`` for native Recorder tests."""
    selector: DeviceSelector
    if device is not None:
        selector = device
    elif serial is not None:
        selector = UsbSerialSelector(
            kind="usb_serial",
            usb_vendor_id=vendor_id,
            usb_product_id=product_id,
            usb_serial=serial,
        )
    else:
        selector = UsbPortSelector(
            kind="usb_port",
            usb_vendor_id=vendor_id,
            usb_product_id=product_id,
            usb_bus_path=bus_path,
        )
    return RecorderConfig(
        contract_version=1,
        revision=revision,
        instance_id=instance_id,
        profile_slug=profile_slug,
        workspace_name=workspace_name,
        device=selector,
        audio=RecorderAudioConfig(
            sample_rate_hz=sample_rate_hz,
            channels=channels,
            sample_format=sample_format,
        ),
        processing=RecorderProcessingConfig(gain_db=gain_db),
        stream=RecorderStreamConfig(
            raw_enabled=True,
            processed_enabled=processed_enabled,
            segment_duration_s=segment_duration_s,
        ),
        output_format=output_format,
    )


def write_recorder_config(data_root: Path, config: RecorderConfig) -> Path:
    """Atomically write ``<data_root>/config/recorder/<instance_id>.json``."""
    config_dir = data_root / "config" / "recorder"
    config_dir.mkdir(parents=True, exist_ok=True)
    target = config_dir / f"{config.instance_id}.json"
    payload = (config.model_dump_json(indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{config.instance_id}.", suffix=".tmp", dir=config_dir)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return target


def remove_recorder_config(data_root: Path, instance_id: str) -> None:
    """Remove ``<data_root>/config/recorder/<instance_id>.json`` if present."""
    target = data_root / "config" / "recorder" / f"{instance_id}.json"
    with contextlib.suppress(FileNotFoundError):
        target.unlink()


@dataclass
class NativeRecorderProcess:
    """Managed subprocess handle for ``silvasonic-recorder run`` in tests."""

    binary: Path
    instance_id: str
    data_root: Path
    runtime_root: Path
    config_path: Path
    workspace_name: str
    sysfs_root: Path | None = None
    mock_source: bool = True
    mock_file: Path | None = None
    fast_mock: bool = False
    poll_interval_ms: int = 100
    oneshot_segments: int | None = None
    extra_env: dict[str, str] = field(default_factory=dict)
    _proc: subprocess.Popen[bytes] | None = field(default=None, init=False, repr=False)
    _stdout_path: Path | None = field(default=None, init=False, repr=False)
    _stderr_path: Path | None = field(default=None, init=False, repr=False)
    _stdout_file: object | None = field(default=None, init=False, repr=False)
    _stderr_file: object | None = field(default=None, init=False, repr=False)

    @property
    def workspace_dir(self) -> Path:
        """Return ``<data_root>/recorder/<workspace_name>``."""
        return self.data_root / "recorder" / self.workspace_name

    @property
    def raw_dir(self) -> Path:
        """Return ``<workspace_dir>/data/raw``."""
        return self.workspace_dir / "data" / "raw"

    @property
    def processed_dir(self) -> Path:
        """Return ``<workspace_dir>/data/processed``."""
        return self.workspace_dir / "data" / "processed"

    @property
    def journal_dir(self) -> Path:
        """Return ``<workspace_dir>/journal``."""
        return self.workspace_dir / "journal"

    @property
    def status_path(self) -> Path:
        """Return ``<runtime_root>/<instance_id>/status.json``."""
        return self.runtime_root / self.instance_id / STATUS_FILE

    @property
    def is_running(self) -> bool:
        """Return True while the subprocess is alive."""
        return self._proc is not None and self._proc.poll() is None

    @property
    def returncode(self) -> int | None:
        """Return the subprocess exit code once exited, else None."""
        return None if self._proc is None else self._proc.returncode

    def build_env(self) -> dict[str, str]:
        """Construct the process environment for ``silvasonic-recorder run``."""
        env = {
            **os.environ,
            "SILVASONIC_DATA_ROOT": str(self.data_root),
            "SILVASONIC_RUNTIME_PATH": str(self.runtime_root),
            "SILVASONIC_DEVELOPMENT_MODE": "false",
            "SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS": str(self.poll_interval_ms),
        }
        # Clear any stray test env vars from caller's shell unless explicitly enabled.
        for key in (
            "SILVASONIC_RECORDER_TEST_MOCK_SOURCE",
            "SILVASONIC_RECORDER_TEST_MOCK_FILE",
            "SILVASONIC_RECORDER_TEST_FAST_MOCK",
            "SILVASONIC_RECORDER_TEST_SYSFS_ROOT",
            "SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS",
        ):
            env.pop(key, None)
        if self.mock_source:
            env["SILVASONIC_RECORDER_TEST_MOCK_SOURCE"] = "1"
        if self.mock_file is not None:
            env["SILVASONIC_RECORDER_TEST_MOCK_FILE"] = str(self.mock_file)
        if self.fast_mock:
            env["SILVASONIC_RECORDER_TEST_FAST_MOCK"] = "1"
        if self.sysfs_root is not None:
            env["SILVASONIC_RECORDER_TEST_SYSFS_ROOT"] = str(self.sysfs_root)
        if self.oneshot_segments is not None:
            env["SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS"] = str(self.oneshot_segments)
        env.update(self.extra_env)
        return env

    def start(self) -> NativeRecorderProcess:
        """Spawn ``silvasonic-recorder run --instance <id> --config <path>``."""
        self.data_root.mkdir(parents=True, exist_ok=True)
        recorder_root = self.data_root / "recorder"
        recorder_root.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            recorder_root.chmod(0o777)
        self.runtime_root.mkdir(parents=True, exist_ok=True)
        log_dir = self.data_root / ".test-logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        self._stdout_path = log_dir / f"{self.instance_id}.stdout.log"
        self._stderr_path = log_dir / f"{self.instance_id}.stderr.log"
        stdout_fh = self._stdout_path.open("wb")
        stderr_fh = self._stderr_path.open("wb")
        self._stdout_file = stdout_fh
        self._stderr_file = stderr_fh
        self._proc = subprocess.Popen(
            [
                str(self.binary),
                "run",
                "--instance",
                self.instance_id,
                "--config",
                str(self.config_path),
            ],
            env=self.build_env(),
            stdout=stdout_fh,
            stderr=stderr_fh,
        )
        return self

    def stop(self, *, timeout: float = 20.0) -> int:
        """Send ``SIGTERM`` for orderly drain and return the process exit code."""
        if self._proc is None:
            return 0
        try:
            if self._proc.poll() is None:
                self._proc.send_signal(signal.SIGTERM)
                try:
                    self._proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait(timeout=5.0)
            return int(self._proc.returncode)
        finally:
            self._close_logs()

    def kill(self) -> None:
        """Force-terminate the subprocess during error teardown."""
        if self._proc is not None:
            try:
                if self._proc.poll() is None:
                    self._proc.kill()
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        self._proc.wait(timeout=5.0)
            finally:
                self._close_logs()

    def _close_logs(self) -> None:
        for attr in ("_stdout_file", "_stderr_file"):
            fh = getattr(self, attr)
            if fh is not None:
                with contextlib.suppress(Exception):
                    fh.close()
                setattr(self, attr, None)

    def stdout_text(self) -> str:
        """Return captured stdout log text."""
        if self._stdout_path is None or not self._stdout_path.is_file():
            return ""
        return self._stdout_path.read_text(encoding="utf-8", errors="replace")

    def stderr_text(self) -> str:
        """Return captured stderr log text."""
        if self._stderr_path is None or not self._stderr_path.is_file():
            return ""
        return self._stderr_path.read_text(encoding="utf-8", errors="replace")

    def logs(self) -> str:
        """Return combined stdout and stderr log text."""
        return f"STDOUT:\n{self.stdout_text()}\nSTDERR:\n{self.stderr_text()}"

    def read_status(self) -> HeartbeatPayload | None:
        """Parse ``<runtime_root>/<instance_id>/status.json`` if present and valid."""
        if not self.status_path.is_file():
            return None
        try:
            return HeartbeatPayload.model_validate_json(self.status_path.read_bytes())
        except Exception:
            return None

    def wait_for_state(
        self,
        expected: Literal["standby", "recording", "stopped"],
        *,
        reason: str | None = None,
        timeout: float = 15.0,
        poll_interval: float = 0.1,
    ) -> HeartbeatPayload:
        """Poll ``status.json`` until the typed ``recorder`` block reaches *expected*."""
        deadline = time.monotonic() + timeout
        last_raw: str | None = None
        while time.monotonic() < deadline:
            if self.status_path.is_file():
                with contextlib.suppress(OSError):
                    last_raw = self.status_path.read_text(encoding="utf-8", errors="replace")
                beat = self.read_status()
                if (
                    beat is not None
                    and beat.recorder is not None
                    and beat.recorder.state == expected
                    and (reason is None or beat.recorder.reason == reason)
                ):
                    return beat
            if self._proc is not None and self._proc.poll() is not None and expected != "stopped":
                pytest.fail(
                    f"silvasonic-recorder exited early (rc={self._proc.returncode}) while waiting "
                    f"for state={expected!r}:\n{self.logs()}"
                )
            time.sleep(poll_interval)
        pytest.fail(
            f"Timeout waiting for recorder state={expected!r} (reason={reason!r}); "
            f"last status.json={last_raw!r}\n{self.logs()}"
        )

    def __enter__(self) -> NativeRecorderProcess:
        """Start the Recorder subprocess on context entry."""
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        """Stop the Recorder subprocess cleanly on context exit."""
        self.stop()


def start_mock_recorder(
    base_dir: Path,
    *,
    instance_id: str,
    workspace_name: str,
    data_root: Path | None = None,
    runtime_root: Path | None = None,
    sysfs_root: Path | None = None,
    card_index: int = 0,
    vendor_id: str = "0869",
    product_id: str = "0389",
    serial: str | None = "TEST0001",
    bus_path: str = "1-2",
    sample_rate_hz: int = 48_000,
    channels: int = 1,
    sample_format: RecorderSampleFormat = "S16LE",
    gain_db: float = 0.0,
    processed_enabled: bool = True,
    segment_duration_s: int = 2,
    output_format: RecorderOutputFormat = "flac",
    mock_file: Path | None = None,
    fast_mock: bool = False,
    poll_interval_ms: int = 100,
    oneshot_segments: int | None = None,
    write_config: bool = True,
    use_alsa_selector: bool = False,
    fail_if_missing: bool = False,
) -> NativeRecorderProcess:
    """Prepare sysfs + config file and start a mock-source native Recorder binary."""
    binary = require_recorder_binary(fail_if_missing=fail_if_missing)
    resolved_data = base_dir / "data" if data_root is None else data_root
    resolved_runtime = base_dir / "runtime" if runtime_root is None else runtime_root
    resolved_sysfs = base_dir / "sysfs" if sysfs_root is None else sysfs_root

    device: DeviceSelector | None = None
    if use_alsa_selector:
        create_test_sysfs_alsa_card(resolved_sysfs, card_index=card_index)
        device = AlsaDeviceSelector(kind="alsa", alsa_device=f"hw:{card_index},0")
    else:
        create_test_sysfs_usb_card(
            resolved_sysfs,
            card_index=card_index,
            vendor_id=vendor_id,
            product_id=product_id,
            serial=serial,
            bus_path=bus_path,
        )

    config_path = resolved_data / "config" / "recorder" / f"{instance_id}.json"
    if write_config:
        cfg = make_test_recorder_config(
            instance_id=instance_id,
            workspace_name=workspace_name,
            device=device,
            vendor_id=vendor_id,
            product_id=product_id,
            serial=serial,
            bus_path=bus_path,
            sample_rate_hz=sample_rate_hz,
            channels=channels,
            sample_format=sample_format,
            gain_db=gain_db,
            processed_enabled=processed_enabled,
            segment_duration_s=segment_duration_s,
            output_format=output_format,
        )
        config_path = write_recorder_config(resolved_data, cfg)

    proc = NativeRecorderProcess(
        binary=binary,
        instance_id=instance_id,
        data_root=resolved_data,
        runtime_root=resolved_runtime,
        config_path=config_path,
        workspace_name=workspace_name,
        sysfs_root=resolved_sysfs,
        mock_source=True,
        mock_file=mock_file,
        fast_mock=fast_mock,
        poll_interval_ms=poll_interval_ms,
        oneshot_segments=oneshot_segments,
    )
    return proc.start()


def parse_json_log_events(stdout_text: str) -> list[dict[str, object]]:
    """Parse structured JSON log lines from native Recorder stdout."""
    events: list[dict[str, object]] = []
    for line in stdout_text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            events.append(parsed)
    return events
