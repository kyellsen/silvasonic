"""E-1 presence-only idle activation, lazy imports, and <= 100 MiB RSS for BirdNET.

Covers R1 and R2 (S6-1, ADR-0042 §2.5, Ruling E-1):
- Fresh subprocess boot of ``silvasonic.birdnet`` with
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
import math
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import uuid
import wave
import weakref
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.birdnet import service as birdnet_service
from silvasonic.birdnet.service import BirdNETService
from silvasonic.core.schemas.settings import BirdnetSettings, StationSettings
from silvasonic.core.schemas.status import HeartbeatPayload

_FORBIDDEN_MODULES = (
    "numpy",
    "scipy",
    "soundfile",
    "soxr",
    "onnxruntime",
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
_RELEASE_VERSION = "0.13.0+e1b1rd01"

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
runpy.run_module("silvasonic.birdnet", run_name="__main__")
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
    with tempfile.TemporaryDirectory(prefix="bn-sdn-", dir=basetemp) as sock_dir:
        sock_path = str(Path(sock_dir) / "n.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
            if len(sock_path.encode("utf-8")) < 104:
                server.bind(sock_path)
                yield server, sock_path
            else:
                abstract = f"@silvasonic-test-bn-{os.getpid()}-{uuid.uuid4().hex[:8]}"
                server.bind(f"\0{abstract[1:]}")
                yield server, abstract


@pytest.mark.unit
class TestBirdNETIdleSubprocess:
    """R1 / S6-1: Fresh subprocess idle invariants for ``silvasonic.birdnet``."""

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
        """Boot ``silvasonic.birdnet`` idle once, verify invariants, return snapshot."""
        status_path = runtime_dir / "birdnet" / "status.json"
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
            _wait_for_datagram(sock, proc, b"READY=1", timeout_s=60.0)
            _wait_for_datagram(sock, proc, b"WATCHDOG=1", timeout_s=30.0)

            # (b) status.json written atomically with idle activity and release version
            deadline = time.monotonic() + 30.0
            payload: HeartbeatPayload | None = None
            while time.monotonic() < deadline:
                if status_path.is_file():
                    candidate = HeartbeatPayload.model_validate_json(
                        status_path.read_text(encoding="utf-8")
                    )
                    if (
                        candidate.health.get("components", {}).get("birdnet", {}).get("details")
                        == "idle"
                    ):
                        payload = candidate
                        break
                time.sleep(0.05)

            assert payload is not None, "status.json never reached birdnet idle state"
            assert payload.service == "birdnet"
            assert payload.activity == "idle"
            assert payload.version == _RELEASE_VERSION
            assert payload.health["status"] == "ok"

            # Capture live /proc/self/status VmRSS, sys.modules, and listening TCP sockets
            proc.send_signal(signal.SIGUSR1)
            snap_deadline = time.monotonic() + 30.0
            while not report_path.is_file() and time.monotonic() < snap_deadline:
                assert proc.poll() is None, "Subprocess exited before writing idle snapshot"
                time.sleep(0.02)
            assert report_path.is_file(), "Subprocess did not write idle snapshot on SIGUSR1"
            report: dict[str, Any] = json.loads(report_path.read_text(encoding="utf-8"))

            # Graceful shutdown via SIGTERM
            _drain_datagrams(sock)
            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=30.0)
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
            f"BirdNET cold idle VmRSS {cold_rss_mib:.2f} MiB exceeded "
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
            f"BirdNET warm idle VmRSS {warm_rss_mib:.2f} MiB exceeded {_IDLE_RSS_LIMIT_MIB} MiB "
            f"(cold start without bytecode cache was {cold_rss_mib:.2f} MiB)"
        )


def _make_marker_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    marker_required: bool = True,
    polling_interval_s: float = 0.01,
) -> tuple[BirdNETService, Path]:
    data_root = tmp_path / "data"
    markers_dir = data_root / "config" / "modules"
    markers_dir.mkdir(parents=True, exist_ok=True)
    for key in (
        "SILVASONIC_WORKSPACE_DIR",
        "SILVASONIC_BIRDNET_DIR",
        "SILVASONIC_RECORDINGS_DIR",
        "SILVASONIC_WORKER_MARKERS_DIR",
        "SILVASONIC_BIRDNET_MODEL_DIR",
        "SILVASONIC_MODELS_DIR",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SILVASONIC_INSTANCE_ID", "birdnet-test")
    monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(data_root))
    monkeypatch.setenv("SILVASONIC_REDIS_URL", "")
    monkeypatch.setenv("SILVASONIC_POLLING_INTERVAL_S", str(polling_interval_s))
    monkeypatch.setenv("SILVASONIC_DB_RETRY_INTERVAL_S", "0.01")
    monkeypatch.setenv("SILVASONIC_WORKER_MARKER_REQUIRED", "true" if marker_required else "false")
    monkeypatch.setenv("SILVASONIC_MARKER_POLL_INTERVAL_S", "0.01")

    svc = BirdNETService()
    svc.birdnet_config = BirdnetSettings()
    svc.station_config = StationSettings(latitude=53.5, longitude=10.0)
    svc._refresh_config = AsyncMock()
    return svc, markers_dir / "birdnet.enabled"


def _recording() -> MagicMock:
    rec = MagicMock()
    rec.id = uuid.UUID("0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f")
    rec.started_at = datetime(2026, 6, 15, 6, 0, 0, tzinfo=UTC)
    rec.processed_path = "mic/data/processed/seg.flac"
    rec.raw_path = "mic/data/raw/seg.flac"
    rec.analysis_state = {
        "birdnet": {"state": "running", "claimed_at": "2026-06-15T06:00:11Z", "attempt": 1}
    }
    return rec


@pytest.mark.unit
@pytest.mark.asyncio
class TestBirdNETMarkerLifecycle:
    """R2 / S6-1: Presence-only activation, clean in-flight finish, model drop, re-activation."""

    async def test_lifecycle_presence_only_activation_in_flight_finish_and_model_drop(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        model_runtime: SimpleNamespace,
    ) -> None:
        """Marker wakes worker (contents ignored), finishes in-flight recording, drops model."""
        svc, marker_file = _make_marker_service(tmp_path, monkeypatch, marker_required=True)
        activities: list[str] = []
        svc._ctx.heartbeat = cast(Any, SimpleNamespace(set_activity=activities.append))

        class _TrackableEngine:
            sample_rate_hz = 48_000
            window_samples = 144_000

        engine_refs: list[weakref.ref[_TrackableEngine]] = []

        def build_engine(*_args: Any, **_kwargs: Any) -> _TrackableEngine:
            eng = _TrackableEngine()
            engine_refs.append(weakref.ref(eng))
            return eng

        in_analysis = asyncio.Event()
        allow_finish = asyncio.Event()
        claim_count = 0

        async def claim_once() -> Any:
            nonlocal claim_count
            claim_count += 1
            return _recording() if claim_count == 1 else None

        async def controlled_process(*_args: Any, **_kwargs: Any) -> list[Any]:
            in_analysis.set()
            await allow_finish.wait()
            return []

        finish_mock = AsyncMock()
        release_mock = AsyncMock()
        audio_path = tmp_path / "data" / "recorder" / "mic/data/processed/seg.flac"
        audio_path.parent.mkdir(parents=True, exist_ok=True)
        audio_path.write_bytes(b"fLaC")

        with (
            patch.object(birdnet_service, "load_engine", new=build_engine),
            patch.object(svc, "_claim_next_recording", new=claim_once),
            patch.object(svc, "_process_recording", new=controlled_process),
            patch.object(svc, "_finish_recording", new=finish_mock),
            patch.object(svc, "_release_claim", new=release_mock),
            patch.object(svc, "_previous_segment_path", new=AsyncMock(return_value=None)),
            patch.object(svc, "_get_allowed_species_mask", return_value=(MagicMock(), False)),
            patch.object(svc, "_release_exhausted", new=AsyncMock()),
            patch.object(svc, "_add_missing_common_names", new=AsyncMock()),
        ):
            run_task = asyncio.create_task(svc.run())
            try:
                # Stays idle while marker is absent
                await asyncio.sleep(0.05)
                assert len(engine_refs) == 0
                assert claim_count == 0
                assert activities == ["idle"]

                # Presence-only: misleading/invalid content MUST still activate
                marker_file.write_bytes(b'{"enabled": false}\nnot-json\xff')
                await asyncio.wait_for(in_analysis.wait(), timeout=2.0)
                assert len(engine_refs) == 1
                assert activities[-1] == "running"

                # Remove marker MID-ANALYSIS: in-progress recording must finish cleanly
                marker_file.unlink()
                await asyncio.sleep(0.06)
                finish_mock.assert_not_awaited()
                release_mock.assert_not_awaited()
                assert not run_task.done()

                allow_finish.set()

                # Wait until model reference is dropped and worker returns to idle
                deadline = asyncio.get_running_loop().time() + 2.0
                while asyncio.get_running_loop().time() < deadline:
                    gc.collect()
                    if (
                        len(engine_refs) == 1
                        and engine_refs[0]() is None
                        and activities[-1] == "idle"
                    ):
                        break
                    await asyncio.sleep(0.01)

                finish_mock.assert_awaited_once()
                release_mock.assert_not_awaited()
                assert claim_count == 1, "must not claim another recording after marker removal"
                assert engine_refs[0]() is None, "loaded acoustic engine must be freed on idle"
                assert svc.label_table is None
                assert svc.range_model is None
                assert activities[-1] == "idle"
                assert svc.health.get_status()["components"]["birdnet"]["details"] == "idle"

                # Re-creating the marker activates BirdNET a second time
                marker_file.write_bytes(b"")
                deadline = asyncio.get_running_loop().time() + 2.0
                while len(engine_refs) < 2 and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.01)
                assert len(engine_refs) == 2
            finally:
                svc._shutdown_event.set()
                await asyncio.wait_for(run_task, timeout=2.0)

    async def test_lifecycle_marker_removal_while_held_unhealthy_returns_to_idle(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        model_runtime: SimpleNamespace,
    ) -> None:
        """Removing marker while held on init failure returns BirdNET to healthy idle."""
        svc, marker_file = _make_marker_service(tmp_path, monkeypatch, marker_required=True)
        svc.birdnet_config = BirdnetSettings(model="birdnet-plus-3.0-10k-bnl")
        model_runtime.load_engine.side_effect = [RuntimeError("weights missing"), MagicMock()]

        with (
            patch.object(svc, "_claim_next_recording", new=AsyncMock(return_value=None)),
            patch.object(svc, "_release_exhausted", new=AsyncMock()),
            patch.object(svc, "_add_missing_common_names", new=AsyncMock()),
        ):
            run_task = asyncio.create_task(svc.run())
            try:
                marker_file.write_bytes(b"")
                deadline = asyncio.get_running_loop().time() + 2.0
                while asyncio.get_running_loop().time() < deadline:
                    comp = svc.health.get_status()["components"].get("birdnet", {})
                    if comp.get("healthy") is False:
                        break
                    await asyncio.sleep(0.01)
                assert svc.health.get_status()["components"]["birdnet"]["healthy"] is False

                # Removing marker interrupts hold_unhealthy and restores healthy idle
                marker_file.unlink()
                deadline = asyncio.get_running_loop().time() + 2.0
                while asyncio.get_running_loop().time() < deadline:
                    comp = svc.health.get_status()["components"].get("birdnet", {})
                    if comp.get("healthy") is True and comp.get("details") == "idle":
                        break
                    await asyncio.sleep(0.01)
                assert svc.health.get_status()["components"]["birdnet"]["healthy"] is True
                assert svc.health.get_status()["components"]["birdnet"]["details"] == "idle"

                # Re-creating marker retries loading and succeeds
                marker_file.write_bytes(b"")
                deadline = asyncio.get_running_loop().time() + 2.0
                while (
                    model_runtime.load_engine.call_count < 2
                    and asyncio.get_running_loop().time() < deadline
                ):
                    await asyncio.sleep(0.01)
                assert model_runtime.load_engine.call_count == 2
            finally:
                svc._shutdown_event.set()
                await asyncio.wait_for(run_task, timeout=2.0)

    async def test_lifecycle_marker_required_false_preserves_e5_compatibility(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        model_runtime: SimpleNamespace,
    ) -> None:
        """E-5 default: with WORKER_MARKER_REQUIRED=false, worker runs with no marker file."""
        svc, marker_file = _make_marker_service(tmp_path, monkeypatch, marker_required=False)
        assert not marker_file.exists()

        async def claim_and_stop() -> None:
            svc._shutdown_event.set()
            return None

        with (
            patch.object(svc, "_claim_next_recording", side_effect=claim_and_stop),
            patch.object(svc, "_release_exhausted", new=AsyncMock()),
            patch.object(svc, "_add_missing_common_names", new=AsyncMock()),
        ):
            await svc.run()

        assert model_runtime.load_engine.call_count == 1
        assert hasattr(birdnet_service, "is_marker_present")


@pytest.mark.unit
class TestBirdNETSubprocessActiveLifecycle:
    """L3/L4: Subprocess idle-to-active real analysis proves lazy imports & zero HTTP."""

    def test_lifecycle_idle_to_real_analysis_resolves_lazy_imports_without_httpx(
        self, tmp_path: Path
    ) -> None:
        """L3/L4: Fresh subprocess boots idle, activates on marker, runs real analysis & clip."""
        data_root = tmp_path / "data"
        (data_root / "config" / "modules").mkdir(parents=True)
        audio_path = data_root / "recorder" / "mic" / "data" / "processed" / "seg.wav"
        audio_path.parent.mkdir(parents=True)
        # Write 3.5 s of 48 kHz mono PCM_16 audio using stdlib only
        sample_rate = 48_000
        n_frames = int(3.5 * sample_rate)
        pcm = struct.pack(
            f"<{n_frames}h",
            *(
                int(12000 * math.sin(2.0 * math.pi * 1000.0 * i / sample_rate))
                for i in range(n_frames)
            ),
        )
        with wave.open(str(audio_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm)

        report_path = tmp_path / "active_report.json"
        script = """
