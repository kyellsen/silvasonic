#!/usr/bin/env python3
"""Migrate the station database with this checkout's images, the stack still running.

The first half of an update (``services/database/README.md``, "Updating a
station"): the one-shot step ``database-migrate`` runs from the image that
was built or loaded for the update, against the database the running stack
uses.  Nothing is stopped.  The Recorders record on; the old services refuse
the database from the commit of the migration on, and the old Controller
then leaves every container as it is (ADR-0039).

Exit 0: the database fits the new images, and ``just restart`` may start
them.  Any other exit code is the step's own (``silvasonic.core.database.
migrate``: 1 failed, 3 locked, 4 newer, 5 no space, 6 not the baseline), and
nothing may be restarted: the running stack goes on as it is.

``podman-compose run`` exits with the container's code; the one-shot runs
as a container of its own, beside the step's container of the last start.

Strictly relies on the Python Standard Library (no .venv required).
"""

import sys

from common import ensure_initialized, print_error, print_header, print_success
from compose import compose

STEP = "database-migrate"


def main() -> int:
    """Run the migration step once and return its exit code."""
    ensure_initialized()
    print_header("Migrating the station database (the stack keeps running)")
    code = compose("run", "--rm", "--no-deps", STEP, check=False)
    if code == 0:
        print_success("The database fits these images; `just restart` starts them.")
    else:
        print_error(
            f"{STEP} exited with {code}: nothing is restarted, the running stack "
            "stays as it is. Its JSON line above names the reason "
            "(services/database/README.md, Schema Management)."
        )
    return code


if __name__ == "__main__":
    sys.exit(main())
