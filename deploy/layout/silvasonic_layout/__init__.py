"""Single definition of Silvasonic's GPT partition table, filesystems, and ``data`` layout.

Standard library only (Python 3.12+). Importable by adding ``deploy/layout`` to
``sys.path``. See ADR-0057 §2.2 and ADR-0044 §5.2-§5.3.
"""

from __future__ import annotations

from silvasonic_layout import filesystems, persistence, table

__all__ = ["filesystems", "persistence", "table"]
