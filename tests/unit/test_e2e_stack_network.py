"""Unit tests for E2E stack fixed host entries (R4) and network diagnostics (R5)."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from silvasonic.test_utils import stack as stack_helpers

from tests.e2e import _browser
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
        gateway_container = _fake_container(
            _FakeWrapped(
                name="gateway",
                reloaded_attrs={
                    "NetworkSettings": {"Networks": {"stack-net-live": {"IPAddress": "10.89.0.4"}}}
                },
            )
        )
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

        stack_fn = e2e_conftest.stack._fixture_function
        with (
            patch.object(e2e_conftest, "seed", side_effect=fake_seed),
            patch.object(e2e_conftest, "Network", side_effect=fake_net),
            patch.object(e2e_conftest, "redis_on", side_effect=fake_redis),
            patch.object(e2e_conftest, "api_on", side_effect=fake_api),
            patch.object(e2e_conftest, "gateway_on", side_effect=fake_gateway),
        ):
            gen = stack_fn(tmp_factory)
            built = next(gen)
            with pytest.raises(StopIteration):
                next(gen)

        assert captured_gateway_call == {
            "net": network,
            "aliases": (e2e_conftest.GATEWAY_ALIAS,),
            "extra_hosts": {stack_helpers.API_ALIAS: "10.89.0.3"},
        }
        assert built.base_url == f"http://{e2e_conftest.GATEWAY_ALIAS}"
        assert built.extra_hosts == {e2e_conftest.GATEWAY_ALIAS: "10.89.0.4"}
