"""Machine-decidable ADR reciprocal-link checks for ADR-0042.

Per Addendum 1 ruling A-8, only structural checks that stay true under prose
rewording live here: every ADR named as superseded, amended, or carried forward
(ADR-0041) by ADR-0042 must carry a reciprocal link to ADR-0042 in its status
header and a matching annotation in ``docs/index.md``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ADR_DIR = ROOT / "docs" / "adr"
ADR_0042 = ADR_DIR / "0042-native-units-rust-first.md"
DOCS_INDEX = ROOT / "docs" / "index.md"


@pytest.mark.unit
class TestAdr0042ReciprocalLinks:
    """Every ADR superseded or amended by ADR-0042 carries a reciprocal status link."""

    def test_adr_0042_reciprocal_links_and_index_annotations(self) -> None:
        adr42_text = ADR_0042.read_text(encoding="utf-8")
        header = "\n".join(adr42_text.splitlines()[:10])

        linked_files: set[str] = set()
        for line in header.splitlines():
            if any(marker in line for marker in ("Supersedes", "Amends")):
                linked_files.update(re.findall(r"\((\d{4}-[a-z0-9-]+\.md)\)", line))
        # ADR-0041 is explicitly marked carried forward per R2.
        linked_files.add("0041-service-status-and-logs-without-redis.md")
        assert linked_files, "Expected ADR-0042 header to reference superseded/amended ADRs"

        index_text = DOCS_INDEX.read_text(encoding="utf-8")
        for filename in sorted(linked_files):
            target = ADR_DIR / filename
            assert target.is_file(), f"Missing ADR file: {target}"
            target_head = "\n".join(target.read_text(encoding="utf-8").splitlines()[:12])
            assert "0042-native-units-rust-first.md" in target_head, (
                f"{filename} is missing a reciprocal ADR-0042 status reference"
            )
            matching_index_lines = [
                line for line in index_text.splitlines() if f"(adr/{filename})" in line
            ]
            assert matching_index_lines, f"{filename} not listed in docs/index.md"
            assert any("ADR-0042" in line for line in matching_index_lines), (
                f"docs/index.md entry for {filename} is missing an ADR-0042 status annotation"
            )
