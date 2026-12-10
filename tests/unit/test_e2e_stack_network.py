"""Unit tests for E2E stack fixed host entries (R4) and network diagnostics (R5)."""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from silvasonic.test_utils import stack as stack_helpers

from tests.e2e import _browser, test_app_on_stack
from tests.e2e import conftest as e2e_conftest


class _FakeWrapped:
    """Minimal stand-in for docker-py's ``Container`` with reloadable ``attrs``."""

    def __init__(
        self,
        *,
        name: str = "api-1",
        container_id: str = "deadbeef1234",
        initial_attrs: dict[str, object] | None = None,
        reloaded_attrs: dict[str, object] | None = None,
        status: str = "running",
    ) -> None:
        self.name = name
        self.id = container_id
        self.short_id = container_id[:12]
        self.status = status
        self.attrs: dict[str, object] = initial_attrs or {}
        self._reloaded_attrs = reloaded_attrs
        self.reload_calls = 0

    def reload(self) -> None:
        self.reload_calls += 1
        if self._reloaded_attrs is not None:
            self.attrs = self._reloaded_attrs


def _fake_container(wrapped: _FakeWrapped) -> MagicMock:
    container = MagicMock()
    container.get_wrapped_container.return_value = wrapped
    return container


def _fake_network(name: str = "stack-net-1", network_id: str | None = "net-id-1") -> MagicMock:
    network = MagicMock()
    network.name = name
    network._network = SimpleNamespace(id=network_id) if network_id is not None else None
    return network


def _fake_stack_http_handler(
    seeded: e2e_conftest.SeededStation,
) -> Callable[[httpx.Request], httpx.Response]:
    """Answer the host-side HTTP checks in ``test_app_on_stack.py`` without a network."""

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/station":
            return httpx.Response(200, json={"status": "ok"})
        if path == f"/api/v1/recordings/{seeded.recording}/audio":
            return httpx.Response(
                206,
                content=b"\x00" * 1024,
                headers={"content-range": "bytes 0-1023/4096"},
            )
        if path == f"/api/v1/recordings/{seeded.recording}/spectrogram":
            return httpx.Response(200, content=b"\x89PNG", headers={"content-type": "image/png"})
        if path == f"/api/v1/detections/{seeded.detection}/clip":
            return httpx.Response(200, content=b"RIFF")
        if path == f"/api/v1/recordings/{seeded.missing_recording}":
            return httpx.Response(
                200,
                json={
                    "raw": {"available": False},
                    "processed": {"available": False},
                    "deletion_reason": "missing",
                },
            )
        if path == f"/api/v1/recordings/{seeded.missing_recording}/audio":
            return httpx.Response(410, json={"code": "media_unavailable"})
        return httpx.Response(404, text=f"unexpected path: {path}")

    return handle


def _mock_httpx_client(
    handler: Callable[[httpx.Request], httpx.Response],
) -> Callable[..., httpx.Client]:
    """Return a factory matching ``httpx.Client(...)`` backed by ``httpx.MockTransport``."""
    real_client = httpx.Client

    def factory(**kwargs: Any) -> httpx.Client:
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    return factory


