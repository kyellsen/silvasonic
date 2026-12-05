"""Where the station database file lives (ADR-0037).

Standard library only: the migration step reads the location without
loading the settings machinery.  ``silvasonic.core.settings.DatabaseSettings``
reads the same variable with the same default.
"""

import os
from pathlib import Path

DB_PATH_ENV = "SILVASONIC_DB_PATH"

#: Every service with database access mounts the same host directory at the
#: same path, so the default works inside every container.
DEFAULT_DB_PATH = Path("/data/database/silvasonic.db")


def database_path() -> Path:
    """The database file ``SILVASONIC_DB_PATH`` names, or the default."""
    return Path(os.environ.get(DB_PATH_ENV, str(DEFAULT_DB_PATH)))