import asyncio, contextlib, json, os, pathlib, sys, uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

FORBIDDEN = (
    "numpy",
    "scipy",
    "soundfile",
    "soxr",
    "onnxruntime",
    "torch",
    "httpx",
)
HTTP_MODS = ("httpx", "silvasonic.core.enrichment")

def _matching(prefixes):
    return sorted(
        m for m in sys.modules
        if any(m == p or m.startswith(f"{p}.") for p in prefixes)
    )

from silvasonic.birdnet import service as bn_svc
from silvasonic.birdnet.service import BirdNETService
from silvasonic.core.schemas.settings import BirdnetSettings, StationSettings

@contextlib.asynccontextmanager
async def _dummy_session():
    yield None

async def _main():
    data_root = pathlib.Path(os.environ["SILVASONIC_DATA_ROOT"])
    marker = data_root / "config" / "modules" / "birdnet.enabled"
    svc = BirdNETService()
    svc.birdnet_config = BirdnetSettings(min_confidence=0.5)
    svc.station_config = StationSettings(latitude=None, longitude=None)
    svc._refresh_config = AsyncMock()

    finished = asyncio.Event()
    recorded_detections = []

    from silvasonic.birdnet.species import ModelLabel

    class _FakeTable:
        labels = (
            ModelLabel(
                label="Turdus merula_Eurasian Blackbird",
                scientific_name="Turdus merula",
                category="bird",
                common_names={"en": "Eurasian Blackbird"},
            ),
        )
        names = ["Turdus merula_Eurasian Blackbird"]
        def by_name(self):
            return {label.label: label for label in self.labels}

    class _FakeEngine:
        sample_rate_hz = 48_000
        window_samples = 144_000
        def scores(self, chunk, sensitivity):
            import numpy as np
            return np.array([0.92], dtype=np.float32)

    rec = MagicMock()
    rec.id = uuid.UUID("0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f")
    rec.started_at = datetime(2026, 6, 15, 6, 0, 0, tzinfo=UTC)
    rec.processed_path = "mic/data/processed/seg.wav"
    rec.raw_path = "mic/data/raw/seg.wav"
    rec.analysis_state = {
        "birdnet": {"state": "running", "claimed_at": "2026-06-15T06:00:11Z", "attempt": 1}
    }

    claimed = False
    async def _claim():
        nonlocal claimed
        if claimed:
            return None
        claimed = True
        return rec

    async def _finish(_rec, _state, detections=None):
        if detections:
            recorded_detections.extend(detections)
        finished.set()

    with (
        patch.object(bn_svc, "verify_files", return_value=None),
        patch.object(bn_svc, "register_models", new=AsyncMock()),
        patch.object(bn_svc, "register_species", new=AsyncMock()),
        patch.object(bn_svc, "count_pending", new=AsyncMock(return_value=0)),
        patch.object(bn_svc, "get_session", new=_dummy_session),
        patch.object(svc, "_claim_next_recording", new=_claim),
        patch.object(svc, "_finish_recording", new=_finish),
        patch.object(svc, "_previous_segment_path", new=AsyncMock(return_value=None)),
        patch.object(svc, "_release_exhausted", new=AsyncMock()),
        patch.object(svc, "_add_missing_common_names", new=AsyncMock()),
    ):
        # Inject model stubs directly into module __dict__ without triggering PEP 562 __getattr__
        bn_svc.__dict__["read_label_table"] = lambda _m, _d: _FakeTable()
        bn_svc.__dict__["load_engine"] = lambda _m, _d, _t: _FakeEngine()
        task = asyncio.create_task(svc.run())
        try:
            await asyncio.sleep(0.06)
            idle_forbidden = _matching(FORBIDDEN)
            marker.write_bytes(b"")
            await asyncio.wait_for(finished.wait(), timeout=15.0)
            marker.unlink()
            deadline = asyncio.get_running_loop().time() + 5.0
            while asyncio.get_running_loop().time() < deadline:
                comp = svc.health.get_status()["components"].get("birdnet", {})
                if comp.get("details") == "idle":
                    break
                await asyncio.sleep(0.01)
        finally:
            svc._shutdown_event.set()
            await asyncio.wait_for(task, timeout=5.0)

    clip_rel = recorded_detections[0].clip_path if recorded_detections else None
    clip_file = (svc.clips_dir.parent / clip_rel) if clip_rel else None
    report = {
        "idle_forbidden": idle_forbidden,
        "post_analysis_numpy_loaded": "numpy" in sys.modules,
        "post_analysis_soundfile_loaded": "soundfile" in sys.modules,
        "post_analysis_http_modules": _matching(HTTP_MODS),
        "detection_count": len(recorded_detections),
        "clip_exists": bool(clip_file and clip_file.is_file()),
        "clip_size": clip_file.stat().st_size if (clip_file and clip_file.is_file()) else 0,
    }
    out = pathlib.Path(os.environ["SILVASONIC_TEST_REPORT_PATH"])
    out.write_text(json.dumps(report), encoding="utf-8")

