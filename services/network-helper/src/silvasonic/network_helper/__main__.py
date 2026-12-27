"""Entry point for the Silvasonic Network Helper host daemon (ADR-0048, ADR-0042)."""

from __future__ import annotations

import asyncio
import os
import pwd
import re
import signal
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import structlog
from silvasonic.core import sd_notify
from silvasonic.core.logging import configure_logging
from silvasonic.core.paths import network_helper_dir
from silvasonic.core.schemas import network
from silvasonic.network_helper.backend import DEFAULT_TRIAL_TIMEOUT_S, NetworkManagerBackend
from silvasonic.network_helper.dbus_backend import (
    DEFAULT_DBUS_CALL_TIMEOUT_S,
    DBusNetworkManagerBackend,
)
from silvasonic.network_helper.server import (
    PeerPolicy,
    SocketSetupError,
    UnixSocketServer,
    UnknownSocketGroupError,
)
from silvasonic.network_helper.service import NetworkHelperService

log = structlog.get_logger()

DEFAULT_STATE_PATH = network_helper_dir() / "last_trial.json"
_ASCII_DEC_RE: Final = re.compile(r"^[0-9]+$")
_ASCII_OCT_RE: Final = re.compile(r"^[0-7]{1,4}$")
_MAX_UINT32: Final = (1 << 32) - 1


class HelperStartupError(Exception):
    """Base error for clean, structured startup failures of network-helper."""


class HelperConfigError(HelperStartupError, ValueError):
    """Raised when network-helper environment configuration is invalid."""


class UnknownAllowedUserError(HelperConfigError):
    """Raised when ``SILVASONIC_NETWORK_HELPER_ALLOWED_USERS`` names an unknown user."""

    def __init__(self, username: str) -> None:
        """Store the unknown username and build a clear message."""
        self.username = username
        super().__init__(
            f"Unknown username in SILVASONIC_NETWORK_HELPER_ALLOWED_USERS: {username!r}"
        )


def _parse_uint32_decimal(raw: str, *, env_name: str, min_value: int = 0) -> int:
    """Parse a strict ASCII decimal uint32 (no underscores, signs, or non-ASCII digits)."""
    if not _ASCII_DEC_RE.fullmatch(raw) or len(raw.lstrip("0")) > 10:
        raise HelperConfigError(f"Invalid integer in {env_name}: {raw!r}")
    val = int(raw, 10)
    if val < min_value or val > _MAX_UINT32:
        raise HelperConfigError(
            f"{env_name} must be between {min_value} and {_MAX_UINT32}, got {val}"
        )
    return val


def _parse_id_set(raw: str | None, *, env_name: str = "ID list") -> frozenset[int] | None:
    if raw is None or not raw.strip():
        return None
    parsed: set[int] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        parsed.add(_parse_uint32_decimal(cleaned, env_name=env_name, min_value=0))
    return frozenset(parsed)


