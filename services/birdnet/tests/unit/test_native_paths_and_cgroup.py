"""Unit tests for BirdNET native cgroup v2 memory.max reader and SILVASONIC_DATA_ROOT paths.

Covers S6-3 (ADR-0042 §2.6, §2.10, B-9) and S6-4 (ADR-0042 §2.4, E-5):
- Parsing ``/proc/self/cgroup`` unified v2 ``0::<rel_path>`` entries.
- Walking from ``<cgroup_root>/<rel_path>/memory.max`` up to ``<cgroup_root>/memory.max``.
- Minimum finite cap across unit and parent slice, ``max`` fallback, and hybrid files.
- ``SILVASONIC_DATA_ROOT`` resolution for ``RECORDINGS_DIR``, ``WORKSPACE_DIR``, and
  ``BIRDNET_MODEL_DIR`` while preserving E-5 container defaults when unset.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from silvasonic.birdnet import service as birdnet_service
from silvasonic.birdnet.models import BIRDNET_PLUS_V3_0_10K_BNL, BIRDNET_PLUS_V3_0_12K
from silvasonic.birdnet.service import BirdNETService, memory_max_mib
from silvasonic.birdnet.settings import BirdnetEnvSettings
from silvasonic.core.schemas.settings import BirdnetSettings, StationSettings

_PATH_ENV_KEYS = (
    "SILVASONIC_DATA_ROOT",
    "SILVASONIC_RECORDINGS_DIR",
    "SILVASONIC_WORKSPACE_DIR",
    "SILVASONIC_BIRDNET_DIR",
    "SILVASONIC_MODELS_DIR",
    "SILVASONIC_BIRDNET_MODEL_DIR",
    "SILVASONIC_WORKER_MARKER_REQUIRED",
    "SILVASONIC_WORKER_MARKERS_DIR",
    "SILVASONIC_MARKER_POLL_INTERVAL_S",
)


def _write_cgroup(
    tmp_path: Path,
    proc_text: str,
    limits: dict[str, str],
) -> tuple[Path, Path]:
    """Create a fake ``/proc/self/cgroup`` and ``/sys/fs/cgroup`` tree under *tmp_path*."""
    proc_file = tmp_path / "proc_cgroup"
    proc_file.write_text(proc_text, encoding="utf-8")
    cg_root = tmp_path / "cgroup"
    cg_root.mkdir(parents=True, exist_ok=True)
    for rel_dir, value in limits.items():
        target = cg_root / rel_dir if rel_dir else cg_root
        target.mkdir(parents=True, exist_ok=True)
        (target / "memory.max").write_text(f"{value}\n", encoding="ascii")
    return proc_file, cg_root


@pytest.mark.unit
class TestCgroupV2MemoryMaxReader:
    """S6-3: Read native systemd unit cgroup v2 ``memory.max`` up the hierarchy."""

    def test_reads_nested_systemd_unit_memory_max(self, tmp_path: Path) -> None:
        """Unit drop-in cap under ``/system.slice/silvasonic-birdnet.service`` is found."""
        proc_file, cg_root = _write_cgroup(
            tmp_path,
            "0::/system.slice/silvasonic-birdnet.service\n",
            {
                "": "max",
                "system.slice": "max",
                "system.slice/silvasonic-birdnet.service": str(512 * 1024 * 1024),
            },
        )
        assert memory_max_mib(proc_cgroup=proc_file, cgroup_root=cg_root) == 512

    def test_parent_slice_tighter_cap_wins_over_unit_limit(self, tmp_path: Path) -> None:
        """Walking up ancestors returns the minimum finite integer limit in MiB."""
        proc_file, cg_root = _write_cgroup(
            tmp_path,
            "0::/system.slice/silvasonic-birdnet.service\n",
            {
                "": "max",
                "system.slice": str(640 * 1024 * 1024),
                "system.slice/silvasonic-birdnet.service": str(1088 * 1024 * 1024),
            },
        )
        assert memory_max_mib(proc_cgroup=proc_file, cgroup_root=cg_root) == 640

    def test_parent_slice_cap_applies_when_unit_is_max(self, tmp_path: Path) -> None:
        """When the unit itself is ``max``, an ancestor slice's finite cap is returned."""
        proc_file, cg_root = _write_cgroup(
            tmp_path,
            "0::/system.slice/silvasonic.slice/silvasonic-birdnet.service\n",
            {
                "system.slice": str(768 * 1024 * 1024),
                "system.slice/silvasonic.slice": "max",
                "system.slice/silvasonic.slice/silvasonic-birdnet.service": "max",
            },
        )
        assert memory_max_mib(proc_cgroup=proc_file, cgroup_root=cg_root) == 768

    def test_all_ancestors_max_returns_none(self, tmp_path: Path) -> None:
        """Unbounded hierarchy (every ancestor ``max``) returns ``None``."""
        proc_file, cg_root = _write_cgroup(
            tmp_path,
            "0::/system.slice/silvasonic-birdnet.service\n",
            {
                "": "max",
                "system.slice": "max",
                "system.slice/silvasonic-birdnet.service": "max",
            },
        )
        assert memory_max_mib(proc_cgroup=proc_file, cgroup_root=cg_root) is None

    def test_hybrid_proc_cgroup_ignores_v1_and_reads_v2(self, tmp_path: Path) -> None:
        """Unified v2 ``0::`` line is selected even alongside legacy cgroup v1 lines."""
        proc_file, cg_root = _write_cgroup(
            tmp_path,
            (
                "12:memory:/ignored-v1\n"
                "1:name=systemd:/ignored-systemd\n"
                "0::/system.slice/silvasonic-birdnet.service\n"
            ),
            {
                "system.slice/silvasonic-birdnet.service": str(1088 * 1024 * 1024),
            },
        )
        assert memory_max_mib(proc_cgroup=proc_file, cgroup_root=cg_root) == 1088

    def test_root_cgroup_slash_reads_root_memory_max(self, tmp_path: Path) -> None:
        """Container cgroup namespace (``0::/``) reads ``<cgroup_root>/memory.max``."""
        proc_file, cg_root = _write_cgroup(
            tmp_path,
            "0::/\n",
            {"": str(512 * 1024 * 1024)},
        )
        assert memory_max_mib(proc_cgroup=proc_file, cgroup_root=cg_root) == 512

    def test_missing_proc_cgroup_or_path_traversal_returns_none(self, tmp_path: Path) -> None:
        """Unreadable ``/proc/self/cgroup`` or ``..`` traversal returns ``None``."""
        assert memory_max_mib(proc_cgroup=tmp_path / "missing", cgroup_root=tmp_path) is None

        bad_proc = tmp_path / "bad_cgroup"
        bad_proc.write_text("0::/../../etc\n", encoding="utf-8")
        assert memory_max_mib(proc_cgroup=bad_proc, cgroup_root=tmp_path) is None

    def test_outside_namespace_root_cgroup_falls_back_to_root_memory_max(
        self, tmp_path: Path
    ) -> None:
        """L3: ``0::/../...`` stays inside ``cgroup_root`` and honours root ``memory.max``."""
        outside_decoy = tmp_path / "outside.slice"
        outside_decoy.mkdir()
        (outside_decoy / "memory.max").write_text(f"{128 * 1024 * 1024}\n", encoding="ascii")

        proc_file, cg_root = _write_cgroup(
            tmp_path,
            "0::/../outside.slice\n",
            {"": str(512 * 1024 * 1024)},
        )
        assert memory_max_mib(proc_cgroup=proc_file, cgroup_root=cg_root) == 512

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("model_registration")
    @pytest.mark.parametrize(
        ("unit_limit_mib", "expected_model"),
        [
            (768, BIRDNET_PLUS_V3_0_10K_BNL.key),
            (1088, BIRDNET_PLUS_V3_0_12K.key),
        ],
    )
    async def test_auto_selection_respects_nested_unit_memory_dropin(
        self,
        tmp_path: Path,
        model_runtime: SimpleNamespace,
        unit_limit_mib: int,
        expected_model: str,
    ) -> None:
        """``auto`` picks the largest model fitting the unit's fixed RAM-class drop-in."""
        proc_file, cg_root = _write_cgroup(
            tmp_path,
            "0::/system.slice/silvasonic-birdnet.service\n",
            {
                "system.slice": "max",
                "system.slice/silvasonic-birdnet.service": str(unit_limit_mib * 1024 * 1024),
            },
        )
        with (
            patch.object(birdnet_service, "PROC_SELF_CGROUP", proc_file),
            patch.object(birdnet_service, "CGROUP_ROOT", cg_root),
            patch.dict(
                "os.environ",
                {
                    "SILVASONIC_INSTANCE_ID": "birdnet",
                    "SILVASONIC_WORKSPACE_DIR": str(tmp_path / "ws"),
                },
            ),
        ):
            svc = BirdNETService()
            svc.birdnet_config = BirdnetSettings(model="auto")
            svc.station_config = StationSettings(latitude=53.5, longitude=10.0)
            svc._shutdown_event.set()
            await svc.run()

        assert [c.args[0].key for c in model_runtime.load_engine.call_args_list] == [expected_model]


