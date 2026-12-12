"""Unit tests for Controller reading native Recorder health from status files (rc2 R1)."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.controller.reconciler import MicrophoneStateEvaluator, ReconciliationLoop
from silvasonic.controller.recorder_config import RecorderConfigStore, build_recorder_config
from silvasonic.controller.recorder_health import RecorderHealthMonitor
from silvasonic.controller.worker_evaluator import SystemWorkerEvaluator
from silvasonic.core.database.models.profiles import MicrophoneProfile as MicProfileDB
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.health import HealthMonitor
from silvasonic.core.runtime_status import STATUS_FILE, Freshness
from silvasonic.core.schemas.recorder import RecorderConfig
from silvasonic.core.schemas.status import (
    HeartbeatPayload,
    RecorderState,
    RecorderStatus,
    RecorderStatusReason,
)
from structlog.testing import capture_logs

REPO_ROOT = Path(__file__).resolve().parents[4]
STATUS_EXAMPLES = REPO_ROOT / "contracts" / "service-status" / "examples"

INSTANCE_A = "0869-0389-00000000CAFE"
INSTANCE_B = "19f7-0003-port1-3.2"


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _write_status(
    runtime: Path,
    instance_id: str,
    content: str,
    *,
    mtime_s: float = 1_000.0,
) -> Path:
    inst_dir = runtime / instance_id
    inst_dir.mkdir(parents=True, exist_ok=True)
    path = inst_dir / STATUS_FILE
    path.write_text(content, encoding="utf-8")
    os.utime(path, (mtime_s, mtime_s))
    return path


def _status_payload(
    instance_id: str,
    *,
    state: RecorderState = "recording",
    reason: RecorderStatusReason | None = None,
    detail: str | None = None,
    start_count: int = 1,
    segments_promoted: int = 3,
    config_revision: int | None = 1,
    interval_s: float = 10.0,
) -> str:
    beat = HeartbeatPayload(
        service="recorder",
        instance_id=instance_id,
        timestamp=1_000.0,
        health={
            "status": "ok" if state == "recording" else "error",
            "live": True,
            "components": {},
        },
        activity=state,
        meta={},
        interval_s=interval_s,
        recorder=RecorderStatus(
            state=state,
            reason=reason,
            detail=detail,
            start_count=start_count,
            frames_dropped=0,
            segments_promoted=segments_promoted,
            config_revision=config_revision,
            profile_slug="ultramic_384_evo",
            clock_synchronized=True,
        ),
    )
    return beat.model_dump_json()


@pytest.mark.unit
class TestRecorderHealthMonitor:
    """Controller learns Recorder health from ``<runtime>/<id>/status.json`` only."""

    def test_fresh_recording_status_is_healthy(self, tmp_path: Path) -> None:
        golden = (STATUS_EXAMPLES / "valid_recorder_rust_recording.json").read_text(
            encoding="utf-8"
        )
        beat = HeartbeatPayload.model_validate_json(golden)
        _write_status(tmp_path, beat.instance_id, golden, mtime_s=1_000.0)

        mono, wall = _Clock(50.0), _Clock(1_002.0)
        monitor = RecorderHealthMonitor(tmp_path, freshness=Freshness(monotonic=mono, wall=wall))
        obs = monitor.check([beat.instance_id])

        item = obs[beat.instance_id]
        assert item.healthy is True
        assert item.status == "recording"
        assert item.recorder is not None
        assert item.recorder.segments_promoted == 2
        assert item.recorder.start_count == 1

    def test_stale_status_is_reported_unhealthy(self, tmp_path: Path) -> None:
        _write_status(tmp_path, INSTANCE_A, _status_payload(INSTANCE_A), mtime_s=1_000.0)
        mono, wall = _Clock(50.0), _Clock(1_000.0)
        monitor = RecorderHealthMonitor(tmp_path, freshness=Freshness(monotonic=mono, wall=wall))

        assert monitor.check([INSTANCE_A])[INSTANCE_A].healthy is True

        mono.now += 35.0  # past 3 * 10 s = 30 s
        with capture_logs() as logs:
            obs = monitor.check([INSTANCE_A])
            # Second check in the same state does not spam warnings
            monitor.check([INSTANCE_A])

        item = obs[INSTANCE_A]
        assert item.healthy is False
        assert item.status == "stale"
        assert [e["event"] for e in logs] == ["reconciler.recorder_status_stale"]

    def test_missing_status_file_is_reported_unhealthy(self, tmp_path: Path) -> None:
        mono, wall = _Clock(50.0), _Clock(1_000.0)
        monitor = RecorderHealthMonitor(tmp_path, freshness=Freshness(monotonic=mono, wall=wall))

        with capture_logs() as logs:
            obs = monitor.check([INSTANCE_A])
            monitor.check([INSTANCE_A])

        item = obs[INSTANCE_A]
        assert item.healthy is False
        assert item.status == "missing"
        assert [e["event"] for e in logs] == ["reconciler.recorder_status_missing"]

    @pytest.mark.parametrize(
        ("label", "raw"),
        [
            ("broken_json", "{not valid json"),
            (
                "missing_typed_recorder_block",
                json.dumps(
                    {
                        "service": "recorder",
                        "instance_id": INSTANCE_A,
                        "timestamp": 1_000.0,
                        "health": {"status": "ok", "live": True, "components": {}},
                        "activity": "recording",
                        "meta": {"recording": {"active": True}},
                    }
                ),
            ),
            (
                "wrong_instance_id",
                _status_payload(INSTANCE_B),
            ),
            (
                "wrong_service",
                HeartbeatPayload(
                    service="processor",
                    instance_id=INSTANCE_A,
                    timestamp=1_000.0,
                    health={"status": "ok", "live": True, "components": {}},
                    activity="running",
                    meta={},
                ).model_dump_json(),
            ),
        ],
    )
    def test_malformed_status_file_is_reported_unhealthy(
        self, tmp_path: Path, label: str, raw: str
    ) -> None:
        _write_status(tmp_path, INSTANCE_A, raw, mtime_s=1_000.0)
        mono, wall = _Clock(50.0), _Clock(1_000.0)
        monitor = RecorderHealthMonitor(tmp_path, freshness=Freshness(monotonic=mono, wall=wall))

        with capture_logs() as logs:
            obs = monitor.check([INSTANCE_A])

        item = obs[INSTANCE_A]
        assert item.healthy is False, label
        assert item.status == "malformed", label
        assert any(e["event"] == "reconciler.recorder_status_malformed" for e in logs), label

    def test_stopped_status_never_goes_stale_and_reports_reason(self, tmp_path: Path) -> None:
        golden = (STATUS_EXAMPLES / "valid_recorder_rust_stopped.json").read_text(encoding="utf-8")
        beat = HeartbeatPayload.model_validate_json(golden)
        _write_status(tmp_path, beat.instance_id, golden, mtime_s=100.0)

        mono, wall = _Clock(50.0), _Clock(10_000.0)
        monitor = RecorderHealthMonitor(tmp_path, freshness=Freshness(monotonic=mono, wall=wall))
        obs = monitor.check([beat.instance_id])

        item = obs[beat.instance_id]
        assert item.healthy is False
        assert item.status == "stopped"
        assert item.reason == "stall"

    def test_standby_and_config_rejected_states(self, tmp_path: Path) -> None:
        _write_status(
            tmp_path,
            INSTANCE_A,
            _status_payload(INSTANCE_A, state="standby", reason="device_missing"),
            mtime_s=1_000.0,
        )
        _write_status(
            tmp_path,
            INSTANCE_B,
            _status_payload(INSTANCE_B, state="recording", reason="config_rejected"),
            mtime_s=1_000.0,
        )
        mono, wall = _Clock(50.0), _Clock(1_000.0)
        monitor = RecorderHealthMonitor(tmp_path, freshness=Freshness(monotonic=mono, wall=wall))
        obs = monitor.check([INSTANCE_A, INSTANCE_B])

        assert obs[INSTANCE_A].healthy is False
        assert obs[INSTANCE_A].status == "standby"
        assert obs[INSTANCE_A].reason == "device_missing"

        assert obs[INSTANCE_B].healthy is False
        assert obs[INSTANCE_B].status == "config_rejected"
        assert obs[INSTANCE_B].reason == "config_rejected"

    def test_symlink_status_file_is_reported_malformed_not_missing(self, tmp_path: Path) -> None:
        """A symlinked status.json is refused by O_NOFOLLOW and classified malformed (L4)."""
        outside = tmp_path / "outside.json"
        outside.write_text(_status_payload(INSTANCE_A), encoding="utf-8")
        inst_dir = tmp_path / INSTANCE_A
        inst_dir.mkdir(parents=True)
        (inst_dir / STATUS_FILE).symlink_to(outside)

        mono, wall = _Clock(50.0), _Clock(1_000.0)
        monitor = RecorderHealthMonitor(tmp_path, freshness=Freshness(monotonic=mono, wall=wall))
        obs = monitor.check([INSTANCE_A])

        assert obs[INSTANCE_A].healthy is False
        assert obs[INSTANCE_A].status == "malformed"

    def test_summarize_labels_awaiting_workspace_name_distinct_from_config_invalid(self) -> None:
        """L3: mic waiting for workspace name gets awaiting_workspace_name, not config_invalid."""
        healthy, details = RecorderHealthMonitor.summarize(
            {},
            failed_config_ids=[INSTANCE_A, INSTANCE_B],
            awaiting_workspace_ids=[INSTANCE_A],
        )

        assert healthy is False
        assert f"{INSTANCE_A}: awaiting_workspace_name" in details
        assert f"{INSTANCE_A}: config_invalid" not in details
        assert f"{INSTANCE_B}: config_invalid" in details

    def test_summarize_reports_changes_held_when_unknown_cards_present(self) -> None:
        """L1: unknown cards holding config changes appear in recorders health details."""
        healthy_one, details_one = RecorderHealthMonitor.summarize({}, held_unknown_cards=[2])
        assert healthy_one is False
        assert details_one == "changes held: unidentified card 2"

        healthy_two, details_two = RecorderHealthMonitor.summarize({}, held_unknown_cards=[3, 2])
        assert healthy_two is False
        assert details_two == "changes held: unidentified cards 2, 3"


class _StaticRecorders(MicrophoneStateEvaluator):
    def __init__(
        self,
        configs: list[RecorderConfig],
        *,
        failed_ids: frozenset[str] = frozenset(),
        awaiting_ids: Any = frozenset(),
    ) -> None:
        super().__init__()
        self._configs = configs
        self._failed_ids = failed_ids
        self._awaiting_ids = awaiting_ids

    async def evaluate(self, session: Any) -> list[RecorderConfig]:
        self.failed_hardware_ids = self._failed_ids
        self.awaiting_workspace_ids = self._awaiting_ids
        return list(self._configs)


class _NoWorkers(SystemWorkerEvaluator):
    async def evaluate(self, session: Any) -> list[Any]:
        return []


class _StaticWorkers(SystemWorkerEvaluator):
    def __init__(self, specs: list[Tier2ServiceSpec]) -> None:
        self._specs = specs

    async def evaluate(self, session: Any) -> list[Tier2ServiceSpec]:
        return list(self._specs)


def _worker_spec(name: str = "silvasonic-birdnet", service: str = "birdnet") -> Tier2ServiceSpec:
    return Tier2ServiceSpec(
        image=f"localhost/silvasonic_{service}:latest",
        name=name,
        network="silvasonic-net",
        labels={
            "io.silvasonic.owner": "controller",
            "io.silvasonic.service": service,
            "io.silvasonic.device_id": service,
        },
        memory_limit="512m",
        cpu_limit=1.0,
        oom_score_adj=500,
    )


@pytest.mark.unit
class TestReconcilerNeverCallsPodmanForRecorder:
    """Decisions 1 & 2: write configs, read status, never call Podman for Recorder."""

    async def test_reconciler_writes_config_reports_health_and_makes_no_podman_recorder_call(
        self, tmp_path: Path
    ) -> None:
        config_dir = tmp_path / "config" / "recorder"
        runtime_dir = tmp_path / "runtime"
        runtime_dir.mkdir()

        mic = Microphone(
            hardware_id=INSTANCE_A,
            name="UltraMic",
            serial_number="00000000CAFE",
            model="UltraMic",
            connection_state="connected",
            enrollment_state="enrolled",
            enabled=True,
            profile_slug="ultramic_384_evo",
            workspace_name="ultramic-384-evo-cafe",
            hardware={
                "usb_vendor_id": "0869",
                "usb_product_id": "0389",
                "usb_serial": "00000000CAFE",
                "usb_bus_path": "1-1.2",
                "alsa_device": "hw:2,0",
            },
        )
        profile = MicProfileDB(
            slug="ultramic_384_evo",
            name="UltraMic",
            config={
                "audio": {"sample_rate_hz": 384_000, "channels": 1, "sample_format": "S16LE"},
                "processing": {"gain_db": 12.0},
                "stream": {
                    "raw_enabled": True,
                    "processed_enabled": True,
                    "segment_duration_s": 10,
                },
            },
        )
        cfg = build_recorder_config(mic, profile)

        # Even if Podman lists an old/foreign recorder container, the Controller must NOT touch it.
        mgr = MagicMock()
        mgr.list_managed.return_value = [
            {
                "name": "silvasonic-recorder-legacy",
                "status": "running",
                "labels": {
                    "io.silvasonic.service": "recorder",
                    "io.silvasonic.device_id": INSTANCE_A,
                },
            }
        ]
        mgr.sync_state.return_value = set()

        redis = AsyncMock()
        redis.get = AsyncMock(return_value=None)
        redis.aclose = AsyncMock()

        health = HealthMonitor()
        loop = ReconciliationLoop(
            mgr,
            hardware_evaluator=_StaticRecorders([cfg]),
            sys_evaluator=_NoWorkers(),
            recorder_config_store=RecorderConfigStore(config_dir),
            runtime_path=runtime_dir,
            interval=1.0,
            redis_url="redis://fake:6379/0",
        )
        loop.set_health(health)

        with (
            patch("silvasonic.controller.reconciler.get_session") as mock_session,
            patch(
                "silvasonic.core.redis.get_redis_connection",
                new_callable=AsyncMock,
                return_value=redis,
            ),
            patch(
                "silvasonic.controller.reconciler.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=lambda fn, *a, **kw: fn(*a, **kw),
            ),
        ):
            mock_session.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
            mock_session.return_value.__aexit__ = AsyncMock()

            # Cycle 1: status file missing -> reported unhealthy, config written, zero Podman ops
            await loop._reconcile_once()

            assert (config_dir / f"{INSTANCE_A}.json").is_file()
            rec_comp = health.get_status()["components"]["recorders"]
            assert rec_comp["healthy"] is False
            assert rec_comp["required"] is False
            assert "missing" in rec_comp["details"]

            # Never passed any recorder spec or container to sync_state or stop_and_remove
            desired_arg, actual_arg = mgr.sync_state.call_args.args
            assert desired_arg == []
            assert actual_arg == []
            mgr.start.assert_not_called()
            mgr.stop.assert_not_called()
            mgr.remove.assert_not_called()
            mgr.stop_and_remove.assert_not_called()
            # Never asked Redis for a Recorder heartbeat
            redis.get.assert_not_called()

            # Cycle 2: fresh recording status appears -> healthy, still zero Podman ops
            _write_status(
                runtime_dir,
                INSTANCE_A,
                _status_payload(INSTANCE_A),
                mtime_s=os.path.getmtime(config_dir / f"{INSTANCE_A}.json"),
            )
            await loop._reconcile_once()
            rec_comp2 = health.get_status()["components"]["recorders"]
            assert rec_comp2["healthy"] is True
            assert "1 recording" in rec_comp2["details"]
            mgr.stop_and_remove.assert_not_called()
            redis.get.assert_not_called()

    async def test_reconciler_still_syncs_workers_when_config_store_raises(
        self, tmp_path: Path
    ) -> None:
        """An unexpected config-store error must not abort worker reconciliation (Finding 2)."""
        runtime_dir = tmp_path / "runtime"
        runtime_dir.mkdir()
        worker = _worker_spec()

        failing_store = MagicMock(spec=RecorderConfigStore)
        failing_store.sync.side_effect = OSError(errno.ENOSPC, "No space left on device")

        mgr = MagicMock()
        mgr.list_managed.return_value = []
        mgr.sync_state.return_value = set()

        health = HealthMonitor()
        loop = ReconciliationLoop(
            mgr,
            hardware_evaluator=_StaticRecorders([]),
            sys_evaluator=_StaticWorkers([worker]),
            recorder_config_store=failing_store,
            runtime_path=runtime_dir,
            interval=1.0,
        )
        loop.set_health(health)

        with (
            patch("silvasonic.controller.reconciler.get_session") as mock_session,
            patch(
                "silvasonic.controller.reconciler.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=lambda fn, *a, **kw: fn(*a, **kw),
            ),
        ):
            mock_session.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
            mock_session.return_value.__aexit__ = AsyncMock()

            await loop._reconcile_once()

        mgr.sync_state.assert_called_once_with([worker], [])
        rec_comp = health.get_status()["components"]["recorders"]
        assert rec_comp["healthy"] is False
        assert "No space left on device" in rec_comp["details"]

    async def test_recorders_health_is_unhealthy_when_config_write_fails_for_a_microphone(
        self, tmp_path: Path
    ) -> None:
        """A failed config write marks recorders unhealthy while still syncing workers."""
        config_dir = tmp_path / "config" / "recorder"
        runtime_dir = tmp_path / "runtime"
        runtime_dir.mkdir()

        mic = Microphone(
            hardware_id=INSTANCE_A,
            name="UltraMic",
            serial_number="00000000CAFE",
            model="UltraMic",
            connection_state="connected",
            enrollment_state="enrolled",
            enabled=True,
            profile_slug="ultramic_384_evo",
            workspace_name="ultramic-384-evo-cafe",
            hardware={
                "usb_vendor_id": "0869",
                "usb_product_id": "0389",
                "usb_serial": "00000000CAFE",
                "alsa_device": "hw:2,0",
            },
        )
        profile_v1 = MicProfileDB(
            slug="ultramic_384_evo",
            name="UltraMic",
            config={"audio": {"sample_rate_hz": 48_000}, "processing": {"gain_db": 0.0}},
        )
        profile_v2 = MicProfileDB(
            slug="ultramic_384_evo",
            name="UltraMic",
            config={"audio": {"sample_rate_hz": 48_000}, "processing": {"gain_db": 18.0}},
        )
        store = RecorderConfigStore(config_dir)
        store.sync([build_recorder_config(mic, profile_v1)])
        _write_status(
            runtime_dir,
            INSTANCE_A,
            _status_payload(INSTANCE_A),
            mtime_s=os.path.getmtime(config_dir / f"{INSTANCE_A}.json"),
        )

        worker = _worker_spec()
        mgr = MagicMock()
        mgr.list_managed.return_value = []
        mgr.sync_state.return_value = set()

        health = HealthMonitor()
        loop = ReconciliationLoop(
            mgr,
            hardware_evaluator=_StaticRecorders([build_recorder_config(mic, profile_v2)]),
            sys_evaluator=_StaticWorkers([worker]),
            recorder_config_store=store,
            runtime_path=runtime_dir,
            interval=1.0,
        )
        loop.set_health(health)

        with (
            patch("silvasonic.controller.reconciler.get_session") as mock_session,
            patch(
                "silvasonic.controller.reconciler.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=lambda fn, *a, **kw: fn(*a, **kw),
            ),
            patch(
                "silvasonic.controller.recorder_config.tempfile.NamedTemporaryFile",
                side_effect=OSError(errno.ENOSPC, "No space left on device"),
            ),
        ):
            mock_session.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
            mock_session.return_value.__aexit__ = AsyncMock()

            await loop._reconcile_once()

        mgr.sync_state.assert_called_once_with([worker], [])
        rec_comp = health.get_status()["components"]["recorders"]
        assert rec_comp["healthy"] is False
        assert INSTANCE_A in rec_comp["details"]

    async def test_recorders_health_is_unhealthy_when_evaluator_has_failed_hardware_ids(
        self, tmp_path: Path
    ) -> None:
        """An enabled microphone whose config could not be built must mark recorders unhealthy."""
        config_dir = tmp_path / "config" / "recorder"
        runtime_dir = tmp_path / "runtime"
        runtime_dir.mkdir()

        mgr = MagicMock()
        mgr.list_managed.return_value = []
        mgr.sync_state.return_value = set()

        health = HealthMonitor()
        loop = ReconciliationLoop(
            mgr,
            hardware_evaluator=_StaticRecorders([], failed_ids=frozenset({INSTANCE_A})),
            sys_evaluator=_NoWorkers(),
            recorder_config_store=RecorderConfigStore(config_dir),
            runtime_path=runtime_dir,
            interval=1.0,
        )
        loop.set_health(health)

        with (
            patch("silvasonic.controller.reconciler.get_session") as mock_session,
            patch(
                "silvasonic.controller.reconciler.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=lambda fn, *a, **kw: fn(*a, **kw),
            ),
        ):
            mock_session.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
            mock_session.return_value.__aexit__ = AsyncMock()

            await loop._reconcile_once()

        rec_comp = health.get_status()["components"]["recorders"]
        assert rec_comp["healthy"] is False
        assert INSTANCE_A in rec_comp["details"]

    async def test_unclaimed_workspace_name_reports_awaiting_workspace_name_not_config_invalid(
        self, tmp_path: Path
    ) -> None:
        """L3: real evaluator + reconciler report awaiting_workspace_name and preserve K-01."""
        config_dir = tmp_path / "config" / "recorder"
        config_dir.mkdir(parents=True)
        existing_cfg = config_dir / f"{INSTANCE_A}.json"
        existing_cfg.write_text('{"revision": 1}\n', encoding="utf-8")
        runtime_dir = tmp_path / "runtime"
        runtime_dir.mkdir()

        mic = Microphone(
            hardware_id=INSTANCE_A,
            name="UltraMic",
            serial_number="00000000CAFE",
            model="UltraMic",
            connection_state="connected",
            enrollment_state="enrolled",
            enabled=True,
            profile_slug="ultramic_384_evo",
            workspace_name=None,
            hardware={
                "usb_vendor_id": "0869",
                "usb_product_id": "0389",
                "usb_serial": "00000000CAFE",
                "usb_bus_path": "1-1.2",
                "alsa_device": "hw:2,0",
            },
        )
        profile = MicProfileDB(
            slug="ultramic_384_evo",
            name="UltraMic",
            config={
                "audio": {"sample_rate_hz": 384_000, "channels": 1, "sample_format": "S16LE"},
                "processing": {"gain_db": 12.0},
                "stream": {
                    "raw_enabled": True,
                    "processed_enabled": True,
                    "segment_duration_s": 10,
                },
            },
        )

        class _FakeSession:
            async def execute(self, _stmt: Any) -> Any:
                res = MagicMock()
                res.scalars.return_value.all.return_value = [mic]
                return res

            async def get(self, _model: Any, slug: str) -> Any:
                return profile if slug == profile.slug else None

        mgr = MagicMock()
        mgr.list_managed.return_value = []
        mgr.sync_state.return_value = set()

        health = HealthMonitor()
        loop = ReconciliationLoop(
            mgr,
            hardware_evaluator=MicrophoneStateEvaluator(),
            sys_evaluator=_NoWorkers(),
            recorder_config_store=RecorderConfigStore(config_dir),
            runtime_path=runtime_dir,
            interval=1.0,
        )
        loop.set_health(health)

        with (
            patch("silvasonic.controller.reconciler.get_session") as mock_session,
            patch(
                "silvasonic.controller.reconciler.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=lambda fn, *a, **kw: fn(*a, **kw),
            ),
        ):
            mock_session.return_value.__aenter__ = AsyncMock(return_value=_FakeSession())
            mock_session.return_value.__aexit__ = AsyncMock()

            await loop._reconcile_once()

        # K-01 preservation still holds while awaiting workspace name.
        assert existing_cfg.is_file()
        rec_comp = health.get_status()["components"]["recorders"]
        assert rec_comp["healthy"] is False
        assert f"{INSTANCE_A}: awaiting_workspace_name" in rec_comp["details"]
        assert "config_invalid" not in rec_comp["details"]

    async def test_legacy_recorder_container_ignored_when_redis_url_is_none(
        self, tmp_path: Path
    ) -> None:
        """With Redis disabled, legacy Recorder containers are still filtered before sync_state."""
        config_dir = tmp_path / "config" / "recorder"
        runtime_dir = tmp_path / "runtime"
        runtime_dir.mkdir()

        worker_spec = _worker_spec()
        legacy_recorder = {
            "name": "silvasonic-recorder-legacy",
            "status": "running",
            "labels": {
                "io.silvasonic.service": "recorder",
                "io.silvasonic.device_id": INSTANCE_A,
            },
        }
        running_worker = {
            "name": worker_spec.name,
            "status": "running",
            "labels": {
                **worker_spec.labels,
                "io.silvasonic.config_hash": worker_spec.config_hash,
            },
        }

        mgr = MagicMock()
        mgr.list_managed.return_value = [legacy_recorder, running_worker]
        mgr.sync_state.return_value = set()

        loop = ReconciliationLoop(
            mgr,
            hardware_evaluator=_StaticRecorders([]),
            sys_evaluator=_StaticWorkers([worker_spec]),
            recorder_config_store=RecorderConfigStore(config_dir),
            runtime_path=runtime_dir,
            interval=1.0,
            redis_url=None,
        )

        with (
            patch("silvasonic.controller.reconciler.get_session") as mock_session,
            patch(
                "silvasonic.controller.reconciler.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=lambda fn, *a, **kw: fn(*a, **kw),
            ),
        ):
            mock_session.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
            mock_session.return_value.__aexit__ = AsyncMock()

            await loop._reconcile_once()

        mgr.sync_state.assert_called_once_with([worker_spec], [running_worker])
        mgr.stop_and_remove.assert_not_called()

    async def test_legacy_recorder_container_logs_warning_once_on_change(
        self, tmp_path: Path
    ) -> None:
        """Ignoring a legacy Recorder container logs a warning once on change (L3)."""
        config_dir = tmp_path / "config" / "recorder"
        runtime_dir = tmp_path / "runtime"
        runtime_dir.mkdir()

        legacy_recorder = {
            "name": "silvasonic-recorder-legacy",
            "status": "running",
            "labels": {
                "io.silvasonic.service": "recorder",
                "io.silvasonic.device_id": INSTANCE_A,
            },
        }
        mgr = MagicMock()
        mgr.list_managed.return_value = [legacy_recorder]
        mgr.sync_state.return_value = set()

        loop = ReconciliationLoop(
            mgr,
            hardware_evaluator=_StaticRecorders([]),
            sys_evaluator=_NoWorkers(),
            recorder_config_store=RecorderConfigStore(config_dir),
            runtime_path=runtime_dir,
            interval=1.0,
            redis_url=None,
        )

        with (
            patch("silvasonic.controller.reconciler.get_session") as mock_session,
            patch(
                "silvasonic.controller.reconciler.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=lambda fn, *a, **kw: fn(*a, **kw),
            ),
            capture_logs() as logs,
        ):
            mock_session.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
            mock_session.return_value.__aexit__ = AsyncMock()

            await loop._reconcile_once()
            await loop._reconcile_once()

            mgr.list_managed.return_value = []
            await loop._reconcile_once()

        warn_events = [
            e for e in logs if e["event"] == "reconciler.legacy_recorder_containers_ignored"
        ]
        assert len(warn_events) == 1
        assert warn_events[0]["containers"] == ["silvasonic-recorder-legacy"]
        gone_events = [
            e for e in logs if e["event"] == "reconciler.legacy_recorder_containers_gone"
        ]
        assert len(gone_events) == 1

    async def test_reconciler_reads_awaiting_workspace_ids_directly(self, tmp_path: Path) -> None:
        """R11 (F2): awaiting_workspace_ids is read directly (non-set iterables preserved)."""
        config_dir = tmp_path / "config" / "recorder"
        runtime_dir = tmp_path / "runtime"
        mgr = MagicMock()
        mgr.list_managed.return_value = []
        mgr.sync_state.return_value = set()

        health = HealthMonitor()
        loop = ReconciliationLoop(
            mgr,
            hardware_evaluator=_StaticRecorders(
                [],
                failed_ids=frozenset({INSTANCE_A}),
                awaiting_ids=(INSTANCE_A,),
            ),
            sys_evaluator=_NoWorkers(),
            recorder_config_store=RecorderConfigStore(config_dir),
            runtime_path=runtime_dir,
            interval=1.0,
            redis_url=None,
        )
        loop.set_health(health)

        with (
            patch("silvasonic.controller.reconciler.get_session") as mock_session,
            patch(
                "silvasonic.controller.reconciler.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=lambda fn, *a, **kw: fn(*a, **kw),
            ),
        ):
            mock_session.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
            mock_session.return_value.__aexit__ = AsyncMock()
            await loop._reconcile_once()

        status = health.get_status()["components"]["recorders"]
        assert status["healthy"] is False
        assert f"{INSTANCE_A}: awaiting_workspace_name" in status["details"]
        assert f"{INSTANCE_A}: config_invalid" not in status["details"]
