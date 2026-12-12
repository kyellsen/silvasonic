"""An unknown or unfinished container is never replaced by mistake (container_manager.py).

A start that timed out can leave a container half started; it is left alone
for ``IN_PROGRESS_S`` after its creation.  An inspect that fails skips the
start; a listing that fails raises.
"""

from __future__ import annotations

import datetime
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import requests
from podman.errors import NotFound
from silvasonic.controller.container_manager import IN_PROGRESS_S, ContainerManager
from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.controller.podman_client import PodmanUnavailableError
from structlog.testing import capture_logs


def _spec(name: str, service: str) -> Tier2ServiceSpec:
    return Tier2ServiceSpec(
        image=f"localhost/silvasonic_{service}:latest",
        name=name,
        network="silvasonic-net",
        labels={
            "io.silvasonic.owner": "controller",
            "io.silvasonic.service": service,
        },
        memory_limit="512m",
        cpu_limit=1.0,
        oom_score_adj=-999 if service == "recorder" else 500,
    )


RECORDER = _spec("silvasonic-recorder-mic", "recorder")
WORKER = _spec("silvasonic-bats", "bats")


def _created(age_s: float) -> str:
    stamp = datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=age_s)
    return stamp.isoformat().replace("+00:00", "Z")


def _existing(status: str, age_s: float | None) -> MagicMock:
    container = MagicMock()
    container.id = "abc"
    container.name = RECORDER.name
    container.labels = {}
    attrs: dict[str, object] = {"State": {"Status": status}}
    if age_s is not None:
        attrs["Created"] = _created(age_s)
    container.attrs = attrs
    return container


def _manager(existing: Any) -> tuple[ContainerManager, MagicMock]:
    client = MagicMock()
    client.is_connected = True
    if isinstance(existing, BaseException):
        client.containers.get.side_effect = existing
    else:
        client.containers.get.return_value = existing
    started = MagicMock(id="new", labels={}, attrs={"State": "running"})
    started.name = RECORDER.name
    client.create_and_start.return_value = started
    return ContainerManager(client), client


@pytest.mark.unit
class TestInProgress:
    @pytest.mark.parametrize("status", ["created", "configured", "initialized", "stopping"])
    def test_a_young_half_started_container_is_left_alone(self, status: str) -> None:
        existing = _existing(status, age_s=10)
        mgr, client = _manager(existing)

        with capture_logs() as logs:
            assert mgr.start(RECORDER) is None

        existing.stop.assert_not_called()
        existing.remove.assert_not_called()
        client.create_and_start.assert_not_called()
        events = [e for e in logs if e["event"] == "container_manager.start.in_progress"]
        assert events and events[0]["status"] == status

    @pytest.mark.parametrize("age_s", [IN_PROGRESS_S + 1, -5.0, None])
    def test_an_old_future_or_undated_one_is_replaced(self, age_s: float | None) -> None:
        """Stuck after IN_PROGRESS_S; a clock in the future or no date: as before."""
        existing = _existing("created", age_s=age_s)
        mgr, client = _manager(existing)
        with patch.object(mgr, "stop_and_remove") as stop:
            assert mgr.start(RECORDER) is not None
        stop.assert_called_once_with(RECORDER.name)
        client.create_and_start.assert_called_once()

    def test_an_exited_container_is_replaced_at_once(self) -> None:
        existing = _existing("exited", age_s=1)
        mgr, client = _manager(existing)
        with patch.object(mgr, "stop_and_remove") as stop:
            assert mgr.start(RECORDER) is not None
        stop.assert_called_once_with(RECORDER.name)
        client.create_and_start.assert_called_once()


@pytest.mark.unit
class TestUnknownAnswers:
    def test_an_inspect_that_fails_skips_the_start(self) -> None:
        """It may run: creating now could collide with it, removing would kill it."""
        mgr, client = _manager(OSError("timed out"))
        with (
            patch.object(mgr, "stop_and_remove") as stop,
            capture_logs() as logs,
        ):
            assert mgr.start(RECORDER) is None
        stop.assert_not_called()
        client.create_and_start.assert_not_called()
        assert "container_manager.start.inspect_failed" in [e["event"] for e in logs]

    def test_not_found_is_absent_and_creates(self) -> None:
        mgr, client = _manager(NotFound("no such container"))
        assert mgr.start(RECORDER) is not None
        client.create_and_start.assert_called_once()

    def test_get_raises_when_the_inspect_fails(self) -> None:
        mgr, _ = _manager(OSError("timed out"))
        with pytest.raises(PodmanUnavailableError):
            mgr.get(RECORDER.name)

    def test_a_listing_that_fails_raises(self) -> None:
        client = MagicMock()
        client.list_containers_or_raise.side_effect = PodmanUnavailableError("timed out")
        with pytest.raises(PodmanUnavailableError):
            ContainerManager(client).list_managed()


def _left_behind(spec: Tier2ServiceSpec, *, current: bool = True) -> MagicMock:
    """A container a timed-out create left in ``created``, 10 s ago."""
    container = _existing("created", age_s=10)
    container.name = spec.name
    container.labels = {
        **spec.labels,
        "io.silvasonic.config_hash": spec.config_hash if current else "older",
    }
    return container


