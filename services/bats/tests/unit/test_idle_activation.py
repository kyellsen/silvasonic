"""E-1 presence-only idle activation, lazy imports, and <= 100 MiB RSS for Bats.

Covers R1 and R2 (S6-1, ADR-0042 §2.5, Ruling E-1):
- Fresh subprocess boot of ``silvasonic.bats`` with
  ``SILVASONIC_WORKER_MARKER_REQUIRED=true`` and no marker file:
  ``READY=1``, ``WATCHDOG=1``, atomic ``status.json``, zero forbidden ML/numeric
  modules in ``sys.modules``, ``VmRSS <= 100 MiB``, and zero listening TCP sockets.
- Presence-only marker activation (contents never parsed), clean completion of
  an in-progress recording on mid-analysis marker removal, model drop + GC,
  return to idle, re-activation, and E-5 backward compatibility.
"""

from __future__ import annotations

import asyncio
import gc
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
import weakref
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from silvasonic.analysis import worker as worker_module
from silvasonic.bats import service as bats_service
from silvasonic.bats.selftest import SelfTestResult
from silvasonic.bats.service import BatsService
from silvasonic.core.schemas.bats import BatsAnalysisState
from silvasonic.core.schemas.status import HeartbeatPayload

_FORBIDDEN_MODULES = (
    "numpy",
    "scipy",
    "soundfile",
    "soxr",
    "onnxruntime",
    "ai_edge_litert",
    "torch",
)
#: Warm-cache idle RSS requirement (Ruling E-1): ~86 MiB measured when reading
#: precompiled ``.pyc`` bytecode caches.
_IDLE_RSS_LIMIT_MIB = 100.0
#: Looser bound for the first, cold start against an empty ``PYTHONPYCACHEPREFIX``:
#: compiling ~740 imported modules in-process keeps ~17 MiB of compiler arenas
#: resident (~103-105 MiB compile-only, ~111-112 MiB when also writing ``.pyc``
#: files into the private cache); 125 MiB gives ~13 MiB allocator/arch margin
#: while still catching any accidentally loaded ML runtime.
_IDLE_COLD_RSS_LIMIT_MIB = 125.0
_RELEASE_VERSION = "0.13.0+e1ba7501"
_PASSED = SelfTestResult(segment_deviation=1e-6, logit_deviation=1e-6, blas_core="TestCore")

_SUBPROCESS_HARNESS = """
import json, os, pathlib, runpy, signal, sys

try:
    _proc_self_pid = int(os.readlink("/proc/self"))
except (OSError, ValueError):
    _proc_self_pid = os.getpid()
if _proc_self_pid != os.getpid():
    import psutil

    _orig_process_init = psutil.Process.__init__

    def _patched_process_init(self, pid=None):
        _orig_process_init(self, _proc_self_pid if pid is None else pid)

    psutil.Process.__init__ = _patched_process_init

report_path = pathlib.Path(os.environ["SILVASONIC_TEST_REPORT_PATH"])

def _listening_tcp_sockets():
    inodes = set()
    fd_dir = pathlib.Path("/proc/self/fd")
    if fd_dir.is_dir():
        for entry in fd_dir.iterdir():
            try:
                target = os.readlink(entry)
            except OSError:
                continue
            if target.startswith("socket:[") and target.endswith("]"):
                inodes.add(target[8:-1])
    listeners = []
    for table in (pathlib.Path("/proc/self/net/tcp"), pathlib.Path("/proc/self/net/tcp6")):
        if not table.is_file():
            continue
        for line in table.read_text(encoding="utf-8").splitlines()[1:]:
            fields = line.split()
            if len(fields) >= 10 and fields[3] == "0A" and fields[9] in inodes:
                addr_hex, port_hex = fields[1].rsplit(":", 1)
                listeners.append([addr_hex, int(port_hex, 16)])
    return listeners

def _write_snapshot(*_args):
    rss_kb = 0
    for line in pathlib.Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
        if line.startswith("VmRSS:"):
            rss_kb = int(line.split()[1])
            break
    payload = {
        "vm_rss_mib": round(rss_kb / 1024.0, 2),
        "modules": sorted(sys.modules.keys()),
        "listening_tcp_sockets": _listening_tcp_sockets(),
    }
    tmp = report_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, report_path)

signal.signal(signal.SIGUSR1, _write_snapshot)
runpy.run_module("silvasonic.bats", run_name="__main__")
"""


