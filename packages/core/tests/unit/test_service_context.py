"""Unit tests for silvasonic.core.service_context module."""

import asyncio
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.core.heartbeat import DEFAULT_HEARTBEAT_INTERVAL_S
from silvasonic.core.service_context import ServiceContext


@pytest.mark.unit
class TestServiceContextInit:
    """Tests for ServiceContext initialization."""

    def test_stores_parameters(self) -> None:
        """All constructor args are stored on the instance."""
        ctx = ServiceContext(
            service_name="test",
            service_port=9999,
            instance_id="inst-01",
            workspace_path="/data",
            redis_url="redis://redis:6379/1",
            heartbeat_interval=DEFAULT_HEARTBEAT_INTERVAL_S,
            skip_health_server=True,
        )
        assert ctx.service_name == "test"
        assert ctx.service_port == 9999
        assert ctx.instance_id == "inst-01"
        assert ctx.workspace_path == "/data"
        assert ctx.redis_url == "redis://redis:6379/1"
        assert ctx.heartbeat_interval == DEFAULT_HEARTBEAT_INTERVAL_S
        assert ctx.skip_health_server is True

    def test_defaults(self) -> None:
        """Default values for optional parameters."""
        ctx = ServiceContext(service_name="svc", service_port=8000)
        assert ctx.instance_id == "svc"  # "default" names the service (one instance)
        assert ctx.workspace_path is None
        assert ctx.heartbeat_interval == DEFAULT_HEARTBEAT_INTERVAL_S
        assert ctx.skip_health_server is False

    def test_explicit_default_instance_names_the_service(self) -> None:
        """Two single-instance services never share the id "default" (one status key, one file)."""
        ctx = ServiceContext(service_name="api", service_port=9100, instance_id="default")
        assert ctx.instance_id == "api"

    def test_heartbeat_initially_none(self) -> None:
        """Heartbeat is None before setup() is called."""
        ctx = ServiceContext(service_name="svc", service_port=8000)
        assert ctx.heartbeat is None

    def test_resource_collector_initially_none(self) -> None:
        """Resource collector is None before setup() is called."""
        ctx = ServiceContext(service_name="svc", service_port=8000)
        assert ctx.resource_collector is None


@pytest.mark.unit
class TestServiceContextSetup:
    """Tests for ServiceContext.setup()."""

    @pytest.mark.asyncio
    @patch("silvasonic.core.service_context.start_health_server")
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    @patch("silvasonic.core.service_context.get_redis_connection", new_callable=AsyncMock)
    async def test_setup_with_redis(
        self,
        mock_redis: AsyncMock,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        mock_health_srv: MagicMock,
    ) -> None:
        """Setup creates heartbeat when Redis is available."""
        mock_redis.return_value = AsyncMock()

        ctx = ServiceContext(service_name="test", service_port=9999)
        await ctx.setup()

        mock_logging.assert_called_once_with("test")
        mock_health_srv.assert_called_once()
        assert ctx.heartbeat is not None
        assert ctx.resource_collector is not None

        # Cleanup
        await ctx.teardown()

    @pytest.mark.asyncio
    @patch("silvasonic.core.service_context.start_health_server")
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    @patch("silvasonic.core.service_context.get_redis_connection", new_callable=AsyncMock)
    async def test_setup_without_redis(
        self,
        mock_redis: AsyncMock,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        mock_health_srv: MagicMock,
    ) -> None:
        """Without Redis the heartbeat still runs; it writes only its status file."""
        mock_redis.return_value = None

        ctx = ServiceContext(service_name="test", service_port=9999)
        await ctx.setup()

        assert ctx.heartbeat is not None
        assert ctx.heartbeat.redis is None
        assert ctx.resource_collector is not None

        await ctx.teardown()

    @pytest.mark.asyncio
    @patch("silvasonic.core.service_context.start_health_server")
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    @patch("silvasonic.core.service_context.get_redis_connection", new_callable=AsyncMock)
    async def test_setup_skips_health_server(
        self,
        mock_redis: AsyncMock,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        mock_health_srv: MagicMock,
    ) -> None:
        """skip_health_server=True prevents start_health_server from being called."""
        mock_redis.return_value = None

        ctx = ServiceContext(service_name="web", service_port=8000, skip_health_server=True)
        await ctx.setup()

        mock_health_srv.assert_not_called()
        await ctx.teardown()


