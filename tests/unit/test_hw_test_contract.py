"""Unit tests for the hardware test contract (A2-F5 / R8).

An explicitly requested hardware test (``just test-hw`` / ``just test-hw-manual``)
must FAIL — never silently skip — when the native Rust ``silvasonic-recorder``
binary is missing, and ``flac -t`` MD5 verification must not silently disappear
when the ``flac`` CLI is absent.
"""

from __future__ import annotations

import ast
import importlib
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
import soundfile as sf

_ROOT = Path(__file__).resolve().parents[2]
_HW_RECORDING = _ROOT / "tests" / "system" / "test_hw_recording.py"
_MANUAL_HOTPLUG = _ROOT / "tests" / "system" / "test_zz_manual_hotplug.py"
_RUST_MAIN = _ROOT / "crates" / "silvasonic-recorder" / "src" / "main.rs"


def _rust_recorder_subcommands() -> set[str]:
    """Read supported subcommands from ``main.rs`` (and live ``--help`` when built)."""
    src = _RUST_MAIN.read_text(encoding="utf-8")
    # Match `"subcmd" => cmd_...` arms in main().
    subcommands = set(re.findall(r'"([a-z][a-z0-9-]+)"\s*=>\s*cmd_', src))
    assert subcommands, "Failed to parse subcommands from crates/silvasonic-recorder/src/main.rs"
    for candidate in (
        _ROOT / "target" / "debug" / "silvasonic-recorder",
        _ROOT / "target" / "release" / "silvasonic-recorder",
    ):
        if candidate.is_file():
            proc = subprocess.run(
                [str(candidate), "--help"], capture_output=True, text=True, check=False, timeout=5
            )
            assert proc.returncode == 0, proc.stderr
            for sub in subcommands:
                assert sub in proc.stdout, f"Subcommand {sub!r} missing from --help"
            break
    return subcommands