def _wait_for_datagram(
    sock: socket.socket,
    proc: subprocess.Popen[str],
    expected: bytes,
    *,
    timeout_s: float = 15.0,
) -> bytes:
    deadline = time.monotonic() + timeout_s
    seen: list[bytes] = []
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f"Timed out waiting for {expected!r}; received {seen!r}")
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=2.0)
            raise AssertionError(
                f"Subprocess exited early ({proc.returncode}) while waiting for "
                f"{expected!r}; seen={seen!r}\nstderr:\n{err}\nstdout:\n{out}"
            )
        sock.settimeout(min(remaining, 0.25))
        try:
            data = sock.recv(1024)
        except TimeoutError:
            continue
        seen.append(data)
        if data == expected:
            return data


def _drain_datagrams(sock: socket.socket) -> list[bytes]:
    received: list[bytes] = []
    sock.setblocking(False)
    try:
        while True:
            try:
                received.append(sock.recv(1024))
            except BlockingIOError:
                break
    finally:
        sock.setblocking(True)
    return received


@pytest.fixture
def notify_socket(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[socket.socket, str]]:
    """Bind a real AF_UNIX SOCK_DGRAM socket inside pytest's basetemp."""
    basetemp = tmp_path_factory.getbasetemp()
    with tempfile.TemporaryDirectory(prefix="bt-sdn-", dir=basetemp) as sock_dir:
        sock_path = str(Path(sock_dir) / "n.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
            if len(sock_path.encode("utf-8")) < 104:
                server.bind(sock_path)
                yield server, sock_path
            else:
                abstract = f"@silvasonic-test-bt-{os.getpid()}-{uuid.uuid4().hex[:8]}"
                server.bind(f"\0{abstract[1:]}")
                yield server, abstract


@pytest.mark.unit
class TestBatsIdleSubprocess:
    """R1 / S6-1: Fresh subprocess idle invariants for ``silvasonic.bats``."""

    @staticmethod
    def _run_idle_once(
        *,
        sock: socket.socket,
        sock_addr: str,
        data_root: Path,
        runtime_dir: Path,
        sub_tmp: Path,
        pycache_dir: Path,
        report_path: Path,
    ) -> dict[str, Any]:
        """Boot ``silvasonic.bats`` idle once, verify invariants, return snapshot."""
        status_path = runtime_dir / "bats" / "status.json"
        status_path.unlink(missing_ok=True)
        _drain_datagrams(sock)

        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("SILVASONIC_")
            and k
            not in (
                "NOTIFY_SOCKET",
                "WATCHDOG_USEC",
                "PYTHONDONTWRITEBYTECODE",
                "PYTHONPYCACHEPREFIX",
            )
        }
        env.update(
            {
                "PYTHONPYCACHEPREFIX": str(pycache_dir),
                "OPENBLAS_NUM_THREADS": "1",
                "TMPDIR": str(sub_tmp),
                "SILVASONIC_DATA_ROOT": str(data_root),
                "SILVASONIC_RUNTIME_PATH": str(runtime_dir),
                "SILVASONIC_WORKER_MARKER_REQUIRED": "true",
                "SILVASONIC_MARKER_POLL_INTERVAL_S": "0.1",
                "SILVASONIC_HEALTH_HTTP_ENABLED": "false",
                "SILVASONIC_REDIS_URL": "",
                "SILVASONIC_HEARTBEAT_INTERVAL_S": "0.15",
                "SILVASONIC_RELEASE_VERSION": _RELEASE_VERSION,
                "NOTIFY_SOCKET": sock_addr,
                "WATCHDOG_USEC": "400000",
                "SILVASONIC_TEST_REPORT_PATH": str(report_path),
            }
        )

        proc = subprocess.Popen(
            [sys.executable, "-c", _SUBPROCESS_HARNESS],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            # (a) READY=1 and periodic WATCHDOG=1 received
            _wait_for_datagram(sock, proc, b"READY=1", timeout_s=15.0)
            _wait_for_datagram(sock, proc, b"WATCHDOG=1", timeout_s=5.0)

            # (b) status.json written atomically with idle activity and release version
            deadline = time.monotonic() + 5.0
            payload: HeartbeatPayload | None = None
            while time.monotonic() < deadline:
                if status_path.is_file():
                    candidate = HeartbeatPayload.model_validate_json(
                        status_path.read_text(encoding="utf-8")
                    )
                    if (
                        candidate.health.get("components", {}).get("bats", {}).get("details")
                        == "idle"
                    ):
                        payload = candidate
                        break
                time.sleep(0.05)

            assert payload is not None, "status.json never reached bats idle state"
            assert payload.service == "bats"
            assert payload.activity == "idle"
            assert payload.version == _RELEASE_VERSION
            assert payload.health["status"] == "ok"

            # Capture live /proc/self/status VmRSS, sys.modules, and listening TCP sockets
            proc.send_signal(signal.SIGUSR1)
            snap_deadline = time.monotonic() + 5.0
            while not report_path.is_file() and time.monotonic() < snap_deadline:
                assert proc.poll() is None, "Subprocess exited before writing idle snapshot"
                time.sleep(0.02)
            assert report_path.is_file(), "Subprocess did not write idle snapshot on SIGUSR1"
            report: dict[str, Any] = json.loads(report_path.read_text(encoding="utf-8"))

            # Graceful shutdown via SIGTERM
            _drain_datagrams(sock)
            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=10.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=5.0)

        assert proc.returncode == 0, f"Subprocess failed ({proc.returncode}): {stderr}\n{stdout}"
        assert b"STOPPING=1" in _drain_datagrams(sock)

        # (c) Zero forbidden ML/numeric modules in sys.modules (nor httpx)
        loaded_modules: list[str] = report["modules"]
        forbidden_loaded = [
            mod
            for mod in loaded_modules
            if any(
                mod == bad or mod.startswith(f"{bad}.") for bad in (*_FORBIDDEN_MODULES, "httpx")
            )
        ]
        assert forbidden_loaded == [], f"Forbidden modules loaded while idle: {forbidden_loaded}"

        # (e) Zero listening TCP sockets
        assert report["listening_tcp_sockets"] == [], (
            f"Unexpected listening TCP sockets: {report['listening_tcp_sockets']}"
        )
        return report

    def test_idle_subprocess_ready_status_zero_ml_imports_rss_and_no_tcp_ports(
        self,
        tmp_path: Path,
        notify_socket: tuple[socket.socket, str],
    ) -> None:
        """Start entrypoint cold then warm against a private pycache; verify R1 (a)..(e)."""
        sock, sock_addr = notify_socket
        data_root = tmp_path / "data"
        (data_root / "config" / "modules").mkdir(parents=True)
        runtime_dir = tmp_path / "run"
        runtime_dir.mkdir()
        sub_tmp = tmp_path / "subtmp"
        sub_tmp.mkdir()
        pycache_dir = tmp_path / "pycache"
        pycache_dir.mkdir()

        # First start: cold against an empty private bytecode cache (populates pycache_dir)
        cold_report = self._run_idle_once(
            sock=sock,
            sock_addr=sock_addr,
            data_root=data_root,
            runtime_dir=runtime_dir,
            sub_tmp=sub_tmp,
            pycache_dir=pycache_dir,
            report_path=tmp_path / "idle_report_cold.json",
        )
        assert any(pycache_dir.rglob("*.pyc")), "cold start did not populate PYTHONPYCACHEPREFIX"
        cold_rss_mib = float(cold_report["vm_rss_mib"])
        assert cold_rss_mib <= _IDLE_COLD_RSS_LIMIT_MIB, (
            f"Bats cold idle VmRSS {cold_rss_mib:.2f} MiB exceeded "
            f"{_IDLE_COLD_RSS_LIMIT_MIB} MiB (without bytecode cache)"
        )

        # Second start: warm reading the populated private bytecode cache (<= 100 MiB)
        warm_report = self._run_idle_once(
            sock=sock,
            sock_addr=sock_addr,
            data_root=data_root,
            runtime_dir=runtime_dir,
            sub_tmp=sub_tmp,
            pycache_dir=pycache_dir,
            report_path=tmp_path / "idle_report_warm.json",
        )
        warm_rss_mib = float(warm_report["vm_rss_mib"])
        assert warm_rss_mib <= _IDLE_RSS_LIMIT_MIB, (
            f"Bats warm idle VmRSS {warm_rss_mib:.2f} MiB exceeded {_IDLE_RSS_LIMIT_MIB} MiB "
            f"(cold start without bytecode cache was {cold_rss_mib:.2f} MiB)"
        )


