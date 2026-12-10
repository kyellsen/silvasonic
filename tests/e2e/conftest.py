"""The stack the e2e tests drive the Station app on.

A seeded station (``_seed.py``) behind the API and the gateway as built, on a
network of its own; the browser is the pinned Playwright image
(``_browser.py``) on the same network.  Everything is removed when the session
ends: containers and network by their context managers, the database and the
workspaces with their directory.
"""

import asyncio
import ipaddress
import shutil
import subprocess
from collections.abc import Callable, Generator, Mapping, Sequence
from dataclasses import dataclass

import pytest
from silvasonic.test_utils.built_images import check_built_images
from silvasonic.test_utils.stack import (
    API_ALIAS,
    GATEWAY_TEST_PASSWORD,
    GATEWAY_TEST_USER,
    api_on,
    gateway_on,
    redis_on,
)
from testcontainers.core.container import DockerContainer
from testcontainers.core.network import Network

from ._browser import missing_prerequisite
from ._seed import SeededStation, seed

#: The gateway's name on the stack's network, the browser's base URL host.
GATEWAY_ALIAS = "test-gateway"
#: Seconds a diagnostic command may run before timing out on a failure path.
_DIAGNOSTIC_TIMEOUT_S = 10
#: Direct DNS query tools tried in order inside a container (bypassing ``/etc/hosts``).
_DNS_LOOKUP_TOOLS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("nslookup", ("nslookup",)),
    ("dig", ("dig", "+noall", "+answer", "+comments")),
    ("drill", ("drill",)),
    ("host", ("host",)),
)


def container_ip_on_network(container: DockerContainer, network: Network) -> str:
    """Return ``container``'s live IP address on ``network``.

    Reloads the wrapped container first because ``testcontainers`` keeps the
    pre-start attributes returned by ``create``. Fails loudly if ``container``
    is not attached to ``network`` or carries no valid address.
    """
    wrapped = container.get_wrapped_container()
    wrapped.reload()
    label = getattr(wrapped, "name", None) or getattr(wrapped, "short_id", None) or "unknown"
    attrs = wrapped.attrs or {}
    networks = (attrs.get("NetworkSettings") or {}).get("Networks") or {}
    endpoint = networks.get(network.name)
    if endpoint is None:
        raw_net = getattr(network, "_network", None)
        network_id = getattr(raw_net, "id", None)
        if isinstance(network_id, str) and network_id:
            endpoint = next(
                (
                    info
                    for info in networks.values()
                    if isinstance(info, dict) and info.get("NetworkID") == network_id
                ),
                None,
            )
    if not isinstance(endpoint, dict):
        msg = (
            f"container {label!r} is not attached to network {network.name!r} "
            f"(seen: {sorted(networks)})"
        )
        raise RuntimeError(msg)
    raw = str(endpoint.get("IPAddress") or endpoint.get("GlobalIPv6Address") or "").strip()
    address = raw.partition("/")[0].strip()
    if not address:
        msg = f"container {label!r} has no IP address on network {network.name!r}"
        raise RuntimeError(msg)
    try:
        ipaddress.ip_address(address)
    except ValueError as exc:
        msg = f"container {label!r} reported invalid IP {raw!r} on network {network.name!r}"
        raise RuntimeError(msg) from exc
    return address


def _container_tail(name: str, container: DockerContainer, *, lines: int = 40) -> str:
    """Return container status plus the tail of its stdout/stderr logs."""
    try:
        wrapped = container.get_wrapped_container()
        wrapped.reload()
        status = wrapped.status
    except Exception as exc:
        status = f"status-error({exc})"
    try:
        stdout, stderr = container.get_logs()
        combined = (stdout + stderr).decode(errors="replace").splitlines()
        tail = "\n".join(combined[-lines:]) if combined else "(no logs)"
    except Exception as exc:
        tail = f"(log-error: {exc})"
    return f"[{name} status={status}]\n{tail}"


def _one_line(text: str) -> str:
    """Collapse whitespace and newlines into a single diagnostic line."""
    return " ".join(text.split())


