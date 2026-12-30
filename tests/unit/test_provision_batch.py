"""Unit tests for ``deploy/provision/provision.py check`` (ADR-0057 §2.3, §2.5, §2.9, R1)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

from tests.unit._provision_fixtures import (
    TEST_BCRYPT_HASH,
    build_test_slot_bundle,
    write_test_ssh_pubkey,
)

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
PROVISION_DIR = REPO_ROOT / "deploy" / "provision"
PROVISION_SCRIPT = PROVISION_DIR / "provision.py"

if str(PROVISION_DIR) not in sys.path:
    sys.path.insert(0, str(PROVISION_DIR))


def _write_batch(path: Path, text: str) -> Path:
    path.write_text(text.lstrip("\n"), encoding="utf-8")
    return path


def _minimal_valid_batch_toml(
    bundle_path: Path,
    *,
    bundle_sha256: str | None = None,
    extra_batch: str = "",
    defaults: str = "",
    stations: str | None = None,
) -> str:
    sha_line = f'bundle_sha256 = "{bundle_sha256}"\n' if bundle_sha256 else ""
    stations_block = (
        stations
        if stations is not None
        else ('[[stations]]\nname = "Meadow North"\ngateway_login = "bench-gw"\n')
    )
    defaults_block = f"[defaults]\n{defaults}\n" if defaults else ""
    return (
        "[batch]\n"
        'id = "spring-2027"\n'
        f'bundle = "{bundle_path}"\n'
        f"{sha_line}"
        'fleet_url = "https://fleet.example.invalid"\n'
        'group = "field-north"\n'
        'update_channel = "stable"\n'
        f"{extra_batch}\n"
        f"{defaults_block}"
        f"{stations_block}"
    )


class TestBatchValidation:
    """Every validation rule of ADR-0057 §2.3 gets its own unit test."""

    def test_valid_batch_parses_with_defaults_and_derived_host(self, tmp_path: Path) -> None:
        from _provision import batch

        pubkey = write_test_ssh_pubkey(tmp_path / "op.pub")
        bundle = tmp_path / "dummy.slot.tar"
        bundle.write_bytes(b"placeholder")
        batch_file = _write_batch(
            tmp_path / "batch.toml",
            f"""
[batch]
id = "spring-2027"
bundle = "{bundle.name}"

[defaults]
latitude = 54.0
longitude = 10.0
timezone = "Europe/Berlin"
language = "en"
microphone_profile = "generic_usb"
microphones_expected = 2
wifi = "bench-wifi"
wifi_country = "DE"
gateway_login = "bench-gw"
ssh_keys = ["{pubkey.name}"]

