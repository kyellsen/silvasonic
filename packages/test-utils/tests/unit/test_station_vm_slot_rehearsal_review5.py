"""Red-first unit tests reproducing Review 1 (post-b54e721c) findings H1, M2, M3, L3, L4.

Never edited in the fix commit (rule 1 / L2).
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import deque
from pathlib import Path

import pytest
from silvasonic.test_utils.station_vm import F4Measurement

_REPO_ROOT = Path(__file__).resolve().parents[4]
_FAULTS_TEST = _REPO_ROOT / "tests" / "vm" / "test_slot_rehearsal_faults.py"
_VM_CONFTEST = _REPO_ROOT / "tests" / "vm" / "conftest.py"
_PERSISTENCE_TSV = _REPO_ROOT / "deploy" / "image" / "persistence.tsv"
_GUARD_UNIT = (
    _REPO_ROOT / "deploy" / "slot" / "etc" / "systemd" / "system" / "silvasonic-slot-guard.service"
)

if str(_REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
import build_image as build_image_mod  # noqa: E402
import test as test_runner  # noqa: E402


def _get_func_node(path: Path, func_name: str) -> ast.FunctionDef:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            return node
    raise AssertionError(f"{func_name} not found in {path}")


def _parse_unit_directives(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";", "[")) or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip()
        if not val:
            out[key] = []
        else:
            out.setdefault(key, []).extend(val.split())
    return out


def _systemd_mount_unit(path_str: str) -> str:
    cleaned = path_str.strip("/")
    if not cleaned:
        return "-.mount"
    return cleaned.replace("-", "\\x2d").replace("/", "-") + ".mount"


def _has_after_path(after_graph: dict[str, set[str]], src: str, target: str) -> bool:
    seen: set[str] = {src}
    queue: deque[str] = deque([src])
    while queue:
        cur = queue.popleft()
        if cur == target:
            return True
        for nxt in after_graph.get(cur, ()):
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return False


@pytest.mark.unit
class TestPostB54e721cReviewFindings:
    """Reproduces H1, M2, M3, L3, and L4 red-first without later edits."""

    def test_h1_case10_ctrl3_ordering_proof_and_no_guard_before_data_assertion(
        self, tmp_path: Path
    ) -> None:
        """H1: stripping x-systemd.before= frees local-fs.target, NOT silvasonic-slot-guard."""
        entries = build_image_mod.load_persistence_table(_PERSISTENCE_TSV)
        raw_fstab = build_image_mod.render_fstab(entries)
        stripped_lines: list[str] = []
        for line in raw_fstab.splitlines():
            cols = line.split()
            if len(cols) >= 4 and not line.lstrip().startswith("#"):
                opts = [o for o in cols[3].split(",") if o != "x-systemd.before=local-fs.target"]
                cols[3] = ",".join(opts)
                stripped_lines.append(" ".join(cols))
            else:
                stripped_lines.append(line)

        fstab_file = tmp_path / "fstab"
        fstab_file.write_text("\n".join(stripped_lines) + "\n", encoding="utf-8")

        gen_bin = Path("/usr/lib/systemd/system-generators/systemd-fstab-generator")
        after_graph: dict[str, set[str]] = {}

        def _add_after(unit: str, dep: str) -> None:
            after_graph.setdefault(unit, set()).add(dep)

        def _ingest_unit(unit_name: str, text: str) -> None:
            dirs = _parse_unit_directives(text)
            for dep in dirs.get("After", ()):
                _add_after(unit_name, dep)
            for nxt in dirs.get("Before", ()):
                _add_after(nxt, unit_name)
            for mnt_path in dirs.get("RequiresMountsFor", ()):
                _add_after(unit_name, _systemd_mount_unit(mnt_path))
                if mnt_path.startswith("/var/lib/") or mnt_path == "/data":
                    _add_after(_systemd_mount_unit(mnt_path), "data.mount")

        if gen_bin.is_file():
            out_normal = tmp_path / "gen-normal"
            out_early = tmp_path / "gen-early"
            out_late = tmp_path / "gen-late"
            for d in (out_normal, out_early, out_late):
                d.mkdir()
            env = {**os.environ, "SYSTEMD_FSTAB": str(fstab_file)}
            subprocess.run(
                [str(gen_bin), str(out_normal), str(out_early), str(out_late)],
                env=env,
                check=True,
            )
            for unit_file in out_normal.glob("*.mount"):
                _ingest_unit(unit_file.name, unit_file.read_text(encoding="utf-8"))
        else:
            for entry in entries:
                if entry.kind == "bind":
                    _add_after(_systemd_mount_unit(entry.target_path), "data.mount")

        # Ingest image drop-ins (persistence.tsv) and stock sysinit units + slot guard.
        for rel_dropin, content in build_image_mod.render_mount_dropins(entries).items():
            # e.g. etc/systemd/system/<unit>.d/10-silvasonic-mounts.conf
            unit_dir = Path(rel_dropin).parent.name
            if unit_dir.endswith(".d"):
                _ingest_unit(unit_dir[:-2], content)

        guard_text = _GUARD_UNIT.read_text(encoding="utf-8")
        _ingest_unit("silvasonic-slot-guard.service", guard_text)
        # DefaultDependencies=yes (not set to no) orders guard After=sysinit.target.
        if "DefaultDependencies=no" not in guard_text:
            _add_after("silvasonic-slot-guard.service", "sysinit.target")

        stock_dir = Path("/usr/lib/systemd/system")
        for stock_unit in (
            "sysinit.target",
            "systemd-timesyncd.service",
            "systemd-tmpfiles-setup.service",
            "systemd-journal-flush.service",
        ):
            p = stock_dir / stock_unit
            if p.is_file():
                _ingest_unit(stock_unit, p.read_text(encoding="utf-8"))
        # Ensure stock ordering edges even if a unit isn't installed on a minimal host.
        _add_after("sysinit.target", "systemd-timesyncd.service")
        _add_after("sysinit.target", "systemd-tmpfiles-setup.service")
        _add_after("systemd-tmpfiles-setup.service", "systemd-journal-flush.service")

        assert not _has_after_path(after_graph, "local-fs.target", "data.mount"), (
            "local-fs.target must have NO path to data.mount once x-systemd.before= is stripped"
        )
        assert _has_after_path(after_graph, "silvasonic-slot-guard.service", "data.mount"), (
            "guard remains transitively ordered after data.mount via sysinit.target"
        )

        # Control 3 in test_slot_rehearsal_faults.py must assert lfs_ready_us < data_ready_us
        # and MUST NOT assert guard_start_us < data_ready_us!
        fn = _get_func_node(
            _FAULTS_TEST, "test_case_10b_never_ending_check_no_mount_and_four_controls"
        )
        fn_src = ast.unparse(fn)
        assert "lfs_ready_us < data_ready_us" in fn_src
        assert "guard_start_us < data_ready_us" not in fn_src, (
            "H1: guard_start_us < data_ready_us cannot pass because sysinit.target waits on "
            "timesyncd/journal-flush binds"
        )

    def test_m2_f4_json_helper_and_stage_cmd_prints_passing_markers_under_xdist(
        self, tmp_path: Path
    ) -> None:
        """M2: F4 writes JSON like Case 11, and stage pytest flags show pass markers under -n 2."""
        from silvasonic.test_utils.station_vm import write_f4_measurement_json

        m = F4Measurement(
            slow_data_delay_s=60.0,
            data_mount_ready_s=62.5,
            local_fs_ready_s=62.6,
            confirm_start_s=63.0,
            fallback_monotonic_s=183.2,
            host_elapsed_s=185.4,
        )
        out_file = write_f4_measurement_json(m, tmp_path / "f4.json")
        doc = json.loads(out_file.read_text(encoding="utf-8"))
        assert doc["fallback_monotonic_s"] == pytest.approx(183.2)
        assert doc["confirm_start_lag_s"] == pytest.approx(0.4)
        assert doc["slow_data_delay_s"] == pytest.approx(60.0)

        fn_10a = _get_func_node(
            _FAULTS_TEST, "test_case_10a_late_mount_fstab_order_and_f4_measurement"
        )
        src_10a = ast.unparse(fn_10a)
        assert "write_f4_measurement_json" in src_10a
        assert "SILVASONIC_VM_F4_OUT" in src_10a

        # Verify cmd_vm_slots_faults() carries -rP and actually surfaces stdout under -n 2!
        cmd = test_runner.cmd_vm_slots_faults()
        assert "-rP" in cmd, f"cmd_vm_slots_faults must include -rP to show passing prints: {cmd}"

        dummy = tmp_path / "test_dummy_m2.py"
        dummy.write_text(
            "import pytest\n"
            "@pytest.mark.unit\n"
            "def test_emit_f4():\n"
            "    print('F4_MEASUREMENT: {\"fallback_monotonic_s\": 183.2}')\n"
            "@pytest.mark.unit\n"
            "def test_emit_c11():\n"
            "    print('CASE11_SUMMARY: median_boot=4.100s max_boot=4.500s')\n",
            encoding="utf-8",
        )
        pytest_bin = Path(sys.executable).parent / "pytest"
        proc = subprocess.run(
            [
                str(pytest_bin),
                str(dummy),
                "-m",
                "unit",
                "-n",
                "2",
                "-p",
                "no:cov",
                "-p",
                "no:cacheprovider",
                "--basetemp",
                str(tmp_path / "bt"),
                "-rP",
                "-v",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "F4_MEASUREMENT:" in proc.stdout, proc.stdout
        assert "CASE11_SUMMARY:" in proc.stdout, proc.stdout

    def test_m3_xdist_4workers_places_06a_06c_06b_10b_on_four_different_workers(
        self, tmp_path: Path
    ) -> None:
        """M3: real pytest -n 4 run with conftest hook puts 06a, 06c, 06b, 10b on 4 workers."""
        # Extract _SLOT_FAULTS_LPT_ORDER / pytest_collection_modifyitems from real conftest.py
        # into a minimal isolated test directory so real xdist runs without VM fixtures.
        conftest_src = _VM_CONFTEST.read_text(encoding="utf-8")
        tree = ast.parse(conftest_src)
        keep_stmts = [
            "from __future__ import annotations",
            "from pathlib import Path",
            "import pytest",
        ]
        for node in tree.body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.target.id.startswith("_SLOT_FAULTS_"):
                    keep_stmts.append(ast.get_source_segment(conftest_src, node) or "")
            elif isinstance(node, ast.Assign):
                if any(
                    isinstance(t, ast.Name) and t.id.startswith("_SLOT_FAULTS_")
                    for t in node.targets
                ):
                    keep_stmts.append(ast.get_source_segment(conftest_src, node) or "")
            elif isinstance(node, ast.FunctionDef) and node.name == "pytest_collection_modifyitems":
                keep_stmts.append(ast.get_source_segment(conftest_src, node) or "")

        run_dir = tmp_path / "xdist_sched"
        run_dir.mkdir()
        (run_dir / "conftest.py").write_text("\n\n".join(keep_stmts) + "\n", encoding="utf-8")

        faults_tree = ast.parse(_FAULTS_TEST.read_text(encoding="utf-8"))
        test_names = [
            node.name
            for node in faults_tree.body
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
        ]
        assert len(test_names) == 19
        out_dir = run_dir / "workers"
        out_dir.mkdir()
        lines = [
            "import os, time",
            "from pathlib import Path",
            "import pytest",
            f"OUT = Path({str(out_dir)!r})",
        ]
        for name in test_names:
            lines.append(
                f"@pytest.mark.unit\n"
                f"def {name}():\n"
                f"    (OUT / {name!r}).write_text(os.environ.get('PYTEST_XDIST_WORKER', 'main'))\n"
                f"    time.sleep(0.05)\n"
            )
        (run_dir / "test_slot_rehearsal_faults.py").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )

        pytest_bin = Path(sys.executable).parent / "pytest"
        subprocess.run(
            [
                str(pytest_bin),
                str(run_dir / "test_slot_rehearsal_faults.py"),
                "-m",
                "unit",
                "-n",
                "4",
                "-p",
                "no:cov",
                "-p",
                "no:cacheprovider",
                "--basetemp",
                str(tmp_path / "bt-m3"),
                "-q",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        worker_by_test = {
            name: (out_dir / name).read_text(encoding="utf-8").strip() for name in test_names
        }
        top4 = [
            "test_case_06a_kernel_root_panic_migration_power_hang_and_watchdog_control",
            "test_case_06c_real_600s_deadline_timer",
            "test_case_06b_silent_recorder_and_timer_controls",
            "test_case_10b_never_ending_check_no_mount_and_four_controls",
        ]
        assigned = {name: worker_by_test[name] for name in top4}
        assert len(set(assigned.values())) == 4, (
            f"M3: longest 4 cases must run on 4 distinct workers, got {assigned}"
        )

    def test_l3_04a_control_asserts_0xa5_tail_pattern_before_and_after_cut(self) -> None:
        """L3: 04a control checks 0xA5 tail corruption pattern is False before and True after."""
        fn = _get_func_node(_FAULTS_TEST, "test_case_04a_power_cut_step2_and_control")
        src = ast.unparse(fn)
        assert "tail_corrupted" in src, "L3: 04a verify_py must inspect the 64 KiB 0xA5 tail"
        assert re.search(r"\['tail_corrupted'\]\s+is\s+False", src), src
        assert re.search(r"\['tail_corrupted'\]\s+is\s+True", src), src

    def test_l4_verify_slot_manifest_models_rejects_empty_models_list(self, tmp_path: Path) -> None:
        """L4: manifest model verifier must return False when models list is empty."""
        from silvasonic.test_utils.station_vm import render_verify_slot_models_script

        models_dir = tmp_path / "models"
        models_dir.mkdir()
        model_file = models_dir / "birdnet" / "m.onnx"
        model_file.parent.mkdir()
        payload = b"dummy-model-bytes"
        model_file.write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()

        empty_mf = tmp_path / "empty.json"
        empty_mf.write_text(json.dumps({"models": []}), encoding="utf-8")
        good_mf = tmp_path / "good.json"
        good_mf.write_text(
            json.dumps({"models": [{"id": "m", "path": "birdnet/m.onnx", "sha256": digest}]}),
            encoding="utf-8",
        )
        bad_mf = tmp_path / "bad.json"
        bad_mf.write_text(
            json.dumps({"models": [{"id": "m", "path": "birdnet/m.onnx", "sha256": "0" * 64}]}),
            encoding="utf-8",
        )

        def _run(mf: Path) -> bool:
            py = render_verify_slot_models_script(
                manifest_path=str(mf), models_root=str(models_dir)
            )
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", py],
                capture_output=True,
                text=True,
                check=True,
            )
            return bool(json.loads(proc.stdout.strip())["ok"])

        assert _run(empty_mf) is False, "empty models list must fail verification"
        assert _run(bad_mf) is False, "digest mismatch must fail verification"
        assert _run(good_mf) is True, "matching non-empty models list must pass"

        fn_mod = _get_func_node(_FAULTS_TEST, "_verify_slot_manifest_models")
        assert "render_verify_slot_models_script" in ast.unparse(fn_mod)