def _parse_user_names(raw: str | None) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def resolve_allowed_users(usernames: Iterable[str]) -> frozenset[int]:
    """Resolve usernames to numeric UIDs via :func:`pwd.getpwnam`.

    Raises:
        UnknownAllowedUserError: If any username does not exist on the host.
    """
    resolved: set[int] = set()
    for name in usernames:
        try:
            resolved.add(pwd.getpwnam(name).pw_uid)
        except KeyError as exc:
            raise UnknownAllowedUserError(name) from exc
    return frozenset(resolved)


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
        if not _ASCII_OCT_RE.fullmatch(mode_raw):
            raise HelperConfigError(
                f"Invalid octal mode in SILVASONIC_NETWORK_HELPER_SOCKET_MODE: {mode_raw!r}"
            )
        socket_mode = int(mode_raw, 8)
        if not (0 <= socket_mode <= 0o777):
            raise HelperConfigError(
                f"Out-of-range octal mode in SILVASONIC_NETWORK_HELPER_SOCKET_MODE: {mode_raw!r}"
            )
        socket_group = os.environ.get("SILVASONIC_NETWORK_HELPER_SOCKET_GROUP") or None
        allowed_uids = _parse_id_set(
            os.environ.get("SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS"),
            env_name="SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS",
        )
        allowed_users = _parse_user_names(os.environ.get("SILVASONIC_NETWORK_HELPER_ALLOWED_USERS"))
        if allowed_users:
            user_uids = resolve_allowed_users(allowed_users)
            allowed_uids = (allowed_uids or frozenset()) | user_uids
        allowed_gids = _parse_id_set(
            os.environ.get("SILVASONIC_NETWORK_HELPER_ALLOWED_GIDS"),
            env_name="SILVASONIC_NETWORK_HELPER_ALLOWED_GIDS",
        )
        default_state = network_helper_dir() / "last_trial.json"
        state_path = Path(
            os.environ.get("SILVASONIC_NETWORK_HELPER_STATE_PATH", str(default_state))
        )
        timeout_raw = os.environ.get(
            "SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S", str(DEFAULT_TRIAL_TIMEOUT_S)
        )
        trial_timeout_s = _parse_uint32_decimal(
            timeout_raw,
            env_name="SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S",
            min_value=1,
        )
        return cls(
            socket_path=socket_path,
            socket_mode=socket_mode,
            socket_group=socket_group,
            allowed_uids=allowed_uids,
            allowed_gids=allowed_gids,
            state_path=state_path,
            trial_timeout_s=trial_timeout_s,
        )


async def run_daemon(
    config: HelperConfig | None = None,
    *,
    backend: NetworkManagerBackend | None = None,
    stop_event: asyncio.Event | None = None,
    _logged: list[bool] | None = None,
) -> None:
    """Start the Unix socket server, notify systemd, and wait until shutdown."""
    configure_logging(service_name="network-helper")
    try:
        cfg = config if config is not None else HelperConfig.from_env()
    except UnknownAllowedUserError as exc:
        log.error("network_helper.unknown_allowed_user", username=exc.username)
        if _logged is not None:
            _logged[0] = True
        raise
    except HelperConfigError as exc:
        log.error("network_helper.invalid_config", error=str(exc))
        if _logged is not None:
            _logged[0] = True
        raise

    nm_backend: NetworkManagerBackend = (
        backend
        if backend is not None
        else DBusNetworkManagerBackend(
            call_timeout_s=min(DEFAULT_DBUS_CALL_TIMEOUT_S, float(cfg.trial_timeout_s))
        )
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

    try:
        await server.start()
    except UnknownSocketGroupError as exc:
        for sig in installed_signals:
            loop.remove_signal_handler(sig)
        log.error(
            "network_helper.socket_setup_failed",
            socket=str(cfg.socket_path),
            group=exc.group,
            error=str(exc),
        )
        if _logged is not None:
            _logged[0] = True
        raise
    except (SocketSetupError, OSError) as exc:
        for sig in installed_signals:
            loop.remove_signal_handler(sig)
        log.error(
            "network_helper.socket_setup_failed",
            socket=str(cfg.socket_path),
            error=str(exc),
        )
        if _logged is not None:
            _logged[0] = True
        raise
    except BaseException:
        for sig in installed_signals:
            loop.remove_signal_handler(sig)
        raise

    if not sd_notify.ready() and os.environ.get(sd_notify.NOTIFY_SOCKET_ENV, "").strip():
        log.warning("network_helper.sd_notify_ready_failed")

    try:
        await shutdown_event.wait()
    finally:
        for sig in installed_signals:
            loop.remove_signal_handler(sig)
        sd_notify.stopping()
        await server.stop()


def main() -> None:
    """CLI entry point for ``python -m silvasonic.network_helper``."""
    logged = [False]
    try:
        asyncio.run(run_daemon(_logged=logged))
    except Exception as exc:
        if not logged[0]:
            configure_logging(service_name="network-helper")
            log.error(
                "network_helper.startup_failed",
                error=type(exc).__name__,
                detail=str(exc),
            )
        sys.exit(1)


if __name__ == "__main__":
    main()
