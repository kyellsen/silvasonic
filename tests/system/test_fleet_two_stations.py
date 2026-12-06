"""System test: two stations report to a fleet server container (ADR-0047, Phase 7).

The fleet server runs from its image with a silence period of seconds. The
test plays two stations: it posts their reports over HTTP to the server's
public listener, each with its own station token, as a Fleet-Agent does.
The agent itself cannot report that often (its interval is at least 60
seconds); ``test_fleet_reporting.py`` runs it against the server.

The reports are the frozen report of a station version
(``services/fleet/tests/fixtures/reports``) with fresh ids and times. Both
stations carry the same name, as two stations left at their default would:
the server tells them apart by their ids.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from silvasonic.core.ids import uuid7
from silvasonic.test_utils.built_images import image_of, require_image

from ._system_helpers import (
    PODMAN_CLI_TIMEOUT_S,
    podman_logs,
    podman_run,
    podman_stop_rm,
    wait_until,
)
from .conftest import PODMAN_SOCKET, SOCKET_AVAILABLE

FLEET_IMAGE = image_of("fleet")

#: Seconds without a report until a station is silent, on the test's server.
SILENT_AFTER_S = 30
#: Seconds between two reports of a station that reports, well below the
#: silence period. The server makes a token wait ten seconds between reports,
#: counted from when each arrives; the test counts from when it starts each
#: ``podman exec``, whose start may take a second or more on a loaded host.
#: Three seconds above the ten keep that margin, and a report the server still
#: turns away is sent once more after its ``Retry-After``, as the agent does.
REPORT_EVERY_S = 13

#: The same name on both stations.
STATION_NAME = "Fleet Station"

_REPORT = (
    Path(__file__).resolve().parents[2]
    / "services/fleet/tests/fixtures/reports/report_dev_1a16ccb_least.json"
)
_TIMESTAMP = re.compile(r'"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?)Z"')
_RETRY_AFTER = re.compile(r"^retry-after:\s*(\d+)\s*$", re.IGNORECASE | re.MULTILINE)

pytestmark = [
    pytest.mark.system,
    pytest.mark.skipif(not SOCKET_AVAILABLE, reason=f"Podman socket not found at {PODMAN_SOCKET}"),
]


def _exec(container: str, *command: str, stdin: str | None = None) -> str:
    result = subprocess.run(
        ["podman", "exec", "-i", container, *command],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=PODMAN_CLI_TIMEOUT_S,
    )
    assert result.returncode == 0, f"{command[:3]} in {container}: {result.stderr}"
    return result.stdout


def _admin(container: str, path: str, body: dict[str, Any] | None = None) -> Any:
    """Ask the fleet server's administration listener, from inside its container."""
    command = ["curl", "-sf", f"http://127.0.0.1:8001/api/v1{path}"]
    if body is not None:
        command += ["-H", "X-Silvasonic-Csrf: 1", "-H", "content-type: application/json"]
        command += ["-d", json.dumps(body)]
    return json.loads(_exec(container, *command))


def _report_document(station_id: uuid.UUID) -> str:
    """The frozen report, sent now by the station ``station_id``."""
    template = _REPORT.read_text(encoding="utf-8")
    sent = datetime.fromisoformat(json.loads(template)["sent_at"])
    shift = datetime.now(UTC) - sent

    def _shifted(match: re.Match[str]) -> str:
        moment = datetime.fromisoformat(match.group(1)).replace(tzinfo=UTC) + shift
        return f'"{moment.isoformat().replace("+00:00", "Z")}"'

    report = json.loads(_TIMESTAMP.sub(_shifted, template))
    report["id"] = str(uuid7())
    report["station"]["id"] = str(station_id)
    report["station"]["name"] = STATION_NAME
    # Daily counts start at midnight in the timeline's zone (UTC here).
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    report["detection_timeline"]["items"] = [
        {"start": (today - timedelta(days=1)).isoformat().replace("+00:00", "Z"),
         "detection_count": 4, "species_count": 2},
        {"start": today.isoformat().replace("+00:00", "Z"),
         "detection_count": 1, "species_count": 1},
    ]  # fmt: skip
    return json.dumps(report)


@dataclass
class _Station:
    """A station the test plays: its id, its token, and whether it reports."""

    id: uuid.UUID
    token: str
    reporting: bool = True
    #: When it last reported, on the monotonic clock.
    last_report: float = float("-inf")

    def report_when_due(self, fleet: str) -> None:
        """Report if it reports and its last report is :data:`REPORT_EVERY_S` old."""
        if self.reporting and time.monotonic() - self.last_report >= REPORT_EVERY_S:
            self.last_report = time.monotonic()
            self.report(fleet)

    def report(self, fleet: str) -> None:
        """Post one report; a ``429`` is retried once, after its ``Retry-After``."""
        status, retry_after = self._post(fleet)
        if status == "429" and retry_after is not None:
            time.sleep(retry_after)
            self.last_report = time.monotonic()
            status, _ = self._post(fleet)
        assert status == "204", f"station {self.id}: report answered {status}"

    def _post(self, fleet: str) -> tuple[str, int | None]:
        """The status of one report, and the seconds of its ``Retry-After`` if any."""
        answer = _exec(
            fleet,
            "curl", "-s", "-o", "/dev/null", "-D", "-", "-w", "\n%{http_code}",
            "-X", "POST", "http://127.0.0.1:8000/api/v1/reports",
            "-H", f"authorization: Bearer {self.token}",
            "-H", "content-type: application/json",
            "--data-binary", "@-",
            stdin=_report_document(self.id),
        )  # fmt: skip
        headers, _, status = answer.rpartition("\n")
        retry_after = _RETRY_AFTER.search(headers)
        return status.strip(), int(retry_after.group(1)) if retry_after else None


