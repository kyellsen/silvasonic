"""Who restarts an ended Tier 2 worker container: the reconciler only.

Every Tier 2 worker container uses ``restart_policy: no``: Podman's
immediate restarts would hide its short runs from the start backoff
(``start_backoff.py``).  Checked on the real ``build_worker_spec`` factory,
not on specs made by hand.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import (
    RestartPolicy,
    build_worker_spec,
)
from silvasonic.controller.worker_registry import SYSTEM_WORKERS

_ENV = {
    "SILVASONIC_NETWORK": "test-net",
    "SILVASONIC_WORKSPACE_PATH": "/mnt/workspace",
    "SILVASONIC_REDIS_URL": "redis://test:6379/0",
}


@pytest.mark.unit
class TestRestartPolicies:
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
