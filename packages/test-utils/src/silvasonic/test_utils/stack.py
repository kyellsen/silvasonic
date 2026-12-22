"""Shared container and station-seed helpers for smoke tests.

No service package is imported here (the import rule ``test_gate_imports``):
what needs a service's own functions, a seed for instance, lives in the tier's
directory under ``tests/``.
"""

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from testcontainers.core.container import DockerContainer


def container(image: str, **kwargs: Any) -> DockerContainer:
    """A testcontainer whose logs go to a file, not the host's default journald.

    journald rate-limits user@1000.service across all containers of the
    session; ``get_logs()`` then returns nothing and the log checks of the
    tests (database errors, startup lines) pass or fail without having read a
    line.
    """
    return DockerContainer(image).with_kwargs(log_config={"type": "k8s-file"}, **kwargs)


def seed_station(database_dir: Path, name: str = "Fleet Smoke Test") -> None:
    """Give the station its identity, unless it has one: the ``station`` section.

    Writes the ``station`` row directly into ``silvasonic.db`` so tests that
    boot only the Station API (without the Controller seeder) have a valid
    station identity ready.
    """
    value = json.dumps({"id": str(uuid.uuid4()), "name": name})
    connection = sqlite3.connect(database_dir / "silvasonic.db", timeout=10)
    try:
        with connection:
            connection.execute(
                "INSERT INTO settings (section, value) VALUES ('station', ?) "
                "ON CONFLICT (section) DO NOTHING",
                (value,),
            )
    finally:
        connection.close()
