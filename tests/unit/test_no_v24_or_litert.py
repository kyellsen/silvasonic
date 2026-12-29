"""Guard against BirdNET V2.4 and LiteRT returning to product code (ADR-0046 §6).

R1 requires zero references to BirdNET V2.4, ``birdnet_GLOBAL_6K``,
``birdnetlib``, or LiteRT in product code, dependencies, pins, manifests,
image/bundle lists, unit files, scripts, or defaults.  Allowed places are
spelled out explicitly below: the D5 migration, D5/D6/D8 tests, frozen
baselines, and dated history (ADRs, milestones, research notes, release notes).
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]

#: Forbidden patterns for retired BirdNET V2.4 and LiteRT (case-insensitive).
_FORBIDDEN = re.compile(
    r"birdnet-2\.4"
    r"|birdnet-meta-2\.4"
    r"|birdnet_2_4"
    r"|birdnet-v2\.4"
    r"|BIRDNET_V2_4"
    r"|birdnet_global_6k"
    r"|v24_common_names"
    r"|v24_label"
    r"|v24_non_birds"
    r"|v24_language_tag"
    r"|birdnetlib"
    r"|ai-edge-litert"
    r"|ai_edge_litert"
    r"|LiteRtEngine"
    r"|LiteRtRangeModel"
    r"|\blitert\b"
    r"|\btflite\b"
    r"|tflite_runtime"
    r"|BirdNET\+?\s+V?\s*2\.4"
    r"|(?<![a-z0-9])v2[._-]4(?![a-z0-9])"
    r"|birdnet-2-4"
    r"|\.tflite\b",
    re.IGNORECASE,
)

#: Exact relative paths allowed to mention BirdNET V2.4 or LiteRT.
_ALLOWED_FILES: frozenset[str] = frozenset(
    {
        # D5 migration turning stored birdnet-2.4 into auto
        "packages/core/src/silvasonic/core/database/migrations/0008_birdnet_auto_default.sql",
        # D5 / D6 / D8 tests (migration, 422 rejection, historical reads & common names, compat)
        "packages/core/tests/integration/test_schema_upgrade.py",
        "services/api/tests/integration/test_settings_write.py",
        "services/api/tests/integration/test_v24_historical_reads.py",
        "services/birdnet/tests/integration/test_species_upsert.py",
        "tests/unit/test_contract_compat.py",
        "web/src/lib/inspector/detection-details.test.ts",
        "web/e2e/discover.spec.ts",
        "web/e2e/reported.ts",
        "web/e2e/station-details.spec.ts",
        "web/e2e/recorded/detections.season.json",
        "web/e2e/recorded/detections.today.json",
        # Frozen OpenAPI baseline and declared pre-v1.0.0 narrowing notes (D8)
        "docs/api/openapi.prev.yaml",
        "docs/api/openapi.yaml",
        "docs/api/index.md",
        # Dated history entries (v0.9.2 / v0.15.0 roadmap rows, ADR-0043 link title)
        "ROADMAP.md",
        "docs/index.md",
        # This guard itself
        "tests/unit/test_no_v24_or_litert.py",
    }
)

#: Directory prefixes holding dated history or frozen historical fixtures.
_ALLOWED_PREFIXES: tuple[str, ...] = (
    "docs/adr/",
    "docs/development/milestones/",
    "docs/development/research/",
    "docs/releases/",
    "prototypes/",
    "packages/core/tests/fixtures/database/v0001",
    "packages/core/tests/fixtures/database/v0002",
    "packages/core/tests/fixtures/database/v0003",
    "packages/core/tests/fixtures/database/v0004",
    "packages/core/tests/fixtures/database/v0005",
    "packages/core/tests/fixtures/database/v0006",
    "packages/core/tests/fixtures/database/v0007",
)

#: Binary file suffixes skipped when scanning text.
_BINARY_SUFFIXES: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".ico",
        ".woff",
        ".woff2",
        ".wav",
        ".flac",
        ".mp3",
        ".ogg",
        ".pdf",
        ".zip",
        ".gz",
        ".zst",
        ".tar",
        ".onnx",
        ".db",
        ".sqlite",
        ".bin",
    }
)


def _tracked_files() -> list[str]:
    proc = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=_ROOT,
        capture_output=True,
        check=False,
    )
    if proc.returncode == 0:
        return [entry.decode("utf-8") for entry in proc.stdout.split(b"\0") if entry]
    return [
        path.relative_to(_ROOT).as_posix()
        for path in sorted(_ROOT.rglob("*"))
        if path.is_file() and ".git" not in path.parts
    ]


def _is_allowed(rel: str) -> bool:
    if rel in _ALLOWED_FILES:
        return True
    return rel.startswith(_ALLOWED_PREFIXES)


def find_violations() -> list[str]:
    """Return ``path:lineno: match`` for every disallowed V2.4 or LiteRT reference."""
    violations: list[str] = []
    for rel in _tracked_files():
        if _is_allowed(rel):
            continue
        path = _ROOT / rel
        if not path.is_file() or path.is_symlink() or path.suffix.lower() in _BINARY_SUFFIXES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError, UnicodeDecodeError:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            match = _FORBIDDEN.search(line)
            if match is not None:
                violations.append(f"{rel}:{lineno}: {match.group(0)!r} in {line.strip()[:120]}")
    return violations


@pytest.mark.unit
@pytest.mark.parametrize(
    "sample",
    [
        "TFLite Interpreter",
        "tflite_runtime",
        "BirdNET+ V2.4",
        "BirdNET 2.4",
        "BirdNET V 2.4",
        "birdnet-meta-2.4",
        "V2.4 512m",
        "BirdNET_V2.4",
        "V2_4",
        "birdnet-2-4",
        "birdnet-2.4",
        "ai-edge-litert",
        "birdnetlib",
        "birdnet_GLOBAL_6K",
    ],
)
def test_forbidden_pattern_catches_all_v24_and_litert_spellings(sample: str) -> None:
    """Every plausible spelling of BirdNET V2.4 or LiteRT/TFLite trips the guard."""
    assert _FORBIDDEN.search(sample) is not None, f"Guard missed {sample!r}"


@pytest.mark.unit
def test_no_v24_or_litert_outside_allowlist() -> None:
    """No product code, config, pin, script, or present-tense doc mentions V2.4 or LiteRT."""
    violations = find_violations()
    assert violations == [], "Disallowed BirdNET V2.4 / LiteRT references found:\n" + "\n".join(
        violations[:50]
    )


@pytest.mark.unit
def test_every_allowlisted_file_still_contains_a_forbidden_reference() -> None:
    """Every entry in ``_ALLOWED_FILES`` must still contain a forbidden match (no stale entries)."""
    stale: list[str] = []
    for rel in sorted(_ALLOWED_FILES):
        path = _ROOT / rel
        if not path.is_file():
            stale.append(f"{rel} (missing)")
            continue
        text = path.read_text(encoding="utf-8")
        if not any(_FORBIDDEN.search(line) for line in text.splitlines()):
            stale.append(f"{rel} (no forbidden reference)")
    assert stale == [], "Stale entries in _ALLOWED_FILES (remove them):\n" + "\n".join(stale)


@pytest.mark.unit
def test_no_pyproject_declares_litert_or_birdnetlib() -> None:
    """No workspace pyproject.toml depends on ai-edge-litert or birdnetlib."""
    bad: list[str] = []
    for pyproject in sorted(_ROOT.rglob("pyproject.toml")):
        if ".venv" in pyproject.parts or "node_modules" in pyproject.parts:
            continue
        text = pyproject.read_text(encoding="utf-8")
        if "ai-edge-litert" in text or "birdnetlib" in text:
            bad.append(pyproject.relative_to(_ROOT).as_posix())
    assert bad == [], f"Forbidden dependency found in pyproject.toml: {bad}"
