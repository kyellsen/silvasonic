"""Unit tests for ``scripts/tiers.py`` and ``[tool.tiers]`` in ``pyproject.toml``."""

from __future__ import annotations

import ast
import os
import subprocess
from pathlib import Path

import pytest
import tiers

_ROOT = Path(__file__).resolve().parents[2]


def _clean_git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=repo,
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "core.hooksPath", "/dev/null")
    (repo / "README.md").write_text("# base\n", encoding="utf-8")
    _git(repo, "add", "--", "README.md")
    _git(repo, "commit", "-q", "-m", "chore: base")
    return repo, _git(repo, "rev-parse", "HEAD")


def _commit_files(repo: Path, files: dict[str, str], msg: str = "chore: edit") -> str:
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", "--", *files.keys())
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


@pytest.mark.unit
class TestGlobMatch:
    """Glob matching from repository root with ``**`` spanning zero or more directories."""

    @pytest.mark.parametrize(
        ("path", "pattern", "expected"),
        [
            ("README.md", "**/*.md", True),
            ("docs/index.md", "**/*.md", True),
            ("a/b/c/note.md", "**/*.md", True),
            ("README.mdx", "**/*.md", False),
            ("README.md", "*.md", True),
            ("docs/index.md", "*.md", False),
            ("docs/index.md", "docs/**", True),
            ("docs/api/openapi.yaml", "docs/**", True),
            ("docs_other/index.md", "docs/**", False),
            ("docs/api/openapi.yaml", "docs/api/*.yaml", True),
            ("docs/api/sub/openapi.yaml", "docs/api/*.yaml", False),
            ("services/api/Containerfile", "services/*/Containerfile", True),
            ("services/api/sub/Containerfile", "services/*/Containerfile", False),
            ("a/b.py", "a/**/b.py", True),
            ("a/x/y/b.py", "a/**/b.py", True),
            ("./docs/index.md", "docs/**", True),
            ("web/src/App.svelte", "web/**", True),
        ],
    )
    def test_glob_match(self, path: str, pattern: str, expected: bool) -> None:
        assert tiers.glob_match(path, pattern) is expected


