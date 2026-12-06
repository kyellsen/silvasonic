"""No Podman call of the Controller waits without end (podman_client.py).

Every request carries a timeout, a ping its own short one, and only one
ping runs at a time: a Podman that never answers binds one thread, not one
per call.  A container is created and started without podman-py's pull
fallback, and an unknown answer raises instead of reading as "nothing".
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest
import requests
from podman.errors import APIError, ImageNotFound
from silvasonic.controller.podman_client import (
    DEFAULT_TIMEOUT,
    PING_FAILURES_TO_DISCONNECT,
    PING_TIMEOUT,
    START_TIMEOUT,
    PodmanUnavailableError,
    SilvasonicPodmanClient,
    created_age_s,
    is_timeout,
)
from structlog.testing import capture_logs


def _timed_out() -> APIError:
    """An error as podman-py raises it for a request that timed out."""
    try:
        try:
            raise requests.exceptions.ReadTimeout("read timed out")
        except requests.exceptions.ReadTimeout as e:
            raise APIError("timed out") from e
    except APIError as wrapped:
        return wrapped


def _connected(**kwargs: Any) -> SilvasonicPodmanClient:
    client = SilvasonicPodmanClient(socket_path="/test.sock", **kwargs)
    client._client = MagicMock()
    client._start_client = MagicMock()
    client._connected = True
    return client


@pytest.mark.unit
class TestTimeouts:
    def test_the_defaults(self) -> None:
        assert DEFAULT_TIMEOUT == (5.0, 30.0)
        assert START_TIMEOUT == (5.0, 120.0)
        assert PING_TIMEOUT == 5.0

    def test_every_request_has_a_timeout_and_create_and_start_a_longer_one(self) -> None:
        """Set per request on each client, and the ping's on the ping itself."""
        main, start = MagicMock(), MagicMock()
        main.api.head.return_value.ok = True
        podman = MagicMock(side_effect=[main, start])
        client = SilvasonicPodmanClient(
            socket_path="/test.sock",
            timeout=(1.0, 2.0),
            start_timeout=(3.0, 4.0),
            ping_timeout=0.5,
        )
        with patch("podman.PodmanClient", podman):
            client.connect()

        assert main.api.timeout == (1.0, 2.0)
        assert start.api.timeout == (3.0, 4.0)
        main.api.head.assert_called_once_with("/_ping", timeout=0.5)
        # A tuple in the constructor would break podman-py's socket pool
        assert podman.call_args_list == [call(base_url="unix:///test.sock")] * 2

    def test_a_ping_has_its_own_limit(self) -> None:
        client = _connected(ping_timeout=0.25)
        client._client.api.head.return_value.ok = True
        assert client.ping() is True
        client._client.api.head.assert_called_once_with("/_ping", timeout=0.25)


