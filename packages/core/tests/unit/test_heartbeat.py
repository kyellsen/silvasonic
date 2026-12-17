"""Unit tests for HeartbeatPayload, HeartbeatPublisher, and get_redis_connection.

Covers payload validation, publish/subscribe, activity labelling,
meta/health providers, loop execution, and Redis connection handling.
"""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.core.heartbeat import (
    HEARTBEAT_TTL_MULTIPLIER,
    HeartbeatPayload,
    HeartbeatPublisher,
)


@pytest.mark.unit
class TestHeartbeatPayload:
    """Tests for the Pydantic heartbeat payload model."""

    def test_valid_payload(self) -> None:
        """A valid payload instantiates and serializes correctly."""
        p = HeartbeatPayload(
            service="recorder",
            instance_id="ultramic-01",
            timestamp=1706612400.123,
            health={"status": "ok", "components": {}},
            activity="recording",
            meta={"resources": {"cpu_percent": 12.3}},
        )

        d = p.model_dump()
        assert d["service"] == "recorder"
        assert d["instance_id"] == "ultramic-01"
        assert d["activity"] == "recording"

    def test_missing_field_raises(self) -> None:
        """Missing required fields raise ValidationError."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            HeartbeatPayload(service="test")  # ty: ignore[missing-argument]


@pytest.mark.unit
class TestHeartbeatPublisher:
    """Tests for the HeartbeatPublisher."""

    def _make_publisher(self) -> tuple[HeartbeatPublisher, AsyncMock]:
        """Create a publisher with a mocked Redis client."""
        redis_mock = AsyncMock()
        pub = HeartbeatPublisher(
            redis=redis_mock,
            service_name="test-service",
            instance_id="test-01",
            interval=0.01,
        )
        return pub, redis_mock

    def test_build_payload_returns_pydantic_model(self) -> None:
        """_build_payload returns a HeartbeatPayload instance."""
        pub, _ = self._make_publisher()
        payload = pub._build_payload({"cpu_percent": 5.0})

        assert isinstance(payload, HeartbeatPayload)
        assert payload.service == "test-service"
        assert payload.instance_id == "test-01"
        assert payload.meta["resources"]["cpu_percent"] == 5.0

    def test_build_payload_with_health_provider(self) -> None:
        """Health provider function is called and integrated."""
        pub, _ = self._make_publisher()
        pub.set_health_provider(
            lambda: {
                "status": "ok",
                "components": {"main": {"healthy": True}},
            }
        )
        payload = pub._build_payload({})

        assert payload.health["status"] == "ok"
        assert "main" in payload.health["components"]

    def test_build_payload_health_provider_error(self) -> None:
        """Gracefully handles health provider exceptions."""
        pub, _ = self._make_publisher()

        def broken_health() -> dict[str, Any]:
            raise RuntimeError("broken")

        pub.set_health_provider(broken_health)
        payload = pub._build_payload({})

        assert payload.health["status"] == "error"

    def test_build_payload_with_meta_provider(self) -> None:
        """Meta provider fields are merged into meta."""
        pub, _ = self._make_publisher()
        pub.set_meta_provider(lambda: {"db_level": -45.2})
        payload = pub._build_payload({"cpu_percent": 1.0})

        assert payload.meta["db_level"] == -45.2
        assert payload.meta["resources"]["cpu_percent"] == 1.0

    def test_meta_provider_exception_handled(self) -> None:
        """Meta provider exception results in meta without extra fields."""
        pub, _ = self._make_publisher()

        def broken_meta() -> dict[str, Any]:
            raise RuntimeError("broken meta")

        pub.set_meta_provider(broken_meta)
        payload = pub._build_payload({"cpu_percent": 1.0})

        assert "resources" in payload.meta
        assert payload.meta["resources"]["cpu_percent"] == 1.0

    def test_meta_provider_non_dict_ignored(self) -> None:
        """Meta provider returning non-dict is not merged."""
        pub, _ = self._make_publisher()

        def bad_meta() -> Any:
            return "not a dict"

        pub.set_meta_provider(bad_meta)
        payload = pub._build_payload({})

        assert "resources" in payload.meta

    def test_set_activity(self) -> None:
        """Activity label is included in payload."""
        pub, _ = self._make_publisher()
        pub.set_activity("recording")
        payload = pub._build_payload({})

        assert payload.activity == "recording"

    async def test_publish_once_calls_set_and_publish(self) -> None:
        """publish_once performs both SET (with TTL) and PUBLISH."""
        pub, redis_mock = self._make_publisher()
        await pub.publish_once({"cpu_percent": 3.0})

        redis_mock.set.assert_called_once()
        call_args = redis_mock.set.call_args
        assert call_args[0][0] == "silvasonic:status:test-01"
        expected_ttl = max(30, int(pub._interval * HEARTBEAT_TTL_MULTIPLIER))
        assert call_args[1]["ex"] == expected_ttl

        redis_mock.publish.assert_called_once()
        pub_args = redis_mock.publish.call_args
        assert pub_args[0][0] == "silvasonic:status"

    async def test_publish_once_handles_redis_error(self) -> None:
        """publish_once catches Redis errors without raising."""
        pub, redis_mock = self._make_publisher()
        redis_mock.set.side_effect = ConnectionError("Redis down")

        # Should NOT raise
        await pub.publish_once({})

    async def test_start_and_stop(self) -> None:
        """Start creates a background task, stop cancels it."""
        pub, _ = self._make_publisher()
        collector = MagicMock()
        collector.collect.return_value = {}

        task = pub.start(collector)
        assert isinstance(task, asyncio.Task)
        assert not task.done()

        await pub.stop()
        assert task.done()

    async def test_loop_collects_and_publishes(self) -> None:
        """The _loop coroutine calls collect() and publish_once()."""
        pub, redis_mock = self._make_publisher()
        collector = MagicMock()
        collector.collect.return_value = {"cpu_percent": 5.0}
        published = asyncio.Event()

        async def _on_set(*_args: Any, **_kwargs: Any) -> bool:
            published.set()
            return True

        redis_mock.set.side_effect = _on_set

        pub.start(collector)
        try:
            await asyncio.wait_for(published.wait(), timeout=5.0)
        finally:
            await pub.stop()

        collector.collect.assert_called()
        redis_mock.set.assert_called()

    async def test_loop_handles_exception(self) -> None:
        """_loop continues after a non-cancellation exception."""
        pub, _ = self._make_publisher()
        collector = MagicMock()
        recovered = asyncio.Event()

        def _collect() -> dict[str, float]:
            if collector.collect.call_count == 1:
                raise RuntimeError("oops")
            recovered.set()
            return {"cpu": 1.0}

        collector.collect.side_effect = _collect

        pub.start(collector)
        try:
            await asyncio.wait_for(recovered.wait(), timeout=5.0)
        finally:
            await pub.stop()

        assert collector.collect.call_count >= 2

    def test_build_payload_health_fn_raises_known_error(self) -> None:
        """Known error types (ValueError etc.) trigger warning branch (lines 133-135)."""
        pub, _ = self._make_publisher()

        def bad_health() -> dict[str, Any]:
            raise ValueError("bad value")

        pub.set_health_provider(bad_health)
        payload = pub._build_payload({})

        assert payload.health["status"] == "error"

    def test_build_payload_meta_fn_raises_known_error(self) -> None:
        """Known error types in meta_fn trigger warning branch (line 146)."""
        pub, _ = self._make_publisher()

        def bad_meta() -> dict[str, Any]:
            raise AttributeError("missing attr")

        pub.set_meta_provider(bad_meta)
        payload = pub._build_payload({"cpu": 1.0})

        assert "resources" in payload.meta

    async def test_loop_continues_after_publish_error(self) -> None:
        """Loop continues running after publish_once raises (line 182)."""
        pub, _redis_mock = self._make_publisher()
        collector = MagicMock()

        call_count = 0
        second_call = asyncio.Event()

        def side_effect() -> dict[str, Any]:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise ValueError("oops")
            second_call.set()
            return {"cpu": 1.0}

        collector.collect = side_effect

        pub.start(collector)
        try:
            await asyncio.wait_for(second_call.wait(), timeout=5.0)
        finally:
            await pub.stop()

        assert call_count >= 2, "Loop must survive the first error"


@pytest.mark.unit
class TestGetRedisConnection:
    """Tests for the shared Redis connection helper."""

    @patch("silvasonic.core.redis.Redis")
    async def test_successful_connection(self, mock_redis_cls: MagicMock) -> None:
        """Returns a Redis client on success."""
        from silvasonic.core.redis import get_redis_connection

        mock_client = AsyncMock()
        mock_redis_cls.from_url.return_value = mock_client

        result = await get_redis_connection("redis://localhost:6379/0")

        assert result is mock_client
        mock_client.ping.assert_awaited_once()

    @patch("silvasonic.core.redis.Redis")
    async def test_connection_failure_returns_none(self, mock_redis_cls: MagicMock) -> None:
        """Returns None if Redis is unreachable."""
        from silvasonic.core.redis import get_redis_connection

        mock_client = AsyncMock()
        mock_client.ping.side_effect = ConnectionError("unreachable")
        mock_redis_cls.from_url.return_value = mock_client

        result = await get_redis_connection("redis://localhost:6379/0")

        assert result is None

    @patch("silvasonic.core.redis.Redis")
    async def test_unexpected_error_returns_none(self, mock_redis_cls: MagicMock) -> None:
        """Returns None on unexpected (non-connection) errors."""
        from silvasonic.core.redis import get_redis_connection

        mock_client = AsyncMock()
        mock_client.ping.side_effect = RuntimeError("unexpected")
        mock_redis_cls.from_url.return_value = mock_client

        result = await get_redis_connection("redis://localhost:6379/0")

        assert result is None


@pytest.mark.unit
class TestHeartbeatStatusFile:
    """The heartbeat writes its status file, with or without Redis (ADR-0041 §5)."""

    async def test_writes_status_file_without_redis(self, tmp_path: Any) -> None:
        """No Redis client: the file is written, nothing else is attempted."""
        from silvasonic.core.runtime_status import StatusFileWriter

        writer = StatusFileWriter(tmp_path / "recorder-01")
        pub = HeartbeatPublisher(
            redis=None, service_name="recorder", instance_id="recorder-01", status_file=writer
        )
        await pub.publish_once({"cpu_percent": 1.0})

        payload = HeartbeatPayload.model_validate_json(writer.path.read_text())
        assert payload.instance_id == "recorder-01"
        assert payload.interval_s == pub._interval
        assert payload.meta["resources"]["cpu_percent"] == 1.0

    async def test_file_written_even_when_redis_fails(self, tmp_path: Any) -> None:
        """A broken Redis does not keep the status file from being written."""
        from silvasonic.core.runtime_status import StatusFileWriter

        redis_mock = AsyncMock()
        redis_mock.set.side_effect = ConnectionError("Redis down")
        writer = StatusFileWriter(tmp_path / "api")
        pub = HeartbeatPublisher(
            redis=redis_mock, service_name="api", instance_id="api", status_file=writer
        )
        await pub.publish_once({})

        assert writer.path.is_file()

    async def test_attach_redis_publishes_from_then_on(self) -> None:
        """A client attached later receives the next heartbeat."""
        pub = HeartbeatPublisher(redis=None, service_name="api", instance_id="api")
        await pub.publish_once({})
        redis_mock = AsyncMock()
        pub.attach_redis(redis_mock)
        await pub.publish_once({})

        assert pub.redis is redis_mock
        redis_mock.set.assert_awaited_once()
        redis_mock.publish.assert_awaited_once()

    async def test_a_failing_file_never_costs_the_redis_heartbeat(self) -> None:
        """Whatever the status file raises, the watchdog's Redis key is still written."""
        writer = MagicMock()
        writer.write.side_effect = RuntimeError("unexpected")
        redis_mock = AsyncMock()
        pub = HeartbeatPublisher(
            redis=redis_mock, service_name="recorder", instance_id="mic-1", status_file=writer
        )
        await pub.publish_once({})

        redis_mock.set.assert_awaited_once()
        redis_mock.publish.assert_awaited_once()


