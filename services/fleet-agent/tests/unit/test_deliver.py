"""One attempt per report, and what the answer means for the next (ADR-0047 §2.2)."""

from collections.abc import Callable
from typing import Any

import httpx
import pytest
from silvasonic.fleet_agent.deliver import (
    MAX_ANSWER_BYTES,
    REFUSED_RETRY_S,
    Courier,
    Outcome,
    retry_after,
)

TOKEN = "sft_" + "b" * 43
REPORT = {"id": "0193a000-0000-7000-8000-00000000abcd", "dropped_count": 0}


async def _deliver(answer: Callable[[httpx.Request], httpx.Response]) -> tuple[Outcome, list[Any]]:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(request)

    transport = httpx.MockTransport(handle)
    async with httpx.AsyncClient(transport=transport, base_url="https://fleet.example.org") as http:
        outcome = await Courier(http, TOKEN).deliver(REPORT)
    return outcome, seen


def _problem(status: int, code: str, **headers: str) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _: httpx.Response(status, json={"code": code}, headers=headers)


@pytest.mark.unit
class TestDelivery:
    async def test_a_report_goes_as_one_object_with_the_token(self) -> None:
        outcome, [request] = await _deliver(lambda _: httpx.Response(204))

        assert outcome == Outcome(True, "delivered", status=204)
        assert request.method == "POST"
        assert request.url.path == "/api/v1/reports"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert request.content == httpx.Request("POST", "/", json=REPORT).content

    @pytest.mark.parametrize(("status", "code"), [(401, "unauthorized"), (409, "station_mismatch")])
    async def test_a_refused_token_slows_the_next_attempt_to_15_minutes(
        self, status: int, code: str
    ) -> None:
        outcome, _ = await _deliver(_problem(status, code))

        assert (outcome.delivered, outcome.reason, outcome.wait_s) == (
            False,
            "refused",
            REFUSED_RETRY_S,
        )
        assert outcome.code == code

    @pytest.mark.parametrize("status", [429, 503])
    async def test_a_busy_server_is_waited_for_as_long_as_it_asks(self, status: int) -> None:
        outcome, _ = await _deliver(_problem(status, "busy", **{"Retry-After": "30"}))

        assert (outcome.reason, outcome.wait_s) == ("busy", 30.0)

    async def test_any_other_answer_keeps_the_interval(self) -> None:
        outcome, _ = await _deliver(lambda _: httpx.Response(500, text="oops"))

        assert outcome == Outcome(False, "rejected", None, 500, None)

    async def test_no_connection_keeps_the_interval(self) -> None:
        def down(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        outcome, _ = await _deliver(down)

        assert outcome == Outcome(False, "unreachable")


@pytest.mark.unit
class TestRetryAfter:
    @pytest.mark.parametrize(
        ("value", "seconds"),
        [("30", 30.0), ("0", 1.0), ("86400", 900.0), ("Wed, 21 Oct 2026 07:28:00 GMT", None)],
    )
    def test_bounded_and_in_seconds_only(self, value: str, seconds: float | None) -> None:
        assert retry_after(httpx.Response(429, headers={"Retry-After": value})) == seconds

    def test_absent(self) -> None:
        assert retry_after(httpx.Response(429)) is None


class _Endless(httpx.AsyncByteStream):
    """An answer that never ends; counts what was taken from it."""

    def __init__(self) -> None:
        self.sent = 0

    async def __aiter__(self):  # noqa: ANN204 - an async generator
        while True:
            self.sent += 4096
            yield b"x" * 4096


@pytest.mark.unit
class TestAnswerSize:
    async def test_of_an_endless_answer_only_the_first_bytes_are_read(self) -> None:
        """A server that sends without end cannot fill the agent's memory."""
        stream = _Endless()

        outcome, _ = await _deliver(lambda _: httpx.Response(500, stream=stream))

        assert outcome == Outcome(False, "rejected", None, 500, None)
        assert stream.sent <= MAX_ANSWER_BYTES + 4096
