"""End-to-end integration tests: API NetworkHelper client <-> real Network Helper server.

Exercises the real ``silvasonic.api.network_helper.NetworkHelper`` client over
a real Unix domain socket against ``UnixSocketServer`` + ``NetworkHelperService``
+ ``InMemoryNetworkManagerBackend``, verifying every operation, refusal,
checkpoint trial, and ``SO_PEERCRED`` rejection.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from pydantic import SecretStr
from silvasonic.api.network_helper import NetworkHelper
from silvasonic.apikit.problems import ApiError
from silvasonic.core.schemas import network
from silvasonic.network_helper.backend import InMemoryNetworkManagerBackend, TrialResult
from silvasonic.network_helper.server import PeerPolicy, UnixSocketServer
from silvasonic.network_helper.service import NetworkHelperService

_MAX_SOCKET_PATH_BYTES = 100
_MAX_SOCKET_RELATIVE = Path("network-helper.sock")
_SESSION_BASETEMP: Path | None = None


@pytest.fixture(scope="session", autouse=True)
def _record_session_basetemp(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Expose pytest's session basetemp to the socket-dir chooser helper."""
    global _SESSION_BASETEMP
    _SESSION_BASETEMP = tmp_path_factory.getbasetemp()
    try:
        yield
    finally:
        _SESSION_BASETEMP = None


def _fits_socket_limit(
    directory: Path,
    relative_socket: Path,
    limit: int = _MAX_SOCKET_PATH_BYTES,
) -> bool:
    return len(str(directory / relative_socket).encode("utf-8")) <= limit


def _try_mkdtemp(parent: Path, prefix: str, relative_socket: Path) -> Path | None:
    if not _fits_socket_limit(parent / f"{prefix}{'x' * 8}", relative_socket):
        return None
    try:
        parent.mkdir(parents=True, exist_ok=True)
        created = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
    except OSError:
        return None
    if not _fits_socket_limit(created, relative_socket):
        shutil.rmtree(created, ignore_errors=True)
        return None
    return created


def _clone_tmp_dir(
    prefix: str,
    *,
    checkout_root: Path | None = None,
    basetemp: Path | None = None,
) -> Path:
    """Return the first writable directory keeping ``<dir>/network-helper.sock`` <= 100 bytes."""
    root = Path.cwd() if checkout_root is None else checkout_root
    session_base = _SESSION_BASETEMP if basetemp is None else basetemp

    candidates: list[tuple[Path, str]] = [(root / ".tmp", prefix)]
    if session_base is not None:
        candidates.append((session_base, "nh-"))
    for parent, cand_prefix in candidates:
        created = _try_mkdtemp(parent, cand_prefix, _MAX_SOCKET_RELATIVE)
        if created is not None:
            return created

    fallback = Path(tempfile.mkdtemp(prefix="nh"))
    if not _fits_socket_limit(fallback, _MAX_SOCKET_RELATIVE):
        shutil.rmtree(fallback, ignore_errors=True)
        fallback = Path(tempfile.mkdtemp(prefix="nh", dir="/tmp"))
    if not _fits_socket_limit(fallback, _MAX_SOCKET_RELATIVE):
        shutil.rmtree(fallback, ignore_errors=True)
        msg = f"Cannot place socket {_MAX_SOCKET_RELATIVE} within {_MAX_SOCKET_PATH_BYTES} bytes"
        raise OSError(msg)
    return fallback


@pytest.fixture
async def helper_stack(
    tmp_path: Path,
) -> AsyncIterator[tuple[NetworkHelper, InMemoryNetworkManagerBackend, NetworkHelperService]]:
    """Run the real UnixSocketServer + NetworkHelperService with an in-memory backend."""
    sock_dir = _clone_tmp_dir("nh-e2e-")
    sock_path = sock_dir / "network-helper.sock"
    backend = InMemoryNetworkManagerBackend(
        wifi_enabled=True,
        country="DE",
        ethernet_up=False,
        trial_delay_s=0.05,
        next_trial_result=TrialResult(connected=True),
    )
    backend.visible_networks = [
        network.VisibleWifiNetwork(
            ssid="forest-home",
            signal_percent=82,
            band="5ghz",
            security="personal",
            known=False,
        ),
        network.VisibleWifiNetwork(
            ssid="open-field",
            signal_percent=45,
            band="2.4ghz",
            security="open",
            known=False,
        ),
    ]
    backend.seed_non_wifi_profile(profile_id="eth0", connection_type="802-3-ethernet")
    backend.seed_non_wifi_profile(
        profile_id="setup-ap",
        connection_type="802-11-wireless",
        mode="ap",
        ssid="Silvasonic-1234",
    )

    service = NetworkHelperService(backend, state_path=tmp_path / "last_trial.json")
    server = UnixSocketServer(sock_path, service)
    await server.start()
    client = NetworkHelper(sock_path, timeout_s=2.0, scan_timeout_s=2.0)
    try:
        yield client, backend, service
    finally:
        await server.stop()
        shutil.rmtree(sock_dir, ignore_errors=True)


