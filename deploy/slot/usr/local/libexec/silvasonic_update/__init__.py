"""Autonomous station pull-update client (ADR-0044 §6, up2).

Split into two privilege-separated halves (D1):

- **Fetch** (unprivileged ``silvasonic-update-fetch`` user, network allowed,
  writes only to ``/data/update-spool``): checks signed channels, evaluates
  the shared ``judge`` function, and downloads resumable bundles and models.
- **Apply** (``root``, ``PrivateNetwork=yes``): trusts nothing from Fetch,
  re-verifies channel, bundle, and models from the signed bytes, manages
  durable anti-replay sequence and failure state under ``/data/update/``,
  writes ``/run/silvasonic-update/status.json``, and delegates slot writes
  and trial activation exclusively to ``silvasonic-slot`` (D3).

Standard library plus ``silvasonic_slot`` only (D2).
"""

from __future__ import annotations

__all__ = [
    "apply",
    "cli",
    "config",
    "fetch",
    "judge",
    "state",
]
