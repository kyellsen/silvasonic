"""Unit tests for ``scripts/tiers.py`` and ``[tool.tiers]`` in ``pyproject.toml``."""

from __future__ import annotations

import ast
import contextlib
import os
import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest
import tiers

_ROOT = Path(__file__).resolve().parents[2]


def _tracked_files() -> set[str]:
    res = subprocess.run(
        ["git", "ls-files"],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return {line.strip() for line in res.stdout.splitlines() if line.strip()}


def _extract_python_path_chains(source: str) -> list[str]:
    """Return POSIX path chains built with ``/`` or ``Path(...)`` / ``open(...)`` in Python."""
    tree = ast.parse(source)
    found: list[str] = []

    def _div_segments(node: ast.AST) -> list[str]:
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            left = _div_segments(node.left)
            if isinstance(node.right, ast.Constant) and isinstance(node.right.value, str):
                return [*left, node.right.value]
            return []
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return [node.value]
        return []

    seen_div_nodes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            if id(node) in seen_div_nodes:
                continue
            segs = _div_segments(node)
            if segs:
                found.append("/".join(s.strip("/") for s in segs if s.strip("/")))
                cur: ast.AST = node.left
                while isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Div):
                    seen_div_nodes.add(id(cur))
                    cur = cur.left
        elif isinstance(node, ast.Call):
            fn_name = ""
            if isinstance(node.func, ast.Name):
                fn_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                fn_name = node.func.attr
            if fn_name in {"Path", "open", "join", "joinpath"}:
                parts: list[str] = []
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        parts.append(arg.value.strip("/"))
                if parts:
                    found.append("/".join(p for p in parts if p))
    return found


def _extract_rust_repo_paths(source: str) -> list[str]:
    """Extract repository-relative paths built from ``repo_root()`` in a Rust source file."""
    found: list[str] = []

    # Track `let <var> = repo_root().join(...)` bindings so `<var>.join("...")` resolves too.
    var_bases: dict[str, str] = {}
    binding_re = re.compile(
        r"""let\s+(?:mut\s+)?(?P<var>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*repo_root\(\)"""
        r"""(?P<joins>(?:\s*\.join\(\s*"[^"]+"\s*\))+)\s*;""",
        re.MULTILINE,
    )
    join_arg_re = re.compile(r"""\.join\(\s*"([^"]+)"\s*\)""")

    for match in binding_re.finditer(source):
        parts = join_arg_re.findall(match.group("joins"))
        if parts:
            rel = "/".join(p.strip("/") for p in parts if p.strip("/"))
            var_bases[match.group("var")] = rel
            found.append(rel)

    # All direct `repo_root().join("a").join("b")...` chains (single- or multi-line).
    direct_re = re.compile(
        r"""repo_root\(\)(?P<joins>(?:\s*\.join\(\s*"[^"]+"\s*\))+)""",
        re.MULTILINE,
    )
    for match in direct_re.finditer(source):
        parts = join_arg_re.findall(match.group("joins"))
        if parts:
            found.append("/".join(p.strip("/") for p in parts if p.strip("/")))

    # Follow `<var>.join("...")` for bound repo_root() variables (e.g. `base.join("README.md")`).
    for var, base_rel in var_bases.items():
        var_re = re.compile(
            rf"""\b{re.escape(var)}\b(?P<joins>(?:\s*\.join\(\s*"[^"]+"\s*\))+)""",
            re.MULTILINE,
        )
        for match in var_re.finditer(source):
            parts = join_arg_re.findall(match.group("joins"))
            if parts:
                found.append("/".join([base_rel, *(p.strip("/") for p in parts if p.strip("/"))]))

    # Also capture `include_str!` / `include_bytes!` relative paths.
    for match in re.finditer(r"""include_(?:str|bytes)!\(\s*"([^"]+)"\s*\)""", source):
        found.append(match.group(1))

    return list(dict.fromkeys(found))


_MINIMAL_ENV_KEYS: tuple[str, ...] = (
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "TERM",
    "XDG_RUNTIME_DIR",
)