@pytest.mark.unit
class TestRealPathTable:
    """``[tool.tiers]`` and ``[tool.tiers.paths]`` in the repository's ``pyproject.toml``."""

    def test_loads_binding_keys_and_push_tiers(self) -> None:
        cfg = tiers.load_tiers_config(_ROOT)
        assert cfg.push == ("unit",)
        assert "unit" not in cfg.paths
        assert cfg.all_tiers == frozenset(
            {"unit", "integration", "system", "smoke", "e2e", "rust", "web", "images", "bundle"}
        )
        assert cfg.rest_tiers == frozenset(
            {"integration", "system", "smoke", "e2e", "rust", "web", "images", "bundle"}
        )
        assert "none" in cfg.paths

    @pytest.mark.parametrize(
        ("paths", "expected"),
        [
            (["README.md", "docs/development/testing.md"], {"unit"}),
            (["docs/api/index.md"], {"unit"}),
            (
                ["docs/api/openapi.yaml"],
                {"unit", "integration", "web", "images", "system", "smoke", "e2e"},
            ),
            (["docs/api/fleet-openapi.yaml"], {"unit", "integration", "web"}),
            (["web/biome.json"], {"unit", "web"}),
            (["web/src/lib/fleet/ConsoleHeader.svelte"], {"unit", "web", "e2e", "images"}),
            (
                ["web/e2e/fleet.spec.ts", "docs/arch/web_interface_shell.md"],
                {"unit", "web", "e2e"},
            ),
            (["crates/silvasonic-dsp/src/spectrogram.rs"], {"unit", "rust"}),
            (
                ["crates/silvasonic-recorder/src/main.rs"],
                {"unit", "rust", "system", "smoke", "bundle"},
            ),
            (
                ["Cargo.toml", "Cargo.lock", "crates/silvasonic-dsp/src/lib.rs", "README.md"],
                {"unit", "rust", "system", "smoke", "bundle"},
            ),
            (
                ["deploy/native/install.py", "tests/unit/test_stage2_installer.py"],
                {"unit", "bundle"},
            ),
            (["scripts/build_release.py"], {"unit", "bundle"}),
            (["services/bats/Containerfile"], {"unit", "images", "system", "smoke"}),
            (
                ["services/gateway/Containerfile"],
                {"unit", "images", "system", "smoke", "e2e"},
            ),
            (
                ["services/birdnet/notices/BirdNET_GLOBAL_6K_V2.4_NOTICE.txt"],
                {"unit", "images", "system", "smoke", "bundle"},
            ),
            (["tests/unit/test_scripts_check.py"], {"unit"}),
            (["tests/integration/test_worker_pull_query.py"], {"unit", "integration"}),
            (["tests/system/test_controller_lifecycle.py"], {"unit", "system"}),
            (["tests/smoke/test_health.py"], {"unit", "smoke"}),
            (["tests/e2e/test_app_on_stack.py"], {"unit", "e2e"}),
            (
                ["contracts/release-manifest/schema.json"],
                {"unit", "integration", "system", "smoke", "rust", "bundle"},
            ),
        ],
    )
    def test_selects_expected_tiers_for_real_paths(
        self, paths: list[str], expected: set[str]
    ) -> None:
        cfg = tiers.load_tiers_config(_ROOT)
        selection = tiers.select_tiers_for_paths(paths, cfg)
        assert selection.tiers == frozenset(expected)
        assert selection.unknown_files == ()

    def test_push_tier_is_never_narrowed_away(self) -> None:
        """``[tool.tiers].push`` stays in every selection even when absent from ``paths``."""
        synthetic = tiers.TiersConfig(
            push=("unit",),
            paths={"rust": ("crates/**",), "none": ("docs/**",)},
            all_tiers=frozenset({"unit", "rust"}),
            rest_tiers=frozenset({"rust"}),
        )
        assert tiers.select_tiers_for_paths(["docs/note.md"], synthetic).tiers == frozenset(
            {"unit"}
        )
        assert tiers.select_tiers_for_paths(["crates/a/src/lib.rs"], synthetic).tiers == frozenset(
            {"unit", "rust"}
        )
        assert tiers.select_tiers_for_paths(["unknown.xyz"], synthetic).tiers == frozenset(
            {"unit", "rust"}
        )

    @pytest.mark.parametrize(
        ("rel_path", "required_tiers"),
        [
            # M1: system migration test loads and runs deploy/prototype/station.yml
            ("deploy/prototype/station.yml", {"images", "system"}),
            # M1: process_harness renders stage2 Caddyfile for native smoke & e2e tests
            ("deploy/native/stage2/caddy/Caddyfile", {"bundle", "smoke", "e2e"}),
            # M1: system recorder integrity test reads device_identity_vectors.json
            (
                "contracts/recorder-config/examples/device_identity_vectors.json",
                {"integration", "system", "smoke", "rust", "bundle"},
            ),
        ],
    )
    def test_files_read_by_higher_tier_tests_select_their_tier(
        self, rel_path: str, required_tiers: set[str]
    ) -> None:
        """Repo files opened or executed by system/smoke/e2e tests must select those tiers."""
        cfg = tiers.load_tiers_config(_ROOT)
        assert (_ROOT / rel_path).is_file(), f"Expected tracked file: {rel_path}"
        selected = tiers.select_tiers_for_paths([rel_path], cfg).tiers
        missing = required_tiers - selected
        assert not missing, (
            f"{rel_path} missed required tier(s) {sorted(missing)} (got {sorted(selected)})"
        )

    def test_script_local_imports_and_data_files_select_caller_tiers(self) -> None:
        """Every local script/file a tiered script depends on selects at least its caller's tiers.

        Also verifies that core CI/pipeline scripts and any unclassified script under
        ``scripts/`` fail closed to every tier (no ``scripts/**`` catch-all in ``none``).
        """
        cfg = tiers.load_tiers_config(_ROOT)
        assert "scripts/**" not in cfg.paths.get("none", ())

        scripts_dir = _ROOT / "scripts"
        known_stems = {p.stem for p in scripts_dir.glob("*.py")}

        def local_imports(script_path: Path) -> set[Path]:
            tree = ast.parse(script_path.read_text(encoding="utf-8"))
            found: set[Path] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if top in known_stems and (scripts_dir / f"{top}.py") != script_path:
                            found.add(scripts_dir / f"{top}.py")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0]
                    if top in known_stems and (scripts_dir / f"{top}.py") != script_path:
                        found.add(scripts_dir / f"{top}.py")
            return found

        # Check every script explicitly named in an active tier (skipping unit-only scripts
        # and fail-closed global orchestrators such as ci.py / test.py that dispatch to
        # tier-specific modules).
        violations: list[str] = []
        for script_path in sorted(scripts_dir.glob("*.py")):
            rel = script_path.relative_to(_ROOT).as_posix()
            caller_sel = tiers.select_tiers_for_paths([rel], cfg)
            caller_tiers = caller_sel.tiers
            if caller_sel.all_selected or caller_tiers == frozenset(cfg.push):
                continue
            # BFS over transitive local imports under scripts/*.py
            visited: set[Path] = set()
            queue = list(local_imports(script_path))
            while queue:
                dep = queue.pop()
                if dep in visited:
                    continue
                visited.add(dep)
                dep_rel = dep.relative_to(_ROOT).as_posix()
                dep_tiers = tiers.select_tiers_for_paths([dep_rel], cfg).tiers
                missing = caller_tiers - dep_tiers
                if missing:
                    violations.append(
                        f"{rel} imports {dep_rel}, which misses {sorted(missing)} "
                        f"(caller={sorted(caller_tiers)}, dep={sorted(dep_tiers)})"
                    )
                queue.extend(local_imports(dep))

            # Explicit data file opened by compose.py / setup.py
            if "workspace_dirs.txt" in script_path.read_text(encoding="utf-8"):
                ws_tiers = tiers.select_tiers_for_paths(["scripts/workspace_dirs.txt"], cfg).tiers
                missing = caller_tiers - ws_tiers
                if missing:
                    violations.append(
                        f"{rel} reads scripts/workspace_dirs.txt, which misses {sorted(missing)}"
                    )

        assert not violations, "Script dependency tier gaps:\n" + "\n".join(violations)

        # Core CI infrastructure, workflow recipe runners, and brand-new scripts fail closed.
        for global_script in (
            "justfile",
            "scripts/check.py",
            "scripts/ci.py",
            "scripts/ci_tier.py",
            "scripts/tiers.py",
            "scripts/pipeline.py",
            "scripts/setup.py",
            "scripts/clear.py",
            "scripts/common.py",
            "scripts/workspace_dirs.txt",
            "scripts/banner.txt",
            "scripts/memory_cap.py",
            "scripts/test.py",
            "scripts/brand_new_unclassified_script.py",
        ):
            sel = tiers.select_tiers_for_paths([global_script], cfg)
            assert sel.tiers == cfg.all_tiers, f"{global_script} got {sorted(sel.tiers)}"
            assert sel.all_selected is True, global_script

    def test_workflow_invoked_files_select_full_job_tiers(self) -> None:
        """Files run by ``.github/workflows/ci.yml`` steps trigger the jobs using them."""
        cfg = tiers.load_tiers_config(_ROOT)
        for rel_path, required_tiers in (
            ("justfile", tiers.FULL_JOB_TIERS),
            ("scripts/pull_images.py", {"images", "system", "smoke", "e2e"}),
            ("scripts/check.py", tiers.FULL_JOB_TIERS),
            ("scripts/ci.py", tiers.FULL_JOB_TIERS),
            ("scripts/ci_tier.py", tiers.FULL_JOB_TIERS),
            ("scripts/build_release.py", {"bundle"}),
            ("scripts/build_venv.py", {"bundle"}),
        ):
            selected = tiers.select_tiers_for_paths([rel_path], cfg).tiers
            missing = required_tiers - selected
            assert not missing, f"{rel_path} missed {sorted(missing)} (got {sorted(selected)})"

    def test_every_containerfile_copy_source_selects_images(self) -> None:
        """Every non-stage ``COPY`` source in ``services/*/Containerfile`` selects ``images``."""
        cfg = tiers.load_tiers_config(_ROOT)
        containerfiles = sorted(_ROOT.glob("services/*/Containerfile"))
        assert containerfiles, "Expected at least one service Containerfile"

        checked_sources: list[str] = []
        missing_images: list[str] = []

        for cf in containerfiles:
            raw_lines = cf.read_text(encoding="utf-8").splitlines()
            logical_lines: list[str] = []
            buf = ""
            for line in raw_lines:
                stripped = line.strip()
                if not buf and (not stripped or stripped.startswith("#")):
                    continue
                if stripped.endswith("\\"):
                    buf += stripped[:-1] + " "
                else:
                    logical_lines.append((buf + stripped).strip())
                    buf = ""

            for line in logical_lines:
                parts = line.split()
                if not parts or parts[0].upper() != "COPY":
                    continue
                if any(tok.startswith("--from=") for tok in parts[1:]):
                    continue
                args = [tok for tok in parts[1:] if not tok.startswith("--")]
                # Last token is the container destination; preceding tokens are host sources.
                for raw_src in args[:-1]:
                    rel = raw_src.rstrip("/")
                    target = _ROOT / rel
                    assert target.exists(), f"{cf.relative_to(_ROOT)}: COPY source missing: {rel}"
                    if target.is_file():
                        sample_paths = [rel]
                    elif rel in ("services/bats/models", "web/vendor"):
                        sample_paths = sorted(
                            p.relative_to(_ROOT).as_posix()
                            for p in target.rglob("*")
                            if p.is_file()
                        )
                    elif rel == "web":
                        sample_paths = [
                            "web/package.json",
                            "web/pnpm-lock.yaml",
                            "web/pnpm-workspace.yaml",
                            "web/src/app.html",
                            "web/svelte.config.js",
                            "web/vite.config.ts",
                        ]
                    else:
                        sample_paths = sorted(
                            p.relative_to(_ROOT).as_posix()
                            for p in target.rglob("pyproject.toml")
                            if p.is_file()
                        )
                    assert sample_paths, f"No files discovered for COPY source {rel}"
                    for sample in sample_paths:
                        checked_sources.append(sample)
                        selection = tiers.select_tiers_for_paths([sample], cfg)
                        if "images" not in selection.tiers:
                            missing_images.append(
                                f"{cf.relative_to(_ROOT)}: {sample} -> {sorted(selection.tiers)}"
                            )

        assert checked_sources, "Expected to inspect at least one Containerfile COPY source"
        assert not missing_images, (
            "Containerfile COPY sources do not select 'images':\n" + "\n".join(missing_images)
        )

    @pytest.mark.parametrize(
        "paths",
        [
            ["brand_new_unclassified_file.xyz"],
            ["README.md", "unclassified/mystery.dat"],
            ["pyproject.toml"],
            ["uv.lock"],
            [".github/workflows/ci.yml"],
            [],
        ],
    )
    def test_unknown_or_global_or_empty_paths_select_all_tiers(self, paths: list[str]) -> None:
        cfg = tiers.load_tiers_config(_ROOT)
        selection = tiers.select_tiers_for_paths(paths, cfg)
        assert selection.tiers == cfg.all_tiers
        assert selection.all_selected is True


