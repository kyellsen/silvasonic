"""Unit tests: the alert codes shared by the station and the fleet server."""

import re
import uuid

import pytest
from silvasonic.core.schemas.alerts import ALERT_NAMESPACE, ALERT_SEVERITY, AlertCode, alert_id


@pytest.mark.unit
class TestAlertCodes:
    """One list of codes, each with a severity and a contract-shaped name."""

    def test_every_code_has_a_severity(self) -> None:
        """No code without a severity, no severity without a code."""
        assert set(ALERT_SEVERITY) == set(AlertCode)
        assert set(ALERT_SEVERITY.values()) <= {"info", "warning", "critical"}

    def test_names(self) -> None:
        """``<resource>.<what>`` in lower case, as the contract's examples are."""
        for code in AlertCode:
            assert re.fullmatch(r"[a-z]+\.[a-z_]+", code.value), code

    def test_fleet_codes(self) -> None:
        """The three codes the fleet server raises are here, all critical."""
        assert ALERT_SEVERITY[AlertCode("recording.stalled")] == "critical"
        assert ALERT_SEVERITY[AlertCode("station.silent")] == "critical"
        assert ALERT_SEVERITY[AlertCode("station.duplicate")] == "critical"

    def test_microphone_missing_code_is_warning(self) -> None:
        """``microphone.missing`` is a warning alert, never critical (mic2 D1)."""
        assert AlertCode.MICROPHONE_MISSING == "microphone.missing"
        assert ALERT_SEVERITY[AlertCode.MICROPHONE_MISSING] == "warning"

    def test_alert_id(self) -> None:
        """A fixed namespace: the same condition gets the same id everywhere."""
        station = uuid.UUID(int=1)
        expected = uuid.uuid5(ALERT_NAMESPACE, f"{station}/station.silent/")
        assert alert_id(station, AlertCode.STATION_SILENT) == expected
        assert alert_id(station, "recording.stalled", ("microphone", "m")) == uuid.uuid5(
            ALERT_NAMESPACE, f"{station}/recording.stalled/microphone:m"
        )
