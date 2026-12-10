"""Unit tests: the Controller chooses BirdNET's model and its limit together (ADR-0020, ADR-0046).

The ``model`` setting names a model or ``auto``.  ``auto`` takes the best
model whose limit fits what the default station's budget leaves on this
host; the limits are estimates until the Pi measures them, and so are the
thresholds below.  The choice goes to the worker in ``SILVASONIC_BIRDNET_MODEL``
and its limit into the container, both part of ``config_hash``.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.controller import birdnet_model
from silvasonic.controller.birdnet_model import (
    BirdnetEnvConfig,
    birdnet_budget_mib,
    choose,
)
from silvasonic.controller.worker_evaluator import SystemWorkerEvaluator
from silvasonic.controller.worker_registry import SYSTEM_WORKERS
from silvasonic.core.schemas.birdnet_models import MODEL_VARIABLE, RunnableModelKey, memory_of
from structlog.testing import capture_logs

TWELVE_K: RunnableModelKey = "birdnet-plus-3.0-12k"
FP16: RunnableModelKey = "birdnet-plus-3.0-12k-fp16"
BNL: RunnableModelKey = "birdnet-plus-3.0-10k-bnl"
V24: RunnableModelKey = "birdnet-2.4"
#: What a 4 GB and an 8 GB Pi 5 show (ADR-0020 §2.1).
PI_4GB, PI_8GB = 4030, 8062
RECORDER = 256
BATS = next(w for w in SYSTEM_WORKERS if w.name == "bats")
#: "1024m" in Arabic-Indic digits: ``int()`` reads them, Podman does not.
ARABIC_INDIC_1024M = "".join(chr(0x0660 + d) for d in (1, 0, 2, 4)) + "m"


@pytest.fixture(autouse=True)
def no_override(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No test inherits an override from the environment, nor an earlier test's log memo."""
    monkeypatch.delenv("SILVASONIC_BIRDNET_MEMORY_LIMIT", raising=False)
    with patch.object(birdnet_model, "_REPORTED_INVALID", set()):
        yield


def _auto(host: int, *, bats: bool = False, override: str | None = None) -> str:
    choice = choose(
        "auto",
        host_mib=host,
        recorder_limit_mib=RECORDER,
        other_workers_mib=512 if bats else 0,
        override=override,
    )
    return choice.model


@pytest.mark.unit
class TestAuto:
    """The thresholds that follow from today's estimated limits."""

    def test_the_budget_on_a_4gb_pi_without_bats(self) -> None:
        """4030 - 1470 reserve - 928 Tier 1 - 2 x 256 Recorders."""
        assert birdnet_budget_mib(PI_4GB, RECORDER, 0) == 1120

    @pytest.mark.parametrize(
        ("host", "bats", "model"),
        [
            (PI_4GB, False, TWELVE_K),  # 1120 MiB left: the 12K's 1088 fits
            (PI_4GB, True, V24),  # 608 MiB left: BNL's 768 does not fit, V2.4's 512 does
            (PI_8GB, False, TWELVE_K),
            (PI_8GB, True, TWELVE_K),
        ],
    )
    def test_board(self, host: int, bats: bool, model: str) -> None:
        assert _auto(host, bats=bats) == model

    def test_the_limit_is_the_models(self) -> None:
        choice = choose("auto", host_mib=PI_8GB, recorder_limit_mib=RECORDER, other_workers_mib=0)
        assert choice.memory_limit == memory_of(TWELVE_K).memory_limit == "1088m"
        assert choice.budget_mib == birdnet_budget_mib(PI_8GB, RECORDER, 0)
        assert not choice.overridden

    def test_recorders_at_512_leave_less(self) -> None:
        """A station gone back to 512m Recorders counts them so: 608 MiB left."""
        choice = choose("auto", host_mib=PI_4GB, recorder_limit_mib=512, other_workers_mib=0)
        assert choice.model == V24

    def test_with_an_override_auto_fits_the_models_limit_into_it(self) -> None:
        assert _auto(PI_4GB, override="1088m") == TWELVE_K
        assert _auto(PI_8GB, override="1g") == BNL
        assert _auto(PI_8GB, override="512m") == V24

    def test_a_value_a_later_release_dropped_runs_as_auto(self) -> None:
        choice = choose(
            "birdnet-9", host_mib=PI_8GB, recorder_limit_mib=RECORDER, other_workers_mib=0
        )
        assert choice.model == TWELVE_K
        assert choice.setting == "birdnet-9 (as auto)"


