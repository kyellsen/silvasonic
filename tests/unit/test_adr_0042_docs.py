"""Unit tests verifying ADR-0042 documentation consistency and invariants (F3, F6, F7, F9).

Checks that:
1. ADR-0042 §2.10 never pairs ``ProtectSystem=strict`` with non-existent dynamic
   per-instance ``ReadWritePaths=/run/silvasonic/%i`` or optional socket paths
   (``/run/silvasonic/network-helper.sock``), and pre-creates static singleton
   subdirectories in ``tmpfiles.d/silvasonic.conf`` (F3).
2. Every ADR superseded, amended, or carried forward (ADR-0041) by ADR-0042 —
   including ADR-0022 and ADR-0024 — has a reciprocal status reference and a
   matching annotation in ``docs/index.md``, while historical metadata on
   ADR-0007 and ADR-0045 is preserved intact (F6).
3. ``docs/development/milestones/milestone_0_13_0.md`` preserves historical
   Phase 1-4 task checklists under replaced sections, keeps Phase 3 (ADR-0048
   setup AP) active in alignment with ``ROADMAP.md``, and does not contradict
   ``ROADMAP.md`` by deferring the setup AP to Post-MVP (F7).
4. Internal cross-document invariants hold for ``fleet.env``, segment-journal
   rotation vs. retention open points, ``VISION.md`` AS-IS/TO-BE labels, and
   ``usb_serial`` vs. ``instance_id`` sanitization guidance (F9, F4).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ADR_DIR = ROOT / "docs" / "adr"
ADR_0042 = ADR_DIR / "0042-native-units-rust-first.md"
DOCS_INDEX = ROOT / "docs" / "index.md"
MILESTONE_0_13_0 = ROOT / "docs" / "development" / "milestones" / "milestone_0_13_0.md"
ROADMAP = ROOT / "ROADMAP.md"
VISION = ROOT / "VISION.md"
SEGMENT_JOURNAL_SPEC = ROOT / "docs" / "arch" / "contracts" / "segment_journal.md"
RECORDER_CONFIG_SPEC = ROOT / "docs" / "arch" / "contracts" / "recorder_config.md"
RELEASE_MANIFEST_SPEC = ROOT / "docs" / "arch" / "contracts" / "release_manifest.md"
SERVICE_STATUS_SPEC = ROOT / "docs" / "arch" / "contracts" / "service_status.md"


def _section(text: str, heading: str) -> str:
    """Extract a Markdown section starting at ``heading`` until the next rule or H2/H3 heading."""
    start = text.index(heading)
    rest = text[start:]
    match = re.search(r"\n(?:---|#{2,3} )", rest[len(heading) :])
    return rest[: len(heading) + match.start()] if match else rest


def _unit_row(section_text: str, unit_name: str) -> str:
    for line in section_text.splitlines():
        if f"**`{unit_name}`**" in line:
            return line
    msg = f"Unit row not found in ADR-0042 §2.10: {unit_name}"
    raise AssertionError(msg)


@pytest.mark.unit
class TestAdr0042UnitLayoutHardening:
    """ADR-0042 §2.10 runtime paths are valid under ProtectSystem=strict (F3)."""

    def test_dynamic_recorder_and_network_helper_paths_avoid_namespace_failures(self) -> None:
        text = ADR_0042.read_text(encoding="utf-8")
        section = _section(text, "### 2.10 Unit Layout Table")

        recorder_row = _unit_row(section, "silvasonic-recorder@<hardware-id>.service")
        assert "/run/silvasonic/%i" not in recorder_row, (
            "Dynamic %i subdirectory does not exist on hot-plug/fresh boot and fails with "
            "226/NAMESPACE under ProtectSystem=strict"
        )
        assert "`/run/silvasonic`" in recorder_row

        api_row = _unit_row(section, "silvasonic-api.service")
        rw_part = api_row.split("**RW:**", 1)[1].split("|", 1)[0]
        assert "/run/silvasonic/network-helper.sock" not in rw_part, (
            "Listing /run/silvasonic/network-helper.sock as RW crashes api with 226/NAMESPACE "
            "when network-helper is stopped; AF_UNIX connect() works under ProtectSystem=strict"
        )

        helper_row = _unit_row(section, "silvasonic-network-helper.service")
        helper_rw = helper_row.split("**RW:**", 1)[1].split("|", 1)[0]
        assert "`/run/silvasonic`" in helper_rw

    def test_tmpfiles_precreates_static_singleton_status_subdirs(self) -> None:
        text = ADR_0042.read_text(encoding="utf-8")
        section = _section(text, "### 2.10 Unit Layout Table")
        tmpfiles_line = next(
            (line for line in section.splitlines() if "tmpfiles.d/silvasonic.conf" in line),
            "",
        )
        assert tmpfiles_line, "Missing tmpfiles.d/silvasonic.conf description in ADR-0042 §2.10"
        for subdir in ("controller", "processor", "api", "birdnet", "bats", "fleet-agent"):
            assert subdir in tmpfiles_line, (
                f"tmpfiles.d/silvasonic.conf must pre-create /run/silvasonic/{subdir} "
                "so per-service ReadWritePaths=/run/silvasonic/<svc> works on fresh tmpfs"
            )


@pytest.mark.unit
class TestAdr0042ReciprocalLinks:
    """ADR-0042 supersession/amendment links are reciprocal and preserve old metadata (F6)."""

    def test_adr_0042_includes_adr_0022_and_adr_0024_with_reciprocal_headers(self) -> None:
        adr42_text = ADR_0042.read_text(encoding="utf-8")
        header = "\n".join(adr42_text.splitlines()[:10])
        assert "0022-live-log-streaming.md" in header
        assert "0024-ffmpeg-audio-engine.md" in header

        rel_section = _section(adr42_text, "### Relationship to Other ADRs")
        assert "0022-live-log-streaming.md" in rel_section
        assert "0024-ffmpeg-audio-engine.md" in rel_section

        linked_files: set[str] = set()
        for line in header.splitlines():
            if any(marker in line for marker in ("Supersedes", "Amends")):
                linked_files.update(re.findall(r"\((\d{4}-[a-z0-9-]+\.md)\)", line))
        # ADR-0041 is explicitly marked carried forward per R2.
        linked_files.add("0041-service-status-and-logs-without-redis.md")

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

    def test_adr_0007_and_0045_preserve_historical_status_metadata(self) -> None:
        adr07_head = "\n".join(
            (ADR_DIR / "0007-rootless-os-compliance.md")
            .read_text(encoding="utf-8")
            .splitlines()[:8]
        )
        assert "**Superseded:** 2026-02-17" in adr07_head

        adr45_head = "\n".join(
            (ADR_DIR / "0045-rust-signal-kernels.md").read_text(encoding="utf-8").splitlines()[:8]
        )
        assert "**Keeps:** [ADR-0024](0024-ffmpeg-audio-engine.md)" in adr45_head


@pytest.mark.unit
class TestMilestone0130HistoryAndRoadmapAlignment:
    """milestone_0_13_0.md preserves historical checklists and matches ROADMAP.md (F7)."""

    def test_milestone_0_13_0_preserves_historical_phase_checklists(self) -> None:
        text = MILESTONE_0_13_0.read_text(encoding="utf-8")
        required_historical_items = (
            "Trial on the measuring station with today's Python Recorder",
            "Segment name and workspace layout as one module of core",
            "Native systemd unit files for every remaining station service",
            "Native Rust binary `crates/silvasonic-recorder`",
            "Full-stack FLAC-first compatibility",
        )
        for item in required_historical_items:
            assert item in text, (
                f"Historical checklist item deleted from milestone_0_13_0.md: {item}"
            )

    def test_milestone_0_13_0_keeps_phase_3_setup_ap_active_matching_roadmap(self) -> None:
        roadmap_text = ROADMAP.read_text(encoding="utf-8")
        v013_line = next(
            (line for line in roadmap_text.splitlines() if line.startswith("| v0.13.0")),
            "",
        )
        assert "setup AP" in v013_line

        milestone_text = MILESTONE_0_13_0.read_text(encoding="utf-8")
        assert "## Phase 3: Network Setup — Wi-Fi (ADR-0048, TO-BE)" in milestone_text
        for snippet in ("Silvasonic-<short id>", "10 minutes", "15 minutes", "ADR-0038"):
            assert snippet in milestone_text, (
                f"Active Phase 3 (ADR-0048) task detail missing from milestone_0_13_0.md: {snippet}"
            )

        post_mvp_line = next(
            (line for line in milestone_text.splitlines() if "**Post-MVP (2027):**" in line),
            "",
        )
        assert "setup access point" not in post_mvp_line.lower(), (
            "milestone_0_13_0.md contradicts ROADMAP.md by deferring ADR-0048 setup AP to 2027"
        )


@pytest.mark.unit
class TestAdr0042InternalConsistency:
    """Internal ADR-0042, contract spec, and VISION.md consistency checks (F9, F4)."""

    def test_adr_0042_layout_table_documents_fleet_env_matching_unit_table(self) -> None:
        adr42_text = ADR_0042.read_text(encoding="utf-8")
        layout_section = _section(adr42_text, "### 2.4 Filesystem Layout & Network Exposure")
        assert "/etc/silvasonic/fleet.env" in layout_section

    def test_segment_journal_rotation_settled_and_open_point_narrowed_to_pruning(self) -> None:
        adr42_text = ADR_0042.read_text(encoding="utf-8")
        contracts_section = _section(adr42_text, "### 2.7 Single-Source Contracts")
        assert "segments-YYYY-MM-DD.jsonl" in contracts_section

        open_points = _section(adr42_text, "## 5. Open Points")
        assert "single rolling file rotated by size" not in open_points, (
            "ADR-0042 §5 Open Point 8 contradicts normative segment_journal.md on daily UTC files"
        )

        journal_spec = SEGMENT_JOURNAL_SPEC.read_text(encoding="utf-8")
        assert "segments-YYYY-MM-DD.jsonl" in journal_spec
        assert "ADR-0042 §5" in journal_spec

    def test_vision_birdnet_row_has_as_is_and_to_be_labels(self) -> None:
        vision_text = VISION.read_text(encoding="utf-8")
        birdnet_line = next(
            (line for line in vision_text.splitlines() if line.startswith("| **birdnet**")),
            "",
        )
        assert "**AS-IS:**" in birdnet_line
        assert "**TO-BE:**" in birdnet_line

    def test_recorder_config_spec_documents_usb_serial_sanitization_for_instance_id(self) -> None:
        spec_text = RECORDER_CONFIG_SPEC.read_text(encoding="utf-8")
        assert "sanitiz" in spec_text.lower()


@pytest.mark.unit
class TestRound2RolloutAndUnitInvariants:
    """Rollout migration/rollback (F1), PartOf=/restarts (F2), host_resources (F4), caddy (F6)."""

    def test_rollout_runs_new_release_migration_and_restores_db_backup_on_rollback(self) -> None:
        adr_rollout = _section(
            ADR_0042.read_text(encoding="utf-8"),
            "### 2.8 Releases, Rollout & Measuring-Station Migration",
        )
        manifest_flow = _section(
            RELEASE_MANIFEST_SPEC.read_text(encoding="utf-8"),
            "## 2. File Location & Verification Flow",
        )
        milestone_stage2 = _section(
            MILESTONE_0_13_0.read_text(encoding="utf-8"),
            "### Stage 2: Full Container-Free, Redis-Free Station Stack",
        )

        # None of the three specs may run the current-pointed oneshot unit before flipping current.
        assert "runs `silvasonic-database-migrate.service`, atomically flips" not in adr_rollout
        assert "run `silvasonic-database-migrate.service`, switch `current`" not in milestone_stage2

        for label, text in (
            ("ADR-0042 §2.8", adr_rollout),
            ("release_manifest.md §2", manifest_flow),
            ("milestone_0_13_0.md Stage 2", milestone_stage2),
        ):
            assert "silvasonic.core.database.migrate" in text, (
                f"{label} must run the new release's migration entrypoint directly before flipping"
            )
            assert "VACUUM INTO" in text, f"{label} must reference pre-migration VACUUM INTO backup"
            assert "-wal" in text and "-shm" in text, (
                f"{label} must delete -wal/-shm beside silvasonic.db on DB backup restore"
            )

    def test_target_units_declare_part_of_and_rollout_restarts_recorders_and_workers(self) -> None:
        adr_text = ADR_0042.read_text(encoding="utf-8")
        unit_section = _section(adr_text, "### 2.10 Unit Layout Table")

        for unit in (
            "silvasonic-controller.service",
            "silvasonic-processor.service",
            "silvasonic-api.service",
            "silvasonic-fleet-agent.service",
            "silvasonic-network-helper.service",
        ):
            row = _unit_row(unit_section, unit)
            assert "PartOf=silvasonic.target" in row, (
                f"{unit} must declare PartOf=silvasonic.target so restarting the target "
                "restarts already-running daemons"
            )

        recorder_row = _unit_row(unit_section, "silvasonic-recorder@<hardware-id>.service")
        assert "PartOf=silvasonic.target" not in recorder_row, (
            "silvasonic-recorder@ must remain independent of silvasonic.target (D-3)"
        )

        adr_rollout = _section(adr_text, "### 2.8 Releases, Rollout & Measuring-Station Migration")
        manifest_flow = _section(
            RELEASE_MANIFEST_SPEC.read_text(encoding="utf-8"),
            "## 2. File Location & Verification Flow",
        )
        milestone_stage2 = _section(
            MILESTONE_0_13_0.read_text(encoding="utf-8"),
            "### Stage 2: Full Container-Free, Redis-Free Station Stack",
        )
        for label, text in (
            ("ADR-0042 §2.8", adr_rollout),
            ("release_manifest.md §2", manifest_flow),
            ("milestone_0_13_0.md Stage 2", milestone_stage2),
        ):
            assert "silvasonic-recorder@*.service" in text, (
                f"{label} must explicitly restart active silvasonic-recorder@*.service instances"
            )
            assert "silvasonic-birdnet.service" in text and "silvasonic-bats.service" in text, (
                f"{label} must explicitly cover active analysis workers during rollout/rollback"
            )

    def test_service_status_spec_does_not_claim_api_reads_host_resources(self) -> None:
        spec_text = SERVICE_STATUS_SPEC.read_text(encoding="utf-8")
        host_line = next(
            (line for line in spec_text.splitlines() if "`host_resources`" in line),
            "",
        )
        assert host_line, "Missing host_resources bullet in docs/arch/contracts/service_status.md"
        assert "read by the Station API" not in host_line
        assert "HostProbe" in host_line

    def test_caddy_drop_in_documents_station_env_delivery(self) -> None:
        unit_section = _section(ADR_0042.read_text(encoding="utf-8"), "### 2.10 Unit Layout Table")
        caddy_row = next(
            (line for line in unit_section.splitlines() if "**`caddy.service`" in line),
            "",
        )
        assert caddy_row, "Unit row not found in ADR-0042 §2.10: caddy.service"
        assert "/etc/silvasonic/station.env" in caddy_row
        assert "EnvironmentFile=" in caddy_row