def _network_inspect(network: Network) -> str:
    """Return ``podman network inspect`` output for ``network``, or a one-line error."""
    try:
        result = subprocess.run(
            ["podman", "network", "inspect", network.name],
            capture_output=True,
            text=True,
            check=False,
            timeout=_DIAGNOSTIC_TIMEOUT_S,
        )
    except Exception as exc:
        return f"[network {network.name}] unavailable: {_one_line(str(exc))}"
    if result.returncode != 0:
        detail = _one_line(f"{result.stdout or ''} {result.stderr or ''}") or "no output"
        return f"[network {network.name}] unavailable (exit {result.returncode}): {detail}"
    body = (result.stdout or "").strip()
    if not body:
        return f"[network {network.name}] unavailable: empty inspect output"
    return f"[network {network.name}]\n{body}"


def _network_addresses(
    network: Network,
    containers: Sequence[tuple[str, DockerContainer]],
) -> str:
    """Return each stack container's live address on ``network``, or a one-line error."""
    lines = [f"[network addresses on {network.name}]"]
    for name, container in containers:
        try:
            address = container_ip_on_network(container, network)
        except Exception as exc:
            lines.append(f"{name}: unavailable ({_one_line(str(exc))})")
        else:
            lines.append(f"{name}: {address}")
    return "\n".join(lines)


def _format_lookup_value(label: str, output: str) -> str:
    """Format a lookup result under ``label`` without blank lines inside the block."""
    lines = [line.rstrip() for line in output.splitlines() if line.strip()]
    if len(lines) == 1:
        return f"{label}: {lines[0].strip()}"
    return f"{label}:\n" + "\n".join(lines)


def _is_missing_command(result: subprocess.CompletedProcess[str]) -> bool:
    """Return True when ``podman exec`` failed because the binary is absent in the container."""
    if result.returncode == 127:
        return True
    combined = f"{result.stdout or ''} {result.stderr or ''}".lower()
    return result.returncode in (125, 126) and (
        ("executable file" in combined and "not found" in combined)
        or "no such file or directory" in combined
    )


def _run_hosts_lookup(container_id: str, hostname: str) -> str:
    """Read the container's ``getent hosts`` answer (reads ``/etc/hosts`` first)."""
    label = "hosts entry (getent hosts)"
    try:
        result = subprocess.run(
            ["podman", "exec", container_id, "getent", "hosts", hostname],
            capture_output=True,
            text=True,
            check=False,
            timeout=_DIAGNOSTIC_TIMEOUT_S,
        )
    except Exception as exc:
        return f"{label}: unavailable: {_one_line(str(exc))}"
    output = "\n".join(
        part.strip() for part in (result.stdout or "", result.stderr or "") if part.strip()
    )
    if result.returncode != 0:
        detail = _one_line(output) or "no output"
        return f"{label}: failed (exit {result.returncode}): {detail}"
    if not output:
        return f"{label}: unavailable: no output"
    return _format_lookup_value(label, output)


def _run_dns_lookup(container_id: str, hostname: str) -> str:
    """Query the network's name service directly with whichever DNS tool the image carries."""
    for tool_name, tool_cmd in _DNS_LOOKUP_TOOLS:
        label = f"network DNS ({tool_name})"
        try:
            result = subprocess.run(
                ["podman", "exec", container_id, *tool_cmd, hostname],
                capture_output=True,
                text=True,
                check=False,
                timeout=_DIAGNOSTIC_TIMEOUT_S,
            )
        except Exception as exc:
            return f"{label}: unavailable: {_one_line(str(exc))}"
        if _is_missing_command(result):
            continue
        output = "\n".join(
            part.strip() for part in (result.stdout or "", result.stderr or "") if part.strip()
        )
        if result.returncode != 0:
            detail = _one_line(output) or "no output"
            return f"{label}: failed (exit {result.returncode}): {detail}"
        if not output:
            return f"{label}: unavailable: no output"
        return _format_lookup_value(label, output)
    tried = ", ".join(name for name, _ in _DNS_LOOKUP_TOOLS)
    return f"network DNS: unavailable (no DNS lookup tool in container; tried {tried})"