def _clean_git_env() -> dict[str, str]:
    """Build a clean git subprocess environment from scratch (no runner/hook leaks)."""
    env = {k: os.environ[k] for k in _MINIMAL_ENV_KEYS if k in os.environ}
    env["PATH"] = os.environ.get("PATH", "/usr/bin:/bin")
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

    _FULL_OVERRIDE_SAMPLES: tuple[tuple[str, str], ...] = (
        ("docs/api/*.yaml", "docs/api/openapi.yaml"),
        ("docs/api/*.yml", "docs/api/openapi.yml"),
        ("deploy/native/README.md", "deploy/native/README.md"),
        ("services/bats/models/ATTRIBUTION.md", "services/bats/models/ATTRIBUTION.md"),
        (
            "services/bats/src/silvasonic/bats/golden/README.md",
            "services/bats/src/silvasonic/bats/golden/README.md",
        ),
        ("web/src/lib/api/schema.d.ts", "web/src/lib/api/schema.d.ts"),
        ("web/src/lib/api/fleet-schema.d.ts", "web/src/lib/api/fleet-schema.d.ts"),
        ("web/scripts/e2e-container.mjs", "web/scripts/e2e-container.mjs"),
    )

    def test_loads_binding_keys_and_push_tiers(self) -> None:
        raw = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        # L1: strictly stick to the template's binding vocabulary ({push, paths}).
        assert set(raw["tool"]["tiers"]) == {"push", "paths"}

        cfg = tiers.load_tiers_config(_ROOT)
        assert cfg.push == ("unit",)
        assert "unit" not in cfg.paths
        assert cfg.all_tiers == frozenset(
            {"unit", "integration", "system", "smoke", "e2e", "rust", "web", "images", "bundle"}
        )
        assert cfg.rest_tiers == frozenset(
            {"integration", "system", "smoke", "e2e", "rust", "web", "images", "bundle"}
        )
        # Safe-by-construction table: only docs (`none`) and web (`web`, `smoke`, `e2e`) narrow;
        # every other glob present in `[tool.tiers.paths]` is a full-tier override repeated across
        # every expensive key (derived dynamically from `cfg.rest_tiers` so a newly added tier key
        # without the exception globs fails immediately).
        assert cfg.paths["none"] == ("docs/**", "**/*.md")
        full_override_globs = set(cfg.paths["integration"])
        assert full_override_globs == {glob for glob, _ in self._FULL_OVERRIDE_SAMPLES}
        web_tiers = {"web", "smoke", "e2e"}
        non_web_tiers = cfg.rest_tiers - web_tiers
        assert non_web_tiers
        for tier_name in sorted(non_web_tiers):
            assert set(cfg.paths[tier_name]) == full_override_globs, tier_name
        for web_tier in sorted(web_tiers):
            assert set(cfg.paths[web_tier]) == full_override_globs | {"web/**"}, web_tier

    @pytest.mark.parametrize(
        ("glob", "sample_path"),
        _FULL_OVERRIDE_SAMPLES,
        ids=[glob for glob, _ in _FULL_OVERRIDE_SAMPLES],
    )
    def test_all_cross_tier_exception_globs_select_all_tiers(
        self, glob: str, sample_path: str
    ) -> None:
        """L4: every cross-tier exception glob under docs/ or web/ selects all_tiers."""
        cfg = tiers.load_tiers_config(_ROOT)
        assert tiers.glob_match(sample_path, glob)
        selection = tiers.select_tiers_for_paths([sample_path], cfg)
        expected = (
            cfg.all_tiers | {"box"}
            if any(tiers.glob_match(sample_path, g) for g in cfg.paths.get("box", ()))
            else cfg.all_tiers
        )
        assert selection.tiers == expected
        assert selection.all_selected is True

    @pytest.mark.parametrize(
        ("paths", "expected"),
        [
            (["README.md", "docs/development/testing.md"], {"unit"}),
            (["docs/api/index.md"], {"unit"}),
            (["web/biome.json"], {"unit", "web", "smoke", "e2e"}),
            (["web/src/lib/fleet/ConsoleHeader.svelte"], {"unit", "web", "smoke", "e2e"}),
            (["web/src/app.html"], {"unit", "web", "smoke", "e2e"}),
            (
                ["web/e2e/fleet.spec.ts", "docs/arch/web_interface_shell.md"],
                {"unit", "web", "smoke", "e2e"},
            ),
            (["web/vendor/arbo-design/README.md"], {"unit", "web", "smoke", "e2e"}),
        ],
    )
    def test_selects_expected_tiers_for_narrowed_paths(
        self, paths: list[str], expected: set[str]
    ) -> None:
        cfg = tiers.load_tiers_config(_ROOT)
        selection = tiers.select_tiers_for_paths(paths, cfg)
        assert selection.tiers == frozenset(expected)
        assert selection.all_selected is False
        assert selection.unknown_files == ()

    @pytest.mark.parametrize(
        "paths",
        [
            # Explicit always_full overrides inside docs/**, **/*.md, and web/**
            ["docs/api/openapi.yaml"],
            ["docs/api/fleet-openapi.yaml"],
            ["deploy/native/README.md"],
            ["web/src/lib/api/schema.d.ts"],
            ["web/src/lib/api/fleet-schema.d.ts"],
            ["web/scripts/e2e-container.mjs"],
            ["web/src/App.svelte", "web/src/lib/api/schema.d.ts"],
            # Default: every other path in the repository selects every tier
            ["crates/silvasonic-dsp/src/spectrogram.rs"],
            ["crates/silvasonic-recorder/src/main.rs"],
            ["Cargo.toml", "Cargo.lock", "crates/silvasonic-dsp/src/lib.rs", "README.md"],
            ["deploy/native/install.py", "tests/unit/test_stage2_installer.py"],
            ["scripts/build_release.py"],
            ["services/bats/Containerfile"],
            ["services/gateway/Containerfile"],
            ["services/birdnet/src/silvasonic/birdnet/v3_downloads.sha256"],
            ["services/api/src/silvasonic/api/app.py"],
            ["packages/core/src/silvasonic/core/database/session.py"],
            ["tests/unit/test_scripts_check.py"],
            ["tests/integration/test_worker_pull_query.py"],
            ["tests/system/test_controller_lifecycle.py"],
            ["tests/smoke/test_native_health.py"],
            ["tests/e2e/test_native_app_on_stack.py"],
            ["contracts/release-manifest/schema.json"],
        ],
    )
    def test_default_and_always_full_paths_select_every_tier(self, paths: list[str]) -> None:
        cfg = tiers.load_tiers_config(_ROOT)
        selection = tiers.select_tiers_for_paths(paths, cfg)
        box_globs = cfg.paths.get("box", ())
        expects_box = any(tiers.glob_match(p, g) for p in paths for g in box_globs)
        expected = cfg.all_tiers | {"box"} if expects_box else cfg.all_tiers
        assert selection.tiers == expected
        assert selection.all_selected is True

    def test_e2e_alone_needs_no_built_images_while_smoke_needs_fleet_only(self) -> None:
        """``e2e`` uses no built project images; ``smoke`` alone needs only ``fleet``."""
        assert tiers.needs_images(frozenset({"unit", "e2e"})) is False
        assert tiers.needs_images(frozenset({"unit", "web", "e2e"})) is False
        assert tiers.needs_images(frozenset({"unit", "web", "smoke", "e2e"})) is True
        assert (
            tiers.needs_full_images(frozenset({"unit", "web", "smoke", "e2e"}), all_selected=False)
            is False
        )
        assert tiers.needs_full_images(frozenset({"unit", "system"}), all_selected=False) is True
        assert tiers.needs_full_images(frozenset({"unit", "images"}), all_selected=False) is True
        assert tiers.needs_full_images(frozenset({"unit"}), all_selected=True) is True
        assert (
            tiers.stage_required("Build Images", frozenset({"unit", "e2e"}), all_selected=False)
            is False
        )
        assert (
            tiers.stage_required("Build Images", frozenset({"unit", "smoke"}), all_selected=False)
            is True
        )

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

    def test_every_containerfile_copy_source_triggers_image_build(self) -> None:
        """Every non-stage ``COPY`` in ``{services,central}/*/Containerfile`` triggers images."""
        cfg = tiers.load_tiers_config(_ROOT)
        containerfiles = sorted(
            [
                *_ROOT.glob("services/*/Containerfile"),
                *_ROOT.glob("central/*/Containerfile"),
            ]
        )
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
                        if not tiers.needs_images(selection.tiers):
                            missing_images.append(
                                f"{cf.relative_to(_ROOT)}: {sample} -> {sorted(selection.tiers)}"
                            )

        assert checked_sources, "Expected to inspect at least one Containerfile COPY source"
        assert not missing_images, (
            "Containerfile COPY sources do not trigger image builds:\n" + "\n".join(missing_images)
        )

    def test_docs_narrowing_has_no_non_unit_or_rust_or_containerfile_readers(self) -> None:
        """Proof (2a): no non-unit test, Rust test, or Containerfile reads unit-only docs."""
        cfg = tiers.load_tiers_config(_ROOT)
        tracked = _tracked_files()
        unit_only = frozenset(cfg.push)
        violations: list[str] = []

        # 1. Non-unit Python tests and shared test utilities
        non_unit_py: list[Path] = []
        for pattern in (
            "tests/integration/**/*.py",
            "tests/system/**/*.py",
            "tests/smoke/**/*.py",
            "tests/e2e/**/*.py",
            "services/*/tests/integration/**/*.py",
            "central/*/tests/integration/**/*.py",
            "packages/*/tests/integration/**/*.py",
            "packages/test-utils/src/**/*.py",
        ):
            non_unit_py.extend(sorted(_ROOT.glob(pattern)))

        for py_file in non_unit_py:
            rel_reader = py_file.relative_to(_ROOT).as_posix()
            for candidate in _extract_python_path_chains(py_file.read_text(encoding="utf-8")):
                if not (candidate.startswith("docs/") or candidate.endswith(".md")):
                    continue
                if candidate not in tracked and not (_ROOT / candidate).exists():
                    continue
                sel = tiers.select_tiers_for_paths([candidate], cfg)
                if sel.tiers == unit_only:
                    violations.append(f"{rel_reader} reads {candidate}, which narrows to unit-only")

        # 2. All Rust sources and tests under crates/
        for rs_file in sorted(_ROOT.glob("crates/**/*.rs")):
            rel_reader = rs_file.relative_to(_ROOT).as_posix()
            for candidate in _extract_rust_repo_paths(rs_file.read_text(encoding="utf-8")):
                resolved = candidate
                if candidate.startswith(".."):
                    resolved = (rs_file.parent / candidate).resolve().relative_to(_ROOT).as_posix()
                if not (resolved.startswith("docs/") or resolved.endswith(".md")):
                    continue
                sel = tiers.select_tiers_for_paths([resolved], cfg)
                if sel.tiers == unit_only or "rust" not in sel.tiers:
                    violations.append(
                        f"{rel_reader} reads {resolved}, which selects {sorted(sel.tiers)}"
                    )

        # 3. Containerfile COPY sources under docs/ or ending in .md
        for cf in sorted(
            [
                *_ROOT.glob("services/*/Containerfile"),
                *_ROOT.glob("central/*/Containerfile"),
            ]
        ):
            rel_reader = cf.relative_to(_ROOT).as_posix()
            for raw_line in cf.read_text(encoding="utf-8").splitlines():
                parts = raw_line.strip().split()
                if not parts or parts[0].upper() != "COPY":
                    continue
                if any(tok.startswith("--from=") for tok in parts[1:]):
                    continue
                for tok in parts[1:-1]:
                    if tok.startswith("--"):
                        continue
                    rel = tok.rstrip("/")
                    if not (rel.startswith("docs/") or rel.endswith(".md")):
                        continue
                    sel = tiers.select_tiers_for_paths([rel], cfg)
                    if sel.tiers == unit_only or not tiers.needs_images(sel.tiers):
                        violations.append(
                            f"{rel_reader} copies {rel}, which selects {sorted(sel.tiers)}"
                        )

        assert not violations, "Docs narrowing violations:\n" + "\n".join(violations)

    def test_web_narrowing_has_no_outside_readers_other_than_always_full(self) -> None:
        """Proof (2b/M1): outside readers of ``web/``, ``web/build``, and web images match."""
        cfg = tiers.load_tiers_config(_ROOT)
        tracked = _tracked_files()
        web_tracked = {p for p in tracked if p.startswith("web/")}
        web_sample_tiers = tiers.select_tiers_for_paths(["web/src/app.html"], cfg).tiers
        violations: list[str] = []

        # 1. Generated API type files under web/ MUST stay 'everything'.
        for gen_types in ("web/src/lib/api/schema.d.ts", "web/src/lib/api/fleet-schema.d.ts"):
            assert gen_types in web_tracked, f"Expected tracked generated types: {gen_types}"
            sel = tiers.select_tiers_for_paths([gen_types], cfg)
            assert sel.all_selected is True, f"{gen_types} must select all tiers"

        # 2. Walk every tracked Python and Rust file outside web/ and tests/e2e/ for tracked web/.
        web_literal_re = re.compile(r"""["'](web/[^"'\s]+)["']""")
        for rel in sorted(tracked):
            if rel.startswith(("web/", "tests/e2e/", "docs/")):
                continue
            path = _ROOT / rel
            if path.suffix not in {".py", ".rs"}:
                continue
            # Unit tests run on every change anyway (unit is always on).
            if rel.startswith("tests/unit/") or "/tests/unit/" in rel:
                continue

            source = path.read_text(encoding="utf-8")
            candidates: set[str] = set()
            if path.suffix == ".py":
                candidates.update(_extract_python_path_chains(source))
            else:
                candidates.update(_extract_rust_repo_paths(source))
            candidates.update(web_literal_re.findall(source))

            for cand in sorted(candidates):
                if cand not in web_tracked:
                    continue
                sel = tiers.select_tiers_for_paths([cand], cfg)
                if not sel.all_selected:
                    violations.append(
                        f"{rel} reads tracked {cand}, which narrows to {sorted(sel.tiers)}"
                    )

        # 3. M1: Any non-unit test reading built `web/build` OR testing a web-embedding image
        #    (`{services,central}/*/Containerfile` with `COPY web/`) must have its tier
        #    selected by `web/**`.
        web_image_services: set[str] = set()
        for cf in sorted(
            [
                *_ROOT.glob("services/*/Containerfile"),
                *_ROOT.glob("central/*/Containerfile"),
            ]
        ):
            for line in cf.read_text(encoding="utf-8").splitlines():
                parts = line.strip().split()
                if (
                    parts
                    and parts[0].upper() == "COPY"
                    and not any(t.startswith("--from=") for t in parts[1:])
                    and any(tok == "web" or tok.startswith("web/") for tok in parts[1:-1])
                ):
                    web_image_services.add(cf.parent.name)
        assert {"gateway", "fleet"} <= web_image_services

        tier_globs: list[tuple[str, str]] = [
            ("integration", "tests/integration/**/*.py"),
            ("integration", "services/*/tests/integration/**/*.py"),
            ("integration", "central/*/tests/integration/**/*.py"),
            ("integration", "packages/*/tests/integration/**/*.py"),
            ("system", "tests/system/**/*.py"),
            ("smoke", "tests/smoke/**/*.py"),
            ("e2e", "tests/e2e/**/*.py"),
        ]
        html_or_asset_re = re.compile(r"(<title>|/_app/immutable/|text/html|console_build)")
        for tier_name, pattern in tier_globs:
            for py_file in sorted(_ROOT.glob(pattern)):
                rel = py_file.relative_to(_ROOT).as_posix()
                source = py_file.read_text(encoding="utf-8")
                chains = _extract_python_path_chains(source)
                reads_web_build = any(
                    c == "web/build" or c.startswith("web/build/") for c in chains
                )
                checks_web_image_ui = (
                    any(f"{svc}_" in source for svc in web_image_services)
                    and html_or_asset_re.search(source) is not None
                )
                if (reads_web_build or checks_web_image_ui) and tier_name not in web_sample_tiers:
                    violations.append(
                        f"{rel} (tier '{tier_name}') verifies built web/ output, "
                        f"but web/** selects only {sorted(web_sample_tiers)}"
                    )

        assert not violations, "Web narrowing outside-reader violations:\n" + "\n".join(violations)

    def test_paths_read_by_rust_tests_select_rust(self) -> None:
        """Guard (H1/M2): every repo path read by ``crates/**/tests/**/*.rs`` selects ``rust``."""
        cfg = tiers.load_tiers_config(_ROOT)
        tracked = _tracked_files()
        checked: list[str] = []
        violations: list[str] = []

        for rs_test in sorted(_ROOT.glob("crates/**/tests/**/*.rs")):
            rel_test = rs_test.relative_to(_ROOT).as_posix()
            for rel_path in _extract_rust_repo_paths(rs_test.read_text(encoding="utf-8")):
                if rel_path == "target" or rel_path.startswith("target/"):
                    continue
                if rel_path.startswith(".."):
                    rel_path = (rs_test.parent / rel_path).resolve().relative_to(_ROOT).as_posix()
                target = _ROOT / rel_path
                if not target.exists():
                    # Non-existent path checked by negative-existence tests (e.g. deploy/recorder)
                    continue
                if target.is_file():
                    samples = [rel_path]
                else:
                    prefix = rel_path.rstrip("/") + "/"
                    samples = sorted(p for p in tracked if p.startswith(prefix))
                for sample in samples:
                    checked.append(sample)
                    sel = tiers.select_tiers_for_paths([sample], cfg)
                    if "rust" not in sel.tiers:
                        violations.append(
                            f"{rel_test} reads {sample}, which misses 'rust' "
                            f"(got {sorted(sel.tiers)})"
                        )

        assert "deploy/native/systemd/silvasonic-recorder@.service" in checked
        assert "deploy/native/README.md" in checked
        assert "services/bats/src/silvasonic/bats/golden/golden_bsgbat_r1.json" in checked
        assert not violations, "Rust test reader tier gaps:\n" + "\n".join(violations)

    def test_services_imported_by_e2e_tests_select_e2e(self) -> None:
        """Guard (M1): every ``silvasonic.<pkg>`` imported by ``tests/e2e/`` selects ``e2e``."""
        cfg = tiers.load_tiers_config(_ROOT)
        tracked = _tracked_files()
        imported_pkgs: set[str] = set()

        for py_file in sorted(_ROOT.glob("tests/e2e/**/*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    parts = node.module.split(".")
                    if len(parts) >= 2 and parts[0] == "silvasonic":
                        imported_pkgs.add(parts[1])
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        parts = alias.name.split(".")
                        if len(parts) >= 2 and parts[0] == "silvasonic":
                            imported_pkgs.add(parts[1])

        assert {"birdnet", "controller", "processor"} <= imported_pkgs

        violations: list[str] = []
        checked: list[str] = []
        for pkg in sorted(imported_pkgs):
            slug = pkg.replace("_", "-")
            roots = [
                f"services/{slug}/src/",
                f"packages/{slug}/src/",
            ]
            matched_files = [p for p in tracked if any(p.startswith(r) for r in roots)]
            assert matched_files, f"No tracked source files found for silvasonic.{pkg}"
            sample = sorted(matched_files)[0]
            checked.append(sample)
            sel = tiers.select_tiers_for_paths([sample], cfg)
            if "e2e" not in sel.tiers:
                violations.append(
                    f"tests/e2e imports silvasonic.{pkg}, but {sample} misses 'e2e' "
                    f"(got {sorted(sel.tiers)})"
                )

        assert checked
        assert not violations, "E2E import tier gaps:\n" + "\n".join(violations)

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
                "web/src/routes/+page.svelte": "<main>hi</main>\n",
                "docs/arch/web_interface_shell.md": "# docs\n",
            },
        )
        selection = tiers.resolve_change_tiers(base=base, head="HEAD", config=cfg, cwd=repo)
        assert selection.tiers == frozenset({"unit", "web", "smoke", "e2e"})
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

    @pytest.mark.parametrize("annotated", [False, True], ids=["lightweight", "annotated"])
    def test_local_tag_at_head_selects_all_tiers_without_github_ref(
        self, tmp_path: Path, annotated: bool
    ) -> None:
        """L2: checked-out local Git tags select all tiers even when ``GITHUB_REF`` is unset."""
        cfg = tiers.load_tiers_config(_ROOT)
        repo, base = _init_repo(tmp_path)
        _commit_files(repo, {"docs/development/notes.md": "hello\n"})
        if annotated:
            _git(repo, "tag", "-a", "v0.9.5", "-m", "release v0.9.5")
        else:
            _git(repo, "tag", "v0.9.5")
        _git(repo, "checkout", "-q", "v0.9.5")

        selection = tiers.resolve_change_tiers(
            base=base,
            head="HEAD",
            ref="",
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

    def test_ci_skips_expensive_stages_for_docs_only_change(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import patch

        import ci

        repo, base = _init_repo(tmp_path)
        _commit_files(repo, {"docs/development/notes.md": "# notes\n"})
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
            patch.object(tiers, "tags_at_commit", return_value=()),
            patch.object(tiers, "changed_paths", return_value=("docs/development/notes.md",)),
            patch("pipeline.run_pipeline", side_effect=fake_pipeline),
        ):
            ci.main([])

        skipped = captured["skipped"]
        assert isinstance(skipped, dict)
        assert "Unit Tests" not in skipped
        assert "Ruff Lint" not in skipped
        # L5: `just ci` always runs `check --full`, including Containerfile Lint.
        assert "Containerfile Lint" not in skipped
        for should_skip in (
            "Rust Static",
            "Web Gate",
            "Rust Tests",
            "Integration Tests",
            "Clear",
            "Build Images",
            "Build Recorder",
            "System Tests",
            "Smoke Tests",
            "E2E Tests",
        ):
            assert skipped.get(should_skip) == tiers.SKIP_REASON_NO_PATH, should_skip

    def test_ci_runs_build_images_smoke_and_e2e_for_web_src_without_integration_or_system(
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
            patch.object(tiers, "tags_at_commit", return_value=()),
            patch.object(tiers, "changed_paths", return_value=("web/src/App.svelte",)),
            patch("pipeline.run_pipeline", side_effect=fake_pipeline),
        ):
            ci.main([])

        skipped = captured["skipped"]
        assert isinstance(skipped, dict)
        for must_run in (
            "Containerfile Lint",
            "Ruff Lint",
            "Unit Tests",
            "Web Gate",
            "Clear",
            "Build Images",
            "Build Recorder",
            "Smoke Tests",
            "E2E Tests",
        ):
            assert must_run not in skipped, must_run
        for must_skip in (
            "Integration Tests",
            "Rust Static",
            "Rust Tests",
            "System Tests",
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

    def test_ci_runs_all_stages_when_head_is_at_local_tag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L2: ``just ci`` with ``TIERS_BASE`` on a local annotated tag runs all stages."""
        from unittest.mock import patch

        import ci

        repo, _ = _init_repo(tmp_path)
        base = _commit_files(
            repo,
            {"pyproject.toml": (_ROOT / "pyproject.toml").read_text(encoding="utf-8")},
            msg="chore: add pyproject",
        )
        _commit_files(repo, {"docs/development/notes.md": "# notes\n"}, msg="docs: edit")
        _git(repo, "tag", "-a", "v0.9.5", "-m", "release v0.9.5")
        _git(repo, "checkout", "-q", "v0.9.5")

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
            patch.object(ci, "PROJECT_ROOT", repo),
            patch.object(ci, "ensure_initialized"),
            patch.object(ci, "configure_podman_env"),
            patch("pipeline.run_pipeline", side_effect=fake_pipeline),
        ):
            ci.main([])

        assert captured["skipped"] == {}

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

    def test_testing_md_ci_stage_table_matches_ci_main_stages(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L2: ``docs/development/testing.md`` §6 lists every ``scripts/ci.py`` stage in order."""
        from unittest.mock import patch

        import ci

        monkeypatch.delenv("TIERS_BASE", raising=False)
        monkeypatch.delenv("GITHUB_REF", raising=False)
        actual_stages: list[str] = []

        def capture_stages(all_stages: list[tuple[str, object]], **_kwargs: object) -> bool:
            actual_stages.extend(name for name, _ in all_stages)
            return True

        with (
            patch.object(ci, "ensure_initialized"),
            patch.object(ci, "configure_podman_env"),
            patch("pipeline.run_pipeline", side_effect=capture_stages),
        ):
            ci.main([])

        doc_text = (_ROOT / "docs" / "development" / "testing.md").read_text(encoding="utf-8")
        section_start = doc_text.index("## 6. `ci` Pipeline Stages")
        table_lines = doc_text[section_start:].splitlines()
        doc_stages: list[str] = []
        in_table = False
        for line in table_lines:
            stripped = line.strip()
            if stripped.startswith("| Stage Name"):
                in_table = True
                continue
            if not in_table:
                continue
            if not stripped.startswith("|"):
                break
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if not cells or set(cells[0]) <= {"-", " "}:
                continue
            doc_stages.append(cells[0])

        assert doc_stages == actual_stages


@pytest.mark.unit
class TestRestPipelineSubprocessArgv:
    """Exact subprocess argv emitted by full-job stages and ``start`` (selected vs unselected).

    Guards against ``scripts/ci.py`` CLI flags (``--mode rest``, ``--full``, ``--base``)
    leaking via ``sys.argv`` into in-process stage helpers such as ``build.main()``
    or ``clear.main()``.
    """

    @staticmethod
    def _expected_build_compose_argvs() -> list[list[str]]:
        prefix = [
            "podman-compose",
            "--podman-run-args=--oom-score-adj=300",
            "-f",
            "compose.yml",
        ]
        return [
            [*prefix, "build", "controller"],
            [*prefix, "build", "database-migrate"],
            [*prefix, "build", "processor"],
            [*prefix, "build", "api"],
            [*prefix, "--profile", "fleet", "build", "fleet-agent"],
            [*prefix, "--profile", "managed", "build", "birdnet"],
            [*prefix, "--profile", "managed", "build", "bats"],
        ]

    @staticmethod
    def _run_rest_with_spies(
        monkeypatch: pytest.MonkeyPatch,
        *,
        changed: tuple[str, ...],
        ci_argv: list[str],
    ) -> dict[str, Any]:
        import sys
        from unittest.mock import patch

        import build
        import ci
        import clear
        import compose as compose_mod
        import rust_gate

        monkeypatch.setattr(sys, "argv", ["scripts/ci.py", *ci_argv])
        monkeypatch.setenv("TIERS_BASE", "a" * 40)
        monkeypatch.delenv("GITHUB_REF", raising=False)
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("SILVASONIC_WEB_GATE", "skip")
        monkeypatch.delenv("SILVASONIC_FLEET_URL", raising=False)
        monkeypatch.delenv("SILVASONIC_DEVELOPMENT_MODE", raising=False)
        monkeypatch.delenv(build.BUILD_ID_VAR, raising=False)
        monkeypatch.delenv(build.BUILT_SERVICES_VAR, raising=False)

        recorded: dict[str, Any] = {
            "compose_cmds": [],
            "podman_build_cmds": [],
            "recorder_cmds": [],
            "capped_by_stage": {},
            "clear_dry_runs": [],
            "built_services_env": None,
        }

        def fake_compose_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            recorded["compose_cmds"].append(list(cmd))
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        def fake_build_subprocess(
            cmd: list[str], **_kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["podman", "build"]:
                recorded["podman_build_cmds"].append(list(cmd))
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        def fake_rust_capped(
            cmd: list[str], *, stage: str, **_kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            if stage == "Build Recorder":
                recorded["recorder_cmds"].append(list(cmd))
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        def fake_ci_capped(
            cmd: list[str], *, stage: str, **_kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            recorded["capped_by_stage"].setdefault(stage, []).append(list(cmd))
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        def fake_quarantine(*, dry_run: bool = False) -> None:
            recorded["clear_dry_runs"].append(dry_run)

        def fake_remove_caches(*, dry_run: bool = False) -> None:
            recorded["clear_dry_runs"].append(dry_run)

        patches = (
            patch.object(ci, "ensure_initialized"),
            patch.object(ci, "configure_podman_env"),
            patch.object(ci, "configure_blas_env"),
            patch.object(ci, "configure_test_tmpdir"),
            patch.object(ci, "_stage_dep_audit"),
            patch.object(ci, "_stage_containerfile_lint"),
            patch.object(tiers, "tags_at_commit", return_value=()),
            patch.object(tiers, "changed_paths", return_value=changed),
            patch.object(clear, "quarantine_root", side_effect=fake_quarantine),
            patch.object(clear, "remove_cache_dirs", side_effect=fake_remove_caches),
            patch.object(build, "ensure_initialized"),
            patch.object(build.subprocess, "run", side_effect=fake_build_subprocess),
            patch.object(compose_mod.shutil, "which", return_value="/usr/bin/podman-compose"),
            patch.object(compose_mod, "load_env_value", return_value=None),
            patch.object(compose_mod, "prepare_runtime_dir", return_value=Path("/tmp/rt")),
            patch.object(compose_mod, "prepare_network_helper_dir", return_value=Path("/tmp/nh")),
            patch.object(compose_mod, "prepare_workspace_dirs"),
            patch.object(compose_mod, "run_command", side_effect=fake_compose_run),
            patch.object(rust_gate, "find_tool", return_value="/usr/bin/cargo"),
            patch.object(rust_gate, "run_capped", side_effect=fake_rust_capped),
            patch.object(ci, "run_capped", side_effect=fake_ci_capped),
        )
        with contextlib.ExitStack() as stack:
            for ctx in patches:
                stack.enter_context(ctx)
            ci.main(ci_argv)

        recorded["built_services_env"] = os.environ.get(build.BUILT_SERVICES_VAR)
        recorded["build_id_env"] = os.environ.get(build.BUILD_ID_VAR)
        return recorded

    @pytest.mark.parametrize(
        "ci_argv",
        [["--mode", "rest"], ["--mode", "rest", "--full"]],
        ids=["mode-rest", "mode-rest-full"],
    )
    def test_selected_full_job_stages_emit_exact_argv_without_ci_flag_leak(
        self, monkeypatch: pytest.MonkeyPatch, ci_argv: list[str]
    ) -> None:
        """Selected rest stages pass exact expected argv for build, recorder, system, smoke, e2e."""
        import build
        import test as test_mod

        rec = self._run_rest_with_spies(
            monkeypatch,
            changed=("services/api/src/silvasonic/api/app.py",),
            ci_argv=ci_argv,
        )

        # Build Images: exact compose build commands + fleet server podman build (no --mode/--full)
        assert rec["compose_cmds"] == self._expected_build_compose_argvs()
        build_id = rec["build_id_env"]
        assert isinstance(build_id, str) and len(build_id) == 32
        assert rec["podman_build_cmds"] == [
            [
                "podman",
                "build",
                "--tag",
                build.FLEET_SERVER_IMAGE,
                "--file",
                build.FLEET_SERVER_CONTAINERFILE,
                "--label",
                f"{build.BUILD_LABEL}={build_id}",
                ".",
            ]
        ]
        assert rec["built_services_env"] == (
            "controller,database-migrate,processor,api,fleet-agent,birdnet,bats,fleet"
        )

        # Build Recorder
        assert rec["recorder_cmds"] == [
            ["/usr/bin/cargo", "build", "--bin", "silvasonic-recorder", "--locked"]
        ]

        # Integration, System, Smoke, E2E exact pytest argvs
        assert rec["capped_by_stage"]["Integration Tests"] == [
            [
                *test_mod.cmd_integration(),
                f"--junitxml={_ROOT / '.tmp/junit_integration_tests.xml'}",
            ]
        ]
        assert rec["capped_by_stage"]["System Tests"] == [
            [
                *test_mod.cmd_system(),
                f"--junitxml={_ROOT / '.tmp/junit_system_tests.xml'}",
            ]
        ]
        assert rec["capped_by_stage"]["Smoke Tests"] == [
            [
                *test_mod.cmd_smoke(),
                f"--junitxml={_ROOT / '.tmp/junit_smoke_tests.xml'}",
            ]
        ]
        assert rec["capped_by_stage"]["E2E Tests"] == [test_mod.cmd_e2e()]

        # Clear ran with dry_run=False
        assert rec["clear_dry_runs"] == [False, False]

    def test_unselected_docs_only_emits_no_stage_subprocesses(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Unselected docs-only change skips build, recorder, int, system, smoke, and e2e."""
        rec = self._run_rest_with_spies(
            monkeypatch,
            changed=("docs/development/notes.md",),
            ci_argv=["--mode", "rest"],
        )
        assert rec["compose_cmds"] == []
        assert rec["podman_build_cmds"] == []
        assert rec["recorder_cmds"] == []
        assert rec["capped_by_stage"] == {}
        assert rec["clear_dry_runs"] == []

    def test_web_only_selected_vs_unselected_emits_exact_argv_for_smoke_and_e2e_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Web-only builds only ``fleet`` (no station images) and runs recorder/smoke/e2e."""
        import build
        import test as test_mod

        rec = self._run_rest_with_spies(
            monkeypatch,
            changed=("web/src/routes/+page.svelte",),
            ci_argv=["--mode", "rest"],
        )
        assert rec["compose_cmds"] == []
        build_id = rec["build_id_env"]
        assert isinstance(build_id, str) and len(build_id) == 32
        assert rec["podman_build_cmds"] == [
            [
                "podman",
                "build",
                "--tag",
                build.FLEET_SERVER_IMAGE,
                "--file",
                build.FLEET_SERVER_CONTAINERFILE,
                "--label",
                f"{build.BUILD_LABEL}={build_id}",
                ".",
            ]
        ]
        assert rec["built_services_env"] == "fleet"
        assert rec["recorder_cmds"] == [
            ["/usr/bin/cargo", "build", "--bin", "silvasonic-recorder", "--locked"]
        ]
        assert "Integration Tests" not in rec["capped_by_stage"]
        assert "System Tests" not in rec["capped_by_stage"]
        assert rec["capped_by_stage"]["Smoke Tests"] == [
            [
                *test_mod.cmd_smoke(),
                f"--junitxml={_ROOT / '.tmp/junit_smoke_tests.xml'}",
            ]
        ]
        assert rec["capped_by_stage"]["E2E Tests"] == [test_mod.cmd_e2e()]

    def test_clear_stage_never_inherits_dry_run_from_sys_argv(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``_stage_clear`` calls ``clear.main(dry_run=False)`` regardless of ``sys.argv``."""
        import sys
        from unittest.mock import patch

        import ci
        import clear

        monkeypatch.setattr(sys, "argv", ["scripts/ci.py", "--dry-run"])
        seen: list[bool] = []
        with (
            patch.object(
                clear, "quarantine_root", side_effect=lambda *, dry_run=False: seen.append(dry_run)
            ),
            patch.object(
                clear,
                "remove_cache_dirs",
                side_effect=lambda *, dry_run=False: seen.append(dry_run),
            ),
        ):
            ci._stage_clear()
        assert seen == [False, False]

    def test_start_script_emits_exact_compose_up_argv_regardless_of_sys_argv(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``scripts/start.py`` hands exact ``compose up -d`` argv and ignores ``sys.argv``."""
        import sys
        from unittest.mock import patch

        import compose as compose_mod
        import start

        monkeypatch.setattr(sys, "argv", ["scripts/start.py", "--mode", "rest"])
        monkeypatch.delenv("SILVASONIC_FLEET_URL", raising=False)
        monkeypatch.delenv("SILVASONIC_DEVELOPMENT_MODE", raising=False)

        cmds: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            cmds.append(list(cmd))
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        with (
            patch.object(start, "ensure_initialized"),
            patch.object(start, "ensure_gateway_credentials"),
            patch.object(compose_mod.shutil, "which", return_value="/usr/bin/podman-compose"),
            patch.object(compose_mod, "load_env_value", return_value=None),
            patch.object(compose_mod, "prepare_runtime_dir", return_value=Path("/tmp/rt")),
            patch.object(compose_mod, "prepare_network_helper_dir", return_value=Path("/tmp/nh")),
            patch.object(compose_mod, "prepare_workspace_dirs"),
            patch.object(compose_mod, "run_command", side_effect=fake_run),
        ):
            start.main()

        assert cmds == [
            [
                "podman-compose",
                "--podman-run-args=--oom-score-adj=300",
                "-f",
                "compose.yml",
                "up",
                "-d",
            ]
        ]