@pytest.mark.unit
class TestContainerIpOnNetwork:
    """``container_ip_on_network`` reads the live IP from the requested stack network."""

    def test_reloads_container_before_reading_ip_on_target_network(self) -> None:
        wrapped = _FakeWrapped(
            initial_attrs={"NetworkSettings": {"IPAddress": "", "Networks": {}}},
            reloaded_attrs={
                "NetworkSettings": {
                    "IPAddress": "172.17.0.99",
                    "Networks": {
                        "other-net": {"IPAddress": "10.90.0.5"},
                        "stack-net-1": {"IPAddress": "10.89.0.3"},
                    },
                }
            },
        )
        ip = e2e_conftest.container_ip_on_network(
            _fake_container(wrapped), _fake_network("stack-net-1")
        )
        assert ip == "10.89.0.3"
        assert wrapped.reload_calls == 1

    def test_strips_cidr_suffix_and_supports_ipv6_fallback(self) -> None:
        wrapped_v4 = _FakeWrapped(
            reloaded_attrs={
                "NetworkSettings": {"Networks": {"stack-net-1": {"IPAddress": "10.89.0.7/24"}}}
            }
        )
        assert (
            e2e_conftest.container_ip_on_network(
                _fake_container(wrapped_v4), _fake_network("stack-net-1")
            )
            == "10.89.0.7"
        )

        wrapped_v6 = _FakeWrapped(
            reloaded_attrs={
                "NetworkSettings": {
                    "Networks": {"stack-net-1": {"IPAddress": "", "GlobalIPv6Address": "fd00::12"}}
                }
            }
        )
        assert (
            e2e_conftest.container_ip_on_network(
                _fake_container(wrapped_v6), _fake_network("stack-net-1")
            )
            == "fd00::12"
        )

    def test_falls_back_to_matching_network_id(self) -> None:
        wrapped = _FakeWrapped(
            reloaded_attrs={
                "NetworkSettings": {
                    "Networks": {"podman-key": {"NetworkID": "net-id-99", "IPAddress": "10.89.1.4"}}
                }
            }
        )
        ip = e2e_conftest.container_ip_on_network(
            _fake_container(wrapped),
            _fake_network("stack-net-99", network_id="net-id-99"),
        )
        assert ip == "10.89.1.4"

    @pytest.mark.parametrize(
        ("reloaded_attrs", "match"),
        [
            (
                {"NetworkSettings": {"Networks": {"other": {"IPAddress": "10.89.0.2"}}}},
                "not attached",
            ),
            (
                {"NetworkSettings": {"Networks": {"stack-net-1": {"IPAddress": ""}}}},
                "no IP address",
            ),
            (
                {"NetworkSettings": {"Networks": {"stack-net-1": {"IPAddress": "not-an-ip"}}}},
                "invalid IP",
            ),
        ],
        ids=["wrong-network", "empty-ip", "invalid-ip"],
    )
    def test_raises_clear_runtime_error_when_address_unavailable(
        self, reloaded_attrs: dict[str, object], match: str
    ) -> None:
        wrapped = _FakeWrapped(reloaded_attrs=reloaded_attrs)
        with pytest.raises(RuntimeError, match=match):
            e2e_conftest.container_ip_on_network(
                _fake_container(wrapped), _fake_network("stack-net-1")
            )


