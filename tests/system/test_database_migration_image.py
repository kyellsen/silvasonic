"""System tests: the schema migrations on the SQLite of the images (ADR-0039).

The unit and integration tests run on the SQLite of the development machine,
which is newer than the one a station runs.  A statement the older one cannot
parse, or stores differently, shows only here: the same baseline, the same
fixtures and a table rebuild, inside the Controller's image, which is the
image the migration step runs from.

Needs the images of this checkout (``just build``).
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
from silvasonic.core.database.schema import SCHEMA_VERSION
from silvasonic.core.database.snapshot import SNAPSHOT_PATH, WRITE_COMMAND
from silvasonic.test_utils.schema import REBUILD_MODULES, schema_version

from ._system_helpers import image_exists
from .conftest import PODMAN_SOCKET, SOCKET_AVAILABLE

pytestmark = [
    pytest.mark.system,
    pytest.mark.skipif(
        not SOCKET_AVAILABLE,
        reason=f"Podman socket not found at {PODMAN_SOCKET}",
    ),
]

CONTROLLER_IMAGE = "localhost/silvasonic_controller:latest"
FIXTURES = Path(__file__).resolve().parents[2] / "packages/core/tests/fixtures/database"

# Runs inside the image: for the fixture of every version, build a database
# at that version, load the fixture, migrate to the newest version and then
# one file further, a table rebuild.  Prints one JSON document.
UPGRADE_SCRIPT = """
import json, sqlite3, sys
from pathlib import Path
from silvasonic.core.database.schema import Migration, migrate, migrations

fixtures, next_file, workdir = (Path(argument) for argument in sys.argv[1:4])
shipped = migrations()
release = (*shipped, Migration(len(shipped) + 1, "rebuild", next_file.read_text()))
report = {"sqlite": sqlite3.sqlite_version, "versions": {}}
for version in range(1, len(shipped) + 1):
    database = workdir / f"v{version:04d}.db"
    connection = sqlite3.connect(database, isolation_level=None)
    migrate(connection, shipped[:version])
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript((fixtures / f"v{version:04d}.sql").read_text())
    connection.execute("PRAGMA foreign_keys = OFF")
    to_head = migrate(connection, shipped)
    one_further = migrate(connection, release)
    report["versions"][version] = {
        "to_head": to_head,
        "one_further": one_further,
        "integrity": connection.execute("PRAGMA integrity_check").fetchall(),
        "foreign_keys": connection.execute("PRAGMA foreign_key_check").fetchall(),
        "not_strict": [
            row[1] for row in connection.execute("PRAGMA table_list")
            if row[2] == "table" and not row[1].startswith("sqlite_") and not row[5]
        ],
        "modules": connection.execute(
            "SELECT id, enabled, note FROM modules ORDER BY id"
        ).fetchall(),
        "birdnet": json.loads(connection.execute(
            "SELECT value FROM settings WHERE section = 'birdnet'"
        ).fetchone()[0]),
        "tables": [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        )],
    }
    connection.close()
print(json.dumps(report))
"""


def _require_controller_image() -> None:
    if not image_exists(CONTROLLER_IMAGE):
        pytest.skip(f"Image '{CONTROLLER_IMAGE}' not found — run 'just build' first")


def _run(*arguments: str, volumes: list[str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run ``python <arguments>`` in the Controller's image, without a network."""
    command = ["podman", "run", "--rm", "--network", "none", "--entrypoint", "python"]
    for volume in volumes or []:
        command += ["-v", volume]
    command += [CONTROLLER_IMAGE, *arguments]
    return subprocess.run(command, capture_output=True, text=True, timeout=180, check=False)


def _shared_directory(tmp_path: Path, name: str) -> Path:
    """A host directory container root may write: it is the host user (rootless)."""
    directory = tmp_path / name
    directory.mkdir()
    directory.chmod(0o777)
    return directory


class TestMigrationsOnImageSqlite:
    """What the station's SQLite makes of the migration files."""

    def test_image_sqlite_knows_what_the_files_use(self) -> None:
        """STRICT, DROP COLUMN and the JSON functions: 3.40, the floor of the ALTER TABLE rule."""
        _require_controller_image()
        result = _run("-c", "import sqlite3; print(sqlite3.sqlite_version)")
        assert result.returncode == 0, result.stderr
        version = tuple(int(part) for part in result.stdout.strip().split("."))
        assert version >= (3, 40, 0), f"image SQLite {result.stdout.strip()}"

    def test_snapshot_in_the_image_is_schema_sql(self) -> None:
        """The image stores the schema as the development machine does."""
        _require_controller_image()
        result = _run("-m", "silvasonic.core.database.snapshot")
        assert result.returncode == 0, result.stderr
        assert result.stdout == SNAPSHOT_PATH.read_text(encoding="utf-8"), (
            "the image renders another schema.sql: rebuild the images of this checkout, "
            f"or run `{WRITE_COMMAND}`"
        )

    def test_step_creates_accepts_and_refuses(self, tmp_path: Path) -> None:
        """The exit codes as the caller of the one-shot container sees them."""
        _require_controller_image()
        directory = _shared_directory(tmp_path, "database")
        volumes = [f"{directory}:/data/database:z"]
        database = directory / "silvasonic.db"

        created = _run("-m", "silvasonic.core.database.migrate", volumes=volumes)
        assert created.returncode == 0, created.stdout + created.stderr
        assert schema_version(database) == SCHEMA_VERSION
        assert json.loads(created.stdout.splitlines()[-1])["event"] == "migrate.created"

        again = _run("-m", "silvasonic.core.database.migrate", volumes=volumes)
        assert again.returncode == 0, again.stdout + again.stderr
        assert json.loads(again.stdout.splitlines()[-1])["event"] == "migrate.nothing_pending"

        connection = sqlite3.connect(database, isolation_level=None)
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        connection.close()
        refused = _run("-m", "silvasonic.core.database.migrate", volumes=volumes)
        assert refused.returncode == 4, refused.stdout + refused.stderr

    def test_fixtures_upgrade_and_rebuild(self, tmp_path: Path) -> None:
        """Every fixture reaches the newest version, and a rebuild after it carries the rows."""
        _require_controller_image()
        work = _shared_directory(tmp_path, "work")
        (work / "next.sql").write_text(REBUILD_MODULES, encoding="utf-8")

        result = _run(
            "-c",
            UPGRADE_SCRIPT,
            "/fixtures",
            "/work/next.sql",
            "/work",
            volumes=[f"{FIXTURES}:/fixtures:ro,z", f"{work}:/work:z"],
        )

        assert result.returncode == 0, result.stdout + result.stderr
        report: dict[str, Any] = json.loads(result.stdout.splitlines()[-1])
        assert sorted(report["versions"]) == [str(v) for v in range(1, SCHEMA_VERSION + 1)]
        for version, found in report["versions"].items():
            assert found["to_head"] == [int(version), SCHEMA_VERSION], version
            assert found["one_further"] == [SCHEMA_VERSION, SCHEMA_VERSION + 1], version
            assert found["integrity"] == [["ok"]], version
            assert found["foreign_keys"] == [], version
            assert found["not_strict"] == [], version
            assert found["modules"] == [
                ["birdnet", 0, "none -- yet"],
                ["cloud_sync", 1, "none -- yet"],
            ], version
            assert found["birdnet"]["volume"] == 7, version
            assert found["birdnet"]["min_confidence"] == 0.5, version
            assert "new_modules" not in found["tables"], version