[[stations]]
name = "Meadow North"
""",
        )

        parsed, issues = batch.parse_and_validate_batch(
            batch_file,
            known_profiles={"generic_usb", "ultramic_384_evo"},
            max_microphones=5,
        )
        assert issues == []
        assert parsed is not None
        assert parsed.batch_id == "spring-2027"
        assert parsed.group == "default"
        assert parsed.update_channel == "stable"
        assert parsed.fleet_url is None
        assert parsed.update_url == "https://updates.silvasonic.de"
        assert len(parsed.stations) == 1
        st = parsed.stations[0]
        assert st.name == "Meadow North"
        assert st.host == "silvasonic-meadow-north"
        assert st.latitude == 54.0
        assert st.longitude == 10.0
        assert st.timezone == "Europe/Berlin"
        assert st.language == "en"
        assert st.microphone_profile == "generic_usb"
        assert st.microphones_expected == 2
        assert st.wifi == "bench-wifi"
        assert st.wifi_country == "DE"
        assert st.gateway_login == "bench-gw"
        assert st.ssh_keys == (pubkey.resolve(),)

    def test_invalid_batch_id_refused_with_line(self, tmp_path: Path) -> None:
        from _provision import batch

        bundle = tmp_path / "b.tar"
        bundle.write_bytes(b"x")
        batch_file = _write_batch(
            tmp_path / "batch.toml",
            f'[batch]\nid = "Bad_ID!"\nbundle = "{bundle}"\n\n'
            '[[stations]]\nname = "A"\ngateway_login = "gw"\n',
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        assert any(i.field == "batch.id" and i.line == 2 for i in issues)

    def test_missing_bundle_file_refused_with_line(self, tmp_path: Path) -> None:
        from _provision import batch

        batch_file = _write_batch(
            tmp_path / "batch.toml",
            '[batch]\nid = "b1"\nbundle = "does-not-exist.tar"\n\n'
            '[[stations]]\nname = "A"\ngateway_login = "gw"\n',
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        assert any(i.field == "batch.bundle" and i.line == 3 for i in issues)

    def test_invalid_bundle_sha256_format_refused(self, tmp_path: Path) -> None:
        from _provision import batch

        bundle = tmp_path / "b.tar"
        bundle.write_bytes(b"x")
        batch_file = _write_batch(
            tmp_path / "batch.toml",
            _minimal_valid_batch_toml(bundle, bundle_sha256="not-a-sha"),
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        assert any(i.field == "batch.bundle_sha256" and i.line == 4 for i in issues)

    def test_fleet_url_must_be_https_without_credentials(self, tmp_path: Path) -> None:
        from _provision import batch

        bundle = tmp_path / "b.tar"
        bundle.write_bytes(b"x")
        batch_file = _write_batch(
            tmp_path / "batch.toml",
            f'[batch]\nid = "b1"\nbundle = "{bundle}"\n'
            'fleet_url = "http://fleet.example.invalid"\n\n'
            '[[stations]]\nname = "A"\ngateway_login = "gw"\n',
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        assert any(i.field == "batch.fleet_url" and i.line == 4 for i in issues)

        # L4c: loopback http:// must also be refused (kills allow_http=True mutation).
        batch_loopback = _write_batch(
            tmp_path / "batch_loopback.toml",
            f'[batch]\nid = "b1"\nbundle = "{bundle}"\n'
            'fleet_url = "http://127.0.0.1:8001"\n\n'
            '[[stations]]\nname = "A"\ngateway_login = "gw"\n',
        )
        _, issues_loopback = batch.parse_and_validate_batch(batch_loopback)
        assert any(
            i.field == "batch.fleet_url" and i.code == "invalid_value" and i.line == 4
            for i in issues_loopback
        )

        batch_cred = _write_batch(
            tmp_path / "batch_cred.toml",
            f'[batch]\nid = "b1"\nbundle = "{bundle}"\n'
            'fleet_url = "https://user:secret@fleet.example.invalid"\n\n'
            '[[stations]]\nname = "A"\ngateway_login = "gw"\n',
        )
        _, issues_cred = batch.parse_and_validate_batch(batch_cred)
        assert any(
            i.field == "batch.fleet_url" and i.code == "secret_in_batch" for i in issues_cred
        )

    def test_invalid_group_refused(self, tmp_path: Path) -> None:
        from _provision import batch

        bundle = tmp_path / "b.tar"
        bundle.write_bytes(b"x")
        batch_file = _write_batch(
            tmp_path / "batch.toml",
            f'[batch]\nid = "b1"\nbundle = "{bundle}"\ngroup = "Upper_Bad"\n\n'
            '[[stations]]\nname = "A"\ngateway_login = "gw"\n',
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        assert any(i.field == "batch.group" and i.line == 4 for i in issues)

    def test_invalid_update_channel_refused(self, tmp_path: Path) -> None:
        from _provision import batch

        bundle = tmp_path / "b.tar"
        bundle.write_bytes(b"x")
        batch_file = _write_batch(
            tmp_path / "batch.toml",
            f'[batch]\nid = "b1"\nbundle = "{bundle}"\nupdate_channel = "nightly"\n\n'
            '[[stations]]\nname = "A"\ngateway_login = "gw"\n',
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        assert any(i.field == "batch.update_channel" and i.line == 4 for i in issues)

    def test_station_name_length_and_uniqueness(self, tmp_path: Path) -> None:
        from _provision import batch

        bundle = tmp_path / "b.tar"
        bundle.write_bytes(b"x")
        long_name = "x" * 101
        batch_file = _write_batch(
            tmp_path / "batch.toml",
            f"""
[batch]
id = "b1"
bundle = "{bundle}"

[[stations]]
name = ""
gateway_login = "gw"

[[stations]]
name = "{long_name}"
gateway_login = "gw"

[[stations]]
name = "Dup"
gateway_login = "gw"

[[stations]]
name = "Dup"
gateway_login = "gw"
""",
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        assert any(i.field == "stations[0].name" for i in issues)
        assert any(i.field == "stations[1].name" for i in issues)
        assert any(
            i.field == "stations[3].name" and "duplicate" in i.message.lower() for i in issues
        )

    def test_station_host_validation_and_uniqueness(self, tmp_path: Path) -> None:
        from _provision import batch

        bundle = tmp_path / "b.tar"
        bundle.write_bytes(b"x")
        batch_file = _write_batch(
            tmp_path / "batch.toml",
            f"""
[batch]
id = "b1"
bundle = "{bundle}"

[[stations]]
name = "One"
host = "-bad-host"
gateway_login = "gw"

[[stations]]
name = "Two"
host = "same-host"
gateway_login = "gw"

[[stations]]
name = "Three"
host = "SAME-HOST"
gateway_login = "gw"
""",
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        assert any(i.field == "stations[0].host" for i in issues)
        assert any(
            i.field == "stations[2].host" and "duplicate" in i.message.lower() for i in issues
        )

    def test_location_bounds_and_pairing(self, tmp_path: Path) -> None:
        from _provision import batch

        bundle = tmp_path / "b.tar"
        bundle.write_bytes(b"x")
        batch_file = _write_batch(
            tmp_path / "batch.toml",
            f"""
[batch]
id = "b1"
bundle = "{bundle}"

[[stations]]
name = "BadLat"
latitude = 91.5
longitude = 10.0
gateway_login = "gw"

[[stations]]
name = "BadLon"
latitude = 50.0
longitude = -181.0
gateway_login = "gw"

