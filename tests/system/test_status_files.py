"""System tests: status files in a real runtime directory (ADR-0041, ADR-0042, ADR-0051).

Native Rust Recorder (no Podman required): writes ``<runtime>/<id>/status.json``
with a typed ``recorder`` block; both the Station API's ``FileStatusSource``
and the Controller's ``RecorderHealthMonitor`` read it; deleting the entire
runtime directory under the running binary never interrupts recording or
removes its config file.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
from silvasonic.api.heartbeats import FileStatusSource
from silvasonic.controller.recorder_health import RecorderHealthMonitor
from silvasonic.core.runtime_status import STATUS_FILE
from silvasonic.core.schemas.status import HeartbeatPayload
from silvasonic.test_utils.recorder_binary import NativeRecorderProcess

from ._system_helpers import count_audio_segments, wait_for_segments
from .conftest import TEST_RUN_ID

pytestmark = [
    pytest.mark.system,
    pytest.mark.asyncio,
]


@pytest.mark.timeout(120)
class TestNativeRecorderStatusFiles:
    """Native Rust Recorder writes typed status.json; losing runtime dir never stops capture."""

    async def test_file_appears_is_read_by_api_and_controller_and_loss_stops_nothing(
        self,
        tmp_path: Path,
        native_recorder: Callable[..., NativeRecorderProcess],
    ) -> None:
        """Status file is read by API and Controller; deleting runtime dir stops no capture."""
        instance = f"0869-0389-STAT{TEST_RUN_ID.upper()}"
        runtime = tmp_path / "runtime"
        data_root = tmp_path / "data"

        recorder = native_recorder(
            instance_id=instance,
            workspace_name=f"status-ws-{TEST_RUN_ID}",
            data_root=data_root,
            runtime_root=runtime,
            serial=f"STAT{TEST_RUN_ID.upper()}",
            sample_rate_hz=48_000,
            channels=1,
            processed_enabled=True,
            segment_duration_s=1,
            output_format="flac",
            fast_mock=False,
        )

        beat = recorder.wait_for_state("recording", timeout=15.0)
        assert beat.service == "recorder"
        assert beat.instance_id == instance
        assert beat.recorder is not None
        assert beat.recorder.state == "recording"

        # 1. File validates directly as HeartbeatPayload with typed recorder block.
        status_file = runtime / instance / STATUS_FILE
        assert status_file.is_file()
        parsed = HeartbeatPayload.model_validate_json(status_file.read_bytes())
        assert (parsed.service, parsed.instance_id) == ("recorder", instance)
        assert parsed.recorder is not None

        # 2. Station API's FileStatusSource reports the native Recorder.
        reader = FileStatusSource(runtime)
        heartbeats = await reader.read()
        assert heartbeats.available
        assert [b.instance_id for b in heartbeats.of_service("recorder")] == [instance]

        # 3. Controller's RecorderHealthMonitor observes it as healthy.
        monitor = RecorderHealthMonitor(runtime)
        obs = monitor.check([instance])[instance]
        assert obs.healthy is True
        assert obs.status == "recording"

        # Wait for baseline promoted segment before deleting runtime dir.
        wait_for_segments(recorder.raw_dir, min_count=1, timeout=15.0, poll_interval=0.2)
        before_segments = count_audio_segments(recorder.raw_dir)

        # 4. Delete the entire runtime directory under the running native Recorder.
        shutil.rmtree(runtime)

        # 5. API reader and Controller health monitor report the outage cleanly without
        #    raising, while the native Recorder keeps running and promoting segments!
        assert not (await reader.read()).available
        obs_missing = monitor.check([instance])[instance]
        assert obs_missing.healthy is False
        assert obs_missing.status == "missing"
        assert recorder.config_path.is_file(), "Config file must stay untouched"

        wait_for_segments(
            recorder.raw_dir, min_count=before_segments + 1, timeout=15.0, poll_interval=0.2
        )
        assert recorder.is_running, "Losing runtime directory must never stop the native Recorder"
        assert recorder.stop(timeout=15.0) == 0
