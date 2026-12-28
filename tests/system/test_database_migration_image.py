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
import yaml
from silvasonic.core.database.schema import SCHEMA_VERSION
from silvasonic.core.database.snapshot import SNAPSHOT_PATH, WRITE_COMMAND
from silvasonic.test_utils.built_images import image_of, require_image
from silvasonic.test_utils.schema import REBUILD_MODULES, schema_version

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

# No service ever wrote weather_observations, so a station holds no row there;
# migration 0006 refuses a table that does (ADR-0053).  The fixtures fill every
# table, so the scripts below empty this one unless a test asks to keep it.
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
    if connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'weather_observations'"
    ).fetchone():
        connection.execute("DELETE FROM weather_observations")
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
    require_image(CONTROLLER_IMAGE)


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


# --- The step as the playbook runs it on a station that has a database --------

PLAYBOOK = Path(__file__).resolve().parents[2] / "deploy/prototype/station.yml"
PLAYBOOK_STEP = "Migrate the database with the new images while the old stack runs"
MIGRATE_IMAGE = image_of("database-migrate")

#: The schema version each release left on its stations: what the step meets
#: when the next release rolls out. Its fixture is that version's.
RELEASED_SCHEMA_VERSIONS = {
    "v0.9.0-rc.1": 2,
    "v0.9.0": 2,
    "v0.9.1": 2,
    "v0.9.2": 2,
    "v0.9.3": 4,
    "v0.9.4": 6,
    "v0.9.5": 7,
    "v0.9.6": 7,
    "v0.9.7": 7,
}

# Runs inside the image: a database at one version, built from the shipped
# files up to it, with that version's fixture rows, as a station of that
# version holds it.
BUILD_SCRIPT = """
import sqlite3, sys
from pathlib import Path
from silvasonic.core.database.schema import migrate, migrations

fixtures, version, database = Path(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3])
keep_weather_rows = sys.argv[4] == "keep"
connection = sqlite3.connect(database, isolation_level=None)
migrate(connection, migrations()[:version])
connection.execute("PRAGMA foreign_keys = ON")
connection.executescript((fixtures / f"v{version:04d}.sql").read_text())
if not keep_weather_rows and connection.execute(
    "SELECT 1 FROM sqlite_master WHERE name = 'weather_observations'"
).fetchone():
    connection.execute("DELETE FROM weather_observations")
connection.close()
"""


def _task(node: Any, name: str) -> dict[str, Any] | None:
    """The playbook task of that name, wherever a block nests it."""
    if isinstance(node, dict):
        if node.get("name") == name:
            return node
        node = list(node.values())
    if isinstance(node, list):
        for child in node:
            found = _task(child, name)
            if found is not None:
                return found
    return None


def _playbook_step(directory: Path) -> list[str]:
    """The playbook's ``podman run`` of the step, on this directory and this run's image."""
    task = _task(yaml.safe_load(PLAYBOOK.read_text(encoding="utf-8")), PLAYBOOK_STEP)
    assert task is not None, f"{PLAYBOOK.name} has no task '{PLAYBOOK_STEP}'"
    argv = [
        argument.replace("{{ silvasonic_database | dirname }}", str(directory))
        for argument in task["ansible.builtin.command"]["argv"]
    ]
    argv = [MIGRATE_IMAGE if argument.startswith("localhost/") else argument for argument in argv]
    assert not [argument for argument in argv if "{{" in argument], argv
    assert argv[-2:] == [MIGRATE_IMAGE, "silvasonic.core.database.migrate"], argv
    return argv


def _station_database(tmp_path: Path, version: int, *, keep_weather_rows: bool = False) -> Path:
    """A database directory as a station of that schema version has it."""
    assert (FIXTURES / f"v{version:04d}.sql").is_file(), f"no fixture for version {version}"
    directory = _shared_directory(tmp_path, "database")
    built = subprocess.run(
        [
            "podman", "run", "--rm", "--network", "none", "--entrypoint", "python",
            "-v", f"{FIXTURES}:/fixtures:ro,z", "-v", f"{directory}:/data/database:z",
            MIGRATE_IMAGE, "-c", BUILD_SCRIPT, "/fixtures", str(version),
            "/data/database/silvasonic.db", "keep" if keep_weather_rows else "clear",
        ],
        capture_output=True, text=True, timeout=180, check=False,
    )  # fmt: skip
    assert built.returncode == 0, built.stdout + built.stderr
    assert schema_version(directory / "silvasonic.db") == version
    return directory