@pytest.mark.unit
class TestServiceContextTeardown:
    """Tests for ServiceContext.teardown()."""

    @pytest.mark.asyncio
    async def test_teardown_stops_heartbeat(self) -> None:
        """teardown() calls heartbeat.stop() when heartbeat is present."""
        ctx = ServiceContext(service_name="test", service_port=9999)
        mock_hb = AsyncMock()
        ctx.heartbeat = mock_hb

        await ctx.teardown()

        mock_hb.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_teardown_without_heartbeat(self) -> None:
        """teardown() is safe when heartbeat is None."""
        ctx = ServiceContext(service_name="test", service_port=9999)
        ctx.heartbeat = None

        # Must not raise
        await ctx.teardown()

    @pytest.mark.asyncio
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    @patch("silvasonic.core.service_context.get_redis_connection", new_callable=AsyncMock)
    async def test_teardown_closes_the_redis_client(
        self, mock_redis: AsyncMock, mock_rc: MagicMock, mock_logging: MagicMock
    ) -> None:
        """The client setup() connected is closed, not left to the process's exit."""
        client = AsyncMock()
        mock_redis.return_value = client
        ctx = ServiceContext(service_name="test", service_port=9999, skip_health_server=True)
        await ctx.setup()

        await ctx.teardown()

        client.aclose.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    @patch("silvasonic.core.service_context.get_redis_connection", new_callable=AsyncMock)
    async def test_teardown_closes_the_client_that_never_reached_redis(
        self, mock_redis: AsyncMock, mock_rc: MagicMock, mock_logging: MagicMock
    ) -> None:
        """The client of the retry task is closed too."""
        mock_redis.return_value = None
        redis_cls = _fake_redis_class(ConnectionError("down"))
        with patch("silvasonic.core.service_context.Redis", redis_cls):
            ctx = ServiceContext(service_name="test", service_port=9999, skip_health_server=True)
            await ctx.setup()
            await ctx.teardown()

        redis_cls.from_url.return_value.aclose.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("silvasonic.core.service_context.REDIS_CLOSE_TIMEOUT_S", 0.05)
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    @patch("silvasonic.core.service_context.get_redis_connection", new_callable=AsyncMock)
    async def test_a_hanging_redis_does_not_stretch_the_teardown(
        self, mock_redis: AsyncMock, mock_rc: MagicMock, mock_logging: MagicMock
    ) -> None:
        """A Recorder's shutdown waits for Redis at most REDIS_CLOSE_TIMEOUT_S."""

        async def hang() -> None:
            await asyncio.sleep(3600)

        client = AsyncMock()
        client.aclose.side_effect = hang
        mock_redis.return_value = client
        ctx = ServiceContext(service_name="recorder", service_port=9500, skip_health_server=True)
        await ctx.setup()

        started = time.monotonic()
        await asyncio.wait_for(ctx.teardown(), timeout=2.0)

        assert time.monotonic() - started < 1.0
        client.aclose.assert_awaited_once()