[[stations]]
name = "HalfLoc"
latitude = 50.0
gateway_login = "gw"
""",
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        assert any(i.field == "stations[0].latitude" for i in issues)
        assert any(i.field == "stations[1].longitude" for i in issues)
        assert any(
            "longitude" in i.field or "location" in i.field
            for i in issues
            if "stations[2]" in i.field
        )

    def test_invalid_timezone_refused(self, tmp_path: Path) -> None:
        from _provision import batch

        bundle = tmp_path / "b.tar"
        bundle.write_bytes(b"x")
        batch_file = _write_batch(
            tmp_path / "batch.toml",
            f'[batch]\nid = "b1"\nbundle = "{bundle}"\n\n'
            '[[stations]]\nname = "A"\ntimezone = "Mars/Olympus"\ngateway_login = "gw"\n',
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        assert any(i.field == "stations[0].timezone" and i.line == 7 for i in issues)

    def test_unsupported_language_refused(self, tmp_path: Path) -> None:
        from _provision import batch

        bundle = tmp_path / "b.tar"
        bundle.write_bytes(b"x")
        batch_file = _write_batch(
            tmp_path / "batch.toml",
            f'[batch]\nid = "b1"\nbundle = "{bundle}"\n\n'
            '[[stations]]\nname = "A"\nlanguage = "de"\ngateway_login = "gw"\n',
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        assert any(i.field == "stations[0].language" and i.line == 7 for i in issues)

    def test_microphone_profile_and_expected_bounds(self, tmp_path: Path) -> None:
        from _provision import batch

        bundle = tmp_path / "b.tar"
        bundle.write_bytes(b"x")
        batch_file = _write_batch(
            tmp_path / "batch.toml",
            f"""
[batch]
id = "b1"
bundle = "{bundle}"

[[stations]]
name = "A"
microphone_profile = "unknown_mic"
microphones_expected = 6
gateway_login = "gw"

[[stations]]
name = "B"
microphones_expected = -1
gateway_login = "gw"
""",
        )
        _, issues = batch.parse_and_validate_batch(
            batch_file,
            known_profiles={"generic_usb"},
            max_microphones=5,
        )
        assert any(i.field == "stations[0].microphone_profile" for i in issues)
        assert any(i.field == "stations[0].microphones_expected" for i in issues)
        assert any(i.field == "stations[1].microphones_expected" for i in issues)

    def test_wifi_requires_country_and_country_format(self, tmp_path: Path) -> None:
        from _provision import batch

        bundle = tmp_path / "b.tar"
        bundle.write_bytes(b"x")
        batch_file = _write_batch(
            tmp_path / "batch.toml",
            f"""
[batch]
id = "b1"
bundle = "{bundle}"

[[stations]]
name = "NoCountry"
wifi = "site-a"
gateway_login = "gw"

[[stations]]
name = "BadCountry"
wifi = "site-a"
wifi_country = "de"
gateway_login = "gw"
""",
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        assert any(i.field == "stations[0].wifi_country" for i in issues)
        assert any(i.field == "stations[1].wifi_country" for i in issues)

    def test_gateway_login_required(self, tmp_path: Path) -> None:
        from _provision import batch

        bundle = tmp_path / "b.tar"
        bundle.write_bytes(b"x")
        batch_file = _write_batch(
            tmp_path / "batch.toml",
            f'[batch]\nid = "b1"\nbundle = "{bundle}"\n\n[[stations]]\nname = "NoGw"\n',
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        assert any(i.field == "stations[0].gateway_login" for i in issues)

    def test_ssh_keys_missing_and_private_key_refused(self, tmp_path: Path) -> None:
        from _provision import batch

        bundle = tmp_path / "b.tar"
        bundle.write_bytes(b"x")
        priv = tmp_path / "id_ed25519"
        priv.write_text(
            "-----BEGIN OPENSSH PRIVATE KEY-----\nFAKE\n-----END OPENSSH PRIVATE KEY-----\n"
        )
        batch_file = _write_batch(
            tmp_path / "batch.toml",
            f"""
[batch]
id = "b1"
bundle = "{bundle}"

[[stations]]
name = "A"
gateway_login = "gw"
ssh_keys = ["missing.pub", "{priv.name}"]
""",
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        assert any(
            i.field == "stations[0].ssh_keys" and "missing" in i.message.lower() for i in issues
        )
        assert any(
            i.field == "stations[0].ssh_keys" and i.code == "secret_in_batch" for i in issues
        )

    def test_unknown_keys_and_secret_like_keys_and_values_refused_all_at_once(
        self, tmp_path: Path
    ) -> None:
        from _provision import batch

        bundle = tmp_path / "b.tar"
        bundle.write_bytes(b"x")
        batch_file = _write_batch(
            tmp_path / "batch.toml",
            f"""
[batch]
id = "b1"
bundle = "{bundle}"
extra_unknown = "nope"
fleet_token = "sft_should_not_be_here"

[defaults]
unknown_default = 123
wifi_password = "raw-password"

