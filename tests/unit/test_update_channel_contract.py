"""Unit tests for the ``update-channel`` contract, rollout waves, and ``slot-bundle`` 1.1.0."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS_DIR = ROOT / "contracts"


def _valid_channel_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "contract_version": 1,
        "kind": "silvasonic-update-channel",
        "platform": "rpi5-arm64",
        "channel": "stable",
        "sequence": 1,
        "published_at": "2026-12-29T12:00:00Z",
        "expires_at": "2027-06-27T12:00:00Z",
        "release": "0.14.0+a1b2c3d4",
        "schema_head": 9,
        "bundle": {
            "path": "bundles/silvasonic-0.14.0+a1b2c3d4-rpi5-arm64-abcdef012345.slot.tar",
            "size_bytes": 1048576,
            "sha256": "a" * 64,
        },
        "rollout": {
            "groups": ["canary"],
            "percent": 10,
            "paused": False,
        },
        "notes": {"en": "Initial stable release.", "de": "Erste stabile Version."},
    }
    base.update(overrides)
    return base


@pytest.mark.unit
class TestUpdateChannelContractModel:
    """R1: ``update-channel`` 1.0.0 Pydantic model and cross-field validation."""

    def test_valid_payload_round_trips_and_ignores_unknown_fields(self) -> None:
        from silvasonic.core.schemas.update_channel import (
            UPDATE_CHANNEL_KIND,
            UpdateChannelPayload,
        )

        raw = _valid_channel_payload(future_top_level="ignored")
        raw["bundle"]["future_bundle_field"] = 42
        raw["rollout"]["future_rollout_field"] = True

        parsed = UpdateChannelPayload.model_validate(raw)
        assert parsed.contract_version == 1
        assert parsed.kind == UPDATE_CHANNEL_KIND
        assert parsed.platform == "rpi5-arm64"
        assert parsed.channel == "stable"
        assert parsed.sequence == 1
        assert parsed.release == "0.14.0+a1b2c3d4"
        assert parsed.schema_head == 9
        assert parsed.rollout.groups == ["canary"]
        assert parsed.rollout.percent == 10
        assert parsed.rollout.paused is False
        assert parsed.notes == {"en": "Initial stable release.", "de": "Erste stabile Version."}

    def test_absent_contract_version_defaults_to_one(self) -> None:
        from silvasonic.core.schemas.update_channel import UpdateChannelPayload

        raw = _valid_channel_payload()
        del raw["contract_version"]
        parsed = UpdateChannelPayload.model_validate(raw)
        assert parsed.contract_version == 1

    def test_expires_at_must_be_strictly_after_published_at(self) -> None:
        from silvasonic.core.schemas.update_channel import UpdateChannelPayload

        equal = _valid_channel_payload(
            published_at="2026-12-29T12:00:00Z",
            expires_at="2026-12-29T12:00:00Z",
        )
        with pytest.raises(ValidationError):
            UpdateChannelPayload.model_validate(equal)

        earlier = _valid_channel_payload(
            published_at="2026-12-29T12:00:00Z",
            expires_at="2026-12-28T12:00:00Z",
        )
        with pytest.raises(ValidationError):
            UpdateChannelPayload.model_validate(earlier)

    @pytest.mark.parametrize(
        "bad_path",
        [
            "/bundles/a.slot.tar",
            "../a.slot.tar",
            "bundles/../a.slot.tar",
            "https://updates.example.org/a.slot.tar",
            "file:///tmp/a.slot.tar",
            "bundles/./a.slot.tar",
            "bundles//a.slot.tar",
            "",
        ],
    )
    def test_bundle_path_rejects_traversal_scheme_and_leading_slash(self, bad_path: str) -> None:
        from silvasonic.core.schemas.update_channel import UpdateChannelPayload

        raw = _valid_channel_payload()
        raw["bundle"]["path"] = bad_path
        with pytest.raises(ValidationError):
            UpdateChannelPayload.model_validate(raw)

    def test_sequence_stays_within_what_every_json_reader_holds_exactly(self) -> None:
        from silvasonic.core.schemas.update_channel import UpdateChannelPayload

        top = _valid_channel_payload(sequence=2**53 - 1)
        assert UpdateChannelPayload.model_validate(top).sequence == 2**53 - 1
        for bad in (0, 2**53):
            with pytest.raises(ValidationError):
                UpdateChannelPayload.model_validate(_valid_channel_payload(sequence=bad))

    @pytest.mark.parametrize("bad_channel", ["", "Stable", "beta_1", "a" * 41, "../beta"])
    def test_channel_name_enforces_pattern(self, bad_channel: str) -> None:
        from silvasonic.core.schemas.update_channel import UpdateChannelPayload

        with pytest.raises(ValidationError):
            UpdateChannelPayload.model_validate(_valid_channel_payload(channel=bad_channel))

    @pytest.mark.parametrize("bad_group", ["", "Canary", "group_1", "g" * 41])
    def test_rollout_groups_enforce_station_group_pattern(self, bad_group: str) -> None:
        from silvasonic.core.schemas.update_channel import UpdateChannelPayload

        raw = _valid_channel_payload()
        raw["rollout"]["groups"] = [bad_group]
        with pytest.raises(ValidationError):
            UpdateChannelPayload.model_validate(raw)

    def test_rollout_groups_rejects_duplicates_in_model_and_exported_schema(self) -> None:
        """Review 2 Finding 6: duplicate rollout.groups rejected by both Pydantic and schema."""
        from silvasonic.core.schemas.update_channel import UpdateChannelPayload

        dup = _valid_channel_payload()
        dup["rollout"]["groups"] = ["canary", "canary"]
        with pytest.raises(ValidationError):
            UpdateChannelPayload.model_validate(dup)

        schema = json.loads(
            (CONTRACTS_DIR / "update-channel" / "schema.json").read_text(encoding="utf-8")
        )
        assert (
            schema["$defs"]["UpdateChannelRollout"]["properties"]["groups"].get("uniqueItems")
            is True
        )
        validator = Draft202012Validator(schema, format_checker=FormatChecker())
        assert list(validator.iter_errors(dup)) != []

    def test_kind_rejects_slot_bundle_kind_and_missing_kind(self) -> None:
        from silvasonic.core.schemas.update_channel import UpdateChannelPayload

        with pytest.raises(ValidationError):
            UpdateChannelPayload.model_validate(
                _valid_channel_payload(kind="silvasonic-slot-bundle")
            )
        missing = _valid_channel_payload()
        del missing["kind"]
        with pytest.raises(ValidationError):
            UpdateChannelPayload.model_validate(missing)

    def test_notes_optional_and_bounded(self) -> None:
        from silvasonic.core.schemas.update_channel import UpdateChannelPayload

        without_notes = _valid_channel_payload()
        del without_notes["notes"]
        assert UpdateChannelPayload.model_validate(without_notes).notes is None

        too_long = _valid_channel_payload(notes={"en": "x" * 501})
        with pytest.raises(ValidationError):
            UpdateChannelPayload.model_validate(too_long)

        bad_lang = _valid_channel_payload(notes={"ENGLISH": "hello"})
        with pytest.raises(ValidationError):
            UpdateChannelPayload.model_validate(bad_lang)


@pytest.mark.unit
class TestRolloutWaveRule:
    """R2: Pure rollout wave function, fixed vectors, and monotonicity."""

    def test_fixed_vectors_from_contract_examples(self) -> None:
        from silvasonic.core.schemas.update_channel import (
            UpdateChannelRollout,
            rollout_bucket,
            station_in_wave,
        )

        vectors_path = CONTRACTS_DIR / "update-channel" / "examples" / "rollout_vectors.json"
        doc = json.loads(vectors_path.read_text(encoding="utf-8"))
        bucket_vectors = doc["bucket_vectors"]
        assert len(bucket_vectors) >= 6
        assert any("+" in v["release"] for v in bucket_vectors), (
            "rollout_vectors.json must include a release with a '+' build suffix"
        )

        for vec in bucket_vectors:
            sid = vec["station_id"]
            rel = vec["release"]
            expected = vec["expected_bucket"]
            assert rollout_bucket(sid, rel) == expected, vec
            assert rollout_bucket(UUID(sid), rel) == expected, vec

        for case in doc["wave_vectors"]:
            rollout = UpdateChannelRollout(
                groups=case["groups"],
                percent=case["percent"],
                paused=case["paused"],
            )
            got = station_in_wave(
                case["station_id"],
                case["release"],
                rollout,
                station_group=case["station_group"],
            )
            assert got is case["expected_in_wave"], case

    def test_percent_10_is_subset_of_percent_50(self) -> None:
        from silvasonic.core.schemas.update_channel import (
            UpdateChannelRollout,
            station_in_wave,
        )

        release = "0.14.0+a1b2c3d4"
        rollout_10 = UpdateChannelRollout(groups=[], percent=10, paused=False)
        rollout_50 = UpdateChannelRollout(groups=[], percent=50, paused=False)

        ids = [f"01960000-0000-7000-8000-{i:012x}" for i in range(1, 501)]
        in_10 = {sid for sid in ids if station_in_wave(sid, release, rollout_10)}
        in_50 = {sid for sid in ids if station_in_wave(sid, release, rollout_50)}

        assert in_10, "expected some stations in 10% wave"
        assert in_10 < in_50, "10% wave must be a strict subset of 50% wave"

    def test_paused_stops_groups_and_100_percent(self) -> None:
        from silvasonic.core.schemas.update_channel import (
            UpdateChannelRollout,
            station_in_wave,
        )

        rollout = UpdateChannelRollout(groups=["canary"], percent=100, paused=True)
        assert not station_in_wave(
            "01960000-0000-7000-8000-000000000001",
            "0.14.0",
            rollout,
            station_group="canary",
        )


@pytest.mark.unit
class TestSlotBundleKindAdditive:
    """D3: ``slot-bundle`` 1.1.0 adds optional ``kind: 'silvasonic-slot-bundle'``."""

    def test_slot_bundle_accepts_missing_and_valid_kind_and_rejects_wrong_kind(self) -> None:
        from silvasonic.core.schemas.slot_bundle import (
            SLOT_BUNDLE_KIND,
            SlotBundleManifest,
        )

        schema = json.loads(
            (CONTRACTS_DIR / "slot-bundle" / "schema.json").read_text(encoding="utf-8")
        )
        assert schema["x-contract-version"] == "1.1.0"
        validator = Draft202012Validator(schema, format_checker=FormatChecker())

        base = json.loads(
            (CONTRACTS_DIR / "slot-bundle" / "examples" / "valid_rpi5_bundle.json").read_text(
                encoding="utf-8"
            )
        )
        assert "kind" not in base
        assert list(validator.iter_errors(base)) == []
        assert SlotBundleManifest.model_validate(base).kind is None

        with_kind = {**base, "kind": SLOT_BUNDLE_KIND}
        assert list(validator.iter_errors(with_kind)) == []
        assert SlotBundleManifest.model_validate(with_kind).kind == SLOT_BUNDLE_KIND

        wrong_kind = {**base, "kind": "silvasonic-update-channel"}
        assert list(validator.iter_errors(wrong_kind)) != []
        with pytest.raises(ValidationError):
            SlotBundleManifest.model_validate(wrong_kind)