@pytest.mark.unit
class TestStackExtraHosts:
    """Gateway and browser receive fixed ``extra_hosts`` while keeping names and log config."""

    def test_gateway_on_passes_extra_hosts_while_preserving_k8s_file_log_config(self) -> None:
        docker_container = MagicMock()
        for method in (
            "with_kwargs",
            "with_exposed_ports",
            "with_env",
            "with_network",
            "with_network_aliases",
        ):
            getattr(docker_container, method).return_value = docker_container

        network = _fake_network()
        with (
            patch.object(stack_helpers, "require_image"),
            patch.object(stack_helpers, "wait_for_log"),
            patch.object(stack_helpers, "DockerContainer", return_value=docker_container),
            stack_helpers.gateway_on(
                network,
                e2e_conftest.GATEWAY_ALIAS,
                extra_hosts={stack_helpers.API_ALIAS: "10.89.0.3"},
            ),
        ):
            pass

        docker_container.with_kwargs.assert_called_once_with(
            log_config={"type": "k8s-file"},
            extra_hosts={"api": "10.89.0.3"},
        )
        docker_container.with_network.assert_called_once_with(network)
        docker_container.with_network_aliases.assert_called_once_with(e2e_conftest.GATEWAY_ALIAS)

    def test_gateway_on_without_extra_hosts_omits_extra_hosts_kwarg(self) -> None:
        docker_container = MagicMock()
        for method in (
            "with_kwargs",
            "with_exposed_ports",
            "with_env",
            "with_network",
            "with_network_aliases",
        ):
            getattr(docker_container, method).return_value = docker_container

        with (
            patch.object(stack_helpers, "require_image"),
            patch.object(stack_helpers, "wait_for_log"),
            patch.object(stack_helpers, "DockerContainer", return_value=docker_container),
            stack_helpers.gateway_on(_fake_network()),
        ):
            pass

        docker_container.with_kwargs.assert_called_once_with(log_config={"type": "k8s-file"})

    def test_run_playwright_passes_extra_hosts_and_keeps_base_url(self, tmp_path: Path) -> None:
        results = tmp_path / "results"
        results.mkdir()

        wrapped = MagicMock()
        wrapped.wait.return_value = {"StatusCode": 0}
        wrapped.logs.return_value = b"passed\n"

        container = MagicMock()
        for method in (
            "with_kwargs",
            "with_volume_mapping",
            "with_env",
            "with_network",
            "with_command",
        ):
            getattr(container, method).return_value = container
        container.get_wrapped_container.return_value = wrapped

        network = _fake_network()
        base_url = f"http://{e2e_conftest.GATEWAY_ALIAS}"
        with patch.object(_browser, "DockerContainer", return_value=container):
            run = _browser.run_playwright(
                network,
                base_url,
                ("smoke", "pw"),
                {"recording": "rec-1"},
                results,
                timeout_s=60,
                extra_hosts={e2e_conftest.GATEWAY_ALIAS: "10.89.0.4"},
            )

        assert run == _browser.BrowserRun(exit_code=0, output="passed\n")
        container.with_kwargs.assert_called_once_with(
            log_config={"type": "k8s-file"},
            mem_limit=_browser.MEMORY_LIMIT,
            shm_size="1g",
            security_opt=["label=disable"],
            working_dir="/work",
            extra_hosts={e2e_conftest.GATEWAY_ALIAS: "10.89.0.4"},
        )
        assert ("SILVASONIC_E2E_BASE_URL", base_url) in [
            c.args for c in container.with_env.call_args_list
        ]
        container.stop.assert_called_once()

    def test_stack_requires_extra_hosts(self) -> None:
        stack_cls: Any = e2e_conftest.Stack
        with pytest.raises(TypeError, match="extra_hosts"):
            stack_cls(
                network=_fake_network(),
                base_url=f"http://{e2e_conftest.GATEWAY_ALIAS}",
                host_url="http://127.0.0.1:18080",
                station=e2e_conftest.SeededStation(
                    recording="rec-1",
                    detection="det-1",
                    missing_recording="rec-2",
                ),
            )

    def test_stack_fixture_wires_live_api_and_gateway_ips_into_extra_hosts(
        self, tmp_path: Path
    ) -> None:
        network = _fake_network("stack-net-live")
        redis_container = _fake_container(
            _FakeWrapped(
                name="redis",
                reloaded_attrs={
                    "NetworkSettings": {"Networks": {"stack-net-live": {"IPAddress": "10.89.0.2"}}}
                },
            )
        )
        api_container = _fake_container(
            _FakeWrapped(
                name="api",
                reloaded_attrs={
                    "NetworkSettings": {"Networks": {"stack-net-live": {"IPAddress": "10.89.0.3"}}}
                },
            )
        )
        api_container.get_logs.return_value = (b"api-ready\n", b"")
        gateway_container = _fake_container(
            _FakeWrapped(
                name="gateway",
                container_id="cid-gw-live",
                reloaded_attrs={
                    "NetworkSettings": {"Networks": {"stack-net-live": {"IPAddress": "10.89.0.4"}}}
                },
            )
        )
        gateway_container.get_logs.return_value = (b"gateway-ready\n", b"")
        gateway_container.get_container_host_ip.return_value = "127.0.0.1"
        gateway_container.get_exposed_port.return_value = "18080"

        captured_gateway_call: dict[str, object] = {}

        @contextmanager
        def fake_net() -> Generator[MagicMock]:
            yield network

        @contextmanager
        def fake_redis(_net: object) -> Generator[MagicMock]:
            yield redis_container

        @contextmanager
        def fake_api(_net: object, _db: object, _ws: object) -> Generator[MagicMock]:
            yield api_container

        @contextmanager
        def fake_gateway(
            net: object,
            *aliases: str,
            extra_hosts: dict[str, str] | None = None,
        ) -> Generator[MagicMock]:
            captured_gateway_call["net"] = net
            captured_gateway_call["aliases"] = aliases
            captured_gateway_call["extra_hosts"] = extra_hosts
            yield gateway_container

        tmp_factory = MagicMock()
        tmp_factory.mktemp.return_value = tmp_path / "e2e-station"

        async def fake_seed(_db: Path, _ws: Path) -> object:
            return SimpleNamespace(recording="rec-1")

        def fake_diag_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["podman", "network", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="[]\n", stderr="")
            if cmd[:2] == ["podman", "exec"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="10.89.0.3 api\n", stderr="")
            raise AssertionError(f"unexpected command: {cmd}")

        stack_fn = e2e_conftest.stack._fixture_function
        with (
            patch.object(e2e_conftest, "seed", side_effect=fake_seed),
            patch.object(e2e_conftest, "Network", side_effect=fake_net),
            patch.object(e2e_conftest, "redis_on", side_effect=fake_redis),
            patch.object(e2e_conftest, "api_on", side_effect=fake_api),
            patch.object(e2e_conftest, "gateway_on", side_effect=fake_gateway),
            patch.object(e2e_conftest.subprocess, "run", side_effect=fake_diag_run),
        ):
            gen = stack_fn(tmp_factory)
            built = next(gen)
            diag_report = built.diagnostics()
            with pytest.raises(StopIteration):
                next(gen)

        assert captured_gateway_call == {
            "net": network,
            "aliases": (e2e_conftest.GATEWAY_ALIAS,),
            "extra_hosts": {stack_helpers.API_ALIAS: "10.89.0.3"},
        }
        assert built.base_url == f"http://{e2e_conftest.GATEWAY_ALIAS}"
        assert built.extra_hosts == {e2e_conftest.GATEWAY_ALIAS: "10.89.0.4"}
        assert "[gateway lookup api]" in diag_report
        assert "10.89.0.3" in diag_report

    def test_app_on_stack_passes_stack_extra_hosts_to_run_playwright(self, tmp_path: Path) -> None:
        seeded = e2e_conftest.SeededStation(
            recording="rec-1",
            detection="det-1",
            missing_recording="rec-missing",
        )
        fake_stack = e2e_conftest.Stack(
            network=_fake_network("stack-net-body"),
            base_url=f"http://{e2e_conftest.GATEWAY_ALIAS}",
            host_url="http://127.0.0.1:18080",
            station=seeded,
            extra_hosts={e2e_conftest.GATEWAY_ALIAS: "10.89.0.4"},
            diagnostics=lambda: "[gateway lookup api]\n10.89.0.3 api",
        )
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        passing = _browser.BrowserRun(exit_code=0, output="ok\n")

        with (
            patch.object(
                test_app_on_stack.httpx,
                "Client",
                side_effect=_mock_httpx_client(_fake_stack_http_handler(seeded)),
            ),
            patch.object(
                test_app_on_stack,
                "run_playwright",
                return_value=passing,
            ) as mock_run,
        ):
            test_app_on_stack.test_station_app_on_the_stack(
                None, fake_stack, ("smoke", "pw"), results_dir
            )

        mock_run.assert_called_once_with(
            fake_stack.network,
            fake_stack.base_url,
            ("smoke", "pw"),
            seeded.as_env(),
            results_dir,
            test_app_on_stack.BROWSER_TIMEOUT_S,
            extra_hosts=fake_stack.extra_hosts,
        )
        assert not results_dir.exists()

    def test_app_on_stack_includes_diagnostics_when_browser_wait_raises(
        self, tmp_path: Path
    ) -> None:
        seeded = e2e_conftest.SeededStation(
            recording="rec-1",
            detection="det-1",
            missing_recording="rec-missing",
        )
        diag_text = "[gateway lookup api]\nhosts entry (getent hosts): 10.89.0.3 api"
        fake_stack = e2e_conftest.Stack(
            network=_fake_network("stack-net-hang"),
            base_url=f"http://{e2e_conftest.GATEWAY_ALIAS}",
            host_url="http://127.0.0.1:18080",
            station=seeded,
            extra_hosts={e2e_conftest.GATEWAY_ALIAS: "10.89.0.4"},
            diagnostics=lambda: diag_text,
        )
        results_dir = tmp_path / "results"
        results_dir.mkdir()

        wrapped = MagicMock()
        wrapped.wait.side_effect = TimeoutError("read timed out waiting for container")
        wrapped.logs.return_value = b"running web/e2e-stack/live.spec.ts\n"

        container = MagicMock()
        for method in (
            "with_kwargs",
            "with_volume_mapping",
            "with_env",
            "with_network",
            "with_command",
        ):
            getattr(container, method).return_value = container
        container.get_wrapped_container.return_value = wrapped

        with (
            patch.object(
                test_app_on_stack.httpx,
                "Client",
                side_effect=_mock_httpx_client(_fake_stack_http_handler(seeded)),
            ),
            patch.object(_browser, "DockerContainer", return_value=container),
            pytest.raises(AssertionError) as exc_info,
        ):
            test_app_on_stack.test_station_app_on_the_stack(
                None, fake_stack, ("smoke", "pw"), results_dir
            )

        failure_text = str(exc_info.value)
        assert diag_text in failure_text
        assert "read timed out waiting for container" in failure_text
        assert "running web/e2e-stack/live.spec.ts" in failure_text
        wrapped.wait.assert_called_once_with(timeout=test_app_on_stack.BROWSER_TIMEOUT_S)
        container.stop.assert_called_once()
        assert results_dir.exists()

    def test_app_on_stack_includes_diagnostics_when_wait_raises_and_logs_fail(
        self, tmp_path: Path
    ) -> None:
        seeded = e2e_conftest.SeededStation(
            recording="rec-1",
            detection="det-1",
            missing_recording="rec-missing",
        )
        diag_text = "[gateway lookup api]\nhosts entry (getent hosts): 10.89.0.3 api"
        fake_stack = e2e_conftest.Stack(
            network=_fake_network("stack-net-hang-nologs"),
            base_url=f"http://{e2e_conftest.GATEWAY_ALIAS}",
            host_url="http://127.0.0.1:18080",
            station=seeded,
            extra_hosts={e2e_conftest.GATEWAY_ALIAS: "10.89.0.4"},
            diagnostics=lambda: diag_text,
        )
        results_dir = tmp_path / "results"
        results_dir.mkdir()

        wrapped = MagicMock()
        wrapped.wait.side_effect = TimeoutError("wait timed out")
        wrapped.logs.side_effect = RuntimeError("socket closed")

        container = MagicMock()
        for method in (
            "with_kwargs",
            "with_volume_mapping",
            "with_env",
            "with_network",
            "with_command",
        ):
            getattr(container, method).return_value = container
        container.get_wrapped_container.return_value = wrapped

        with (
            patch.object(
                test_app_on_stack.httpx,
                "Client",
                side_effect=_mock_httpx_client(_fake_stack_http_handler(seeded)),
            ),
            patch.object(_browser, "DockerContainer", return_value=container),
            pytest.raises(AssertionError) as exc_info,
        ):
            test_app_on_stack.test_station_app_on_the_stack(
                None, fake_stack, ("smoke", "pw"), results_dir
            )

        failure_text = str(exc_info.value)
        assert diag_text in failure_text
        assert "wait timed out" in failure_text
        container.stop.assert_called_once()
        assert results_dir.exists()

    @pytest.mark.parametrize(
        "mode",
        ["timeout", "bad-gateway"],
    )
    def test_app_on_stack_includes_diagnostics_when_host_http_check_raises(
        self, tmp_path: Path, mode: str
    ) -> None:
        seeded = e2e_conftest.SeededStation(
            recording="rec-1",
            detection="det-1",
            missing_recording="rec-missing",
        )
        diag_text = "[gateway lookup api]\nhosts entry (getent hosts): 10.89.0.3 api"
        fake_stack = e2e_conftest.Stack(
            network=_fake_network("stack-net-http"),
            base_url=f"http://{e2e_conftest.GATEWAY_ALIAS}",
            host_url="http://127.0.0.1:18080",
            station=seeded,
            extra_hosts={e2e_conftest.GATEWAY_ALIAS: "10.89.0.4"},
            diagnostics=lambda: diag_text,
        )
        results_dir = tmp_path / "results"
        results_dir.mkdir()

        def failing_handler(request: httpx.Request) -> httpx.Response:
            if mode == "timeout":
                raise httpx.ReadTimeout("gateway read timeout", request=request)
            return httpx.Response(502, text="bad gateway")

        with (
            patch.object(
                test_app_on_stack.httpx,
                "Client",
                side_effect=_mock_httpx_client(failing_handler),
            ),
            patch.object(test_app_on_stack, "run_playwright") as mock_run,
            pytest.raises(AssertionError) as exc_info,
        ):
            test_app_on_stack.test_station_app_on_the_stack(
                None, fake_stack, ("smoke", "pw"), results_dir
            )

        failure_text = str(exc_info.value)
        assert diag_text in failure_text
        if mode == "timeout":
            assert "gateway read timeout" in failure_text
        mock_run.assert_not_called()
        assert results_dir.exists()


