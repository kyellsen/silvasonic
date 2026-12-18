"""System test: the reference Caddyfile refuses reports above 256 KiB (F5, F6).

Runs ``docker.io/library/caddy:2-alpine`` with the reference
``deploy/fleet/Caddyfile`` (site block bound to a local HTTP port and pointing
at the test's ``silvasonic_fleet`` container) in front of the real fleet server
container started with the hardening flags of ``deploy/fleet/silvasonic-fleet.container``
(``--read-only``, ``--tmpfs /tmp``, ``--cap-drop=all``, ``--security-opt=no-new-privileges``),
using a valid station token. Proves end-to-end through the proxy:

* the hardened fleet container boots, migrates its database on ``/data/fleet``,
  creates a token, answers ``/api/v1/health``, and accepts a valid report;
* a report of ``MAX_REPORT_BYTES + 1`` bytes is refused with HTTP ``413``;
* a report within ``MAX_REPORT_BYTES`` bytes is accepted with HTTP ``204``.
"""

from __future__ import annotations

import json
import re
import socket
import subprocess
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from silvasonic.core.ids import uuid7
from silvasonic.core.schemas.fleet import MAX_REPORT_BYTES
from silvasonic.test_utils.built_images import image_of, require_image

from ._system_helpers import (
    PODMAN_CLI_TIMEOUT_S,
    podman_run,
    podman_stop_rm,
    wait_until,
)
from .conftest import PODMAN_SOCKET, SOCKET_AVAILABLE

_ROOT = Path(__file__).resolve().parents[2]
_CADDYFILE = _ROOT / "deploy" / "fleet" / "Caddyfile"
_REPORT_FIXTURE = (
    _ROOT
    / "services"
    / "fleet"
    / "tests"
    / "fixtures"
    / "reports"
    / "report_dev_1a16ccb_least.json"
)
_TIMESTAMP_RE = re.compile(r'"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?)Z"')
_CADDY_IMAGE = "docker.io/library/caddy:2-alpine"
FLEET_IMAGE = image_of("fleet")

pytestmark = [
    pytest.mark.system,
    pytest.mark.skipif(not SOCKET_AVAILABLE, reason=f"Podman socket not found at {PODMAN_SOCKET}"),
]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _rendered_caddyfile(proxy_port: int, fleet_port: int) -> str:
    """Adapt ``deploy/fleet/Caddyfile`` to local HTTP ports while keeping every limit verbatim."""
    raw = _CADDYFILE.read_text(encoding="utf-8")
    # Replace the public site address with plain HTTP on proxy_port (no ACME in test).
    rendered, count = re.subn(
        r"(?m)^fleet\.example\.org\s*\{",
        f"http://127.0.0.1:{proxy_port} {{",
        raw,
        count=1,
    )
    assert count == 1, "Reference Caddyfile must contain the fleet.example.org site block"
    rendered, up_count = re.subn(
        r"reverse_proxy\s+127\.0\.0\.1:8000",
        f"reverse_proxy 127.0.0.1:{fleet_port}",
        rendered,
        count=1,
    )
    assert up_count == 1, "Reference Caddyfile must proxy to 127.0.0.1:8000"
    return rendered


def _example_report(*, now: datetime | None = None) -> dict[str, Any]:
    """Build a valid current-time report from the frozen fixture of ``test_fleet_two_stations``."""
    moment = now or datetime.now(UTC)
    template = _REPORT_FIXTURE.read_text(encoding="utf-8")
    sent = datetime.fromisoformat(json.loads(template)["sent_at"])
    shift = moment - sent

    def _shifted(match: re.Match[str]) -> str:
        shifted = datetime.fromisoformat(match.group(1)).replace(tzinfo=UTC) + shift
        return f'"{shifted.isoformat().replace("+00:00", "Z")}"'

    report: dict[str, Any] = json.loads(_TIMESTAMP_RE.sub(_shifted, template))
    report["id"] = str(uuid7())
    today = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    report["detection_timeline"]["items"] = [
        {
            "start": (today - timedelta(days=1)).isoformat().replace("+00:00", "Z"),
            "detection_count": 4,
            "species_count": 2,
        },
        {
            "start": today.isoformat().replace("+00:00", "Z"),
            "detection_count": 1,
            "species_count": 1,
        },
    ]
    return report


