"""Unit and property tests for station staging, guards, R5, and R6 (ADR-0057 §2.5, §2.8, §2.9)."""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import os
import random
import re
import signal
import stat
import subprocess
import sys
import threading
import time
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
LAYOUT_DIR = REPO_ROOT / "deploy" / "layout"
SLOT_DIR = REPO_ROOT / "deploy" / "slot" / "usr" / "local" / "libexec"
PROVISIONING_DOC = REPO_ROOT / "docs" / "deployment" / "provisioning.md"

for _p in (PROVISION_DIR, LAYOUT_DIR, SLOT_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from silvasonic_layout import persistence  # noqa: E402
from silvasonic_slot import autoboot, provisioned, state  # noqa: E402


def _build_prepared(tmp_path: Path, *, name: str = "b") -> tuple[Any, Any]:
    from _provision import bundle_cache

    built = build_test_slot_bundle(tmp_path / f"src_{name}")
    cache_dir = tmp_path / f"cache_{name}"
    models_dir = cache_dir / "models"
    for rel_path, blob in built.model_blobs.items():
        dst = models_dir / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(blob)
    prepared = bundle_cache.prepare_bundle_and_models(
        built.bundle_path,
        expected_sha256=built.bundle_sha256,
        keyring_path=built.keyring_path,
        cache_dir=cache_dir,
    )
    return built, prepared


def _make_batch_spec(
    tmp_path: Path,
    built: Any,
    *,
    station_names: list[str] | None = None,
    with_wifi: bool = True,
    with_fleet: bool = True,
    with_ssh_key: bool = True,
    with_network_helper: bool = False,
    with_station_env: bool = False,
) -> Any:
    from _provision import batch

    names = station_names or ["Meadow North"]
    pubkey = write_test_ssh_pubkey(tmp_path / "op.pub")
    fleet_line = 'fleet_url = "https://fleet.example.invalid"\n' if with_fleet else ""
    wifi_lines = 'wifi = "bench-wifi"\nwifi_country = "DE"\n' if with_wifi else ""
    ssh_line = f'ssh_keys = ["{pubkey}"]\n' if with_ssh_key else "ssh_keys = []\n"
    nh_line = "network_helper = true\n" if with_network_helper else ""
    st_env_line = (
        '[defaults.station_env]\nSILVASONIC_API_WRITES_ENABLED = "true"\n'
        if with_station_env
        else ""
    )
    stations_toml = "\n".join(f'[[stations]]\nname = "{nm}"\n' for nm in names)
    batch_file = tmp_path / "batch.toml"
    batch_file.write_text(
        f"""
[batch]
id = "spring-2027"
bundle = "{built.bundle_path}"
bundle_sha256 = "{built.bundle_sha256}"
{fleet_line}group = "field-north"
update_channel = "beta"

[defaults]
latitude = 54.0
longitude = 10.0
timezone = "Europe/Berlin"
language = "en"
microphone_profile = "generic_usb"
microphones_expected = 2
{wifi_lines}gateway_login = "bench-gw"
{ssh_line}{nh_line}{st_env_line}
{stations_toml}
""",
        encoding="utf-8",
    )
    spec, issues = batch.parse_and_validate_batch(
        batch_file,
        known_profiles={"generic_usb", "ultramic_384_evo"},
        max_microphones=5,
    )
    assert issues == [], issues
    assert spec is not None
    return spec


class TestStagedTreeAndManifest:
    """Every row of ADR-0057 §2.5 made by 'writer' is staged with exact manifest and 0700 RAM."""

    def test_stages_every_writer_row_with_exact_manifest_and_cleans_up(
        self, tmp_path: Path
    ) -> None:
        from _provision import secrets as prov_secrets
        from _provision import staging

        built, prepared = _build_prepared(tmp_path)
        spec = _make_batch_spec(
            tmp_path,
            built,
            with_wifi=True,
            with_fleet=True,
            with_ssh_key=True,
            with_network_helper=True,
            with_station_env=True,
        )
        redactor = prov_secrets.SecretRedactor()
        gw_secret = prov_secrets.GatewayLoginSecret(
            user="stationadmin", password_hash=TEST_BCRYPT_HASH
        )
        wifi_secret = prov_secrets.WifiSecret(ssid="BenchNet", psk="TestWifiPassphrase123")
        fleet_token = "sft_test_token_value_112233445566"
        redactor.register_many([gw_secret.password_hash, wifi_secret.psk, fleet_token])

        t_before = time.time()
        with staging.stage_station(
            spec,
            spec.stations[0],
            prepared=prepared,
            gateway_login=gw_secret,
            wifi=wifi_secret,
            fleet_token=fleet_token,
            redactor=redactor,
        ) as staged:
            stage_root = staged.root_dir
            assert stage_root.is_dir()
            st_root = os.lstat(stage_root)
            assert st_root.st_uid == os.geteuid()
            assert stat.S_IMODE(st_root.st_mode) == 0o700
            assert staging.is_in_memory_path(stage_root)

            # 1. bootsel/autoboot.txt (from silvasonic_slot.autoboot)
            assert (staged.bootsel_dir / "autoboot.txt").read_bytes() == autoboot.AUTOBOOT_CONTENT_A

            data = staged.data_dir
            manifest_map = staged.manifest.by_path()

            # 2. update/state.json and update/provisioned.json
            parsed_state = state.read_state(data / "update" / "state.json")
            assert parsed_state is not None
            assert parsed_state.confirmed_slot == "a"
            assert parsed_state.slots["a"].status == "confirmed"
            assert parsed_state.slots["a"].confirmed_once is True
            assert parsed_state.slots["a"].release == built.release
            assert parsed_state.slots["b"].status == "written"
            assert parsed_state.slots["b"].confirmed_once is False
            assert parsed_state.slots["b"].release == built.release

            parsed_mark = provisioned.read_provisioned_mark(data / "update" / "provisioned.json")
            assert parsed_mark is not None
            assert parsed_mark.state == "pending"
            assert parsed_mark.microphones_expected == 2

            # 3. silvasonic/ and silvasonic/models/ with verified model files
            assert manifest_map["silvasonic"].uid == 450
            assert manifest_map["silvasonic"].mode == 0o755
            assert manifest_map["silvasonic/models"].uid == 450
            assert manifest_map["silvasonic/models"].mode == 0o755
            for rel_path, blob in built.model_blobs.items():
                model_file = data / "silvasonic" / "models" / rel_path
                assert model_file.read_bytes() == blob
                entry = manifest_map[f"silvasonic/models/{rel_path}"]
                assert (entry.uid, entry.gid, entry.mode) == (450, 450, 0o644)

            # 4. identity/ files
            sid_text = (data / "identity" / "station-id").read_text(encoding="utf-8").strip()
            parsed_uuid = uuid.UUID(sid_text)
            assert parsed_uuid.version == 7
            assert sid_text == staged.station_id
            assert manifest_map["identity/station-id"].mode == 0o644

            enc_raw = (
                (data / "identity" / "credentials" / "encryption-key").read_text("ascii").strip()
            )
            assert len(base64.urlsafe_b64decode(enc_raw)) == 32
            assert manifest_map["identity/credentials"].mode == 0o700
            assert manifest_map["identity/credentials/encryption-key"].mode == 0o600

            seed_text = (data / "identity" / "station-seed.yml").read_text(encoding="utf-8")
            assert "Meadow North" in seed_text
            assert "54.0" in seed_text
            assert "10.0" in seed_text
            assert "Europe/Berlin" in seed_text
            assert "generic_usb" in seed_text
            assert "language:" not in seed_text  # ADR-0057 §2.3: omitted until settings add it

            gw_text = (data / "identity" / "gateway.env").read_text(encoding="utf-8")
            assert "SILVASONIC_GATEWAY_USER=stationadmin" in gw_text
            assert f"SILVASONIC_GATEWAY_PASSWORD_HASH={TEST_BCRYPT_HASH}" in gw_text
            assert manifest_map["identity/gateway.env"].mode == 0o600

            fleet_env = (data / "identity" / "fleet.env").read_text(encoding="utf-8")
            assert "SILVASONIC_FLEET_URL=https://fleet.example.invalid" in fleet_env
            assert (data / "identity" / "credentials" / "fleet-token").read_text(
                "ascii"
            ).strip() == fleet_token
            assert (
                manifest_map["identity/fleet.env"].uid,
                manifest_map["identity/fleet.env"].gid,
                manifest_map["identity/fleet.env"].mode,
            ) == (0, 450, 0o640)
            assert manifest_map["identity/credentials/fleet-token"].mode == 0o600

            update_env = (data / "identity" / "update.env").read_text(encoding="utf-8")
            assert "SILVASONIC_UPDATE_URL=https://updates.silvasonic.de" in update_env
            assert "SILVASONIC_UPDATE_CHANNEL=beta" in update_env
            assert "SILVASONIC_UPDATE_GROUP=field-north" in update_env
            assert "SILVASONIC_UPDATE_MODE=auto" in update_env
            assert "SILVASONIC_UPDATE_WINDOW=11:00-14:00" in update_env
            assert "SILVASONIC_UPDATE_TIMEZONE=Europe/Berlin" in update_env
            assert manifest_map["identity/update.env"].mode == 0o644

            assert (data / "identity" / "network-helper.enabled").is_file()
            assert manifest_map["identity/network-helper.enabled"].mode == 0o644
            st_env_text = (data / "identity" / "station.env").read_text(encoding="utf-8")
            assert "SILVASONIC_API_WRITES_ENABLED=true" in st_env_text
            assert (
                manifest_map["identity/station.env"].uid,
                manifest_map["identity/station.env"].gid,
                manifest_map["identity/station.env"].mode,
            ) == (0, 450, 0o640)

            # 5. host/ files and dirs
            mid = (data / "host" / "machine-id").read_text("ascii")
            assert re.fullmatch(r"[0-9a-f]{32}\n", mid)
            assert manifest_map["host/machine-id"].mode == 0o444

            for algo in ("ed25519", "ecdsa", "rsa"):
                priv = data / "host" / "ssh" / f"ssh_host_{algo}_key"
                pub = data / "host" / "ssh" / f"ssh_host_{algo}_key.pub"
                assert priv.is_file() and pub.is_file()
                assert manifest_map[f"host/ssh/ssh_host_{algo}_key"].mode == 0o600
                assert manifest_map[f"host/ssh/ssh_host_{algo}_key.pub"].mode == 0o644
                assert staged.ssh_host_key_fingerprints[algo].startswith("SHA256:")

            ak = (data / "host" / "ssh" / "authorized_keys" / "station").read_text("utf-8")
            assert "ssh-ed25519" in ak
            assert manifest_map["host/ssh/authorized_keys/station"].mode == 0o644

            assert (data / "host" / "home" / "station").is_dir()
            assert (
                manifest_map["host/home/station"].uid,
                manifest_map["host/home/station"].gid,
                manifest_map["host/home/station"].mode,
            ) == (1000, 1000, 0o750)

            assert (data / "host" / "hostname").read_text("utf-8") == "silvasonic-meadow-north\n"
            assert manifest_map["host/hostname"].mode == 0o644

            nm_files = list((data / "host" / "NetworkManager" / "system-connections").iterdir())
            assert len(nm_files) == 1
            nm_text = nm_files[0].read_text("utf-8")
            assert "ssid=66;101;110;99;104;78;101;116;" in nm_text
            assert "psk=TestWifiPassphrase123" in nm_text
            assert (
                manifest_map[f"host/NetworkManager/system-connections/{nm_files[0].name}"].mode
                == 0o600
            )

            assert (data / "host" / "wifi-country").read_text("ascii") == "DE\n"
            assert manifest_map["host/wifi-country"].mode == 0o644

            # Empty dirs created by silvasonic_layout
            for empty_rel, expected_triple in (
                ("host/NetworkManager/state", (0, 0, 0o755)),
                ("host/rfkill", (0, 0, 0o755)),
                ("host/journal", (0, 453, 0o2755)),
                ("host/caddy", (451, 451, 0o750)),
            ):
                assert (data / empty_rel).is_dir()
                assert list((data / empty_rel).iterdir()) == []
                e = manifest_map[empty_rel]
                assert (e.uid, e.gid, e.mode) == expected_triple

            # host/timesync/clock stamped with bench's time
            clock_file = data / "host" / "timesync" / "clock"
            assert clock_file.is_file()
            assert clock_file.stat().st_mtime >= t_before - 2.0
            assert (
                manifest_map["host/timesync/clock"].uid,
                manifest_map["host/timesync/clock"].gid,
                manifest_map["host/timesync/clock"].mode,
            ) == (452, 452, 0o644)

            # host/timezone MUST NOT be written (ADR-0057 §2.5)
            assert not (data / "host" / "timezone").exists()
            assert "host/timezone" not in manifest_map

            # Exact 1-to-1 bijection between filesystem tree under data/ and manifest entries.
            disk_paths: set[str] = {""}
            for p in data.rglob("*"):
                disk_paths.add(p.relative_to(data).as_posix())
            assert disk_paths == set(manifest_map)

            # Manifest JSON carries zero secrets.
            manifest_json = json.dumps(staged.manifest.to_dict())
            for secret in (TEST_BCRYPT_HASH, "TestWifiPassphrase123", fleet_token, enc_raw):
                assert secret not in manifest_json

        # Removed completely on normal exit.
        assert not stage_root.exists()

    def test_custom_image_accounts_and_plaintext_gateway_password_use_abp4(
        self, tmp_path: Path
    ) -> None:
        from dataclasses import replace

        from _provision import secrets as prov_secrets
        from _provision import staging

        built, prepared = _build_prepared(tmp_path)
        custom_accounts = persistence.AccountMap(
            uids={
                "root": 0,
                "silvasonic": 460,
                "caddy": 461,
                "systemd-timesync": 462,
                "silvasonic-update-fetch": 464,
                "station": 1001,
            },
            gids={
                "root": 0,
                "silvasonic": 460,
                "caddy": 461,
                "systemd-timesync": 462,
                "systemd-journal": 463,
                "silvasonic-update-fetch": 464,
                "station": 1001,
            },
        )
        prepared_custom = replace(prepared, accounts=custom_accounts)
        spec = _make_batch_spec(tmp_path, built, with_wifi=False, with_fleet=True)
        gw_plain = prov_secrets.GatewayLoginSecret(user="benchop", password="PlainBenchPassword123")

        with staging.stage_station(
            spec,
            spec.stations[0],
            prepared=prepared_custom,
            gateway_login=gw_plain,
            fleet_token="sft_custom_acct_token_99887766",
        ) as staged:
            mm = staged.manifest.by_path()
            assert (mm["silvasonic"].uid, mm["silvasonic"].gid) == (460, 460)
            assert (mm["silvasonic/models"].uid, mm["silvasonic/models"].gid) == (460, 460)
            assert (mm["identity/fleet.env"].uid, mm["identity/fleet.env"].gid) == (0, 460)
            assert (mm["host/home/station"].uid, mm["host/home/station"].gid) == (1001, 1001)
            assert (mm["host/caddy"].uid, mm["host/caddy"].gid) == (461, 461)
            assert (mm["host/timesync/clock"].uid, mm["host/timesync/clock"].gid) == (462, 462)
            assert (mm["host/journal"].uid, mm["host/journal"].gid) == (0, 463)

            gw_text = (staged.data_dir / "identity" / "gateway.env").read_text("utf-8")
            assert "SILVASONIC_GATEWAY_USER=benchop" in gw_text
            assert "SILVASONIC_GATEWAY_PASSWORD_HASH=$2b$" in gw_text
            assert "PlainBenchPassword123" not in gw_text

    def test_optional_items_omitted_when_unset(self, tmp_path: Path) -> None:
        from _provision import secrets as prov_secrets
        from _provision import staging

        built, prepared = _build_prepared(tmp_path)
        spec = _make_batch_spec(
            tmp_path,
            built,
            with_wifi=False,
            with_fleet=False,
            with_ssh_key=False,
            with_network_helper=False,
            with_station_env=False,
        )
        gw = prov_secrets.GatewayLoginSecret(user="admin", password_hash=TEST_BCRYPT_HASH)

        with staging.stage_station(
            spec,
            spec.stations[0],
            prepared=prepared,
            gateway_login=gw,
            wifi=None,
            fleet_token=None,
        ) as staged:
            data = staged.data_dir
            assert not (data / "identity" / "fleet.env").exists()
            assert not (data / "identity" / "credentials" / "fleet-token").exists()
            assert not (data / "identity" / "station.env").exists()
            assert not (data / "identity" / "network-helper.enabled").exists()
            assert not (data / "host" / "wifi-country").exists()
            assert list((data / "host" / "NetworkManager" / "system-connections").iterdir()) == []
            assert (data / "host" / "ssh" / "authorized_keys" / "station").read_bytes() == b""

    def test_fleet_url_without_token_omits_fleet_env_and_token(self, tmp_path: Path) -> None:
        """F4 (M15 / case N7): fleet_url set without fleet_token must write neither fleet file."""
        from _provision import secrets as prov_secrets
        from _provision import staging

        built, prepared = _build_prepared(tmp_path)
        spec = _make_batch_spec(tmp_path, built, with_wifi=False, with_fleet=True)
        assert spec.fleet_url == "https://fleet.example.invalid"
        gw = prov_secrets.GatewayLoginSecret(user="admin", password_hash=TEST_BCRYPT_HASH)

        with staging.stage_station(
            spec,
            spec.stations[0],
            prepared=prepared,
            gateway_login=gw,
            wifi=None,
            fleet_token=None,
        ) as staged:
            mm = staged.manifest.by_path()
            assert not (staged.data_dir / "identity" / "fleet.env").exists()
            assert not (staged.data_dir / "identity" / "credentials" / "fleet-token").exists()
            assert "identity/fleet.env" not in mm
            assert "identity/credentials/fleet-token" not in mm

    def test_wifi_profile_escapes_glib_keyfile_special_chars(self, tmp_path: Path) -> None:
        """F3: Wi-Fi SSID and PSK must use GLib KeyFile escaping for NetworkManager."""
        from _provision import secrets as prov_secrets
        from _provision import staging

        built, prepared = _build_prepared(tmp_path)
        spec = _make_batch_spec(tmp_path, built, with_wifi=True, with_fleet=False)
        gw = prov_secrets.GatewayLoginSecret(user="admin", password_hash=TEST_BCRYPT_HASH)
        raw_ssid = " Lab;Net"
        raw_psk = r"pa\ss\nword;1 "
        wifi = prov_secrets.WifiSecret(
            ssid=raw_ssid,
            psk=prov_secrets._validate_wifi_psk(raw_psk),
        )

        with staging.stage_station(
            spec,
            spec.stations[0],
            prepared=prepared,
            gateway_login=gw,
            wifi=wifi,
        ) as staged:
            nm_file = next(
                (staged.data_dir / "host" / "NetworkManager" / "system-connections").iterdir()
            )
            text = nm_file.read_text(encoding="utf-8")
            assert "ssid=32;76;97;98;59;78;101;116;\n" in text
            assert "psk=pa\\\\ss\\\\nword;1 \n" in text

            # When libnm (gi NM 1.0) is available on the host, round-trip through it without
            # silently swallowing reader failures (L4).
            nm_avail = subprocess.run(
                [
                    "/usr/bin/python3",
                    "-c",
                    "import gi; gi.require_version('NM', '1.0'); "
                    "from gi.repository import NM, GLib",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if nm_avail.returncode == 0:
                nm_probe = subprocess.run(
                    [
                        "/usr/bin/python3",
                        "-c",
                        (
                            "import json, sys, gi; gi.require_version('NM', '1.0'); "
                            "from gi.repository import NM, GLib; "
                            "kf = GLib.KeyFile(); "
                            "kf.load_from_file(sys.argv[1], GLib.KeyFileFlags.NONE); "
                            "con = NM.keyfile_read(kf, '/', "
                            "NM.KeyfileHandlerFlags.NONE, None, None); "
                            "w = con.get_setting_wireless(); "
                            "s = con.get_setting_wireless_security(); "
                            "print(json.dumps({'ssid': list(w.get_ssid().get_data()), "
                            "'psk': s.get_psk()}))"
                        ),
                        str(nm_file),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert nm_probe.returncode == 0, nm_probe.stderr
                parsed = json.loads(nm_probe.stdout)
                assert bytes(parsed["ssid"]) == raw_ssid.encode("utf-8")
                assert parsed["psk"] == raw_psk

    def test_wifi_profile_encodes_ambiguous_numeric_semicolon_ssid_for_libnm(
        self, tmp_path: Path
    ) -> None:
        """L4: SSIDs matching NM's byte-list syntax (e.g. '12;34;') must encode unambiguously."""
        from _provision import secrets as prov_secrets
        from _provision import staging

        built, prepared = _build_prepared(tmp_path)
        spec = _make_batch_spec(tmp_path, built, with_wifi=True, with_fleet=False)
        gw = prov_secrets.GatewayLoginSecret(user="admin", password_hash=TEST_BCRYPT_HASH)

        nm_avail = subprocess.run(
            [
                "/usr/bin/python3",
                "-c",
                "import gi; gi.require_version('NM', '1.0'); from gi.repository import NM, GLib",
            ],
            capture_output=True,
            text=True,
            check=False,
        )

        for raw_ssid, expected_line in (
            ("12;34;", "ssid=49;50;59;51;52;59;\n"),
            ("12;34", "ssid=49;50;59;51;52;\n"),
            ("a\\;b", "ssid=97;92;59;98;\n"),
            ("12; 34;", "ssid=49;50;59;32;51;52;59;\n"),
            ("BenchNet", "ssid=66;101;110;99;104;78;101;116;\n"),
        ):
            wifi = prov_secrets.WifiSecret(ssid=raw_ssid, psk="passphrase-123")
            with staging.stage_station(
                spec,
                spec.stations[0],
                prepared=prepared,
                gateway_login=gw,
                wifi=wifi,
            ) as staged:
                nm_file = next(
                    (staged.data_dir / "host" / "NetworkManager" / "system-connections").iterdir()
                )
                assert expected_line in nm_file.read_text(encoding="utf-8")
                if nm_avail.returncode == 0:
                    nm_probe = subprocess.run(
                        [
                            "/usr/bin/python3",
                            "-c",
                            (
                                "import json, sys, gi; gi.require_version('NM', '1.0'); "
                                "from gi.repository import NM, GLib; "
                                "kf = GLib.KeyFile(); "
                                "kf.load_from_file(sys.argv[1], GLib.KeyFileFlags.NONE); "
                                "con = NM.keyfile_read(kf, '/', "
                                "NM.KeyfileHandlerFlags.NONE, None, None); "
                                "w = con.get_setting_wireless(); "
                                "print(json.dumps(list(w.get_ssid().get_data())))"
                            ),
                            str(nm_file),
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    assert nm_probe.returncode == 0, nm_probe.stderr
                    assert bytes(json.loads(nm_probe.stdout)) == raw_ssid.encode("utf-8")

    def test_station_seed_survives_unicode_line_separator_u2028(self, tmp_path: Path) -> None:
        """L8: U+2028 / U+2029 in a station name must survive station-seed.yml round-trip."""
        import yaml
        from _provision import batch, staging
        from _provision import secrets as prov_secrets

        built, prepared = _build_prepared(tmp_path)
        tricky_name = "Site \u2028 North"
        bf = tmp_path / "u2028.toml"
        bf.write_text(
            f'[batch]\nid = "u"\nbundle = "{built.bundle_path}"\n\n'
            f'[[stations]]\nname = {json.dumps(tricky_name)}\ngateway_login = "gw"\n',
            encoding="utf-8",
        )
        spec, issues = batch.parse_and_validate_batch(bf)
        assert not issues and spec is not None
        gw = prov_secrets.GatewayLoginSecret(user="admin", password_hash=TEST_BCRYPT_HASH)

        with staging.stage_station(
            spec,
            spec.stations[0],
            prepared=prepared,
            gateway_login=gw,
        ) as staged:
            seed_text = (staged.data_dir / "identity" / "station-seed.yml").read_text("utf-8")
            doc = yaml.safe_load(seed_text)
            assert doc["station"]["name"] == tricky_name

    def test_staging_refuses_corrupted_cached_model_same_size(self, tmp_path: Path) -> None:
        """L1 (B12): staging re-hashes cached models and refuses same-size corruption."""
        from _provision import secrets as prov_secrets
        from _provision import staging

        built, prepared = _build_prepared(tmp_path)
        spec = _make_batch_spec(tmp_path, built, with_wifi=False, with_fleet=False)
        gw = prov_secrets.GatewayLoginSecret(user="admin", password_hash=TEST_BCRYPT_HASH)

        # Flip one byte in a cached model while preserving exact byte size.
        rel_path = next(iter(built.model_blobs))
        cached_model = prepared.models_dir / rel_path
        orig = bytearray(cached_model.read_bytes())
        orig[0] ^= 0xFF
        cached_model.write_bytes(bytes(orig))

        with (
            pytest.raises(staging.StagingError, match="SHA-256 mismatch"),
            staging.stage_station(
                spec,
                spec.stations[0],
                prepared=prepared,
                gateway_login=gw,
            ),
        ):
            pass

    def test_small_coordinates_near_zero_parse_as_yaml_floats(self, tmp_path: Path) -> None:
        """F12: coordinates < 1e-4 must not render as YAML 1.1 scientific-notation strings."""
        import yaml
        from _provision import batch, staging
        from _provision import secrets as prov_secrets

        built, prepared = _build_prepared(tmp_path)
        bf = tmp_path / "equator.toml"
        bf.write_text(
            f'[batch]\nid = "eq"\nbundle = "{built.bundle_path}"\n\n'
            '[[stations]]\nname = "Equator"\nlatitude = 0.00001\nlongitude = -0.000005\n'
            'gateway_login = "gw"\n',
            encoding="utf-8",
        )
        spec, issues = batch.parse_and_validate_batch(bf)
        assert not issues and spec is not None
        gw = prov_secrets.GatewayLoginSecret(user="admin", password_hash=TEST_BCRYPT_HASH)

        with staging.stage_station(
            spec,
            spec.stations[0],
            prepared=prepared,
            gateway_login=gw,
        ) as staged:
            seed_text = (staged.data_dir / "identity" / "station-seed.yml").read_text("utf-8")
            doc = yaml.safe_load(seed_text)
            assert isinstance(doc["station"]["latitude"], float)
            assert isinstance(doc["station"]["longitude"], float)
            assert doc["station"]["latitude"] == pytest.approx(0.00001)
            assert doc["station"]["longitude"] == pytest.approx(-0.000005)

    def test_refuses_disk_backed_staging_base_and_cleans_on_exception(self, tmp_path: Path) -> None:
        from _provision import secrets as prov_secrets
        from _provision import staging

        built, prepared = _build_prepared(tmp_path)
        spec = _make_batch_spec(tmp_path, built, with_wifi=False, with_fleet=False)
        gw = prov_secrets.GatewayLoginSecret(user="admin", password_hash=TEST_BCRYPT_HASH)

        # Disk-backed path (tmp_path under btrfs/ext4) must be refused.
        if not staging.is_in_memory_path(tmp_path):
            with (
                pytest.raises(staging.StagingError, match=r"in-memory|tmpfs"),
                staging.stage_station(
                    spec,
                    spec.stations[0],
                    prepared=prepared,
                    gateway_login=gw,
                    staging_base=tmp_path,
                ),
            ):
                pass

        # Exception inside context removes the in-memory staged directory.
        captured_root: Path | None = None
        with (
            pytest.raises(RuntimeError, match="boom"),
            staging.stage_station(
                spec,
                spec.stations[0],
                prepared=prepared,
                gateway_login=gw,
            ) as staged,
        ):
            captured_root = staged.root_dir
            assert captured_root.is_dir()
            raise RuntimeError("boom")
        assert captured_root is not None
        assert not captured_root.exists()

    @pytest.mark.parametrize(
        "sig",
        [
            signal.SIGTERM,
            signal.SIGINT,
            signal.SIGHUP,
            signal.SIGQUIT,
            signal.SIGUSR1,
            signal.SIGALRM,
        ],
    )
    def test_staged_tree_removed_on_signal(self, tmp_path: Path, sig: signal.Signals) -> None:
        built, _ = _build_prepared(tmp_path)
        cache_dir = tmp_path / "cache_b"
        helper_code = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(PROVISION_DIR)!r})
from _provision import batch, bundle_cache, secrets as prov_secrets, staging

prepared = bundle_cache.prepare_bundle_and_models(
    Path({str(built.bundle_path)!r}),
    expected_sha256={built.bundle_sha256!r},
    keyring_path=Path({str(built.keyring_path)!r}),
    cache_dir=Path({str(cache_dir)!r}),
)
bf = Path({str(tmp_path / "sig_batch.toml")!r})
bf.write_text(
    '[batch]\\nid = "sig"\\nbundle = "{built.bundle_path}"\\n\\n'
    '[[stations]]\\nname = "SigOne"\\ngateway_login = "gw"\\n',
    encoding="utf-8",
)
spec, issues = batch.parse_and_validate_batch(bf)
assert not issues and spec is not None
gw = prov_secrets.GatewayLoginSecret(user="admin", password_hash={TEST_BCRYPT_HASH!r})
with staging.stage_station(spec, spec.stations[0], prepared=prepared, gateway_login=gw) as st:
    print(str(st.root_dir), flush=True)
    # A signal that lands just before a sleep is handled after it: keep each one short.
    for _ in range(1200):
        time.sleep(0.05)
"""
        proc = subprocess.Popen(
            [sys.executable, "-c", helper_code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        assert line, proc.stderr.read() if proc.stderr else "no output"
        staged_path = Path(line)
        assert staged_path.is_dir()
        assert stat.S_IMODE(os.lstat(staged_path).st_mode) == 0o700

        proc.send_signal(sig)
        proc.wait(timeout=10.0)
        assert proc.returncode != 0
        assert not staged_path.exists()

    def test_signal_during_registration_does_not_hang_the_cleanup(self) -> None:
        """The handler runs in the thread that may hold the lock: Ctrl-C would hang for good."""
        from _provision import staging

        cleaned = threading.Event()

        def interrupted_while_registering() -> None:
            with staging._ACTIVE_LOCK:
                staging._cleanup_all_active()
            cleaned.set()

        threading.Thread(target=interrupted_while_registering, daemon=True).start()
        assert cleaned.wait(timeout=10.0)

    def test_stale_staging_dirs_of_dead_pids_swept_on_start(self, tmp_path: Path) -> None:
        """F7: stale staging directories left by dead PIDs are swept; live PIDs stay untouched."""
        from _provision import secrets as prov_secrets
        from _provision import staging

        built, prepared = _build_prepared(tmp_path)
        spec = _make_batch_spec(tmp_path, built, with_wifi=False, with_fleet=False)
        gw = prov_secrets.GatewayLoginSecret(user="admin", password_hash=TEST_BCRYPT_HASH)

        # Obtain a guaranteed-dead PID from an exited subprocess.
        short_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_pid = short_proc.pid
        short_proc.wait(timeout=10.0)

        stale_dir = Path("/dev/shm") / f"silvasonic-provision-{dead_pid}-stale-test"
        live_dir = Path("/dev/shm") / f"silvasonic-provision-{os.getpid()}-live-test"
        stale_dir.mkdir(mode=0o700, exist_ok=True)
        (stale_dir / "leftover").write_text("stale", encoding="utf-8")
        live_dir.mkdir(mode=0o700, exist_ok=True)
        (live_dir / "keep").write_text("live", encoding="utf-8")
        try:
            with staging.stage_station(
                spec,
                spec.stations[0],
                prepared=prepared,
                gateway_login=gw,
            ):
                assert not stale_dir.exists()
                assert live_dir.exists()
        finally:
            import shutil

            shutil.rmtree(stale_dir, ignore_errors=True)
            shutil.rmtree(live_dir, ignore_errors=True)

    def test_staged_tree_removed_on_atexit_when_context_not_exited(self, tmp_path: Path) -> None:
        """Direct proof of atexit cleanup if a caller exits without calling __exit__."""
        built, _ = _build_prepared(tmp_path)
        cache_dir = tmp_path / "cache_b"
        helper_code = f"""
import sys
from pathlib import Path
sys.path.insert(0, {str(PROVISION_DIR)!r})
from _provision import batch, bundle_cache, secrets as prov_secrets, staging

prepared = bundle_cache.prepare_bundle_and_models(
    Path({str(built.bundle_path)!r}),
    expected_sha256={built.bundle_sha256!r},
    keyring_path=Path({str(built.keyring_path)!r}),
    cache_dir=Path({str(cache_dir)!r}),
)
bf = Path({str(tmp_path / "atexit_batch.toml")!r})
bf.write_text(
    '[batch]\\nid = "ax"\\nbundle = "{built.bundle_path}"\\n\\n'
    '[[stations]]\\nname = "AxOne"\\ngateway_login = "gw"\\n',
    encoding="utf-8",
)
spec, issues = batch.parse_and_validate_batch(bf)
assert not issues and spec is not None
gw = prov_secrets.GatewayLoginSecret(user="admin", password_hash={TEST_BCRYPT_HASH!r})
ctx = staging.stage_station(spec, spec.stations[0], prepared=prepared, gateway_login=gw)
st = ctx.__enter__()
# L4a: disable generator finally cleanup so ONLY the registered atexit handler removes the tree.
staging._unregister_and_remove_dir = lambda _p: None
print(str(st.root_dir), flush=True)
"""
        proc = subprocess.run(
            [sys.executable, "-c", helper_code],
            capture_output=True,
            text=True,
            timeout=20.0,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        staged_path = Path(proc.stdout.strip())
        assert staged_path.name.startswith("silvasonic-provision-")
        assert not staged_path.exists()


class TestAbp4GuardsAndImports:
    """Guards from chief_1.md (abp4 L1 & L2) and stdlib-only / no-copy checks."""

    def test_l2_guard_refuses_missing_wrong_mode_or_symlink_staging_dir(
        self, tmp_path: Path
    ) -> None:
        from _provision import staging

        # Missing root -> refused, not created.
        missing_root = tmp_path / "does_not_exist"
        with pytest.raises(staging.StagingError):
            staging.verify_staged_identity_dir(
                missing_root, missing_root / "data", missing_root / "data" / "identity"
            )
        assert not missing_root.exists()

        # Mode 0755 on staging root -> refused (must be 0700).
        bad_mode_root = tmp_path / "loose_root"
        (bad_mode_root / "data" / "identity").mkdir(parents=True)
        os.chmod(bad_mode_root, 0o755)
        os.chmod(bad_mode_root / "data", 0o700)
        with pytest.raises(staging.StagingError, match="0700"):
            staging.verify_staged_identity_dir(
                bad_mode_root, bad_mode_root / "data", bad_mode_root / "data" / "identity"
            )

        # Missing identity dir inside 0700 root -> refused, never silently created by abp4.
        missing_id_root = tmp_path / "missing_id"
        (missing_id_root / "data").mkdir(parents=True)
        os.chmod(missing_id_root, 0o700)
        os.chmod(missing_id_root / "data", 0o700)
        with pytest.raises(staging.StagingError, match="identity"):
            staging.verify_staged_identity_dir(
                missing_id_root, missing_id_root / "data", missing_id_root / "data" / "identity"
            )
        assert not (missing_id_root / "data" / "identity").exists()

        # Symlink identity dir -> refused.
        sym_root = tmp_path / "sym_root"
        (sym_root / "data").mkdir(parents=True)
        target = tmp_path / "outside"
        target.mkdir()
        os.symlink(target, sym_root / "data" / "identity")
        os.chmod(sym_root, 0o700)
        os.chmod(sym_root / "data", 0o700)
        with pytest.raises(staging.StagingError, match="symlink"):
            staging.verify_staged_identity_dir(
                sym_root, sym_root / "data", sym_root / "data" / "identity"
            )

    def test_l2_guard_runs_inside_stage_station_when_identity_dir_missing(
        self, tmp_path: Path
    ) -> None:
        """F4 (M2): stage_station itself invokes the L2 guard before abp4 can create identity/."""
        from _provision import secrets as prov_secrets
        from _provision import staging

        built, prepared = _build_prepared(tmp_path)
        spec = _make_batch_spec(tmp_path, built, with_wifi=False, with_fleet=False)
        gw = prov_secrets.GatewayLoginSecret(user="admin", password_hash=TEST_BCRYPT_HASH)

        # Build a persistence.tsv lacking 'identity' so data/identity is absent at write time.
        orig_tsv = (REPO_ROOT / "deploy" / "image" / "persistence.tsv").read_text(encoding="utf-8")
        no_identity_lines = [ln for ln in orig_tsv.splitlines() if "\tidentity\t" not in ln]
        custom_tsv = tmp_path / "persistence_no_identity.tsv"
        custom_tsv.write_text("\n".join(no_identity_lines) + "\n", encoding="utf-8")

        with (
            pytest.raises(staging.StagingError, match="staged identity dir"),
            staging.stage_station(
                spec,
                spec.stations[0],
                prepared=prepared,
                gateway_login=gw,
                persistence_tsv=custom_tsv,
            ),
        ):
            pass

    def test_l1_guard_set_fleet_receives_every_value_explicitly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from _provision import secrets as prov_secrets
        from _provision import staging

        built, prepared = _build_prepared(tmp_path)
        spec = _make_batch_spec(tmp_path, built, with_wifi=False, with_fleet=True)
        gw = prov_secrets.GatewayLoginSecret(user="admin", password_hash=TEST_BCRYPT_HASH)

        install_mod = staging.load_abp4_install_module()
        real_set_fleet = install_mod.set_fleet
        recorded_calls: list[dict[str, Any]] = []

        def _spy_set_fleet(identity_dir: Path, **kwargs: Any) -> dict[str, Any]:
            recorded_calls.append(dict(kwargs))
            return real_set_fleet(identity_dir, **kwargs)

        monkeypatch.setattr(install_mod, "set_fleet", _spy_set_fleet)

        with staging.stage_station(
            spec,
            spec.stations[0],
            prepared=prepared,
            gateway_login=gw,
            fleet_token="sft_explicit_args_test_12345678",
            fleet_report_interval_s=120.0,
        ) as staged:
            fleet_env = (staged.data_dir / "identity" / "fleet.env").read_text("utf-8")
            assert "SILVASONIC_FLEET_URL=https://fleet.example.invalid" in fleet_env
            assert "SILVASONIC_FLEET_REPORT_INTERVAL_S=120" in fleet_env

        assert len(recorded_calls) == 1
        call = recorded_calls[0]
        # Every parameter of abp4 set_fleet must be passed explicitly on every call (chief_1 L1).
        for required_kw in (
            "url",
            "token",
            "report_interval_s",
            "allow_http",
            "disable",
            "station_gid",
            "dry_run",
            "allow_unprivileged",
        ):
            assert required_kw in call
        assert call["url"] == "https://fleet.example.invalid"
        assert call["report_interval_s"] == 120.0
        assert call["allow_http"] is False
        assert call["disable"] is False
        assert call["station_gid"] == 450
        assert call["allow_unprivileged"] is True

    def test_provision_modules_are_stdlib_plus_repo_imports_only(self) -> None:
        allowed_roots = set(sys.stdlib_module_names) | {
            "_provision",
            "silvasonic_layout",
            "silvasonic_slot",
            "model_assets",
        }
        for py_file in sorted(PROVISION_DIR.rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        assert top in allowed_roots, f"{py_file}: forbidden import {alias.name!r}"
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".", 1)[0]
                    assert top in allowed_roots, f"{py_file}: forbidden import {node.module!r}"


class TestDeviceUniquenessProperty:
    """R5 property: two stations share no device-unique value; re-staging keeps id only."""

    def test_two_stations_share_no_device_values_and_restage_rotates_all_except_id(
        self, tmp_path: Path
    ) -> None:
        from _provision import secrets as prov_secrets
        from _provision import staging

        built, prepared = _build_prepared(tmp_path)
        rng = random.Random(20261224)

        def _extract_device_snapshot(staged: Any) -> dict[str, Any]:
            data = staged.data_dir
            nm_file = next((data / "host" / "NetworkManager" / "system-connections").iterdir())
            nm_text = nm_file.read_text("utf-8")
            uuid_match = re.search(r"^uuid=(.+)$", nm_text, re.MULTILINE)
            assert uuid_match is not None
            return {
                "station_id": (data / "identity" / "station-id").read_text("ascii").strip(),
                "encryption_key": (data / "identity" / "credentials" / "encryption-key")
                .read_text("ascii")
                .strip(),
                "fleet_token": (data / "identity" / "credentials" / "fleet-token")
                .read_text("ascii")
                .strip(),
                "machine_id": (data / "host" / "machine-id").read_text("ascii").strip(),
                "hostname": (data / "host" / "hostname").read_text("utf-8").strip(),
                "seed_yml": (data / "identity" / "station-seed.yml").read_text("utf-8"),
                "nm_uuid": uuid_match.group(1).strip(),
                "ssh_ed25519_priv": (data / "host" / "ssh" / "ssh_host_ed25519_key").read_text(
                    "utf-8"
                ),
                "ssh_ed25519_pub": (data / "host" / "ssh" / "ssh_host_ed25519_key.pub").read_text(
                    "utf-8"
                ),
                "ssh_ecdsa_priv": (data / "host" / "ssh" / "ssh_host_ecdsa_key").read_text("utf-8"),
                "ssh_ecdsa_pub": (data / "host" / "ssh" / "ssh_host_ecdsa_key.pub").read_text(
                    "utf-8"
                ),
                "ssh_rsa_priv": (data / "host" / "ssh" / "ssh_host_rsa_key").read_text("utf-8"),
                "ssh_rsa_pub": (data / "host" / "ssh" / "ssh_host_rsa_key.pub").read_text("utf-8"),
                "ssh_fps": dict(staged.ssh_host_key_fingerprints),
            }

        gw = prov_secrets.GatewayLoginSecret(user="stationadmin", password_hash=TEST_BCRYPT_HASH)
        wifi = prov_secrets.WifiSecret(ssid="BenchNet", psk="PropertyTestPsk123")

        # Run 3 randomized trials with varying station names.
        for trial in range(3):
            suffix = rng.randint(1000, 9999)
            names = [f"Site Alpha {trial}-{suffix}", f"Site Beta {trial}-{suffix}"]
            spec = _make_batch_spec(tmp_path / f"t{trial}", built, station_names=names)

            snaps: list[dict[str, Any]] = []
            for idx, st_spec in enumerate(spec.stations):
                tok = f"sft_{hashlib.sha256(f'{trial}-{idx}-{suffix}'.encode()).hexdigest()[:32]}"
                with staging.stage_station(
                    spec,
                    st_spec,
                    prepared=prepared,
                    gateway_login=gw,
                    wifi=wifi,
                    fleet_token=tok,
                ) as staged:
                    snaps.append(_extract_device_snapshot(staged))

            a, b = snaps
            for key in (
                "station_id",
                "encryption_key",
                "fleet_token",
                "machine_id",
                "hostname",
                "seed_yml",
                "nm_uuid",
                "ssh_ed25519_priv",
                "ssh_ed25519_pub",
                "ssh_ecdsa_priv",
                "ssh_ecdsa_pub",
                "ssh_rsa_priv",
                "ssh_rsa_pub",
            ):
                assert a[key] != b[key], f"trial {trial}: two stations shared {key!r}"
            for algo in ("ed25519", "ecdsa", "rsa"):
                assert a["ssh_fps"][algo] != b["ssh_fps"][algo]

            # Re-staging station 0 with its existing station_id keeps station_id (and hostname)
            # and generates every other device secret/key/identifier fresh.
            new_tok = f"sft_{hashlib.sha256(f'restage-{trial}-{suffix}'.encode()).hexdigest()[:32]}"
            with staging.stage_station(
                spec,
                spec.stations[0],
                prepared=prepared,
                gateway_login=gw,
                wifi=wifi,
                fleet_token=new_tok,
                existing_station_id=a["station_id"],
            ) as restaged:
                a2 = _extract_device_snapshot(restaged)

            assert a2["station_id"] == a["station_id"]
            assert a2["hostname"] == a["hostname"]
            for rotated_key in (
                "encryption_key",
                "fleet_token",
                "machine_id",
                "nm_uuid",
                "ssh_ed25519_priv",
                "ssh_ed25519_pub",
                "ssh_ecdsa_priv",
                "ssh_ecdsa_pub",
                "ssh_rsa_priv",
                "ssh_rsa_pub",
            ):
                assert a2[rotated_key] != a[rotated_key], (
                    f"trial {trial}: re-staged station kept old {rotated_key!r}"
                )
            for algo in ("ed25519", "ecdsa", "rsa"):
                assert a2["ssh_fps"][algo] != a["ssh_fps"][algo]


class TestProvisioningDocR6:
    """R6: docs/deployment/provisioning.md exists, labels AS-IS/TO-BE, has a valid example batch."""

    def test_provisioning_doc_structure_and_valid_example_batch(self, tmp_path: Path) -> None:
        from _provision import batch

        assert PROVISIONING_DOC.is_file(), "docs/deployment/provisioning.md must exist"
        text = PROVISIONING_DOC.read_text(encoding="utf-8")
        assert "AS-IS" in text
        assert "TO-BE" in text
        assert "provision.py check" in text

        # Linked from docs/deployment/README.md and docs/index.md.
        assert "provisioning.md" in (REPO_ROOT / "docs" / "deployment" / "README.md").read_text(
            "utf-8"
        )
        assert "deployment/provisioning.md" in (REPO_ROOT / "docs" / "index.md").read_text("utf-8")

        # Extract the first ```toml block and validate it with our batch validator.
        match = re.search(r"```toml\n(.*?)```", text, re.DOTALL)
        assert match is not None, "provisioning.md must contain a ```toml example batch"
        toml_block = match.group(1)

        # Materialize the placeholder files referenced by the example batch inside tmp_path.
        for rel_file in re.findall(r'bundle\s*=\s*"([^"]+)"', toml_block):
            p = tmp_path / rel_file
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"example-bundle-placeholder")
        for key_list in re.findall(r"ssh_keys\s*=\s*\[([^\]]+)\]", toml_block):
            for key_path in re.findall(r'"([^"]+)"', key_list):
                write_test_ssh_pubkey(tmp_path / key_path)

        example_file = tmp_path / "example-batch.toml"
        example_file.write_text(toml_block, encoding="utf-8")
        spec, issues = batch.parse_and_validate_batch(
            example_file,
            known_profiles={"generic_usb", "ultramic_384_evo"},
            max_microphones=5,
        )
        assert issues == [], f"example batch in provisioning.md failed validation: {issues}"
        assert spec is not None
        assert len(spec.stations) >= 1
