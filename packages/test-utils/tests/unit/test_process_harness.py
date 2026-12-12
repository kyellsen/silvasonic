"""Unit tests for ``silvasonic.test_utils`` native process harness and helpers."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest
from silvasonic.test_utils import helpers


@pytest.mark.unit
class TestWaitForHttpPolling:
    """``wait_for_http`` polls every 0.25 s by default instead of sleeping 2 s."""

    def test_default_poll_interval_is_quarter_second(self) -> None:
        ok = MagicMock(status_code=200)
        sleeps: list[float] = []

        with (
            patch.object(helpers.httpx, "get", side_effect=[httpx.ConnectError("down"), ok]),
            patch.object(helpers.time, "sleep", side_effect=sleeps.append),
        ):
            helpers.wait_for_http("127.0.0.1", 18080, path="/api/v1/health", timeout=5.0)

        assert sleeps == [0.25]
