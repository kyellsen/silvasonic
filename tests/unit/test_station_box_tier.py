"""Unit tests for the ``box`` test tier wiring (R6).

Verifies:
- pytest marker ``box`` and path-scoped ``[tool.tiers.paths].box`` in ``pyproject.toml``;
- ``scripts/tiers.py`` selects ``box`` strictly for ``deploy/native/**``,
  ``scripts/build_release.py``, ``scripts/build_venv.py``, migrations, and the box itself;
- ``scripts/tier_scan.py`` accepts ``@pytest.mark.box`` in ``tests/box/`` only;
- ``scripts/test.py`` exposes ``cmd_box``, ``run_box``, and ``SUITES['box']``;
- ``justfile`` defines ``test-box``;
- ``.github/workflows/station-box.yml`` has pinned actions, exact triggers and paths,
  minimal permissions, and matching Debian 13 digests;
- ``docs/development/testing.md`` documents the ``box`` tier and keeps container ``system``.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import test as test_runner
import tier_scan
import tiers
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _ROOT / ".github" / "workflows" / "station-box.yml"
_STAGE2_WORKFLOW = _ROOT / ".github" / "workflows" / "stage2-bundle.yml"
_CI_WORKFLOW = _ROOT / ".github" / "workflows" / "ci.yml"
_TESTING_DOC = _ROOT / "docs" / "development" / "testing.md"
_SHA_PIN_RE = re.compile(r"^[^@]+@[0-9a-f]{40}$")


def _load_yaml(path: Path) -> dict[Any, Any]:
    doc: dict[Any, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return doc


def _triggers(doc: dict[Any, Any]) -> dict[str, Any]:
    raw: dict[str, Any] = doc["on"] if "on" in doc else doc[True]
    return raw


@pytest.mark.unit
class TestBoxTierWiring:
    """R6: marker, path table, tier_scan, test runner, and justfile recipe."""

    def test_pyproject_declares_box_marker_and_path_table(self) -> None:
        raw = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        markers = raw["tool"]["pytest"]["ini_options"]["markers"]
        assert any(m.startswith("box:") for m in markers), "missing pytest marker 'box'"

        cfg = tiers.load_tiers_config(_ROOT)
        assert "box" in cfg.paths
        assert "box" in tiers.PATH_SCOPED_TIERS
        assert "box" not in cfg.all_tiers

    @pytest.mark.parametrize(
        "path",
        [
            "deploy/native/install.py",
            "deploy/native/accept_station.py",
            "deploy/native/stage2/systemd/silvasonic-api.service",
            "scripts/build_release.py",
            "scripts/build_venv.py",
            "packages/core/src/silvasonic/core/database/migrations/0007_recording_time_quality.sql",
            "tests/box/test_station_box.py",
            "tests/box/conftest.py",
            "packages/test-utils/src/silvasonic/test_utils/station_box/box.py",
            ".github/workflows/station-box.yml",
        ],
    )
    def test_box_selected_for_required_paths(self, path: str) -> None:
        cfg = tiers.load_tiers_config(_ROOT)
        sel = tiers.select_tiers_for_paths([path], cfg)
        assert "box" in sel.tiers, f"{path} did not select 'box': {sorted(sel.tiers)}"
        # Changing deploy/native/** or build scripts must still run standard CI tiers.
        assert cfg.all_tiers <= sel.tiers

    @pytest.mark.parametrize(
        "path",
        [
            "README.md",
            "docs/development/testing.md",
            "docs/api/openapi.yaml",
            "web/src/App.svelte",
            "services/api/src/silvasonic/api/app.py",
            "crates/silvasonic-recorder/src/main.rs",
            "justfile",
            "scripts/check.py",
            "tests/unit/test_scripts_tiers.py",
            "tests/system/test_controller_lifecycle.py",
        ],
    )
    def test_box_not_selected_for_unrelated_paths(self, path: str) -> None:
        cfg = tiers.load_tiers_config(_ROOT)
        sel = tiers.select_tiers_for_paths([path], cfg)
        assert "box" not in sel.tiers, f"{path} unexpectedly selected 'box': {sorted(sel.tiers)}"

    def test_tier_scan_supports_box_in_tests_box_only(self, tmp_path: Path) -> None:
        assert "box" in tier_scan.TEST_TIERS
        assert tier_scan.ROOT_TIER_DIRECTORIES.get("tests/box/") == frozenset({"box"})

        (tmp_path / "pyproject.toml").write_text(
            '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8"
        )
        ok_test = tmp_path / "tests" / "box" / "test_ok.py"
        ok_test.parent.mkdir(parents=True)
        ok_test.write_text(
            "import pytest\n\n@pytest.mark.box\ndef test_a() -> None:\n    pass\n",
            encoding="utf-8",
        )
        assert tier_scan.scan(tmp_path) == 0

        # Misplaced box test under tests/unit/ must fail tier_scan.
        bad_test = tmp_path / "tests" / "unit" / "test_bad.py"
        bad_test.parent.mkdir(parents=True)
        bad_test.write_text(
            "import pytest\n\n@pytest.mark.box\ndef test_b() -> None:\n    pass\n",
            encoding="utf-8",
        )
        assert tier_scan.scan(tmp_path) == 1

    def test_scripts_test_and_justfile_expose_box_suite(self) -> None:
        assert "box" in test_runner.SUITES
        cmd = test_runner.cmd_box()
        assert "tests/box" in cmd
        assert cmd[cmd.index("-m") + 1] == "box"
        assert "-p" in cmd and cmd[cmd.index("-p") + 1] == "no:cov"

        justfile = (_ROOT / "justfile").read_text(encoding="utf-8")
        assert "test-box:" in justfile
        assert "scripts/test.py box" in justfile

    def test_tests_box_suite_parses_and_marks_all_tests_box(self) -> None:
        box_dir = _ROOT / "tests" / "box"
        assert box_dir.is_dir()
        test_files = sorted(box_dir.glob("test_*.py"))
        assert test_files, "tests/box/ must contain test_*.py files"
        for tf in test_files:
            source = tf.read_text(encoding="utf-8")
            ast.parse(source, filename=str(tf))
            found = tier_scan.test_tiers_of(source, tf.relative_to(_ROOT).as_posix())
            assert found, f"{tf} defines no tests"
            for _line, name, marks in found:
                assert marks == {"box"}, f"{tf}::{name} has marks {marks}"

    def test_r5_xfail_tests_are_strict_narrow_and_cover_f11(self) -> None:
        """M1 / ADR-0056 P3 R8: any xfail is strict/narrow; F11 is now a passing empty-root test."""
        test_file = _ROOT / "tests" / "box" / "test_station_box.py"
        tree = ast.parse(test_file.read_text(encoding="utf-8"), filename=str(test_file))

        all_funcs: dict[str, ast.FunctionDef] = {}
        xfail_funcs: dict[str, tuple[ast.FunctionDef, ast.Call]] = {}
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef) or not node.name.startswith("test_"):
                continue
            all_funcs[node.name] = node
            for dec in node.decorator_list:
                if (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Attribute)
                    and dec.func.attr == "xfail"
                ):
                    xfail_funcs[node.name] = (node, dec)

        for name, (_fn, dec) in xfail_funcs.items():
            kw = {k.arg: k.value for k in dec.keywords if k.arg is not None}
            strict_node = kw.get("strict")
            assert isinstance(strict_node, ast.Constant) and strict_node.value is True, name
            raises_node = kw.get("raises")
            assert isinstance(raises_node, ast.Name) and raises_node.id == "AssertionError", (
                f"{name}: xfail must specify raises=AssertionError so harness errors fail loudly"
            )

        # ADR-0056 P3 R8: F11 turned into a passing empty-root test without
        # prepare_empty_station_root or init_station_env.
        f11_names = [n for n in all_funcs if "f11" in n]
        assert len(f11_names) == 1, f11_names
        assert f11_names[0] not in xfail_funcs, "F11 must pass without xfail after ADR-0056 P3"
        f11_src = ast.unparse(all_funcs[f11_names[0]])
        assert "prepare_empty_station_root" not in f11_src
        assert "init_station_env" not in f11_src

    def test_box_tier_fails_loudly_without_podman_instead_of_skipping(self, tmp_path: Path) -> None:
        """M2: running the box tier without Podman must fail, never silently skip with exit 0."""
        empty_bin = tmp_path / "empty-bin"
        empty_bin.mkdir()
        env = {
            **os.environ,
            "PATH": str(empty_bin),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "tests/box/test_station_box.py",
                "-k",
                "test_case_a_fresh_install_units_acceptance_and_recorder_honesty",
                "-m",
                "box",
                "-p",
                "no:cacheprovider",
                "-p",
                "no:cov",
                f"--basetemp={tmp_path / 'pt'}",
                "-q",
            ],
            cwd=_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0, (
            f"box tier silently exited 0 without Podman:\n{proc.stdout}\n{proc.stderr}"
        )
        assert "skipped" not in proc.stdout.lower()

    def test_e1_asserts_staging_remnant_and_uses_reap_process(self) -> None:
        """L2 & L3: e1 verifies .staging- remnant after kill and uses reap_process in finally."""
        test_file = _ROOT / "tests" / "box" / "test_station_box.py"
        src = test_file.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(test_file))
        e1_fn = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "test_case_e1_hard_kill_during_unpack_and_restart"
        )
        e1_src = ast.unparse(e1_fn)
        assert ".staging-" in e1_src
        assert "reap_process" in e1_src
        assert "proc.wait(timeout=" not in src

    def test_box_cli_does_not_run_setup_and_prepares_before_pytest(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """D3 & D5: `test.py box` skips ensure_initialized and prepares image+bundle first."""
        events: list[str] = []

        def fake_prepare() -> tuple[int, dict[str, str]]:
            events.append("prepare")
            return 0, {
                "SILVASONIC_BOX_IMAGE": "localhost/silvasonic-box:abc-amd64",
                "SILVASONIC_BOX_BUNDLE": "/tmp/fake-bundle.tar.zst",
                "SILVASONIC_BOX_DERIVED_MANIFEST": "/tmp/fake-derived-manifest.json",
            }

        def fake_pytest(
            marker: str, cmd: list[str], *, extra_env: dict[str, str] | None = None
        ) -> int:
            events.append(f"pytest:{marker}")
            assert extra_env is not None
            assert extra_env["SILVASONIC_BOX_IMAGE"] == "localhost/silvasonic-box:abc-amd64"
            assert extra_env["SILVASONIC_BOX_BUNDLE"] == "/tmp/fake-bundle.tar.zst"
            assert extra_env["SILVASONIC_BOX_DERIVED_MANIFEST"] == "/tmp/fake-derived-manifest.json"
            return 0

        monkeypatch.setattr(test_runner.sys, "argv", ["scripts/test.py", "box"])
        with (
            patch.object(test_runner, "ensure_initialized") as mock_init,
            patch.object(test_runner, "configure_podman_env"),
            patch.object(test_runner, "_prepare_box", side_effect=fake_prepare),
            patch.object(test_runner, "_pytest", side_effect=fake_pytest),
            pytest.raises(SystemExit) as ended,
        ):
            test_runner.main()

        assert ended.value.code == 0
        mock_init.assert_not_called()
        assert events == ["prepare", "pytest:Box"]

    def test_prepare_box_exports_image_bundle_and_derived_manifest(self) -> None:
        """M1 & D3: _prepare_box forwards derived_manifest from prepare CLI JSON."""
        import json as _json

        fake_out = _json.dumps(
            {
                "arch": "amd64",
                "box_image": "localhost/silvasonic-box:abc-amd64",
                "bundle_path": "/work/.tmp/box-bundles/k-amd64/b.tar.zst",
                "derived_manifest": "/work/.tmp/box-derived/d/derived-manifest.json",
            }
        )
        with patch.object(test_runner, "configure_podman_env"):
            rc, env_vars = test_runner._prepare_box(
                cmd=[sys.executable, "-c", f"print({fake_out!r})"]
            )
        assert rc == 0
        assert env_vars == {
            "SILVASONIC_BOX_IMAGE": "localhost/silvasonic-box:abc-amd64",
            "SILVASONIC_BOX_BUNDLE": "/work/.tmp/box-bundles/k-amd64/b.tar.zst",
            "SILVASONIC_BOX_DERIVED_MANIFEST": "/work/.tmp/box-derived/d/derived-manifest.json",
        }

    def test_prepare_box_enforces_timeout_and_fails_cleanly(self, tmp_path: Path) -> None:
        """L3: _prepare_box bounds its wait and kills its process group so locks are released."""
        import fcntl

        lock_file = tmp_path / "grandchild.lock"
        ready_file = tmp_path / "grandchild.ready"
        grandchild_code = (
            "import fcntl, time\n"
            f"fh = open({str(lock_file)!r}, 'w')\n"
            "fcntl.flock(fh.fileno(), fcntl.LOCK_EX)\n"
            f"open({str(ready_file)!r}, 'w').write('locked')\n"
            "time.sleep(60)\n"
        )
        sleeper = (
            "import subprocess, sys, time\n"
            f"subprocess.Popen([sys.executable, '-c', {grandchild_code!r}])\n"
            "time.sleep(60)\n"
        )
        with patch.object(test_runner, "configure_podman_env"):
            rc, env_vars = test_runner._prepare_box(
                timeout_s=0.4,
                cmd=[sys.executable, "-c", sleeper],
            )
        assert rc == 1
        assert env_vars == {}
        assert ready_file.is_file(), "grandchild never acquired the lock before timeout"
        # Killing only the direct child would leave the grandchild holding the lock.
        with lock_file.open("w", encoding="utf-8") as check_fh:
            fcntl.flock(check_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_read_db_state_inline_snippet_dry_call_against_real_schema(
        self, tmp_path: Path
    ) -> None:
        """H1: _read_db_state runs cleanly against a real migrated DB with controller station."""
        import importlib.util
        import json as _json
        import sqlite3

        from silvasonic.core.database.schema import migrate as run_schema_migrate
        from silvasonic.core.database.schema import migrations as load_real_migrations

        # Build a real head database and seed settings.section='station' with {"id": ...}.
        all_migs = load_real_migrations()
        db_path = tmp_path / "silvasonic.db"
        station_uuid = "01900000-0000-7000-8000-000000000001"
        con = sqlite3.connect(str(db_path))
        try:
            run_schema_migrate(con, all_migs)
            con.execute(
                "INSERT INTO settings (section, value, revision) VALUES ('station', ?, 1)",
                (_json.dumps({"id": station_uuid, "name": "Box Test Station"}),),
            )
            con.commit()
        finally:
            con.close()

        spec = importlib.util.spec_from_file_location(
            "_box_tests_under_test", _ROOT / "tests" / "box" / "test_station_box.py"
        )
        assert spec is not None and spec.loader is not None
        box_test_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(box_test_mod)

        class _FakeBox:
            def exec(self, cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                assert cmd[:7] == ["runuser", "-u", "silvasonic", "--", "python3", "-I", "-B"]
                assert cmd[7] == "-c"
                snippet = cmd[8].replace("/var/lib/silvasonic/database/silvasonic.db", str(db_path))
                proc = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", snippet],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode != 0:
                    raise RuntimeError(f"snippet failed: {proc.stderr}")
                return proc

        state = box_test_mod._read_db_state(_FakeBox())
        assert state["user_version"] == len(all_migs)
        assert state["station_id"] == station_uuid
        assert state["probe"] is False
        assert state["probe_note"] is None
        assert "raw_path" in state["rec_cols"]

        # Also verify the probe table branch when _box_schema_probe exists.
        con = sqlite3.connect(str(db_path))
        try:
            con.execute("CREATE TABLE _box_schema_probe (id INTEGER PRIMARY KEY, note TEXT)")
            con.execute("INSERT INTO _box_schema_probe (note) VALUES ('migrated')")
            con.commit()
        finally:
            con.close()

        state_probe = box_test_mod._read_db_state(_FakeBox())
        assert state_probe["probe"] is True
        assert state_probe["probe_note"] == "migrated"

    def test_box_test_inline_shell_snippets_pass_syntax_and_dry_calls(self, tmp_path: Path) -> None:
        """H1 follow-up: every sh -eu -c snippet in tests/box/test_station_box.py parses & runs."""
        src = (_ROOT / "tests" / "box" / "test_station_box.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        snippets: list[str] = []
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.List)
                and len(node.elts) == 4
                and isinstance(node.elts[0], ast.Constant)
                and node.elts[0].value == "sh"
                and isinstance(node.elts[2], ast.Constant)
                and node.elts[2].value == "-c"
            ):
                arg = node.elts[3]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    snippets.append(arg.value)
                elif isinstance(arg, ast.JoinedStr):
                    rendered = "".join(
                        p.value if isinstance(p, ast.Constant) and isinstance(p.value, str) else "X"
                        for p in arg.values
                    )
                    snippets.append(rendered)

        assert len(snippets) >= 3
        db_dir = tmp_path / "database"
        rel_dir = tmp_path / "releases"
        db_dir.mkdir()
        rel_dir.mkdir()
        (db_dir / "silvasonic.db.rollback-20261221").write_text("", encoding="utf-8")
        (db_dir / "silvasonic.db.pre-migration-20261221").write_text("", encoding="utf-8")
        (rel_dir / ".staging-X-abc").mkdir()

        for snippet in snippets:
            syn = subprocess.run(["sh", "-n", "-c", snippet], capture_output=True, text=True)
            assert syn.returncode == 0, f"syntax error in {snippet!r}: {syn.stderr}"
            local = snippet.replace("/var/lib/silvasonic/database", str(db_dir)).replace(
                "/opt/silvasonic/releases", str(rel_dir)
            )
            dry = subprocess.run(["sh", "-eu", "-c", local], capture_output=True, text=True)
            assert dry.returncode == 0 and dry.stdout.strip(), f"{local!r}: {dry.stderr}"

    def test_box_cli_stops_before_pytest_when_prepare_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """D3: a missing base image or prepare failure fails before the first test runs."""
        monkeypatch.setattr(test_runner.sys, "argv", ["scripts/test.py", "box"])
        with (
            patch.object(test_runner, "ensure_initialized") as mock_init,
            patch.object(test_runner, "configure_podman_env"),
            patch.object(test_runner, "_prepare_box", return_value=(1, {})),
            patch.object(test_runner, "_pytest") as mock_pytest,
            pytest.raises(SystemExit) as ended,
        ):
            test_runner.main()

        assert ended.value.code == 1
        mock_init.assert_not_called()
        mock_pytest.assert_not_called()

    def test_box_fixtures_only_find_prebuilt_image_and_bundle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """D3, M1, L3: conftest.box_bundles locates prepared variants with zero repacking."""
        import hashlib
        import importlib.util
        import io
        import json
        import tarfile

        from silvasonic.test_utils.station_box import (
            bundle as bundle_mod,
        )
        from silvasonic.test_utils.station_box import (
            ensure_derived_bundles,
        )

        # Build a minimal valid synthetic Stage 2 bundle and run prepare's derivation step.
        rel_id = "0.9.5+11111111"
        mig_prefix = "venv/lib/python3.14/site-packages/silvasonic/core/database/migrations"
        members: dict[str, tuple[bytes, bool, str]] = {
            "bin/silvasonic-recorder": (f"\x7fELF_{rel_id}_END".encode(), True, "binary"),
            "release.env": (f"SILVASONIC_RELEASE_VERSION={rel_id}\n".encode(), False, "config"),
            "venv/pyvenv.cfg": (
                f"home = /opt/silvasonic/releases/{rel_id}/python/bin\n".encode(),
                False,
                "python_env",
            ),
            "deploy/native/stage2/systemd/silvasonic-api.service": (
                b"[Unit]\nDescription=API\n[Service]\nExecStart=/bin/true\n",
                False,
                "config",
            ),
            f"{mig_prefix}/0001_baseline.sql": (b"CREATE TABLE t(id INT);\n", False, "python_env"),
            f"{mig_prefix}/0002_extra.sql": (b"ALTER TABLE t ADD COLUMN x;\n", False, "python_env"),
        }
        artifacts = [
            {
                "path": p,
                "kind": k,
                "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "executable": ex,
            }
            for p, (data, ex, k) in sorted(members.items())
        ]
        manifest = {
            "version": "0.9.5",
            "commit": "1111111122222222333333334444444455555555",
            "target_arch": "x86_64",
            "min_schema_version": 2,
            "artifacts": artifacts,
            "models": [],
        }
        raw_tar = tmp_path / "base.tar"
        base_tb = tmp_path / "silvasonic-0.9.5+11111111-linux-amd64.tar.zst"
        with tarfile.open(raw_tar, "w", format=tarfile.PAX_FORMAT) as tf:
            mf_bytes = json.dumps(manifest).encode("utf-8")
            mi = tarfile.TarInfo("manifest.json")
            mi.size = len(mf_bytes)
            tf.addfile(mi, io.BytesIO(mf_bytes))
            for name, (data, ex, _k) in sorted(members.items()):
                ti = tarfile.TarInfo(name)
                ti.size = len(data)
                ti.mode = 0o755 if ex else 0o644
                tf.addfile(ti, io.BytesIO(data))
        bundle_mod._compress_file_to_zstd(raw_tar, base_tb)
        raw_tar.unlink()

        derived_manifest = ensure_derived_bundles(base_tb, derived_base=tmp_path / "derived")

        # Load tests/box/conftest.py and invoke box_bundles with every repacker forbidden.
        spec = importlib.util.spec_from_file_location(
            "_box_conftest_under_test", _ROOT / "tests" / "box" / "conftest.py"
        )
        assert spec is not None and spec.loader is not None
        conftest_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(conftest_mod)

        def _forbid(*_args: object, **_kwargs: object) -> object:
            raise AssertionError("pytest fixture must not build, repack, or decompress bundles")

        monkeypatch.setattr(bundle_mod, "repack_bundle", _forbid)
        monkeypatch.setattr(bundle_mod, "create_failing_service_bundle", _forbid)
        monkeypatch.setattr(bundle_mod, "create_schema_upgrade_bundle", _forbid)
        monkeypatch.setattr(bundle_mod, "create_previous_schema_bundle", _forbid)
        monkeypatch.setattr(bundle_mod, "create_standin_models_cache", _forbid)
        monkeypatch.setattr(bundle_mod, "read_bundle_info", _forbid)
        monkeypatch.setenv("SILVASONIC_BOX_BUNDLE", str(base_tb))
        monkeypatch.setenv("SILVASONIC_BOX_DERIVED_MANIFEST", str(derived_manifest))

        bundles = conftest_mod.box_bundles.__wrapped__("localhost/silvasonic-box:test")
        assert bundles.base_bundle == base_tb.resolve()
        assert bundles.release_a.tarball_path.is_file()
        assert bundles.release_b.tarball_path.is_file()
        assert bundles.release_b_failing.tarball_path.is_file()
        assert bundles.release_b_schema.tarball_path.is_file()
        assert bundles.release_prev is not None and bundles.release_prev.tarball_path.is_file()

        # Missing derived manifest fails the fixture loudly via pytest.fail.
        monkeypatch.setenv("SILVASONIC_BOX_DERIVED_MANIFEST", str(tmp_path / "missing.json"))
        with pytest.raises(pytest.fail.Exception):
            conftest_mod.box_bundles.__wrapped__("localhost/silvasonic-box:test")


@pytest.mark.unit
class TestStationBoxWorkflowAndDocs:
    """R6: dedicated workflow with pinned actions/paths and updated testing guide."""

    def test_workflow_triggers_paths_permissions_and_pinned_actions(self) -> None:
        assert _WORKFLOW.is_file(), f"missing {_WORKFLOW}"
        doc = _load_yaml(_WORKFLOW)
        triggers = _triggers(doc)

        assert sorted(triggers) == ["pull_request", "push", "workflow_dispatch"]
        assert triggers["push"] == {"tags": ["v*"]}
        assert triggers["pull_request"]["branches"] == ["main"]

        # Pull-request path filter matches [tool.tiers.paths].box exactly.
        cfg = tiers.load_tiers_config(_ROOT)
        assert list(triggers["pull_request"]["paths"]) == list(cfg.paths["box"])

        # Minimal read-only permissions.
        assert doc.get("permissions") == {"contents": "read"}

        # Every action reference in every job is pinned to a 40-char commit SHA.
        jobs = doc["jobs"]
        assert jobs, "station-box.yml must define at least one job"
        uses_count = 0
        for job_name, job in jobs.items():
            assert job.get("permissions") == {"contents": "read"}, job_name
            for step in job.get("steps", []):
                uses = step.get("uses")
                if uses:
                    uses_count += 1
                    assert _SHA_PIN_RE.match(uses), f"unpinned action in {job_name}: {uses!r}"
        assert uses_count >= 2

        # Image digests match stage2-bundle.yml.
        wf_text = _WORKFLOW.read_text(encoding="utf-8")
        s2_text = _STAGE2_WORKFLOW.read_text(encoding="utf-8")
        for digest_var in ("DEBIAN13_IMAGE", "RUST_DEBIAN13_IMAGE"):
            m = re.search(rf"{digest_var}:\s+(\S+)", s2_text)
            assert m is not None
            assert m.group(1) in wf_text, f"{digest_var} digest missing from station-box.yml"

        # Not wired as a required check in ci.yml.
        ci_text = _CI_WORKFLOW.read_text(encoding="utf-8")
        assert "station-box" not in ci_text

    def test_testing_doc_describes_box_tier_and_keeps_system(self) -> None:
        doc = _TESTING_DOC.read_text(encoding="utf-8")
        assert "`box`" in doc
        assert "`tests/box/`" in doc
        assert "`just test-box`" in doc
        assert "`SILVASONIC_BOX_BUNDLE`" in doc
        assert "System Tests (`@pytest.mark.system`)" in doc

    def test_workflow_fetches_legacy_pre_p2_tag_and_box_case_uses_real_tag(self) -> None:
        """L3 / D1 / D2: station-box.yml fetches LEGACY_PRE_P2_TAG and box test uses git show."""
        import importlib.util

        box_test_path = _ROOT / "tests" / "box" / "test_station_box.py"
        box_source = box_test_path.read_text(encoding="utf-8")
        assert "_make_legacy_pre_p2_installer_bytes" not in box_source

        spec = importlib.util.spec_from_file_location("_test_station_box_l3_check", box_test_path)
        assert spec is not None and spec.loader is not None
        box_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(box_mod)

        tag = getattr(box_mod, "LEGACY_PRE_P2_TAG", None)
        assert isinstance(tag, str) and tag == "v0.9.5", f"missing LEGACY_PRE_P2_TAG: {tag!r}"

        # Workflow fetches this exact tag after Checkout repository.
        wf_doc = _load_yaml(_WORKFLOW)
        steps = wf_doc["jobs"]["station-box"]["steps"]
        checkout_idx = next(
            i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith("actions/checkout@")
        )
        expected_fetch = f"git fetch --depth=1 origin refs/tags/{tag}:refs/tags/{tag}"
        fetch_idxs = [i for i, s in enumerate(steps) if expected_fetch in str(s.get("run", ""))]
        assert fetch_idxs, f"station-box.yml missing fetch step: {expected_fetch!r}"
        assert fetch_idxs[0] > checkout_idx

        # _git_show_tag_file reads real v0.9.5 files and fails (never skips) on a missing tag.
        git_show_fn = getattr(box_mod, "_git_show_tag_file", None)
        assert callable(git_show_fn), "missing _git_show_tag_file helper"
        raw_inst = git_show_fn(tag, "deploy/native/install.py")
        assert isinstance(raw_inst, bytes) and b"opt/silvasonic/managed-host-files.json" in raw_inst
        assert b"var/lib/silvasonic-install" not in raw_inst

        missing_tag = "v0.0.0-missing-legacy-tag-check"
        with pytest.raises((AssertionError, pytest.fail.Exception)) as exc_info:
            git_show_fn(missing_tag, "deploy/native/install.py")
        assert not isinstance(exc_info.value, pytest.skip.Exception)
        msg = str(exc_info.value)
        assert f"git fetch --depth=1 origin refs/tags/{missing_tag}:refs/tags/{missing_tag}" in msg

        # D1: stage_tarball runs before init_station_env in the P2 rollback box case.
        tree = ast.parse(box_source, filename=str(box_test_path))
        fn_node = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "test_case_p2_rollback_across_record_move_and_older_installer_update"
        )
        call_lines: list[tuple[int, str]] = []
        for node in ast.walk(fn_node):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("stage_tarball", "init_station_env")
            ):
                call_lines.append((node.lineno, node.func.attr))
        call_lines.sort()
        first_stage = next(ln for ln, name in call_lines if name == "stage_tarball")
        first_init = next(ln for ln, name in call_lines if name == "init_station_env")
        assert first_stage < first_init, (
            f"init_station_env (line {first_init}) called before stage_tarball (line {first_stage})"
        )

    def test_workflow_fetches_legacy_pre_p3_commit_and_box_case_uses_real_tree(self) -> None:
        """Review-1 M1: station-box.yml fetches LEGACY_PRE_P3_COMMIT and box test loads it."""
        import importlib.util

        box_test_path = _ROOT / "tests" / "box" / "test_station_box.py"
        spec = importlib.util.spec_from_file_location("_test_station_box_p3_check", box_test_path)
        assert spec is not None and spec.loader is not None
        box_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(box_mod)

        commit = getattr(box_mod, "LEGACY_PRE_P3_COMMIT", None)
        assert isinstance(commit, str) and len(commit) == 40, (
            f"bad LEGACY_PRE_P3_COMMIT: {commit!r}"
        )

        wf_doc = _load_yaml(_WORKFLOW)
        steps = wf_doc["jobs"]["station-box"]["steps"]
        checkout_idx = next(
            i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith("actions/checkout@")
        )
        expected_fetch = f"git fetch --depth=1 origin {commit}"
        fetch_idxs = [i for i, s in enumerate(steps) if expected_fetch in str(s.get("run", ""))]
        assert fetch_idxs, f"station-box.yml missing fetch step: {expected_fetch!r}"
        assert fetch_idxs[0] > checkout_idx

        tree_fn = getattr(box_mod, "_git_show_native_tree", None)
        assert callable(tree_fn), "missing _git_show_native_tree helper"
        tree = tree_fn(commit)
        assert isinstance(tree, dict) and len(tree) >= 20
        assert "deploy/native/sysusers/silvasonic.conf" not in tree
        assert (
            b"EnvironmentFile=/etc/silvasonic/station.env"
            in tree["deploy/native/stage2/systemd/silvasonic-database-migrate.service"]
        )
        assert (
            b"StateDirectory=silvasonic/network-helper"
            in tree["deploy/native/stage2/systemd/silvasonic-network-helper.service"]
        )

        missing_ref = "0" * 40
        with pytest.raises((AssertionError, pytest.fail.Exception)) as exc_info:
            tree_fn(missing_ref)
        assert not isinstance(exc_info.value, pytest.skip.Exception)
        assert f"git fetch --depth=1 origin {missing_ref}" in str(exc_info.value)

    def test_p4_box_cases_cover_fresh_station_move_rollback_and_failed_verify(self) -> None:
        """ADR-0056 P4 (R7): box suite covers fresh station, move/rollback/re-upgrade, fail-rb."""
        box_test_path = _ROOT / "tests" / "box" / "test_station_box.py"
        src = box_test_path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(box_test_path))
        funcs = {
            node.name: ast.unparse(node)
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
        }

        fresh = funcs.get("test_case_p4_fresh_station_from_bundle_alone")
        assert fresh is not None, "missing P4 fresh station box case"
        assert "prepare_empty_station_root" not in fresh
        assert "init-identity" in fresh
        assert "set-gateway-login" in fresh
        assert "set-fleet" in fresh
        assert "set-network-helper" in fresh
        assert "writes_disabled" in fresh

        move = funcs.get("test_case_p4_upgrade_across_move_rollback_and_second_update")
        assert move is not None, "missing P4 upgrade-across-move / rollback / second-update case"
        assert "SILVASONIC_ARCHIVE_BUDGET_BYTES" in move
        assert "network-helper.enabled" in move
        assert "rollback" in move
        # Review-1 M2: predecessor must come from a real git commit (not P4's own scripts),
        # and the upgrade case must verify writes stay on with an authenticated PATCH.
        assert "LEGACY_PRE_P4_COMMIT" in src
        helper_fn = next(
            (
                ast.unparse(node)
                for node in tree.body
                if isinstance(node, ast.FunctionDef) and node.name == "_repack_pre_p4_bundle"
            ),
            "",
        )
        assert "_git_show_native_tree(LEGACY_PRE_P4_COMMIT)" in helper_fn
        patch_fn = next(
            (
                ast.unparse(node)
                for node in tree.body
                if isinstance(node, ast.FunctionDef) and node.name == "_gateway_patch_station"
            ),
            "",
        )
        assert "/api/v1/station" in patch_fn and "PATCH" in patch_fn and "If-Match" in patch_fn
        assert "_gateway_patch_station" in move
        wf = (_ROOT / ".github" / "workflows" / "station-box.yml").read_text(encoding="utf-8")
        assert "a2bcc9dac792c11140a5e995f9f81ec62f3e7853" in wf

        fail_rb = funcs.get("test_case_p4_failed_verification_rollback_keeps_helper_enabled")
        assert fail_rb is not None, "missing P4 failed-verification rollback box case"
        assert "silvasonic-network-helper.service" in fail_rb

        readme = (_ROOT / "deploy" / "native" / "README.md").read_text(encoding="utf-8")
        for token in (
            "init-identity",
            "set-gateway-login",
            "set-fleet",
            "set-network-helper",
            "--identity-dir",
        ):
            assert token in readme, f"deploy/native/README.md missing {token!r}"