@pytest.mark.unit
class TestBirdnetNativePaths:
    """S6-4: BirdNET resolves paths via ``SILVASONIC_DATA_ROOT`` with E-5 defaults."""

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for key in _PATH_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)

    def test_legacy_container_defaults_when_data_root_unset(self) -> None:
        """E-5: Legacy ``/data/...`` and ``/app/models`` defaults hold when unset."""
        cfg = BirdnetEnvSettings()
        assert cfg.RECORDINGS_DIR == "/data/recorder"
        assert cfg.WORKSPACE_DIR == "/data/birdnet"
        assert cfg.BIRDNET_MODEL_DIR == "/app/models"
        assert cfg.WORKER_MARKER_REQUIRED is False
        assert cfg.MARKER_POLL_INTERVAL_S == 2.0

    def test_data_root_resolves_recordings_workspace_and_model_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``SILVASONIC_DATA_ROOT`` derives recorder, birdnet workspace, and models/birdnet."""
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path))
        cfg = BirdnetEnvSettings()
        assert Path(cfg.RECORDINGS_DIR) == tmp_path / "recorder"
        assert Path(cfg.WORKSPACE_DIR) == tmp_path / "birdnet"
        assert Path(cfg.BIRDNET_MODEL_DIR) == tmp_path / "models" / "birdnet"

    def test_explicit_overrides_win_and_empty_falls_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Explicit env vars override DATA_ROOT; whitespace/empty falls back cleanly."""
        custom_models = tmp_path / "custom-models"
        custom_rec = tmp_path / "custom-rec"
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path))
        monkeypatch.setenv("SILVASONIC_BIRDNET_MODEL_DIR", str(custom_models))
        monkeypatch.setenv("SILVASONIC_RECORDINGS_DIR", str(custom_rec))
        monkeypatch.setenv("SILVASONIC_WORKSPACE_DIR", "  ")

        cfg = BirdnetEnvSettings()
        assert Path(cfg.BIRDNET_MODEL_DIR) == custom_models
        assert Path(cfg.RECORDINGS_DIR) == custom_rec
        assert Path(cfg.WORKSPACE_DIR) == tmp_path / "birdnet"

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("model_registration")
    async def test_service_uses_data_root_model_dir_for_loading(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        model_files: SimpleNamespace,
        model_runtime: SimpleNamespace,
    ) -> None:
        """``BirdNETService._activate_model`` passes ``<data_root>/models/birdnet``."""
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path))
        svc = BirdNETService()
        svc.birdnet_config = BirdnetSettings()
        svc.station_config = StationSettings()

        expected_dir = tmp_path / "models" / "birdnet"
        assert svc.model_dir == expected_dir
        assert svc.recordings_dir == tmp_path / "recorder"
        assert svc.clips_dir == tmp_path / "birdnet" / "clips"

        await svc._activate_model(BIRDNET_PLUS_V3_0_12K.key)
        assert model_runtime.load_engine.call_args.args[1] == expected_dir
        assert model_runtime.read_label_table.call_args.args[1] == expected_dir

    def test_module_model_dir_is_always_a_path_and_patches_override_service(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``service.MODEL_DIR`` stays a ``Path`` for external probes while patches still win."""
        assert isinstance(birdnet_service.MODEL_DIR, Path)

        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path))
        svc = BirdNETService()
        assert svc._model_dir() == tmp_path / "models" / "birdnet"

        patched_dir = tmp_path / "patched-models"
        with patch.object(birdnet_service, "MODEL_DIR", patched_dir):
            assert svc._model_dir() == patched_dir
        assert svc._model_dir() == tmp_path / "models" / "birdnet"

        same_value_new_path = Path(str(birdnet_service.MODEL_DIR))
        with patch.object(birdnet_service, "MODEL_DIR", same_value_new_path):
            assert svc._model_dir() == same_value_new_path
        assert svc._model_dir() == tmp_path / "models" / "birdnet"