@pytest.mark.unit
class TestHeartbeatReleaseVersion:
    """Optional top-level ``version`` comes from ``SILVASONIC_RELEASE_VERSION`` (B-5a)."""

    async def test_populates_version_when_env_is_set(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json

        from silvasonic.core.runtime_status import StatusFileWriter

        monkeypatch.setenv("SILVASONIC_RELEASE_VERSION", "0.13.0+01234567")
        writer = StatusFileWriter(tmp_path / "controller")
        pub = HeartbeatPublisher(
            redis=None, service_name="controller", instance_id="controller", status_file=writer
        )
        await pub.publish_once({"cpu_percent": 1.0})

        raw = json.loads(writer.path.read_text(encoding="utf-8"))
        assert raw["version"] == "0.13.0+01234567"
        payload = HeartbeatPayload.model_validate(raw)
        assert payload.version == "0.13.0+01234567"

    @pytest.mark.parametrize("raw_env", [None, "", "   "])
    async def test_omits_version_when_env_is_unset_or_empty(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch, raw_env: str | None
    ) -> None:
        import json

        from silvasonic.core.runtime_status import StatusFileWriter

        if raw_env is None:
            monkeypatch.delenv("SILVASONIC_RELEASE_VERSION", raising=False)
        else:
            monkeypatch.setenv("SILVASONIC_RELEASE_VERSION", raw_env)

        writer = StatusFileWriter(tmp_path / "controller")
        pub = HeartbeatPublisher(
            redis=None, service_name="controller", instance_id="controller", status_file=writer
        )
        await pub.publish_once({"cpu_percent": 1.0})

        raw = json.loads(writer.path.read_text(encoding="utf-8"))
        assert "version" not in raw
        payload = HeartbeatPayload.model_validate(raw)
        assert payload.version is None
