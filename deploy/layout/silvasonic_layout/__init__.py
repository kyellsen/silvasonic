"""Single definition of Silvasonic's GPT partition table, filesystems, and ``data`` layout.

Standard library only (Python 3.12+). Importable by adding ``deploy/layout`` to
``sys.path``. Follows ADR-0044 §5.2-§5.3 (with ``data`` intentionally typed as
Microsoft Basic Data so Pi 5 firmware numbers partitions 1..4 consistently) and
the proposed ADR-0057 provisioning design (package ND1).
"""

from __future__ import annotations

from silvasonic_layout import filesystems, persistence, table

__all__ = ["filesystems", "persistence", "table"]
