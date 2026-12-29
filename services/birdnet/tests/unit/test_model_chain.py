"""The worker runs the configured V3.0 build inside its limit and steps down to BNL (R3, D4).

The fallback chain runs 12K -> 12K FP16 -> BNL and stops at BNL.  Where BNL
does not fit the cgroup ``memory.max`` or fails to load, the worker holds with
``hold_unhealthy`` and a reason naming both the memory it has and the memory
it needs.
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
    PINNED,
)
from silvasonic.birdnet.service import BirdNETService, memory_max_mib
from silvasonic.core.schemas.birdnet_models import MODEL_VARIABLE, RunnableModelKey, memory_of
from silvasonic.core.schemas.settings import BirdnetSettings, StationSettings
from structlog.testing import capture_logs

TWELVE_K: RunnableModelKey = "birdnet-plus-3.0-12k"
FP16: RunnableModelKey = "birdnet-plus-3.0-12k-fp16"
BNL: RunnableModelKey = "birdnet-plus-3.0-10k-bnl"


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
    """``SILVASONIC_BIRDNET_MODEL`` names the build; invalid values fall back to the setting."""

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
        assert _loaded(model_runtime) == [TWELVE_K]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.usefixtures("model_registration")
class TestTheChain:
    """Table-driven worker chain from 12K down to BNL, holding when BNL does not fit or load."""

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

        assert _loaded(model_runtime) == [TWELVE_K, FP16, BNL]
        assert service.model is BIRDNET_PLUS_V3_0_10K_BNL
        (fallback,) = _events(logs, "birdnet.model_fallback")
        assert fallback["log_level"] == "error"
        assert fallback["model"] == TWELVE_K
        assert fallback["running_on"] == BNL
        assert fallback["error"] == "12K not in the image"

    async def test_holds_when_bnl_itself_fails_to_load(
        self,
        tmp_path: Path,
        model_runtime: SimpleNamespace,
        memory_max: Callable[[str], None],
        stop_soon: Callable[[BirdNETService], None],
    ) -> None:
        memory_max(str(1152 * 1024 * 1024))
        model_runtime.load_engine.side_effect = RuntimeError("BNL weights unreadable")
        service = _service(tmp_path, BNL)
        stop_soon(service)

        await service.run()

        assert _loaded(model_runtime) == [BNL]
        birdnet = service.health.get_status()["components"]["birdnet"]
        assert birdnet["healthy"] is False
        assert "BNL weights unreadable" in birdnet["details"]
        assert "1152 MiB" in birdnet["details"]
        assert f"{memory_of(BNL).peak_mib} MiB" in birdnet["details"]

    async def test_holds_with_memory_figures_when_auto_chain_fails_to_load(
        self,
        tmp_path: Path,
        model_runtime: SimpleNamespace,
        memory_max: Callable[[str], None],
        stop_soon: Callable[[BirdNETService], None],
    ) -> None:
        memory_max(str(1152 * 1024 * 1024))
        model_runtime.load_engine.side_effect = RuntimeError("weights missing")
        service = _service(tmp_path)
        service.birdnet_config = BirdnetSettings(model="auto")
        stop_soon(service)

        await service.run()

        assert _loaded(model_runtime) == [TWELVE_K, FP16, BNL]
        birdnet = service.health.get_status()["components"]["birdnet"]
        assert birdnet["healthy"] is False
        assert "weights missing" in birdnet["details"]
        assert "1152 MiB" in birdnet["details"]
        assert f"{memory_of(BNL).limit_mib} MiB" in birdnet["details"]

    async def test_holds_with_memory_figures_without_cgroup_limit_when_bnl_fails(
        self,
        tmp_path: Path,
        model_runtime: SimpleNamespace,
        stop_soon: Callable[[BirdNETService], None],
    ) -> None:
        model_runtime.load_engine.side_effect = RuntimeError("BNL weights unreadable")
        service = _service(tmp_path, BNL)
        stop_soon(service)

        await service.run()

        assert _loaded(model_runtime) == [BNL]
        birdnet = service.health.get_status()["components"]["birdnet"]
        assert birdnet["healthy"] is False
        assert "BNL weights unreadable" in birdnet["details"]
        assert "unbounded" in birdnet["details"]
        assert f"{memory_of(BNL).peak_mib} MiB" in birdnet["details"]

    async def test_a_model_above_the_limit_is_not_loaded_at_all(
        self, tmp_path: Path, model_runtime: SimpleNamespace, memory_max: Callable[[str], None]
    ) -> None:
        """A limit set below 12K's peak skips to BNL without triggering OOM."""
        memory_max(str(640 * 1024 * 1024))
        service = _service(tmp_path, TWELVE_K)
        service._shutdown_event.set()

        with capture_logs() as logs:
            await service.run()

        assert _loaded(model_runtime) == [BNL]
        (event,) = _events(logs, "birdnet.model_too_large")
        assert event["log_level"] == "error"
        assert event["peak_mib"] == memory_of(TWELVE_K).peak_mib
        assert event["memory_max_mib"] == 640
        assert event["running_on"] == BNL
        assert _events(logs, "birdnet.model_fallback") == [], "nothing failed to load"

    @pytest.mark.parametrize(
        ("setting", "limit_mib", "expected_model", "expected_needed_mib"),
        [
            # Fresh station default ("auto"):
            ("auto", None, TWELVE_K, None),
            ("auto", 1152, TWELVE_K, None),  # 8 GB Pi 5 native unit
            ("auto", 1088, TWELVE_K, None),
            ("auto", 800, BNL, None),
            ("auto", 768, BNL, None),  # 4 GB Pi 5 native unit default
            # Too small for BNL's limit (768 MiB): stated hold
            ("auto", 767, None, 768),
            ("auto", 512, None, 768),  # restrictive drop-in below BNL's limit
            ("auto", 400, None, 768),
            # Explicit build name checked against peak_mib:
            (TWELVE_K, 1088, TWELVE_K, None),
            (TWELVE_K, 640, BNL, None),
            (TWELVE_K, 400, None, 479),
            (BNL, 512, BNL, None),
            (BNL, 128, None, 479),
        ],
    )
    async def test_chain_by_memory_limit(
        self,
        tmp_path: Path,
        model_runtime: SimpleNamespace,
        memory_max: Callable[[str], None],
        stop_soon: Callable[[BirdNETService], None],
        setting: str,
        limit_mib: int | None,
        expected_model: RunnableModelKey | None,
        expected_needed_mib: int | None,
    ) -> None:
        if limit_mib is not None:
            memory_max(str(limit_mib * 1024 * 1024))
        service = _service(tmp_path)
        service.birdnet_config = BirdnetSettings(model=setting)  # ty: ignore[invalid-argument-type]
        if expected_model is None:
            stop_soon(service)
        else:
            service._shutdown_event.set()

        with capture_logs() as logs:
            await service.run()

        if expected_model is not None:
            assert _loaded(model_runtime) == [expected_model]
            assert service.model is PINNED[expected_model]
            if setting == "auto":
                assert _events(logs, "birdnet.model_too_large") == []
        else:
            assert _loaded(model_runtime) == []
            birdnet = service.health.get_status()["components"]["birdnet"]
            assert birdnet["healthy"] is False
            assert f"{limit_mib} MiB" in birdnet["details"]
            assert f"{expected_needed_mib} MiB" in birdnet["details"]