@pytest.mark.unit
class TestServiceContextDyingGasp:
    """Tests for ServiceContext.publish_dying_gasp()."""

    @pytest.mark.asyncio
    async def test_publishes_when_heartbeat_present(self) -> None:
        """publish_dying_gasp calls publish_once and reports error status."""
        ctx = ServiceContext(service_name="test", service_port=9999)
        mock_hb = AsyncMock()
        mock_rc = MagicMock()
        mock_rc.collect.return_value = {"cpu_percent": 1.0}
        ctx.heartbeat = mock_hb
        ctx.resource_collector = mock_rc

        await ctx.publish_dying_gasp(RuntimeError("boom"))

        mock_hb.publish_once.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_silent_when_no_heartbeat(self) -> None:
        """Does nothing if heartbeat is None."""
        ctx = ServiceContext(service_name="test", service_port=9999)
        ctx.heartbeat = None
        ctx.resource_collector = None

        # Must not raise
        await ctx.publish_dying_gasp(RuntimeError("no redis"))

    @pytest.mark.asyncio
    async def test_swallows_exceptions(self) -> None:
        """Exceptions during dying gasp are silently swallowed."""
        ctx = ServiceContext(service_name="test", service_port=9999)
        mock_hb = AsyncMock()
        mock_hb.publish_once.side_effect = ConnectionError("redis gone")
        mock_rc = MagicMock()
        mock_rc.collect.return_value = {}
        ctx.heartbeat = mock_hb
        ctx.resource_collector = mock_rc

        # Must not raise
        await ctx.publish_dying_gasp(RuntimeError("crash"))


@pytest.mark.unit
class TestServiceContextMetaProvider:
    """Tests for ServiceContext.set_meta_provider()."""

    def test_delegates_to_heartbeat(self) -> None:
        """set_meta_provider forwards to heartbeat when present."""
        ctx = ServiceContext(service_name="test", service_port=9999)
        mock_hb = MagicMock()
        ctx.heartbeat = mock_hb
        fn = lambda: {"key": "value"}  # noqa: E731

        ctx.set_meta_provider(fn)

        mock_hb.set_meta_provider.assert_called_once_with(fn)

    def test_noop_when_no_heartbeat(self) -> None:
        """set_meta_provider does nothing when heartbeat is None."""
        ctx = ServiceContext(service_name="test", service_port=9999)
        ctx.heartbeat = None

        # Must not raise
        ctx.set_meta_provider(lambda: {})


@pytest.mark.unit
class TestServiceContextPropertySetters:
    """Tests for heartbeat and resource_collector property setters."""

    def test_heartbeat_setter(self) -> None:
        """Can inject a mock heartbeat via the setter."""
        ctx = ServiceContext(service_name="test", service_port=9999)
        mock = MagicMock()
        ctx.heartbeat = mock
        assert ctx.heartbeat is mock

    def test_resource_collector_setter(self) -> None:
        """Can inject a mock resource_collector via the setter."""
        ctx = ServiceContext(service_name="test", service_port=9999)
        mock = MagicMock()
        ctx.resource_collector = mock
        assert ctx.resource_collector is mock


@pytest.mark.unit
class TestServiceContextAsyncContextManager:
    """Tests for async context manager (__aenter__ / __aexit__)."""

    @pytest.mark.asyncio
    @patch("silvasonic.core.service_context.start_health_server")
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    @patch("silvasonic.core.service_context.get_redis_connection", new_callable=AsyncMock)
    async def test_context_manager_calls_setup_and_teardown(
        self,
        mock_redis: AsyncMock,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        mock_health_srv: MagicMock,
    ) -> None:
        """__aenter__ calls setup(), __aexit__ calls teardown()."""
        mock_redis.return_value = None

        async with ServiceContext(service_name="ctx-test", service_port=9997) as ctx:
            assert isinstance(ctx, ServiceContext)
            mock_logging.assert_called_once_with("ctx-test")

        # After exiting, teardown should have been called — no error means pass


def _fake_redis_class(ping_side_effect: object) -> MagicMock:
    """Build a stand-in for ``redis.asyncio.Redis`` whose client pings as given."""
    client = MagicMock()
    client.ping = AsyncMock(side_effect=ping_side_effect)
    client.set = AsyncMock()
    client.publish = AsyncMock()
    client.aclose = AsyncMock()
    redis_cls = MagicMock()
    redis_cls.from_url.return_value = client
    return redis_cls


