"""Unit tests for the forwarded log line (silvasonic.core.schemas.logs)."""

import json

import pytest
from pydantic import ValidationError
from silvasonic.core.schemas.api import LogLine
from silvasonic.core.schemas.logs import LOGS_CHANNEL, LogPayload


@pytest.mark.unit
class TestLogPayload:
    """The shape a reader of ``silvasonic:logs`` relies on."""

    def test_channel(self) -> None:
        """The channel is the one ADR-0022 names."""
        assert LOGS_CHANNEL == "silvasonic:logs"

    def test_forwarder_payload(self) -> None:
        """The forwarder's JSON validates; unknown keys are ignored."""
        payload = LogPayload.model_validate_json(
            json.dumps(
                {
                    "service": "birdnet",
                    "instance_id": "birdnet",
                    "container_name": "silvasonic-birdnet",
                    "level": "info",
                    "message": {"structured": True},
                    "timestamp": "2026-12-06T10:00:00Z",
                    "something_new": 1,
                }
            )
        )
        assert payload.service == "birdnet"
        assert payload.message == {"structured": True}
        assert payload.logger is None

    def test_routing_fields_are_required(self) -> None:
        """A payload without service or instance cannot be routed."""
        with pytest.raises(ValidationError):
            LogPayload.model_validate({"instance_id": "x"})
        with pytest.raises(ValidationError):
            LogPayload.model_validate({"service": 1, "instance_id": "x"})


@pytest.mark.unit
class TestLogLine:
    """The contract's ``LogLine``."""

    def test_level_is_the_contract_enum(self) -> None:
        """Only the contract's five levels are a level."""
        with pytest.raises(ValidationError):
            LogLine.model_validate(
                {
                    "time": "2026-12-06T10:00:00Z",
                    "component_id": "bats",
                    "level": "raw",
                    "message": "",
                }
            )
