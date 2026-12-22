"""Silvasonic Controller — Pure-native orchestration entrypoint (ADR-0042 §2.5).

Starts :class:`~silvasonic.controller.native_service.NativeControllerService`,
which manages atomic ``recorder-config`` files, presence-only worker activation
markers, read-only status-file observability, and progress-driven ``sd_notify``
watchdogs without Podman or Redis.
"""

from __future__ import annotations

from silvasonic.controller.native_service import NativeControllerService
from silvasonic.controller.settings import ControllerSettings


def main() -> None:
    """Start the native Silvasonic Controller service."""
    NativeControllerService(cfg=ControllerSettings()).start()


if __name__ == "__main__":
    main()