def _step(directory: Path) -> tuple[int, dict[str, Any]]:
    """Run the step as the playbook does: its exit code and its last line."""
    result = subprocess.run(
        _playbook_step(directory), capture_output=True, text=True, timeout=180, check=False
    )
    lines = result.stdout.splitlines()
    assert lines, result.stderr
    return result.returncode, json.loads(lines[-1])


def _integrity(database: Path) -> list[Any]:
    connection = sqlite3.connect(database)
    try:
        return connection.execute("PRAGMA integrity_check").fetchall()
    finally:
        connection.close()


def _backups(directory: Path) -> list[Path]:
    """Completed dated pre-migration backups in *directory*, sorted by name."""
    return sorted(
        candidate
        for candidate in directory.glob("silvasonic.db.pre-migration-*")
        if not candidate.name.endswith(".partial")
    )


# Both playbook-step tests execute deploy/prototype/station.yml's fixed container name
# ``silvasonic-database-migrate-preflight``; keep them module-level (grouped into one
# scope under ``scripts/test.py``'s ``--dist loadscope``) and carry an explicit
# ``xdist_group`` mark so two ``podman run --rm --replace --name ...`` calls never race.
# Note: pytest-xdist 3.8.0 ``--dist loadgroup`` writes ``item._nodeid``, which pytest
# 9.2.0 ignores (``Node.nodeid`` reads ``self._id``), so ``--dist loadscope`` enforces
# the serialization today.
_PREFLIGHT_XDIST_GROUP = pytest.mark.xdist_group("database_migrate_preflight")


@_PREFLIGHT_XDIST_GROUP
@pytest.mark.parametrize("version", range(1, SCHEMA_VERSION))
def test_step_migrates_a_predecessor_database_and_keeps_a_backup(
    tmp_path: Path, version: int
) -> None:
    """Exit 0, the newest version, a dated backup at the old one; a second run does nothing."""
    require_image(MIGRATE_IMAGE)
    directory = _station_database(tmp_path, version)
    database = directory / "silvasonic.db"

    code, line = _step(directory)
    assert code == 0, line
    assert line["event"] == "migrate.migrated", line
    assert (line["before"], line["version"]) == (version, SCHEMA_VERSION), line
    [backup] = _backups(directory)
    assert Path(line["backup"]).name == backup.name, line
    assert schema_version(database) == SCHEMA_VERSION
    assert schema_version(backup) == version
    assert _integrity(database) == [("ok",)]
    assert _integrity(backup) == [("ok",)]

    code, line = _step(directory)
    assert code == 0, line
    assert line["event"] == "migrate.nothing_pending", line
    assert schema_version(database) == SCHEMA_VERSION
    assert _backups(directory) == [backup], "a run with nothing to do wrote or removed a backup"
    assert schema_version(backup) == version, "a run with nothing to do replaced the backup"


@_PREFLIGHT_XDIST_GROUP
def test_step_refuses_a_database_with_weather_rows_and_leaves_it(tmp_path: Path) -> None:
    """Migration 0006 refuses ``weather_observations`` with rows: the step fails, nothing moves."""
    require_image(MIGRATE_IMAGE)
    version = 5
    directory = _station_database(tmp_path, version, keep_weather_rows=True)
    database = directory / "silvasonic.db"

    code, line = _step(directory)
    assert code != 0, line
    assert line["event"] == "migrate.failed", line
    assert schema_version(database) == version
    assert _integrity(database) == [("ok",)]
    connection = sqlite3.connect(database)
    try:
        [kept] = connection.execute("SELECT count(*) FROM weather_observations").fetchone()
        assert kept > 0, "the refused step emptied the table it refused to drop"
    finally:
        connection.close()


@_PREFLIGHT_XDIST_GROUP
@pytest.mark.parametrize("release", sorted(RELEASED_SCHEMA_VERSIONS))
def test_step_on_the_database_a_release_left(tmp_path: Path, release: str) -> None:
    """The rollout over a station of that release: migrated with a backup, or left alone."""
    require_image(MIGRATE_IMAGE)
    version = RELEASED_SCHEMA_VERSIONS[release]
    directory = _station_database(tmp_path, version)
    database = directory / "silvasonic.db"

    code, line = _step(directory)
    assert code == 0, line
    assert schema_version(database) == SCHEMA_VERSION
    if version < SCHEMA_VERSION:
        assert line["event"] == "migrate.migrated", line
        [backup] = _backups(directory)
        assert Path(line["backup"]).name == backup.name, line
        assert schema_version(backup) == version
    else:
        assert line["event"] == "migrate.nothing_pending", line
        assert _backups(directory) == [], "nothing to migrate, yet a backup was written"
    assert _integrity(database) == [("ok",)]

    code, line = _step(directory)
    assert code == 0, line
    assert line["event"] == "migrate.nothing_pending", line
