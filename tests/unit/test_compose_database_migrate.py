"""Unit tests for the migration step in compose.yml (ADR-0039).

The step is the only thing that changes a database which holds a schema, so
it has to end before any service opens the file.  These tests keep that order
for every service that mounts the database directory, also one added later.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

_COMPOSE_FILE = Path(__file__).resolve().parents[2] / "compose.yml"
_STEP = "database-migrate"
_DATABASE_MOUNT = "/database:/data/database"


def _services() -> dict[str, dict[str, Any]]:
    return yaml.safe_load(_COMPOSE_FILE.read_text(encoding="utf-8"))["services"]


def _mounts_database(service: dict[str, Any]) -> bool:
    return any(_DATABASE_MOUNT in str(volume) for volume in service.get("volumes", []))


def _database_clients() -> list[str]:
    return sorted(
        name for name, service in _services().items() if name != _STEP and _mounts_database(service)
    )


@pytest.mark.unit
class TestMigrationStepInCompose:
    """The one-shot step runs from an image the station has and ends before the clients."""

    def test_step_runs_the_migration_module_once(self) -> None:
        """One run per start: a step that restarts would migrate under running services."""
        step = _services()[_STEP]
        assert step["command"] == ["silvasonic.core.database.migrate"]
        assert step["restart"] == "no"
        assert "healthcheck" not in step

    def test_step_uses_the_controllers_image(self) -> None:
        """No image of its own: the station carries the Controller's anyway."""
        services = _services()
        assert services[_STEP]["build"] == services["controller"]["build"]

    def test_step_sees_the_database_directory_writable(self) -> None:
        """The directory, not the file: the backup and the log lie beside the database."""
        volumes = [str(volume) for volume in _services()[_STEP]["volumes"]]
        assert volumes == ["${SILVASONIC_WORKSPACE_PATH}/database:/data/database:z"]

    def test_step_has_no_network_and_resource_limits(self) -> None:
        """It talks to nobody, and it must not starve a Recorder of memory or CPU (ADR-0020)."""
        step = _services()[_STEP]
        assert step["network_mode"] == "none"
        assert "ports" not in step
        assert step["mem_limit"] == "256m"
        assert step["cpus"] == 0.5

    def test_there_are_database_clients(self) -> None:
        """The test below must not pass because the mount was renamed."""
        assert {"controller", "processor", "api"} <= set(_database_clients())

    @pytest.mark.parametrize("name", _database_clients())
    def test_database_client_starts_after_the_step(self, name: str) -> None:
        """Every service that mounts database/ waits until the step has ended."""
        depends_on = _services()[name].get("depends_on", {})
        assert isinstance(depends_on, dict), f"{name}: depends_on needs the form with conditions"
        assert depends_on.get(_STEP) == {"condition": "service_completed_successfully"}, (
            f"{name} mounts the database directory and must wait for {_STEP}"
        )
