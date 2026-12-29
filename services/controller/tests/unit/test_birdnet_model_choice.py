"""Unit tests: the Controller chooses BirdNET's build and its limit together (ADR-0020, ADR-0046).

The ``model`` setting names a V3.0 build or ``auto``.  ``auto`` takes the best
build whose limit fits what the default station's budget leaves on this host;
where no build fits, the Controller logs an error, marks the optional
``birdnet`` health entry unhealthy, and still gives the smallest build's
numbers, never zero.
"""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import patch

import pytest
from silvasonic.controller import birdnet_model
from silvasonic.controller.birdnet_model import (
    BirdnetEnvConfig,
    birdnet_budget_mib,
    choose,
)
from silvasonic.controller.worker_registry import SYSTEM_WORKERS
from silvasonic.core.health import HealthMonitor
from silvasonic.core.schemas.birdnet_models import (
    SMALLEST,
    RunnableModelKey,
    memory_of,
)
from structlog.testing import capture_logs

TWELVE_K: RunnableModelKey = "birdnet-plus-3.0-12k"
FP16: RunnableModelKey = "birdnet-plus-3.0-12k-fp16"
BNL: RunnableModelKey = "birdnet-plus-3.0-10k-bnl"
#: What a 4 GB and an 8 GB Pi 5 show (ADR-0020 §2.1).
PI_4GB, PI_8GB = 4030, 8062
RECORDER = 256
#: "1024m" in Arabic-Indic digits: ``int()`` reads them, Podman does not.
ARABIC_INDIC_1024M = "".join(chr(0x0660 + d) for d in (1, 0, 2, 4)) + "m"


