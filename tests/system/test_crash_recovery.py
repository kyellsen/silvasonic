"""System tests: Crash Recovery & Multi-Instance (Phase 6).

Verifies the Tier 2 container crash-recovery guarantees from ADR-0013 §2.4:

1. Tier 2 worker containers survive Controller disconnect / crash.
2. A restarted Controller adopts existing containers via label query.
3. Multiple managed instances run concurrently with isolated labels.
4. Reconciliation restarts a killed worker container.
5. Graceful shutdown stops all managed Tier 2 containers.

These tests require a running Podman socket on the host and use the
lightweight ``redis:8-alpine`` image as a stand-in worker container.
Tests are **skipped** when the Podman socket is unavailable.
"""

from __future__ import annotations

import contextlib
import subprocess
import time
from pathlib import Path

import pytest
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.podman_client import SilvasonicPodmanClient

from .conftest import (
    PODMAN_SOCKET,
    SOCKET_AVAILABLE,
    TEST_RUN_ID,
    make_worker_test_spec,
)

pytestmark = [
    pytest.mark.system,
]


@pytest.mark.skipif(
    not SOCKET_AVAILABLE,
    reason=f"Podman socket not found at {PODMAN_SOCKET}",
)
@pytest.mark.timeout(60)
class TestCrashRecovery:
    """Verify Tier 2 container crash recovery guarantees from ADR-0013 §2.4."""

    def test_start_replaces_exited_container(
        self,
        tmp_path: Path,
        system_network: str,
    ) -> None:
        """Regression: start() must replace exited containers (crash-loop fix)."""
        container_name = f"silvasonic-birdnet-exited-test-{TEST_RUN_ID}"
        workspace = tmp_path / "worker" / "exited-test"
        workspace.mkdir(parents=True, exist_ok=True)
        spec = make_worker_test_spec(
            container_name,
            "exited-test-worker",
            workspace,
            network=system_network,
        )

        client = SilvasonicPodmanClient(socket_path=PODMAN_SOCKET, max_retries=2, retry_delay=0.5)
        client.connect()

        try:
            mgr = ContainerManager(client, owner_profile=f"controller-test-{TEST_RUN_ID}")

            info = mgr.start(spec)
            assert info is not None, "start() should return container info"
            original_id = info.get("id")

            result = subprocess.run(
                ["podman", "kill", container_name],
                capture_output=True,
            )
            assert result.returncode == 0, f"podman kill failed: {result.stderr.decode()}"
            time.sleep(1)

            exited = mgr.get(container_name)
            assert exited is not None, "Container should still exist after kill"
            assert exited.get("status") == "exited", (
                f"Container should be exited, got status={exited.get('status')}"
            )

            restarted = mgr.start(spec)
            assert restarted is not None, "start() should return new container info"
            assert restarted.get("id") != original_id, (
                "start() must create a new container, not return the dead one"
            )

            mgr.stop(container_name)
            mgr.remove(container_name)
        finally:
            with contextlib.suppress(Exception):
                client.containers.get(container_name).remove(force=True)
            client.close()

    def test_worker_survives_controller_disconnect(
        self,
        tmp_path: Path,
        system_network: str,
    ) -> None:
        """Tier 2 container keeps running after Controller disconnects (US-C02 §4)."""
        container_name = f"silvasonic-birdnet-crash-test-{TEST_RUN_ID}"
        workspace = tmp_path / "worker" / "crash-test"
        workspace.mkdir(parents=True, exist_ok=True)
        spec = make_worker_test_spec(
            container_name,
            "crash-test-worker",
            workspace,
            network=system_network,
        )

        client1 = SilvasonicPodmanClient(socket_path=PODMAN_SOCKET, max_retries=2, retry_delay=0.5)
        client1.connect()
        try:
            mgr1 = ContainerManager(client1, owner_profile=f"controller-test-{TEST_RUN_ID}")
            info = mgr1.start(spec)
            assert info is not None, "start() should return container info"
            original_id = info.get("id")
        finally:
            client1.close()

        client2 = SilvasonicPodmanClient(socket_path=PODMAN_SOCKET, max_retries=2, retry_delay=0.5)
        client2.connect()
        try:
            mgr2 = ContainerManager(client2, owner_profile=f"controller-test-{TEST_RUN_ID}")
            surviving = mgr2.get(container_name)

            assert surviving is not None, "Container should still exist after Controller disconnect"
            assert surviving.get("id") == original_id, (
                "Container ID should be unchanged (same container)"
            )

            mgr2.stop(container_name)
            mgr2.remove(container_name)
            assert mgr2.get(container_name) is None, "Container should be removed"
        finally:
            with contextlib.suppress(Exception):
                client2.containers.get(container_name).remove(force=True)
            client2.close()

    def test_reconciliation_adopts_existing_container(
        self,
        tmp_path: Path,
        system_network: str,
    ) -> None:
        """Restarted Controller adopts existing containers without restarting them (US-C02 §3)."""
        container_name = f"silvasonic-birdnet-adopt-test-{TEST_RUN_ID}"
        workspace = tmp_path / "worker" / "adopt-test"
        workspace.mkdir(parents=True, exist_ok=True)
        spec = make_worker_test_spec(
            container_name,
            "adopt-test-worker",
            workspace,
            network=system_network,
        )

        client = SilvasonicPodmanClient(socket_path=PODMAN_SOCKET, max_retries=2, retry_delay=0.5)
        client.connect()

        try:
            mgr1 = ContainerManager(client, owner_profile=f"controller-test-{TEST_RUN_ID}")
            info = mgr1.start(spec)
            assert info is not None
            original_id = info.get("id")

            mgr2 = ContainerManager(client, owner_profile=f"controller-test-{TEST_RUN_ID}")

            actual = mgr2.list_managed()
            actual_names = [str(c.get("name", "")) for c in actual]
            assert container_name in actual_names, (
                f"Container '{container_name}' should appear in list_managed()"
            )

            mgr2.sync_state(desired=[spec], actual=actual)

            after = mgr2.get(container_name)
            assert after is not None
            assert after.get("id") == original_id, (
                "Container must NOT be restarted — same ID expected"
            )

            mgr2.stop(container_name)
            mgr2.remove(container_name)
        finally:
            with contextlib.suppress(Exception):
                client.containers.get(container_name).remove(force=True)
            client.close()

    def test_multi_instance_isolated_labels(
        self,
        tmp_path: Path,
        system_network: str,
    ) -> None:
        """Multiple managed worker instances run concurrently with unique labels."""
        names = [
            f"silvasonic-birdnet-multi-test-a-{TEST_RUN_ID}",
            f"silvasonic-birdnet-multi-test-b-{TEST_RUN_ID}",
        ]
        instance_ids = ["multi-worker-aaa", "multi-worker-bbb"]
        specs = []
        for name, instance_id in zip(names, instance_ids, strict=True):
            workspace = tmp_path / "worker" / name
            workspace.mkdir(parents=True, exist_ok=True)
            specs.append(
                make_worker_test_spec(
                    name,
                    instance_id,
                    workspace,
                    network=system_network,
                )
            )

        client = SilvasonicPodmanClient(socket_path=PODMAN_SOCKET, max_retries=2, retry_delay=0.5)
        client.connect()

        try:
            mgr = ContainerManager(client, owner_profile=f"controller-test-{TEST_RUN_ID}")

            for spec in specs:
                info = mgr.start(spec)
                assert info is not None, f"start() failed for {spec.name}"

            managed = mgr.list_managed()
            managed_names = [str(c.get("name", "")) for c in managed]
            for name in names:
                assert name in managed_names, f"'{name}' not in managed list: {managed_names}"

            for name, expected_id in zip(names, instance_ids, strict=True):
                info = mgr.get(name)
                assert info is not None
                labels = info.get("labels", {})
                assert isinstance(labels, dict)
                assert labels.get("io.silvasonic.device_id") == expected_id
                assert labels.get("io.silvasonic.service") == "birdnet"
                assert labels.get("io.silvasonic.owner") == f"controller-test-{TEST_RUN_ID}"

            for name in names:
                mgr.stop(name)
                mgr.remove(name)

            for name in names:
                assert mgr.get(name) is None, f"'{name}' should be removed"
        finally:
            for name in names:
                with contextlib.suppress(Exception):
                    client.containers.get(name).remove(force=True)
            client.close()

    def test_reconcile_restarts_killed_worker(
        self,
        tmp_path: Path,
        system_network: str,
    ) -> None:
        """Reconciliation restarts a managed worker container that was killed externally."""
        names = [
            f"silvasonic-birdnet-kill-test-a-{TEST_RUN_ID}",
            f"silvasonic-birdnet-kill-test-b-{TEST_RUN_ID}",
        ]
        instance_ids = ["kill-worker-aaa", "kill-worker-bbb"]
        specs = []
        for name, instance_id in zip(names, instance_ids, strict=True):
            workspace = tmp_path / "worker" / name
            workspace.mkdir(parents=True, exist_ok=True)
            specs.append(
                make_worker_test_spec(
                    name,
                    instance_id,
                    workspace,
                    network=system_network,
                )
            )

        client = SilvasonicPodmanClient(socket_path=PODMAN_SOCKET, max_retries=2, retry_delay=0.5)
        client.connect()

        try:
            mgr = ContainerManager(client, owner_profile=f"controller-test-{TEST_RUN_ID}")

            original_ids = {}
            for spec in specs:
                info = mgr.start(spec)
                assert info is not None, f"start() failed for {spec.name}"
                original_ids[spec.name] = info.get("id")

            killed_name = names[0]
            result = subprocess.run(
                ["podman", "kill", killed_name],
                capture_output=True,
            )
            assert result.returncode == 0, f"podman kill failed: {result.stderr.decode()}"

            time.sleep(1)
            mgr.remove(killed_name)

            actual = mgr.list_managed()
            actual_names = [str(c.get("name", "")) for c in actual]
            assert killed_name not in actual_names, "Killed container should not be in running list"

            survivor_info = mgr.get(names[1])
            assert survivor_info is not None, "Surviving container should still exist"

            mgr.sync_state(desired=specs, actual=actual)

            restarted = mgr.get(killed_name)
            assert restarted is not None, (
                "Reconciliation should have restarted the killed container"
            )
            assert restarted.get("id") != original_ids[killed_name], (
                "Restarted container should have a new ID"
            )

            survivor = mgr.get(names[1])
            assert survivor is not None, "Surviving container should exist after reconciliation"
            if names[1] in actual_names:
                assert survivor.get("id") == original_ids[names[1]], (
                    "Surviving container should keep the same ID"
                )

            for name in names:
                mgr.stop(name)
                mgr.remove(name)
        finally:
            for name in names:
                with contextlib.suppress(Exception):
                    client.containers.get(name).remove(force=True)
            client.close()

    def test_graceful_shutdown_stops_all_containers(
        self,
        tmp_path: Path,
        system_network: str,
    ) -> None:
        """Graceful shutdown stops all managed Tier 2 worker containers (Phase 6)."""
        names = [
            f"silvasonic-birdnet-shutdown-test-a-{TEST_RUN_ID}",
            f"silvasonic-birdnet-shutdown-test-b-{TEST_RUN_ID}",
        ]
        instance_ids = ["shutdown-worker-aaa", "shutdown-worker-bbb"]
        specs = []
        for name, instance_id in zip(names, instance_ids, strict=True):
            workspace = tmp_path / "worker" / name
            workspace.mkdir(parents=True, exist_ok=True)
            specs.append(
                make_worker_test_spec(
                    name,
                    instance_id,
                    workspace,
                    network=system_network,
                )
            )

        client = SilvasonicPodmanClient(socket_path=PODMAN_SOCKET, max_retries=2, retry_delay=0.5)
        client.connect()

        try:
            mgr = ContainerManager(client, owner_profile=f"controller-test-{TEST_RUN_ID}")

            for spec in specs:
                info = mgr.start(spec)
                assert info is not None, f"start() failed for {spec.name}"

            managed = mgr.list_managed()
            managed_names = [str(c.get("name", "")) for c in managed]
            for name in names:
                assert name in managed_names, f"'{name}' not in managed list before shutdown"

            containers = mgr.list_managed()
            assert len(containers) >= 2, (
                f"Expected at least 2 managed containers, got {len(containers)}"
            )

            for container in containers:
                cname = str(container.get("name", ""))
                if cname:
                    stopped = mgr.stop(cname)
                    assert stopped is True, f"stop({cname}) should return True"

            for name in names:
                info = mgr.get(name)
                if info is not None:
                    assert info.get("status") != "running", (
                        f"'{name}' should not be running after shutdown"
                    )

            for name in names:
                mgr.remove(name)

            for name in names:
                assert mgr.get(name) is None, f"'{name}' should be removed after cleanup"
        finally:
            for name in names:
                with contextlib.suppress(Exception):
                    client.containers.get(name).remove(force=True)
            client.close()
