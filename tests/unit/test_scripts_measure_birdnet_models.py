"""Unit tests for scripts/measure_birdnet_models.py and its probe: what needs no station."""

from __future__ import annotations

import csv
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import birdnet_model_probe
import measure_birdnet_models
import pytest
from birdnet_model_probe import window_starts
from measure_birdnet_models import (
    BOARDS,
    MODELS,
    PROBE_MEMORY,
    auto_choice,
    evaluate,
    limit_for,
    part2_active,
    pick,
    probe_command,
    recorder_cgroups,
)
from silvasonic.controller import birdnet_model
from silvasonic.core.schemas.birdnet_models import BY_QUALITY


@pytest.mark.unit
class TestTheSameRuleAsTheController:
    """The evaluation says what ``auto`` would do; it must match the Controller's native rule."""

    def test_models_best_first(self) -> None:
        assert list(MODELS) == [m.key for m in BY_QUALITY]

    def test_memory_class_constants_match_controller(self) -> None:
        assert (
            measure_birdnet_models.MEMORY_CLASS_THRESHOLD_MIB
            == birdnet_model.NATIVE_MEMORY_CLASS_THRESHOLD_MIB
        )
        assert (
            measure_birdnet_models.FOUR_GB_LIMIT_MIB == birdnet_model.NATIVE_BIRDNET_SMALL_LIMIT_MIB
        )
        assert (
            measure_birdnet_models.EIGHT_GB_LIMIT_MIB
            == birdnet_model.NATIVE_BIRDNET_LARGE_LIMIT_MIB
        )

    @pytest.mark.parametrize("board", sorted(BOARDS))
    @pytest.mark.parametrize("bats", [False, True])
    def test_with_todays_limits_it_chooses_what_the_controller_chooses(
        self, board: str, bats: bool
    ) -> None:
        limits: dict[str, int] = {m.key: m.limit_mib for m in BY_QUALITY}
        unit_limit = birdnet_model.native_unit_memory_limit_mib(BOARDS[board])
        controller = birdnet_model.choose("auto", limit_mib=unit_limit)
        expected = controller.model if controller.fits else None
        assert auto_choice(limits, BOARDS[board], bats=bats) == expected


@pytest.mark.unit
class TestTheLimit:
    """ADR-0020: 1.5 times the private peak, in 64 MiB steps."""

    @pytest.mark.parametrize(("peak", "limit"), [(180, 320), (479, 768), (700, 1088), (64, 128)])
    def test_limit(self, peak: float, limit: int) -> None:
        assert limit_for(peak) == limit

    def test_the_estimates_follow_the_same_rule(self) -> None:
        for model in BY_QUALITY:
            if not model.measured:
                assert limit_for(model.peak_mib) == model.limit_mib


@pytest.mark.unit
class TestTheProbeContainer:
    """Beside the Recorder: expendable, one CPU, no network, the station's image as it is."""

    def test_command(self, tmp_path: Path) -> None:
        command = probe_command(
            "birdnet-plus-3.0-10k-bnl", tmp_path / "a", tmp_path / "o", 54.3, 10.1
        )

        for flag in ("--pull=never", "--network=none", "--cpus=1", "--oom-score-adj=500"):
            assert flag in command
        assert f"--memory={PROBE_MEMORY}" in command
        assert f"--memory-swap={PROBE_MEMORY}" in command, "no swap on top"
        assert command[command.index("--entrypoint=nice") + 2 : command.index("python")] == [
            "-n", "19", "ionice", "-c", "3",
        ]  # fmt: skip

    @pytest.mark.parametrize(
        ("n", "starts"),
        [(96_000 * 3, [0, 96_000, 192_000]), (96_000 * 2 + 10, [0, 96_000, 96_010]), (50, [0])],
    )
    def test_windows_as_the_worker_takes_them(self, n: int, starts: list[int]) -> None:
        assert window_starts(n, 96_000) == starts