[[stations]]
name = "Alpha"
gateway_login = "admin:{TEST_BCRYPT_HASH}"
wifi = "myssid:mysecretpsk"
wifi_country = "DE"
bogus_key = true
""",
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        # All errors reported in one pass, each carrying its exact line number.
        assert any(
            i.field == "batch.extra_unknown" and i.code == "unknown_key" and i.line == 4
            for i in issues
        )
        assert any(
            i.field == "batch.fleet_token" and i.code == "secret_in_batch" and i.line == 5
            for i in issues
        )
        assert any(
            i.field == "defaults.unknown_default" and i.code == "unknown_key" and i.line == 8
            for i in issues
        )
        assert any(
            i.field == "defaults.wifi_password" and i.code == "secret_in_batch" and i.line == 9
            for i in issues
        )
        assert any(
            i.field == "stations[0].gateway_login" and i.code == "secret_in_batch" and i.line == 13
            for i in issues
        )
        assert any(
            i.field == "stations[0].wifi" and i.code == "secret_in_batch" and i.line == 14
            for i in issues
        )
        assert any(
            i.field == "stations[0].bogus_key" and i.code == "unknown_key" and i.line == 16
            for i in issues
        )
        assert len(issues) >= 7

    def test_line_numbers_stay_accurate_after_bracket_inside_string(self, tmp_path: Path) -> None:
        """F6: '[' inside a quoted string must not corrupt subsequent line numbers."""
        from _provision import batch

        bundle = tmp_path / "b.tar"
        bundle.write_bytes(b"x")
        batch_file = _write_batch(
            tmp_path / "brackets.toml",
            f'[batch]\nid = "b1"\nbundle = "{bundle}"\n\n'
            '[[stations]]\nname = "Ridge [north"\ngateway_login = "gw"\n\n'
            '[[stations]]\nname = "Two"\ntimezone = "No/Zone"\ngateway_login = "gw"\nbogus = 1\n',
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        assert any(i.field == "stations[1].timezone" and i.line == 11 for i in issues), issues
        assert any(i.field == "stations[1].bogus" and i.line == 13 for i in issues), issues

    def test_validation_issue_messages_never_echo_secrets_below_cli(self, tmp_path: Path) -> None:
        """F13: module callers must never receive raw secrets echoed in ValidationIssue.message."""
        from _provision import batch

        bundle = tmp_path / "b.tar"
        bundle.write_bytes(b"x")
        tok = "sft_RAW_SECRET_IN_LANGUAGE_99887766"
        batch_file = _write_batch(
            tmp_path / "secret_echo.toml",
            f'[batch]\nid = "b1"\nbundle = "{bundle}"\n\n'
            f'[[stations]]\nname = "A"\ntimezone = "{TEST_BCRYPT_HASH}"\n'
            f'language = "{tok}"\ngateway_login = "gw"\n',
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        assert issues
        for issue in issues:
            assert TEST_BCRYPT_HASH not in issue.message
            assert tok not in issue.message

    def test_l4b_secret_value_in_free_text_fields_refused_as_secret_in_batch(
        self, tmp_path: Path
    ) -> None:
        """R0/L4b: a bcrypt hash in name or fleet token in host is refused as secret_in_batch."""
        from _provision import batch

        bundle = tmp_path / "b.tar"
        bundle.write_bytes(b"x")
        tok = "sft_FREE_TEXT_HOST_SECRET_123456"
        batch_file = _write_batch(
            tmp_path / "free_text_secret.toml",
            f'[batch]\nid = "b1"\nbundle = "{bundle}"\n\n'
            f'[[stations]]\nname = "{TEST_BCRYPT_HASH}"\n'
            f'host = "{tok}"\ngateway_login = "gw"\n',
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        assert any(i.field == "stations[0].name" and i.code == "secret_in_batch" for i in issues)
        assert any(i.field == "stations[0].host" and i.code == "secret_in_batch" for i in issues)
        for issue in issues:
            assert TEST_BCRYPT_HASH not in issue.message
            assert tok not in issue.message

    def test_l6_raw_64_hex_wpa_key_is_refused_as_reference_name(self, tmp_path: Path) -> None:
        """R0/L6: a raw 64-hex WPA key is refused as secret_in_batch, never a ref name."""
        from _provision import batch
        from _provision import secrets as prov_secrets

        bundle = tmp_path / "b.tar"
        bundle.write_bytes(b"x")
        raw_hex_key = "ab" * 32
        batch_file = _write_batch(
            tmp_path / "hex_psk.toml",
            f'[batch]\nid = "h"\nbundle = "{bundle}"\n\n'
            f'[[stations]]\nname = "A"\ngateway_login = "gw"\n'
            f'wifi = "{raw_hex_key}"\nwifi_country = "DE"\n',
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        assert any(i.field == "stations[0].wifi" and i.code == "secret_in_batch" for i in issues)
        with pytest.raises(prov_secrets.SecretResolutionError):
            prov_secrets.validate_secret_ref(raw_hex_key, field="wifi")


class TestCheckCliAndBundleModels:
    """End-to-end tests of ``provision.py check <batch>`` including bundle & models (ND2)."""

    def test_check_verifies_bundle_fetches_models_from_empty_cache_and_passes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import model_assets
        from _provision import bundle_cache

        built = build_test_slot_bundle(tmp_path / "bundle_build")
        pubkey = write_test_ssh_pubkey(tmp_path / "op.pub")
        cache_dir = tmp_path / "cache"
        batch_file = _write_batch(
            tmp_path / "batch.toml",
            _minimal_valid_batch_toml(
                built.bundle_path,
                bundle_sha256=built.bundle_sha256,
                defaults=(
                    'timezone = "Europe/Berlin"\n'
                    'microphone_profile = "generic_usb"\n'
                    "microphones_expected = 2\n"
                    f'ssh_keys = ["{pubkey}"]\n'
                ),
            ),
        )

        # Serve the release manifest's HTTPS model URLs from in-memory blobs (no network).
        fetched_urls: list[str] = []

        def _fake_download(url: str, temp_path: Path, *, timeout_s: float) -> tuple[int, str]:
            del timeout_s
            fetched_urls.append(url)
            rel = url.removeprefix("https://models.example.invalid/")
            blob = built.model_blobs[rel]
            temp_path.write_bytes(blob)
            return len(blob), hashlib.sha256(blob).hexdigest()

        monkeypatch.setattr(model_assets, "_download_to_temp", _fake_download)

        result = bundle_cache.prepare_bundle_and_models(
            built.bundle_path,
            expected_sha256=built.bundle_sha256,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
        )
        assert result.bundle_manifest.release == built.release
        assert result.max_microphones == 5
        assert "generic_usb" in result.profile_slugs
        assert len(fetched_urls) == len(built.model_blobs)
        for rel_path, blob in built.model_blobs.items():
            assert (result.models_dir / rel_path).read_bytes() == blob

        # Now run CLI check against the populated cache — succeeds and prints summary.
        proc = subprocess.run(
            [
                sys.executable,
                str(PROVISION_SCRIPT),
                "check",
                str(batch_file),
                "--keyring",
                str(built.keyring_path),
                "--cache-dir",
                str(cache_dir),
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        payload: dict[str, Any] = json.loads(proc.stdout)
        assert payload["ok"] is True
        assert payload["batch_id"] == "spring-2027"
        assert payload["station_count"] == 1

    def test_check_refuses_bundle_whose_two_model_lists_differ(self, tmp_path: Path) -> None:
        from _provision import bundle_cache

        blob_a = b"model-a-bytes"
        blob_b = b"model-b-bytes"
        release_models = [
            {
                "id": "m-a",
                "path": "birdnet/a.bin",
                "source_url": "https://models.example.invalid/birdnet/a.bin",
                "size_bytes": len(blob_a),
                "sha256": hashlib.sha256(blob_a).hexdigest(),
                "license": "MIT",
            }
        ]
        # Bundle manifest pins a different hash than the root image's release manifest.
        bundle_models = [
            {
                "id": "m-a",
                "path": "birdnet/a.bin",
                "size_bytes": len(blob_a),
                "sha256": hashlib.sha256(blob_b).hexdigest(),
            }
        ]
        built = build_test_slot_bundle(
            tmp_path / "mismatch",
            bundle_models=bundle_models,
            release_models=release_models,
            model_blobs={"birdnet/a.bin": blob_a},
        )
        with pytest.raises(bundle_cache.BundleCheckError, match="model"):
            bundle_cache.prepare_bundle_and_models(
                built.bundle_path,
                expected_sha256=built.bundle_sha256,
                keyring_path=built.keyring_path,
                cache_dir=tmp_path / "cache",
            )

    def test_check_refuses_certificate_expiring_within_180_days(self, tmp_path: Path) -> None:
        from _provision import bundle_cache

        built = build_test_slot_bundle(tmp_path / "short_cert", cert_days=90)
        with pytest.raises(bundle_cache.BundleCheckError, match="180"):
            bundle_cache.prepare_bundle_and_models(
                built.bundle_path,
                expected_sha256=built.bundle_sha256,
                keyring_path=built.keyring_path,
                cache_dir=tmp_path / "cache",
            )

    def test_check_refuses_wrong_platform(self, tmp_path: Path) -> None:
        from _provision import bundle_cache

        built = build_test_slot_bundle(tmp_path / "wrong_plat", platform="x86_64-vm")
        with pytest.raises(bundle_cache.BundleCheckError, match="rpi5-arm64"):
            bundle_cache.prepare_bundle_and_models(
                built.bundle_path,
                expected_sha256=built.bundle_sha256,
                keyring_path=built.keyring_path,
                cache_dir=tmp_path / "cache",
            )

    def test_check_cli_reports_multiple_errors_with_lines_at_once(self, tmp_path: Path) -> None:
        built = build_test_slot_bundle(tmp_path / "b")
        cache_dir = tmp_path / "cache"
        # L9: seed local model cache so this unit test never attempts an outbound network fetch.
        for rel_path, blob in built.model_blobs.items():
            dst = cache_dir / "models" / rel_path
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(blob)
        batch_file = _write_batch(
            tmp_path / "bad.toml",
            f"""