def test_reference_caddyfile_refuses_report_above_256kib(tmp_path: Path) -> None:
    """Through the reference Caddyfile, MAX_REPORT_BYTES+1 with a valid token gets HTTP 413."""
    require_image(FLEET_IMAGE)

    run_id = uuid.uuid4().hex[:8]
    fleet_port = _free_port()
    admin_port = _free_port()
    proxy_port = _free_port()
    fleet_name = f"silvasonic-f6-fleet-{run_id}"
    proxy_name = f"silvasonic-f6-proxy-{run_id}"

    data_dir = tmp_path / "fleet-data"
    data_dir.mkdir()
    data_dir.chmod(0o777)
    caddyfile_path = tmp_path / "Caddyfile"
    caddyfile_path.write_text(_rendered_caddyfile(proxy_port, fleet_port), encoding="utf-8")

    try:
        podman_run(
            fleet_name,
            FLEET_IMAGE,
            network="host",
            env={
                "SILVASONIC_FLEET_SERVER_HOST": "127.0.0.1",
                "SILVASONIC_FLEET_SERVER_PORT": str(fleet_port),
                "SILVASONIC_FLEET_SERVER_ADMIN_HOST": "127.0.0.1",
                "SILVASONIC_FLEET_SERVER_ADMIN_PORT": str(admin_port),
                "SILVASONIC_FLEET_SERVER_DB_PATH": "/data/fleet/fleet.db",
            },
            volumes=[f"{data_dir}:/data/fleet:z"],
            extra_args=[
                "--read-only",
                "--tmpfs",
                "/tmp",
                "--cap-drop=all",
                "--security-opt=no-new-privileges",
            ],
        )
        wait_until(
            f"{fleet_name} ready",
            lambda: (
                httpx.get(
                    f"http://127.0.0.1:{fleet_port}/api/v1/health", trust_env=False
                ).status_code
                == 200
            ),
            timeout=60,
        )

        # Create a valid station token on the fleet server.
        tok_proc = subprocess.run(
            [
                "podman",
                "exec",
                fleet_name,
                "python",
                "-m",
                "silvasonic.fleet",
                "token",
                "create",
                "--name",
                "f6-proxy-station",
            ],
            capture_output=True,
            text=True,
            timeout=PODMAN_CLI_TIMEOUT_S,
            check=True,
        )
        token_match = re.search(r"^token:\s+(sft_\S+)$", tok_proc.stdout, re.MULTILINE)
        assert token_match is not None, f"Token not found in CLI output: {tok_proc.stdout}"
        token = token_match.group(1)

        podman_run(
            proxy_name,
            _CADDY_IMAGE,
            network="host",
            volumes=[f"{caddyfile_path}:/etc/caddy/Caddyfile:ro,z"],
        )
        wait_until(
            f"{proxy_name} ready",
            lambda: (
                httpx.get(
                    f"http://127.0.0.1:{proxy_port}/api/v1/health", trust_env=False
                ).status_code
                == 200
            ),
            timeout=30,
        )

        proxy_reports = f"http://127.0.0.1:{proxy_port}/api/v1/reports"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

        over = _example_report()
        over["station"]["padding"] = ""
        overhead = len(json.dumps(over).encode())
        over["station"]["padding"] = "x" * (MAX_REPORT_BYTES - overhead + 1)
        over_body = json.dumps(over).encode()
        assert len(over_body) == MAX_REPORT_BYTES + 1

        with httpx.Client(trust_env=False, timeout=15) as http:
            refused = http.post(proxy_reports, content=over_body, headers=headers)
            assert refused.status_code == 413

            normal = _example_report()
            accepted = http.post(proxy_reports, json=normal, headers=headers)
            assert accepted.status_code == 204
    finally:
        podman_stop_rm(proxy_name)
        podman_stop_rm(fleet_name)
