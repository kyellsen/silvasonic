"""Entry point for the Silvasonic Network Helper host daemon (ADR-0048)."""

from __future__ import annotations

import asyncio
import os
import signal
from dataclasses import dataclass
from pathlib import Path

import structlog
from silvasonic.core.logging import configure_logging
from silvasonic.core.schemas import network
from silvasonic.network_helper.backend import DEFAULT_TRIAL_TIMEOUT_S, NetworkManagerBackend
from silvasonic.network_helper.dbus_backend import DBusNetworkManagerBackend
from silvasonic.network_helper.server import PeerPolicy, UnixSocketServer
from silvasonic.network_helper.service import NetworkHelperService

log = structlog.get_logger()

DEFAULT_STATE_PATH = Path("/var/lib/silvasonic/network-helper/last_trial.json")


def _parse_id_set(raw: str | None) -> frozenset[int] | None:
    if raw is None or not raw.strip():
        return None
    return frozenset(int(part.strip()) for part in raw.split(",") if part.strip())


@dataclass(frozen=True, slots=True)
class HelperConfig:
    """Configuration read from ``SILVASONIC_NETWORK_HELPER_*`` environment variables."""

    socket_path: Path = network.DEFAULT_SOCKET
    socket_mode: int = 0o660
    socket_group: str | None = None
    allowed_uids: frozenset[int] | None = None
    allowed_gids: frozenset[int] | None = None
    state_path: Path = DEFAULT_STATE_PATH
    trial_timeout_s: int = DEFAULT_TRIAL_TIMEOUT_S

    @classmethod
    def from_env(cls) -> HelperConfig:
        """Load configuration from environment variables."""
        socket_path = Path(
            os.environ.get("SILVASONIC_NETWORK_HELPER_SOCKET", str(network.DEFAULT_SOCKET))
        )
        mode_raw = os.environ.get("SILVASONIC_NETWORK_HELPER_SOCKET_MODE", "0660")
        socket_mode = int(mode_raw, 8)
        socket_group = os.environ.get("SILVASONIC_NETWORK_HELPER_SOCKET_GROUP") or None
        allowed_uids = _parse_id_set(os.environ.get("SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS"))
        allowed_gids = _parse_id_set(os.environ.get("SILVASONIC_NETWORK_HELPER_ALLOWED_GIDS"))
        state_path = Path(
            os.environ.get("SILVASONIC_NETWORK_HELPER_STATE_PATH", str(DEFAULT_STATE_PATH))
        )
        timeout_raw = os.environ.get(
            "SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S", str(DEFAULT_TRIAL_TIMEOUT_S)
        )
        return cls(
            socket_path=socket_path,
            socket_mode=socket_mode,
            socket_group=socket_group,
            allowed_uids=allowed_uids,
            allowed_gids=allowed_gids,
            state_path=state_path,
            trial_timeout_s=int(timeout_raw),
        )


async def run_daemon(
    config: HelperConfig | None = None,
    *,
    backend: NetworkManagerBackend | None = None,
    stop_event: asyncio.Event | None = None,
) -> None:
    """Start the Unix socket server and wait until ``stop_event`` or SIGTERM/SIGINT."""
    cfg = config if config is not None else HelperConfig.from_env()
    configure_logging(service_name="network-helper")
    nm_backend: NetworkManagerBackend = (
        backend if backend is not None else DBusNetworkManagerBackend()
    )
    service = NetworkHelperService(
        nm_backend,
        state_path=cfg.state_path,
        trial_timeout_s=cfg.trial_timeout_s,
    )
    server = UnixSocketServer(
        cfg.socket_path,
        service,
        peer_policy=PeerPolicy(
            allowed_uids=cfg.allowed_uids,
            allowed_gids=cfg.allowed_gids,
        ),
        socket_mode=cfg.socket_mode,
        socket_group=cfg.socket_group,
    )

    shutdown_event = stop_event if stop_event is not None else asyncio.Event()
    loop = asyncio.get_running_loop()
    installed_signals: list[signal.Signals] = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, shutdown_event.set)
            installed_signals.append(sig)
        except NotImplementedError:
            pass

    await server.start()
    try:
        await shutdown_event.wait()
    finally:
        for sig in installed_signals:
            loop.remove_signal_handler(sig)
        await server.stop()


def main() -> None:
    """CLI entry point for ``python -m silvasonic.network_helper``."""
    asyncio.run(run_daemon())


if __name__ == "__main__":
    main()
