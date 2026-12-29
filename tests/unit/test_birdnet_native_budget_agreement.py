"""Agreement between Controller's native budget check and BirdNET's cgroup check (A2, L1).

On a native systemd station, ``silvasonic-birdnet.service`` carries the base
4 GB ``MemoryMax=`` directive (``768M``) and ``silvasonic-memory-class.service``
raises it to ``1152M`` at boot when ``ConditionMemory=>4096M`` holds.  Neither
unit sets ``SILVASONIC_BIRDNET_MODEL`` or reads ``SILVASONIC_BIRDNET_MEMORY_LIMIT``,
so the worker evaluates the database ``model`` setting against its own cgroup
``memory.max`` while the Controller's ``NativeReconciliationLoop`` checks the
shipped unit limit.  Both sides must agree across all four settings and both
memory classes:

- ``auto`` runs BNL on a 4 GB station (with or without Bats) and 12K above 4 GB.
- A named build runs whenever any build in its chain fits by its peak; the
  Controller reports a fault only where the worker would hold.
"""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from silvasonic.birdnet.service import BirdNETService
from silvasonic.controller import birdnet_model
from silvasonic.controller.native_reconciler import NativeReconciliationLoop
from silvasonic.controller.recorder_config import RecorderConfigStore
from silvasonic.controller.worker_markers import WorkerMarkerStore, WorkerModuleStates
from silvasonic.core.health import HealthMonitor

_ROOT = Path(__file__).resolve().parents[2]
_BIRDNET_UNIT = _ROOT / "deploy" / "native" / "stage2" / "systemd" / "silvasonic-birdnet.service"
_MEMORY_CLASS_UNIT = (
    _ROOT / "deploy" / "native" / "stage2" / "systemd" / "silvasonic-memory-class.service"
)
_ALL_SETTINGS = (
    "auto",
    "birdnet-plus-3.0-12k",
    "birdnet-plus-3.0-12k-fp16",
    "birdnet-plus-3.0-10k-bnl",
)


def _parse_mib(raw: str) -> int:
    value = int(raw[:-1])
    unit = raw[-1].upper()
    if unit == "G":
        return value * 1024
    if unit == "M":
        return value
    raise ValueError(f"Unsupported systemd memory unit: {raw!r}")


def _unit_birdnet_limits() -> tuple[int, int, int]:
    """Return ``(threshold_mib, small_limit_mib, large_limit_mib)`` from the systemd units."""
    birdnet_text = _BIRDNET_UNIT.read_text(encoding="utf-8")
    small_match = re.search(r"^MemoryMax=([0-9]+[MG])$", birdnet_text, re.MULTILINE)
    assert small_match is not None, f"MemoryMax= not found in {_BIRDNET_UNIT}"
    small_mib = _parse_mib(small_match.group(1))

    mc_text = _MEMORY_CLASS_UNIT.read_text(encoding="utf-8")
    cond_match = re.search(r"^ConditionMemory=>([0-9]+[MG])$", mc_text, re.MULTILINE)
    assert cond_match is not None, f"ConditionMemory=> not found in {_MEMORY_CLASS_UNIT}"
    threshold_mib = _parse_mib(cond_match.group(1))

    large_match = re.search(
        r"silvasonic-birdnet\.service\b.*?\bMemoryMax=([0-9]+[MG])",
        mc_text,
    )
    assert large_match is not None, f"birdnet MemoryMax= not found in {_MEMORY_CLASS_UNIT}"
    large_mib = _parse_mib(large_match.group(1))

    return threshold_mib, small_mib, large_mib


