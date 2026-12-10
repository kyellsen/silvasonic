"""Where the station database file lives (ADR-0037, ADR-0042).

Standard library only: the migration step reads the location without
loading the settings machinery.  ``silvasonic.core.settings.DatabaseSettings``
reads the same variable with the same ``SILVASONIC_DATA_ROOT`` fallback.
"""

from pathlib import Path

from silvasonic.core.paths import DB_PATH_ENV, DEFAULT_DB_PATH
from silvasonic.core.paths import database_path as _database_path

__all__ = ["DB_PATH_ENV", "DEFAULT_DB_PATH", "database_path"]


def database_path() -> Path:
    """Resolve ``SILVASONIC_DB_PATH`` > ``SILVASONIC_DATA_ROOT`` > legacy default."""
    return _database_path()