def _container_with_logs(
    name: str,
    network_name: str,
    ip: str,
    *,
    container_id: str,
    logs: bytes = b"ready\n",
) -> MagicMock:
    wrapped = _FakeWrapped(
        name=name,
        container_id=container_id,
        reloaded_attrs={"NetworkSettings": {"Networks": {network_name: {"IPAddress": ip}}}},
    )
    container = _fake_container(wrapped)
    container.get_logs.return_value = (logs, b"")
    return container


@pytest.mark.unit
class TestStackDiagnostics:
    """Failure diagnostics include network inspect, container IPs and gateway lookup (R5)."""

    def test_includes_network_inspect_addresses_and_gateway_lookup_after_tails(self) -> None:
        network = _fake_network("stack-net-diag")
        redis = _container_with_logs("redis", "stack-net-diag", "10.89.0.2", container_id="cid-r")
        api = _container_with_logs(
            "api", "stack-net-diag", "10.89.0.3", container_id="cid-a", logs=b"api-tail-line\n"
        )
        gateway = _container_with_logs(
            "gateway",
            "stack-net-diag",
            "10.89.0.4",
            container_id="cid-gw",
            logs=b"gateway-tail-line\n",
        )

        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd == ["podman", "network", "inspect", "stack-net-diag"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout='[{"name": "stack-net-diag", "dns_enabled": true}]\n', stderr=""
                )
            if cmd == ["podman", "exec", "cid-gw", "getent", "hosts", "api"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="10.89.0.3         api\n", stderr=""
                )
            if cmd == ["podman", "exec", "cid-gw", "nslookup", "api"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=(
                        "Server:\t\t10.89.0.1\n"
                        "Address:\t10.89.0.1:53\n"
                        "\n"
                        "Name:\tapi\n"
                        "Address: 10.89.0.3\n"
                    ),
                    stderr="",
                )
            raise AssertionError(f"unexpected command: {cmd}")

        with patch.object(e2e_conftest.subprocess, "run", side_effect=fake_run):
            report = e2e_conftest.stack_diagnostics(network, redis=redis, api=api, gateway=gateway)

        assert calls == [
            ["podman", "network", "inspect", "stack-net-diag"],
            ["podman", "exec", "cid-gw", "getent", "hosts", "api"],
            ["podman", "exec", "cid-gw", "nslookup", "api"],
        ]
        assert len(report.split("\n\n")) == 5
        markers = [
            "[api status=running]",
            "[gateway status=running]",
            "[network stack-net-diag]",
            "[network addresses on stack-net-diag]",
            "[gateway lookup api]",
        ]
        positions = [report.index(marker) for marker in markers]
        assert positions == sorted(positions), report
        assert "api-tail-line" in report
        assert "gateway-tail-line" in report
        assert '"dns_enabled": true' in report
        assert "redis: 10.89.0.2" in report
        assert "api: 10.89.0.3" in report
        assert "gateway: 10.89.0.4" in report
        assert "hosts entry (getent hosts): 10.89.0.3         api" in report
        assert "network DNS (nslookup):" in report
        assert "Address:\t10.89.0.1:53" in report
        assert "Address: 10.89.0.3" in report

    def test_gateway_lookup_falls_back_to_available_dns_tool(self) -> None:
        network = _fake_network("stack-net-dig")
        redis = _container_with_logs("redis", "stack-net-dig", "10.89.0.2", container_id="cid-r")
        api = _container_with_logs("api", "stack-net-dig", "10.89.0.3", container_id="cid-a")
        gateway = _container_with_logs(
            "gateway", "stack-net-dig", "10.89.0.4", container_id="cid-gw"
        )

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["podman", "network", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="[]\n", stderr="")
            if cmd == ["podman", "exec", "cid-gw", "getent", "hosts", "api"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="10.89.0.3 api\n", stderr="")
            if cmd == ["podman", "exec", "cid-gw", "nslookup", "api"]:
                return subprocess.CompletedProcess(
                    cmd,
                    127,
                    stdout="",
                    stderr="Error: crun: executable file `nslookup` not found in $PATH",
                )
            if cmd == ["podman", "exec", "cid-gw", "dig", "+noall", "+answer", "+comments", "api"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=(
                        ";; ->>HEADER<<- opcode: QUERY, status: NOERROR\napi. 0 IN A 10.89.0.3\n"
                    ),
                    stderr="",
                )
            raise AssertionError(f"unexpected command: {cmd}")

        with patch.object(e2e_conftest.subprocess, "run", side_effect=fake_run):
            report = e2e_conftest.stack_diagnostics(network, redis=redis, api=api, gateway=gateway)

        assert "hosts entry (getent hosts): 10.89.0.3 api" in report
        assert "network DNS (dig):" in report
        assert "api. 0 IN A 10.89.0.3" in report

    def test_gateway_lookup_reports_missing_dns_tool_without_failing(self) -> None:
        network = _fake_network("stack-net-nodns")
        redis = _container_with_logs("redis", "stack-net-nodns", "10.89.0.2", container_id="cid-r")
        api = _container_with_logs("api", "stack-net-nodns", "10.89.0.3", container_id="cid-a")
        gateway = _container_with_logs(
            "gateway", "stack-net-nodns", "10.89.0.4", container_id="cid-gw"
        )

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["podman", "network", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="[]\n", stderr="")
            if cmd == ["podman", "exec", "cid-gw", "getent", "hosts", "api"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="10.89.0.3 api\n", stderr="")
            if cmd[:3] == ["podman", "exec", "cid-gw"]:
                return subprocess.CompletedProcess(
                    cmd,
                    127,
                    stdout="",
                    stderr=f"Error: executable file `{cmd[3]}` not found in $PATH",
                )
            raise AssertionError(f"unexpected command: {cmd}")

        with patch.object(e2e_conftest.subprocess, "run", side_effect=fake_run):
            report = e2e_conftest.stack_diagnostics(network, redis=redis, api=api, gateway=gateway)

        sections = report.split("\n\n")
        assert len(sections) == 5
        lookup_lines = sections[4].splitlines()
        assert lookup_lines == [
            "[gateway lookup api]",
            "hosts entry (getent hosts): 10.89.0.3 api",
            "network DNS: unavailable (no DNS lookup tool in container; "
            "tried nslookup, dig, drill, host)",
        ]

    def test_gateway_lookup_shows_dead_dns_beside_pinned_hosts_entry(self) -> None:
        network = _fake_network("stack-net-deaddns")
        redis = _container_with_logs(
            "redis", "stack-net-deaddns", "10.89.0.2", container_id="cid-r"
        )
        api = _container_with_logs("api", "stack-net-deaddns", "10.89.0.3", container_id="cid-a")
        gateway = _container_with_logs(
            "gateway", "stack-net-deaddns", "10.89.0.4", container_id="cid-gw"
        )

        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd[:3] == ["podman", "network", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="[]\n", stderr="")
            if cmd == ["podman", "exec", "cid-gw", "getent", "hosts", "api"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="10.89.0.3 api\n", stderr="")
            if cmd == ["podman", "exec", "cid-gw", "nslookup", "api"]:
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout="",
                    stderr=";; connection timed out; no servers could be reached\n",
                )
            raise AssertionError(f"unexpected command: {cmd}")

        with patch.object(e2e_conftest.subprocess, "run", side_effect=fake_run):
            report = e2e_conftest.stack_diagnostics(network, redis=redis, api=api, gateway=gateway)

        assert len(calls) == 3
        lookup_lines = report.split("\n\n")[4].splitlines()
        assert lookup_lines == [
            "[gateway lookup api]",
            "hosts entry (getent hosts): 10.89.0.3 api",
            "network DNS (nslookup): failed (exit 1): "
            ";; connection timed out; no servers could be reached",
        ]

    def test_unreadable_diagnostics_report_one_line_each_without_raising(self) -> None:
        network = _fake_network("stack-net-err")
        redis = _container_with_logs("redis", "stack-net-err", "10.89.0.2", container_id="cid-r")
        api = _fake_container(_FakeWrapped(name="api", reloaded_attrs={}))
        api.get_logs.return_value = (b"api-line\n", b"")
        gateway = MagicMock()
        gateway.get_wrapped_container.side_effect = RuntimeError("container already gone\ndetails")
        gateway.get_logs.side_effect = RuntimeError("no logs")

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["podman", "network", "inspect"]:
                return subprocess.CompletedProcess(
                    cmd, 125, stdout="", stderr="Error: network\nnot found\n"
                )
            raise AssertionError(f"unexpected command: {cmd}")

        with patch.object(e2e_conftest.subprocess, "run", side_effect=fake_run):
            report = e2e_conftest.stack_diagnostics(network, redis=redis, api=api, gateway=gateway)

        sections = report.split("\n\n")
        assert len(sections) == 5
        # Network inspect failure is reported on a single line.
        inspect_section = sections[2]
        assert len(inspect_section.splitlines()) == 1
        assert "unavailable" in inspect_section
        assert "125" in inspect_section
        assert "not found" in inspect_section
        # Address section keeps working entries and puts each error on one line.
        address_lines = sections[3].splitlines()
        assert len(address_lines) == 4
        assert address_lines[1] == "redis: 10.89.0.2"
        assert address_lines[2].startswith("api: unavailable (")
        assert address_lines[3].startswith("gateway: unavailable (")
        # Gateway lookup failure is reported on a single line.
        lookup_section = sections[4]
        assert len(lookup_section.splitlines()) == 1
        assert "unavailable" in lookup_section
        assert "container already gone" in lookup_section

    def test_subprocess_timeout_and_nonzero_lookup_are_one_line_and_non_fatal(self) -> None:
        network = _fake_network("stack-net-to")
        redis = _container_with_logs("redis", "stack-net-to", "10.89.0.2", container_id="cid-r")
        api = _container_with_logs("api", "stack-net-to", "10.89.0.3", container_id="cid-a")
        gateway = _container_with_logs(
            "gateway", "stack-net-to", "10.89.0.4", container_id="cid-gw"
        )

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["podman", "network", "inspect"]:
                raise subprocess.TimeoutExpired(cmd, 10)
            if cmd == ["podman", "exec", "cid-gw", "getent", "hosts", "api"]:
                return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="")
            if cmd == ["podman", "exec", "cid-gw", "nslookup", "api"]:
                raise subprocess.TimeoutExpired(cmd, 10)
            raise AssertionError(f"unexpected command: {cmd}")

        with patch.object(e2e_conftest.subprocess, "run", side_effect=fake_run):
            report = e2e_conftest.stack_diagnostics(network, redis=redis, api=api, gateway=gateway)

        sections = report.split("\n\n")
        assert len(sections[2].splitlines()) == 1
        assert "timed out" in sections[2]
        lookup_lines = sections[4].splitlines()
        assert len(lookup_lines) == 3
        assert lookup_lines[0] == "[gateway lookup api]"
        assert "hosts entry (getent hosts)" in lookup_lines[1]
        assert "exit 2" in lookup_lines[1]
        assert "no output" in lookup_lines[1]
        assert "network DNS (nslookup)" in lookup_lines[2]
        assert "timed out" in lookup_lines[2]