def _report_until[T](
    what: str,
    fleet: str,
    stations: list[_Station],
    condition: Callable[[], T],
    timeout: float,
) -> T:
    """Let every reporting station report when due until ``condition`` holds."""
    deadline = time.monotonic() + timeout
    while True:
        for station in stations:
            station.report_when_due(fleet)
        result = condition()
        if result:
            return result
        if time.monotonic() > deadline:
            pytest.fail(f"timed out after {timeout} s waiting for {what}")
        time.sleep(1)


def _alerts(fleet: str, station: _Station) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = _admin(fleet, f"/alerts?station_id={station.id}")["items"]
    return items


def _stations(fleet: str) -> dict[str, dict[str, Any]]:
    return {item["id"]: item for item in _admin(fleet, "/stations")["items"]}


class TestTwoStations:
    """Two stations of the same name on one fleet server, one of them falling silent."""

    @pytest.mark.timeout(300)
    def test_silence_is_raised_and_resolved_for_the_silent_station_alone(
        self, system_network: str, run_id: str
    ) -> None:
        require_image(FLEET_IMAGE)
        fleet = f"silvasonic-fleet-{run_id}"
        try:
            podman_run(
                fleet,
                FLEET_IMAGE,
                env={
                    "SILVASONIC_FLEET_SERVER_SILENT_AFTER_S": str(SILENT_AFTER_S),
                    # The frozen report's segments are minutes old by its own clock.
                    "SILVASONIC_FLEET_SERVER_STALLED_AFTER_S": "3600",
                },
                network=system_network,
            )
            wait_until(f"{fleet} healthy", lambda: _healthy(fleet), timeout=60)
            first, second = (
                _Station(uuid7(), _admin(fleet, "/station-tokens", {"name": name})["token"])
                for name in ("station-first", "station-second")
            )
            both = [first, second]

            # Both appear, under the same name, as two stations.
            listed = _report_until(
                "both stations listed", fleet, both, lambda: len(_stations(fleet)) == 2, 30
            )
            assert listed
            stations = _stations(fleet)
            assert set(stations) == {str(first.id), str(second.id)}
            assert {item["name"] for item in stations.values()} == {STATION_NAME}

            # Reporting through more than a silence period, after the server's
            # wait at start, raises nothing.
            calm_until = time.monotonic() + SILENT_AFTER_S + 2 * REPORT_EVERY_S
            _report_until("a calm period", fleet, both, lambda: time.monotonic() > calm_until, 120)
            assert _alerts(fleet, first) == []
            assert _alerts(fleet, second) == []

            # The second falls silent; the first reports on.
            second.reporting = False
            raised = _report_until(
                "station.silent for the second station",
                fleet,
                both,
                lambda: [a for a in _alerts(fleet, second) if a["code"] == "station.silent"],
                timeout=SILENT_AFTER_S + 4 * REPORT_EVERY_S,
            )
            assert [alert["state"] for alert in raised] == ["active"]
            assert raised[0]["resolved_at"] is None
            assert _alerts(fleet, first) == []
            stations = _stations(fleet)
            assert stations[str(second.id)]["state"] == "silent"
            assert stations[str(second.id)]["silent_since"] is not None
            assert stations[str(first.id)]["state"] != "silent"
            assert stations[str(first.id)]["silent_since"] is None

            # It reports again: its alert resolves, and the first still has none.
            second.reporting = True
            resolved = _report_until(
                "the second station's alert resolved",
                fleet,
                both,
                lambda: [a for a in _alerts(fleet, second) if a["resolved_at"] is not None],
                timeout=3 * REPORT_EVERY_S,
            )
            assert [alert["id"] for alert in resolved] == [raised[0]["id"]]
            assert resolved[0]["state"] == "resolved"
            assert len(_alerts(fleet, second)) == 1
            assert _alerts(fleet, first) == []
            assert _stations(fleet)[str(second.id)]["state"] != "silent"
        except BaseException:
            print(podman_logs(fleet)[-6000:])
            raise
        finally:
            podman_stop_rm(fleet)


def _healthy(fleet: str) -> bool:
    result = subprocess.run(
        ["podman", "exec", fleet, "curl", "-sf", "http://127.0.0.1:8000/api/v1/health"],
        capture_output=True,
        timeout=PODMAN_CLI_TIMEOUT_S,
    )
    return result.returncode == 0