@pytest.mark.integration
class TestApiClientToHelperServerRoundTrip:
    """Full socket round-trip between the Station API client and the network helper daemon."""

    async def test_full_wifi_setup_and_safety_lifecycle(
        self,
        helper_stack: tuple[NetworkHelper, InMemoryNetworkManagerBackend, NetworkHelperService],
    ) -> None:
        client, backend, service = helper_stack

        # 1. Initial status & scan
        status = await client.status()
        assert status.wifi.enabled is True
        assert status.wifi.country == "DE"
        assert status.uplink is None
        assert status.last_trial is None

        scan = await client.scan()
        assert [item.ssid for item in scan.items] == ["forest-home", "open-field"]
        assert all(not item.known for item in scan.items)

        # 2. Add a protected network (does not connect) and an open network
        home = await client.add_network(
            network.AddNetworkArgs(
                ssid="forest-home",
                password=SecretStr("forest-secret-42"),
                hidden=False,
                priority=10,
            )
        )
        assert home.has_password is True
        assert home.active is False

        guest = await client.add_network(
            network.AddNetworkArgs(ssid="open-field", password=None, priority=0)
        )
        assert guest.has_password is False

        # Scan now marks both as known; list_networks returns priority order and hides eth0/AP
        scan2 = await client.scan()
        assert all(item.known for item in scan2.items)
        known = await client.list_networks()
        assert [n.id for n in known.items] == [home.id, guest.id]

        # 3. Non-Wi-Fi client profiles return 404 not_found
        for forbidden_id in ("eth0", "setup-ap"):
            with pytest.raises(ApiError) as caught:
                await client.connect(forbidden_id)
            assert (caught.value.status, caught.value.code) == (404, "not_found")

        # 4. Connect to forest-home -> returns 202-style running trial immediately
        trial = await client.connect(home.id)
        assert trial.outcome == "running"
        assert trial.network_id == home.id

        # Writes are refused with 409 conflict while trial runs
        with pytest.raises(ApiError) as busy:
            await client.update_wifi(network.UpdateWifiArgs(country="AT"))
        assert (busy.value.status, busy.value.code) == (409, "conflict")

        await service.wait_for_trial_completion()

        # Status now shows Wi-Fi uplink + completed trial
        status_connected = await client.status()
        assert status_connected.uplink is not None
        assert status_connected.uplink.type == "wifi"
        assert status_connected.last_trial is not None
        assert status_connected.last_trial.outcome == "connected"

        # 5. Last-uplink protection: disabling Wi-Fi or removing active network refused with 409
        with pytest.raises(ApiError) as err_off:
            await client.update_wifi(network.UpdateWifiArgs(enabled=False, confirm=False))
        assert (err_off.value.status, err_off.value.code) == (409, "last_uplink")

        with pytest.raises(ApiError) as err_rm:
            await client.remove_network(
                network.RemoveNetworkArgs(network_id=home.id, confirm=False)
            )
        assert (err_rm.value.status, err_rm.value.code) == (409, "last_uplink")

        # 6. Updating password of active network runs a replacement trial (rollback test)
        backend.next_trial_result = TrialResult(connected=False, reason="wrong_password")
        pw_update = await client.update_network(
            network.UpdateNetworkArgs(network_id=home.id, password=SecretStr("wrong-pass-99"))
        )
        assert pw_update.trial is not None
        assert pw_update.trial.replaces_network_id == home.id
        await service.wait_for_trial_completion()

        status_rb = await client.status()
        assert status_rb.last_trial is not None
        assert status_rb.last_trial.outcome == "rolled_back"
        assert status_rb.last_trial.reason == "wrong_password"
        assert status_rb.wifi.link is not None
        assert status_rb.wifi.link.network_id == home.id

        # 7. Updating priority of active network succeeds in place
        prio_update = await client.update_network(
            network.UpdateNetworkArgs(network_id=home.id, priority=25)
        )
        assert prio_update.network is not None
        assert prio_update.network.priority == 25

        # 8. Confirm=True allows removing the sole uplink and disabling Wi-Fi
        await client.remove_network(network.RemoveNetworkArgs(network_id=home.id, confirm=True))
        radio_off = await client.update_wifi(network.UpdateWifiArgs(enabled=False, confirm=True))
        assert radio_off.enabled is False

    async def test_so_peercred_rejection_maps_to_503_network_unavailable(self) -> None:
        sock_dir = _clone_tmp_dir("nh-deny-")
        sock_path = sock_dir / "network-helper.sock"
        service = NetworkHelperService(InMemoryNetworkManagerBackend())
        server = UnixSocketServer(
            sock_path,
            service,
            peer_policy=PeerPolicy(allowed_uids=frozenset({os.getuid() + 12345})),
        )
        await server.start()
        client = NetworkHelper(sock_path, timeout_s=1.0)
        try:
            with pytest.raises(ApiError) as caught:
                await client.status()
            assert (caught.value.status, caught.value.code) == (503, "network_unavailable")
        finally:
            await server.stop()
            shutil.rmtree(sock_dir, ignore_errors=True)