@pytest.mark.unit
class TestServiceContextRedisRetry:
    """K-04: Redis unreachable at start must not keep the heartbeat off for good."""

    @pytest.mark.asyncio
    @patch("silvasonic.core.service_context._REDIS_RETRY_INITIAL_S", 0.001)
    @patch("silvasonic.core.service_context._REDIS_RETRY_MAX_S", 0.002)
    @patch("silvasonic.core.service_context.start_health_server")
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    @patch("silvasonic.core.service_context.get_redis_connection", new_callable=AsyncMock)
    async def test_heartbeat_starts_once_redis_is_reachable(
        self,
        mock_redis: AsyncMock,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        mock_health_srv: MagicMock,
    ) -> None:
        """Redis fails at start and twice more, then answers: the heartbeat publishes there."""
        mock_redis.return_value = None
        mock_rc.return_value.collect.return_value = {"cpu_percent": 1.0}
        redis_cls = _fake_redis_class([ConnectionError("down"), OSError("dns"), True])

        with patch("silvasonic.core.service_context.Redis", redis_cls):
            ctx = ServiceContext(service_name="recorder", service_port=9500)
            await ctx.setup()
            meta = {"recording": True}
            ctx.set_meta_provider(lambda: meta)  # registered while still deferred

            assert ctx.heartbeat is not None  # runs from setup on, file only
            assert ctx.heartbeat.redis is None  # no Redis while it is down
            assert ctx._redis_retry_task is not None
            await asyncio.wait_for(ctx._redis_retry_task, timeout=2.0)

            client = redis_cls.from_url.return_value
            assert client.ping.await_count == 3
            assert ctx.heartbeat.redis is client  # attached after Redis answered
            assert ctx.heartbeat._task is not None
            # The loop publishes with the meta provider registered before.
            for _ in range(100):
                if client.publish.await_count:
                    break
                await asyncio.sleep(0.01)
            assert client.publish.await_count >= 1
            assert '"recording": true' in client.publish.await_args.args[1]

            await ctx.teardown()

    @pytest.mark.asyncio
    @patch("silvasonic.core.service_context.start_health_server")
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    @patch("silvasonic.core.service_context.get_redis_connection", new_callable=AsyncMock)
    async def test_backoff_doubles_and_is_capped(
        self,
        mock_redis: AsyncMock,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        mock_health_srv: MagicMock,
    ) -> None:
        """Retry waits grow 1, 2, 4, 8 s and stop growing at the cap."""
        mock_redis.return_value = None
        redis_cls = _fake_redis_class([ConnectionError("down")] * 6 + [True])

        with patch("silvasonic.core.service_context.Redis", redis_cls):
            ctx = ServiceContext(service_name="recorder", service_port=9500)
            await ctx.setup()
            assert ctx._redis_retry_task is not None
            ctx._redis_retry_task.cancel()  # drive the retry loop directly instead
            await asyncio.gather(ctx._redis_retry_task, return_exceptions=True)

            with patch(
                "silvasonic.core.service_context.asyncio.sleep", new_callable=AsyncMock
            ) as mock_sleep:
                assert ctx.heartbeat is not None
                await ctx._attach_redis_when_reachable(
                    ctx.heartbeat, redis_cls.from_url.return_value
                )
            delays = [call.args[0] for call in mock_sleep.await_args_list]
            assert delays == [1.0, 2.0, 4.0, 8.0, 15.0, 15.0, 15.0]
            assert ctx.heartbeat is not None
            assert ctx.heartbeat.redis is redis_cls.from_url.return_value
            assert ctx.heartbeat._task is not None

            await ctx.teardown()

    @pytest.mark.asyncio
    @patch("silvasonic.core.service_context.start_health_server")
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    @patch("silvasonic.core.service_context.get_redis_connection", new_callable=AsyncMock)
    async def test_setup_does_not_block_and_teardown_cancels_retry(
        self,
        mock_redis: AsyncMock,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        mock_health_srv: MagicMock,
    ) -> None:
        """Setup returns while Redis stays down; teardown stops the retry task."""
        mock_redis.return_value = None
        redis_cls = _fake_redis_class(ConnectionError("down"))

        with patch("silvasonic.core.service_context.Redis", redis_cls):
            ctx = ServiceContext(service_name="recorder", service_port=9500)
            await asyncio.wait_for(ctx.setup(), timeout=1.0)
            task = ctx._redis_retry_task
            assert task is not None
            assert not task.done()

            await ctx.teardown()

            assert task.done()
            assert ctx.heartbeat is not None
            assert ctx.heartbeat.redis is None

    @pytest.mark.asyncio
    @patch("silvasonic.core.service_context.start_health_server")
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    @patch("silvasonic.core.service_context.get_redis_connection", new_callable=AsyncMock)
    async def test_invalid_redis_url_disables_heartbeat(
        self,
        mock_redis: AsyncMock,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        mock_health_srv: MagicMock,
    ) -> None:
        """A URL no client can be built from leaves Redis off, no retry; the file stays."""
        mock_redis.return_value = None

        ctx = ServiceContext(service_name="test", service_port=9999, redis_url="not-a-url")
        await ctx.setup()

        assert ctx.heartbeat is not None
        assert ctx.heartbeat.redis is None
        assert ctx._redis_retry_task is None
        await ctx.teardown()