asyncio.run(_main())
"""
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("SILVASONIC_") and k not in ("NOTIFY_SOCKET", "WATCHDOG_USEC")
        }
        env.update(
            {
                "PYTHONDONTWRITEBYTECODE": "1",
                "OPENBLAS_NUM_THREADS": "1",
                "SILVASONIC_DATA_ROOT": str(data_root),
                "SILVASONIC_WORKER_MARKER_REQUIRED": "true",
                "SILVASONIC_MARKER_POLL_INTERVAL_S": "0.02",
                "SILVASONIC_POLLING_INTERVAL_S": "0.02",
                "SILVASONIC_REDIS_URL": "",
                "SILVASONIC_HEALTH_HTTP_ENABLED": "false",
                "SILVASONIC_TEST_REPORT_PATH": str(report_path),
            }
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            env=env,
            capture_output=True,
            text=True,
            timeout=90.0,
            check=False,
        )
        assert proc.returncode == 0, (
            f"Subprocess failed:\nstderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
        )
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["idle_forbidden"] == []
        assert report["post_analysis_numpy_loaded"] is True
        assert report["post_analysis_soundfile_loaded"] is True
        assert report["detection_count"] >= 1
        assert report["clip_exists"] is True
        assert report["clip_size"] > 0
        assert report["post_analysis_http_modules"] == []
