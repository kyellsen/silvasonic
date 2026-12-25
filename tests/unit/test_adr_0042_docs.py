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
    """Every ADR superseded, amended, retired, or carried forward by ADR-0042 links both ways."""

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

    def test_every_adr_citing_adr_0042_in_status_is_listed_in_adr_0042(self) -> None:
        adr42_text = ADR_0042.read_text(encoding="utf-8")
        header = "\n".join(adr42_text.splitlines()[:10])

        header_links: set[str] = set()
        for line in header.splitlines():
            if any(
                marker in line
                for marker in ("Supersedes", "Amends", "Carries forward", "Extended / amended by")
            ):
                header_links.update(re.findall(r"\((\d{4}-[a-z0-9-]+\.md)\)", line))

        rel_heading = "### Relationship to Other ADRs"
        rel_start = adr42_text.index(rel_heading)
        rel_rest = adr42_text[rel_start + len(rel_heading) :]
        rel_end_match = re.search(r"\n(?:---|## )", rel_rest)
        rel_section = rel_rest[: rel_end_match.start()] if rel_end_match else rel_rest
        rel_links = set(re.findall(r"\((\d{4}-[a-z0-9-]+\.md)\)", rel_section))

        incoming: list[str] = []
        for adr_path in sorted(ADR_DIR.glob("[0-9][0-9][0-9][0-9]-*.md")):
            if adr_path.name == ADR_0042.name:
                continue
            head = "\n".join(adr_path.read_text(encoding="utf-8").splitlines()[:12])
            if ADR_0042.name in head:
                incoming.append(adr_path.name)

        assert incoming, "Expected at least one ADR status header citing ADR-0042"
        missing_from_header = [name for name in incoming if name not in header_links]
        missing_from_table = [name for name in incoming if name not in rel_links]
        assert not missing_from_header, (
            f"ADRs citing ADR-0042 in status header but missing from ADR-0042 header: "
            f"{missing_from_header}"
        )
        assert not missing_from_table, (
            f"ADRs citing ADR-0042 in status header but missing from ADR-0042 Relationship table: "
            f"{missing_from_table}"
        )