@pytest.mark.unit
class TestResolveChangeTiers:
    """Git-backed resolution from ``TIERS_BASE..HEAD``, tags, and unreadable bases."""

    def test_resolves_changed_paths_from_base_to_head(self, tmp_path: Path) -> None:
        cfg = tiers.load_tiers_config(_ROOT)
        repo, base = _init_repo(tmp_path)
        _commit_files(
            repo,
            {
                "deploy/native/install.py": "# installer\n",
                "tests/unit/test_stage2_installer.py": "# test\n",
            },
        )
        selection = tiers.resolve_change_tiers(base=base, head="HEAD", config=cfg, cwd=repo)
        assert selection.tiers == frozenset({"unit", "bundle"})
        assert selection.all_selected is False

    def test_docs_only_commit_selects_only_push_unit_tier(self, tmp_path: Path) -> None:
        cfg = tiers.load_tiers_config(_ROOT)
        repo, base = _init_repo(tmp_path)
        _commit_files(repo, {"docs/development/notes.md": "hello\n"})
        selection = tiers.resolve_change_tiers(base=base, head="HEAD", config=cfg, cwd=repo)
        assert selection.tiers == frozenset({"unit"})
        assert selection.all_selected is False

    @pytest.mark.parametrize("base", [None, "", "   ", "0" * 40])
    def test_empty_or_zero_base_selects_all_tiers(self, tmp_path: Path, base: str | None) -> None:
        cfg = tiers.load_tiers_config(_ROOT)
        repo, _ = _init_repo(tmp_path)
        selection = tiers.resolve_change_tiers(base=base, head="HEAD", config=cfg, cwd=repo)
        assert selection.tiers == cfg.all_tiers
        assert selection.all_selected is True

    def test_tag_ref_always_selects_all_tiers_even_with_docs_base(self, tmp_path: Path) -> None:
        cfg = tiers.load_tiers_config(_ROOT)
        repo, base = _init_repo(tmp_path)
        _commit_files(repo, {"docs/development/notes.md": "hello\n"})
        selection = tiers.resolve_change_tiers(
            base=base,
            head="HEAD",
            ref="refs/tags/v0.9.5",
            config=cfg,
            cwd=repo,
        )
        assert selection.tiers == cfg.all_tiers
        assert selection.all_selected is True
        assert "tag" in selection.reason.lower()

    def test_unreadable_base_fails_closed_to_all_tiers(self, tmp_path: Path) -> None:
        cfg = tiers.load_tiers_config(_ROOT)
        repo, _ = _init_repo(tmp_path)
        selection = tiers.resolve_change_tiers(
            base="deadbeef" * 5,
            head="HEAD",
            config=cfg,
            cwd=repo,
        )
        assert selection.tiers == cfg.all_tiers
        assert selection.all_selected is True

    @pytest.mark.parametrize(
        ("src", "dst", "expected_tiers"),
        [
            (
                "services/api/src/silvasonic/api/routes.py",
                "prototypes/routes.py",
                {"integration", "system", "smoke", "e2e", "images", "bundle"},
            ),
            (
                "deploy/native/systemd/silvasonic-capture.slice",
                "deploy/prototype/capture.slice",
                {"bundle"},
            ),
        ],
    )
    def test_rename_out_of_tiered_path_selects_source_tiers(
        self, tmp_path: Path, src: str, dst: str, expected_tiers: set[str]
    ) -> None:
        """Moving a file out of a tiered path into ``none`` still triggers the source tiers."""
        cfg = tiers.load_tiers_config(_ROOT)
        repo, _ = _init_repo(tmp_path)
        body = "line\n" * 40
        base = _commit_files(repo, {src: body}, msg="chore: add tiered file")
        dst_path = repo / dst
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        _git(repo, "mv", src, dst)
        _git(repo, "commit", "-q", "-m", "refactor: move file out of tiered path")

        selection = tiers.resolve_change_tiers(base=base, head="HEAD", config=cfg, cwd=repo)
        missing = expected_tiers - selection.tiers
        assert not missing, (
            f"Rename {src} -> {dst} missed source tier(s) {sorted(missing)} "
            f"(changed={selection.changed_files}, tiers={sorted(selection.tiers)})"
        )


