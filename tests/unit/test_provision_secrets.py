"""Unit tests for secret reference resolution and zero-leak guarantees (ADR-0057 §2.3, §2.9, R2)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
PROVISION_DIR = REPO_ROOT / "deploy" / "provision"

if str(PROVISION_DIR) not in sys.path:
    sys.path.insert(0, str(PROVISION_DIR))

CANARY_GW_HASH = "$2b$12$CANARYGWSECRET0000000uABCDEFGHIJKLMNOPQRSTUVWXYZ01234"
CANARY_WIFI_PSK = "CANARY-WIFI-PSK-99887766"
CANARY_FLEET_TOKEN = "sft_CANARY_FLEET_TOKEN_77665544332211"


def _make_secret_helper(path: Path, *, record_file: Path) -> Path:
    script = path
    script.write_text(
        f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

kind, ref = sys.argv[1], sys.argv[2]
Path({str(record_file)!r}).write_text(
    json.dumps({{"argv": sys.argv, "env": dict(os.environ)}}),
    encoding="utf-8",
)
if kind == "gateway_login":
    print(json.dumps({{"user": "stationadmin", "password_hash": {CANARY_GW_HASH!r}}}))
elif kind == "wifi":
    print(json.dumps({{"ssid": "BenchLabNet", "psk": {CANARY_WIFI_PSK!r}}}))
else:
    sys.exit(2)
""",
        encoding="utf-8",
    )
    script.chmod(0o700)
    return script


