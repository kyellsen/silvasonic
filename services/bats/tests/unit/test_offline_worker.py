"""Offline-worker invariants for Bats (ADR-0042 §2.10, S6-2).

Species portrait enrichment runs solely in ``silvasonic-processor.service``.
Bats runs under ``PrivateNetwork=yes`` and ``IPAddressDeny=any`` and must
never import ``httpx`` or ``EnrichmentTask`` or attempt outbound HTTP calls,
while continuing to insert ``species`` rows via ``register_species`` so the
Processor can enrich them.
"""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import patch

import pytest
from silvasonic.bats import service as bats_service_module
from silvasonic.bats.service import BatsService

_FORBIDDEN_MODULES = ("httpx", "silvasonic.core.enrichment")
_FORBIDDEN_NAMES = frozenset({"httpx", "EnrichmentTask", "wiki_enricher"})


def _find_forbidden_imports(src_root: Path) -> list[str]:
    """Return ``<file>:<symbol>`` for any HTTP or enrichment import under *src_root*."""
    py_files = sorted(src_root.rglob("*.py"))
    assert py_files, f"No Python files found under {src_root}"

    violations: list[str] = []
    for py_file in py_files:
        rel = py_file.relative_to(src_root)
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if any(
                        alias.name == mod or alias.name.startswith(f"{mod}.")
                        for mod in _FORBIDDEN_MODULES
                    ):
                        violations.append(f"{rel}:{alias.name}")
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if any(module == mod or module.startswith(f"{mod}.") for mod in _FORBIDDEN_MODULES):
                    violations.append(f"{rel}:{module}")
                for alias in node.names:
                    if alias.name in _FORBIDDEN_NAMES:
                        violations.append(f"{rel}:{module}.{alias.name}")
    return violations


@pytest.mark.unit
class TestBatsOfflineWorker:
    """R3 / S6-2: Bats is strictly offline and owns no EnrichmentTask."""

    def test_bats_src_has_zero_http_or_enrichment_imports(self) -> None:
        """Static AST check: zero imports of httpx or EnrichmentTask in services/bats/src."""
        src_root = Path(bats_service_module.__file__).resolve().parent
        assert _find_forbidden_imports(src_root) == []

    def test_bats_service_has_no_enrichment_task(self, tmp_path: Path) -> None:
        """BatsService does not instantiate an EnrichmentTask."""
        with patch.dict(
            "os.environ",
            {
                "SILVASONIC_INSTANCE_ID": "test-bats-offline",
                "SILVASONIC_WORKSPACE_DIR": str(tmp_path / "bats"),
                "SILVASONIC_RECORDINGS_DIR": str(tmp_path / "recorder"),
                "SILVASONIC_BATS_MODEL_DIR": str(tmp_path / "models"),
            },
        ):
            svc = BatsService()

        assert not hasattr(svc, "enrichment")

    def test_ast_checker_catches_dynamic_lazy_and_importlib_http_imports(
        self, tmp_path: Path
    ) -> None:
        """L4: AST checker catches ``_LAZY_IMPORTS`` and ``importlib.import_module`` HTTP refs."""
        bad_file = tmp_path / "bad_worker.py"
        bad_file.write_text(
            (
                "import importlib\n"
                "_LAZY_IMPORTS: dict[str, tuple[str, str]] = {\n"
                '    "client": ("httpx", "AsyncClient"),\n'
                '    "task": ("silvasonic.core.enrichment.enrichment_task", "EnrichmentTask"),\n'
                "}\n"
                "def f():\n"
                '    return importlib.import_module("httpx")\n'
            ),
            encoding="utf-8",
        )
        violations = _find_forbidden_imports(tmp_path)
        assert any("httpx" in v for v in violations), violations
        assert any("EnrichmentTask" in v or "enrichment" in v for v in violations), violations
        assert len(violations) >= 3, violations