def _make_marker_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    marker_required: bool = True,
    polling_interval_s: float = 0.01,
) -> tuple[BatsService, Path]:
    data_root = tmp_path / "data"
    markers_dir = data_root / "config" / "modules"
    markers_dir.mkdir(parents=True, exist_ok=True)
    for key in (
        "SILVASONIC_WORKSPACE_DIR",
        "SILVASONIC_BATS_DIR",
        "SILVASONIC_RECORDINGS_DIR",
        "SILVASONIC_WORKER_MARKERS_DIR",
        "SILVASONIC_BATS_MODEL_DIR",
        "SILVASONIC_MODELS_DIR",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SILVASONIC_INSTANCE_ID", "bats-test")
    monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(data_root))
    monkeypatch.setenv("SILVASONIC_REDIS_URL", "")
    monkeypatch.setenv("SILVASONIC_POLLING_INTERVAL_S", str(polling_interval_s))
    monkeypatch.setenv("SILVASONIC_DB_RETRY_INTERVAL_S", "0.01")
    monkeypatch.setenv("SILVASONIC_WORKER_MARKER_REQUIRED", "true" if marker_required else "false")
    monkeypatch.setenv("SILVASONIC_MARKER_POLL_INTERVAL_S", "0.01")

    svc = BatsService()
    svc._refresh_config = AsyncMock()
    return svc, markers_dir / "bats.enabled"