[batch]
id = "BAD ID"
bundle = "{built.bundle_path}"
update_channel = "invalid"
extra = "nope"

[[stations]]
name = "One"
wifi = "site-a"
timezone = "No/SuchZone"
""",
        )
        proc = subprocess.run(
            [
                sys.executable,
                str(PROVISION_SCRIPT),
                "check",
                str(batch_file),
                "--keyring",
                str(built.keyring_path),
                "--cache-dir",
                str(cache_dir),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0
        combined = proc.stdout + proc.stderr
        assert "batch.id" in combined
        assert "batch.update_channel" in combined
        assert "batch.extra" in combined
        assert "stations[0].wifi_country" in combined
        assert "stations[0].timezone" in combined
        assert "stations[0].gateway_login" in combined
        assert ":2:" in combined

    def test_check_reports_format_and_release_aware_errors_together_in_one_run(
        self, tmp_path: Path
    ) -> None:
        """F5 & M3: format errors must not hide release-aware profile/microphone errors."""
        built = build_test_slot_bundle(tmp_path / "b")
        cache_dir = tmp_path / "cache"
        for rel_path, blob in built.model_blobs.items():
            dst = cache_dir / "models" / rel_path
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(blob)

        batch_file = _write_batch(
            tmp_path / "combined.toml",
            f'[batch]\nid = "b1"\nbundle = "{built.bundle_path}"\ngroup = "Bad_Group"\n\n'
            '[[stations]]\nname = "One"\ngateway_login = "gw"\n'
            'microphone_profile = "no_such_profile"\nmicrophones_expected = 9\n',
        )
        proc = subprocess.run(
            [
                sys.executable,
                str(PROVISION_SCRIPT),
                "check",
                str(batch_file),
                "--keyring",
                str(built.keyring_path),
                "--cache-dir",
                str(cache_dir),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0
        combined = proc.stdout + proc.stderr
        assert "batch.group" in combined
        assert "stations[0].microphone_profile" in combined
        assert "stations[0].microphones_expected" in combined

    def test_check_refuses_mismatched_bundle_sha256(self, tmp_path: Path) -> None:
        """F4 (M1): a syntactically valid but mismatched bundle_sha256 must be refused."""
        from _provision import bundle_cache

        built = build_test_slot_bundle(tmp_path / "sha_mismatch")
        wrong_sha = "0" * 64
        assert wrong_sha != built.bundle_sha256
        with pytest.raises(bundle_cache.BundleCheckError, match="SHA-256 mismatch"):
            bundle_cache.prepare_bundle_and_models(
                built.bundle_path,
                expected_sha256=wrong_sha,
                keyring_path=built.keyring_path,
                cache_dir=tmp_path / "cache",
            )

    def test_check_refuses_bundle_model_path_and_id_mismatches(self, tmp_path: Path) -> None:
        """F4 (M14a, M14b): bundle and release model lists differing in path or id are refused."""
        from _provision import bundle_cache

        blob_a = b"model-a-bytes"
        sha_a = hashlib.sha256(blob_a).hexdigest()
        release_models = [
            {
                "id": "m-a",
                "path": "birdnet/a.bin",
                "source_url": "https://models.example.invalid/birdnet/a.bin",
                "size_bytes": len(blob_a),
                "sha256": sha_a,
                "license": "MIT",
            }
        ]

        # M14a: same id & hash, different path.
        built_path = build_test_slot_bundle(
            tmp_path / "diff_path",
            bundle_models=[
                {
                    "id": "m-a",
                    "path": "birdnet/other.bin",
                    "size_bytes": len(blob_a),
                    "sha256": sha_a,
                }
            ],
            release_models=release_models,
            model_blobs={"birdnet/a.bin": blob_a},
        )
        with pytest.raises(bundle_cache.BundleCheckError, match="path"):
            bundle_cache.prepare_bundle_and_models(
                built_path.bundle_path,
                expected_sha256=built_path.bundle_sha256,
                keyring_path=built_path.keyring_path,
                cache_dir=tmp_path / "cache_path",
            )

        # M14b: different model identifier set.
        built_id = build_test_slot_bundle(
            tmp_path / "diff_id",
            bundle_models=[
                {
                    "id": "m-other",
                    "path": "birdnet/a.bin",
                    "size_bytes": len(blob_a),
                    "sha256": sha_a,
                }
            ],
            release_models=release_models,
            model_blobs={"birdnet/a.bin": blob_a},
        )
        with pytest.raises(bundle_cache.BundleCheckError, match="differ"):
            bundle_cache.prepare_bundle_and_models(
                built_id.bundle_path,
                expected_sha256=built_id.bundle_sha256,
                keyring_path=built_id.keyring_path,
                cache_dir=tmp_path / "cache_id",
            )

    def test_check_cli_refuses_host_already_written_under_another_name(
        self, tmp_path: Path
    ) -> None:
        """F4 (M11): a host already written in the ledger under another station name is refused."""
        from _provision import ledger

        built = build_test_slot_bundle(tmp_path / "host_dup")
        cache_dir = tmp_path / "cache"
        for rel_path, blob in built.model_blobs.items():
            dst = cache_dir / "models" / rel_path
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(blob)

        batch_file = _write_batch(
            tmp_path / "host_dup.toml",
            f'[batch]\nid = "b1"\nbundle = "{built.bundle_path}"\n\n'
            '[[stations]]\nname = "New Name"\nhost = "silvasonic-shared"\ngateway_login = "gw"\n',
        )
        lp = ledger.ledger_path_for_batch(batch_file)
        ledger.append_event(
            lp,
            ledger.LedgerEvent(
                event="written",
                batch_id="b1",
                station_id=str(uuid.uuid4()),
                name="Old Name",
                host="silvasonic-shared",
            ),
        )
        proc = subprocess.run(
            [
                sys.executable,
                str(PROVISION_SCRIPT),
                "check",
                str(batch_file),
                "--keyring",
                str(built.keyring_path),
                "--cache-dir",
                str(cache_dir),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0
        combined = proc.stdout + proc.stderr
        assert "stations[0].host" in combined
        assert "already_written" in combined

    def test_check_cli_refuses_name_already_written_under_another_host(
        self, tmp_path: Path
    ) -> None:
        """L1 (B24): a station name already written in the ledger is refused with a new host."""
        from _provision import ledger

        built = build_test_slot_bundle(tmp_path / "name_dup")
        cache_dir = tmp_path / "cache"
        for rel_path, blob in built.model_blobs.items():
            dst = cache_dir / "models" / rel_path
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(blob)

        batch_file = _write_batch(
            tmp_path / "name_dup.toml",
            f'[batch]\nid = "b1"\nbundle = "{built.bundle_path}"\n\n'
            '[[stations]]\nname = "Meadow North"\nhost = "silvasonic-fresh-host"\n'
            'gateway_login = "gw"\n',
        )
        lp = ledger.ledger_path_for_batch(batch_file)
        ledger.append_event(
            lp,
            ledger.LedgerEvent(
                event="written",
                batch_id="b1",
                station_id=str(uuid.uuid4()),
                name="Meadow North",
                host="silvasonic-different-host",
            ),
        )
        proc = subprocess.run(
            [
                sys.executable,
                str(PROVISION_SCRIPT),
                "check",
                str(batch_file),
                "--keyring",
                str(built.keyring_path),
                "--cache-dir",
                str(cache_dir),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0
        combined = proc.stdout + proc.stderr
        assert "stations[0].name" in combined
        assert "already_written" in combined
        assert "stations[0].host" not in combined

    def test_exact_lines_for_multiline_ssh_keys_url_token_and_bundle_errors(
        self, tmp_path: Path
    ) -> None:
        """L8: multi-line ssh_keys, URL tokens, and bundle errors carry exact line numbers."""
        from _provision import batch

        garbage_bundle = tmp_path / "garbage.tar"
        garbage_bundle.write_bytes(b"not a tar archive" * 10)
        batch_file = _write_batch(
            tmp_path / "lines_l8.toml",
            f'[batch]\nid = "b1"\nbundle = "{garbage_bundle}"\n'
            'fleet_url = "https://fleet.example.invalid/?t=sft_ABCDEFGHIJKLMNOPQRSTUVWX"\n\n'
            '[[stations]]\nname = "Alpha"\ngateway_login = "gw"\n'
            'ssh_keys = [\n  "missing-a.pub",\n  "missing-b.pub",\n]\n',
        )
        _, issues = batch.parse_and_validate_batch(batch_file)
        # URL token is reported on batch.fleet_url line 4 (not field 'batch' at line 1).
        assert any(
            i.field == "batch.fleet_url" and i.code == "secret_in_batch" and i.line == 4
            for i in issues
        ), issues
        assert not any(i.field == "batch" and i.code == "secret_in_batch" for i in issues), issues

        # Each missing file in a multi-line ssh_keys array carries its own line (10 and 11).
        ssh_issues = [i for i in issues if i.field == "stations[0].ssh_keys"]
        assert {i.line for i in ssh_issues} == {10, 11}, ssh_issues

        # CLI bundle error carries the exact line of batch.bundle (line 3).
        proc = subprocess.run(
            [
                sys.executable,
                str(PROVISION_SCRIPT),
                "check",
                str(batch_file),
                "--cache-dir",
                str(tmp_path / "cache"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0
        combined = proc.stdout + proc.stderr
        assert f"{batch_file}:3: [bundle]" in combined

    def test_r11_update_mode_defaults_and_update_window_validation_with_lines(
        self, tmp_path: Path
    ) -> None:
        """up2 R11: update_mode default (auto with fleet_url/update_url, else manual) and window."""
        from _provision import batch

        bundle_file = tmp_path / "dummy.slot.tar"
        bundle_file.write_bytes(b"placeholder")

        # 1. Neither fleet_url nor explicit update_url -> update_mode defaults to manual.
        f_none = _write_batch(
            tmp_path / "none.toml",
            f'[batch]\nid = "b1"\nbundle = "{bundle_file}"\n\n'
            '[[stations]]\nname = "Alpha"\ngateway_login = "gw"\n',
        )
        spec_none, issues_none = batch.parse_and_validate_batch(f_none)
        assert issues_none == []
        assert spec_none is not None
        assert spec_none.update_mode == "manual"
        assert spec_none.update_window == "11:00-14:00"

        # 2. fleet_url set -> update_mode defaults to auto.
        f_fleet = _write_batch(
            tmp_path / "fleet.toml",
            f'[batch]\nid = "b1"\nbundle = "{bundle_file}"\n'
            'fleet_url = "https://fleet.example.invalid"\n\n'
            '[[stations]]\nname = "Alpha"\ngateway_login = "gw"\n',
        )
        spec_fleet, issues_fleet = batch.parse_and_validate_batch(f_fleet)
        assert issues_fleet == []
        assert spec_fleet is not None
        assert spec_fleet.update_mode == "auto"

        # 3. Explicit update_url set (without fleet_url) -> update_mode defaults to auto.
        f_upd = _write_batch(
            tmp_path / "upd.toml",
            f'[batch]\nid = "b1"\nbundle = "{bundle_file}"\n'
            'update_url = "https://updates.example.invalid"\n'
            'update_window = "22:00-02:00"\n\n'
            '[[stations]]\nname = "Alpha"\ngateway_login = "gw"\n',
        )
        spec_upd, issues_upd = batch.parse_and_validate_batch(f_upd)
        assert issues_upd == []
        assert spec_upd is not None
        assert spec_upd.update_mode == "auto"
        assert spec_upd.update_window == "22:00-02:00"

        # 4. Explicit update_mode="notify" overrides default.
        f_notify = _write_batch(
            tmp_path / "notify.toml",
            f'[batch]\nid = "b1"\nbundle = "{bundle_file}"\n'
            'fleet_url = "https://fleet.example.invalid"\n'
            'update_mode = "notify"\n\n'
            '[[stations]]\nname = "Alpha"\ngateway_login = "gw"\n',
        )
        spec_notify, issues_notify = batch.parse_and_validate_batch(f_notify)
        assert issues_notify == []
        assert spec_notify is not None
        assert spec_notify.update_mode == "notify"

        # 5. Invalid update_mode and update_window report their exact source lines.
        f_bad = _write_batch(
            tmp_path / "bad.toml",
            f'[batch]\nid = "b1"\nbundle = "{bundle_file}"\n'
            'update_mode = "bogus"\n'
            'update_window = "25:00-14:00"\n\n'
            '[[stations]]\nname = "Alpha"\ngateway_login = "gw"\n'
            'update_window = "12:00-12:00"\n',
        )
        spec_bad, issues_bad = batch.parse_and_validate_batch(f_bad)
        assert spec_bad is None
        assert any(i.field == "batch.update_mode" and i.line == 4 for i in issues_bad), issues_bad
        assert any(i.field == "batch.update_window" and i.line == 5 for i in issues_bad), issues_bad
        assert any(i.field == "stations[0].update_window" and i.line == 10 for i in issues_bad), (
            issues_bad
        )

        # 6. L5: a 20-minute window leaves zero entry margin (20 min remaining rule) -> refused;
        #    [defaults] and [[stations]] overrides of update_mode and update_window work.
        f_narrow = _write_batch(
            tmp_path / "narrow.toml",
            f'[batch]\nid = "b1"\nbundle = "{bundle_file}"\n'
            'update_window = "11:00-11:20"\n\n'
            '[[stations]]\nname = "Alpha"\ngateway_login = "gw"\n',
        )
        spec_narrow, issues_narrow = batch.parse_and_validate_batch(f_narrow)
        assert spec_narrow is None
        assert any(i.field == "batch.update_window" and i.line == 4 for i in issues_narrow), (
            issues_narrow
        )

        f_override = _write_batch(
            tmp_path / "override.toml",
            f'[batch]\nid = "b1"\nbundle = "{bundle_file}"\n'
            'fleet_url = "https://fleet.example.invalid"\n\n'
            "[defaults]\n"
            'update_mode = "notify"\n'
            'update_window = "10:00-12:00"\n\n'
            '[[stations]]\nname = "Alpha"\ngateway_login = "gw"\n\n'
            '[[stations]]\nname = "Beta"\ngateway_login = "gw"\n'
            'update_mode = "manual"\n'
            'update_window = "23:00-01:00"\n',
        )
        spec_ov, issues_ov = batch.parse_and_validate_batch(f_override)
        assert issues_ov == [] and spec_ov is not None
        assert spec_ov.stations[0].update_mode == "notify"
        assert spec_ov.stations[0].update_window == "10:00-12:00"
        assert spec_ov.stations[1].update_mode == "manual"
        assert spec_ov.stations[1].update_window == "23:00-01:00"
