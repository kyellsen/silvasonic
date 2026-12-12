"""The worker runs the Controller's model, inside its limit, and steps down a chain.

The Controller chooses the model with the worker's memory limit and names it
in ``SILVASONIC_BIRDNET_MODEL`` (ADR-0020, ADR-0046).  The worker checks the
model's peak against its own ``memory.max`` once more; a model above it, or
one that does not load, gives way to the next smaller one: 12K, 12K FP16,
BNL, V2.4.  Where none fits or loads, the worker holds.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from silvasonic.birdnet.models import (
    BIRDNET_PLUS_V3_0_10K_BNL,
    BIRDNET_PLUS_V3_0_12K,
    BIRDNET_PLUS_V3_0_12K_FP16,
    BIRDNET_V2_4,
    PINNED,
)
from silvasonic.birdnet.service import BirdNETService, memory_max_mib
from silvasonic.core.schemas.birdnet_models import MODEL_VARIABLE, RunnableModelKey, memory_of
from silvasonic.core.schemas.settings import BirdnetSettings, StationSettings
from structlog.testing import capture_logs

TWELVE_K: RunnableModelKey = "birdnet-plus-3.0-12k"


@pytest.fixture
def memory_max(tmp_path: Path) -> Iterator[Callable[[str], None]]:
    """The worker's ``memory.max``, as its cgroup v2 unit directory holds it."""
    proc_cgroup = tmp_path / "proc_cgroup"
    proc_cgroup.write_text("0::/system.slice/silvasonic-birdnet.service\n", encoding="utf-8")
    cg_root = tmp_path / "cgroup"
    unit_dir = cg_root / "system.slice" / "silvasonic-birdnet.service"
    unit_dir.mkdir(parents=True)
    path = unit_dir / "memory.max"
    path.write_text("max\n", encoding="ascii")

    def set_to(value: str) -> None:
        path.write_text(f"{value}\n", encoding="ascii")

    with (
        patch("silvasonic.birdnet.service.PROC_SELF_CGROUP", proc_cgroup),
        patch("silvasonic.birdnet.service.CGROUP_ROOT", cg_root),
    ):
        yield set_to


def _service(tmp_path: Path, controller_model: str | None = None) -> BirdNETService:
    environment = {
        "SILVASONIC_INSTANCE_ID": "birdnet-test",
        "SILVASONIC_WORKSPACE_DIR": str(tmp_path),
    }
    if controller_model is not None:
        environment[MODEL_VARIABLE] = controller_model
    with patch.dict("os.environ", environment):
        service = BirdNETService()
    service.birdnet_config = BirdnetSettings()
    service.station_config = StationSettings(latitude=53.5, longitude=10.0)
    return service


def _loaded(model_runtime: SimpleNamespace) -> list[str]:
    return [c.args[0].key for c in model_runtime.load_engine.call_args_list]


def _events(logs: Sequence[Mapping[str, Any]], event: str) -> list[Mapping[str, Any]]:
    return [e for e in logs if e["event"] == event]


@pytest.mark.unit
class TestMemoryMax:
    """What the cgroup says, in MiB."""

    @pytest.mark.parametrize(
        ("content", "mib"), [("1140850688", 1088), ("536870912", 512), ("max", None), ("", None)]
    )
    def test_read(self, memory_max: Callable[[str], None], content: str, mib: int | None) -> None:
        memory_max(content)
        assert memory_max_mib() == mib

    def test_no_file_is_no_limit(self, tmp_path: Path) -> None:
        with patch("silvasonic.birdnet.service.PROC_SELF_CGROUP", tmp_path / "absent"):
            assert memory_max_mib() is None


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.usefixtures("model_registration")
class TestTheControllersChoice:
    """``SILVASONIC_BIRDNET_MODEL`` names the model; the setting no longer does."""

    async def test_runs_the_model_the_controller_named(
        self, tmp_path: Path, model_runtime: SimpleNamespace, memory_max: Callable[[str], None]
    ) -> None:
        memory_max(str(memory_of(TWELVE_K).limit_mib * 1024 * 1024))
        service = _service(tmp_path, TWELVE_K)
        service._shutdown_event.set()

        await service.run()

        assert _loaded(model_runtime) == [TWELVE_K]
        assert service.model is BIRDNET_PLUS_V3_0_12K

    async def test_a_value_no_model_has_is_logged_and_the_setting_decides(
        self, tmp_path: Path, model_runtime: SimpleNamespace
    ) -> None:
        with capture_logs() as logs:
            service = _service(tmp_path, "birdnet-9")
        service._shutdown_event.set()

        await service.run()

        (event,) = _events(logs, "birdnet.model_variable_invalid")
        assert event["log_level"] == "error"
        assert _loaded(model_runtime) == [BIRDNET_V2_4.key]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.usefixtures("model_registration")