@pytest.mark.unit
class TestPipelineAndCiFiltering:
    """R2: ``scripts/pipeline.py`` and ``scripts/ci.py`` obey ``TIERS_BASE`` and ``--full``."""

    def test_pipeline_prints_one_line_per_tier_skipped_stage_and_passes(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from pipeline import run_pipeline

        ran: list[str] = []
        passed = run_pipeline(
            all_stages=[
                ("Ruff Lint", lambda: ran.append("Ruff Lint")),
                ("Integration Tests", lambda: ran.append("Integration Tests")),
                ("Build Images", lambda: ran.append("Build Images")),
            ],
            skipped_reasons={
                "Integration Tests": tiers.SKIP_REASON_NO_PATH,
                "Build Images": tiers.SKIP_REASON_NO_PATH,
            },
        )
        assert passed is True
        assert ran == ["Ruff Lint"]
        out = capsys.readouterr().out
        pre_summary, summary = out.split("FULL PIPELINE SUMMARY")
        assert "Integration Tests" in pre_summary
        assert "Build Images" in pre_summary
        assert pre_summary.count(tiers.SKIP_REASON_NO_PATH) == 2
        assert "due to earlier failures" not in summary

    def test_ci_skips_unneeded_stages_including_build_images_for_installer_change(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import patch

        import ci

        repo, base = _init_repo(tmp_path)
        _commit_files(repo, {"deploy/native/install.py": "# installer\n"})
        monkeypatch.setenv("TIERS_BASE", base)
        monkeypatch.delenv("GITHUB_REF", raising=False)

        captured: dict[str, object] = {}

        def fake_pipeline(
            all_stages: list[tuple[str, object]],
            *,
            skipped_reasons: dict[str, str] | None = None,
            **_kwargs: object,
        ) -> bool:
            captured["stages"] = [name for name, _ in all_stages]
            captured["skipped"] = dict(skipped_reasons or {})
            return True

        with (
            patch.object(ci, "ensure_initialized"),
            patch.object(ci, "configure_podman_env"),
            patch.object(tiers, "changed_paths", return_value=("deploy/native/install.py",)),
            patch("pipeline.run_pipeline", side_effect=fake_pipeline),
        ):
            ci.main([])

        skipped = captured["skipped"]
        assert isinstance(skipped, dict)
        assert "Unit Tests" not in skipped
        assert "Ruff Lint" not in skipped
        for should_skip in (
            "Rust Static",
            "Web Gate",
            "Rust Tests",
            "Integration Tests",
            "Containerfile Lint",
            "Clear",
            "Build Images",
            "Build Recorder",
            "System Tests",
            "Smoke Tests",
            "E2E Tests",
        ):
            assert skipped.get(should_skip) == tiers.SKIP_REASON_NO_PATH, should_skip

    def test_ci_runs_build_images_and_e2e_for_web_src_without_recorder_or_system(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import patch

        import ci

        monkeypatch.setenv("TIERS_BASE", "a" * 40)
        monkeypatch.delenv("GITHUB_REF", raising=False)
        captured: dict[str, object] = {}

        def fake_pipeline(
            all_stages: list[tuple[str, object]],
            *,
            skipped_reasons: dict[str, str] | None = None,
            **_kwargs: object,
        ) -> bool:
            captured["skipped"] = dict(skipped_reasons or {})
            return True

        with (
            patch.object(ci, "ensure_initialized"),
            patch.object(ci, "configure_podman_env"),
            patch.object(tiers, "changed_paths", return_value=("web/src/App.svelte",)),
            patch("pipeline.run_pipeline", side_effect=fake_pipeline),
        ):
            ci.main([])

        skipped = captured["skipped"]
        assert isinstance(skipped, dict)
        for must_run in (
            "Ruff Lint",
            "Unit Tests",
            "Web Gate",
            "Clear",
            "Build Images",
            "E2E Tests",
        ):
            assert must_run not in skipped, must_run
        for must_skip in (
            "Integration Tests",
            "Rust Static",
            "Rust Tests",
            "Build Recorder",
            "System Tests",
            "Smoke Tests",
        ):
            assert skipped.get(must_skip) == tiers.SKIP_REASON_NO_PATH, must_skip

    @pytest.mark.parametrize(
        ("argv", "env_extra"),
        [
            ([], {}),
            (["--full"], {"TIERS_BASE": "a" * 40}),
            ([], {"TIERS_BASE": "a" * 40, "GITHUB_REF": "refs/tags/v0.9.5"}),
        ],
    )
    def test_ci_runs_all_stages_without_base_or_with_full_or_on_tag(
        self,
        monkeypatch: pytest.MonkeyPatch,
        argv: list[str],
        env_extra: dict[str, str],
    ) -> None:
        from unittest.mock import patch

        import ci

        monkeypatch.delenv("TIERS_BASE", raising=False)
        monkeypatch.delenv("GITHUB_REF", raising=False)
        for key, value in env_extra.items():
            monkeypatch.setenv(key, value)

        captured: dict[str, object] = {}

        def fake_pipeline(
            all_stages: list[tuple[str, object]],
            *,
            skipped_reasons: dict[str, str] | None = None,
            **_kwargs: object,
        ) -> bool:
            captured["stages"] = [name for name, _ in all_stages]
            captured["skipped"] = dict(skipped_reasons or {})
            return True

        with (
            patch.object(ci, "ensure_initialized"),
            patch.object(ci, "configure_podman_env"),
            patch.object(tiers, "changed_paths", return_value=("README.md",)),
            patch("pipeline.run_pipeline", side_effect=fake_pipeline),
        ):
            ci.main(argv)

        assert captured["skipped"] == {}
        stages = captured["stages"]
        assert isinstance(stages, list)
        assert "Build Images" in stages
        assert "E2E Tests" in stages

    def test_ci_push_and_rest_modes_partition_the_pipeline(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import patch

        import ci

        monkeypatch.delenv("TIERS_BASE", raising=False)
        monkeypatch.delenv("GITHUB_REF", raising=False)

        def collect(argv: list[str]) -> list[str]:
            seen: list[str] = []

            def fake_pipeline(all_stages: list[tuple[str, object]], **_kwargs: object) -> bool:
                seen.extend(name for name, _ in all_stages)
                return True

            with (
                patch.object(ci, "ensure_initialized"),
                patch.object(ci, "configure_podman_env"),
                patch("pipeline.run_pipeline", side_effect=fake_pipeline),
            ):
                ci.main(argv)
            return seen

        push_stages = collect(["--mode", "push"])
        rest_stages = collect(["--mode", "rest"])
        all_stages = collect([])

        assert "Ruff Lint" in push_stages
        assert "Workflow Audit" in push_stages
        assert "Unit Tests" in push_stages
        assert "Integration Tests" not in push_stages
        assert "Build Images" not in push_stages

        assert "Integration Tests" in rest_stages
        assert "Build Images" in rest_stages
        assert "E2E Tests" in rest_stages
        assert "Unit Tests" not in rest_stages
        assert "Ruff Lint" not in rest_stages

        assert set(push_stages).isdisjoint(set(rest_stages))
        assert set(push_stages) | set(rest_stages) == set(all_stages)
