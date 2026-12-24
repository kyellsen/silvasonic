"""Silvasonic A/B slot switcher library (ADR-0044 §5.4, §5.5).

Pure Python 3.11+ standard-library package installed into ``/usr/local/libexec/silvasonic_slot``
inside every A/B slot image.
"""

from __future__ import annotations

from . import autoboot, boot, bundle, cli, confirm, guard, provisioned, state, switcher, units

__all__ = [
    "autoboot",
    "boot",
    "bundle",
    "cli",
    "confirm",
    "guard",
    "provisioned",
    "state",
    "switcher",
    "units",
]