@pytest.fixture(autouse=True)
def no_override(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No test inherits an override from the environment, nor an earlier test's log memo."""
    monkeypatch.delenv("SILVASONIC_BIRDNET_MEMORY_LIMIT", raising=False)
    with patch.object(birdnet_model, "_REPORTED_INVALID", set()):
        yield


@pytest.mark.unit
class TestAuto:
    """Table-driven Controller choices across host memory, bats, and overrides (R3, D4)."""

    def test_the_budget_on_a_4gb_pi_without_bats(self) -> None:
        """4030 - 1470 reserve - 928 Tier 1 - 2 x 256 Recorders."""
        assert birdnet_budget_mib(PI_4GB, RECORDER, 0) == 1120

    @pytest.mark.parametrize(
        ("host", "bats", "recorder_mib", "override", "model", "limit", "fits"),
        [
            # 8 GB Pi: 12K fits with or without bats
            (PI_8GB, False, RECORDER, None, TWELVE_K, "1088m", True),
            (PI_8GB, True, RECORDER, None, TWELVE_K, "1088m", True),
            # 4 GB Pi without bats: 1120 MiB left -> 12K's 1088 fits
            (PI_4GB, False, RECORDER, None, TWELVE_K, "1088m", True),
            # Budget too small for 12K (1088), enough for BNL (768): chooses BNL
            (3700, False, RECORDER, None, BNL, "768m", True),
            (PI_8GB, False, RECORDER, "1g", BNL, "1g", True),
            (PI_4GB, False, RECORDER, "1088m", TWELVE_K, "1088m", True),
            # 4 GB Pi with bats: 608 MiB left < BNL's 768 -> fault, smallest build's numbers
            (PI_4GB, True, RECORDER, None, BNL, "768m", False),
            # 4 GB Pi with 512m Recorders: 608 MiB left < BNL's 768 -> fault, smallest numbers
            (PI_4GB, False, 512, None, BNL, "768m", False),
            # Tiny host (negative budget): still smallest build's numbers, never zero
            (2048, False, RECORDER, None, BNL, "768m", False),
            # Override below BNL's 768: fault, override kept (never zero)
            (PI_8GB, False, RECORDER, "512m", BNL, "512m", False),
        ],
    )
    def test_choice_table(
        self,
        host: int,
        bats: bool,
        recorder_mib: int,
        override: str | None,
        model: RunnableModelKey,
        limit: str,
        fits: bool,
    ) -> None:
        health = HealthMonitor()
        with capture_logs() as logs:
            choice = choose(
                "auto",
                host_mib=host,
                recorder_limit_mib=recorder_mib,
                other_workers_mib=512 if bats else 0,
                override=override,
                health=health,
            )

        assert (choice.model, choice.memory_limit, choice.fits) == (model, limit, fits)
        assert birdnet_model.mib(choice.memory_limit) > 0
        comp = health.get_status()["components"]["birdnet"]
        assert comp["required"] is False
        assert comp["healthy"] is fits
        fault_events = [e for e in logs if e["event"] == "birdnet.no_model_fits"]
        if fits:
            assert choice.fault is None
            assert fault_events == []
        else:
            assert choice.model == SMALLEST
            assert choice.fault is not None
            assert str(memory_of(SMALLEST).limit_mib) in choice.fault
            assert str(choice.budget_mib) in choice.fault
            assert comp["state"] == "failed"
            assert choice.fault in comp["details"]
            assert len(fault_events) == 1
            assert fault_events[0]["log_level"] == "error"
            assert fault_events[0]["needed_mib"] == memory_of(SMALLEST).limit_mib

    def test_the_limit_is_the_models(self) -> None:
        choice = choose("auto", host_mib=PI_8GB, recorder_limit_mib=RECORDER, other_workers_mib=0)
        assert choice.memory_limit == memory_of(TWELVE_K).memory_limit == "1088m"
        assert choice.budget_mib == birdnet_budget_mib(PI_8GB, RECORDER, 0)
        assert not choice.overridden
        assert choice.fits

    def test_a_value_a_later_release_dropped_runs_as_auto(self) -> None:
        choice = choose(
            "birdnet-9", host_mib=PI_8GB, recorder_limit_mib=RECORDER, other_workers_mib=0
        )
        assert choice.model == TWELVE_K
        assert choice.setting == "birdnet-9 (as auto)"
        assert choice.fits


@pytest.mark.unit
class TestANamedModel:
    """A V3.0 build the setting names runs, with its own limit or the override."""

    @pytest.mark.parametrize("model", [TWELVE_K, FP16, BNL])
    def test_its_own_limit(self, model: RunnableModelKey) -> None:
        choice = choose(model, host_mib=PI_8GB, recorder_limit_mib=RECORDER, other_workers_mib=512)
        assert (choice.model, choice.memory_limit) == (model, memory_of(model).memory_limit)
        assert choice.budget_mib == birdnet_budget_mib(PI_8GB, RECORDER, 512)
        assert choice.fits

    def test_the_override_replaces_the_limit(self) -> None:
        choice = choose(
            TWELVE_K,
            host_mib=PI_4GB,
            recorder_limit_mib=RECORDER,
            other_workers_mib=0,
            override="1536m",
        )
        assert (choice.model, choice.memory_limit, choice.overridden) == (TWELVE_K, "1536m", True)

    @pytest.mark.parametrize("model", [TWELVE_K, FP16, BNL])
    def test_named_build_reports_fault_when_no_build_fits(self, model: RunnableModelKey) -> None:
        """A named build on a station where no build fits logs a fault and marks health failed."""
        health = HealthMonitor()
        with capture_logs() as logs:
            choice = choose(
                model,
                host_mib=PI_4GB,
                recorder_limit_mib=RECORDER,
                other_workers_mib=512,
                health=health,
            )

        assert choice.model == model
        assert choice.memory_limit == memory_of(model).memory_limit
        assert birdnet_model.mib(choice.memory_limit) > 0
        assert choice.fits is False
        assert choice.budget_mib == 608
        assert choice.fault is not None
        assert "608" in choice.fault
        assert str(memory_of(SMALLEST).limit_mib) in choice.fault

        fault_events = [e for e in logs if e["event"] == "birdnet.no_model_fits"]
        assert len(fault_events) == 1
        assert fault_events[0]["log_level"] == "error"
        assert fault_events[0]["budget_mib"] == 608
        assert fault_events[0]["needed_mib"] == memory_of(SMALLEST).limit_mib

        comp = health.get_status()["components"]["birdnet"]
        assert comp["healthy"] is False
        assert comp["required"] is False
        assert comp["state"] == "failed"


@pytest.mark.unit
class TestTheOverride:
    """``SILVASONIC_BIRDNET_MEMORY_LIMIT``: whole MiB or GiB, 256m to 4096m."""

    @pytest.mark.parametrize("value", ["256m", "1088m", "1g", "1G", "4096m", "4g"])
    def test_accepted(self, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
        monkeypatch.setenv("SILVASONIC_BIRDNET_MEMORY_LIMIT", value)
        assert value == BirdnetEnvConfig().BIRDNET_MEMORY_LIMIT

    def test_unset_and_empty_are_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert BirdnetEnvConfig().BIRDNET_MEMORY_LIMIT is None
        monkeypatch.setenv("SILVASONIC_BIRDNET_MEMORY_LIMIT", "")
        assert BirdnetEnvConfig().BIRDNET_MEMORY_LIMIT is None

    @pytest.mark.parametrize(
        "value", ["1024", "1 g", "0.5g", "255m", "5g", "1088m\n", ARABIC_INDIC_1024M]
    )
    def test_refused_once_with_an_error(self, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
        monkeypatch.setenv("SILVASONIC_BIRDNET_MEMORY_LIMIT", value)

        with capture_logs() as logs:
            assert BirdnetEnvConfig().BIRDNET_MEMORY_LIMIT is None
            assert BirdnetEnvConfig().BIRDNET_MEMORY_LIMIT is None

        (event,) = [e for e in logs if e["event"] == "birdnet.memory_limit_invalid"]
        assert event["log_level"] == "error"
        assert event["consequence"] == "the chosen model's own limit applies"


@pytest.mark.unit
def test_the_registrys_limit_matches_4gb_template() -> None:
    """``compose.yml``'s template keeps the 4 GB station budget limit."""
    birdnet = next(w for w in SYSTEM_WORKERS if w.name == "birdnet")
    assert birdnet.memory_limit == "512m"
