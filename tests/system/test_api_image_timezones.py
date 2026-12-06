"""System test: the Station API image carries a time zone database.

``PATCH /station`` accepts a time zone only if the image's ``zoneinfo``
knows it (``silvasonic.core.schemas.api.StationUpdate``).  The integration
tests run on the development machine's database; the image has no Python
``tzdata`` and relies on the base image's ``/usr/share/zoneinfo``.  Without
it every zone would be ``422 unknown_timezone``, safe but unusable, and only
this test would notice.

Needs the images of this checkout (``just build``).
"""

from __future__ import annotations

import json
import subprocess

import pytest
from silvasonic.test_utils.built_images import image_of, require_image

from .conftest import PODMAN_SOCKET, SOCKET_AVAILABLE

pytestmark = [
    pytest.mark.system,
    pytest.mark.skipif(
        not SOCKET_AVAILABLE,
        reason=f"Podman socket not found at {PODMAN_SOCKET}",
    ),
]

API_IMAGE = image_of("api")

# Runs inside the image: the zones the API checks a station's time zone
# against (``StationUpdate`` caches this set once per process).
PROBE = """
import json
from zoneinfo import available_timezones
zones = available_timezones()
print(json.dumps({"count": len(zones), "sample": sorted({"Europe/Berlin", "UTC"} & zones)}))
"""


def test_api_image_knows_the_time_zones() -> None:
    """The image's zone list holds the IANA zones, not an empty set."""
    require_image(API_IMAGE)
    command = ["podman", "run", "--rm", "--network", "none", "--entrypoint", "python"]
    result = subprocess.run(
        [*command, API_IMAGE, "-c", PROBE],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report["sample"] == ["Europe/Berlin", "UTC"]
    assert report["count"] > 400