def _result(model: str, detections: list[tuple[str, float]], hwm: float) -> dict[str, Any]:
    return {
        "model": model,
        "audio_s": 3600.0,
        "analysis_s": 360.0,
        "vm_hwm_mib": hwm,
        "detections": [
            {"file": f"f{i}.wav", "offset_s": 0.0, "scientific_name": s,
             "common_name_de": "", "confidence": c}
            for i, (s, c) in enumerate(detections)
        ],
    }  # fmt: skip


def _cgroup(anon: Sequence[float]) -> dict[str, Any]:
    return {
        "oom_killed": False,
        "samples": [
            {"t": float(i), "current_mib": a, "peak_mib": a + 50, "anon_mib": a,
             "file_mib": 50.0, "cpu_usec": i * 900_000}
            for i, a in enumerate(anon)
        ],
        "recorder": {"lost_s": 0.0, "missing": 0, "nr_throttled": {"r": 3}},
    }  # fmt: skip


@pytest.mark.unit
class TestEvaluate:
    """The report a measurement ends with, from its result files."""

    @pytest.fixture
    def out(self, tmp_path: Path) -> Path:
        bnl = _result(
            "birdnet-plus-3.0-10k-bnl", [("Turdus merula", 0.9), ("Parus major", 0.6)], 479
        )
        twelve_k = _result(
            "birdnet-plus-3.0-12k",
            [("Turdus merula", 0.8), ("Nannus troglodytes", 0.7), ("Strix aluco", 0.3)],
            690,
        )
        files = {
            "birdnet-plus-3.0-10k-bnl": (bnl, [400, 479]),
            "birdnet-plus-3.0-12k": (twelve_k, [500, 680]),
        }
        for model, (result, anon) in files.items():
            (tmp_path / f"{model}.json").write_text(json.dumps(result))
            (tmp_path / f"{model}.cgroup.json").write_text(json.dumps(_cgroup(anon)))
        return tmp_path

    def test_report(self, out: Path) -> None:
        report = evaluate(out)

        assert (out / "report.md").read_text() == report
        assert (
            "| birdnet-plus-3.0-12k | 1.00 | 0.100 | 680 | 730 | 690 | 0.90 | 1088 | no" in report
        )
        assert (
            "| birdnet-plus-3.0-10k-bnl | 1.00 | 0.100 | 479 | 529 | 479 | 0.90 | 768 | no"
            in report
        )
        assert "- Pi 5, 8 GB, bat worker on: birdnet-plus-3.0-12k" in report
        assert "- Pi 5, 4 GB, bat worker off: birdnet-plus-3.0-10k-bnl" in report
        assert "- Pi 5, 4 GB, bat worker on: birdnet-plus-3.0-10k-bnl" in report
        assert (
            "only birdnet-plus-3.0-10k-bnl ['Parus major'], only 12K ['Nannus troglodytes']"
            in report
        )

    def test_listen_list_strong_detections_only(self, out: Path) -> None:
        evaluate(out)

        with (out / "listen.csv").open(encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        assert {(r["model"], r["scientific_name"]) for r in rows} == {
            ("birdnet-plus-3.0-10k-bnl", "Turdus merula"),
            ("birdnet-plus-3.0-10k-bnl", "Parus major"),
            ("birdnet-plus-3.0-12k", "Turdus merula"),
            ("birdnet-plus-3.0-12k", "Nannus troglodytes"),
        }


@pytest.mark.unit
def test_part2_reads_the_kernel_line(monkeypatch: pytest.MonkeyPatch) -> None:
    import measure_birdnet_models as script

    monkeypatch.setattr(script, "read", lambda _path: "console=tty1 mem=4G quiet\n")
    assert part2_active()
    monkeypatch.setattr(script, "read", lambda _path: "console=tty1 quiet\n")
    assert not part2_active()


@pytest.mark.unit
class TestNativeRecorderAndFlacSupport:
    """Ops probe scripts read FLAC (and legacy WAV) segments and watch native Recorder units."""

    def test_pick_selects_flac_and_wav_segments(self, tmp_path: Path) -> None:
        proc_dir = tmp_path / "workspace" / "recorder" / "mic-a" / "data" / "processed"
        proc_dir.mkdir(parents=True)
        flac = proc_dir / "2026-12-10T10-00-00Z_10s_aabbccdd_00000000.flac"
        wav = proc_dir / "2026-12-10T10-00-10Z_10s_aabbccdd_00000001.wav"
        note = proc_dir / "README.txt"
        flac.write_bytes(b"fLaC")
        wav.write_bytes(b"RIFF")
        note.write_text("ignore", encoding="utf-8")

        dest = tmp_path / "picked"
        since = measure_birdnet_models.parse_moment("2026-12-10T09:59:00Z")
        until = measure_birdnet_models.parse_moment("2026-12-10T10:05:00Z")
        rc = pick(tmp_path / "workspace", since, until, hours=1.0, dest=dest)

        assert rc == 0
        assert {p.name for p in dest.iterdir()} == {flac.name, wav.name}

    def test_pick_succeeds_on_flac_only_station(self, tmp_path: Path) -> None:
        proc_dir = tmp_path / "workspace" / "recorder" / "mic-a" / "data" / "processed"
        proc_dir.mkdir(parents=True)
        flac = proc_dir / "2026-12-10T10-00-00Z_10s_aabbccdd_00000000.flac"
        flac.write_bytes(b"fLaC")

        dest = tmp_path / "picked"
        since = measure_birdnet_models.parse_moment("2026-12-10T09:59:00Z")
        until = measure_birdnet_models.parse_moment("2026-12-10T10:05:00Z")
        rc = pick(tmp_path / "workspace", since, until, hours=1.0, dest=dest)

        assert rc == 0
        assert [p.name for p in dest.iterdir()] == [flac.name]

    def test_recorder_cgroups_reads_native_systemd_units(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        unit_rel = "system.slice/silvasonic-recorder@0869-0389-CAFE.service"
        cg_dir = tmp_path / unit_rel
        cg_dir.mkdir(parents=True)

        systemctl_out = (
            "Id=silvasonic-recorder@0869-0389-CAFE.service\n"
            "ActiveState=active\n"
            "MainPID=4242\n"
            f"ControlGroup=/{unit_rel}\n"
            "\n"
            "Id=silvasonic-recorder@0869-0389-DEAD.service\n"
            "ActiveState=inactive\n"
            "MainPID=0\n"
            "ControlGroup=\n"
        )
        commands: list[list[str]] = []

        def fake_run(cmd: list[str]) -> str:
            commands.append(cmd)
            return systemctl_out if cmd and cmd[0] == "systemctl" else ""

        monkeypatch.setattr(measure_birdnet_models, "run", fake_run)
        monkeypatch.setattr(measure_birdnet_models, "CGROUP_ROOT", tmp_path, raising=False)

        found = recorder_cgroups()

        assert commands and commands[0][0] == "systemctl"
        assert all(cmd[0] != "podman" for cmd in commands)
        assert found == {"silvasonic-recorder@0869-0389-CAFE.service": cg_dir}

    def test_probe_discovers_both_flac_and_wav_files(self, tmp_path: Path) -> None:
        sub = tmp_path / "sub"
        sub.mkdir()
        flac = tmp_path / "a.flac"
        wav = sub / "b.wav"
        other = tmp_path / "c.json"
        flac.write_bytes(b"fLaC")
        wav.write_bytes(b"RIFF")
        other.write_text("{}", encoding="utf-8")

        finder = getattr(birdnet_model_probe, "find_audio_files", None)
        assert finder is not None, "birdnet_model_probe.find_audio_files must exist"
        assert finder(tmp_path) == [flac, wav]