def _lookup_from_container(label: str, container: DockerContainer, hostname: str) -> str:
    """Report the container's ``getent hosts`` entry beside a direct network DNS query."""
    try:
        wrapped = container.get_wrapped_container()
        container_id = getattr(wrapped, "id", None) or getattr(wrapped, "name", None)
        if not container_id:
            return f"[{label} lookup {hostname}] unavailable: container has no id"
    except Exception as exc:
        return f"[{label} lookup {hostname}] unavailable: {_one_line(str(exc))}"
    cid = str(container_id)
    return "\n".join(
        (
            f"[{label} lookup {hostname}]",
            _run_hosts_lookup(cid, hostname),
            _run_dns_lookup(cid, hostname),
        )
    )


def stack_diagnostics(
    network: Network,
    *,
    redis: DockerContainer,
    api: DockerContainer,
    gateway: DockerContainer,
) -> str:
    """Collect API/gateway tails, network inspect, container IPs and gateway API lookup."""
    return "\n\n".join(
        (
            _container_tail("api", api),
            _container_tail("gateway", gateway),
            _network_inspect(network),
            _network_addresses(network, (("redis", redis), ("api", api), ("gateway", gateway))),
            _lookup_from_container("gateway", gateway, API_ALIAS),
        )
    )


@dataclass(frozen=True)
class Stack:
    """What a test needs to reach the running stack."""

    network: Network
    #: The base URL inside the stack's network (the browser's view).
    base_url: str
    #: The gateway's address from the host, for a test that asks it directly.
    host_url: str
    station: SeededStation
    #: Fixed ``/etc/hosts`` entries for the browser container (gateway alias → live IP).
    extra_hosts: Mapping[str, str]
    #: Snapshot of API/gateway logs and stack network diagnostics on failure.
    diagnostics: Callable[[], str] = lambda: ""


@pytest.fixture(scope="session", autouse=True)
def _images_of_this_build() -> None:
    """Fail before the first test if the images to start are not this run's build."""
    check_built_images("E2E tests")


@pytest.fixture(scope="session")
def _browser_ready() -> None:
    """Fail before starting containers if the browser run cannot happen here."""
    missing = missing_prerequisite()
    if missing is not None:
        pytest.fail(f"E2E browser run impossible: {missing}")


@pytest.fixture(scope="session")
def gateway_credentials() -> tuple[str, str]:
    """The (user, plaintext password) of the gateway's test login: ``httpCredentials``."""
    return (GATEWAY_TEST_USER, GATEWAY_TEST_PASSWORD)


@pytest.fixture(scope="session")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Generator[Stack]:
    """The seeded station behind the API and the gateway, for the whole session."""
    root = tmp_path_factory.mktemp("e2e-station")
    database, workspace = root / "database", root / "workspace"
    for directory in (database, workspace / "recorder", workspace / "birdnet"):
        directory.mkdir(parents=True)
    try:
        station = asyncio.run(seed(database, workspace))
        with (
            Network() as network,
            redis_on(network) as redis,
            api_on(network, database, workspace) as api,
        ):
            api_ip = container_ip_on_network(api, network)
            with gateway_on(
                network,
                GATEWAY_ALIAS,
                extra_hosts={API_ALIAS: api_ip},
            ) as gateway:
                gateway_ip = container_ip_on_network(gateway, network)
                host = gateway.get_container_host_ip()
                yield Stack(
                    network=network,
                    base_url=f"http://{GATEWAY_ALIAS}",
                    host_url=f"http://{host}:{gateway.get_exposed_port(80)}",
                    station=station,
                    extra_hosts={GATEWAY_ALIAS: gateway_ip},
                    diagnostics=lambda: stack_diagnostics(
                        network,
                        redis=redis,
                        api=api,
                        gateway=gateway,
                    ),
                )
    finally:
        # Database with its WAL, the recordings and the clip.
        shutil.rmtree(root, ignore_errors=True)