@pytest.mark.unit
class TestSingleFlightPing:
    def test_after_n_hanging_pings_at_most_one_thread_is_bound(self) -> None:
        """A ping that hangs holds one thread; every other call returns at once."""
        client = _connected()
        entered, release = threading.Event(), threading.Event()

        def hang(*args: Any, **kwargs: Any) -> MagicMock:
            entered.set()
            release.wait(10)
            return MagicMock(ok=True)

        client._client.api.head.side_effect = hang
        first = threading.Thread(target=client.ping)
        first.start()
        try:
            assert entered.wait(5)
            began = time.monotonic()
            with ThreadPoolExecutor(max_workers=8) as pool:
                answers = list(pool.map(lambda _: client.ping(), range(32)))
            elapsed = time.monotonic() - began

            assert answers == [True] * 32, "the last known state, without waiting"
            assert elapsed < 2.0
            assert client._client.api.head.call_count == 1, "one request in flight, no more"
        finally:
            release.set()
            first.join(5)
        assert not first.is_alive()

        # Free again once the hanging ping has returned
        client._client.api.head.side_effect = None
        client._client.api.head.return_value.ok = True
        assert client.ping() is True
        assert client._client.api.head.call_count == 2

    def test_a_disconnected_client_answers_false_while_a_ping_hangs(self) -> None:
        client = _connected()
        client._connected = False
        assert client._ping_lock.acquire(blocking=False)
        try:
            with capture_logs() as logs:
                assert client.ping() is False
        finally:
            client._ping_lock.release()
        client._client.api.head.assert_not_called()
        assert [e["event"] for e in logs] == ["podman.ping_in_flight"]

    def test_one_slow_ping_keeps_the_connection(self) -> None:
        """A stalled Podman (a 19-s ``podman ps``) refuses no start: L4."""
        client = _connected()
        client._client.api.head.side_effect = requests.exceptions.ReadTimeout("slow")
        assert client.ping() is True
        assert client.is_connected
        assert client.ping_failures == 1

    def test_timed_out_pings_in_a_row_are_a_lost_connection(self) -> None:
        client = _connected()
        client._client.api.head.side_effect = requests.exceptions.ReadTimeout("slow")
        results = [client.ping() for _ in range(PING_FAILURES_TO_DISCONNECT)]
        assert results == [True] * (PING_FAILURES_TO_DISCONNECT - 1) + [False]
        assert not client.is_connected

    def test_a_good_ping_resets_the_count(self) -> None:
        client = _connected()
        client._client.api.head.side_effect = [
            requests.exceptions.ReadTimeout("slow"),
            requests.exceptions.ReadTimeout("slow"),
            MagicMock(ok=True),
            requests.exceptions.ReadTimeout("slow"),
            requests.exceptions.ReadTimeout("slow"),
        ]
        assert [client.ping() for _ in range(5)] == [True] * 5
        assert client.ping_failures == 2

    def test_a_lost_connection_comes_back_with_one_good_ping(self) -> None:
        client = _connected(ping_failures_to_disconnect=1)
        client._client.api.head.side_effect = [ConnectionError("gone"), MagicMock(ok=True)]
        assert client.ping() is False
        assert client.ping() is True
        assert client.is_connected


@pytest.mark.unit
class TestCreateAndStart:
    def test_creates_and_starts_on_the_start_client(self) -> None:
        client = _connected()
        container = client._start_client.containers.create.return_value

        result = client.create_and_start(name="c", image="i", detach=True)

        assert result is container
        client._start_client.containers.create.assert_called_once_with(name="c", image="i")
        container.start.assert_called_once_with()
        container.reload.assert_called_once_with()
        client._client.containers.create.assert_not_called()

    def test_never_pulls_a_missing_image(self) -> None:
        """``containers.run()`` would pull; a station never does."""
        client = _connected()
        client._start_client.containers.create.side_effect = ImageNotFound("no such image")

        with pytest.raises(ImageNotFound):
            client.create_and_start(name="c", image="localhost/missing:latest")

        client._start_client.images.pull.assert_not_called()
        client._client.images.pull.assert_not_called()
        client._start_client.containers.run.assert_not_called()

    def test_a_refused_start_removes_the_container(self) -> None:
        client = _connected()
        container = client._start_client.containers.create.return_value
        container.attrs = {"State": {"Status": "created"}}
        container.start.side_effect = APIError("cannot start")

        with pytest.raises(APIError):
            client.create_and_start(name="c", image="i")

        container.remove.assert_called_once_with(force=True)

    def test_a_start_that_timed_out_keeps_the_container(self) -> None:
        """Podman may still be starting it: removing it would kill that start."""
        client = _connected()
        container = client._start_client.containers.create.return_value
        container.start.side_effect = _timed_out()

        with pytest.raises(APIError):
            client.create_and_start(name="c", image="i")

        container.remove.assert_not_called()

    def test_not_connected_raises(self) -> None:
        client = SilvasonicPodmanClient(socket_path="/test.sock")
        with pytest.raises(PodmanUnavailableError):
            client.create_and_start(name="c", image="i")


@pytest.mark.unit
class TestStrictListing:
    def test_a_failed_listing_raises_and_logs_the_timeout(self) -> None:
        client = _connected()
        client._client.containers.list.side_effect = _timed_out()

        with capture_logs() as logs, pytest.raises(PodmanUnavailableError):
            client.list_containers_or_raise(label="io.silvasonic.owner=controller")

        failed = [e for e in logs if e["event"] == "podman.list_containers_failed"]
        assert failed and failed[0]["timed_out"] is True

    def test_not_connected_raises(self) -> None:
        client = SilvasonicPodmanClient(socket_path="/test.sock")
        with pytest.raises(PodmanUnavailableError):
            client.list_containers_or_raise()

    def test_the_lenient_listing_still_returns_empty(self) -> None:
        """Kept for display callers (the ``containers`` health line)."""
        client = _connected()
        client._client.containers.list.side_effect = OSError("reset")
        assert client.list_containers() == []