def _skip_reasons(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> list[str]:
    """Return reason strings from ``@pytest.mark.skip(...)`` decorators on *node*."""
    reasons: list[str] = []
    for dec in node.decorator_list:
        if not isinstance(dec, ast.Call):
            continue
        func = dec.func
        if isinstance(func, ast.Attribute) and func.attr == "skip":
            for kw in dec.keywords:
                if (
                    kw.arg == "reason"
                    and isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                ):
                    reasons.append(kw.value.value)
            if (
                dec.args
                and isinstance(dec.args[0], ast.Constant)
                and isinstance(dec.args[0].value, str)
            ):
                reasons.append(dec.args[0].value)
    return reasons


def _recorder_bin_invocations(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[list[str | None]]:
    """Return argv lists passed to ``subprocess.run/Popen([str(recorder_bin), ...])``."""
    invocations: list[list[str | None]] = []
    for sub in ast.walk(fn):
        if not isinstance(sub, ast.Call):
            continue
        if not (
            isinstance(sub.func, ast.Attribute)
            and sub.func.attr in ("run", "Popen")
            and sub.args
            and isinstance(sub.args[0], ast.List)
        ):
            continue
        elts = sub.args[0].elts
        if not elts:
            continue
        first_src = ast.unparse(elts[0])
        if "recorder_bin" not in first_src:
            continue
        argv: list[str | None] = []
        for elt in elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                argv.append(elt.value)
            else:
                argv.append(None)
        invocations.append(argv)
    return invocations


def _import_system_module(name: str) -> Any:
    root_str = str(_ROOT)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    return importlib.import_module(f"tests.system.{name}")


@pytest.mark.unit
class TestHardwareTestContract:
    """Verify hardware tests fail loudly on missing recorder binary or ``flac`` CLI."""

    def test_missing_rust_binary_fails_instead_of_skipping_in_hw_recording(
        self, tmp_path: Path
    ) -> None:
        mod = _import_system_module("test_hw_recording")
        dummy_device = MagicMock(alsa_device="hw:99,0")

        with (
            patch("tests.system._hw_helpers.find_recorder_binary", return_value=None),
            patch.object(mod, "find_recorder_binary", return_value=None, create=True),
        ):
            for fn in (
                lambda: mod.TestDeviceValidation().test_rust_recorder_opens_device(
                    dummy_device, tmp_path
                ),
                lambda: mod.TestRealAudioCapture().test_rust_pipeline_captures_valid_audio(
                    dummy_device, tmp_path
                ),
            ):
                try:
                    with pytest.raises(pytest.fail.Exception):
                        fn()
                except pytest.skip.Exception as exc:
                    raise AssertionError(
                        f"Hardware test skipped instead of failing: {exc}"
                    ) from None

    def test_missing_rust_binary_fails_instead_of_skipping_in_manual_hotplug(
        self, tmp_path: Path
    ) -> None:
        mod = _import_system_module("test_zz_manual_hotplug")
        dummy_mic = MagicMock(sample_rate_hz=48_000, channels=1, capture_channels=1)

        with (
            patch("tests.system._hw_helpers.find_recorder_binary", return_value=None),
            patch.object(mod, "find_recorder_binary", return_value=None, create=True),
            patch.object(mod, "PRIMARY_MIC", dummy_mic),
        ):
            try:
                with pytest.raises(pytest.fail.Exception):
                    mod.TestRecorderLiveHotPlug().test_rust_recorder_recovers_across_usb_unplug_and_replug(
                        tmp_path
                    )
            except pytest.skip.Exception as exc:
                raise AssertionError(
                    f"Manual hotplug test skipped instead of failing: {exc}"
                ) from None

    def test_flac_integrity_check_fails_when_flac_cli_missing(self, tmp_path: Path) -> None:
        mod = _import_system_module("test_hw_recording")
        flac_path = tmp_path / "sample.flac"
        sf.write(str(flac_path), np.zeros(4800, dtype=np.int16), 48_000, format="FLAC")

        with (
            patch("shutil.which", return_value=None),
            pytest.raises(pytest.fail.Exception),
        ):
            mod._inspect_audio_segment(flac_path)

        # Manual hot-plug test must not make `flac -t` conditional on `shutil.which("flac")`.
        hotplug_src = _MANUAL_HOTPLUG.read_text(encoding="utf-8")
        assert 'if shutil.which("flac"):' not in hotplug_src

    def test_pipeline_capture_docstring_matches_assertion(self) -> None:
        src = _HW_RECORDING.read_text(encoding="utf-8")
        assert "Exact 1 raw and 1 processed" not in src

    def test_unskipped_hw_tests_use_valid_rust_recorder_subcommands(self) -> None:
        """Unskipped hardware tests calling ``silvasonic-recorder`` use a valid subcommand."""
        valid = _rust_recorder_subcommands()
        offenders: list[str] = []
        for path in (_HW_RECORDING, _MANUAL_HOTPLUG):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in tree.body:
                if isinstance(node, ast.ClassDef):
                    cls_reasons = _skip_reasons(node)
                    members = [
                        (f"{path.name}::{node.name}::{m.name}", m, cls_reasons)
                        for m in node.body
                        if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and m.name.startswith("test_")
                    ]
                elif isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef)
                ) and node.name.startswith("test_"):
                    members = [(f"{path.name}::{node.name}", node, [])]
                else:
                    continue
                for label, fn, cls_reasons in members:
                    invocations = _recorder_bin_invocations(fn)
                    if not invocations:
                        continue
                    all_reasons = cls_reasons + _skip_reasons(fn)
                    if any("rc2" in r for r in all_reasons):
                        continue
                    for argv in invocations:
                        subcmd = argv[1] if len(argv) > 1 else None
                        if subcmd not in valid:
                            offenders.append(f"{label} passes invalid subcommand {subcmd!r}")
        assert not offenders, (
            "Unskipped hardware tests call retired silvasonic-recorder CLI:\n"
            + "\n".join(offenders)
        )

    def test_legacy_hardware_tests_removed_and_rust_tests_revived(self) -> None:
        """Only native Rust hardware tests remain, and all four rc1-skipped tests are active."""
        hw_mod = _import_system_module("test_hw_recording")
        hotplug_mod = _import_system_module("test_zz_manual_hotplug")
        seg_mod = _import_system_module("test_recorder_segment_integrity")

        device_val_tests = {
            name for name in dir(hw_mod.TestDeviceValidation) if name.startswith("test_")
        }
        assert device_val_tests == {"test_alsa_device_queryable", "test_rust_recorder_opens_device"}

        capture_tests = {
            name for name in dir(hw_mod.TestRealAudioCapture) if name.startswith("test_")
        }
        assert capture_tests == {"test_rust_pipeline_captures_valid_audio"}

        for fn in (
            hw_mod.TestDeviceValidation.test_rust_recorder_opens_device,
            hw_mod.TestRealAudioCapture.test_rust_pipeline_captures_valid_audio,
            hotplug_mod.TestRecorderLiveHotPlug.test_rust_recorder_recovers_across_usb_unplug_and_replug,
            seg_mod.TestRecorderSegmentIntegrity.test_segments_are_gapless_exact_and_finalised,
        ):
            marks = getattr(fn, "pytestmark", [])
            assert not any(m.name == "skip" for m in marks), (
                f"{fn.__qualname__} must not be unconditionally skipped after rc2"
            )

        mod_marks = getattr(seg_mod, "pytestmark", [])
        assert not any(m.name == "skip" for m in mod_marks), (
            "test_recorder_segment_integrity.py module must not be unconditionally skipped"
        )