@pytest.mark.unit
class TestANamedModel:
    """A model the setting names runs, with its own limit or the override."""

    @pytest.mark.parametrize("model", [TWELVE_K, FP16, BNL, V24])
    def test_its_own_limit(self, model: RunnableModelKey) -> None:
        choice = choose(model, host_mib=PI_4GB, recorder_limit_mib=RECORDER, other_workers_mib=512)
        assert (choice.model, choice.memory_limit) == (model, memory_of(model).memory_limit)
        assert choice.budget_mib is None

    def test_the_override_replaces_the_limit(self) -> None:
        choice = choose(
            TWELVE_K,
            host_mib=PI_4GB,
            recorder_limit_mib=RECORDER,
            other_workers_mib=0,
            override="1536m",
        )
        assert (choice.model, choice.memory_limit, choice.overridden) == (TWELVE_K, "1536m", True)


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


def _session(enabled: list[str], stored: dict[str, Any] | None) -> AsyncMock:
    session = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = enabled
    session.execute.return_value = result
    session.get.return_value = SimpleNamespace(value=stored) if stored is not None else None
    return session


@pytest.mark.unit
@pytest.mark.asyncio
class TestTheEvaluator:
    """The worker's spec carries the choice; another choice is another container."""

    @pytest.fixture(autouse=True)
    def host(self) -> Iterator[None]:
        with patch("silvasonic.controller.worker_evaluator.host_memory_mib", return_value=PI_4GB):
            yield

    async def _birdnet(self, evaluator: SystemWorkerEvaluator, session: AsyncMock) -> Any:
        (spec,) = [s for s in await evaluator.evaluate(session) if s.name == "silvasonic-birdnet"]
        return spec

    async def test_the_default_runs_v24_at_512m_as_before(self) -> None:
        spec = await self._birdnet(SystemWorkerEvaluator(), _session(["birdnet"], None))

        assert spec.memory_limit == "512m"
        assert spec.environment[MODEL_VARIABLE] == V24

    async def test_auto_on_a_4gb_pi_and_bats_switched_on(self) -> None:
        evaluator = SystemWorkerEvaluator()

        alone = await self._birdnet(evaluator, _session(["birdnet"], {"model": "auto"}))
        beside = await self._birdnet(evaluator, _session(["birdnet", "bats"], {"model": "auto"}))

        assert (alone.environment[MODEL_VARIABLE], alone.memory_limit) == (TWELVE_K, "1088m")
        assert (beside.environment[MODEL_VARIABLE], beside.memory_limit) == (V24, "512m")
        assert alone.config_hash != beside.config_hash, "the worker is created anew"

    async def test_the_choice_is_logged_when_it_changes_not_in_every_cycle(self) -> None:
        evaluator = SystemWorkerEvaluator()

        with capture_logs() as logs:
            for _ in range(5):
                await self._birdnet(evaluator, _session(["birdnet"], {"model": BNL}))
            await self._birdnet(evaluator, _session(["birdnet"], {"model": V24}))

        chosen = [e for e in logs if e["event"] == "birdnet.model_chosen"]
        assert [e["model"] for e in chosen] == [BNL, V24]
        assert chosen[0]["memory_limit"] == "768m"
        assert chosen[0]["host_mib"] == PI_4GB

    async def test_a_stored_value_the_settings_refuse_is_the_default(self) -> None:
        spec = await self._birdnet(
            SystemWorkerEvaluator(), _session(["birdnet"], {"model": "birdnet-9"})
        )
        assert spec.environment[MODEL_VARIABLE] == V24

    async def test_the_bats_worker_is_untouched(self) -> None:
        specs = await SystemWorkerEvaluator().evaluate(_session(["bats"], {"model": "auto"}))

        (bats,) = specs
        assert bats.memory_limit == BATS.memory_limit
        assert MODEL_VARIABLE not in bats.environment


@pytest.mark.unit
def test_the_registrys_limit_is_the_default_models() -> None:
    """``compose.yml``'s template says the registry's limit; it is the default model's."""
    birdnet = next(w for w in SYSTEM_WORKERS if w.name == "birdnet")
    assert birdnet.memory_limit == memory_of(V24).memory_limit
