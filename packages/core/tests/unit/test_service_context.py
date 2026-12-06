"""Unit tests for silvasonic.core.service_context module."""

import asyncio
import time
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