@pytest.mark.unit
class TestServiceContextNativeMode:
    """Native unit runtime mode: no-HTTP, no-Redis, and sd_notify lifecycle (ADR-0042)."""

    @pytest.mark.parametrize("raw_value", ["false", "False", "0", "no", "off"])
    @patch("silvasonic.core.service_context.start_health_server")
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    async def test_health_http_disabled_via_env_opens_no_server(
        self,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        mock_health_srv: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
        raw_value: str,
    ) -> None:
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", raw_value)
        ctx = ServiceContext(service_name="controller", service_port=9100, redis_url="")
        await ctx.setup()
        try:
            mock_health_srv.assert_not_called()
            assert ctx._health_server is None
        finally:
            await ctx.teardown()

    @pytest.mark.parametrize("redis_arg", ["", "   ", None])
    @patch("silvasonic.core.service_context.start_health_server")
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    @patch("silvasonic.core.service_context.get_redis_connection", new_callable=AsyncMock)
    async def test_empty_or_none_redis_url_skips_redis_completely(
        self,
        mock_get_redis: AsyncMock,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        mock_health_srv: MagicMock,
        redis_arg: str | None,
    ) -> None:
        mock_rc.return_value.collect.return_value = {"cpu_percent": 1.0}
        with (
            patch("silvasonic.core.service_context.Redis") as mock_redis_cls,
            patch("silvasonic.core.service_context.logger") as mock_logger,
        ):
            ctx = ServiceContext(service_name="processor", service_port=9200, redis_url=redis_arg)
            assert ctx.redis_url is None
            await ctx.setup()
            try:
                mock_get_redis.assert_not_awaited()
                mock_redis_cls.from_url.assert_not_called()
                mock_logger.warning.assert_not_called()
                assert ctx._redis is None
                assert ctx._redis_retry_task is None
                assert ctx.heartbeat is not None
                assert ctx.heartbeat.redis is None
            finally:
                await ctx.teardown()

    @patch("silvasonic.core.service_context.start_health_server")
    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    @patch("silvasonic.core.service_context.get_redis_connection", new_callable=AsyncMock)
    async def test_omitted_redis_url_reads_empty_env_and_disables_redis(
        self,
        mock_get_redis: AsyncMock,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        mock_health_srv: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("SILVASONIC_REDIS_URL", "")
        with patch("silvasonic.core.service_context.Redis") as mock_redis_cls:
            ctx = ServiceContext(service_name="controller", service_port=9100)
            assert ctx.redis_url is None
            await ctx.setup()
            try:
                mock_get_redis.assert_not_awaited()
                mock_redis_cls.from_url.assert_not_called()
                assert ctx._redis_retry_task is None
            finally:
                await ctx.teardown()

    def test_omitted_redis_url_reads_custom_env_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SILVASONIC_REDIS_URL", "redis://custom:6379/2")
        ctx = ServiceContext(service_name="controller", service_port=9100)
        assert ctx.redis_url == "redis://custom:6379/2"

    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    async def test_sd_notify_ready_watchdog_and_stopping_lifecycle(
        self,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        mock_rc.return_value.collect.return_value = {"cpu_percent": 1.0}
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.setenv("WATCHDOG_USEC", "60000")  # half = 0.03 s
        monkeypatch.delenv("WATCHDOG_PID", raising=False)

        events: list[str] = []
        first_watchdog = asyncio.Event()

        def _on_watchdog() -> bool:
            events.append("WATCHDOG")
            first_watchdog.set()
            return True

        with (
            patch(
                "silvasonic.core.service_context.sd_notify.ready",
                side_effect=lambda: events.append("READY") or True,
            ),
            patch(
                "silvasonic.core.service_context.sd_notify.watchdog",
                side_effect=_on_watchdog,
            ),
            patch(
                "silvasonic.core.service_context.sd_notify.stopping",
                side_effect=lambda: events.append("STOPPING") or True,
            ),
        ):
            ctx = ServiceContext(
                service_name="controller",
                service_port=9100,
                redis_url="",
                heartbeat_interval=10.0,
            )
            await ctx.setup()
            try:
                assert events[0] == "READY"
                await asyncio.wait_for(first_watchdog.wait(), timeout=5.0)
                before_unhealthy = events.count("WATCHDOG")
                assert before_unhealthy >= 1

                # Expire liveness -> watchdog must stop sending WATCHDOG=1.
                ctx.health._liveness_timeout = 0.01
                ctx.health.touch()
                await asyncio.sleep(0.03)
                assert not ctx.health.is_live()
                snapshot = events.count("WATCHDOG")
                await asyncio.sleep(0.08)
                assert events.count("WATCHDOG") == snapshot
            finally:
                await ctx.teardown()

        assert events[-1] == "STOPPING"

    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    async def test_meta_provider_registered_after_setup_publishes_without_interval_delay(
        self,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Loop starts immediately (no initial_delay) so post-setup meta appears promptly (L1)."""
        import json

        mock_rc.return_value.collect.return_value = {"cpu_percent": 1.0}
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(tmp_path))

        ctx = ServiceContext(
            service_name="controller",
            service_port=9100,
            instance_id="controller",
            redis_url="",
            heartbeat_interval=10.0,
        )
        await ctx.setup()
        try:
            ctx.set_meta_provider(lambda: {"host_resources": {"load": 0.2}})
            status_file = tmp_path / "controller" / "status.json"
            deadline = asyncio.get_running_loop().time() + 1.0
            meta: dict[str, Any] = {}
            while asyncio.get_running_loop().time() < deadline:
                meta = json.loads(status_file.read_text(encoding="utf-8"))["meta"]
                if "host_resources" in meta:
                    break
                await asyncio.sleep(0.01)
            assert meta.get("host_resources") == {"load": 0.2}
        finally:
            await ctx.teardown()

    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    async def test_warns_when_notify_socket_is_set_and_ready_fails(
        self,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Lost READY=1 while NOTIFY_SOCKET is set logs a warning instead of failing silently."""
        mock_rc.return_value.collect.return_value = {"cpu_percent": 1.0}
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.setenv("NOTIFY_SOCKET", "/run/systemd/notify")

        with (
            patch("silvasonic.core.service_context.sd_notify.ready", return_value=False),
            patch("silvasonic.core.service_context.logger") as mock_logger,
        ):
            ctx = ServiceContext(service_name="controller", service_port=9100, redis_url="")
            await ctx.setup()
            await ctx.teardown()

        warned_events = [call.args[0] for call in mock_logger.warning.call_args_list]
        assert "sd_notify_ready_failed" in warned_events

    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    async def test_no_warning_when_notify_socket_unset(
        self,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Unset NOTIFY_SOCKET is a normal no-op with no sd_notify warning."""
        mock_rc.return_value.collect.return_value = {"cpu_percent": 1.0}
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.delenv("NOTIFY_SOCKET", raising=False)

        with (
            patch("silvasonic.core.service_context.sd_notify.ready", return_value=False),
            patch("silvasonic.core.service_context.logger") as mock_logger,
        ):
            ctx = ServiceContext(service_name="controller", service_port=9100, redis_url="")
            await ctx.setup()
            await ctx.teardown()

        warned_events = [call.args[0] for call in mock_logger.warning.call_args_list]
        assert "sd_notify_ready_failed" not in warned_events

    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    async def test_initial_status_file_is_written_before_sd_notify_ready(
        self,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """READY=1 is emitted only after the initial status.json is already on disk (L2)."""
        from silvasonic.core.runtime_status import StatusFileWriter

        mock_rc.return_value.collect.return_value = {"cpu_percent": 1.0}
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(tmp_path))

        status_file = tmp_path / "controller" / "status.json"
        order: list[str] = []
        status_existed_at_ready: list[bool] = []
        orig_write = StatusFileWriter.write

        def spy_write(self_writer: StatusFileWriter, payload: str) -> bool:
            written = orig_write(self_writer, payload)
            order.append("STATUS_WRITE")
            return written

        def spy_ready() -> bool:
            status_existed_at_ready.append(status_file.is_file())
            order.append("READY")
            return True

        with (
            patch.object(StatusFileWriter, "write", spy_write),
            patch("silvasonic.core.service_context.sd_notify.ready", side_effect=spy_ready),
        ):
            ctx = ServiceContext(
                service_name="controller",
                service_port=9100,
                instance_id="controller",
                redis_url="",
                heartbeat_interval=10.0,
            )
            await ctx.setup()
            await ctx.teardown()

        assert status_existed_at_ready == [True]
        assert order[:2] == ["STATUS_WRITE", "READY"]

    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    async def test_watchdog_interval_capped_by_heartbeat_interval(
        self,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Watchdog uses min(WATCHDOG_USEC/2, heartbeat_interval), not WATCHDOG_USEC/2 alone."""
        mock_rc.return_value.collect.return_value = {"cpu_percent": 1.0}
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        # half_watchdog_s = 30.0 s, far larger than heartbeat_interval = 0.03 s.
        monkeypatch.setenv("WATCHDOG_USEC", "60000000")
        monkeypatch.delenv("WATCHDOG_PID", raising=False)

        ticks: list[str] = []
        second_tick = asyncio.Event()

        def _on_watchdog() -> bool:
            ticks.append("WATCHDOG")
            if len(ticks) >= 2:
                second_tick.set()
            return True

        with patch(
            "silvasonic.core.service_context.sd_notify.watchdog",
            side_effect=_on_watchdog,
        ):
            ctx = ServiceContext(
                service_name="controller",
                service_port=9100,
                redis_url="",
                heartbeat_interval=0.03,
            )
            await ctx.setup()
            try:
                await asyncio.wait_for(second_tick.wait(), timeout=5.0)
            finally:
                await ctx.teardown()

        assert len(ticks) >= 2

    @patch("silvasonic.core.service_context.configure_logging")
    @patch("silvasonic.core.service_context.ResourceCollector")
    @patch("silvasonic.core.service_context.get_redis_connection", new_callable=AsyncMock)
    async def test_setup_does_not_block_on_hanging_redis_set(
        self,
        mock_get_redis: AsyncMock,
        mock_rc: MagicMock,
        mock_logging: MagicMock,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Initial heartbeat before READY=1 writes only status.json and never awaits Redis."""
        mock_rc.return_value.collect.return_value = {"cpu_percent": 1.0}
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(tmp_path))

        hang = asyncio.Event()
        hanging_redis = AsyncMock()

        async def stall_set(*_args: Any, **_kwargs: Any) -> None:
            await hang.wait()

        hanging_redis.set = AsyncMock(side_effect=stall_set)
        hanging_redis.aclose = AsyncMock()
        mock_get_redis.return_value = hanging_redis

        ctx = ServiceContext(
            service_name="recorder",
            service_port=9500,
            instance_id="rec-01",
            redis_url="redis://localhost:6379/0",
            heartbeat_interval=10.0,
        )
        try:
            await asyncio.wait_for(ctx.setup(), timeout=0.5)
            assert (tmp_path / "rec-01" / "status.json").is_file()
        finally:
            hang.set()
            await ctx.teardown()