@pytest.mark.unit
class TestCreatedLeftBehind:
    """L1: a container left in ``created`` gets its start instead of waiting 120 s."""

    def test_it_is_started_at_once(self) -> None:
        existing = _left_behind(RECORDER)
        mgr, client = _manager(existing)
        client.is_starting.return_value = False
        started = MagicMock(id="abc", labels=existing.labels, attrs={"State": "running"})
        started.name = RECORDER.name
        client.start_existing.return_value = started

        with patch.object(mgr, "stop_and_remove") as stop, capture_logs() as logs:
            info = mgr.start(RECORDER)

        assert info is not None and info["status"] == "running"
        client.start_existing.assert_called_once_with(RECORDER.name)
        client.create_and_start.assert_not_called()
        stop.assert_not_called()
        assert "container_manager.start.starting_created" in [e["event"] for e in logs]

    def test_one_whose_start_is_in_flight_here_is_left_alone(self) -> None:
        mgr, client = _manager(_left_behind(RECORDER))
        client.is_starting.return_value = True
        assert mgr.start(RECORDER) is None
        client.start_existing.assert_not_called()
        client.create_and_start.assert_not_called()

    def test_one_of_an_older_config_waits_as_before(self) -> None:
        """Not started with a spec that is no longer wanted; replaced once stuck."""
        mgr, client = _manager(_left_behind(RECORDER, current=False))
        client.is_starting.return_value = False
        assert mgr.start(RECORDER) is None
        client.start_existing.assert_not_called()

    def test_a_start_that_times_out_again_is_deferred(self) -> None:
        mgr, client = _manager(_left_behind(RECORDER))
        client.is_starting.return_value = False
        client.start_existing.side_effect = requests.exceptions.ReadTimeout("slow")
        assert mgr.sync_state([RECORDER], []) == {RECORDER.name}

    def test_an_old_one_whose_start_timed_out_is_replaced_next_time(self) -> None:
        """A start that keeps timing out on a wedged container is not tried forever."""
        existing = _left_behind(RECORDER)
        existing.attrs["Created"] = _created(IN_PROGRESS_S + 10)
        mgr, client = _manager(existing)
        client.is_starting.return_value = False
        client.start_existing.side_effect = requests.exceptions.ReadTimeout("slow")

        with patch.object(mgr, "stop_and_remove") as stop:
            assert mgr.start(RECORDER) is None  # timed out: deferred
            stop.assert_not_called()
            info = mgr.start(RECORDER)

        client.start_existing.assert_called_once_with(RECORDER.name)
        stop.assert_called_once_with(RECORDER.name)
        client.create_and_start.assert_called_once()
        assert info is not None
        assert mgr._timed_out_starts == set()

    def test_a_young_one_whose_start_timed_out_is_tried_again(self) -> None:
        mgr, client = _manager(_left_behind(RECORDER))
        client.is_starting.return_value = False
        client.start_existing.side_effect = requests.exceptions.ReadTimeout("slow")

        with patch.object(mgr, "stop_and_remove") as stop:
            mgr.start(RECORDER)
            mgr.start(RECORDER)

        assert client.start_existing.call_count == 2
        stop.assert_not_called()
        client.create_and_start.assert_not_called()

    def test_a_start_that_podman_refuses_is_not_deferred(self) -> None:
        """A definite failure counts for the backoff, as a failed create does."""
        mgr, client = _manager(_left_behind(RECORDER))
        client.is_starting.return_value = False
        client.start_existing.side_effect = RuntimeError("OCI runtime error")
        assert mgr.sync_state([RECORDER], []) == set()


@pytest.mark.unit
class TestDeferredStarts:
    """``sync_state`` names the starts that could not be tried."""

    def test_not_connected_is_deferred(self) -> None:
        mgr, client = _manager(NotFound("no such container"))
        client.is_connected = False
        assert mgr.sync_state([RECORDER], []) == {RECORDER.name}
        client.create_and_start.assert_not_called()

    def test_an_unwrapped_connection_error_is_deferred(self) -> None:
        mgr, client = _manager(NotFound("no such container"))
        client.create_and_start.side_effect = requests.exceptions.ConnectionError("refused")
        assert mgr.sync_state([RECORDER], []) == {RECORDER.name}

    def test_an_inspect_that_fails_is_deferred(self) -> None:
        mgr, _ = _manager(OSError("timed out"))
        assert mgr.sync_state([RECORDER], []) == {RECORDER.name}

    def test_a_start_in_progress_is_deferred(self) -> None:
        mgr, _ = _manager(_existing("initialized", age_s=10))
        assert mgr.sync_state([RECORDER], []) == {RECORDER.name}

    def test_a_create_that_times_out_is_deferred(self) -> None:
        mgr, client = _manager(NotFound("no such container"))
        client.create_and_start.side_effect = requests.exceptions.ReadTimeout("slow")
        assert mgr.sync_state([RECORDER], []) == {RECORDER.name}

    def test_a_refused_connection_wrapped_by_podman_py_is_deferred(self) -> None:
        """podman-py wraps a connection error in an APIError; nothing was created."""
        from podman.errors import APIError

        mgr, client = _manager(NotFound("no such container"))
        try:
            try:
                raise requests.exceptions.ConnectionError("refused")
            except requests.exceptions.ConnectionError as cause:
                raise APIError("wrapped") from cause
        except APIError as wrapped:
            client.create_and_start.side_effect = wrapped
        assert mgr.sync_state([RECORDER], []) == {RECORDER.name}

    def test_a_missing_image_is_not_deferred(self) -> None:
        """The backoff still holds a worker whose image is missing."""
        from podman.errors import ImageNotFound

        mgr, client = _manager(NotFound("no such container"))
        client.create_and_start.side_effect = ImageNotFound("no image")
        assert mgr.sync_state([WORKER], []) == set()

    def test_a_start_that_works_is_not_deferred_and_the_set_starts_empty(self) -> None:
        mgr, _ = _manager(OSError("timed out"))
        assert mgr.sync_state([RECORDER], []) == {RECORDER.name}
        mgr2, _ = _manager(NotFound("no such container"))
        assert mgr2.sync_state([RECORDER], []) == set()
        assert mgr.sync_state([], []) == set(), "each sync reports its own"