def _recording() -> Any:
    return SimpleNamespace(
        id=uuid.UUID(int=77),
        raw_path="ultra/data/raw/seg.flac",
        started_at=datetime(2027, 4, 12, 20, 30, 0, tzinfo=UTC),
        sample_rate_hz=384_000,
        analysis_state={
            "bats": {"state": "running", "claimed_at": "2027-04-12T20:40:00Z", "attempt": 1}
        },
    )


@pytest.mark.unit
@pytest.mark.asyncio
class TestBatsMarkerLifecycle:
    """R2 / S6-1: Presence-only activation, clean in-flight finish, model drop, re-activation."""

    async def test_lifecycle_presence_only_activation_in_flight_finish_and_model_drop(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        fake_classifier: Any,
    ) -> None:
        """Marker wakes BatsService (contents ignored), finishes recording, drops model."""
        svc, marker_file = _make_marker_service(tmp_path, monkeypatch, marker_required=True)
        activities: list[str] = []
        svc._ctx.heartbeat = cast(Any, SimpleNamespace(set_activity=activities.append))

        model_refs: list[weakref.ref[Any]] = []

        def open_model(_model_dir: Path, _threads: int) -> Any:
            model = fake_classifier()
            model_refs.append(weakref.ref(model))
            return model

        in_analysis = asyncio.Event()
        allow_finish = asyncio.Event()
        claim_count = 0

        async def claim_once(*_args: Any, **_kwargs: Any) -> Any:
            nonlocal claim_count
            claim_count += 1
            return _recording() if claim_count == 1 else None

        async def controlled_analyse(*_args: Any, **_kwargs: Any) -> Any:
            in_analysis.set()
            await allow_finish.wait()
            state = BatsAnalysisState.analysed(
                detection_count=0,
                activity_db=10.0,
                windows=4,
                windows_active=0,
                trigger_min_frequency_hz=15_000.0,
            )
            return worker_module.AnalysisOutcome(state, ())

        audio_path = tmp_path / "data" / "recorder" / "ultra/data/raw/seg.flac"
        audio_path.parent.mkdir(parents=True, exist_ok=True)
        audio_path.write_bytes(b"fLaC")

        finish_mock = AsyncMock()
        release_mock = AsyncMock()
        with (
            patch.object(bats_service, "BsgBatModel", new=open_model),
            patch.object(bats_service, "self_test", new=lambda _model: _PASSED),
            patch.object(
                bats_service, "register_model", new=AsyncMock(return_value="fake-bat-0-0-abababab")
            ),
            patch.object(bats_service, "mark_skipped", new=AsyncMock(return_value=0)),
            patch.object(bats_service, "count_pending", new=AsyncMock(return_value=0)),
            patch.object(worker_module, "claim_next", new=claim_once),
            patch.object(worker_module, "finish", new=finish_mock),
            patch.object(worker_module, "release", new=release_mock),
            patch.object(svc, "analyse", new=controlled_analyse),
        ):
            run_task = asyncio.create_task(svc.run())
            try:
                # Stays idle while marker is absent
                await asyncio.sleep(0.05)
                assert len(model_refs) == 0
                assert claim_count == 0
                assert activities == ["idle"]

                # Presence-only: invalid/misleading content MUST still activate
                marker_file.write_bytes(b'{"enabled": false}\nnot-json\xff')
                await asyncio.wait_for(in_analysis.wait(), timeout=2.0)
                assert len(model_refs) == 1
                assert svc.get_extra_meta()["model"] is not None
                assert activities[-1] == "running"

                # Remove marker MID-ANALYSIS: in-progress recording finishes cleanly
                marker_file.unlink()
                await asyncio.sleep(0.06)
                finish_mock.assert_not_awaited()
                release_mock.assert_not_awaited()
                assert not run_task.done()

                allow_finish.set()

                # Wait until BatsService.release_model() drops self._model & self._provenance
                deadline = asyncio.get_running_loop().time() + 2.0
                while asyncio.get_running_loop().time() < deadline:
                    gc.collect()
                    if (
                        len(model_refs) == 1
                        and model_refs[0]() is None
                        and activities[-1] == "idle"
                    ):
                        break
                    await asyncio.sleep(0.01)

                finish_mock.assert_awaited_once()
                release_mock.assert_not_awaited()
                assert claim_count == 1, "must not claim another recording after marker removal"
                assert model_refs[0]() is None, "loaded bat model must be freed on marker removal"
                assert svc._model is None
                assert svc.get_extra_meta()["model"] is None
                assert activities[-1] == "idle"
                assert svc.health.get_status()["components"]["bats"]["details"] == "idle"

                # Re-creating the marker activates BatsService a second time
                marker_file.write_bytes(b"")
                deadline = asyncio.get_running_loop().time() + 2.0
                while len(model_refs) < 2 and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.01)
                assert len(model_refs) == 2
            finally:
                svc._shutdown_event.set()
                await asyncio.wait_for(run_task, timeout=2.0)

    async def test_lifecycle_marker_required_false_preserves_e5_compatibility(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        fake_classifier: Any,
    ) -> None:
        """E-5 default: with WORKER_MARKER_REQUIRED=false, worker runs with no marker file."""
        svc, marker_file = _make_marker_service(tmp_path, monkeypatch, marker_required=False)
        assert not marker_file.exists()

        async def claim_and_stop(*_args: Any, **_kwargs: Any) -> None:
            svc._shutdown_event.set()
            return None

        with (
            patch.object(bats_service, "BsgBatModel", return_value=fake_classifier()) as open_model,
            patch.object(bats_service, "self_test", return_value=_PASSED),
            patch.object(
                bats_service, "register_model", new=AsyncMock(return_value="fake-bat-0-0-abababab")
            ),
            patch.object(bats_service, "mark_skipped", new=AsyncMock(return_value=0)),
            patch.object(bats_service, "count_pending", new=AsyncMock(return_value=0)),
            patch.object(worker_module, "claim_next", side_effect=claim_and_stop),
        ):
            await svc.run()

        open_model.assert_called_once()