@pytest.mark.unit
@pytest.mark.parametrize("setting", _ALL_SETTINGS)
@pytest.mark.parametrize(
    ("host_mib", "bats_enabled"),
    [
        (4030, False),  # 4 GB Pi 5 without bats
        (4030, True),  # 4 GB Pi 5 with bats
        (8062, False),  # 8 GB Pi 5 without bats
        (8062, True),  # 8 GB Pi 5 with bats
    ],
)
def test_controller_and_worker_agree_on_native_station_fit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    setting: str,
    host_mib: int,
    bats_enabled: bool,
) -> None:
    """Controller native budget check and BirdNET cgroup check agree across all 4 settings."""
    monkeypatch.delenv("SILVASONIC_BIRDNET_MODEL", raising=False)

    threshold_mib, small_mib, large_mib = _unit_birdnet_limits()
    unit_limit_mib = large_mib if host_mib > threshold_mib else small_mib

    # Worker side: real cgroup v2 memory.max set to the systemd unit's MemoryMax.
    proc_cgroup = tmp_path / "proc_cgroup"
    proc_cgroup.write_text("0::/system.slice/silvasonic-birdnet.service\n", encoding="utf-8")
    cg_root = tmp_path / "cgroup"
    unit_cg = cg_root / "system.slice" / "silvasonic-birdnet.service"
    unit_cg.mkdir(parents=True)
    (unit_cg / "memory.max").write_text(f"{unit_limit_mib * 1024 * 1024}\n", encoding="ascii")

    with (
        patch.dict(
            "os.environ",
            {
                "SILVASONIC_INSTANCE_ID": "birdnet-agree",
                "SILVASONIC_WORKSPACE_DIR": str(tmp_path / "birdnet"),
            },
        ),
        patch("silvasonic.birdnet.service.PROC_SELF_CGROUP", proc_cgroup),
        patch("silvasonic.birdnet.service.CGROUP_ROOT", cg_root),
    ):
        worker = BirdNETService()
        candidates, _reason = worker._candidates(setting)
    worker_has_candidate = bool(candidates)

    # Controller side: real NativeReconciliationLoop._check_birdnet_model_budget.
    health = HealthMonitor()
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    loop = NativeReconciliationLoop(
        hardware_evaluator=MagicMock(),
        recorder_config_store=RecorderConfigStore(
            tmp_path / "config" / "recorder", recorder_dir=tmp_path / "recorder"
        ),
        worker_marker_store=WorkerMarkerStore(tmp_path / "config" / "modules"),
        runtime_path=runtime_dir,
        interval=1.0,
    )
    loop.set_health(health)

    enabled = frozenset({"birdnet", "bats"} if bats_enabled else {"birdnet"})
    disabled = frozenset() if bats_enabled else frozenset({"bats"})
    module_states = WorkerModuleStates(enabled=enabled, disabled=disabled, missing=frozenset())
    with patch("silvasonic.controller.birdnet_model.host_memory_mib", return_value=host_mib):
        loop._check_birdnet_model_budget(module_states, setting)

    controller_fits = loop._last_birdnet_fault is None
    assert controller_fits == worker_has_candidate, (
        f"setting={setting!r} host={host_mib} MiB bats={bats_enabled} "
        f"unit_MemoryMax={unit_limit_mib} MiB: "
        f"controller_fits={controller_fits} (fault={loop._last_birdnet_fault!r}) "
        f"!= worker_has_candidate={worker_has_candidate} (candidates={candidates!r})"
    )
    if setting == "auto":
        expected_first = (
            "birdnet-plus-3.0-12k" if host_mib > threshold_mib else "birdnet-plus-3.0-10k-bnl"
        )
        assert controller_fits is True
        assert candidates and candidates[0] == expected_first


@pytest.mark.unit
def test_controller_ignores_removed_memory_limit_env_variable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SILVASONIC_BIRDNET_MEMORY_LIMIT reaches no native unit and is ignored by the Controller."""
    monkeypatch.setenv("SILVASONIC_BIRDNET_MEMORY_LIMIT", "256m")

    health = HealthMonitor()
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    loop = NativeReconciliationLoop(
        hardware_evaluator=MagicMock(),
        recorder_config_store=RecorderConfigStore(
            tmp_path / "config" / "recorder", recorder_dir=tmp_path / "recorder"
        ),
        worker_marker_store=WorkerMarkerStore(tmp_path / "config" / "modules"),
        runtime_path=runtime_dir,
        interval=1.0,
    )
    loop.set_health(health)

    module_states = WorkerModuleStates(
        enabled=frozenset({"birdnet"}), disabled=frozenset({"bats"}), missing=frozenset()
    )
    with patch("silvasonic.controller.birdnet_model.host_memory_mib", return_value=8062):
        loop._check_birdnet_model_budget(module_states, "auto")

    assert loop._last_birdnet_fault is None


@pytest.mark.unit
def test_controller_native_unit_constants_match_systemd_units() -> None:
    """Controller's native unit memory constants stay pinned to the shipped systemd units."""
    threshold_mib, small_mib, large_mib = _unit_birdnet_limits()
    assert small_mib == 768
    assert threshold_mib == birdnet_model.NATIVE_MEMORY_CLASS_THRESHOLD_MIB
    assert small_mib == birdnet_model.NATIVE_BIRDNET_SMALL_LIMIT_MIB
    assert large_mib == birdnet_model.NATIVE_BIRDNET_LARGE_LIMIT_MIB
    assert birdnet_model.native_unit_memory_limit_mib(4030) == small_mib
    assert birdnet_model.native_unit_memory_limit_mib(8062) == large_mib
