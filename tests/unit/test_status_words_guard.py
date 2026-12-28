"""Contract and static-AST guard for typed service-status words (R1, R2).

Verifies that:
1. ``silvasonic.core.schemas.status`` defines the closed component-name enum,
   per-component ``state`` enum, typed ``ComponentHealth`` / ``ServiceHealth``,
   and typed ``AnalysisMeta`` / ``ServiceMeta``, and that
   ``contracts/service-status/schema.json`` exports all of them within major
   version 1.
2. Readers understand both the typed ``state`` field and legacy ``details``
   words from the previous release, with the legacy reader marked with the
   release that may remove it.
3. Processor, BirdNET, bats (and ``packages/analysis``), Controller, Station
   API, and fleet-agent import those typed symbols and never write or read
   component names, component state words, or ``meta.analysis`` counter keys
   as string literals.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SERVICE_STATUS_SCHEMA = ROOT / "contracts" / "service-status" / "schema.json"

#: Source trees governed by the no-literal guard.
GOVERNED_TREES: tuple[Path, ...] = (
    ROOT / "services" / "processor" / "src",
    ROOT / "services" / "birdnet" / "src",
    ROOT / "services" / "bats" / "src",
    ROOT / "packages" / "analysis" / "src",
    ROOT / "services" / "controller" / "src",
    ROOT / "services" / "api" / "src",
    ROOT / "services" / "fleet-agent" / "src",
)

#: Services required to import typed status definitions from ``silvasonic.core.schemas.status``.
REQUIRED_IMPORTERS: dict[str, Path] = {
    "processor": ROOT / "services" / "processor" / "src",
    "birdnet": ROOT / "services" / "birdnet" / "src",
    "bats": ROOT / "services" / "bats" / "src",
    "controller": ROOT / "services" / "controller" / "src",
    "api": ROOT / "services" / "api" / "src",
}

#: Bare state words that must be expressed via ``ComponentHealthState``, not ``details`` literals.
FORBIDDEN_STATE_LITERALS: frozenset[str] = frozenset(
    {
        "idle",
        "running",
        "starting",
        "stopped",
        "failed",
        "polling",
        "state: disabled",
        "state: outside_window",
    }
)

#: ``meta.analysis`` counter field names that must go through ``AnalysisMeta``.
ANALYSIS_COUNTER_LITERALS: frozenset[str] = frozenset(
    {
        "backlog_pending",
        "total_analyzed",
        "total_detections",
        "total_errors",
        "avg_inference_ms",
        "total_silent",
        "total_skipped",
        "windows_total",
        "windows_active",
    }
)

#: ``meta.analysis`` key and counter field names that must go through ``AnalysisMeta``.
ANALYSIS_META_LITERALS: frozenset[str] = frozenset({"analysis"}) | ANALYSIS_COUNTER_LITERALS

#: Receiver name tokens indicating a health/component mapping.
_HEALTH_CONTAINER_TOKENS: tuple[str, ...] = ("health", "component", "parts", "beat", "status")

#: Receiver name tokens indicating a heartbeat ``meta`` mapping.
_META_CONTAINER_TOKENS: tuple[str, ...] = ("meta", "beat", "status", "payload")

#: Legacy / component-health state words that must never appear in literal comparisons.
_LEGACY_OR_IDLE_COMPARE_LITERALS: frozenset[str] = frozenset(
    {"idle", "polling", "state: disabled", "state: outside_window"}
)


def _health_component_literals() -> frozenset[str]:
    from silvasonic.core.schemas.status import HealthComponent

    return frozenset(member.value for member in HealthComponent)


def find_status_word_literal_violations(rel: Path, source: str) -> list[str]:
    """Scan Python source AST for hardcoded status component, state, or analysis-meta literals."""
    component_literals = _health_component_literals()
    tree = ast.parse(source, filename=str(rel))
    violations: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func_name = (
                node.func.attr
                if isinstance(node.func, ast.Attribute)
                else (node.func.id if isinstance(node.func, ast.Name) else None)
            )
            if func_name in {"update_status", "hold_unhealthy", "report_condition"}:
                if node.args and (lit := _str_literal(node.args[0])) is not None:
                    violations.append(
                        f"{rel}:{node.lineno}: literal component name {lit!r} in {func_name}()"
                    )
                for kw in node.keywords:
                    if kw.arg == "component" and (lit := _str_literal(kw.value)) is not None:
                        violations.append(
                            f"{rel}:{node.lineno}: literal component={lit!r} in {func_name}()"
                        )
                    if kw.arg == "state" and (lit := _str_literal(kw.value)) is not None:
                        violations.append(
                            f"{rel}:{node.lineno}: literal state={lit!r} in {func_name}()"
                        )
                    if (
                        kw.arg == "details"
                        and (lit := _str_literal(kw.value)) in FORBIDDEN_STATE_LITERALS
                    ):
                        violations.append(
                            f"{rel}:{node.lineno}: literal state word {lit!r} in details="
                        )
                if (
                    func_name == "update_status"
                    and len(node.args) >= 3
                    and (lit := _str_literal(node.args[2])) in FORBIDDEN_STATE_LITERALS
                ):
                    violations.append(
                        f"{rel}:{node.lineno}: literal state word {lit!r} "
                        "as details in update_status()"
                    )

            # set_activity("idle" / "running" / ...) and _report*(..., "polling" / ...)
            if (
                func_name == "set_activity"
                and node.args
                and (lit := _str_literal(node.args[0])) in FORBIDDEN_STATE_LITERALS
            ):
                violations.append(
                    f"{rel}:{node.lineno}: literal state word {lit!r} in set_activity()"
                )
            if func_name is not None and func_name.startswith("_report"):
                for arg in node.args:
                    if (lit := _str_literal(arg)) in FORBIDDEN_STATE_LITERALS:
                        violations.append(
                            f"{rel}:{node.lineno}: literal state word {lit!r} in {func_name}()"
                        )
                for kw in node.keywords:
                    if (
                        kw.arg in {"details", "state"}
                        and (lit := _str_literal(kw.value)) in FORBIDDEN_STATE_LITERALS
                    ):
                        violations.append(
                            f"{rel}:{node.lineno}: literal state word {lit!r} "
                            f"for {kw.arg}= in {func_name}()"
                        )

            # Mapping .get(...) lookups on health/component/parts or meta containers
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                and node.args
                and (lit := _str_literal(node.args[0])) is not None
            ):
                recv = ast.unparse(node.func.value).lower()
                if lit in component_literals and any(t in recv for t in _HEALTH_CONTAINER_TOKENS):
                    violations.append(
                        f"{rel}:{node.lineno}: literal component name {lit!r} in {recv}.get()"
                    )
                if lit in ANALYSIS_COUNTER_LITERALS or (
                    lit == "analysis" and any(t in recv for t in _META_CONTAINER_TOKENS)
                ):
                    violations.append(
                        f"{rel}:{node.lineno}: literal analysis meta key {lit!r} in {recv}.get()"
                    )

        # Subscript lookups: components["indexer"], meta["analysis"]["total_analyzed"]
        elif isinstance(node, ast.Subscript) and (lit := _str_literal(node.slice)) is not None:
            recv = ast.unparse(node.value).lower()
            if lit in component_literals and any(t in recv for t in _HEALTH_CONTAINER_TOKENS):
                violations.append(
                    f"{rel}:{node.lineno}: literal component name {lit!r} in {recv}[...]"
                )
            if lit in ANALYSIS_COUNTER_LITERALS or (
                lit == "analysis" and any(t in recv for t in _META_CONTAINER_TOKENS)
            ):
                violations.append(
                    f"{rel}:{node.lineno}: literal analysis meta key {lit!r} in {recv}[...]"
                )

        # Dict literals writing meta.analysis counters in any function
        elif isinstance(node, ast.Dict):
            for key, val in zip(node.keys, node.values, strict=True):
                if (lit := _str_literal(key)) is None:
                    continue
                if lit in ANALYSIS_COUNTER_LITERALS:
                    violations.append(
                        f"{rel}:{node.lineno}: literal analysis counter key {lit!r} in dict"
                    )
                elif lit == "analysis" and isinstance(val, ast.Dict):
                    violations.append(
                        f"{rel}:{node.lineno}: literal 'analysis' dict payload; use AnalysisMeta"
                    )

        # Comparisons against health details or component idle/legacy state words
        elif isinstance(node, ast.Compare):
            left_expr = ast.unparse(node.left).lower()
            for comp in node.comparators:
                if (lit := _str_literal(comp)) is None:
                    continue
                if ("detail" in left_expr and lit in FORBIDDEN_STATE_LITERALS) or (
                    "state" in left_expr and lit in _LEGACY_OR_IDLE_COMPARE_LITERALS
                ):
                    violations.append(
                        f"{rel}:{node.lineno}: literal state word {lit!r} compared with {left_expr}"
                    )

    return violations


def _str_literal(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _python_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)


def _imports_status_schema(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "silvasonic.core.schemas.status":
            return True
    return False


@pytest.mark.unit
class TestTypedStatusSchemaAndExport:
    """R1 & R2: typed status words exist in core and export into contracts/service-status."""

    def test_core_exports_typed_status_models_and_enums(self) -> None:
        from silvasonic.core.schemas import status

        assert hasattr(status, "HealthComponent")
        assert hasattr(status, "ComponentHealthState")
        assert hasattr(status, "ComponentHealth")
        assert hasattr(status, "ServiceHealth")
        assert hasattr(status, "AnalysisMeta")
        assert hasattr(status, "ServiceMeta")
        assert hasattr(status, "ANALYSIS_META_KEY")

        schema = json.loads(SERVICE_STATUS_SCHEMA.read_text(encoding="utf-8"))
        assert schema["x-contract-version"].startswith("1.")
        defs = schema.get("$defs", {})
        for def_name in (
            "HealthComponent",
            "ComponentHealthState",
            "ComponentHealth",
            "ServiceHealth",
            "AnalysisMeta",
            "ServiceMeta",
            "RecorderStatus",
        ):
            assert def_name in defs, f"{def_name} missing from contracts/service-status/schema.json"

    def test_station_api_reads_typed_state_and_marks_legacy_details_removal(self) -> None:
        from silvasonic.api import modules, station_status
        from silvasonic.core.schemas.status import (
            AnalysisMeta,
            ComponentHealth,
            ComponentHealthState,
            ServiceMeta,
        )

        # Typed state wins regardless of human-readable details text.
        assert (
            station_status.part_state(
                ComponentHealth(
                    healthy=True,
                    details="waiting for next tick",
                    state=ComponentHealthState.IDLE,
                )
            )
            == "idle"
        )
        assert (
            station_status.part_state(
                ComponentHealth(
                    healthy=True,
                    details="switched off by module setting",
                    state=ComponentHealthState.STOPPED,
                )
            )
            == "stopped"
        )
        assert (
            station_status.part_state(
                ComponentHealth(
                    healthy=True,
                    details="loading weights",
                    state=ComponentHealthState.STARTING,
                )
            )
            == "starting"
        )

        # Legacy status from the release before (no state field) still maps via details (R2).
        assert (
            station_status.part_state(ComponentHealth(healthy=True, details="idle", state=None))
            == "idle"
        )
        assert (
            station_status.part_state(
                ComponentHealth(healthy=True, details="state: outside_window", state=None)
            )
            == "idle"
        )
        assert (
            station_status.part_state(
                ComponentHealth(healthy=True, details="state: disabled", state=None)
            )
            == "stopped"
        )

        # The legacy details fallback is marked with the release that may remove it.
        remove_in = getattr(station_status, "LEGACY_DETAILS_REMOVE_IN", None)
        assert isinstance(remove_in, str) and remove_in.startswith("v")

        # Analyzer activity reads typed ServiceMeta.analysis cleanly.
        activity = modules.analyzer_activity(
            ServiceMeta(
                analysis=AnalysisMeta(
                    backlog_pending=3,
                    total_analyzed=12,
                    total_detections=5,
                    total_errors=1,
                    avg_inference_ms=42.5,
                )
            ),
            pending_count=3,
        )
        assert activity.pending_count == 3
        assert activity.processed_count == 12
        assert activity.error_count == 1
        assert activity.average_duration_ms == 42.5


@pytest.mark.unit
class TestNoStatusWordLiteralsInServices:
    """R1: services import typed status words and never hardcode them as literals."""

    def test_required_services_import_typed_status_schema(self) -> None:
        missing: list[str] = []
        for name, root in REQUIRED_IMPORTERS.items():
            if not any(
                _imports_status_schema(ast.parse(path.read_text(encoding="utf-8")))
                for path in _python_files(root)
            ):
                missing.append(name)
        assert missing == [], f"Services not importing silvasonic.core.schemas.status: {missing}"

    def test_no_literal_component_names_or_state_words_in_health_calls(self) -> None:
        violations: list[str] = []
        for root in GOVERNED_TREES:
            for path in _python_files(root):
                rel = path.relative_to(ROOT)
                violations.extend(
                    find_status_word_literal_violations(rel, path.read_text(encoding="utf-8"))
                )

        assert violations == [], "Forbidden status word literals found:\n" + "\n".join(violations)

    def test_no_literal_analysis_meta_keys_in_meta_writers_or_readers(self) -> None:
        targets = (
            ROOT / "services" / "birdnet" / "src" / "silvasonic" / "birdnet" / "service.py",
            ROOT / "services" / "bats" / "src" / "silvasonic" / "bats" / "service.py",
            ROOT / "services" / "api" / "src" / "silvasonic" / "api" / "modules.py",
        )
        violations: list[str] = []
        for path in targets:
            rel = path.relative_to(ROOT)
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(rel))
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name in {
                    "get_extra_meta",
                    "analyzer_activity",
                }:
                    for inner in ast.walk(node):
                        if (
                            isinstance(inner, ast.Constant)
                            and isinstance(inner.value, str)
                            and inner.value in ANALYSIS_META_LITERALS
                        ):
                            violations.append(
                                f"{rel}:{inner.lineno}: literal analysis meta key "
                                f"{inner.value!r} in {node.name}()"
                            )

        assert violations == [], "Forbidden meta.analysis literals found:\n" + "\n".join(violations)

    def test_station_status_processor_parts_and_sync_use_health_component_enum(self) -> None:
        from silvasonic.api import station_status
        from silvasonic.core.schemas.status import HealthComponent

        assert all(isinstance(key, HealthComponent) for key in station_status.PROCESSOR_PARTS)

    def test_guard_catches_all_seeded_bypass_patterns(self) -> None:
        """L2: AST guard catches every literal read/write shape, not only three call names."""
        seeded_cases = {
            "parts_get": 'x = parts.get("upload_worker")\n',
            "components_subscript": 'x = beat.health.components["indexer"]\n',
            "details_compare": 'ok = details == "state: disabled"\n',
            "state_compare": 'ok = state == "idle"\n',
            "meta_analysis_subscript": 'n = meta["analysis"]["total_analyzed"]\n',
            "set_activity_literal": 'hb.set_activity("idle")\n',
            "report_helper_literal": 'self._report(True, "polling")\n',
            "other_fn_analysis_dict": (
                'def build_payload():\n    return {"analysis": {"total_analyzed": 1}}\n'
            ),
        }
        for label, snippet in seeded_cases.items():
            hits = find_status_word_literal_violations(Path("services/example/src/mod.py"), snippet)
            assert hits, f"Guard failed to catch seeded bypass {label!r}: {snippet.strip()}"