@pytest.mark.unit
class TestHelpers:
    def test_is_timeout_follows_the_cause(self) -> None:
        assert is_timeout(_timed_out())
        assert is_timeout(TimeoutError())
        assert is_timeout(requests.exceptions.ConnectTimeout())
        assert not is_timeout(APIError("conflict"))
        assert not is_timeout(ConnectionError("refused"))

    @pytest.mark.parametrize(
        ("created", "expected"),
        [
            ("2026-12-06T10:00:00.123456789Z", 9.876543),
            ("2026-12-06T11:00:00.5+01:00", 9.5),
            ("2026-12-06T10:00:00Z", 10.0),
        ],
    )
    def test_created_age_reads_podmans_timestamps(self, created: str, expected: float) -> None:
        now = 1796551210.0  # 2026-12-06T10:00:10Z
        container = MagicMock(attrs={"Created": created})
        assert created_age_s(container, now=now) == pytest.approx(expected, abs=1e-5)

    @pytest.mark.parametrize("created", [None, "", "yesterday", 42])
    def test_created_age_never_raises(self, created: object) -> None:
        assert created_age_s(MagicMock(attrs={"Created": created})) is None
        assert created_age_s(object()) is None


@pytest.mark.unit
class TestStartExisting:
    """L1: the start a container left in ``created`` never got."""

    def test_starts_on_the_start_client_and_reloads(self) -> None:
        client = _connected()
        container = client._start_client.containers.get.return_value
        assert client.start_existing("rec") is container
        client._start_client.containers.get.assert_called_once_with("rec")
        container.start.assert_called_once_with()
        container.reload.assert_called_once_with()

    def test_is_in_flight_while_it_runs(self) -> None:
        client = _connected()
        seen: list[bool] = []
        container = client._start_client.containers.get.return_value
        container.start.side_effect = lambda: seen.append(client.is_starting("rec"))
        client.start_existing("rec")
        assert seen == [True]
        assert not client.is_starting("rec")

    def test_a_refused_start_removes_it(self) -> None:
        client = _connected()
        container = client._start_client.containers.get.return_value
        container.attrs = {"State": {"Status": "created"}}
        container.start.side_effect = APIError("OCI runtime error")
        with pytest.raises(APIError):
            client.start_existing("rec")
        container.remove.assert_called_once_with(force=True)
        assert not client.is_starting("rec")

    def test_a_start_that_times_out_leaves_it(self) -> None:
        client = _connected()
        container = client._start_client.containers.get.return_value
        container.start.side_effect = requests.exceptions.ReadTimeout("slow")
        with pytest.raises(requests.exceptions.ReadTimeout):
            client.start_existing("rec")
        container.remove.assert_not_called()

    def test_a_refused_start_of_a_container_running_meanwhile_keeps_it(self) -> None:
        """L-4: an earlier start that timed out may finish while this one waits.

        Podman then refuses this start ("must be in Created or Stopped
        state"); the container runs, and force-removing it would kill a
        Recorder that has just started, without a graceful stop.
        """
        client = _connected()
        container = client._start_client.containers.get.return_value
        container.attrs = {"State": {"Status": "created"}}
        container.start.side_effect = APIError("container state improper")
        container.reload.side_effect = lambda: container.attrs.update(
            {"State": {"Status": "running"}}
        )
        assert client.start_existing("rec") is container
        container.remove.assert_not_called()
        assert not client.is_starting("rec")

    def test_a_refused_start_whose_state_cannot_be_read_leaves_it(self) -> None:
        """Running or not is unknown: nothing is removed, the outcome is unknown."""
        client = _connected()
        container = client._start_client.containers.get.return_value
        container.start.side_effect = APIError("container state improper")
        container.reload.side_effect = APIError("inspect failed")
        with pytest.raises(PodmanUnavailableError):
            client.start_existing("rec")
        container.remove.assert_not_called()

    def test_create_and_start_is_in_flight_too(self) -> None:
        client = _connected()
        seen: list[bool] = []
        client._start_client.containers.create.side_effect = lambda **kw: (
            seen.append(client.is_starting("rec")),
            MagicMock(),
        )[1]
        client.create_and_start(name="rec", image="x")
        assert seen == [True]
        assert not client.is_starting("rec")
