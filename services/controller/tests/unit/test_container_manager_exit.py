"""``start()`` logs why the container it replaces ended, and never lets that stop it."""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any
from unittest.mock import MagicMock

import pytest
from podman.errors import NotFound
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.controller.podman_client import exit_reason
from structlog.testing import capture_logs


def _spec() -> Tier2ServiceSpec:
    return Tier2ServiceSpec(
        image="localhost/silvasonic_bats:latest",
        name="silvasonic-bats",
        network="silvasonic-net",
        memory_limit="512m",
        cpu_limit=1.0,
        oom_score_adj=500,
    )


class _Containers:
    """One exited container with the given inspect data; ``run`` makes a new one.

    ``run`` stands in for the client's ``create_and_start``.
    """

    def __init__(self, attrs: Any) -> None:
        self.dead = MagicMock()
        self.dead.id = "dead"
        self.dead.name = "silvasonic-bats"
        self.dead.attrs = attrs
        self.dead.labels = {}
        self.removed = False
        self.runs = 0

        def _remove(force: bool = False) -> None:
            self.removed = True

        self.dead.remove.side_effect = _remove

    def get(self, name: str) -> Any:
        if self.removed:
            raise NotFound(name)
        return self.dead

    def run(self, **kwargs: Any) -> Any:
        self.runs += 1
        new = MagicMock()
        new.id = "new"
        new.name = kwargs["name"]
        new.attrs = {"State": "running"}
        new.labels = {}
        return new


def _start(
    attrs: Any,
) -> tuple[_Containers, list[MutableMapping[str, Any]], dict[str, object] | None]:
    containers = _Containers(attrs)
    client = MagicMock()
    client.is_connected = True
    client.containers = containers
    client.create_and_start = containers.run
    with capture_logs() as logs:
        result = ContainerManager(client).start(_spec())
    return containers, logs, result


def _replaced(logs: list[MutableMapping[str, Any]]) -> MutableMapping[str, Any]:
    (entry,) = [e for e in logs if e["event"] == "container_manager.start.replacing_exited"]
    return entry


@pytest.mark.unit
class TestExitReason:
    def test_an_oom_kill_is_named(self) -> None:
        """The full inspect data says 137 and OOMKilled; the log line carries both."""
        containers, logs, result = _start(
            {"State": {"Status": "exited", "ExitCode": 137, "OOMKilled": True}}
        )
        entry = _replaced(logs)
        assert entry["exit_code"] == 137
        assert entry["oom_killed"] is True
        assert containers.runs == 1
        assert result is not None

    @pytest.mark.parametrize(
        "attrs",
        [
            {"State": "exited"},  # sparse data: no reason to read
            {"State": {"Status": "exited", "ExitCode": "137", "OOMKilled": "yes"}},
            {"State": {"Status": "exited"}},
        ],
    )
    def test_an_unreadable_reason_is_left_out_and_the_start_goes_on(self, attrs: Any) -> None:
        """What cannot be read is not logged; the container is replaced all the same."""
        containers, logs, result = _start(attrs)
        entry = _replaced(logs)
        assert "exit_code" not in entry
        assert "oom_killed" not in entry
        assert containers.removed
        assert containers.runs == 1
        assert result is not None

    def test_inspect_data_that_raises_never_raises(self) -> None:
        """Even attrs that fail on access yield no reason rather than an error."""
        broken = MagicMock()
        broken.attrs.get.side_effect = RuntimeError("broken")
        assert exit_reason(broken) == {}
