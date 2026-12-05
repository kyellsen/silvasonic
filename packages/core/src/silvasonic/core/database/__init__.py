"""Silvasonic Core — Database utilities.

The names below are imported on first use, not with the package: the
migration step (``silvasonic.core.database.migrate``) runs before every
database client at every start and must not pay for SQLAlchemy to read a
version number.
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from silvasonic.core.database.check import check_database_connection
    from silvasonic.core.database.session import (
        create_station_engine,
        get_db,
        get_session,
        override_engine,
        reset_engine,
    )

__all__ = [
    "check_database_connection",
    "create_station_engine",
    "get_db",
    "get_session",
    "override_engine",
    "reset_engine",
]

_HOME = {
    "check_database_connection": "silvasonic.core.database.check",
    "create_station_engine": "silvasonic.core.database.session",
    "get_db": "silvasonic.core.database.session",
    "get_session": "silvasonic.core.database.session",
    "override_engine": "silvasonic.core.database.session",
    "reset_engine": "silvasonic.core.database.session",
}


def __getattr__(name: str) -> Any:
    """Import one of the package's names from its module when it is first asked for."""
    module = _HOME.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module), name)