class TestSecretResolution:
    """Secret references resolve via command or prompt and never leak."""

    def test_resolve_via_configured_command_without_secrets_in_argv_or_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from _provision import secrets as prov_secrets

        record = tmp_path / "child_capture.json"
        helper = _make_secret_helper(tmp_path / "secret_helper.py", record_file=record)
        redactor = prov_secrets.SecretRedactor()
        # Plant a secret in parent env to confirm it is stripped before spawning child.
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", CANARY_FLEET_TOKEN)
        monkeypatch.setenv("SILVASONIC_WIFI_PSK", CANARY_WIFI_PSK)
        redactor.register(CANARY_FLEET_TOKEN)

        resolver = prov_secrets.SecretResolver(
            command=[str(helper)],
            redactor=redactor,
        )
        gw = resolver.resolve_gateway_login("bench-gw")
        assert gw.user == "stationadmin"
        assert gw.password_hash == CANARY_GW_HASH

        captured = json.loads(record.read_text(encoding="utf-8"))
        assert captured["argv"][1:] == ["gateway_login", "bench-gw"]
        for secret in (CANARY_GW_HASH, CANARY_WIFI_PSK, CANARY_FLEET_TOKEN):
            assert secret not in json.dumps(captured)

        wifi = resolver.resolve_wifi("site-a")
        assert wifi.ssid == "BenchLabNet"
        assert wifi.psk == CANARY_WIFI_PSK
        captured2 = json.loads(record.read_text(encoding="utf-8"))
        assert captured2["argv"][1:] == ["wifi", "site-a"]
        for secret in (CANARY_GW_HASH, CANARY_WIFI_PSK, CANARY_FLEET_TOKEN):
            assert secret not in json.dumps(captured2)

    def test_resolve_via_prompt_when_no_command_configured(self) -> None:
        from _provision import secrets as prov_secrets

        redactor = prov_secrets.SecretRedactor()
        answers = iter(["benchuser", CANARY_GW_HASH, "BenchNet", CANARY_WIFI_PSK])
        resolver = prov_secrets.SecretResolver(
            command=None,
            redactor=redactor,
            prompt_text=lambda _p: next(answers),
            prompt_secret=lambda _p: next(answers),
        )
        gw = resolver.resolve_gateway_login("bench-gw")
        assert gw.user == "benchuser"
        assert gw.password_hash == CANARY_GW_HASH
        wifi = resolver.resolve_wifi("site-a")
        assert wifi.ssid == "BenchNet"
        assert wifi.psk == CANARY_WIFI_PSK

    def test_redactor_scrubs_exceptions_and_subprocesses_refuse_secrets(
        self, tmp_path: Path
    ) -> None:
        from _provision import secrets as prov_secrets

        redactor = prov_secrets.SecretRedactor()
        redactor.register(CANARY_GW_HASH)
        redactor.register(CANARY_WIFI_PSK)
        redactor.register(CANARY_FLEET_TOKEN)

        scrubbed = redactor.redact(
            f"failed with {CANARY_GW_HASH} and {CANARY_WIFI_PSK} and {CANARY_FLEET_TOKEN}"
        )
        for secret in (CANARY_GW_HASH, CANARY_WIFI_PSK, CANARY_FLEET_TOKEN):
            assert secret not in scrubbed

        with pytest.raises(prov_secrets.SecretLeakError) as exc_info:
            prov_secrets.run_clean_subprocess(
                [sys.executable, "-c", "pass", CANARY_WIFI_PSK],
                redactor=redactor,
            )
        assert CANARY_WIFI_PSK not in str(exc_info.value)

        bad_env = dict(os.environ)
        bad_env["CUSTOM_VAR"] = CANARY_FLEET_TOKEN
        with pytest.raises(prov_secrets.SecretLeakError) as exc_info2:
            prov_secrets.run_clean_subprocess(
                [sys.executable, "-c", "pass"],
                env=bad_env,
                redactor=redactor,
            )
        assert CANARY_FLEET_TOKEN not in str(exc_info2.value)
        assert not list(tmp_path.iterdir())

    def test_helper_failure_error_never_contains_secret(self, tmp_path: Path) -> None:
        from _provision import secrets as prov_secrets

        bad_helper = tmp_path / "bad_helper.py"
        bad_helper.write_text(
            f"#!{sys.executable}\nimport sys\n"
            f"sys.stderr.write('oops ' + {CANARY_WIFI_PSK!r} + '\\n')\n"
            f"sys.exit(1)\n",
            encoding="utf-8",
        )
        bad_helper.chmod(0o700)
        redactor = prov_secrets.SecretRedactor()
        redactor.register(CANARY_WIFI_PSK)
        resolver = prov_secrets.SecretResolver(command=[str(bad_helper)], redactor=redactor)

        with pytest.raises(prov_secrets.SecretResolutionError) as exc_info:
            resolver.resolve_wifi("site-a")
        assert CANARY_WIFI_PSK not in str(exc_info.value)
        assert CANARY_WIFI_PSK not in repr(exc_info.value.args)

    def test_cli_check_with_known_secrets_leaks_nothing_anywhere(self, tmp_path: Path) -> None:
        """Run CLI with secret-like violations and verify zero secrets in stdout/stderr/files."""
        batch_file = tmp_path / "leak_check.toml"
        batch_file.write_text(
            f"""
[batch]
id = "leak-test"
bundle = "missing.tar"
fleet_token = "{CANARY_FLEET_TOKEN}"

[[stations]]
name = "Alpha"
gateway_login = "admin:{CANARY_GW_HASH}"
wifi = "ssid:{CANARY_WIFI_PSK}"
wifi_country = "DE"
""",
            encoding="utf-8",
        )
        proc = subprocess.run(
            [
                sys.executable,
                str(PROVISION_DIR / "provision.py"),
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
        assert "secret_in_batch" in combined
        for secret in (CANARY_GW_HASH, CANARY_WIFI_PSK, CANARY_FLEET_TOKEN):
            assert secret not in proc.stdout
            assert secret not in proc.stderr
        # No file outside batch_file may contain any canary secret or carry it in its name.
        for p in tmp_path.rglob("*"):
            for secret in (CANARY_GW_HASH, CANARY_WIFI_PSK, CANARY_FLEET_TOKEN):
                assert secret not in p.name
            if p.is_file() and p != batch_file:
                text = p.read_text(encoding="utf-8", errors="replace")
                for secret in (CANARY_GW_HASH, CANARY_WIFI_PSK, CANARY_FLEET_TOKEN):
                    assert secret not in text

    def test_end_to_end_check_ledger_and_staging_leak_sweep(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Exercise check, ledger, and staging with canary secrets and sweep every output."""
        from _provision import batch, bundle_cache, ledger, staging
        from _provision import secrets as prov_secrets

        from tests.unit._provision_fixtures import build_test_slot_bundle

        built = build_test_slot_bundle(tmp_path / "b")
        cache_dir = tmp_path / "cache"
        models_dir = cache_dir / "models"
        for rel_path, blob in built.model_blobs.items():
            dst = models_dir / rel_path
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(blob)

        batch_file = tmp_path / "sweep.toml"
        batch_file.write_text(
            f"""
[batch]
id = "sweep-batch"
bundle = "{built.bundle_path}"
bundle_sha256 = "{built.bundle_sha256}"
fleet_url = "https://fleet.example.invalid"

[[stations]]
name = "Sweep Station"
wifi = "bench-wifi"
wifi_country = "DE"
gateway_login = "bench-gw"
""",
            encoding="utf-8",
        )

        # 1. Run CLI check
        proc = subprocess.run(
            [
                sys.executable,
                str(PROVISION_DIR / "provision.py"),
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
        assert proc.returncode == 0, proc.stderr

        # 2. Resolve secrets via helper, claim in ledger, stage in memory, write written event
        record = tmp_path / "helper_env.json"
        helper = _make_secret_helper(tmp_path / "helper.py", record_file=record)
        redactor = prov_secrets.SecretRedactor()
        redactor.register(CANARY_FLEET_TOKEN)
        resolver = prov_secrets.SecretResolver(command=[str(helper)], redactor=redactor)
        gw = resolver.resolve_gateway_login("bench-gw")
        wifi = resolver.resolve_wifi("bench-wifi")

        spec, issues = batch.parse_and_validate_batch(batch_file)
        assert not issues and spec is not None
        prepared = bundle_cache.prepare_bundle_and_models(
            built.bundle_path,
            expected_sha256=built.bundle_sha256,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            redactor=redactor,
        )

        lp = ledger.ledger_path_for_batch(batch_file)
        started = ledger.claim_next_station(
            lp,
            batch_id=spec.batch_id,
            candidates=[(spec.stations[0].name, spec.stations[0].host)],
            bundle_release=prepared.bundle_manifest.release,
            bundle_sha256=prepared.bundle_manifest.bundle_sha256,
            redactor=redactor,
        )
        assert started is not None

        enc_key_canary = ""
        ssh_priv_canary = ""
        with staging.stage_station(
            spec,
            spec.stations[0],
            prepared=prepared,
            gateway_login=gw,
            wifi=wifi,
            fleet_token=CANARY_FLEET_TOKEN,
            existing_station_id=started.station_id,
            redactor=redactor,
        ) as staged:
            enc_key_canary = (
                (staged.data_dir / "identity" / "credentials" / "encryption-key")
                .read_text("ascii")
                .strip()
            )
            ssh_priv_canary = (
                (staged.data_dir / "host" / "ssh" / "ssh_host_ed25519_key")
                .read_text("utf-8")
                .strip()
            )
            manifest_text = json.dumps(staged.manifest.to_dict())
            written = ledger.LedgerEvent(
                event="written",
                batch_id=spec.batch_id,
                station_id=staged.station_id,
                name=spec.stations[0].name,
                host=spec.stations[0].host,
                bundle_release=prepared.bundle_manifest.release,
                bundle_sha256=prepared.bundle_manifest.bundle_sha256,
                token_prefix="sft_CANA",
                ssh_host_key_fingerprints=staged.ssh_host_key_fingerprints,
            )
            ledger.append_event(lp, written, redactor=redactor)

        captured_io = capsys.readouterr()
        all_canaries = (
            CANARY_GW_HASH,
            CANARY_WIFI_PSK,
            CANARY_FLEET_TOKEN,
            enc_key_canary,
            ssh_priv_canary,
        )
        for secret in all_canaries:
            assert secret
            assert secret not in proc.stdout
            assert secret not in proc.stderr
            assert secret not in captured_io.out
            assert secret not in captured_io.err
            assert secret not in manifest_text
            assert secret not in lp.read_text("utf-8")

        # Sweep every file and filename created under tmp_path (excluding our test helper script).
        for p in tmp_path.rglob("*"):
            for secret in all_canaries:
                assert secret not in p.name
            if p.is_file() and p != helper:
                text = p.read_text(encoding="utf-8", errors="replace")
                for secret in all_canaries:
                    assert secret not in text

        # Verify no leftover staging directories remain in /dev/shm for our PID.
        leftovers = list(Path("/dev/shm").glob(f"silvasonic-provision-{os.getpid()}-*"))
        assert leftovers == []

    def test_operator_secret_store_env_vars_preserved_while_silvasonic_secrets_stripped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F9: keep operator store env vars (pass, vault, op) while stripping tool secrets."""
        from _provision import secrets as prov_secrets

        redactor = prov_secrets.SecretRedactor()
        redactor.register(CANARY_WIFI_PSK)
        monkeypatch.setenv("PASSWORD_STORE_DIR", "/home/op/.password-store")
        monkeypatch.setenv("VAULT_TOKEN", "operator-vault-session")
        monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "operator-op-session")
        monkeypatch.setenv("BW_SESSION", "operator-bw-session")
        monkeypatch.setenv("SSH_AUTH_SOCK", "/run/agent")
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", CANARY_FLEET_TOKEN)
        monkeypatch.setenv("SILVASONIC_WIFI_PSK", CANARY_WIFI_PSK)
        monkeypatch.setenv("ARBITRARY_VAR_WITH_OUR_SECRET", CANARY_WIFI_PSK)

        clean = prov_secrets.sanitized_child_env(None, redactor=redactor)
        assert clean["PASSWORD_STORE_DIR"] == "/home/op/.password-store"
        assert clean["VAULT_TOKEN"] == "operator-vault-session"
        assert clean["OP_SERVICE_ACCOUNT_TOKEN"] == "operator-op-session"
        assert clean["BW_SESSION"] == "operator-bw-session"
        assert clean["SSH_AUTH_SOCK"] == "/run/agent"
        assert "SILVASONIC_FLEET_TOKEN" not in clean
        assert "SILVASONIC_WIFI_PSK" not in clean
        assert "ARBITRARY_VAR_WITH_OUR_SECRET" not in clean

    def test_secret_resolver_reads_operator_env_var_and_cli_override(self, tmp_path: Path) -> None:
        """F10: configure the secret helper via SILVASONIC_PROVISION_SECRET_CMD or CLI."""
        from _provision import secrets as prov_secrets

        record = tmp_path / "env_helper.json"
        helper = _make_secret_helper(tmp_path / "helper.py", record_file=record)
        redactor = prov_secrets.SecretRedactor()

        resolver = prov_secrets.SecretResolver.from_environment(
            env={"SILVASONIC_PROVISION_SECRET_CMD": str(helper)},
            redactor=redactor,
        )
        assert resolver.command == (str(helper),)
        gw = resolver.resolve_gateway_login("bench-gw")
        assert gw.user == "stationadmin"
        assert gw.password_hash == CANARY_GW_HASH

        # CLI override takes precedence over environment variable.
        resolver_cli = prov_secrets.SecretResolver.from_environment(
            cli_command=f"{helper}",
            env={"SILVASONIC_PROVISION_SECRET_CMD": "/nonexistent/helper"},
            redactor=redactor,
        )
        assert resolver_cli.command == (str(helper),)

        # Empty/unset falls back to interactive prompt mode (command=None).
        resolver_none = prov_secrets.SecretResolver.from_environment(env={}, redactor=redactor)
        assert resolver_none.command is None

        # Secret embedded in command string is refused.
        with pytest.raises(prov_secrets.SecretLeakError):
            prov_secrets.SecretResolver.from_environment(
                env={"SILVASONIC_PROVISION_SECRET_CMD": f"{helper} {CANARY_FLEET_TOKEN}"},
                redactor=redactor,
            )

    def test_helper_failure_with_unregistered_secret_in_stderr_never_leaks(
        self, tmp_path: Path
    ) -> None:
        """L2: helper stderr may carry an unseen secret and must not be echoed into exceptions."""
        from _provision import secrets as prov_secrets

        unseen = "UNREGISTERED-PSK-55443322"
        bad_helper = tmp_path / "noisy_helper.py"
        bad_helper.write_text(
            f"#!{sys.executable}\nimport sys\n"
            f"sys.stderr.write('debug: psk={unseen}\\n')\n"
            "sys.exit(3)\n",
            encoding="utf-8",
        )
        bad_helper.chmod(0o700)
        resolver = prov_secrets.SecretResolver(command=[str(bad_helper)])
        with pytest.raises(prov_secrets.SecretResolutionError) as exc_info:
            resolver.resolve_wifi("site-a")
        assert unseen not in str(exc_info.value)
        assert "exit status 3" in str(exc_info.value)

    def test_redactor_scrubs_json_escaped_secrets(self) -> None:
        """L3: secrets containing quotes, backslashes, or non-ASCII are redacted inside JSON."""
        from _provision import secrets as prov_secrets

        redactor = prov_secrets.SecretRedactor()
        secret = 'pa"ss\\word-ÄÖ-12345'
        redactor.register(secret)
        dumped_ascii = json.dumps({"detail": f"failed with {secret}"})
        dumped_utf8 = json.dumps({"detail": f"failed with {secret}"}, ensure_ascii=False)

        assert redactor.contains_secret(dumped_ascii)
        assert redactor.contains_secret(dumped_utf8)
        assert json.loads(redactor.redact(dumped_ascii))["detail"] == "failed with [REDACTED]"
        assert json.loads(redactor.redact(dumped_utf8))["detail"] == "failed with [REDACTED]"

    def test_l8_missing_or_slow_secret_command_raises_secret_resolution_error(
        self, tmp_path: Path
    ) -> None:
        """R0/L8: missing command and timed-out command both raise SecretResolutionError."""
        from _provision import secrets as prov_secrets

        missing = prov_secrets.SecretResolver(command=[str(tmp_path / "no-such-helper")])
        with pytest.raises(prov_secrets.SecretResolutionError, match=r"not found|cannot execute"):
            missing.resolve_gateway_login("bench-gw")

        slow_helper = tmp_path / "slow_helper.py"
        slow_helper.write_text(
            f"#!{sys.executable}\nimport time\ntime.sleep(5)\n",
            encoding="utf-8",
        )
        slow_helper.chmod(0o700)
        slow = prov_secrets.SecretResolver(command=[str(slow_helper)], timeout=0.2)
        with pytest.raises(prov_secrets.SecretResolutionError, match="timed out"):
            slow.resolve_wifi("site-a")

    def test_r15_status_deliver_retire_zero_secrets_and_strips_server_control_chars(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """R15: status, deliver, retire leak zero secrets (incl. failures) and strip ctrl chars."""
        import datetime as dt
        import logging
        import uuid
        from collections.abc import Mapping

        from _provision import fleet_client, ledger, lifecycle
        from _provision import secrets as prov_secrets

        caplog.set_level(logging.DEBUG)
        batch_file = tmp_path / "r15.toml"
        batch_file.write_text(
            '[batch]\nid = "r15-sec"\nbundle = "missing.slot.tar"\n'
            'fleet_url = "https://fleet.example.invalid"\n\n'
            '[defaults]\ngateway_login = "bench-gw"\n\n'
            '[[stations]]\nname = "Clean One"\n',
            encoding="utf-8",
        )
        lp = ledger.ledger_path_for_batch(batch_file)
        sid = ledger.generate_uuid7()
        t0 = dt.datetime(2027, 5, 1, 10, 0, 0, tzinfo=dt.UTC)
        ledger.append_event(
            lp,
            ledger.LedgerEvent(
                event="written",
                batch_id="r15-sec",
                station_id=sid,
                name="Clean One",
                host="silvasonic-clean-one",
                bundle_release="0.14.0",
                bundle_sha256="a" * 64,
                token_id=str(uuid.uuid4()),
                token_prefix="sft_CANA",
                token_status="minted",
                timestamp="2027-05-01T09:50:00Z",
            ),
        )

        # Malicious/noisy server response containing BOTH canary secrets AND control characters!
        dirty_version = "0.14.0\x1b[31m\x07\r\n\u202eEVIL"
        dirty_serial = "SER\x1b]0;pwn\x07\x00\x7f123"
        dirty_detail = (
            f"denied\x1b[31m\x07\r\n {CANARY_FLEET_TOKEN} {CANARY_GW_HASH} {CANARY_WIFI_PSK}"
        )

        redactor = prov_secrets.SecretRedactor()
        redactor.register_many((CANARY_FLEET_TOKEN, CANARY_GW_HASH, CANARY_WIFI_PSK))

        def _server_with_ctrl_chars(
            method: str, url: str, _h: Mapping[str, str], _b: bytes | None, _t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            if method == "GET" and "/stations?" in url:
                return (
                    200,
                    {},
                    json.dumps(
                        {
                            "items": [
                                {
                                    "id": sid,
                                    "name": "Clean One\x1b[31m\x07",
                                    "state": "ok",
                                    "lifecycle": "prepared",
                                    "first_report_at": "2027-05-01T09:55:00Z",
                                    "last_report_at": "2027-05-01T09:55:00Z",
                                    "report": {
                                        "station": {
                                            "id": sid,
                                            "name": "Clean One\x1b[31m",
                                            "software": {
                                                "version": dirty_version,
                                                "api_version": "1.0.0",
                                                "slot": {"booted": "b", "accepted": True},
                                            },
                                        },
                                        "status": {
                                            "recording": {
                                                "recording_count": 1,
                                                "expected_count": 1,
                                            }
                                        },
                                    },
                                }
                            ],
                            "next_cursor": None,
                        }
                    ).encode("utf-8"),
                )
            if method == "GET" and "/alerts?" in url:
                return (
                    200,
                    {},
                    json.dumps(
                        {
                            "items": [
                                {
                                    "id": str(uuid.uuid4()),
                                    "station_id": sid,
                                    "code": "station.duplicate",
                                    "state": "active",
                                    "params": {
                                        "board_serial": dirty_serial,
                                        "previous_board_serial": "OLD\x1b[32mSER",
                                    },
                                }
                            ],
                            "next_cursor": None,
                        }
                    ).encode("utf-8"),
                )
            if method == "GET" and f"/stations/{sid}" in url:
                return (
                    200,
                    {},
                    json.dumps(
                        {
                            "id": sid,
                            "name": "Clean One\x1b[31m",
                            "lifecycle": "prepared",
                            "last_report_at": "2027-05-01T09:55:00Z",
                        }
                    ).encode("utf-8"),
                )
            # Failures on PATCH echo dirty_detail with secrets + control chars!
            return 500, {}, json.dumps({"detail": dirty_detail}).encode("utf-8")

        def _server_failing_auth(
            _m: str, _u: str, _h: Mapping[str, str], _b: bytes | None, _t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            return 401, {}, json.dumps({"detail": dirty_detail}).encode("utf-8")

        outputs: list[str] = []

        # 1. status (success with dirty server text) + status (401 failure with secrets & ctrl).
        st_ok = lifecycle.inspect_batch_status(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_server_with_ctrl_chars,
            now=t0,
            redactor=redactor,
        )
        outputs.append(lifecycle.format_status_report(st_ok))
        outputs.append(json.dumps(st_ok.to_dict()))

        st_fail = lifecycle.inspect_batch_status(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_server_failing_auth,
            now=t0,
            redactor=redactor,
        )
        outputs.append(lifecycle.format_status_report(st_fail))
        outputs.append(json.dumps(st_fail.to_dict()))

        # 2. deliver (failure echoing secrets & control chars).
        deliv_msgs: list[str] = []
        deliv_res = lifecycle.deliver_batch(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_server_with_ctrl_chars,
            confirm_fn=lambda _p: "y",
            progress_fn=deliv_msgs.append,
            now=t0,
            redactor=redactor,
        )
        outputs.extend(deliv_msgs)
        outputs.append(lifecycle.format_deliver_result(deliv_res))
        outputs.append(json.dumps(deliv_res.to_dict()))

        # 3. retire (failure echoing secrets & control chars).
        retire_prompts: list[str] = []
        with pytest.raises(fleet_client.FleetError) as ret_exc:
            lifecycle.retire_station(
                batch_file,
                station_name="Clean One",
                fleet_admin_url="https://fleet-admin.example.invalid",
                fleet_transport=_server_with_ctrl_chars,
                confirm_fn=lambda p: (retire_prompts.append(p), "Clean One")[1],
                now=t0,
                redactor=redactor,
            )
        outputs.extend(retire_prompts)
        outputs.append(str(ret_exc.value))

        cap_io = capsys.readouterr()
        outputs.extend([cap_io.out, cap_io.err, caplog.text, lp.read_text("utf-8")])
        combined = "\n".join(outputs)

        # Zero secrets anywhere.
        for secret in (CANARY_FLEET_TOKEN, CANARY_GW_HASH, CANARY_WIFI_PSK):
            assert secret not in combined, f"secret leaked: {secret}"

        # Zero control characters or ANSI escapes in any printed text.
        for forbidden in ("\x1b", "\x07", "\x00", "\x7f", "\u202e", "\r"):
            assert forbidden not in combined, f"control char {forbidden!r} leaked into output"
        assert "[31m" not in combined, "ANSI CSI parameters leaked"
        assert "]0;pwn" not in combined, "ANSI OSC payload leaked"

    def test_r1_l1_provision_main_strips_bad_status_line_escape_sequences_for_all_commands(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """R1 (L1): transport raising BadStatusLine with escapes never reaches terminal raw."""
        import http.client
        from typing import Any

        import provision as prov_cli
        from _provision import disks, fleet_client, ledger, lifecycle, writer, writer_child

        batch_file, sid, gpt_guid = _setup_r1_batch_and_ledger(tmp_path)
        _patch_enrol_disk_for_cli(monkeypatch, tmp_path, sid=sid, gpt_guid=gpt_guid)

        dirty_line = "\x1b[2J\x1b]0;pwn\x07 hello"

        def _bad_status_transport(*_a: Any, **_kw: Any) -> Any:
            raise http.client.BadStatusLine(dirty_line)

        monkeypatch.setattr(fleet_client, "_stdlib_http_transport", _bad_status_transport)

        _assert_r1_cli_commands_clean(
            prov_cli=prov_cli,
            lifecycle=lifecycle,
            batch_file=batch_file,
            capsys=capsys,
            url="http://127.0.0.1:19999",
        )
        del disks, ledger, writer, writer_child

    def test_r1_l1_stdlib_http_transport_with_fake_connection_strips_escape_sequences(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """R1 (L1): real _stdlib_http_transport with fake connection cleans control characters."""
        import http.client
        import ssl
        from typing import Any

        import provision as prov_cli
        from _provision import fleet_client, lifecycle

        batch_file, sid, gpt_guid = _setup_r1_batch_and_ledger(tmp_path)
        _patch_enrol_disk_for_cli(monkeypatch, tmp_path, sid=sid, gpt_guid=gpt_guid)

        dirty_line = "\x1b[2J\x1b]0;pwn\x07 hello"

        class _FakeBadStatusConn:
            def __init__(self, *_a: Any, **_kw: Any) -> None:
                pass

            def request(self, *_a: Any, **_kw: Any) -> None:
                pass

            def getresponse(self) -> Any:
                raise http.client.BadStatusLine(dirty_line)

            def close(self) -> None:
                pass

        monkeypatch.setattr(http.client, "HTTPConnection", _FakeBadStatusConn)

        with pytest.raises(fleet_client.FleetUnavailableError) as exc_info:
            fleet_client._stdlib_http_transport(
                "GET", "http://127.0.0.1:19999/api/v1/stations", {}, None, 5.0
            )
        msg = str(exc_info.value)
        assert "\x1b" not in msg and "\x07" not in msg
        assert "[2J" not in msg and "]0;pwn" not in msg
        assert "hello" in msg

        _assert_r1_cli_commands_clean(
            prov_cli=prov_cli,
            lifecycle=lifecycle,
            batch_file=batch_file,
            capsys=capsys,
            url="http://127.0.0.1:19999",
        )

        # TLS errors carrying peer control characters are also sanitized where created.
        for exc_obj, expected_kind in (
            (ssl.SSLCertVerificationError(1, "\x1b[31mcert\x07 bad"), "certificate_refused"),
            (ssl.SSLError(1, "\x1b]0;tls\x07 handshake"), "tls_error"),
        ):

            class _FakeTlsConn:
                _err: BaseException = exc_obj

                def __init__(self, *_a: Any, **_kw: Any) -> None:
                    pass

                def request(self, *_a: Any, **_kw: Any) -> None:
                    raise self._err

                def close(self) -> None:
                    pass

            monkeypatch.setattr(http.client, "HTTPSConnection", _FakeTlsConn)
            with pytest.raises(fleet_client.FleetUnavailableError) as tls_exc:
                fleet_client._stdlib_http_transport(
                    "GET", "https://fleet-admin.example.invalid/api/v1/stations", {}, None, 5.0
                )
            assert tls_exc.value.reason_kind == expected_kind
            tls_msg = str(tls_exc.value)
            assert "\x1b" not in tls_msg and "\x07" not in tls_msg
            assert "[31m" not in tls_msg and "]0;tls" not in tls_msg


def _setup_r1_batch_and_ledger(tmp_path: Path) -> tuple[Path, str, str]:
    from _provision import ledger

    bundle_file = tmp_path / "dummy.slot.tar"
    bundle_file.write_bytes(b"placeholder")
    batch_file = tmp_path / "r1.toml"
    batch_file.write_text(
        '[batch]\nid = "r1-ctrl"\nbundle = "dummy.slot.tar"\n'
        'fleet_url = "https://fleet.example.invalid"\n\n'
        '[defaults]\ngateway_login = "bench-gw"\n\n'
        '[[stations]]\nname = "Station A"\n',
        encoding="utf-8",
    )
    lp = ledger.ledger_path_for_batch(batch_file)
    sid = ledger.generate_uuid7()
    gpt_guid = ledger.generate_uuid7()
    ledger.append_event(
        lp,
        ledger.LedgerEvent(
            event="written",
            batch_id="r1-ctrl",
            station_id=sid,
            name="Station A",
            host="silvasonic-station-a",
            bundle_release="0.14.0",
            bundle_sha256="a" * 64,
            medium=ledger.MediumRecord(
                model="TestCard",
                size_bytes=64 * 1024**3,
                serial="CARD-R1",
                gpt_guid=gpt_guid,
            ),
            token_status="pending",
            timestamp="2027-05-01T09:50:00Z",
        ),
    )
    return batch_file, sid, gpt_guid


def _patch_enrol_disk_for_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    sid: str,
    gpt_guid: str,
) -> None:
    import builtins
    from typing import Any

    from _provision import disks, writer, writer_child

    fake_dev = tmp_path / "r1_disk.img"
    fake_dev.write_bytes(b"\x00" * 512)
    st = fake_dev.stat()
    disk = disks.DiskInfo(
        name="sdb",
        path=str(fake_dev),
        real_path=str(fake_dev.resolve()),
        size_bytes=64 * 1024**3,
        tran="usb",
        removable=True,
        disk_type="disk",
        model="TestCard",
        serial="CARD-R1",
        logical_sector_size=512,
        st_rdev=st.st_rdev,
        st_ino=st.st_ino,
    )
    probe = disks.ExistingStationProbe(
        has_six_labels=True,
        station_id=sid,
        has_recordings=False,
        has_fleet_env=False,
        has_fleet_token=False,
        has_update_state=True,
        has_credentials_dir=True,
        data_needs_recovery=False,
        data_fs_state="clean",
        data_silvasonic_gid=999,
        gpt_guid=gpt_guid,
    )
    inspection = writer_child.DiskInspection(
        disk=disk,
        all_disks=(disk,),
        station_probe=probe,
        contents_summary="Silvasonic medium",
    )

    def _fake_inspect(**_kw: Any) -> tuple[writer_child.DiskInspection, writer._DiscoveryContext]:
        return inspection, writer._DiscoveryContext(way="reader")

    monkeypatch.setattr(writer, "_discover_and_inspect_target_disk", _fake_inspect)
    monkeypatch.setattr(disks, "validate_target_disk", lambda *_a, **_kw: None)
    monkeypatch.setattr(builtins, "input", lambda _p="": "y")


def _assert_r1_cli_commands_clean(
    *,
    prov_cli: object,
    lifecycle: object,
    batch_file: Path,
    capsys: pytest.CaptureFixture[str],
    url: str,
) -> None:
    from typing import Any, cast

    cli: Any = cast(Any, prov_cli)
    lc: Any = cast(Any, lifecycle)
    cases: tuple[tuple[str, list[str], int], ...] = (
        (
            "status",
            ["status", str(batch_file), "--fleet-admin-url", url],
            lc.EXIT_SERVER_UNAVAILABLE,
        ),
        ("deliver", ["deliver", str(batch_file), "--fleet-admin-url", url], lc.EXIT_ERROR),
        (
            "retire",
            ["retire", str(batch_file), "--station", "Station A", "--fleet-admin-url", url],
            lc.EXIT_ERROR,
        ),
        (
            "enrol",
            ["enrol", str(batch_file), "--station", "Station A", "--fleet-admin-url", url],
            lc.EXIT_ERROR,
        ),
    )
    for label, argv, expected_rc in cases:
        rc = cli.main(argv)
        captured = capsys.readouterr()
        combined = captured.out + captured.err
        assert rc == expected_rc, f"{label}: rc={rc}, output={combined!r}"
        assert "\x1b" not in combined, f"{label}: ESC leaked: {combined!r}"
        assert "\x07" not in combined, f"{label}: BEL leaked: {combined!r}"
        assert "[2J" not in combined, f"{label}: CSI leaked: {combined!r}"
        assert "]0;pwn" not in combined, f"{label}: OSC leaked: {combined!r}"
        assert "hello" in combined, f"{label}: transport error missing expected text: {combined!r}"
