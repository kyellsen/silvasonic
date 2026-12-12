"""Silvasonic Controller Service Package."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from silvasonic.core import __version__

if TYPE_CHECKING:
    from silvasonic.controller.podman_client import SilvasonicPodmanClient

__all__ = ["SilvasonicPodmanClient", "__version__"]


def __getattr__(name: str) -> Any:
    """Lazily expose ``SilvasonicPodmanClient`` so native mode imports zero Podman code."""
    if name == "SilvasonicPodmanClient":
        from silvasonic.controller.podman_client import SilvasonicPodmanClient

        return SilvasonicPodmanClient
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)
