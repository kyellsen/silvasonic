"""Who restarts an ended container: Podman for a Recorder, the reconciler only for a worker.

A Recorder keeps ``on-failure`` with ``RECORDER_RESTART_MAX_RETRIES``, so it
comes back even while the Controller is down.  A worker has ``no``: Podman's
immediate restarts would hide its short runs from the start backoff
(``start_backoff.py``).  Checked on the real factories, not on specs made by
hand.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import (
    RestartPolicy,
    Tier2ServiceSpec,
    build_recorder_spec,
    build_worker_spec,
)
from silvasonic.controller.worker_registry import SYSTEM_WORKERS

_ENV = {
    "SILVASONIC_NETWORK": "test-net",
    "SILVASONIC_WORKSPACE_PATH": "/mnt/workspace",
    "SILVASONIC_REDIS_URL": "redis://test:6379/0",
}


def _recorder_spec() -> Tier2ServiceSpec:
    microphone = MagicMock()
    microphone.hardware_id = "0869-0389-00000000034F"
    microphone.hardware = {"alsa_device": "hw:2,0", "usb_serial": "00000000034F"}
    profile = MagicMock()
    profile.slug = "ultramic_384_evo"
    profile.config = {"audio": {"sample_rate_hz": 384000, "channels": 1}}
    return build_recorder_spec(microphone, profile)


@pytest.mark.unit
class TestRestartPolicies:
    @patch.dict("os.environ", _ENV)
    def test_a_recorder_keeps_on_failure(self) -> None:
        spec = _recorder_spec()
        assert spec.restart_policy == RestartPolicy(name="on-failure", max_retry_count=5)
        kwargs = ContainerManager._build_run_kwargs(spec)
        assert kwargs["restart_policy"] == {"Name": "on-failure", "MaximumRetryCount": 5}

    @patch.dict("os.environ", {**_ENV, "SILVASONIC_RECORDER_RESTART_MAX_RETRIES": "3"})
    def test_the_recorders_retries_follow_the_setting(self) -> None:
        assert _recorder_spec().restart_policy.max_retry_count == 3

    @patch.dict("os.environ", _ENV)
    def test_a_worker_is_not_restarted_by_podman(self) -> None:
        for worker in SYSTEM_WORKERS:
            spec = build_worker_spec(worker)
            assert spec.restart_policy == RestartPolicy(name="no", max_retry_count=0), worker.name
            kwargs = ContainerManager._build_run_kwargs(spec)
            assert kwargs["restart_policy"] == {"Name": "no", "MaximumRetryCount": 0}

    @patch.dict("os.environ", _ENV)
    def test_the_policy_is_part_of_the_config_hash(self) -> None:
        """A worker created with ``on-failure`` drifts, so the reconciler recreates it once."""
        for worker in SYSTEM_WORKERS:
            spec = build_worker_spec(worker)
            before = spec.model_copy(
                update={"restart_policy": RestartPolicy(name="on-failure", max_retry_count=5)}
            )
            assert before.config_hash != spec.config_hash, worker.name