class TestTheChain:
    """From the model asked for down to V2.4, one model at a time."""

    async def test_each_failure_gives_way_to_the_next_smaller_model(
        self, tmp_path: Path, model_runtime: SimpleNamespace
    ) -> None:
        model_runtime.load_engine.side_effect = [
            RuntimeError("12K not in the image"),
            RuntimeError("FP16 not in the image"),
            MagicMock(name="bnl"),
        ]
        service = _service(tmp_path, TWELVE_K)
        service._shutdown_event.set()

        with capture_logs() as logs:
            await service.run()

        assert _loaded(model_runtime) == [
            TWELVE_K,
            BIRDNET_PLUS_V3_0_12K_FP16.key,
            BIRDNET_PLUS_V3_0_10K_BNL.key,
        ]
        assert service.model is BIRDNET_PLUS_V3_0_10K_BNL
        (fallback,) = _events(logs, "birdnet.model_fallback")
        assert fallback["log_level"] == "error"
        assert fallback["model"] == TWELVE_K
        assert fallback["running_on"] == BIRDNET_PLUS_V3_0_10K_BNL.key
        assert fallback["error"] == "12K not in the image"

    async def test_a_model_above_the_limit_is_not_loaded_at_all(
        self, tmp_path: Path, model_runtime: SimpleNamespace, memory_max: Callable[[str], None]
    ) -> None:
        """A limit set by hand below the model's peak: no OOM kill, the next model that fits."""
        memory_max(str(640 * 1024 * 1024))
        service = _service(tmp_path, TWELVE_K)
        service._shutdown_event.set()

        with capture_logs() as logs:
            await service.run()

        assert _loaded(model_runtime) == [BIRDNET_PLUS_V3_0_10K_BNL.key]
        (event,) = _events(logs, "birdnet.model_too_large")
        assert event["log_level"] == "error"
        assert event["peak_mib"] == memory_of(TWELVE_K).peak_mib
        assert event["memory_max_mib"] == 640
        assert event["running_on"] == BIRDNET_PLUS_V3_0_10K_BNL.key
        assert _events(logs, "birdnet.model_fallback") == [], "nothing failed to load"

    async def test_where_no_model_fits_the_worker_holds(
        self,
        tmp_path: Path,
        model_runtime: SimpleNamespace,
        memory_max: Callable[[str], None],
        stop_soon: Callable[[BirdNETService], None],
    ) -> None:
        memory_max(str(128 * 1024 * 1024))
        service = _service(tmp_path, TWELVE_K)
        stop_soon(service)

        await service.run()

        assert _loaded(model_runtime) == []
        birdnet = service.health.get_status()["components"]["birdnet"]
        assert birdnet["healthy"] is False
        assert "128 MiB" in birdnet["details"]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.usefixtures("model_registration")
class TestAutoWithoutTheController:
    """A worker started by hand with ``auto``: the best model under its own limit."""

    @pytest.mark.parametrize(
        ("limit_mib", "model"),
        [
            (None, TWELVE_K),
            (1088, TWELVE_K),
            (800, BIRDNET_PLUS_V3_0_10K_BNL.key),
            (700, BIRDNET_V2_4.key),
            (400, BIRDNET_V2_4.key),
        ],
    )
    async def test_best_under_the_limit(
        self,
        tmp_path: Path,
        model_runtime: SimpleNamespace,
        memory_max: Callable[[str], None],
        limit_mib: int | None,
        model: str,
    ) -> None:
        if limit_mib is not None:
            memory_max(str(limit_mib * 1024 * 1024))
        service = _service(tmp_path)
        service.birdnet_config = BirdnetSettings(model="auto")
        service._shutdown_event.set()

        with capture_logs() as logs:
            await service.run()

        assert _loaded(model_runtime) == [model]
        assert service.model is PINNED[model]
        assert _events(logs, "birdnet.model_too_large") == [], "auto names no model"
